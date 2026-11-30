import hashlib
import hmac
import json
import os
import secrets
import shlex
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from pathlib import Path

from .adapters import RetryLater, Unconfirmed
from .native_tool import invoke as invoke_native
from .webroom import WebRoom, USER
from .workspaces import Workspaces, path_key
from .planning import Planner
from . import gitwork


SCHEMA = """
CREATE TABLE IF NOT EXISTS rooms (
    id TEXT PRIMARY KEY, project TEXT NOT NULL, goal TEXT NOT NULL, owner TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS members (
    room TEXT NOT NULL REFERENCES rooms(id), address TEXT NOT NULL, project TEXT NOT NULL, title TEXT NOT NULL,
    PRIMARY KEY (room, address)
);
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY, room TEXT NOT NULL REFERENCES rooms(id),
    sender TEXT NOT NULL, target TEXT NOT NULL, role TEXT NOT NULL,
    requirements TEXT NOT NULL, context TEXT NOT NULL, status TEXT NOT NULL,
    outcome TEXT, result TEXT, artifacts TEXT, verified TEXT, delivery TEXT
);
CREATE TABLE IF NOT EXISTS messages (
    id TEXT NOT NULL UNIQUE, room TEXT NOT NULL REFERENCES rooms(id),
    task TEXT REFERENCES tasks(id), sender TEXT NOT NULL, reference_target TEXT,
    kind TEXT NOT NULL, body TEXT NOT NULL, reply_to TEXT REFERENCES messages(id),
    sequence INTEGER PRIMARY KEY AUTOINCREMENT
);
CREATE TABLE IF NOT EXISTS deliveries (
    message TEXT NOT NULL REFERENCES messages(id), target TEXT NOT NULL, decisions TEXT NOT NULL,
    status TEXT NOT NULL, error TEXT, retry_at REAL NOT NULL DEFAULT 0, PRIMARY KEY(message, target)
);
CREATE TABLE IF NOT EXISTS decisions (
    id TEXT PRIMARY KEY, room TEXT NOT NULL REFERENCES rooms(id),
    task TEXT NOT NULL REFERENCES tasks(id), sender TEXT NOT NULL, target TEXT,
    body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS generation_receipts (
    message TEXT NOT NULL, target TEXT NOT NULL, receipt TEXT NOT NULL, stopped INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(message,target), FOREIGN KEY(message,target) REFERENCES deliveries(message,target)
);
CREATE TABLE IF NOT EXISTS stop_proofs (
    message TEXT PRIMARY KEY REFERENCES messages(id), digest BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS stop_requests (
    id TEXT PRIMARY KEY, room TEXT NOT NULL, target TEXT NOT NULL, actor TEXT NOT NULL,
    message TEXT, status TEXT NOT NULL, detail TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS stop_replays (
    id TEXT PRIMARY KEY, original TEXT NOT NULL REFERENCES stop_requests(id),
    room TEXT NOT NULL, target TEXT NOT NULL, actor TEXT NOT NULL, message TEXT
);
"""


def address_parts(address):
    harness, separator, session = address.partition(":")
    if not separator or not harness or not session:
        raise ValueError("Use a native address in harness:session format.")
    return harness, session


def new_id():
    return uuid.uuid4().hex


