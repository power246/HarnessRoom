"""Integration through real Git, native-tool deliveries and a restartable scheduler."""
import shutil
import stat
import unittest
from pathlib import Path
from uuid import uuid4

from harnessroom import gitwork
from harnessroom.bridge import Bridge
from test_planning import App


class GitPlanTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(__file__).resolve().parents[1] / ".harnessroom" / ("git-test-" + uuid4().hex)
        self.repo = self.folder / "shop"
        self.repo.mkdir(parents=True)
        def remove_readonly(function, path, exc_info):
            if not isinstance(exc_info[1], PermissionError):
                raise exc_info[1]
            Path(path).chmod(stat.S_IWRITE | stat.S_IREAD)
            function(path)
        self.addCleanup(shutil.rmtree, self.folder, onerror=remove_readonly)
        self.git("init", "-b", "main")
        (self.repo / "menu").write_text("base\n")
        self.git("add", "menu")
        self.git("commit", "-m", "initial")
        self.initial = self.git("rev-parse", "HEAD")
        self.app = App("dsh")
        self.restart()
        self.owner = "dsh:owner"
        self.room = self.b.create_room("shop", "", self.owner, str(self.repo))["id"]
        self.plan = self.b.planner.arrange(self.room, self.owner, "订单", branch="main")["plan"]
        self.nodes = [dict(key=k, role=k, requirements=k, reason=k, hosts=["dsh"],
                           depends=["A", "B"] if k == "V" else [], kind="verify" if k == "V" else "code")
                      for k in ("A", "B", "V")]
        self.b.planner.submit(self.room, self.owner, self.plan, self.nodes)
        self.b.planner.tick()

    def git(self, *args):
        return gitwork.output(self.repo, *args)

    def restart(self):
        self.b = Bridge(self.folder / "db", [self.app], allowed_project=str(self.repo))

    def steps(self):
        return {s["key"]: s for s in self.b.planner.view(self.room, self.owner, self.plan)[0]["steps"]}

    def deliver(self, step, **args):
        args = {"room": self.room, "task": step["task"], "text": "结果", "outcome": "complete", **args}
        return self.b.native_tool(step["worker"], "deliver", args, str(self.repo))

    def write(self, step, name, body):
        (Path(step["folder"]) / name).write_text(body, encoding="utf8")
        self.deliver(step, files=[name])

    def test_conflict_receipt_before_check_then_dirty_checkout_and_recovery(self):
        s = self.steps()
        self.assertNotEqual(s["A"]["folder"], s["B"]["folder"])
        for name in ("A", "B"):
            self.write(s[name], "menu", name + "\n")
        self.b.planner.tick()
        self.restart()
        self.b.planner.tick()
        s = self.steps()
        repair = next(v for v in s.values() if v.get("kind") == "repair")
        self.assertEqual(gitwork.unmerged(repair["folder"]), ["menu"])
        self.assertIsNone(s["V"]["task"])
        self.write(repair, "menu", "A\nB\n")
        self.b.planner.tick()
        v = self.steps()["V"]
        self.assertEqual((Path(v["folder"]) / "menu").read_text(), "A\nB\n")
        with self.assertRaisesRegex(ValueError, "revision"):
            self.deliver(v, verified="两行", revision=self.initial)
        self.deliver(v, verified="两行", revision=v["git_base"])
        (self.repo / "personal").write_text("keep")
        self.b.planner.tick()
        self.assertEqual(self.git("rev-parse", "HEAD"), self.initial)
        self.assertIn("personal", self.b.planner.view(self.room, self.owner)[0]["git"]["note"])
        (self.repo / "personal").rename(self.folder / "personal")
        self.restart()
        self.b.planner.tick()
        self.assertEqual(self.git("rev-parse", "HEAD"), v["git_base"])
        self.assertEqual((self.repo / "menu").read_text(), "A\nB\n")
        self.assertEqual((self.folder / "personal").read_text(), "keep")
        self.assertIn("+A", self.b.web.operate("changes", {"room":self.room, "task":s["A"]["task"]}))
        self.restart()
        self.b.planner.tick()
        self.assertEqual(sum(m["kind"] == "plan_results" for m in self.b.room(self.room)["messages"]), 1)

    def test_failed_behavior_fixed_and_moved_target_rechecked(self):
        s = self.steps()
        for name in ("A", "B"):
            self.write(s[name], name, "old")
        self.b.planner.tick()
        v = self.steps()["V"]
        self.deliver(v, outcome="failed", text="A 的值应为 new")
        self.b.planner.tick()
        self.b.planner.tick()
        s = self.steps()
        fix = next(v for k,v in s.items() if k.startswith("git-fix-"))
        self.assertEqual((Path(fix["folder"]) / "B").read_text(), "old")
        self.write(fix, "A", "new")
        self.b.planner.tick()
        v = self.steps()["V"]
        self.assertEqual((Path(v["folder"]) / "A").read_text(), "new")
        self.deliver(v, verified="读到 new", revision=v["git_base"])
        (self.repo / "personal").write_text("v2")
        self.git("add", "personal")
        self.git("commit", "-m", "my change")
        current = self.git("rev-parse", "HEAD")
        self.b.planner.tick()
        self.assertEqual(self.git("rev-parse", "HEAD"), current)
        self.b.planner.tick()
        fresh = self.steps()["V"]
        self.assertNotEqual(v["git_base"], fresh["git_base"])
        self.assertEqual((Path(fresh["folder"]) / "personal").read_text(), "v2")
        self.deliver(fresh, verified="new 和 v2 均存在", revision=fresh["git_base"])
        self.b.planner.tick()
        self.assertEqual(self.git("rev-parse", "HEAD"), fresh["git_base"])
        self.assertEqual(self.git("show", "HEAD:A"), "new")
        self.assertEqual(self.git("show", "HEAD:personal"), "v2")

    def test_supplement_keeps_old_receipt_and_only_new_check_can_publish(self):
        s = self.steps()
        for name in ("A", "B"):
            self.write(s[name], name, "first")
        self.b.planner.tick()
        old = self.steps()["V"]
        args = dict(room=self.room, plan=self.plan, key="A", changes={"requirements":"换成第二版"})
        key = self.b.planner.revise(**args)["key"]
        self.assertEqual(self.b.planner.revise(**args)["key"], key)
        self.deliver(old, verified="原版", revision=old["git_base"])
        self.b.planner.tick()
        s = self.steps()
        self.assertEqual(self.git("rev-parse", "HEAD"), self.initial)
        self.assertIsNone(s["V"]["task"])
        self.assertEqual((Path(s[key]["folder"]) / "A").read_text(), "first")
        self.write(s[key], "A", "second")
        self.b.planner.tick()
        new = self.steps()["V"]
        self.assertNotEqual(old["task"], new["task"])
        self.deliver(new, verified="第二版", revision=new["git_base"])
        # Reproduce a process exit between Git's update and SQLite's receipt.
        self.git("merge", "--ff-only", new["git_base"])
        self.restart()
        self.b.planner.tick()
        self.assertEqual(self.b.planner.view(self.room, self.owner)[0]["git"]["landed"], new["git_base"])
        self.assertEqual(self.git("show", "HEAD:A"), "second")

    def test_switched_worktree_cannot_commit_to_another_branch(self):
        step = self.steps()["A"]
        gitwork.git(step["folder"], "switch", "-c", "personal")
        (Path(step["folder"]) / "date.txt").write_text("draft")
        with self.assertRaisesRegex(ValueError, "切换分支"):
            self.deliver(step, files=["date.txt"])
        self.assertEqual(self.git("rev-parse", "personal"), self.initial)
        self.assertEqual(self.git("rev-parse", "main"), self.initial)
        self.assertEqual(gitwork.output(step["folder"], "diff", "--cached", "--name-only"), "")

    def test_delivering_named_files_preserves_an_unrelated_draft(self):
        step = self.steps()["A"]
        (Path(step["folder"]) / "scratch").write_text("notes")
        self.write(step, "menu", "done\n")
        rev = self.steps()["A"]["revision"]
        self.assertEqual(self.git("ls-tree", "-r", "--name-only", rev), "menu")
        self.assertEqual((Path(step["folder"]) / "scratch").read_text(), "notes")
