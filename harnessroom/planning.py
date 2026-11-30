"""Keep an assistant's task graph and dispatch each step when its inputs exist."""
import json
import secrets
import threading
from graphlib import CycleError, TopologicalSorter
from uuid import UUID, uuid4, uuid5

from .adapters import RetryLater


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
            db.executescript(SCHEMA)

    def operate(self, name, args):
        methods = {"arrange": self.arrange, "submit-plan": self.submit, "plan": self.view,
                   "finish-plan": self.finish, "revise-step": self.revise}
        return methods[name](**args)

    def _plan(self, db, room, plan, sender=None):
        row = self.bridge._one(db, "SELECT * FROM plans WHERE id=? AND room=?", (plan, room), "找不到计划。")
        if sender is not None and row["owner"] != sender:
            raise ValueError("只有发起这份计划的聊天可以操作。")
        return row

    def arrange(self, room, sender, goal, request=None):
        goal = required({"goal": goal}, "goal")
        plan = str(UUID(request)) if request else str(uuid4())
        with self.bridge.connection(write=True) as db:
            self.bridge._member(db, room, sender)
            if sender.partition(":")[0] not in self.bridge.adapters:
                raise ValueError("请选择协调助手。")
            if db.execute("SELECT 1 FROM plans WHERE id=?", (plan,)).fetchone():
                if self._plan(db, room, plan, sender)["goal"] != goal:
                    raise ValueError("提交编号已用于另一个目标。")
                return {"plan": plan}
            msg = self.bridge._message(db, room, None, sender, [sender], "plan_request", goal)
            db.execute("INSERT INTO plans(id,room,owner,goal,prompt) VALUES (?,?,?,?,?)",
                       (plan, room, sender, goal, msg["id"]))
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

    def _steps(self, db, plan):
        rows = db.execute("""SELECT s.*,t.target AS worker,t.outcome,t.result,t.verified,t.artifacts,t.status,
            d.status AS sent,d.error AS send_error FROM plan_steps s LEFT JOIN tasks t ON t.id=s.task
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
            result.append({**dict(plan), "state": state, "error": delivery["error"] if delivery else None,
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
            if not step or p["final_prompt"] or step["task"] and step["outcome"] not in {"blocked", "failed", "cancelled"}:
                raise ValueError("仅能调整尚未派出或已明确失败、受阻、取消的任务。")
            spec = json.loads(step["spec"])
            if spec["target"] and "target" in changes and spec["target"] != changes["target"] and sender:
                raise ValueError("由网页用户更改指定聊天。")
            spec.update(changes)
            if spec["target"] == p["owner"]:
                raise ValueError("请用另一条聊天接单。")
            specs = self._normalize([spec if k == key else json.loads(s["spec"]) for k, s in steps.items()])
            db.execute("""UPDATE plan_steps SET spec=?,task=NULL,source=NULL,attempt=attempt+(task IS NOT NULL),error=''
                          WHERE plan=? AND key=?""", (json.dumps(specs[key], ensure_ascii=False), plan, key))
        self.changed.set()
        return {"plan": plan, "key": key}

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
                for step in steps.values():
                    if step["task"] and step["sent"] == "failed" and not step["outcome"]:
                        self._reroute_refused(plan, step)
                if all(step["outcome"] == "complete" for step in steps.values()):
                    with bridge.connection(write=True) as db:
                        if db.execute("SELECT final_prompt FROM plans WHERE id=?", (plan["id"],)).fetchone()[0]:
                            continue
                        msg = bridge._message(db, plan["room"], None, plan["owner"], [plan["owner"]], "plan_results",
                                         self._results(db, steps.values()))
                        self._bind(db, msg, plan["owner"], "finish-plan")
                        db.execute("UPDATE plans SET final_prompt=? WHERE id=?", (msg["id"], plan["id"]))
                    bridge.wake.set()
                    continue
                for step in steps.values():
                    if step["task"] or step["error"] or any(steps[k]["outcome"] != "complete" for k in step["depends"]):
                        continue
                    self._dispatch_ready(plan, step, steps)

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
                    msg = bridge._dispatch(db, plan["room"], task, plan["owner"], addr, plan["project"],
                                           title, step["role"], step["requirements"], context)
                    self._bind(db, msg, addr, "deliver")
                    db.execute("INSERT INTO plan_attempts VALUES (?,?,?,?)", (task, plan["id"], step["key"], step["attempt"]))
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
