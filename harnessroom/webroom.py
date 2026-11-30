"""Browser operations for the trusted local operator."""
import hashlib
import json
import time
from uuid import UUID

from .adapters import RetryLater
from . import gitwork

USER = "local:user"
SCHEMA = """
CREATE TABLE IF NOT EXISTS web_names (
    room TEXT NOT NULL, address TEXT NOT NULL, name TEXT NOT NULL, PRIMARY KEY(room,address)
);
CREATE TABLE IF NOT EXISTS web_requests (
    request TEXT PRIMARY KEY, signature TEXT NOT NULL, message TEXT NOT NULL UNIQUE REFERENCES messages(id)
);
CREATE TABLE IF NOT EXISTS web_tasks (task TEXT PRIMARY KEY REFERENCES tasks(id));
CREATE TABLE IF NOT EXISTS web_turns (
    message TEXT NOT NULL, target TEXT NOT NULL, cursor TEXT, reply TEXT, error TEXT,
    checked REAL NOT NULL DEFAULT 0, PRIMARY KEY(message,target),
    FOREIGN KEY(message,target) REFERENCES deliveries(message,target)
);
"""
RELATIONS = """
FROM messages m JOIN deliveries d ON d.message=m.id
WHERE m.room=? AND d.status='sent' AND m.sender!=? AND d.target!=?
AND m.kind IN ('message','question','reply','update')
"""


