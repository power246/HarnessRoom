"""DeepSeek Harness through its local AstrBot ingress and native workspace index."""

import hashlib
import http.client
import json
import os
import re
import uuid
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from . import RetryLater, Unconfirmed


_BINDING_PREFIX = "harnessroom:FriendMessage:"
_SENDER = "harnessroom"
_MESSAGE_MARKER = re.compile(r"\[HarnessRoom message [0-9a-f]+\]")


def _read_object(path, *, optional=False):
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError as exc:
        if optional:
            return {}
        raise RetryLater(f"DSH is missing {path.name}. Start the profile with dsh-astrbot-ingress.") from exc
    except (OSError, ValueError) as exc:
        raise RetryLater(f"Cannot read DSH's {path.name} yet.") from exc
    if not isinstance(value, dict):
        raise RuntimeError(f"DSH returned an unexpected format in {path.name}.")
    return value


def _path_key(path):
    return os.path.normcase(os.path.normpath(path))


def _projection(rows, key):
    return rows.get(key, {}).get("val")


class DshAdapter:
    """Use a running DSH desktop or web profile. Serialize calls to this adapter."""

    name = "dsh"

    def __init__(self, home: str | Path):
        self.home = Path(home).expanduser().resolve()
        self._blank_attempts: dict[str, str] = {}

    def _registry(self):
        data = _read_object(self.home / "storages" / "workspace.json")
        state = data.get("global", {})
        table = data.get("tables", {}).get("workspaces")
        if not isinstance(table, dict) or not isinstance(state.get("workspaceIds"), list):
            raise RuntimeError("The DSH workspace index has an unsupported format.")
        rows = [(key, table[key]) for key in state["workspaceIds"] if key in table]
        return rows, set(state.get("archivedSessionIds", []))

    def _workspace(self, project):
        if not Path(project).is_absolute():
            raise RuntimeError("A DSH project must be an absolute folder path.")
        rows, archived = self._registry()
        match = next((row for _, row in rows if _path_key(row["path"]) == _path_key(project)), None)
        if match is None:
            raise RuntimeError("DSH project is not registered. Use create-session with its absolute folder path.")
        return match, archived

    def projects(self):
        rows, _ = self._registry()
        return [
            {"project": row["path"], "label": row["title"], "workspace_id": key}
            for key, row in rows
        ]

    def _projections(self, session):
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", session):
            raise RuntimeError("Invalid DSH session ID.")
        cache = self.home / "storages" / "session_projcache" / "sessions"
        item = _read_object(cache / f"{session}.json", optional=True)
        return item.get("record", item).get("rows", {})

    def _bindings(self):
        data = _read_object(self.home / "dsh-astrbot-ingress" / "sessions.json", optional=True)
        return {
            row["sessionId"]: binding
            for binding, row in data.items()
            if binding.startswith(_BINDING_PREFIX) and isinstance(row, dict) and isinstance(row.get("sessionId"), str)
        }

    def sessions(self, project):
        workspace, archived = self._workspace(project)
        bindings = self._bindings()
        sessions = []
        for session in workspace["sessionIds"]:
            if session in archived:
                continue
            rows = self._projections(session)
            metadata = _projection(rows, "sessionListMetadata") or {}
            if (not rows or metadata.get("blank")) and session not in bindings:
                continue
            title = _projection(rows, "title")
            if isinstance(title, dict):
                title = title.get("title")
            first = (_projection(rows, "titleInput") or {}).get("first") or {}
            sessions.append({"session": session, "title": title or session, "summary": first.get("text", "")[:160]})
        return sessions

    @contextmanager
    def _request(self, path, payload=None, beacon_file="astrbot-ingress.json"):
        beacon = _read_object(self.home / beacon_file)
        url = urlsplit(beacon.get("url", ""))
        token = beacon.get("token")
        if (url.scheme != "http" or url.hostname not in {"127.0.0.1", "::1", "localhost"}
                or url.username or url.password or url.query or url.fragment or url.path.strip("/")
                or not isinstance(token, str) or not token):
            raise RuntimeError("DSH requires a loopback ingress URL and token in astrbot-ingress.json.")
        connection = http.client.HTTPConnection(url.hostname, url.port, timeout=12)
        headers = {"Authorization": f"Bearer {token}"}
        body = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        connected = False
        try:
            connection.connect()
            connected = True
            connection.request("GET" if body is None else "POST", path, body, headers)
            response = connection.getresponse()
            yield response
        except (OSError, http.client.HTTPException) as exc:
            if connected and path == "/prompt":
                raise Unconfirmed("DSH 的发送回执中断，请在原聊天核对。") from exc
            raise RetryLater("The local DSH desktop ingress is unavailable or timed out.") from exc
        finally:
            connection.close()

    @staticmethod
    def _json(response):
        try:
            value = json.load(response)
        except ValueError as exc:
            raise RuntimeError(f"DSH ingress returned invalid JSON (HTTP {response.status}).") from exc
        if not isinstance(value, dict):
            raise RuntimeError("DSH ingress returned an unexpected JSON response.")
        return value

    def _inbound(self, binding, text, receipt):
        payload = {"umo": binding, "senderId": _SENDER, "text": text}
        with self._request("/inbound", payload) as response:
            if response.status != 200:
                raise RuntimeError(f"DSH ingress rejected the request (HTTP {response.status}).")
            event = ""
            for raw in response:
                line = raw.decode("utf-8").rstrip("\r\n")
                if line.startswith("event: "):
                    event = line[7:]
                if not line.startswith("data: ") or event not in {"error", receipt, "done"}:
                    continue
                try:
                    data = json.loads(line[6:])
                except ValueError as exc:
                    raise RuntimeError("DSH ingress returned a malformed event.") from exc
                if event == "error":
                    raise RuntimeError(f"DSH ingress rejected the request: {data.get('message', 'unknown error')}")
                if event == receipt and data.get("sessionId") not in {None, "(none)"}:
                    return data["sessionId"]
                break
        raise RetryLater("DSH did not acknowledge a native session for this request.")

    def create_project(self, path, label=None):
        candidate = str(Path(path).expanduser().resolve())
        match = next((row for row in self.projects() if _path_key(row["project"]) == _path_key(candidate)), None)
        if match is not None:
            return match["project"]
        self._web_chat("/project", candidate, None, None)
        self._workspace(candidate)
        return candidate

    def session_folder(self, session):
        rows, archived = self._registry()
        matches = [r["path"] for _, r in rows if session in r["sessionIds"] and session not in archived]
        if len(matches) == 1:
            return matches[0]
        raise ValueError("DSH 的工作区清单里没有唯一对应的聊天。")

    def group_session(self, project, session, assist):
        if _path_key(self.session_folder(session)) != _path_key(project):
            raise ValueError("DSH 聊天的工作区已改变，请重新选择。")
        rows = self._projections(session)
        metadata = _projection(rows, "sessionListMetadata") or {}
        if not rows or metadata.get("blank"):
            return "native", "已加入 DSH 工作区。发送第一条消息后，可从桌面侧栏打开。"
        return "grouped", "已在 DSH 工作区的聊天列表中找到。"

    def create_session(self, project, title):
        return self.create_tracked(project, title, lambda _: None)

    def create_tracked(self, project, title, record):
        directory = Path(project)
        if not directory.is_absolute() or not directory.is_dir():
            raise RuntimeError("DSH session creation requires an existing absolute folder path.")
        if not title.strip() or len(title.splitlines()) != 1:
            raise RuntimeError("A DSH session title must be one nonempty line.")
        binding = _BINDING_PREFIX + uuid.uuid4().hex
        session = self._inbound(binding, f"ws {directory}", "done")
        record(session)
        try:
            renamed = self._inbound(binding, f"rename {title}", "done")
        except RuntimeError as exc:
            raise RuntimeError(f"DSH created session {session} but could not set its title: {exc}") from exc
        if renamed != session:
            raise RuntimeError(f"DSH created session {session} but acknowledged a different session for its title.")
        return session

    def rename_session(self, session, title):
        binding = self._bindings().get(session)
        if not binding or self._inbound(binding, f"rename {title}", "done") != session:
            raise RuntimeError("DSH 尚未确认原聊天的名称。")

    def _followup(self, session, text, marker):
        query = urlencode({"umo": "harnessroom:FriendMessage:relay", "sender": _SENDER})
        digest = hashlib.sha256(marker.encode("ascii")).digest()
        message_id = str(int.from_bytes(digest[:12], "big"))
        payload = {"sessionId": session, "messageId": message_id, "prompt": text}
        with self._request(f"/messenger/followup?{query}", payload) as response:
            value = self._json(response)
            if response.status == 404:
                return False
            if response.status == 200 and value.get("accepted") is True:
                return True
            error = str(value.get("error", f"HTTP {response.status}"))
            if "session/agent-busy" in error:
                raise RetryLater(f"DSH session is busy: {error}")
            raise RuntimeError(f"DSH rejected the follow-up: {error}")

    def _first_message_lines(self, session):
        rows = self._projections(session)
        first = (_projection(rows, "titleInput") or {}).get("first") or {}
        return first.get("text", "").splitlines()[:2]

    def _web_chat(self, operation, project, session, request, text=None):
        if not (self.home / "harnessroom-web.json").is_file():
            raise RuntimeError("请在 DSH 插件页启用新版 HarnessRoom，再点重试。")
        payload = dict(project=project, sessionId=session, requestId=request, text=text)
        with self._request(operation, payload, "harnessroom-web.json") as response:
            if response.status == 409:
                raise RetryLater("DSH 正在处理上一条消息。")
            if response.status == 504 and operation == "/prompt":
                raise Unconfirmed("DSH 未确认这次提问，请在原聊天核对。")
            result = self._json(response)
            if response.status >= 400:
                raise RuntimeError(result.get("error") or "DSH 拒绝了请求。")
            return result

    def start_chat(self, project, session, text, request):
        self._web_chat("/prompt", project, session, request, text)
        return request

    def chat_reply(self, project, session, cursor, text):
        return self._web_chat("/reply", project, session, cursor).get("answer")

    def interrupt(self, project, session, expected):
        return self._web_chat("/stop", project, session, expected)

    def deliver(self, project, session, text):
        workspace, archived = self._workspace(project)
        if session in archived or session not in workspace["sessionIds"]:
            raise RuntimeError("The target session is archived or does not belong to the specified DSH project.")
        marker = text.split("\n", 1)[0]
        if not _MESSAGE_MARKER.fullmatch(marker):
            raise RuntimeError("DSH delivery requires a HarnessRoom message marker on the first line.")
        if len(text.encode("utf-16-le")) > 8000:
            raise RuntimeError("DSH ingress accepts up to 4,000 UTF-16 units per message, including the HarnessRoom header.")
        if (self.home / "harnessroom-web.json").is_file():
            request = marker.removeprefix("[HarnessRoom message ").removesuffix("]")
            self._web_chat("/prompt", project, session, request, text)
            return request
        first_lines = self._first_message_lines(session)
        if self._blank_attempts.get(session) in first_lines:
            self._blank_attempts.pop(session, None)
        if marker in first_lines:
            return
        if session in self._blank_attempts:
            raise RetryLater("The first DSH prompt is awaiting confirmation in its native session history.")
        if self._followup(session, text, marker):
            return
        binding = self._bindings().get(session)
        if binding is None:
            raise RuntimeError("DSH could not find an active conversation. Start the session from DSH or create it in HarnessRoom.")
        with self._request("/binding?" + urlencode({"umo": binding})) as response:
            state = self._json(response)
        if state.get("sessionId") != session:
            raise RuntimeError("The DSH ingress binding no longer points to the requested session.")
        if self._inbound(binding, text, "ack") != session:
            raise RuntimeError("DSH acknowledged a different session; inspect the native conversation before retrying.")
        self._blank_attempts[session] = marker
