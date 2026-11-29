import hashlib
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

from . import RetryLater, Unconfirmed


LOG = logging.getLogger(__name__)
MESSAGE_MARKER = re.compile(r"\[HarnessRoom message [0-9a-f]+\]")


class _RPCError(RuntimeError):
    def __init__(self, method, error):
        self.code = error.get("code")
        super().__init__(f"Codex {method}: {error.get('message', 'unknown error')}")


class _AppServer:
    def __init__(self, executable, codex_home, timeout):
        env = os.environ.copy()
        for name in (
            "CODEX_APP_TOOLS_PIPE_PATH", "CODEX_INTERNAL_ORIGINATOR_OVERRIDE",
            "CODEX_SESSION_ID", "CODEX_THREAD_ID", "CODEX_TOOL_CALL_ID",
            "CODEX_WINDOWS_REGISTERED_CORE", "CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY",
        ):
            env.pop(name, None)
        if codex_home:
            env["CODEX_HOME"] = str(codex_home)
        try:
            self.process = subprocess.Popen(
                [executable, "app-server", "-c", "thread_unload_delay_secs=0", "--listen", "stdio://"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, encoding="utf-8", env=env,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except OSError as error:
            raise RuntimeError(f"Cannot start Codex App Server: {error}") from error
        self.timeout = timeout
        self.responses = queue.Queue()
        self.write_lock = threading.Lock()
        self.ended = threading.Event()
        self.next_id = 0
        self.web_sessions = set()
        self.declined_turns = set()
        self.running = {}
        self.interrupt_watch = {}
        self.reader = threading.Thread(target=self._receive, daemon=True)
        self.reader.start()
        try:
            self.call("initialize", {
                "clientInfo": {"name": "harnessroom", "title": "HarnessRoom", "version": "0.1.0"},
                "capabilities": {"experimentalApi": True},
            })
            self._write({"method": "initialized"})
        except BaseException:
            self.close()
            raise

    def _write(self, packet):
        with self.write_lock:
            try:
                self.process.stdin.write(json.dumps(packet) + "\n")
                self.process.stdin.flush()
            except (OSError, ValueError) as error:
                raise RetryLater("Codex App Server connection closed. Check the executable and access to the Codex home.") from error

    def _receive(self):
        try:
            for line in self.process.stdout:
                packet = json.loads(line)
                method = packet.get("method")
                if method and "id" in packet:
                    self._decline_unattended_request(packet)
                elif method == "turn/started":
                    self.running[packet["params"]["threadId"]] = packet["params"]["turn"]["id"]
                elif method == "turn/completed":
                    thread_id = packet["params"]["threadId"]
                    status = packet["params"]["turn"]["status"]
                    turn_id = packet["params"]["turn"]["id"]
                    if self.running.get(thread_id) == turn_id:
                        self.running.pop(thread_id, None)
                    if turn_id in self.interrupt_watch:
                        self.interrupt_watch[turn_id] = status
                    if status != "completed":
                        LOG.warning("Codex turn %s for %s; inspect the native conversation", status, thread_id)
                    self._write({"id": f"release-{thread_id}", "method": "thread/unsubscribe",
                                 "params": {"threadId": thread_id}})
                elif type(packet.get("id")) is int:
                    self.responses.put(packet)
        except (OSError, ValueError, RuntimeError) as error:
            LOG.debug("Codex App Server reader ended: %s", error)
        finally:
            self.ended.set()
            self.responses.put(None)

    def _decline_unattended_request(self, packet):
        method = packet["method"]
        params = packet.get("params", {})
        if params.get("threadId") in self.web_sessions and params.get("turnId"):
            self.declined_turns.add(params["turnId"])
        LOG.warning("Codex requested %s in a bridge-run turn; inspect the request in Codex", method)
        responses = {
            "item/commandExecution/requestApproval": {"decision": "decline"},
            "item/fileChange/requestApproval": {"decision": "decline"},
            "item/permissions/requestApproval": {"permissions": {}, "scope": "turn"},
        }
        response = {"id": packet["id"]}
        if method in responses:
            response["result"] = responses[method]
        else:
            response["error"] = {"code": -32601, "message": "Native user interaction requires the Codex client"}
        self._write(response)

    def call(self, method, params):
        self.next_id += 1
        request_id = self.next_id
        self._write({"id": request_id, "method": method, "params": params})
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                packet = self.responses.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty as error:
                raise RetryLater(f"Codex did not answer {method} before the timeout") from error
            if packet is None:
                raise RetryLater(f"Codex App Server stopped during {method}; check access to the desktop Codex home")
            if packet["id"] == request_id:
                if "error" in packet:
                    raise _RPCError(method, packet["error"])
                return packet["result"]

    def close(self):
        with self.write_lock:
            self.process.stdin.close()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.reader.join(timeout=1)
        self.process.stdout.close()


class CodexAdapter:
    """Serialize native requests while one App Server runs accepted turns independently."""

    name = "codex"

    def __init__(self, executable=None, codex_home=None, timeout=30):
        self.executable = executable or os.environ.get("CODEX_APP_RUNTIME_CLI_PATH") or shutil.which("codex") or "codex"
        self.codex_home = codex_home
        self.timeout = timeout
        self._lock = threading.Lock()
        self._server = None
        self._new_sessions = {}

    def _client(self):
        if self._server is None or self._server.ended.is_set():
            if self._server is not None:
                self._server.close()
                self._new_sessions.clear()
            self._server = _AppServer(self.executable, self.codex_home, self.timeout)
        return self._server

    def close(self):
        with self._lock:
            if self._server is not None:
                self._server.close()
                self._server = None
            self._new_sessions.clear()

    @staticmethod
    def _path(project):
        path = Path(project)
        if not path.is_absolute():
            raise RuntimeError("Codex requires an absolute local project path")
        return path.resolve()

    @staticmethod
    def _pages(client, method, params):
        cursor = None
        while True:
            page = client.call(method, {**params, "cursor": cursor, "limit": 50})
            yield from page["data"]
            cursor = page.get("nextCursor")
            if not cursor:
                return

    def _projects(self, client):
        try:
            for project in self._pages(client, "project/list", {}):
                for root in project["roots"]:
                    path = str(self._path(root["path"]))
                    yield {"project": path, "path": path, "label": project["name"], "project_id": project["id"]}
        except _RPCError as error:
            if error.code != -32601:
                raise
            seen = set()
            for thread in self._threads(client):
                path = self._path(thread["cwd"])
                if path not in seen:
                    seen.add(path)
                    yield {"project": str(path), "path": str(path), "label": path.name or str(path)}

    def projects(self):
        with self._lock:
            return list(self._projects(self._client()))

    def _project_id(self, client, path):
        matches = {
            item["project_id"] for item in self._projects(client)
            if "project_id" in item and self._path(item["path"]) == path
        }
        if len(matches) > 1:
            raise RuntimeError(f"Several Codex projects use {path}; choose a unique project in Codex")
        return next(iter(matches), None)

    def create_project(self, path, label=None):
        project = self._path(path)
        if not project.is_dir():
            raise RuntimeError(f"Codex project folder does not exist: {project}")
        with self._lock:
            client = self._client()
            if self._project_id(client, project) is None:
                key = hashlib.sha256(os.path.normcase(str(project)).encode("utf-8")).hexdigest()
                try:
                    client.call("project/create", {
                        "idempotencyKey": f"harnessroom-{key}", "name": label or project.name or str(project),
                        "roots": [{"path": str(project)}],
                    })
                except _RPCError as error:
                    if error.code == -32601:
                        raise RuntimeError("This Codex version requires adding the folder in the desktop project picker") from error
                    raise
        return str(project)

    def _threads(self, client, **filters):
        return self._pages(client, "thread/list", {
            "sourceKinds": ["cli", "vscode", "appServer"], "modelProviders": [], **filters,
        })

    def sessions(self, project):
        path = self._path(project)
        with self._lock:
            threads = {thread["id"]: thread for thread in self._threads(self._client(), cwd=str(path))}
            for session, thread in self._new_sessions.items():
                if self._path(thread["cwd"]) == path:
                    threads.setdefault(session, thread)
            return [
                {"session": thread["id"], "title": thread.get("name") or thread.get("preview") or thread["id"],
                 "summary": thread.get("preview", "")}
                for thread in threads.values()
            ]

    def create_session(self, project, title):
        path = self._path(project)
        if not path.is_dir():
            raise RuntimeError(f"Codex project folder does not exist: {path}")
        with self._lock:
            client = self._client()
            project_id = self._project_id(client, path)
            params = {"cwd": str(path), "ephemeral": False}
            if project_id is not None:
                params["projectId"] = project_id
            thread = client.call("thread/start", params)["thread"]
            self._verify_target(thread, path, thread["id"])
            if project_id is not None and thread.get("projectId") != project_id:
                raise RuntimeError("Codex did not associate the new session with the requested project")
            client.call("thread/name/set", {"threadId": thread["id"], "name": title})
            self._new_sessions[thread["id"]] = {**thread, "name": title}
            return thread["id"]

    def _verify_target(self, thread, path, session):
        if thread["id"] != session or self._path(thread["cwd"]) != path:
            raise RuntimeError("Codex returned a session outside the requested project")

    def session_title(self, project, session):
        with self._lock:
            thread = self._new_sessions.get(session) or self._client().call(
                "thread/read", {"threadId": session, "includeTurns": False})["thread"]
            self._verify_target(thread, self._path(project), session)
            return thread.get("name") or thread.get("preview") or session

    def _received_turn(self, client, session, text):
        marker = text.partition("\n")[0]
        if not MESSAGE_MARKER.fullmatch(marker):
            return None

        def matching_turn(turns):
            for turn in turns:
                if any(entry["text"].partition("\n")[0] == marker
                       for item in turn["items"] if item["type"] == "userMessage"
                       for entry in item["content"] if entry["type"] == "text"):
                    return turn["id"]
            return None

        turns = self._pages(client, "thread/turns/list", {"threadId": session, "itemsView": "full"})
        try:
            return matching_turn(turns)
        except _RPCError as error:
            if error.code != -32601:
                raise
            history = client.call("thread/read", {"threadId": session, "includeTurns": True})["thread"]["turns"]
            return matching_turn(history)

    def deliver(self, project, session, text):
        return self._start_turn(project, session, text, True)

    @staticmethod
    def _external_turn(thread):
        # A separate App Server can report notLoaded while the desktop owns the
        # writer. Read only lifecycle events from this thread's own native journal.
        if not thread.get("path"):
            return None
        active = None
        with Path(thread["path"]).open("rb") as journal:
            for line in journal:
                if b'"event_msg"' not in line or not line.endswith(b"\n"):
                    continue
                if not any(k in line for k in (b'"task_started"', b'"task_complete"', b'"turn_aborted"')):
                    continue
                event = json.loads(line)
                if event.get("type") != "event_msg":
                    continue
                data = event["payload"]
                if data.get("type") == "task_started":
                    active = data.get("turn_id")
                elif data.get("type") in {"task_complete", "turn_aborted"} and data.get("turn_id") == active:
                    active = None
        return active

    def interrupt(self, project, session, expected):
        with self._lock:
            client = self._client()

            def read():
                thread = client.call("thread/read", {"threadId": session, "includeTurns": True})["thread"]
                self._verify_target(thread, self._path(project), session)
                return thread

            thread = read()
            active = next((t["id"] for t in reversed(thread["turns"]) if t["status"] == "inProgress"), None)
            owned = client.running.get(session)
            turn = owned or self._external_turn(thread) or active
            if not turn:
                return {"status": "unknown" if thread.get("status", {}).get("type") == "active" else "idle"}
            if expected and turn != expected:
                return {"status": "unmatched"}
            if not owned:
                # Independent stdio clients can read stale turns but cannot control the live writer.
                return {"status": "manual", "detail": "当前生成由其他 Codex 客户端运行。"}
            client.interrupt_watch[turn] = None
            try:
                try:
                    client.call("turn/interrupt", {"threadId": session, "turnId": turn})
                except _RPCError as exc:
                    if not any(x in str(exc).lower() for x in ("not found", "not loaded", "no active", "not running")):
                        raise
                    state = client.interrupt_watch[turn] or next(
                        (t["status"] for t in read()["turns"] if t["id"] == turn), None)
                    if state == "completed":
                        return {"status": "finished"}
                    if client.interrupt_watch[turn] == "interrupted":
                        return {"status": "stopped", "stopped_receipts": [turn]}
                    return {"status": "unknown"}
                for _ in range(35):
                    state = client.interrupt_watch[turn] or next(
                        (t["status"] for t in reversed(read()["turns"]) if t["id"] == turn), None)
                    if state == "interrupted":
                        return {"status": "stopped", "stopped_receipts": [turn]}
                    if state == "completed":
                        return {"status": "finished"}
                    time.sleep(.12)
                return {"status": "unknown"}
            finally:
                client.interrupt_watch.pop(turn, None)

    def start_chat(self, project, session, text, request):
        return self._start_turn(project, session, text, False)

    def chat_reply(self, project, session, cursor, text):
        with self._lock:
            client = self._client()
            thread = client.call("thread/read", {"threadId": session, "includeTurns": True})["thread"]
            self._verify_target(thread, self._path(project), session)
            turn = next((t for t in thread["turns"] if t["id"] == cursor), None)
            if not turn or turn["status"] == "inProgress":
                return None
            client.web_sessions.discard(session)
            needed_approval = cursor in client.declined_turns
            client.declined_turns.discard(cursor)
            if turn["status"] != "completed":
                raise RuntimeError(f"Codex 回合未完成：{turn['status']}")
            for item in reversed(turn["items"]):
                if item["type"] == "agentMessage" and item.get("phase") != "commentary" and item.get("text"):
                    if needed_approval:
                        return {"answer": item["text"], "notice": "本轮有操作需要确认，请打开 Codex 原聊天继续处理。"}
                    return item["text"]
            raise RuntimeError("Codex 已结束本轮，请在原聊天查看审批或错误。")

    def _start_turn(self, project, session, text, collaboration):
        path = self._path(project)
        params = {"threadId": session}
        with self._lock:
            client = self._client()
            try:
                thread = self._new_sessions.get(session)
                fresh = thread is not None
                if not fresh:
                    thread = client.call("thread/read", {**params, "includeTurns": False})["thread"]
                self._verify_target(thread, path, session)
                received = self._received_turn(client, session, text) if collaboration else None
                if received:
                    self._new_sessions.pop(session, None)
                    return received
                if thread.get("status", {}).get("type") == "active":
                    raise RetryLater("Codex is still running this session")
                if not fresh:
                    thread = client.call("thread/resume", {**params, "excludeTurns": True})["thread"]
                    self._verify_target(thread, path, session)
                    if thread.get("status", {}).get("type") == "active":
                        raise RetryLater("Codex is still running this session")
                try:
                    if not collaboration:
                        client.web_sessions.add(session)
                    started = client.call("turn/start", {**params, "input": [{"type": "text", "text": text}]})
                except RetryLater as exc:
                    if collaboration:
                        raise
                    raise Unconfirmed("Codex 未返回回合编号，请在原聊天核对。") from exc
                self._new_sessions.pop(session, None)
                return started["turn"]["id"]
            except _RPCError as error:
                if any(phrase in str(error).lower() for phrase in (
                    "already has an active writer", "already has an active turn", "turn is already in progress",
                )):
                    raise RetryLater(f"{error}. Close or release the original session before retrying") from error
                raise