class WebRoom:
    def __init__(self, bridge):
        self.bridge = bridge
        with bridge.connection(write=True) as db:
            db.executescript(SCHEMA)
            db.execute("UPDATE deliveries SET status='uncertain', error='请在原会话核对是否送达' WHERE status='submitting'")

    def rooms(self, workspace=None):
        space = self.bridge.workspaces.get(workspace)
        with self.bridge.connection() as db:
            return [dict(r) for r in db.execute("""SELECT r.* FROM rooms r JOIN room_workspaces w
                    ON w.room=r.id WHERE w.workspace=? ORDER BY r.rowid DESC""", (space["id"],))]

    def scope(self, room, workspace=None):
        space = self.bridge.workspaces.get(workspace)
        with self.bridge.connection() as db:
            row = db.execute("""SELECT r.owner FROM rooms r JOIN room_workspaces w ON w.room=r.id
                             WHERE r.id=? AND w.workspace=?""", (room, space["id"])).fetchone()
            if not row:
                raise ValueError("当前项目里没有这个房间。")
            return row['owner']

    def operate(self, name, args):
        catalog = self.bridge.workspaces
        if name == 'workspaces':
            return {'items': catalog.all(), 'default': catalog.default, 'hosts': list(self.bridge.adapters)}
        if name == 'register':
            return catalog.register(args['path'], args.get('name', ''))
        if name == 'directories':
            return self.bridge._native(args['harness'], 'projects')
        if name == 'group-chat':
            host, session = args['address'].split(':', 1)
            self.bridge._adapter(host)
            return catalog.assist(host, session)
        space = catalog.get(args.get('workspace'))
        project = space['path']
        if name == 'branches':
            return gitwork.branches(project)
        if name == 'connections':
            return catalog.connections(space['id'])
        if name == 'connect-host':
            return catalog.connect(space, args['harness'], args.get('native_id'))
        if name == 'new-chat':
            return catalog.create_chat(space, args['harness'], args['title'], args['request'])
        if name == 'rooms':
            return {'rooms': self.rooms(space['id']), 'hosts': list(self.bridge.adapters)}
        if name == 'sessions':
            return self.bridge.sessions(args['harness'], project)
        if name == 'group-candidates':
            if args.get('all_projects'):
                rows, errors = {}, []
                for item in catalog.all():
                    try:
                        for chat in catalog.candidates(item, args['harness']):
                            rows.setdefault(chat['address'], {**chat, 'folder': item['path']})
                    except (RuntimeError, ValueError, OSError) as exc:
                        errors.append(f"{item['name']} · {exc}")
                if errors and not rows:
                    raise ValueError(errors[0])
                return list(rows.values())
            return catalog.candidates(space, args['harness'])
        if name == 'create':
            if not args['name'].strip():
                raise ValueError("请填写房间名。")
            return self.bridge.create_room(args['name'], args.get('goal', ''), args['owner'], project)
        room = args['room']
        owner = self.scope(room, space['id'])
        if name == 'changes':
            with self.bridge.connection() as db:
                row = self.bridge._one(db, """SELECT g.base,g.revision FROM git_jobs g JOIN tasks t ON t.id=g.task
                    WHERE g.task=? AND t.room=? AND g.revision IS NOT NULL""", (args['task'], room), "找不到代码交付。")
            return gitwork.output(project, 'diff', '--no-ext-diff', '--no-textconv', row['base'], row['revision'])
        if name == 'arrange':
            return self.bridge.planner.arrange(room, args.get('sender', owner), args['goal'], args['request'], args.get('branch'))
        if name == 'revise-step':
            return self.bridge.planner.revise(room, args['plan'], args['key'], args['changes'])
        if name == 'stop':
            target = args.get('target')
            if args.get('task'):
                with self.bridge.connection() as db:
                    target = self.bridge._task(db, room, args['task'])['target']
            return self.bridge.interrupt(room, target, USER, args['request'])
        if name == 'snapshot':
            return self.snapshot(room, args.get('before'), args.get('after'), args.get('visible_from'))
        if name == 'relations':
            return self.relations(room, args.get('pair'))
        if name == 'task-messages':
            return self.bridge.room(room, args['task'])['messages']
        if name == 'send':
            return self.send(room, args)
        if name in ('invite', 'name'):
            target = args['target']
            if name == 'invite':
                self.ensure_user(room)
                self.bridge.invite(room, USER, target, project)
            with self.bridge.connection(write=True) as db:
                self.bridge._member(db, room, target)
                if args.get('name', '').strip():
                    db.execute("INSERT OR REPLACE INTO web_names VALUES (?,?,?)",
                               (room, target, args['name'].strip()))
            return {}
        if name == 'dispatch':
            if USER in (args['sender'], args['target']):
                raise ValueError("请选择原生助手。")
            return self.bridge.dispatch(room, args['sender'], args['target'], project, args['role'], args['text'], via_web=True)
        if name in ('search', 'thread'):
            if name == 'search':
                return self.bridge.search(room, owner, args['query'], args.get('author'))
            return self.bridge.history(room, owner, message=args['message'])
        if name == 'retry':
            with self.bridge.connection() as db:
                self.bridge._one(db, "SELECT id FROM messages WHERE room=? AND id=?",
                                 (room, args['message']), "消息不在本房间")
            return self.bridge.retry(args['message'], args.get('target'))
        if name == 'reread':
            with self.bridge.connection(write=True) as db:
                db.execute("""UPDATE web_turns SET error=NULL,checked=0 WHERE message IN
                    (SELECT id FROM messages WHERE room=? AND id=?) AND target=? AND cursor IS NOT NULL
                    AND reply IS NULL""", (room, args['message'], args['target']))
            return {}
        raise ValueError("未知网页操作。")

    def ensure_user(self, room):
        with self.bridge.connection(write=True) as db:
            self._join_user(db, room)

    @staticmethod
    def _join_user(db, room):
        db.execute("""INSERT OR IGNORE INTO members SELECT m.room,?,m.project,'用户' FROM members m
                   JOIN rooms r ON m.room=r.id AND m.address=r.owner WHERE r.id=?""", (USER, room))

    def snapshot(self, room, before=None, after=None, visible_from=None):
        with self.bridge.connection() as db:
            members = [dict(r) for r in db.execute("""SELECT m.address,m.title,n.name,
                (SELECT role FROM tasks t WHERE t.room=m.room AND t.target=m.address AND role!='' ORDER BY rowid LIMIT 1) AS role
                FROM members m LEFT JOIN web_names n USING(room,address) WHERE m.room=? ORDER BY m.rowid""", (room,))]
            tasks = [dict(r) for r in db.execute("""
                SELECT t.*, m.id AS assignment, outgoing.status AS assignment_status, outgoing.error AS assignment_error,
                       incoming.status AS return_status, incoming.error AS return_error, w.task IS NOT NULL AS via_web
                FROM tasks t LEFT JOIN messages m ON m.task=t.id AND m.kind='dispatch'
                LEFT JOIN web_tasks w ON w.task=t.id
                LEFT JOIN deliveries outgoing ON outgoing.message=m.id AND outgoing.target=t.target
                LEFT JOIN deliveries incoming ON incoming.message=t.delivery AND incoming.target=t.sender
                WHERE t.room=? ORDER BY t.rowid DESC""", (room,))]
            for task in tasks:
                task['artifacts'] = json.loads(task['artifacts'] or '[]')
            newest_first = after is None
            bound = (' AND sequence<?', (int(before),)) if before is not None else ('', ())
            if not newest_first:
                bound = (' AND sequence>?', (int(after),))
            direction = 'DESC' if newest_first else 'ASC'
            rows = list(db.execute(f"SELECT * FROM messages WHERE room=?{bound[0]} ORDER BY sequence {direction} LIMIT 51",
                                   (room, *bound[1])))
            messages = [self.bridge._view(db, r) for r in rows[:50]]
            if newest_first:
                messages.reverse()
            first = int(visible_from) if visible_from is not None else (
                messages[0]['sequence'] if messages else after or 0)
            states = [dict(r) for r in db.execute("""SELECT d.message,d.target,d.status,d.error,
                g.stopped,w.message IS NOT NULL AS web_input,w.reply,w.error AS reply_error FROM deliveries d JOIN messages m ON m.id=d.message
                LEFT JOIN generation_receipts g USING(message,target)
                LEFT JOIN web_turns w USING(message,target) WHERE m.room=? AND m.sequence>=?""", (room, first))]
            return dict(members=members, tasks=tasks, plans=self.bridge.planner.snapshot(db, room),
                        messages=messages, more=len(rows) > 50, states=states)

    def relations(self, room, pair=None):
        with self.bridge.connection() as db:
            rows = db.execute("SELECT m.id,m.sender,d.target,m.body,m.sequence " +
                              RELATIONS+" ORDER BY m.sequence", (room, USER, USER))
            pairs = set()
            records = []
            for r in rows:
                key = tuple(sorted((r['sender'].split(':', 1)[0], r['target'].split(':', 1)[0])))
                if key[0] == key[1]:
                    continue
                pairs.add(key)
                if pair and list(key) == sorted(pair):
                    records.append(dict(r))
            return dict(pairs=sorted(pairs), messages=records)

    def send(self, room, args):
        text = args['text']
        targets = args.get('targets', [])
        if not isinstance(text, str) or not text.strip() or not isinstance(targets, list):
            raise ValueError("请填写消息并选择收件人。")
        if not all(isinstance(t, str) for t in targets):
            raise ValueError("请选择房间成员。")
        targets = list(dict.fromkeys(targets))
        request = str(UUID(args['request']))
        parent = args.get('reply_to')
        signature = hashlib.sha256(json.dumps([room, text, targets, parent],
                                   ensure_ascii=False).encode()).hexdigest()
        with self.bridge.connection(write=True) as db:
            prev = db.execute("SELECT * FROM web_requests WHERE request=?", (request,)).fetchone()
            if prev:
                if signature != prev['signature']:
                    raise ValueError("发送编号已经使用。")
                return {'id': prev['message']}
            for target in targets:
                self.bridge._member(db, room, target)
                if target == USER:
                    raise ValueError("请选择助手。")
            if parent:
                self.bridge._one(db, "SELECT id FROM messages WHERE id=? AND room=?", (parent, room), "引用消息不在房间。")
            self._join_user(db, room)
            message = self.bridge._message(db, room, None, USER, targets,
                                           'question' if targets else 'message', text, parent)
            db.execute("INSERT INTO web_requests VALUES (?,?,?)", (request, signature, message['id']))
            db.executemany("INSERT INTO web_turns(message,target) VALUES (?,?)",
                           [(message['id'], t) for t in targets])
        self.bridge.wake.set()
        return message

    def collect(self):
        while not self.bridge.stopping.is_set():
            if not self.collect_one():
                self.bridge.stopping.wait(.5)

    def collect_one(self):
        with self.bridge.connection() as db:
            row = db.execute("""SELECT w.*,m.room,m.body,b.project FROM web_turns w
                JOIN messages m ON m.id=w.message JOIN members b ON b.room=m.room AND b.address=w.target
                WHERE w.cursor IS NOT NULL AND w.reply IS NULL AND w.error IS NULL AND w.checked<?
                AND NOT EXISTS (SELECT 1 FROM generation_receipts g WHERE g.message=w.message AND g.target=w.target AND g.stopped=1)
                ORDER BY w.checked LIMIT 1""", (time.time()-1,)).fetchone()
        if not row:
            return False
        host, session = row['target'].split(':', 1)
        answer = error = None
        try:
            answer = self.bridge._native(
                host, 'chat_reply', row['project'], session, json.loads(row['cursor']), row['body'])
            if isinstance(answer, dict):
                answer, error = answer['answer'], answer['notice']
        except RetryLater:
            pass
        except (ValueError, RuntimeError, OSError, KeyError, TypeError) as exc:
            error = str(exc)
        with self.bridge.connection(write=True) as db:
            reply = None
            if db.execute("SELECT 1 FROM generation_receipts WHERE message=? AND target=? AND stopped=1",
                          (row['message'], row['target'])).fetchone():
                return True
            existing = db.execute("SELECT reply,error FROM web_turns WHERE message=? AND target=?",
                                  (row['message'], row['target'])).fetchone()
            if existing['reply'] or existing['error']:
                return True
            if answer:
                reply = self.bridge._message(db, row['room'], None, row['target'],
                                             [], 'reply', answer, row['message'])['id']
            db.execute("UPDATE web_turns SET reply=?,error=?,checked=? WHERE message=? AND target=?",
                       (reply, error, time.time(), row['message'], row['target']))
        return True
