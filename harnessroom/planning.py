"""Keep an assistant's task graph and dispatch each step when its inputs exist."""
import json
import secrets
import threading
from graphlib import CycleError, TopologicalSorter
from uuid import UUID, uuid4, uuid5

from .adapters import RetryLater
from . import gitwork


SCHEMA = """
CREATE TABLE IF NOT EXISTS plans (
 id TEXT PRIMARY KEY, room TEXT NOT NULL REFERENCES rooms(id), owner TEXT NOT NULL, goal TEXT NOT NULL,
 prompt TEXT REFERENCES messages(id), final_prompt TEXT REFERENCES messages(id), summary TEXT);
CREATE TABLE IF NOT EXISTS plan_steps (
 plan TEXT REFERENCES plans(id), key TEXT, spec TEXT NOT NULL, error TEXT NOT NULL DEFAULT '',
 attempt INTEGER NOT NULL DEFAULT 1, task TEXT UNIQUE REFERENCES tasks(id), source TEXT,
 PRIMARY KEY(plan,key));
CREATE TABLE IF NOT EXISTS plan_attempts (
 task TEXT PRIMARY KEY REFERENCES tasks(id), plan TEXT NOT NULL, key TEXT NOT NULL, attempt INTEGER NOT NULL,
 UNIQUE(plan,key,attempt), FOREIGN KEY(plan,key) REFERENCES plan_steps(plan,key));
CREATE TABLE IF NOT EXISTS plan_turn_keys (
 message TEXT PRIMARY KEY REFERENCES messages(id), token TEXT NOT NULL UNIQUE, operation TEXT NOT NULL);
"""


def required(data, name):
    value = data.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"请填写 {name}。")
    return value.strip()


def string_list(value, field):
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise ValueError(f"{field} 应为文字列表。")
    return list(dict.fromkeys(value))


