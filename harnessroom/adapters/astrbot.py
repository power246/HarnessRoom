"""AstrBot's native ChatUI projects, WebChat sessions, and detached chat runs."""

import http.client
import json
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

from . import RetryLater, Unconfirmed


class _Unauthorized(RuntimeError):
    pass


class AstrBotAdapter:
    """Operate in the same Dashboard account that can reopen the WebChat sessions."""

    name = "astrbot"

    def __init__(self, url, *, credentials_file=None, token_file=None):
        address = urlsplit(url)
        if (
            address.scheme != "http" or address.hostname not in {"127.0.0.1", "::1", "localhost"}
            or address.username or address.password or address.path.rstrip("/")
            or address.query or address.fragment
        ):
            raise ValueError("AstrBot requires a loopback Dashboard HTTP URL.")
        if bool(credentials_file) == bool(token_file):
            raise ValueError("Configure one of AstrBot credentials_file or token_file.")
        self.host = address.hostname
        self.port = address.port
        self.credentials_file = Path(credentials_file).expanduser() if credentials_file else None
        self.token_file = Path(token_file).expanduser() if token_file else None
        self._token = None
        self.selected_projects = {}

    @contextmanager
    def _http(self, method, route, body=None, token=None):
        connection = http.client.HTTPConnection(self.host, self.port, timeout=15)
        headers = {}
        payload = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            connection.request(method, route, payload, headers)
            response = connection.getresponse()
            if response.status == 401:
                raise _Unauthorized("AstrBot rejected the Dashboard credentials.")
            if response.status >= 500:
                raise RetryLater(f"AstrBot Dashboard is unavailable (HTTP {response.status}).")
            if response.status >= 400:
                raise RuntimeError(f"AstrBot rejected the Dashboard request (HTTP {response.status}).")
            yield response
        except (OSError, http.client.HTTPException) as exc:
            raise RetryLater("Cannot reach the local AstrBot Dashboard.") from exc
        finally:
            connection.close()

    @staticmethod
    def _data(response):
        try:
            value = json.load(response)
        except ValueError as exc:
            raise RuntimeError("AstrBot did not return a Dashboard JSON response.") from exc
        if not isinstance(value, dict) or value.get("status") != "ok":
            message = value.get("message") if isinstance(value, dict) else None
            raise RuntimeError(f"AstrBot Dashboard request failed: {message or 'unexpected response'}.")
        return value.get("data")

    def _auth_token(self):
        if self.token_file:
            token = self.token_file.read_text(encoding="utf-8-sig").strip()
            if not token or "\n" in token or "\r" in token:
                raise RuntimeError("AstrBot token_file must contain a Dashboard session token.")
            return token
        if not self._token:
            try:
                credentials = json.loads(self.credentials_file.read_text(encoding="utf-8-sig"))
                username, password = credentials["username"], credentials["password"]
            except (TypeError, ValueError, KeyError) as exc:
                raise RuntimeError("AstrBot credentials_file needs a username and password.") from exc
            if not isinstance(username, str) or not isinstance(password, str) or not username or not password:
                raise RuntimeError("AstrBot credentials_file needs a username and password.")
            with self._http("POST", "/api/auth/login", {"username": username, "password": password}) as response:
                account = self._data(response)
            self._token = account.get("token") if isinstance(account, dict) else None
            if not self._token:
                raise RuntimeError("Log in to the AstrBot Dashboard and finish account setup.")
        return self._token

    @contextmanager
    def _authorized(self, method, route, body=None):
        for attempt in range(2):
            token = self._auth_token()
            try:
                with self._http(method, f"/api/v1{route}", body, token) as response:
                    yield response
                return
            except _Unauthorized:
                if attempt or self.token_file:
                    raise
                self._token = None

    def _request(self, method, route, body=None):
        with self._authorized(method, route, body) as response:
            return self._data(response)

    @staticmethod
    def _path(path):
        candidate = Path(path).expanduser()
        if not candidate.is_absolute():
            raise ValueError("AstrBot requires an absolute project directory.")
        return candidate.resolve()

    def projects(self):
        return [
            {
                "project": str(self._path(row["resolved_workspace_path"])),
                "label": row["title"],
                "project_id": row["project_id"],
            }
            for row in self._request("GET", "/chat/projects")
            if row.get("workspace_type") == "custom" and row.get("resolved_workspace_path")
        ]

    def _find_project(self, path):
        matches = [row for row in self.projects() if self._path(row["project"]) == path]
        selected = self.selected_projects.get(path)
        if selected:
            for row in matches:
                if row["project_id"] == selected:
                    return row
            raise RuntimeError("原先选定的 ChatUI 项目已更改，请重新连接。")
        if len(matches) > 1:
            raise RuntimeError("Several AstrBot ChatUI projects use this directory; keep one mapping.")
        return matches[0] if matches else None

    def _need_project(self, project):
        found = self._find_project(self._path(project))
        if not found:
            raise RuntimeError("AstrBot project not found. Associate this directory with a ChatUI project.")
        return found

    def create_project(self, path, label=None):
        path = self._path(path)
        if not path.is_dir():
            raise ValueError("AstrBot requires an existing project directory.")
        if not self._find_project(path):
            self._request(
                "POST", "/chat/projects",
                {"title": label or path.name, "workspace_type": "custom", "workspace_path": str(path)},
            )
        return str(path)

    def sessions(self, project):
        project_id = quote(self._need_project(project)["project_id"], safe="")
        return [
            {"session": row["session_id"], "title": row.get("display_name") or row["session_id"]}
            for row in self._request("GET", f"/chat/projects/{project_id}/sessions")
            if row.get("platform_id") == "webchat"
        ]

    def create_session(self, project, title):
        return self.create_tracked(project, title, lambda _: None)

    def create_tracked(self, project, title, record):
        project_id = quote(self._need_project(project)["project_id"], safe="")
        session = self._request("GET", "/chat/sessions/new?platform_id=webchat")["session_id"]
        record(session)
        session_uri = quote(session, safe="")
        self._request("PATCH", f"/chat/sessions/{session_uri}", {"display_name": title})
        self._request("POST", f"/chat/projects/{project_id}/sessions/{session_uri}")
        return session

    def session_folder(self, session):
        details = self.session_details(session, page_size=1)
        if (details.get("session") or {}).get("platform_id") != "webchat":
            raise RuntimeError("请选择 ChatUI 的原生聊天。")
        current = (details.get("project") or {}).get("project_id")
        if not current:
            return None
        for row in self.projects():
            if row["project_id"] == current:
                return row["project"]
        raise ValueError("该聊天的原项目没有可匹配的本机目录。")

    def rename_session(self, session, title):
        self._request("PATCH", f"/chat/sessions/{quote(session, safe='')}", {"display_name": title})

    def group_session(self, project, session, assist):
        target = self._need_project(project)["project_id"]
        if not any(r["session"] == session for r in self.sessions(project)):
            source = self.session_folder(session)
            if source and self._path(source) != self._path(project):
                raise ValueError("聊天的工作目录已改变，请重新选择。")
            self._request("POST", f"/chat/projects/{quote(target, safe='')}/sessions/{quote(session, safe='')}")
            if not any(r["session"] == session for r in self.sessions(project)):
                raise ValueError("ChatUI 项目还没有列出这条聊天。")
        return "grouped", "已在 ChatUI 的项目聊天列表中找到。"

    def session_details(self, session, *, page=1, page_size=100):
        query = urlencode({"page": page, "page_size": page_size})
        return self._request("GET", f"/chat/sessions/{quote(session, safe='')}?{query}")

    @staticmethod
    def _saved_message(history, marker):
        for record in history:
            content = record.get("content")
            if isinstance(content, str):
                content = json.loads(content)
            if isinstance(content, dict) and content.get("type") == "user":
                for part in content.get("message") or []:
                    if isinstance(part, dict) and part.get("text", "").partition("\n")[0] == marker:
                        return record
        return None

    def deliver(self, project, session, text):
        project_id = self._need_project(project)["project_id"]
        marker = text.partition("\n")[0]
        page = 1
        while True:
            details = self.session_details(session, page=page)
            if (
                (details.get("project") or {}).get("project_id") != project_id
                or (details.get("session") or {}).get("platform_id") != "webchat"
            ):
                raise RuntimeError("The native WebChat session does not belong to this AstrBot project.")
            saved = self._saved_message(details.get("history", []), marker)
            if saved is not None:
                return saved.get("llm_checkpoint_id")
            if details.get("active_runs") or details.get("is_running"):
                raise RetryLater("AstrBot WebChat still has an active turn.")
            if not details.get("has_more"):
                break
            page += 1

        return self._submit(session, text)

    def start_chat(self, project, session, text, request):
        details = self.session_details(session)
        if ((details.get("project") or {}).get("project_id") != self._need_project(project)["project_id"]
                or (details.get("session") or {}).get("platform_id") != "webchat"):
            raise ValueError("这条 AstrBot 聊天不在所选项目里。")
        if details.get("active_runs") or details.get("is_running"):
            raise RetryLater("AstrBot 正在回答上一条消息。")
        return self._submit(session, text)

    def _submit(self, session, text):
        try:
            with self._authorized("POST", "/chat", {"session_id": session, "message": text}) as response:
                confirmed = False
                for line in response:
                    if not line.startswith(b"data:"):
                        continue
                    event = json.loads(line[5:])
                    if event.get("type") == "session_id":
                        confirmed = event.get("session_id") == session
                    elif confirmed and event.get("type") == "user_message_saved":
                        saved = event["data"]
                        if saved.get("llm_checkpoint_id") and saved.get("id"):
                            return {"user": saved["id"], "checkpoint": saved["llm_checkpoint_id"]}
                        break
        except (RetryLater, ValueError) as exc:
            raise Unconfirmed("AstrBot 的发送回执中断，请在原聊天核对。") from exc
        raise Unconfirmed("AstrBot 未返回这次提问的编号，请在原聊天核对。")

    def interrupt(self, project, session, expected):
        if not any(row["session"] == session for row in self.sessions(project)):
            raise ValueError("这条 AstrBot 聊天不在所选项目里。")
        return self._request("POST", "/plugins/extensions/harnessroom/stop",
                             {"session": session, "expected": expected, "project": str(project)})

    def chat_reply(self, project, session, cursor, text):
        if not isinstance(cursor, dict) or not {"user", "checkpoint"} <= cursor.keys():
            raise ValueError("缺少这轮 AstrBot 提问的回执，请在原聊天核对。")
        page = 1
        while True:
            details = self.session_details(session, page=page)
            batch = details["history"]
            for row in reversed(batch):
                if row.get("llm_checkpoint_id") != cursor["checkpoint"] or row["id"] <= cursor["user"]:
                    continue
                content = row["content"]
                if isinstance(content, str):
                    content = json.loads(content)
                if content.get("type") == "bot":
                    body = "".join(part["text"] for part in content.get(
                        "message", []) if part.get("type") == "plain")
                    if body:
                        return body
            if not details.get("has_more") or any(r["id"] <= cursor["user"] for r in batch):
                if not details.get("is_running") and not details.get("active_runs"):
                    raise RuntimeError("AstrBot 还没有保存本轮的文字答复。")
                return None
            page += 1

    @staticmethod
    def prompt_help(message):
        room = message["room"]
        task = message["task"]

        def tool(operation, arguments):
            return f"harnessroom(operation={operation!r}, arguments={json.dumps(arguments)})"

        lines = [
            "Use the native harnessroom tool in this AstrBot WebChat session.",
            "Find the room's native participants and correspondence:",
            tool("room", {"room": room}),
            "Reply if the sender needs an answer. Replace REPLY with your answer:",
            tool("post", {"room": room, "reply_to": message["id"], "text": "REPLY"}),
        ]
        if message["kind"] == "dispatch":
            lines.extend([
                "Ask questions directly with send and the relevant participant's native address.",
                "For a decision given directly in this chat, record it with decision.",
                tool("decision", {"room": room, "task": task, "text": "USER DECISION"}),
                "Send completed work to your direct initiator with deliver. Replace RESULT and choose the outcome:",
                tool("deliver", {"room": room, "task": task, "outcome": "complete", "text": "RESULT"}),
            ])
        if message["kind"] == "delivery":
            lines.append("Use the delivery to continue your work in this original session.")
        return lines