class Bridge:
    def __init__(self, database, adapters, cli_command=(), allowed_project=None, preferences=()):
        self.database = database
        self.adapters = {adapter.name: adapter for adapter in adapters}
        self.cli_command = tuple(cli_command)
        self.allowed_project = Path(allowed_project).resolve() if allowed_project else None
        self.native_locks = {name: threading.RLock() for name in self.adapters}
        self.wake = threading.Event()
        self.stopping = threading.Event()
        with self.connection() as db:
            db.executescript(SCHEMA)
            db.execute("UPDATE stop_requests SET status='unknown' WHERE status='stopping'")
        self.workspaces = Workspaces(self)
        self.web = WebRoom(self)
        self.planner = Planner(self, preferences)

    @contextmanager
    def connection(self, write=False):
        db = sqlite3.connect(self.database)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys = ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            with db:
                yield db
        finally:
            db.close()

    def _adapter(self, harness):
        if harness not in self.adapters:
            raise ValueError(f"Harness is not configured: {harness}")
        return self.adapters[harness]

    def _native(self, harness, operation, *args):
        adapter = self._adapter(harness)
        with self.native_locks[harness]:
            return getattr(adapter, operation)(*args)

    def projects(self, harness=None):
        names = [harness] if harness else list(self.adapters)
        projects = {name: self._native(name, "projects") for name in names}
        allowed = {path_key(w["path"]) for w in self.workspaces.all()}
        return {name: [item for item in rows if path_key(item["project"]) in allowed]
                for name, rows in projects.items()}

    def sessions(self, harness, project):
        self._check_project(project)
        return [
            {**item, "address": f"{harness}:{item['session']}"}
            for item in self._native(harness, "sessions", project)
        ]

    def create_project(self, harness, path, label=None):
        self._check_project(path)
        return {"project": self._native(harness, "create_project", path, label)}

    def create_session(self, harness, project, title, request=None):
        return self.workspaces.create_chat(self.workspaces.folder(project), harness, title,
                                           request or str(uuid.uuid4()))

    def _check_project(self, project):
        self.workspaces.folder(project)

    def _check_session(self, project, address):
        harness, session = address_parts(address)
        if hasattr(self.adapters.get(harness), "session_title"):
            return self._native(harness, "session_title", project, session)
        for item in self._native(harness, "sessions", project):
            if item["session"] == session:
                return item.get("title") or address
        raise ValueError(f"Session {address} was not found in project {project}.")

    @staticmethod
    def _one(db, sql, args, missing):
        row = db.execute(sql, args).fetchone()
        if row is None:
            raise ValueError(missing)
        return dict(row)

    def _member(self, db, room, address):
        return self._one(db, "SELECT * FROM members WHERE room=? AND address=?", (room, address),
                         f"{address} is not a member of room {room}.")

    def _task(self, db, room, task):
        return self._one(db, "SELECT * FROM tasks WHERE room=? AND id=?", (room, task),
                         f"Task {task} was not found in room {room}.")

    def native_tool(self, sender, operation, arguments, project=None):
        harness, session = address_parts(sender)
        if not isinstance(arguments, dict):
            raise ValueError("请提供操作参数。")
        if "turn_key" in arguments:
            arguments = dict(arguments)
            sender = self.planner.resolve_turn(sender, operation, arguments, arguments.pop("turn_key"))
            harness, session = address_parts(sender)
        recorded = None
        if arguments.get("room"):
            with self.connection() as db:
                recorded = self._member(db, arguments["room"], sender)["project"]
        if project:
            space = self.workspaces.folder(project)
        elif hasattr(self._adapter(harness), "session_folder"):
            space = self.workspaces.locate(harness, session)
        elif recorded:
            space = self.workspaces.folder(recorded)
        else:
            space = self.workspaces.locate(harness, session)
        if arguments.get("room"):
            self.web.scope(arguments["room"], space["id"])

        def request(name, args):
            if name in {"arrange", "plan", "submit-plan", "finish-plan", "revise-step"}:
                return self.planner.operate(name, args)
            if name == "stop":
                return self.stop_work(**args)
            if name == "projects":
                return {h: [r for r in rows if path_key(r["project"]) == path_key(space["path"])]
                        for h, rows in self.projects(**args).items()}
            if name == "rooms":
                allowed = {r["id"] for r in self.web.rooms(space["id"])}
                return [r for r in self.rooms(**args) if r["id"] in allowed]
            return getattr(self, name.replace("-", "_"))(**args)

        return invoke_native(request, space["path"], sender, operation, arguments)

    def stop_work(self, room, sender, target, message=None, task=None, request=None):
        if sender == USER or bool(message) == bool(task):
            raise ValueError("请指定自己发起的一条原消息或派单。")
        with self.connection() as db:
            self._member(db, room, sender)
            if sender.startswith("antigravity:"):
                message, _, proof = (message or "").partition(".")
                stored = db.execute("SELECT digest FROM stop_proofs WHERE message=?", (message,)).fetchone()
                if not proof or not stored or not hmac.compare_digest(stored[0], hashlib.sha256(proof.encode()).digest()):
                    raise ValueError("请把自己发起工作时工具返回的 stop_reference 作为 message。")
            if task:
                message = self._one(db, "SELECT id FROM messages WHERE room=? AND task=? AND kind='dispatch'",
                                    (room, task), "找不到原派单。")["id"]
            original = db.execute("""SELECT m.id,g.receipt FROM messages m JOIN deliveries d ON d.message=m.id
                LEFT JOIN generation_receipts g USING(message,target)
                WHERE m.room=? AND m.id=? AND m.sender=? AND d.target=?
                AND m.kind IN ('question','message','dispatch')
                AND NOT (m.kind='dispatch' AND EXISTS (SELECT 1 FROM web_tasks WHERE task=m.task))""",
                (room, message, sender, target)).fetchone()
            if not original:
                raise ValueError("只能停止自己向该成员发起的工作。")
            if not original["receipt"]:
                return {"status": "unmatched"}
        return self.interrupt(room, target, sender, request or new_id(), message, original["receipt"])

    def interrupt(self, room, target, actor, request, message=None, expected=None):
        request = str(uuid.UUID(request))
        with self.connection(write=True) as db:
            project = self._member(db, room, target)["project"]
            self._check_project(project)
            if target == USER:
                raise ValueError("请选择原生助手。")
            row = db.execute("""SELECT room,target,actor,message,status,detail FROM stop_requests WHERE id=?
                UNION ALL SELECT a.room,a.target,a.actor,a.message,r.status,r.detail FROM stop_replays a
                JOIN stop_requests r ON r.id=a.original WHERE a.id=?""", (request, request)).fetchone()
            if row:
                if (row["room"], row["target"], row["actor"], row["message"]) != (room, target, actor, message):
                    raise ValueError("停止请求编号已使用。")
                return {"status": row["status"], "detail": row["detail"]}
            pending = db.execute("SELECT * FROM stop_requests WHERE target=? AND status='stopping'", (target,)).fetchone()
            if pending:
                if (actor, room, message) != (pending["actor"], pending["room"], pending["message"]):
                    db.execute("INSERT INTO stop_requests(id,room,target,actor,message,status) VALUES (?,?,?,?,?,'busy')",
                               (request, room, target, actor, message))
                    return {"status": "busy"}
                db.execute("INSERT INTO stop_replays VALUES (?,?,?,?,?,?)",
                           (request, pending["id"], room, target, actor, message))
                return {"status": "stopping"}
            db.execute("INSERT INTO stop_requests(id,room,target,actor,message,status) VALUES (?,?,?,?,?,'stopping')",
                       (request, room, target, actor, message))
        host, session = address_parts(target)
        with self.native_locks.get(host, nullcontext()):
            try:
                result = self._adapter(host).interrupt(project, session, json.loads(expected) if expected else None)
            except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error) as exc:
                result = {"status": "unknown", "detail": str(exc)}
            with self.connection(write=True) as db:
                for receipt in result.get("stopped_receipts", []):
                    db.execute("UPDATE generation_receipts SET stopped=1 WHERE target=? AND receipt=?",
                               (target, json.dumps(receipt)))
                db.execute("UPDATE stop_requests SET status=?,detail=? WHERE id=?",
                           (result["status"], result.get("detail", ""), request))
        return {k: v for k, v in result.items() if k != "stopped_receipts"}

    def create_room(self, project, goal, owner, owner_project):
        space = self.workspaces.folder(owner_project)
        title = self._check_session(owner_project, owner)
        room = {"id": new_id(), "project": project, "goal": goal, "owner": owner}
        with self.connection(write=True) as db:
            db.execute("INSERT INTO rooms VALUES (:id, :project, :goal, :owner)", room)
            db.execute("INSERT INTO room_workspaces VALUES (?,?)", (room["id"], space["id"]))
            db.execute("INSERT INTO members VALUES (?, ?, ?, ?)", (room["id"], owner, owner_project, title))
        return room

    def room(self, room, task=None):
        with self.connection() as db:
            result = self._one(db, "SELECT * FROM rooms WHERE id=?", (room,), f"Room {room} was not found.")
            if task:
                self._task(db, room, task)
            clause, keys = ("room=? AND id=?", (room, task)) if task else ("room=?", (room,))
            correspondence = ("room=? AND task=?" if task else "room=?")
            result["members"] = [
                {**dict(row), "roles": [
                    role["role"] for role in db.execute(
                        "SELECT DISTINCT role FROM tasks WHERE room=? AND target=? ORDER BY role",
                        (room, row["address"]),
                    )
                ]}
                for row in db.execute("SELECT * FROM members WHERE room=? ORDER BY rowid", (room,))
            ]
            result["tasks"] = [
                {**dict(row), "artifacts": json.loads(row["artifacts"] or "[]")}
                for row in db.execute(f"SELECT * FROM tasks WHERE {clause} ORDER BY rowid", keys)
            ]
            result["messages"] = [
                self._view(db, row)
                for row in db.execute(f"SELECT * FROM messages WHERE {correspondence} ORDER BY rowid", keys)
            ]
            result["decisions"] = [
                dict(row)
                for row in db.execute(f"SELECT * FROM decisions WHERE {correspondence} ORDER BY rowid", keys)
            ]
        return result

    def rooms(self, sender):
        with self.connection() as db:
            return [dict(row) for row in db.execute(
                "SELECT r.* FROM rooms r JOIN members m ON m.room=r.id WHERE m.address=? ORDER BY r.rowid",
                (sender,),
            )]

    def _join(self, db, room, sender, target, project, title):
        member = self._member(db, room, sender)
        if Path(member["project"]).resolve() != Path(project).resolve():
            raise ValueError("Choose a session in the same project.")
        inserted = db.execute("INSERT OR IGNORE INTO members VALUES (?, ?, ?, ?)",
                              (room, target, project, title)).rowcount
        if inserted:
            self._message(db, room, None, sender, [], "join", f"{sender} 邀请 {title} ({target}) 加入房间",
                          reference_target=target)
        return bool(inserted)

    def invite(self, room, sender, target, project):
        self._check_project(project)
        title = self._check_session(project, target)
        with self.connection(write=True) as db:
            joined = self._join(db, room, sender, target, project, title)
        return {"room": room, "address": target, "joined": joined}

    @staticmethod
    def _view(db, row):
        item = dict(row)
        deliveries = [dict(r) for r in db.execute(
            """SELECT d.target,d.status,d.error,d.retry_at,d.decisions,g.stopped FROM deliveries d
            LEFT JOIN generation_receipts g USING(message,target) WHERE d.message=? ORDER BY d.rowid""",
            (item["id"],))]
        decisions = {}
        for delivery in deliveries:
            for decision in json.loads(delivery.pop("decisions")):
                decisions[decision["id"]] = decision
        statuses = {d["status"] for d in deliveries}
        item["target"] = item.pop("reference_target")
        item.update(deliveries=deliveries, decisions=list(decisions.values()),
                    status="mixed" if len(statuses) > 1 else next(iter(statuses), "recorded"))
        if len(deliveries) == 1:
            item.update(deliveries[0])
        return item

    def _message(self, db, room, task, sender, recipients, kind, body, reply_to=None, reference_target=None):
        message = new_id()
        db.execute("""INSERT INTO messages (id, room, task, sender, kind, body, reply_to, reference_target)
                      VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                   (message, room, task, sender, kind, body, reply_to, reference_target))
        for target in recipients:
            decisions = [dict(row) for row in db.execute(
                """SELECT id, body FROM decisions WHERE room=? AND sender=?
                   AND ((task=? AND (target IS NULL OR target=? OR ?='delivery'))
                        OR (task IS NOT ? AND target=?)) ORDER BY rowid""",
                (room, sender, task, target, kind, task, target),
            )]
            db.execute("INSERT INTO deliveries(message,target,status,decisions) VALUES (?,?,'pending',?)",
                       (message, target, json.dumps(decisions)))
        result = self._view(db, db.execute("SELECT * FROM messages WHERE id=?", (message,)).fetchone())
        # A project-bound Antigravity MCP server can be shared by several chats.
        # Only the originating tool call sees this receipt; room/history exposes the public ID.
        if sender.startswith("antigravity:") and recipients and kind in {"question", "message", "dispatch"}:
            proof = secrets.token_urlsafe(24)
            db.execute("INSERT INTO stop_proofs VALUES (?,?)", (message, hashlib.sha256(proof.encode()).digest()))
            result["stop_reference"] = message + "." + proof
        return result

    def history(self, room, sender, after=0, limit=50, message=None):
        with self.connection() as db:
            self._member(db, room, sender)
            if message:
                original = self._one(db, "SELECT * FROM messages WHERE room=? AND id=?", (room, message),
                                     "Message not found in this room.")
                root = original["reply_to"] or message
                rows = db.execute("""SELECT * FROM messages WHERE room=? AND (id=? OR reply_to=? OR id=? OR reply_to=?)
                                     ORDER BY sequence""", (room, root, root, message, message))
            else:
                if type(limit) is not int or limit <= 0 or type(after) is not int or after < 0:
                    raise ValueError("Use a positive limit and a nonnegative message cursor.")
                rows = db.execute("SELECT * FROM messages WHERE room=? AND sequence>? ORDER BY sequence LIMIT ?",
                                  (room, after, limit))
            return [self._view(db, row) for row in rows]

    def search(self, room, sender, query, author=None, task=None):
        if not isinstance(query, str) or not query.strip():
            raise ValueError("Provide a keyword.")
        with self.connection() as db:
            self._member(db, room, sender)
            rows = db.execute("""SELECT *, instr(body, ?) AS position FROM messages
                                 WHERE room=? AND instr(body, ?)>0 AND (? IS NULL OR sender=?)
                                 AND (? IS NULL OR task=?) ORDER BY sequence""",
                              (query, room, query, author, author, task, task))
            matches = []
            for row in rows:
                start = row["position"] - 1
                match = {key: row[key] for key in ("id", "room", "task", "sender", "reply_to", "sequence")}
                match["snippet"] = row["body"][max(0, start - 60):start + len(query) + 60]
                matches.append(match)
            return matches

    def _resolve(self, db, room, name):
        rows = db.execute("""SELECT DISTINCT m.address FROM members m LEFT JOIN tasks t
                             ON t.room=m.room AND t.target=m.address
                             WHERE m.room=? AND (m.address=? OR m.title=? OR t.role=?) ORDER BY m.address""",
                          (room, name, name, name)).fetchall()
        addresses = [row["address"] for row in rows]
        if name in addresses:
            return name
        if len(addresses) != 1:
            raise ValueError(f"Choose a member for {name}. Candidates: {addresses}")
        return addresses[0]

    def post(self, room, sender, text, mentions=(), task=None, reply_to=None, kind="message"):
        if not isinstance(text, str) or not text.strip():
            raise ValueError("Provide message text.")
        if not isinstance(mentions, (list, tuple)) or not all(isinstance(t, str) for t in mentions):
            raise ValueError("Supply mentions as a list of member addresses or names.")
        if kind not in ("message", "question", "reply", "update") or (kind == "reply" and not reply_to):
            raise ValueError("Choose a supported message kind and quote the original when replying.")
        with self.connection(write=True) as db:
            self._member(db, room, sender)
            targets = list(dict.fromkeys(self._resolve(db, room, name) for name in mentions))
            if reply_to:
                orig = self._one(db, "SELECT * FROM messages WHERE room=? AND id=?", (room, reply_to),
                                 "Original message not found in this room.")
                received = db.execute("SELECT 1 FROM deliveries WHERE message=? AND target=?", (reply_to, sender))
                if not received.fetchone() or (targets and targets != [orig["sender"]]):
                    raise ValueError("Only an original recipient can reply to its sender.")
                if task is not None and task != orig["task"]:
                    raise ValueError("Reply on the original task.")
                task, targets, kind = orig["task"], [orig["sender"]], "reply"
            if task is not None:
                self._task(db, room, task)
            if sender in targets:
                raise ValueError("Choose another session for the message.")
            result = self._message(db, room, task, sender, targets, kind, text, reply_to)
        if result["deliveries"]:
            self.wake.set()
        return result

    def dispatch(self, room, sender, target, project, role, requirements, context="", required_harness=None, *, via_web=False):
        if not requirements.strip():
            raise ValueError("Describe what the assignee needs to deliver.")
        harness, _ = address_parts(target)
        if required_harness and harness != required_harness:
            raise ValueError(f"This task requires {required_harness}; the target uses {harness}.")
        if sender == target:
            raise ValueError("Choose another session for the task.")
        self._check_project(project)
        title = self._check_session(project, target)
        task = new_id()
        with self.connection(write=True) as db:
            message = self._dispatch(db, room, task, sender, target, project, title, role, requirements, context)
            if via_web:
                db.execute("INSERT INTO web_tasks VALUES (?)", (task,))
        self.wake.set()
        result = {"task": task, "session": target, "message": message["id"], "status": message["status"]}
        if not via_web and "stop_reference" in message:
            result["stop_reference"] = message["stop_reference"]
        return result

    def _dispatch(self, db, room, task, sender, target, project, title, role, requirements, context):
        self._join(db, room, sender, target, project, title)
        db.execute("""INSERT INTO tasks (id,room,sender,target,role,requirements,context,status)
                      VALUES (?,?,?,?,?,?,?,'pending')""",
                   (task, room, sender, target, role, requirements, context))
        return self._message(db, room, task, sender, [target], "dispatch", requirements)

    def send(self, room, task, sender, target, text, kind="message", reply_to=None):
        if not task or (kind == "reply") != bool(reply_to):
            raise ValueError("Supply a task and quote the original when replying.")
        if kind == "update":
            with self.connection(write=True) as db:
                self._task(db, room, task)
                self._member(db, room, sender)
                self._member(db, room, target)
                if sender == target:
                    raise ValueError("Choose another session for the message.")
                return self._message(db, room, task, sender, [], kind, text, reference_target=target)
        return self.post(room, sender, text, [target], task, reply_to, kind)

    def decision(self, room, task, sender, text, target=None):
        with self.connection(write=True) as db:
            self._task(db, room, task)
            self._member(db, room, sender)
            if target:
                self._member(db, room, target)
            decision = {"id": new_id(), "room": room, "task": task, "sender": sender,
                        "target": target, "body": text}
            db.execute("INSERT INTO decisions VALUES (:id, :room, :task, :sender, :target, :body)", decision)
        return decision

    def deliver(self, room, task, sender, outcome, text, artifacts=(), verified="", files=None, revision=None):
        if outcome not in ("complete", "blocked", "failed", "cancelled"):
            raise ValueError("Outcome must be complete, blocked, failed, or cancelled.")
        artifact_json = json.dumps(list(artifacts), ensure_ascii=False)
        with self.connection(write=True) as db:
            item = self._task(db, room, task)
            if item["target"] != sender:
                raise ValueError("Only the worker on this task can deliver its result.")
            if item["status"] == "not_sent":
                raise ValueError("这次派单已被原 App 拒收并改派。")
            if item["delivery"]:
                new_result = (outcome, text, artifact_json, verified)
                saved = (item["outcome"], item["result"], item["artifacts"], item["verified"])
                if new_result != saved:
                    raise ValueError("This task already has a result. Use send for follow-up information.")
                message = self._one(
                    db, "SELECT message AS id, status FROM deliveries WHERE message=?", (item["delivery"],),
                    "Task delivery was not found.",
                )
                return {"message": message["id"], "target": item["sender"], "status": message["status"],
                        **gitwork.receipt(db, task, revision)}
            gitwork.complete(db, task, outcome, verified, files, revision)
            receipt = gitwork.receipt(db, task, revision)
            message = self._message(db, room, task, sender, [item["sender"]], "delivery", text)
            db.execute(
                """UPDATE tasks SET outcome=?, result=?, artifacts=?, verified=?,
                   status='delivery_pending', delivery=? WHERE id=?""",
                (outcome, text, artifact_json, verified, message["id"], task),
            )
        self.wake.set()
        self.planner.changed.set()
        return {"message": message["id"], "target": message["target"], "status": message["status"], **receipt}

    def retry(self, message, target=None):
        with self.connection(write=True) as db:
            row = self._one(db, "SELECT * FROM messages WHERE id=?", (message,), "Message not found.")
            if row["task"] and row["kind"] == "dispatch" and self._task(db, row["room"], row["task"])["status"] == "not_sent":
                raise ValueError("这项工作已经改派，请查看当前负责人。")
            db.execute("""UPDATE deliveries SET status='pending', error=NULL, retry_at=0
                          WHERE message=? AND status IN ('waiting','failed') AND (? IS NULL OR target=?)""",
                       (message, target, target))
            result = self._view(db, row)
        self.wake.set()
        return {"message": message, "status": result["status"], "deliveries": result["deliveries"]}

    def _command(self, harness, *args):
        values = [*self.cli_command, *args]
        if os.name == "nt" and harness == "codex":
            return "& " + " ".join("'" + value.replace("'", "''") + "'" for value in values)
        return shlex.join(["python", *values[1:]] if os.name == "nt" else values)

    def _envelope(self, message, task, goal):
        planned = self.planner.envelope(message, task)
        if planned is not None:
            return planned
        lines = [
            f"[HarnessRoom message {message['id']}]",
            f"Type: {message['kind']}",
            f"Room: {message['room']}",
            f"From: {message['sender']}",
            f"To (your native address): {message['target']}",
            f"Room goal: {goal}",
        ]
        if task:
            lines.extend([f"Task: {task['id']}", f"Initiator and delivery address: {task['sender']}"])
        if message["reply_to"]:
            lines.append(f"In reply to: {message['reply_to']}")
        if message["kind"] == "dispatch":
            lines.append(f"Responsibility: {task['role']}")
            if task["context"]:
                lines.append(f"Task context: {task['context']}")
        if message["kind"] == "delivery":
            lines.extend([
                f"Outcome: {task['outcome']}",
                f"Artifacts: {task['artifacts']}",
                f"Verification: {task['verified'] or 'not specified'}",
            ])
        for item in json.loads(message["decisions"]):
            lines.append(f"User confirmed: {item['body']}")
        harness, _ = address_parts(message["target"])
        prompt_help = getattr(self.adapters.get(harness), "prompt_help", None)
        if prompt_help or self.cli_command:
            lines.extend([
                "",
                "Follow native approval rules. State whom you contacted and what you sent in this chat.",
                "If you are waiting for a reply, finish this turn. Incoming replies start a new turn.",
            ])
        if prompt_help:
            lines.extend(prompt_help(message))
        elif self.cli_command:
            common = [message["room"], message["task"]]
            source = ["--sender", message["target"]]
            tool_name = "the top-level DSH function harnessroom" if harness == "dsh" else "the HarnessRoom MCP tool"
            reply = {"room": message["room"], "reply_to": message["id"], "text": "REPLY"}
            lines.extend([
                f"If installed, call {tool_name} directly. It supplies your sender and project.",
                "Native reply: " + json.dumps({"operation": "post", "arguments": reply}),
                "Otherwise use the following commands in the project terminal.",
                "Find room members and the complete exchange:",
                self._command(harness, "room", message["room"]),
                "Reply if the sender needs an answer. Replace REPLY with your answer:",
                self._command(harness, "post", message["room"], *source, "--reply-to", message["id"], "--text", "REPLY"),
            ])
            if message["kind"] == "dispatch":
                lines.extend([
                    "Ask the relevant member a technical question using send --kind question and their address.",
                    "Ask the task initiator about user decisions and record decisions the local user gives you.",
                    self._command(harness, "decision", *common, *source, "--text", "USER DECISION"),
                    "When you have the task result, deliver it explicitly. Replace RESULT and set the outcome:",
                    self._command(harness, "deliver", *common, *source, "--outcome", "complete", "--text", "RESULT"),
                ])
        if message["kind"] == "delivery":
            lines.append("Use this result to continue your work as the original task initiator.")
        lines.extend(["", "Message from the above sender:", message["body"]])
        return "\n".join(lines)

    def pump_one(self):
        with self.connection(write=True) as db:
            message = db.execute(
                """SELECT m.*, candidate.target, candidate.decisions, w.message AS web_input FROM deliveries candidate
                   JOIN messages m ON candidate.message=m.id
                   LEFT JOIN web_turns w ON w.message=m.id AND w.target=candidate.target
                   WHERE candidate.status IN ('pending', 'waiting') AND candidate.retry_at <= ?
                   AND NOT EXISTS (
                       SELECT 1 FROM deliveries earlier
                       WHERE earlier.target = candidate.target AND earlier.rowid < candidate.rowid
                       AND earlier.status IN ('pending', 'waiting')
                   )
                   ORDER BY candidate.rowid LIMIT 1""",
                (time.time(),),
            ).fetchone()
            if not message:
                return False
            member = self._member(db, message["room"], message["target"])
            task = self._task(db, message["room"], message["task"]) if message["task"] else None
            goal = db.execute("SELECT goal FROM rooms WHERE id=?", (message["room"],)).fetchone()["goal"]
            if message["web_input"]:
                db.execute("UPDATE deliveries SET status='submitting' WHERE message=? AND target=?",
                           (message["id"], message["target"]))
        harness, session = address_parts(member["address"])
        # Publish the receipt before a stop or reply reader can observe the new native turn.
        with self.native_locks.get(harness, nullcontext()):
            self._submit(message, task, goal, member, harness, session)
        return True

    def _submit(self, message, task, goal, member, harness, session):
        cursor = None
        status, error, retry_at = "sent", None, 0
        try:
            if message["web_input"]:
                cursor = self._adapter(harness).start_chat(member["project"], session, message["body"], message["id"])
            elif member["address"] != USER:
                cursor = self._adapter(harness).deliver(member["project"], session, self._envelope(message, task, goal))
        except RetryLater as exc:
            status, error, retry_at = "waiting", str(exc), time.time() + 3
        except Unconfirmed as exc:
            status, error = "uncertain", str(exc)
        except (RuntimeError, ValueError, OSError, AttributeError, KeyError) as exc:
            status, error = "failed", str(exc)
        with self.connection(write=True) as db:
            if cursor is not None:
                receipt = cursor["checkpoint"] if harness == "astrbot" and isinstance(cursor, dict) else cursor
                db.execute("INSERT OR REPLACE INTO generation_receipts(message,target,receipt) VALUES (?,?,?)",
                           (message["id"], message["target"], json.dumps(receipt)))
                db.execute("UPDATE web_turns SET cursor=? WHERE message=? AND target=?",
                           (json.dumps(cursor), message["id"], message["target"]))
            db.execute("UPDATE deliveries SET status=?, error=?, retry_at=? WHERE message=? AND target=?",
                       (status, error, retry_at, message["id"], message["target"]))
            if status == "sent":
                if message["kind"] == "dispatch":
                    db.execute("UPDATE tasks SET status='assigned' WHERE id=? AND status='pending'", (task["id"],))
                if message["kind"] == "delivery":
                    db.execute("UPDATE tasks SET status='delivered' WHERE id=?", (task["id"],))

    def pump(self):
        while not self.stopping.is_set():
            self.wake.clear()
            if not self.pump_one():
                self.wake.wait(1)

    def stop(self):
        self.stopping.set()
        self.wake.set()
        self.planner.changed.set()