class Planner:
    def __init__(self, bridge, preferences):
        self.bridge = bridge
        self.preferences = list(preferences)
        self.lock = threading.RLock()
        self.changed = threading.Event()
        with bridge.connection() as db:
            db.executescript(SCHEMA + gitwork.SCHEMA)

    def operate(self, name, args):
        methods = {"arrange": self.arrange, "submit-plan": self.submit, "plan": self.view,
                   "finish-plan": self.finish, "revise-step": self.revise}
        return methods[name](**args)

    def _plan(self, db, room, plan, sender=None):
        row = self.bridge._one(db, "SELECT * FROM plans WHERE id=? AND room=?", (plan, room), "找不到计划。")
        if sender is not None and row["owner"] != sender:
            raise ValueError("只有发起这份计划的聊天可以操作。")
        return row

    def arrange(self, room, sender, goal, request=None, branch=None):
        goal = required({"goal": goal}, "goal")
        plan = str(UUID(request)) if request else str(uuid4())
        with self.bridge.connection(write=True) as db:
            member = self.bridge._member(db, room, sender)
            if sender.partition(":")[0] not in self.bridge.adapters:
                raise ValueError("请选择协调助手。")
            if db.execute("SELECT 1 FROM plans WHERE id=?", (plan,)).fetchone():
                saved = db.execute("SELECT branch FROM git_plans WHERE plan=?", (plan,)).fetchone()
                if self._plan(db, room, plan, sender)["goal"] != goal or (saved[0] if saved else None) != (branch or None):
                    raise ValueError("提交编号已用于另一个目标。")
                return {"plan": plan}
            msg = self.bridge._message(db, room, None, sender, [sender], "plan_request", goal)
            db.execute("INSERT INTO plans(id,room,owner,goal,prompt) VALUES (?,?,?,?,?)",
                       (plan, room, sender, goal, msg["id"]))
            if branch:
                repo = gitwork.repo_root(member["project"])
                tip = gitwork.branch_tip(repo, branch)
                db.execute("INSERT INTO git_plans(plan,repo,branch,base) VALUES (?,?,?,?)",
                           (plan, str(repo), branch, tip))
            self._bind(db, msg, sender, "submit-plan")
        self.bridge.wake.set()
        return {"plan": plan}

    def _normalize(self, nodes):
        if not isinstance(nodes, list) or not nodes:
            raise ValueError("计划需要至少一项任务。")
        specs = {}
        for n in nodes:
            if not isinstance(n, dict):
                raise ValueError("每项任务应为一个对象。")
            node = {k: required(n, k) for k in ("key", "role", "requirements", "reason")}
            key = node["key"]
            if key in specs:
                raise ValueError(f"任务代号重复：{key}")
            hosts = string_list(n.get("hosts", []), "hosts")
            required_host = n.get("required_harness") or ""
            target = n.get("target") or ""
            if not isinstance(target, str) or not isinstance(required_host, str):
                raise ValueError("指定聊天或 App 的格式错误。")
            if target and (":" not in target or (required_host and target.partition(":")[0] != required_host)):
                raise ValueError("指定聊天和 App 不匹配。")
            choices = [target.partition(":")[0]] if target else [required_host] if required_host else hosts
            if not choices or set(choices) - self.bridge.adapters.keys():
                raise ValueError("请从已配置的 App 中选人：" + ", ".join(self.bridge.adapters))
            node.update(hosts=choices, required_harness=required_host, target=target,
                        preferred=n.get("preferred") or "", depends=string_list(n.get("depends", []), "depends"))
            if n.get("kind", "work") != "work":
                if n["kind"] not in ("code", "verify", "repair"):
                    raise ValueError("kind 可选 work、code、verify。")
                node["kind"] = n["kind"]
            if not isinstance(node["preferred"], str):
                raise ValueError("preferred 应为原聊天地址。")
            specs[key] = node
        for node in specs.values():
            missing = set(node["depends"]) - specs.keys()
            if missing:
                raise ValueError("找不到前置任务：" + ", ".join(missing))
        try:
            tuple(TopologicalSorter({k: v["depends"] for k, v in specs.items()}).static_order())
        except CycleError as exc:
            raise ValueError("任务互相等待：" + " → ".join(exc.args[1])) from exc
        return specs

    def submit(self, room, sender, plan, nodes):
        specs = self._normalize(nodes)
        with self.bridge.connection(write=True) as db:
            self._plan(db, room, plan, sender)
            if any(s.get("kind") == "repair" for s in specs.values()):
                raise ValueError("冲突任务由 Git 检测后创建。")
            self._validate_git_graph(db, plan, specs)
            saved = dict(db.execute("SELECT key,spec FROM plan_steps WHERE plan=?", (plan,)))
            if saved and {k: json.loads(s) for k, s in saved.items()} != specs:
                raise ValueError("计划已经开始。用 revise-step 调整未派出的任务。")
            if any(n["target"] == sender for n in specs.values()):
                raise ValueError("请用另一条聊天接单，协调聊天负责汇总。")
            if not saved:
                db.executemany("INSERT INTO plan_steps(plan,key,spec) VALUES (?,?,?)",
                               [(plan, k, json.dumps(v, ensure_ascii=False)) for k, v in specs.items()])
        self.changed.set()
        return {"plan": plan, "status": "已开始", "steps": list(specs)}

    @staticmethod
    def _ancestors(steps, key):
        found = set()
        todo = list(steps[key]["depends"])
        while todo:
            k = todo.pop()
            if k not in found:
                found.add(k)
                todo.extend(steps[k]["depends"])
        return found

    def _validate_git_graph(self, db, plan, specs):
        has_target = db.execute("SELECT 1 FROM git_plans WHERE plan=?", (plan,)).fetchone()
        code = [k for k, s in specs.items() if s.get("kind") == "code"]
        checks = [k for k, s in specs.items() if s.get("kind") == "verify"]
        if not has_target:
            if code or checks:
                raise ValueError("发起计划时需要先选择本地交付分支。")
            return
        if not code or len(checks) != 1:
            raise ValueError("请标记至少一项 kind=code 和唯一一项最终 kind=verify 验收。")
        if any(specs[k].get("kind") == "repair" for s in specs.values() for k in s["depends"]):
            raise ValueError("冲突修复由 Git 自动安排，请在前置任务里选择原始代码任务。")
        expected = {k for k, s in specs.items() if k != checks[0] and s.get("kind") != "repair"}
        if expected - self._ancestors(specs, checks[0]):
            raise ValueError("最终验收必须直接或间接依赖每项工作。")

    def _steps(self, db, plan):
        rows = db.execute("""SELECT s.*,t.target AS worker,t.outcome,t.result,t.verified,t.artifacts,t.status,
            d.status AS sent,d.error AS send_error,g.folder,g.base AS git_base,g.revision,g.changes AS changed_files
            FROM plan_steps s LEFT JOIN tasks t ON t.id=s.task LEFT JOIN git_jobs g ON g.task=t.id
            LEFT JOIN messages m ON m.task=t.id AND m.kind='dispatch'
            LEFT JOIN deliveries d ON d.message=m.id AND d.target=t.target WHERE s.plan=? ORDER BY s.rowid""", (plan,))
        return {r["key"]: {**dict(r), **json.loads(r["spec"])} for r in rows}

    def snapshot(self, db, room):
        result = []
        for plan in db.execute("SELECT * FROM plans WHERE room=? ORDER BY rowid DESC", (room,)):
            steps = self._steps(db, plan["id"])
            for step in steps.values():
                step.pop("spec")
                step["waiting"] = [k for k in step["depends"] if steps[k]["outcome"] != "complete"]
            state = "已汇总" if plan["summary"] else "正在汇总" if plan["final_prompt"] else "执行中" if steps else "正在拆任务"
            prompt = plan["final_prompt"] or plan["prompt"]
            delivery = db.execute("SELECT status,error FROM deliveries WHERE message=?", (prompt,)).fetchone()
            delivery_git = db.execute("SELECT branch,base,landed,note FROM git_plans WHERE plan=?", (plan["id"],)).fetchone()
            result.append({**dict(plan), "git": dict(delivery_git) if delivery_git else None,
                           "state": state, "error": delivery["error"] if delivery else None,
                           "steps": list(steps.values())})
        return result

    def view(self, room, sender, plan=None):
        with self.bridge.connection() as db:
            self.bridge._member(db, room, sender)
            if plan:
                self._plan(db, room, plan)
            return [p for p in self.snapshot(db, room) if not plan or p["id"] == plan]

    def revise(self, room, plan, key, changes, sender=None):
        if not isinstance(changes, dict) or changes.keys() - {"depends", "hosts", "preferred", "target", "requirements", "reason"}:
            raise ValueError("请指定任务调整内容。")
        with self.lock, self.bridge.connection(write=True) as db:
            p = self._plan(db, room, plan, sender)
            steps = self._steps(db, plan)
            step = steps.get(key)
            if (step and step.get("kind") == "code" and step["outcome"] == "complete" and not p["final_prompt"]
                    and not db.execute("SELECT landed FROM git_plans WHERE plan=?", (plan,)).fetchone()[0]):
                if changes.keys() != {"requirements"}:
                    raise ValueError("补交代码请填写新版的 requirements。")
                update = required(changes, "requirements")
                new_key = "git-update-" + gitwork.digest([key, step["task"], update])
                if new_key not in steps:
                    self._supplement(db, plan, steps, step, new_key, update)
                self.changed.set()
                return {"plan": plan, "key": new_key}
            if not step or p["final_prompt"] or step["task"] and step["outcome"] not in {"blocked", "failed", "cancelled"}:
                raise ValueError("仅能调整尚未派出或已明确失败、受阻、取消的任务。")
            spec = json.loads(step["spec"])
            if spec["target"] and "target" in changes and spec["target"] != changes["target"] and sender:
                raise ValueError("由网页用户更改指定聊天。")
            spec.update(changes)
            if spec["target"] == p["owner"]:
                raise ValueError("请用另一条聊天接单。")
            specs = self._normalize([spec if k == key else json.loads(s["spec"]) for k, s in steps.items()])
            self._validate_git_graph(db, plan, specs)
            db.execute("""UPDATE plan_steps SET spec=?,task=NULL,source=NULL,attempt=attempt+(task IS NOT NULL),error=''
                          WHERE plan=? AND key=?""", (json.dumps(spec | specs[key], ensure_ascii=False), plan, key))
        self.changed.set()
        return {"plan": plan, "key": key}

    def _supplement(self, db, plan, steps, original, new_key, requirements):
        old_key = original["key"]
        spec = json.loads(original["spec"])
        spec.update(key=new_key, role=spec["role"] + " · 补交", depends=[old_key], requirements=requirements,
                    preferred=original["worker"])
        for k, s in steps.items():
            if old_key not in self._ancestors(steps, k):
                continue
            downstream = json.loads(s["spec"])
            if s.get("kind") == "repair":
                # The old merge can still receive its original receipt. Fresh inputs get their own repair.
                if s["outcome"] != "complete":
                    downstream["retired"] = True
                    db.execute("UPDATE plan_steps SET spec=? WHERE plan=? AND key=?",
                               (json.dumps(downstream, ensure_ascii=False), plan, k))
                continue
            downstream["depends"] = [new_key if dep == old_key else dep for dep in s["depends"]]
            db.execute("""UPDATE plan_steps SET spec=?,attempt=attempt+(task IS NOT NULL),task=NULL,
                          source=NULL,error='' WHERE plan=? AND key=?""", (json.dumps(downstream, ensure_ascii=False), plan, k))
        db.execute("INSERT INTO plan_steps(plan,key,spec) VALUES (?,?,?)", (plan, new_key, json.dumps(spec, ensure_ascii=False)))

    def finish(self, room, sender, plan, text):
        summary = required({"text": text}, "text")
        with self.bridge.connection(write=True) as db:
            p = self._plan(db, room, plan, sender)
            if not p["final_prompt"]:
                raise ValueError("还有任务没有正式交付。")
            if p["summary"] and p["summary"] != summary:
                raise ValueError("已保存最终汇总。")
            if not p["summary"]:
                self.bridge._message(db, room, None, sender, [], "plan_summary", summary)
                db.execute("UPDATE plans SET summary=? WHERE id=?", (summary, plan))
        return {"status": "已汇总"}

    @staticmethod
    def _bind(db, message, target, operation):
        if target.startswith("antigravity:"):
            db.execute("INSERT INTO plan_turn_keys VALUES (?,?,?)",
                       (message["id"], secrets.token_urlsafe(32), operation))

    def resolve_turn(self, caller, operation, args, token):
        if not caller.startswith("antigravity:") or not isinstance(token, str):
            raise ValueError("无效的交接凭据。")
        with self.bridge.connection() as db:
            row = db.execute("""SELECT d.target,m.room,m.task,p.id AS plan FROM plan_turn_keys k
               JOIN messages m ON m.id=k.message JOIN deliveries d ON d.message=k.message
               LEFT JOIN plans p ON p.prompt=m.id OR p.final_prompt=m.id WHERE token=? AND operation=?""",
                             (token, operation)).fetchone()
            if not row or row["room"] != args.get("room") or row["task"] != args.get("task") or row["plan"] != args.get("plan"):
                raise ValueError("交接凭据与本次操作不匹配。")
            return row["target"]

    def envelope(self, msg, task):
        with self.bridge.connection() as db:
            if msg["kind"] in {"plan_request", "plan_results"}:
                plan = dict(db.execute("SELECT * FROM plans WHERE prompt=? OR final_prompt=?", (msg["id"], msg["id"])).fetchone())
            elif task:
                row = db.execute("SELECT p.* FROM plan_attempts a JOIN plans p ON p.id=a.plan WHERE a.task=?",
                                 (task["id"],)).fetchone()
                if not row or msg["kind"] not in {"dispatch", "delivery"}:
                    return None
                plan = dict(row)
            else:
                return None
            args = {"room": msg["room"], "plan": plan["id"]}
            key = db.execute("SELECT token FROM plan_turn_keys WHERE message=?", (msg["id"],)).fetchone()
            header = f"[HarnessRoom message {msg['id']}]\n总目标：{plan['goal']}\n"
            if msg["kind"] == "plan_request":
                members = [dict(r) for r in db.execute("""SELECT m.address,m.title,n.name,
                    (SELECT group_concat(DISTINCT role) FROM tasks t WHERE t.room=m.room AND t.target=m.address) roles
                    FROM members m LEFT JOIN web_names n USING(room,address) WHERE m.room=? AND m.address!='local:user'""", (msg["room"],))]
                text = (f"你是协调助手。结合分工、已知工作与用户要求直接拆任务，无需人工批准。可用 App：{', '.join(self.bridge.adapters)}。"
                        f"分工偏好：{self.preferences}。本房成员：{json.dumps(members, ensure_ascii=False)}。"
                        "需要了解已交付成果或项目中的已有聊天时，可以先用原生工具 room 或 sessions 查询。"
                        "通过原生 HarnessRoom 工具提交所有步骤，独立工作并行，后续步骤用 depends 引用必须拿到的结果。"
                        "每项含 key、role（简短工作名）、requirements（要交什么）、reason（选人理由）、hosts（按优先排列的合适 App 名称）、depends（前置 key 数组）。"
                        "有合适的已知聊天可填 preferred 地址；只有用户明确指定聊天或 App 时才填 target 或 required_harness。"
                        "无合适聊天系统会自动新建。系统负责派活、邀请和送回结果。提交后结束本轮，收到汇总通知再写最终答复。")
                operation = "submit-plan"
                config = db.execute("SELECT branch FROM git_plans WHERE plan=?", (plan["id"],)).fetchone()
                if config:
                    text += (f"\n已选择本地交付分支 {config[0]}。所有写代码步骤必须填 kind=code，"
                             "其他资料步骤用 kind=work。另设唯一最终验收步骤 kind=verify，"
                             "直接或间接依赖全部步骤。它将拿到确切提交做实际功能检查。遇到 Git 冲突由系统另行派活。")
                args["nodes"] = [{"key": "A", "role": "填写工作名", "requirements": "填写交付要求",
                                  "reason": "填写选择理由", "hosts": ["填写可用 App"], "depends": []}]
            elif msg["kind"] == "dispatch":
                text = f"你负责：{task['role']}\n交付要求：{task['requirements']}\n{task['context']}\n完成实际工作后，用原生 HarnessRoom 工具交付真实结果。"
                args = {"room": msg["room"], "task": task["id"], "outcome": "complete", "text": "填写结果", "verified": "填写验证"}
                operation = "deliver"
            elif msg["kind"] == "plan_results":
                text = "所有步骤已经交付。请在这条原生聊天写给用户的最终汇总，并用原生 HarnessRoom 工具保存同一份汇总。\n" + msg["body"]
                args["text"] = "填写最终汇总"
                operation = "finish-plan"
            else:
                return header + f"收到 {task['role']} 的交付（{task['outcome']}）：{msg['body']}。后续由系统自动安排。请结束本轮，等最终汇总通知。"
            if key:
                args["turn_key"] = key[0]
                text += "\n交接凭据仅用于下方这次工具操作，请勿写进结果或聊天回复。"
            return header + text + "\n" + json.dumps({"operation": operation, "arguments": args}, ensure_ascii=False)

    @staticmethod
    def _busy(db):
        return {r[0] for r in db.execute("""SELECT t.target FROM plan_attempts a JOIN tasks t ON t.id=a.task
                                          WHERE t.outcome IS NULL""")}

    @staticmethod
    def _results(db, steps):
        lines = []
        for s in steps:
            details = [s["role"] + " · " + s["worker"], s["result"], s["verified"],
                       *json.loads(s["artifacts"] or "[]")]
            details.extend(r[0] for r in db.execute("SELECT body FROM decisions WHERE task=? ORDER BY rowid", (s["task"],)))
            lines.append("\n".join(v for v in details if v))
        return "\n\n".join(lines)

    def _select(self, plan, step, host, project):
        b = self.bridge
        with b.connection() as db:
            busy = self._busy(db) | {plan["owner"]}
            related = list(db.execute("""SELECT m.address,m.title FROM members m LEFT JOIN web_names n USING(room,address)
                WHERE m.project=? AND (m.title=? OR n.name=? OR EXISTS (SELECT 1 FROM tasks t
                WHERE t.room=m.room AND t.target=m.address AND t.role=?)) ORDER BY (m.room=?) DESC,m.rowid DESC""",
                (project, step["role"], step["role"], step["role"], plan["room"])))
        if step["target"]:
            addr = step["target"]
            if addr in busy:
                return None
            return addr, b._check_session(project, addr), "指定聊天"
        candidates = [step["preferred"], *(addr for addr, title in related)]
        for addr in dict.fromkeys(candidates):
            if addr and addr.partition(":")[0] == host and addr not in busy:
                try:
                    return addr, b._check_session(project, addr), "复用聊天"
                except (ValueError, RuntimeError, OSError):
                    continue
        request = str(uuid5(UUID(plan["id"]), json.dumps([step["key"], step["attempt"], host])))
        # A creation receipt takes precedence over a title match after a restart.
        with b.connection() as db:
            receipt = db.execute("SELECT session FROM chat_creations WHERE request=?", (request,)).fetchone()
        if not receipt:
            try:
                chats = b.sessions(host, project)
            except (RuntimeError, OSError, ValueError):
                # create_session connects the current project before asking the host to create.
                chats = []
            for chat in chats:
                if chat.get("title") == step["role"] and chat["address"] not in busy:
                    return chat["address"], chat["title"], "邀请项目聊天"
        elif not receipt["session"]:
            matches = [c for c in b.sessions(host, project) if c.get("title") == step["role"]]
            if len(matches) != 1 or matches[0]["address"] in busy:
                raise UnresolvedCreation("创建结果尚不确定，请在原 App 核对这次聊天。")
            with b.connection(write=True) as db:
                db.execute("UPDATE chat_creations SET session=? WHERE request=? AND session IS NULL",
                           (matches[0]["session"], request))
        created = b.create_session(host, project, step["role"], request)
        if hasattr(b.adapters[host], "check_new_worker"):
            try:
                b._native(host, "check_new_worker", project, created["address"].partition(":")[2])
            except RetryLater as exc:
                raise PreparingWorker(str(exc)) from exc
        return created["address"], step["role"], "为这项任务新建"

    def tick(self):
        """Run one scheduling pass. No native call holds a SQLite write transaction."""
        bridge = self.bridge
        with self.lock:
            with bridge.connection() as db:
                plans = [dict(r) for r in db.execute("""SELECT p.*,m.project FROM plans p JOIN members m
                    ON m.room=p.room AND m.address=p.owner WHERE final_prompt IS NULL
                    AND EXISTS (SELECT 1 FROM plan_steps s WHERE s.plan=p.id) ORDER BY p.rowid""")]
            for plan in plans:
                with bridge.connection() as db:
                    steps = self._steps(db, plan["id"])
                    steps = {k: s for k, s in steps.items() if not s.get("retired")}
                for step in steps.values():
                    if step["task"] and step["sent"] == "failed" and not step["outcome"]:
                        self._reroute_refused(plan, step)
                if all(step["outcome"] == "complete" for step in steps.values()):
                    landing = self._land(plan, steps)
                    if landing is None:
                        continue
                    with bridge.connection(write=True) as db:
                        if db.execute("SELECT final_prompt FROM plans WHERE id=?", (plan["id"],)).fetchone()[0]:
                            continue
                        msg = bridge._message(db, plan["room"], None, plan["owner"], [plan["owner"]], "plan_results",
                                         self._results(db, steps.values()) + landing)
                        self._bind(db, msg, plan["owner"], "finish-plan")
                        db.execute("UPDATE plans SET final_prompt=? WHERE id=?", (msg["id"], plan["id"]))
                    bridge.wake.set()
                    continue
                for step in steps.values():
                    if step.get("kind") == "verify" and step["outcome"] == "failed":
                        self._fix_failed_check(plan, step, steps)
                        continue
                    if step["task"] or step["error"] or any(steps[k]["outcome"] != "complete" for k in step["depends"]):
                        continue
                    self._dispatch_ready(plan, step, steps)

    @staticmethod
    def _git_instructions(kind, folder, base, incoming):
        intro = f"本次任务的实际工作目录：{folder}\n起点提交：{base}。原生聊天仍归属原项目。请用本机文件工具在上述完整路径工作。"
        if kind == "verify":
            return intro + ("\n请在这个目录实际运行或打开项目验证总目标，保持受检版本干净。通过后用 deliver，"
                            "revision 填上述完整提交编号，verified 填实际观察。功能错误交 failed，缺少条件或需用户决定交 blocked。")
        if kind == "repair":
            intro += f"\nGit 正在合并 {incoming}，冲突文件见交付要求。读取双方及共同起点，按总目标修复，保留双方功能。"
        return intro + ("\n只在指定工作目录修改。可以自己完成 Git 提交，也可以用 deliver 的 files 列出改好的具体文件"
                        "（相对于这个工作目录），桥将替你提交这些文件。普通文件位置仍填 artifacts。")

    def _prepare_git(self, plan, step, steps):
        kind = step.get("kind", "work")
        if kind == "work":
            return ()
        if kind == "repair":
            return kind, step["merge_dir"], step["merge_base"], step["incoming"]
        with self.bridge.connection() as db:
            cfg = dict(db.execute("SELECT * FROM git_plans WHERE plan=?", (plan["id"],)).fetchone())
        ancestors = self._ancestors(steps, step["key"])
        writers = [s for k, s in steps.items() if k in ancestors and s.get("kind") == "code"]
        if any(not s["revision"] for s in writers):
            raise ValueError("前置代码还没有可用的 Git 提交。")
        commits = list(dict.fromkeys(s["revision"] for s in writers))
        commits = [rev for rev in commits if not any(other != rev and gitwork.is_ancestor(cfg["repo"], rev, other)
                                                      for other in commits)]
        gate = gitwork.digest([cfg["base"], commits])
        if any(s.get("gate") == gate and s["outcome"] != "complete" for s in steps.values()):
            return None
        folder, base, incoming = gitwork.combine(cfg, commits)
        if incoming:
            key = "git-repair-" + gitwork.digest([gate, base, incoming])
            if key in steps:
                return None
            conflicts = list(filter(None, gitwork.unmerged(folder)))
            writer = next(s for s in writers if s["revision"] == incoming)
            spec = dict(key=key, role="处理合并冲突", kind="repair", gate=gate, merge_dir=folder,
                        incoming=incoming, merge_base=base, requirements="解决 Git 冲突：" + "、".join(conflicts)
                        + "\n保留以下工作：" + "\n".join(s["requirements"] for s in writers),
                        reason="已拿到双方的改动", hosts=writer["hosts"], preferred=writer["worker"],
                        required_harness="", target="", depends=[s["key"] for s in writers])
            with self.bridge.connection(write=True) as db:
                db.execute("INSERT OR IGNORE INTO plan_steps(plan,key,spec) VALUES (?,?,?)",
                           (plan["id"], key, json.dumps(spec, ensure_ascii=False)))
            return None
        label = kind + "-" + gitwork.digest([step["key"], step["attempt"], base])
        path = gitwork.managed_tree(cfg["repo"], plan["id"], label, base, kind == "code")
        return kind, path, base, None

    def _fix_failed_check(self, plan, check, steps):
        """Keep the failed observation and make it an input to the next revision."""
        key = "git-fix-" + check["task"]
        writer = next(s for s in steps.values() if s.get("kind") == "code")
        fix = dict(key=key, role="修复验收发现的问题", kind="code", hosts=writer["hosts"],
                   reason="根据本次实际验收结果修复", requirements=f"受检版本 {check['git_base']}\n"
                   + (check["result"] or "") + "\n" + (check["verified"] or ""),
                   required_harness="", target="", preferred=writer["worker"], depends=check["depends"])
        spec = json.loads(check["spec"])
        spec["depends"] = [*spec["depends"], key]
        with self.bridge.connection(write=True) as db:
            db.execute("INSERT OR IGNORE INTO plan_steps(plan,key,spec) VALUES (?,?,?)",
                       (plan["id"], key, json.dumps(fix, ensure_ascii=False)))
            db.execute("UPDATE plan_steps SET spec=?,attempt=attempt+1,task=NULL,source=NULL,error='' WHERE task=?",
                       (json.dumps(spec, ensure_ascii=False), check["task"]))

    def _land(self, plan, steps):
        with self.bridge.connection() as db:
            cfg = db.execute("SELECT * FROM git_plans WHERE plan=?", (plan["id"],)).fetchone()
        if not cfg:
            return ""
        check = next(s for s in steps.values() if s.get("kind") == "verify")
        revision = check["revision"]
        try:
            status, result = ("landed", cfg["landed"]) if cfg["landed"] else gitwork.publish(cfg, revision)
        except (ValueError, OSError) as exc:
            status, result = "waiting", str(exc)
        with self.bridge.connection(write=True) as db:
            if status == "landed":
                db.execute("UPDATE git_plans SET landed=?,note='' WHERE plan=?", (result, plan["id"]))
                return f"\n已通过验收并合入本地 {cfg['branch']}：{result}。"
            if status == "moved":
                db.execute("UPDATE git_plans SET base=?,note=? WHERE plan=?",
                           (result, "目标分支已有新提交，正在重新合并和验收。", plan["id"]))
                db.execute("UPDATE plan_steps SET task=NULL,source=NULL,error='',attempt=attempt+1 WHERE task=?", (check["task"],))
            elif cfg["note"] != result:
                db.execute("UPDATE git_plans SET note=? WHERE plan=?", (result, plan["id"]))
        return None

    def _reroute_refused(self, plan, step):
        bridge = self.bridge
        host = step["worker"].partition(":")[0]
        refused = getattr(bridge.adapters.get(host), "refused_before_send", None)
        if not refused or not refused(step["send_error"]) or host == step["hosts"][-1]:
            return
        with bridge.connection(write=True) as db:
            changed = db.execute("""UPDATE tasks SET outcome='failed',result=?,status='not_sent'
                WHERE id=? AND outcome IS NULL AND EXISTS
                (SELECT 1 FROM messages m JOIN deliveries d ON d.message=m.id
                 WHERE m.task=tasks.id AND m.kind='dispatch' AND d.status='failed')""",
                (step["send_error"], step["task"])).rowcount
            if changed:
                db.execute("""UPDATE plan_steps SET task=NULL,source=NULL,attempt=attempt+1
                              WHERE plan=? AND key=? AND task=?""", (plan["id"], step["key"], step["task"]))

    def _dispatch_ready(self, plan, step, steps):
        bridge = self.bridge
        errors = []
        with bridge.connection() as db:
            rejected = {r[0].partition(":")[0] for r in db.execute("""SELECT t.target FROM plan_attempts a
                JOIN tasks t ON t.id=a.task WHERE a.plan=? AND a.key=? AND t.status='not_sent'""",
                (plan["id"], step["key"]))}
        available = [h for h in step["hosts"] if h not in rejected]
        try:
            job = self._prepare_git(plan, step, steps)
        except (ValueError, RuntimeError, OSError) as exc:
            with bridge.connection(write=True) as db:
                db.execute("UPDATE plan_steps SET error=? WHERE plan=? AND key=?", (str(exc), plan["id"], step["key"]))
            return
        if job is None:
            return
        for host in available:
            try:
                chosen = self._select(plan, step, host, plan["project"])
                if not chosen:
                    return
                addr, title, source = chosen
                with bridge.connection(write=True) as db:
                    current = db.execute("SELECT task,spec,attempt FROM plan_steps WHERE plan=? AND key=?",
                                         (plan["id"], step["key"])).fetchone()
                    if (current["task"] or current["spec"] != step["spec"]
                            or current["attempt"] != step["attempt"] or addr in self._busy(db)):
                        return
                    task = uuid4().hex
                    context = self._results(db, [steps[k] for k in step["depends"]])
                    if job:
                        context += "\n" + self._git_instructions(*job)
                    msg = bridge._dispatch(db, plan["room"], task, plan["owner"], addr, plan["project"],
                                           title, step["role"], step["requirements"], context)
                    self._bind(db, msg, addr, "deliver")
                    db.execute("INSERT INTO plan_attempts VALUES (?,?,?,?)", (task, plan["id"], step["key"], step["attempt"]))
                    if job:
                        db.execute("INSERT INTO git_jobs(task,kind,folder,base,incoming) VALUES (?,?,?,?,?)", (task, *job))
                    db.execute("UPDATE plan_steps SET task=?,source=? WHERE plan=? AND key=?",
                               (task, source, plan["id"], step["key"]))
                bridge.wake.set()
                return
            except PreparingWorker as exc:
                with bridge.connection(write=True) as db:
                    db.execute("UPDATE plan_steps SET source=? WHERE plan=? AND key=?",
                               (str(exc), plan["id"], step["key"]))
                return
            except UnresolvedCreation as exc:
                with bridge.connection(write=True) as db:
                    db.execute("UPDATE plan_steps SET error=? WHERE plan=? AND key=?",
                               (str(exc), plan["id"], step["key"]))
                return
            except (RuntimeError, ValueError, OSError) as exc:
                errors.append(f"{host} · {exc}")
        with bridge.connection(write=True) as db:
            db.execute("UPDATE plan_steps SET error=? WHERE plan=? AND key=?",
                       ("\n".join(errors) or "候选 App 均未能接单。", plan["id"], step["key"]))

    def run(self):
        while not self.bridge.stopping.is_set():
            self.changed.clear()
            self.tick()
            self.changed.wait(1)


class UnresolvedCreation(ValueError):
    pass


class PreparingWorker(RuntimeError):
    pass
