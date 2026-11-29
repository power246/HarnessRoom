import json
import os
import re
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener
from uuid import UUID

from . import RetryLater


class AntigravityAdapter:
    """Route established Antigravity projects through their enabled app sidecars."""

    name = "antigravity"

    def __init__(self, agent_home, projects):
        self.agent_home = Path(agent_home).expanduser().resolve()
        self._projects = {}
        for row in projects:
            folder = self._path(row["path"])
            sidecar = row["sidecar"]
            if not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)?", sidecar) or {".", ".."}.intersection(sidecar.split("/")):
                raise ValueError("Antigravity sidecar must be a sidecar ID or a plugin/sidecar ID")
            if folder in self._projects:
                raise ValueError(f"An Antigravity project is already mapped to {folder}")
            self._projects[folder] = {
                "project": str(folder),
                "label": row.get("label", folder.name),
                "project_id": str(UUID(row["project_id"])),
                "sidecar": sidecar,
            }
        self.opener = build_opener(ProxyHandler({}))

    @staticmethod
    def _path(path):
        folder = Path(path).expanduser()
        if not folder.is_absolute():
            raise RuntimeError("Antigravity projects require an absolute working directory")
        return folder.resolve()

    def _project(self, project):
        folder = self._path(project)
        try:
            return self._projects[folder]
        except KeyError as exc:
            raise RuntimeError(
                f"Create or select {folder} in the Antigravity desktop project picker, "
                "then configure its native project ID and enabled HarnessRoom sidecar."
            ) from exc

    def projects(self):
        return [project.copy() for project in self._projects.values()]

    def create_project(self, path, label=None):
        project = self._project(path)
        self._call(project, "status")
        return project["project"]

    def sessions(self, project):
        result = self._call(self._project(project), "sessions").get("sessions")
        if not isinstance(result, list):
            raise RuntimeError("Antigravity sidecar returned an invalid session list")
        return result

    def _call(self, project, operation, **data):
        sidecar = project["sidecar"]
        beacon = self.agent_home / "sidecar_data" / sidecar / "data" / "harnessroom.json"
        try:
            endpoint = json.loads(beacon.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RetryLater(f"Start Antigravity with the {sidecar} sidecar enabled.") from exc
        if not isinstance(endpoint, dict) or endpoint.get("project_id") != project["project_id"]:
            raise RuntimeError(f"Antigravity sidecar {sidecar} belongs to a different native project")
        port = endpoint.get("port")
        token = endpoint.get("token")
        if type(port) is not int or not 0 < port <= 65535 or not isinstance(token, str) or len(token) < 24:
            raise RuntimeError(f"Antigravity sidecar {sidecar} did not publish a valid endpoint")
        request = Request(
            f"http://127.0.0.1:{port}/{operation}",
            data=json.dumps(data).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        )
        try:
            with self.opener.open(request, timeout=40) as response:
                result = json.load(response)
        except HTTPError as exc:
            try:
                detail = json.load(exc).get("error", f"HTTP {exc.code}")
            except (AttributeError, ValueError):
                detail = f"HTTP {exc.code}"
            error = RetryLater if exc.code in {409, 503} else RuntimeError
            raise error(f"Antigravity sidecar: {detail}") from exc
        except (OSError, URLError) as exc:
            raise RetryLater(f"Antigravity sidecar {sidecar} is unavailable.") from exc
        if not isinstance(result, dict):
            raise RuntimeError("Antigravity sidecar returned invalid data")
        return result

    def create_session(self, project, title):
        result = self._call(self._project(project), "create", title=title)
        try:
            return str(UUID(result["session"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError("Antigravity did not return a native conversation ID") from exc

    def deliver(self, project, session, text):
        binding = self._project(project)
        if self._call(binding, "deliver", session=session, text=text).get("accepted") is not True:
            raise RuntimeError("Antigravity did not acknowledge the message")

    def start_chat(self, project, session, text, request):
        return self._call(self._project(project), "chat", session=session, text=text, request=request)["cursor"]

    def chat_reply(self, project, session, cursor, text):
        return self._call(self._project(project), "chat-reply", session=session, text=text, request=cursor)["answer"]

    def interrupt(self, project, session, expected):
        binding = self._project(project)
        session = str(UUID(session))
        with closing(sqlite3.connect((self.agent_home / "conversation_summaries.db").as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("""SELECT not_fully_idle FROM conversation_summaries WHERE conversation_id=?
                    AND project_id=? AND parent_conversation_id='' AND NOT killed""",
                             (session, binding["project_id"])).fetchone()
        if not row:
            raise ValueError("这条 Antigravity 聊天不在所选项目里。")
        if not row[0]:
            return {"status": "idle"}
        if expected:
            # The accessible control is session-scoped, with no compare-and-interrupt operation.
            return {"status": "unmatched"}
        if os.name != "nt":
            return {"status": "manual"}
        receipt = self._current_web_receipt(binding, session, require_unanswered=True)
        helper = Path(__file__).with_name("antigravity-stop.ps1")
        try:
            result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-File",
                                     str(helper), "-Session", session], capture_output=True, timeout=30,
                                    creationflags=subprocess.CREATE_NO_WINDOW)
        except subprocess.TimeoutExpired:
            return {"status": "unknown"}
        status = result.stdout.strip().decode("ascii", errors="replace")
        if result.returncode or status not in {"manual", "unknown", "stopped"}:
            return {"status": "unknown"}
        receipts = [receipt] if status == "stopped" and receipt and receipt == self._current_web_receipt(binding, session) else []
        return {"status": status, "stopped_receipts": receipts}

    def _current_web_receipt(self, binding, session, require_unanswered=False):
        # Only correlate the single sidecar input following the receipt's byte offset.
        path = self.agent_home / "sidecar_data" / binding["sidecar"] / "data" / "harnessroom-receipts.sqlite3"
        transcript = self.agent_home / "brain" / session / ".system_generated/logs/transcript_full.jsonl"
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                row = db.execute("SELECT request,offset FROM web_offsets WHERE session=? ORDER BY rowid DESC LIMIT 1",
                                 (session,)).fetchone()
            if row:
                has_input = False
                with transcript.open("rb") as file:
                    file.seek(row[1])
                    for line in file:
                        if not line.endswith(b"\n"):
                            return None
                        step = json.loads(line)
                        source = step.get("source")
                        if source == "USER":
                            return None
                        if source == "SYSTEM" and "\n[Message] timestamp=" in step.get("content", ""):
                            if has_input:
                                return None
                            has_input = True
                        if (require_unanswered and source == "MODEL" and step.get("type") == "PLANNER_RESPONSE"
                                and step.get("content") and not step.get("tool_calls")):
                            return None
                if has_input:
                    return row[0]
        except (sqlite3.Error, OSError, ValueError):
            pass
        return None

    @staticmethod
    def prompt_help(message):
        common = {"room": message["room"], "task": message["task"]}
        reply = dict(room=message["room"], reply_to=message["id"], text="REPLY")
        done = dict(common, outcome="complete", text="RESULT")
        lines = [
            "Use the native HarnessRoom MCP tool mcp_harnessroom_harnessroom. "
            "If it is loaded lazily, invoke call_mcp_tool with ServerName and ToolName both harnessroom.",
            "The MCP server supplies your native sender and project. Use an operation and its arguments object.",
            "Read room participants: " + json.dumps({"operation": "room", "arguments": {"room": message["room"]}}),
            "Use post with mentions to ask several members, search with query, or history with message.",
            "Reply if a sender needs an answer: " + json.dumps({"operation": "post", "arguments": reply}),
        ]
        if message["kind"] == "dispatch":
            lines.extend([
                "Record a local user's decision using decision with room, task, and text.",
                "Return finished work to the task initiator: " + json.dumps({"operation": "deliver", "arguments": done}),
            ])
        return lines
