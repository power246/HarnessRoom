"""Expose Antigravity AgentAPI to one local HarnessRoom instance."""

import argparse
import hmac
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from uuid import UUID, uuid4


class AgentError(RuntimeError):
    def __init__(self, message, status=502, uncertain=False):
        super().__init__(message)
        self.status = status
        self.uncertain = uncertain


class Sidecar:
    def __init__(self, command, data_dir, project_id, summaries):
        self.command = command
        self.project_id = project_id
        self.summaries = summaries
        self.events = data_dir.parent / "events"
        self.receipts = data_dir / "harnessroom-receipts.sqlite3"
        with closing(sqlite3.connect(self.receipts)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS deliveries (session TEXT, marker TEXT, accepted INTEGER, "
                "PRIMARY KEY (session, marker))"
            )
            db.execute("CREATE TABLE IF NOT EXISTS web_offsets (session TEXT, request TEXT, offset INTEGER, PRIMARY KEY(session,request))")

    def _cli(self, *arguments):
        try:
            result = subprocess.run(
                [*self.command, *arguments], stdin=subprocess.DEVNULL, capture_output=True,
                encoding="utf-8", errors="replace", timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired as exc:
            raise AgentError("AgentAPI timed out after starting the request; check the native conversation.",
                             uncertain=True) from exc
        except OSError as exc:
            raise AgentError("Could not launch Antigravity AgentAPI.") from exc
        try:
            data = json.loads(result.stdout)
        except ValueError as exc:
            raise AgentError("AgentAPI did not return a JSON reply.", uncertain=True) from exc
        if not isinstance(data, dict):
            raise AgentError("AgentAPI returned unexpected data.", uncertain=True)
        detail = data.get("error")
        if result.returncode or detail:
            detail = detail if isinstance(detail, str) else "AgentAPI rejected the request."
            if any(fragment in detail.lower() for fragment in ("busy", "already running", "not idle", "in progress")):
                raise AgentError(detail, 409)
            raise AgentError(detail)
        return data

    def _query(self, query, params):
        try:
            with closing(sqlite3.connect(self.summaries.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
                db.row_factory = sqlite3.Row
                return db.execute(query, params).fetchall()
        except sqlite3.OperationalError as exc:
            raise AgentError("Antigravity's native conversation index is not ready.", 503) from exc

    def sessions(self):
        rows = self._query(
            "SELECT conversation_id AS session, title, preview AS summary FROM conversation_summaries "
            "WHERE project_id=? AND parent_conversation_id='' AND NOT killed ORDER BY last_modified_time DESC",
            (self.project_id,),
        )
        return {"sessions": [dict(row) for row in rows]}

    def _recent_events(self, operation):
        for event in sorted(self.events.glob("*.json"), reverse=True)[:12]:
            try:
                data = json.loads(event.read_text(encoding="utf-8"))
                payload = data["payload"].get(operation)
                if not data.get("error") and isinstance(payload, dict):
                    yield payload
            except (OSError, AttributeError, KeyError, TypeError, ValueError):
                continue

    def create(self, title):
        if not isinstance(title, str) or not title.strip() or len(title.splitlines()) != 1:
            raise ValueError("A native conversation title must be one nonempty line.")
        prompt = (f"[HarnessRoom initialization {uuid4().hex}]\n"
                  "This conversation was created for HarnessRoom. Reply READY and wait for a task.")
        self._cli("new-conversation", f"--title={title}", "--", prompt)
        for _ in range(20):
            for event in self._recent_events("newConversation"):
                try:
                    if event.get("prompt") == prompt:
                        return {"session": str(UUID(event["conversationId"]))}
                except (AttributeError, KeyError, TypeError, ValueError):
                    continue
            time.sleep(0.05)
        raise AgentError("AgentAPI accepted creation but did not publish its native conversation ID.")

    def deliver(self, session, text, request=None):
        session = str(UUID(session))
        marker = str(UUID(request)) if request else text.partition("\n")[0]
        if not request and not re.fullmatch(r"\[HarnessRoom message [a-f0-9]+\]", marker):
            raise ValueError("The first line must be a HarnessRoom message marker.")
        rows = self._query(
            "SELECT not_fully_idle FROM conversation_summaries "
            "WHERE conversation_id=? AND project_id=? AND parent_conversation_id='' AND NOT killed",
            (session, self.project_id),
        )
        if not rows:
            raise ValueError("The native session was not found in this Antigravity project.")
        with closing(sqlite3.connect(self.receipts)) as db:
            saved = db.execute(
                "SELECT accepted FROM deliveries WHERE session=? AND marker=?", (session, marker),
            ).fetchone()
            if saved and saved[0]:
                return {"accepted": True}
            if not request and any(event.get("recipientId") == session
                   and isinstance(event.get("content"), str)
                   and event["content"].partition("\n")[0] == marker
                   for event in self._recent_events("sendMessage")):
                return {"accepted": True}
            if saved:
                raise AgentError("Earlier delivery outcome is unknown; inspect the native conversation before replay.")
            if rows[0]["not_fully_idle"]:
                raise AgentError("Antigravity native conversation is busy.", 409)
            with db:
                if request:
                    transcript = self._transcript(session)
                    offset = transcript.stat().st_size if transcript.exists() else 0
                    db.execute("INSERT OR REPLACE INTO web_offsets VALUES (?,?,?)", (session, request, offset))
                db.execute("INSERT INTO deliveries VALUES (?,?,0)", (session, marker))
            try:
                self._cli("send-message", "--", session, text)
            except AgentError as exc:
                if not exc.uncertain:
                    with db:
                        db.execute("DELETE FROM deliveries WHERE session=? AND marker=?", (session, marker))
                raise
            with db:
                db.execute("UPDATE deliveries SET accepted=1 WHERE session=? AND marker=?", (session, marker))
        return {"accepted": True}

    def _transcript(self, session):
        return self.summaries.parent / "brain" / str(UUID(session)) / ".system_generated/logs/transcript_full.jsonl"

    def start_chat(self, session, text, request):
        self.deliver(session, text, request)
        return {"cursor": request}

    def chat_reply(self, session, text, request):
        with closing(sqlite3.connect(self.receipts)) as db:
            offset = db.execute("SELECT offset FROM web_offsets WHERE session=? AND request=?",
                                (session, request)).fetchone()
        if not offset:
            raise ValueError("找不到这次 Antigravity 提问。")
        state = self._query("SELECT not_fully_idle FROM conversation_summaries WHERE conversation_id=? AND project_id=?",
                            (session, self.project_id))
        if not state:
            raise ValueError("会话不在这个 Antigravity 项目。")
        path = self._transcript(session)
        if not path.exists():
            return {"answer": None}
        matched = False
        answer = None
        with path.open("rb") as file:
            file.seek(offset[0])
            for line in file:
                if not line.endswith(b"\n"):
                    break
                step = json.loads(line)
                body = step.get("content", "")
                incoming = step.get("source") == "SYSTEM" and "\n[Message] timestamp=" in body
                if incoming or step.get("source") == "USER":
                    if matched:
                        if answer:
                            return {"answer": answer}
                        raise ValueError("有其他消息进入这条聊天，请在 Antigravity 核对。")
                    matched = incoming and body.partition(
                        " content=")[2].removesuffix("\n</SYSTEM_MESSAGE>") == text
                elif matched and step.get("source") == "MODEL" and step.get("type") == "PLANNER_RESPONSE":
                    answer = body if body and not step.get("tool_calls") else None
        return {"answer": answer if not state[0]["not_fully_idle"] else None}


class Handler(BaseHTTPRequestHandler):
    def _json(self, status, result):
        reply = json.dumps(result, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def do_POST(self):
        supplied = self.headers.get("Authorization", "").encode()
        if not hmac.compare_digest(supplied, f"Bearer {self.server.token}".encode()):
            self._json(401, {"error": "Invalid local sidecar token"})
            return
        sidecar = self.server.sidecar
        if self.path == "/status":
            self._json(200, {"project_id": sidecar.project_id})
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 1_000_000:
                raise ValueError("Expected a JSON request of at most 1 MB.")
            data = json.loads(self.rfile.read(size))
            if self.path == "/sessions":
                result = sidecar.sessions()
            elif self.path == "/create":
                result = sidecar.create(data["title"])
            elif self.path == "/deliver":
                if not isinstance(data["session"], str) or not isinstance(data["text"], str):
                    raise ValueError("Session and text must be strings.")
                result = sidecar.deliver(data["session"], data["text"])
            elif self.path in ("/chat", "/chat-reply"):
                action = sidecar.start_chat if self.path == "/chat" else sidecar.chat_reply
                result = action(data["session"], data["text"], data["request"])
            else:
                self._json(404, {"error": "Unknown native operation"})
                return
        except (TypeError, KeyError, ValueError) as exc:
            self._json(400, {"error": str(exc)})
        except AgentError as exc:
            self._json(exc.status, {"error": str(exc)})
        except (OSError, sqlite3.Error):
            self._json(502, {"error": "Could not access the local Antigravity sidecar data or AgentAPI."})
        else:
            self._json(200, result)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--language-server", type=Path)
    options = parser.parse_args()
    if options.language_server:
        command = [str(options.language_server), "agentapi"]
    else:
        agy = shutil.which("agentapi")
        if not agy or Path(agy).suffix.lower() in {".bat", ".cmd"}:
            parser.error("Supply --language-server with the path to the Antigravity language server executable.")
        command = [agy]
    project_id = os.environ.get("ANTIGRAVITY_PROJECT_ID")
    data_directory = os.environ.get("ANTIGRAVITY_EXECUTABLE_DATA_DIR")
    if not (project_id and data_directory and os.environ.get("ANTIGRAVITY_LS_ADDRESS")):
        parser.error("Run as an enabled, project-bound Antigravity sidecar.")
    data_dir = Path(data_directory).resolve()
    sidecar_root = next((part for part in data_dir.parents if part.name == "sidecar_data"), None)
    if sidecar_root is None:
        parser.error("Antigravity's sidecar data directory was not found.")
    data_dir.mkdir(parents=True, exist_ok=True)
    sidecar = Sidecar(command, data_dir, str(UUID(project_id)), sidecar_root.parent / "conversation_summaries.db")
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        server.token = secrets.token_urlsafe(32)
        server.sidecar = sidecar
        beacon = data_dir / "harnessroom.json"
        staging = beacon.with_suffix(".tmp")
        staging.write_text(json.dumps({
            "port": server.server_port, "token": server.token, "project_id": sidecar.project_id,
        }), encoding="utf-8")
        staging.replace(beacon)
        server.serve_forever()


if __name__ == "__main__":
    main()
