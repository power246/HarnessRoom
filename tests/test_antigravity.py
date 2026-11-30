import json
import shutil
import sqlite3
import threading
import unittest
from contextlib import closing
from http.server import HTTPServer
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from harnessroom.adapters import RetryLater
from harnessroom.adapters.antigravity import AntigravityAdapter
from integrations.antigravity.sidecar import AgentError, Handler, Sidecar


class AntigravityTests(unittest.TestCase):
    project_id = "b53b2a97-4c53-481f-8f9a-39368375d4bb"
    session = "713862b9-43bd-4378-8bd4-07d44196b122"

    def setUp(self):
        self.home = Path(__file__).resolve().parents[1] / ".harnessroom" / f"test-agy-{uuid4().hex}"
        self.home.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.home)
        self.project = self.home / "workspace"
        self.project.mkdir()
        self.data = self.home / "sidecar_data" / "test" / "data"
        self.data.mkdir(parents=True)
        self.summaries = self.home / "conversation_summaries.db"
        self.adapter = AntigravityAdapter(self.home, [
            {"path": self.project, "project_id": self.project_id, "sidecar": "test"},
        ])
        with closing(sqlite3.connect(self.summaries)) as db, db:
            db.executescript("""
            CREATE TABLE conversation_summaries (
                conversation_id TEXT, title TEXT, preview TEXT, project_id TEXT,
                parent_conversation_id TEXT, killed INTEGER, last_modified_time TEXT,
                not_fully_idle INTEGER
            );
            """)
            db.execute("INSERT INTO conversation_summaries VALUES (?,?,?,?,'',0,'0',0)",
                       (self.session, "Native title", "first prompt", self.project_id))
        self.server = self.enterContext(HTTPServer(("127.0.0.1", 0), Handler))
        self.server.token = "test-token-only-trusted-by-local-fixture"
        self.server.sidecar = Sidecar(["agentapi"], self.data, self.project_id, self.summaries)
        (self.data / "harnessroom.json").write_text(json.dumps({
            "port": self.server.server_port,
            "project_id": self.project_id,
            "token": self.server.token,
        }), encoding="utf-8")
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def test_automatic_assignment_waits_for_a_working_new_chat(self):
        with closing(sqlite3.connect(self.summaries)) as db, db:
            db.execute("ALTER TABLE conversation_summaries ADD COLUMN step_count INTEGER DEFAULT 2")
            db.execute("UPDATE conversation_summaries SET not_fully_idle=1")
        with self.assertRaises(RetryLater):
            self.adapter.check_new_worker(self.project, self.session)
        transcript = self.server.sidecar._transcript(self.session)
        transcript.parent.mkdir(parents=True)
        transcript.write_text('{"type":"USER_INPUT"}\n', encoding="utf8")
        with closing(sqlite3.connect(self.summaries)) as db, db:
            db.execute("UPDATE conversation_summaries SET not_fully_idle=0")
        with self.assertRaisesRegex(RuntimeError, "没有生成回复"):
            self.adapter.check_new_worker(self.project, self.session)
        transcript.write_text('{"source":"MODEL","type":"PLANNER_RESPONSE","content":"READY"}\n', encoding="utf8")
        self.adapter.check_new_worker(self.project, self.session)

    def test_deliver_keeps_literal_body_and_receipt_across_sidecar_restart(self):
        self.assertEqual(self.adapter.sessions(self.project)[0]["session"], self.session)
        message = '[HarnessRoom message 03e4c]\n请保留：(x & y) "quote"; %PATH% 😀'
        with patch.object(self.server.sidecar, "_cli", return_value={"success": True}) as cli:
            self.adapter.deliver(self.project, self.session, message)
            cli.assert_called_once_with("send-message", "--", self.session, message)
        self.server.sidecar = Sidecar(["agentapi"], self.data, self.project_id, self.summaries)
        with patch.object(self.server.sidecar, "_cli") as cli:
            self.adapter.deliver(self.project, self.session, message)
            cli.assert_not_called()

    def test_native_rejection_retries_and_native_event_recognizes_receipt(self):
        message = "[HarnessRoom message 249df1]\nsecond prompt"
        with patch.object(self.server.sidecar, "_cli",
                          side_effect=[AgentError("native conversation busy", 409), {}]) as cli:
            with self.assertRaisesRegex(RetryLater, "busy"):
                self.adapter.deliver(self.project, self.session, message)
            self.adapter.deliver(self.project, self.session, message)
            self.assertEqual(cli.call_count, 2)
        new_message = "[HarnessRoom message 249df2]\naccepted before local receipt"
        event = {"payload": {"sendMessage": {"recipientId": self.session, "content": new_message}}}
        self.server.sidecar.events.mkdir()
        (self.server.sidecar.events / "native-receipt.json").write_text(json.dumps(event), encoding="utf-8")
        with patch.object(self.server.sidecar, "_cli") as cli:
            self.adapter.deliver(self.project, self.session, new_message)
            cli.assert_not_called()

    def test_create_uses_the_correlated_native_event(self):
        self.server.sidecar.events.mkdir()

        def create_native(*args):
            event = {"payload": {"newConversation": {
                "prompt": args[-1], "conversationId": self.session,
            }}}
            (self.server.sidecar.events / "actual-event.json").write_text(json.dumps(event), encoding="utf-8")
            return {"success": True}

        with patch.object(self.server.sidecar, "_cli", side_effect=create_native) as cli:
            self.assertEqual(self.adapter.create_session(self.project, "Native title"), self.session)
            self.assertEqual(cli.call_args.args[:3], ("new-conversation", "--title=Native title", "--"))
