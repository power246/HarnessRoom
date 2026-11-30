import json
import shutil
import unittest
from pathlib import Path
from uuid import uuid4

from harnessroom.bridge import Bridge


class App:
    def __init__(self, name):
        self.name = name
        self.chats = {"owner": "发起者"}
        self.inbox = []

    def sessions(self, project):
        return [{"session": sid, "title": title} for sid, title in self.chats.items()]

    def create_session(self, project, title):
        sid = uuid4().hex
        self.chats[sid] = title
        return sid

    def deliver(self, project, session, text):
        self.inbox.append((session, text))


class PlanningTest(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / ".harnessroom" / ("plan-" + uuid4().hex)
        root.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, root)
        self.apps = {name: App(name) for name in ("dsh", "codex", "antigravity")}
        self.db = root / "room.db"
        self.project = str(root)
        self.restart()
        self.owner = "dsh:owner"
        self.room = self.bridge.create_room("店铺", "", self.owner, self.project)["id"]
        self.request = str(uuid4())
        self.plan = self.arrange()

    def restart(self):
        self.bridge = Bridge(self.db, self.apps.values(), allowed_project=self.project)
        self.planner = self.bridge.planner

    def arrange(self):
        return self.bridge.web.operate("arrange", {"room": self.room, "goal": "核算", "request": self.request})["plan"]

    def tool(self, op, sender=None, **args):
        return self.bridge.native_tool(sender or self.owner, op, {"room": self.room, **args}, self.project)

    @staticmethod
    def node(key, host="codex", **extra):
        return dict(key=key, hosts=[host], role=key, requirements="交付 " + key, reason="负责该工作", **extra)

    def steps(self):
        data = self.bridge.web.operate("snapshot", {"room": self.room})
        return {s["key"]: s for s in data["plans"][0]["steps"]}

    def pump(self):
        while self.bridge.pump_one():
            pass

    def test_parallel_then_join_and_finish_once_across_restart(self):
        self.assertEqual(self.arrange(), self.plan)
        nodes = [self.node("A"), self.node("B"), self.node("C", depends=["A", "B"])]
        self.tool("submit-plan", plan=self.plan, nodes=nodes)
        self.tool("submit-plan", plan=self.plan, nodes=nodes)
        self.planner.tick()
        s = self.steps()
        self.assertIsNone(s["C"]["task"])
        self.assertNotEqual(s["A"]["worker"], s["B"]["worker"])
        self.tool("deliver", s["A"]["worker"], task=s["A"]["task"], outcome="complete",
                  text="收入592", artifacts=["计算表"], verified="核对小票")
        self.restart()
        self.planner.tick()
        self.assertIsNone(self.steps()["C"]["task"])
        self.tool("deliver", s["B"]["worker"], task=s["B"]["task"], outcome="complete", text="退款80")
        self.planner.tick()
        c = self.steps()["C"]
        actual = self.bridge.room(self.room, c["task"])["tasks"][0]
        for value in ("收入592", "退款80", "核对小票", "计算表"):
            self.assertIn(value, actual["context"])
        self.tool("deliver", c["worker"], task=c["task"], outcome="complete", text="净收512")
        self.planner.tick()
        self.planner.tick()
        self.tool("finish-plan", plan=self.plan, text="净收512")
        self.tool("finish-plan", plan=self.plan, text="净收512")
        messages = self.bridge.room(self.room)["messages"]
        for kind in ("plan_request", "plan_results", "plan_summary"):
            self.assertEqual(sum(m["kind"] == kind for m in messages), 1)

    def test_auth_cycles_busy_chat_and_retry_of_failed_result(self):
        addr = "codex:owner"
        self.bridge.invite(self.room, self.owner, addr, self.project)
        with self.assertRaisesRegex(ValueError, "发起"):
            self.tool("submit-plan", addr, plan=self.plan, nodes=[self.node("A")])
        with self.assertRaisesRegex(ValueError, "互相等待"):
            self.tool("submit-plan", plan=self.plan, nodes=[self.node("A", depends=["A"])])
        self.tool("submit-plan", plan=self.plan, nodes=[self.node("A", target=addr), self.node("B", target=addr),
                                                        self.node("C", depends=["A"])])
        self.planner.tick()
        s = self.steps()
        self.assertIsNone(s["B"]["task"])
        self.tool("deliver", addr, task=s["A"]["task"], outcome="blocked", text="缺收据")
        self.planner.tick()
        self.assertIsNotNone(self.steps()["B"]["task"])
        self.assertIsNone(self.steps()["C"]["task"])
        self.tool("revise-step", plan=self.plan, key="A", changes={"requirements": "用补齐的收据"})
        self.tool("deliver", addr, task=self.steps()["B"]["task"], outcome="complete", text="完成")
        self.planner.tick()
        self.assertNotEqual(s["A"]["task"], self.steps()["A"]["task"])
        self.assertEqual(self.steps()["A"]["attempt"], 2)

    def test_antigravity_envelope_binds_only_the_received_task(self):
        self.tool("submit-plan", plan=self.plan, nodes=[self.node("A", "antigravity"), self.node("B", "antigravity")])
        self.planner.tick()
        self.pump()
        first, second = [json.loads(text.splitlines()[-1])["arguments"] for _, text in self.apps["antigravity"].inbox]
        self.assertNotIn(first["turn_key"], json.dumps(self.bridge.room(self.room)))
        with self.assertRaisesRegex(ValueError, "匹配"):
            self.tool("deliver", "antigravity:bound", **{k: v for k, v in (first | {"task": second["task"]}).items() if k != "room"})
        for args in (first, second):
            args.pop("room")
            self.tool("deliver", "antigravity:bound", **args)
        self.assertTrue(all(s["outcome"] == "complete" for s in self.steps().values()))

    def test_invite_existing_project_chat_and_open_another_for_parallel_work(self):
        self.apps["codex"].chats["existing"] = "页面测试"
        nodes = [self.node(k) | {"role": "页面测试"} for k in ("A", "B")]
        self.tool("submit-plan", plan=self.plan, nodes=nodes)
        self.planner.tick()
        steps = self.steps()
        self.assertEqual(steps["A"]["worker"], "codex:existing")
        self.assertEqual(steps["A"]["source"], "邀请项目聊天")
        self.assertNotEqual(steps["B"]["worker"], steps["A"]["worker"])
        self.assertEqual(steps["B"]["source"], "为这项任务新建")

    def test_explicit_refusal_can_fall_back_but_ambiguous_send_stays_put(self):
        app = self.apps["codex"]
        app.refused_before_send = lambda error: error == "rejected before send"
        def refuse(project, session, text):
            raise RuntimeError("rejected before send" if self.apps["codex"].chats[session] == "A" else "lost acknowledgement")
        app.deliver = refuse
        nodes = [self.node(k) | {"hosts": ["codex", "dsh"]} for k in ("A", "B")]
        self.tool("submit-plan", plan=self.plan, nodes=nodes)
        self.planner.tick()
        self.pump()
        original = self.steps()
        self.planner.tick()
        self.planner.tick()
        current = self.steps()
        self.assertTrue(current["A"]["worker"].startswith("dsh:"))
        self.assertEqual(original["B"]["task"], current["B"]["task"])
        with self.assertRaisesRegex(ValueError, "改派"):
            self.tool("deliver", original["A"]["worker"], task=original["A"]["task"], outcome="complete", text="迟到")
