import json
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from harnessroom.adapters import RetryLater
from harnessroom.adapters.astrbot import AstrBotAdapter
from harnessroom.adapters.codex import CodexAdapter
from harnessroom.bridge import Bridge
from harnessroom import mcp


class Native:
    def __init__(self, name, *sessions):
        self.name = name
        self.native_sessions = {session: session for session in sessions}
        self.turns = []
        self.error = None

    def sessions(self, project):
        return [{"session": key, "title": title} for key, title in self.native_sessions.items()]

    def create_session(self, project, title):
        session = f"new-{len(self.native_sessions)}"
        self.native_sessions[session] = title
        return session

    def deliver(self, project, session, text):
        if self.error:
            raise self.error
        self.turns.append((session, text))


class BridgeTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parents[1] / ".harnessroom" / f"test-{uuid4().hex}"
        self.root.mkdir(parents=True)
        database = self.root / "room.sqlite3"
        self.addCleanup(self.root.rmdir)
        self.addCleanup(database.unlink, missing_ok=True)
        self.codex = Native("codex", "owner", "frontend")
        self.dsh = Native("dsh", "backend")
        self.bridge = Bridge(database, [self.codex, self.dsh], allowed_project=self.root)
        self.project = str(self.root)
        self.room = self.bridge.create_room("shop", "订单列表", "codex:owner", self.project)["id"]
        self.front = self.assign("codex:owner", "codex:frontend", "前端")
        self.back = self.assign("codex:owner", "dsh:backend", "后端")

    def assign(self, sender, target, role):
        return self.bridge.dispatch(self.room, sender, target, self.project, role, f"实现{role}")["task"]

    def flush(self):
        while self.bridge.pump_one():
            pass

    def test_native_tool_binds_actor_and_checks_membership(self):
        def invoke(sender, operation, **args):
            return self.bridge.native_tool(sender, operation, args)

        result = invoke("dsh:backend", "post", room=self.room, text="hello")
        self.assertEqual(result["sender"], "dsh:backend")
        with self.assertRaisesRegex(ValueError, "member"):
            invoke("dsh:other", "room", room=self.room)
        with self.assertRaisesRegex(ValueError, "Unexpected"):
            self.bridge.native_tool("dsh:backend", "post", {
                "room": self.room, "text": "hello", "sender": "codex:owner",
            })

    def test_codex_mcp_takes_each_thread_from_host_metadata(self):
        config = {"allow_project": self.project}
        params = {"name": "harnessroom", "arguments": {"operation": "rooms", "arguments": {}}}
        with patch.object(mcp, "call", return_value=[]) as request:
            for thread in (str(uuid4()), str(uuid4())):
                mcp.invoke(config, None, {**params, "_meta": {"threadId": thread}})
                request.assert_called_with(config, "native-tool", {"sender": f"codex:{thread}", **params["arguments"]})
            with self.assertRaisesRegex(ValueError, "threadId"):
                mcp.invoke(config, None, params)
            mcp.invoke(config, "antigravity:bound", {**params, "_meta": {"threadId": thread}})
            request.assert_called_with(config, "native-tool", {"sender": "antigravity:bound", **params["arguments"]})

    def test_stop_checks_initiator_and_recipient_and_keeps_the_task(self):
        self.codex.deliver = Mock(return_value="native-turn")
        self.dsh.deliver = Mock(return_value="other-turn")
        self.flush()
        self.codex.interrupt = Mock(return_value={"status": "stopped", "stopped_receipts": ["native-turn"]})
        args = dict(room=self.room, task=self.front, target="codex:frontend", request=str(uuid4()))
        with self.assertRaisesRegex(ValueError, "自己"):
            self.bridge.native_tool("dsh:backend", "stop", args)
        with self.assertRaisesRegex(ValueError, "自己"):
            self.bridge.native_tool("codex:owner", "stop", {**args, "target": "dsh:backend"})
        self.codex.interrupt.assert_not_called()
        before = self.bridge.room(self.room, self.front)["tasks"]
        for _ in range(2):
            result = self.bridge.native_tool("codex:owner", "stop", args)
            self.assertEqual(result["status"], "stopped")
        self.codex.interrupt.assert_called_once_with(self.project, "frontend", "native-turn")
        self.assertEqual(self.bridge.room(self.room, self.front)["tasks"], before)

    def test_web_return_address_grants_no_stop_authority(self):
        dispatch = self.bridge.web.operate("dispatch", dict(room=self.room, sender="codex:owner",
                    target="dsh:backend", role="测试", text="检查"))
        with self.assertRaisesRegex(ValueError, "自己"):
            self.bridge.native_tool("codex:owner", "stop", dict(room=self.room, task=dispatch["task"], target="dsh:backend"))
        self.dsh.interrupt = Mock(return_value={"status": "idle"})
        self.bridge.web.operate("stop", dict(room=self.room, task=dispatch["task"], request=str(uuid4())))
        self.dsh.interrupt.assert_called_once_with(self.project, "backend", None)

    def test_old_receipt_cannot_stop_a_later_private_turn(self):
        self.dsh.deliver = Mock(return_value="first")
        self.flush()
        self.dsh.interrupt = Mock(return_value={"status": "unmatched"})
        result = self.bridge.stop_work(self.room, "codex:owner", "dsh:backend", task=self.back)
        self.assertEqual(result["status"], "unmatched")
        self.dsh.interrupt.assert_called_once_with(self.project, "backend", "first")
        with self.bridge.connection() as db:
            self.assertEqual(db.execute("SELECT sum(stopped) FROM generation_receipts").fetchone()[0], 0)

    def test_codex_external_writer_takes_precedence_over_stale_turns(self):
        adapter = CodexAdapter()
        client = Mock(running={})
        client.call.return_value = {"thread": {"id": "frontend", "cwd": self.project,
                                    "turns": [{"id": "old", "status": "inProgress"}]}}
        with patch.object(adapter, "_client", return_value=client), patch.object(adapter, "_external_turn", return_value="private"):
            self.assertEqual(adapter.interrupt(self.project, "frontend", "old")["status"], "unmatched")
            self.assertEqual(adapter.interrupt(self.project, "frontend", None)["status"], "manual")
        self.assertTrue(all(call.args[0] == "thread/read" for call in client.call.call_args_list))

    def test_restart_and_repeated_clicks_never_resend_an_uncertain_stop(self):
        first, repeated, busy = (str(uuid4()) for _ in range(3))
        target = "dsh:backend"
        with self.bridge.connection(write=True) as db:
            db.execute("INSERT INTO stop_requests(id,room,target,actor,status) VALUES (?,?,?,?,'stopping')",
                       (first, self.room, target, "local:user"))
        args = dict(room=self.room, target=target, request=repeated)
        self.assertEqual(self.bridge.web.operate("stop", args)["status"], "stopping")
        self.assertEqual(self.bridge.interrupt(self.room, target, "codex:owner", busy, "other")["status"], "busy")
        reopened = Bridge(self.bridge.database, [self.dsh], allowed_project=self.root)
        self.dsh.interrupt = Mock()
        for request in (first, repeated):
            self.assertEqual(reopened.web.operate("stop", {**args, "request": request})["status"], "unknown")
        self.assertEqual(reopened.interrupt(self.room, target, "codex:owner", busy, "other")["status"], "busy")
        self.dsh.interrupt.assert_not_called()

    def test_project_bound_tool_needs_its_original_private_receipt(self):
        actor = "antigravity:bound"
        with self.bridge.connection(write=True) as db:
            db.execute("INSERT INTO members VALUES (?,?,?,?)", (self.room, actor, self.project, "测试"))
        self.dsh.deliver = Mock(return_value="this-turn")
        posted = self.bridge.post(self.room, actor, "question", ["dsh:backend"], kind="question")
        self.flush()
        self.assertNotIn("stop_reference", self.bridge.history(self.room, actor, message=posted["id"])[0])
        with self.assertRaisesRegex(ValueError, "stop_reference"):
            self.bridge.stop_work(self.room, actor, "dsh:backend", message=posted["id"])
        self.dsh.interrupt = Mock(return_value={"status": "stopped", "stopped_receipts": ["this-turn"]})
        self.bridge.stop_work(self.room, actor, "dsh:backend", message=posted["stop_reference"])
        self.dsh.interrupt.assert_called_once_with(self.project, "backend", "this-turn")

    def test_web_request_replay_and_native_reply_correlation(self):
        self.flush()
        web = self.bridge.web
        text = "原文\n12 × 7"
        args = {"request": str(uuid4()), "text": text, "targets": ["codex:frontend", "dsh:backend"]}
        first = web.send(self.room, args)["id"]
        self.assertEqual(web.send(self.room, args)["id"], first)
        with self.assertRaises(ValueError):
            web.send(self.room, {**args, "text": "另一条"})
        second = web.send(self.room, {**args, "request": str(uuid4())})["id"]
        self.assertNotEqual(second, first)
        for host in (self.codex, self.dsh):
            host.start_chat = Mock(side_effect=lambda project, session, body, request: request)
            host.chat_reply = Mock(side_effect=lambda project, session, cursor, body: "答复 " + cursor)
        self.flush()
        while web.collect_one():
            pass
        for host, session in [(self.codex, "frontend"), (self.dsh, "backend")]:
            self.assertEqual([c.args for c in host.start_chat.call_args_list],
                             [(self.project, session, text, first), (self.project, session, text, second)])
        for question in (first, second):
            thread = self.bridge.history(self.room, "codex:owner", message=question)
            self.assertEqual({m["sender"] for m in thread[1:]}, set(args["targets"]))
            self.assertTrue(all(m["reply_to"] == question and m["body"] == "答复 " + question
                                and not m["deliveries"] for m in thread[1:]))
        self.assertEqual(web.relations(self.room)["pairs"], [])

    def test_graph_uses_each_successful_recipient_and_preserves_direction(self):
        self.flush()
        self.dsh.error = RetryLater("busy")
        q = self.bridge.post(self.room, "codex:owner", "请核对", ["codex:frontend", "dsh:backend"])
        self.flush()
        self.assertEqual(self.bridge.web.relations(self.room)["pairs"], [])
        self.dsh.error = None
        self.bridge.retry(q["id"])
        self.flush()
        self.bridge.post(self.room, "dsh:backend", "核对好了", reply_to=q["id"])
        self.flush()
        graph = self.bridge.web.relations(self.room, ["dsh", "codex"])
        self.assertEqual(graph["pairs"], [("codex", "dsh")])
        self.assertEqual([(r["sender"], r["target"], r["body"]) for r in graph["messages"]], [
            ("codex:owner", "dsh:backend", "请核对"), ("dsh:backend", "codex:owner", "核对好了"),
        ])

    def test_web_send_validates_room_and_all_targets_before_writing(self):
        web = self.bridge.web
        args = {"room": self.room, "request": str(uuid4()), "text": "原文", "targets": ["dsh:backend", "dsh:other"]}
        with self.assertRaisesRegex(ValueError, "member"):
            web.operate("send", args)
        self.assertEqual(self.bridge.search(self.room, "codex:owner", "原文"), [])
        other = Bridge(self.bridge.database, [self.codex], allowed_project=self.root.parent)
        self.assertEqual(other.web.operate("rooms", {})["rooms"], [])
        with self.assertRaises(ValueError):
            other.web.operate("snapshot", {"room": self.room})

    def test_peers_exchange_original_text_and_targeted_decision(self):
        self.flush()
        question = "金额用什么单位？\r\n给我一条样例。"
        asked = self.bridge.send(self.room, self.front, "codex:frontend", "dsh:backend", question, "question")
        text = '{"amount_cents":1299}'
        self.bridge.decision(self.room, self.back, "dsh:backend", "保留 refund_status", "codex:frontend")
        self.bridge.send(self.room, self.front, "dsh:backend", "codex:frontend", text, "reply", asked["id"])
        self.bridge.send(self.room, self.front, "codex:frontend", "codex:owner", "接口已对齐", "update")
        self.flush()

        self.assertTrue(self.dsh.turns[-1][1].endswith(question))
        self.assertIn(f"In reply to: {asked['id']}", self.codex.turns[-1][1])
        self.assertIn("User confirmed: 保留 refund_status", self.codex.turns[-1][1])
        self.assertTrue(self.codex.turns[-1][1].endswith(text))
        self.assertEqual([session for session, _ in self.codex.turns], ["frontend", "frontend"])
        state = self.bridge.room(self.room, self.front)
        self.assertEqual(state["messages"][1]["body"], question)
        self.assertEqual(state["messages"][-1]["status"], "recorded")

    def test_child_result_returns_to_its_parent_and_can_be_retried_once(self):
        self.flush()
        child = self.bridge.create_session("dsh", self.project, "金额验收")["address"]
        subtask = self.assign("codex:frontend", child, "金额验收")
        self.flush()
        self.codex.error = RuntimeError("temporarily offline")
        result = self.bridge.deliver(self.room, subtask, child, "complete", "金额显示 12.99",
                                     ["shop/index.html"], "验证金额")
        self.flush()
        state = self.bridge.room(self.room, subtask)
        self.assertEqual(state["tasks"][0]["status"], "delivery_pending")
        self.assertEqual(state["messages"][-1]["status"], "failed")
        self.assertEqual(state["messages"][-1]["error"], "temporarily offline")
        self.assertEqual(result["target"], "codex:frontend")

        self.codex.error = None
        self.bridge.retry(result["message"])
        self.flush()
        proven = self.bridge.deliver(self.room, subtask, child, "complete", "金额显示 12.99",
                                     ["shop/index.html"], "验证金额")
        self.assertEqual(proven["message"], result["message"])
        self.assertEqual(self.bridge.retry(proven["message"])["status"], "sent")
        self.flush()
        self.assertEqual([session for session, _ in self.codex.turns], ["frontend", "frontend"])
        state = self.bridge.room(self.room, subtask)
        self.assertEqual(state["tasks"][0]["status"], "delivered")
        self.assertEqual(state["tasks"][0]["artifacts"], ["shop/index.html"])
        self.assertIn("Verification: 验证金额", self.codex.turns[-1][1])

    def test_busy_target_waits_without_holding_up_other_sessions(self):
        self.flush()
        self.dsh.error = RetryLater("native session busy")
        first = self.bridge.send(self.room, self.front, "codex:frontend", "dsh:backend", "first")
        self.bridge.send(self.room, self.front, "codex:frontend", "dsh:backend", "second")
        self.bridge.deliver(self.room, self.front, "codex:frontend", "complete", "前端已完成")
        self.flush()
        self.assertEqual(self.codex.turns[-1][0], "owner")
        states = [message["status"] for message in self.bridge.room(self.room, self.front)["messages"]]
        self.assertEqual(states, ["sent", "waiting", "pending", "sent"])

        self.dsh.error = None
        self.bridge.retry(first["id"])
        self.flush()
        self.assertEqual([body.rsplit("\n", 1)[-1] for _, body in self.dsh.turns[-2:]], ["first", "second"])
        other = Bridge(self.root / "room.sqlite3", [self.codex, self.dsh])
        room = json.loads(json.dumps(other.room(self.room)))
        self.assertEqual(room["owner"], "codex:owner")
        self.assertEqual(len(room["members"]), 3)

    def test_requires_the_explicit_harness_and_preserves_sender(self):
        with self.assertRaisesRegex(ValueError, "needs to deliver"):
            self.bridge.dispatch(self.room, "codex:owner", "codex:frontend", self.project, "验收", "  ")
        with self.assertRaisesRegex(ValueError, "requires dsh"):
            self.bridge.dispatch(self.room, "codex:owner", "codex:frontend", self.project, "验收", "检查",
                                 required_harness="dsh")
        with self.assertRaisesRegex(ValueError, "Only the worker"):
            self.bridge.deliver(self.room, self.front, "dsh:backend", "complete", "不属于本任务")
        with self.assertRaisesRegex(ValueError, "restricted"):
            self.bridge.create_session("dsh", str(self.root.parent), "other project")

    def test_room_invite_mentions_search_and_independent_replies(self):
        self.flush()
        guest = self.bridge.create_session("dsh", self.project, "旁听")["address"]
        posted = self.bridge.post(self.room, "codex:owner", "金额按分")
        for joined in (True, False):
            result = self.bridge.invite(self.room, "codex:frontend", guest, self.project)
            self.assertEqual(result["joined"], joined)
        self.assertEqual(self.bridge.rooms(guest)[0]["id"], self.room)
        self.assertFalse(self.bridge.pump_one())
        self.assertEqual(len(self.bridge.search(self.room, guest, "旁听")), 1)
        self.assertEqual(self.bridge.search(self.room, guest, "金额")[0]["id"], posted["id"])

        q = self.bridge.post(self.room, "codex:owner", "金额 100%_?", ["前端", "dsh:backend", "前端"])
        self.dsh.error = RetryLater("busy")
        self.flush()
        self.assertEqual(self.bridge.retry(q["id"])["status"], "mixed")
        self.dsh.error = None
        restored = Bridge(self.bridge.database, [self.codex, self.dsh])
        while restored.pump_one():
            pass
        self.assertEqual(sum(q["id"] in body for _, body in self.codex.turns), 1)
        self.assertEqual(sum(q["id"] in body for _, body in self.dsh.turns), 1)
        for sender in ("codex:frontend", "dsh:backend"):
            reply = restored.post(self.room, sender, "一元", reply_to=q["id"])
            self.assertEqual(reply["target"], "codex:owner")
        with self.assertRaisesRegex(ValueError, "original recipient"):
            restored.post(self.room, guest, "wrong", reply_to=q["id"])
        found = restored.search(self.room, guest, "%_", author="codex:owner")
        self.assertEqual([row["id"] for row in found], [q["id"]])
        thread = restored.history(self.room, guest, message=q["id"])
        self.assertEqual([row["reply_to"] for row in thread], [None, q["id"], q["id"]])
        page = restored.history(self.room, guest, after=q["sequence"], limit=1)
        self.assertEqual(page[0]["id"], thread[1]["id"])
        other = restored.create_room("shop", "另一间", "codex:owner", self.project)["id"]
        self.assertEqual(restored.search(other, "codex:owner", "%_"), [])
        with self.assertRaisesRegex(ValueError, "not a member"):
            restored.search(other, guest, "金额")

    def test_disabled_adapter_can_be_reenabled_and_only_its_delivery_retried(self):
        self.flush()
        disabled = Bridge(self.bridge.database, [self.codex])
        post = disabled.post(self.room, "codex:owner", "请各自核对", ["dsh:backend", "codex:frontend"])
        while disabled.pump_one():
            pass
        row = disabled.history(self.room, "codex:owner", message=post["id"])[0]
        deliveries = {d["target"]: d for d in row["deliveries"]}
        self.assertEqual(deliveries["codex:frontend"]["status"], "sent")
        self.assertIn("not configured", deliveries["dsh:backend"]["error"])
        self.bridge.retry(post["id"])
        self.flush()
        self.assertEqual(self.bridge.history(self.room, "codex:owner", message=post["id"])[0]["status"], "sent")
        self.assertEqual(sum(post["id"] in body for _, body in self.codex.turns), 1)

    def test_native_tool_guidance_replaces_terminal_commands(self):
        astrbot = Native("astrbot", "webchat")
        astrbot.prompt_help = AstrBotAdapter.prompt_help
        bridge = Bridge(self.bridge.database, [self.codex, self.dsh, astrbot],
                        ("python", "bridge_entry.py"), self.root)
        dispatched = bridge.dispatch(self.room, "codex:owner", "astrbot:webchat",
                                     self.project, "核验", "确认样例")
        while bridge.pump_one():
            pass
        _, envelope = astrbot.turns[0]
        self.assertIn("Use the native harnessroom tool", envelope)
        self.assertIn(f"Task: {dispatched['task']}", envelope)
        self.assertNotIn("bridge_entry.py", envelope)
        self.assertTrue(envelope.endswith("确认样例"))
