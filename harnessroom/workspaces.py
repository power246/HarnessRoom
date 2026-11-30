"""Local folders, their native projects and receipts for new chats."""
import os
from pathlib import Path
from uuid import UUID, uuid4


SCHEMA = """
CREATE TABLE IF NOT EXISTS workspaces (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, path TEXT NOT NULL, path_key TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS room_workspaces (
    room TEXT PRIMARY KEY REFERENCES rooms(id), workspace TEXT NOT NULL REFERENCES workspaces(id));
CREATE TABLE IF NOT EXISTS project_connections (
    workspace TEXT REFERENCES workspaces(id), host TEXT, native_id TEXT, status TEXT NOT NULL,
    detail TEXT NOT NULL, PRIMARY KEY(workspace,host));
CREATE TABLE IF NOT EXISTS chat_creations (
    request TEXT PRIMARY KEY, workspace TEXT NOT NULL REFERENCES workspaces(id), host TEXT NOT NULL,
    title TEXT NOT NULL, session TEXT);
CREATE TABLE IF NOT EXISTS pending_chat_names (request TEXT PRIMARY KEY REFERENCES chat_creations(request));
CREATE TABLE IF NOT EXISTS chat_groups (
    host TEXT, session TEXT, workspace TEXT NOT NULL REFERENCES workspaces(id), status TEXT NOT NULL,
    detail TEXT NOT NULL, PRIMARY KEY(host,session));
"""


def path_key(path):
    return os.path.normcase(str(Path(path).resolve()))


def native_id(row):
    return row.get("project_id") or row.get("workspace_id")


class Workspaces:
    def __init__(self, bridge):
        self.bridge = bridge
        with bridge.connection() as db:
            db.executescript(SCHEMA)
        self.default = None
        if bridge.allowed_project:
            self.default = self.register(str(bridge.allowed_project), initial=True)["id"]
        with bridge.connection() as db:
            for row in db.execute("SELECT w.path,c.* FROM project_connections c JOIN workspaces w ON w.id=c.workspace"):
                self._select(row["host"], row["path"], row["native_id"])

    def register(self, path, name="", *, initial=False):
        folder = Path(path).expanduser()
        if not folder.is_absolute() or (not initial and not folder.is_dir()):
            raise ValueError("请填写本机已有文件夹的完整路径。")
        folder = folder.resolve()
        key = path_key(folder)
        with self.bridge.connection(write=True) as db:
            db.execute("INSERT OR IGNORE INTO workspaces VALUES (?,?,?,?)",
                       (uuid4().hex, name.strip() or folder.name or str(folder), str(folder), key))
            row = db.execute("SELECT * FROM workspaces WHERE path_key=?", (key,)).fetchone()
            # Old installations stored the real working folder on the room owner.
            for owner in db.execute("""SELECT r.id,m.project FROM rooms r JOIN members m
                    ON m.room=r.id AND m.address=r.owner LEFT JOIN room_workspaces rw ON rw.room=r.id
                    WHERE rw.room IS NULL"""):
                if path_key(owner["project"]) == key:
                    db.execute("INSERT INTO room_workspaces VALUES (?,?)", (owner["id"], row["id"]))
        return dict(row)

    def all(self):
        with self.bridge.connection() as db:
            return [dict(r) for r in db.execute("SELECT id,name,path FROM workspaces ORDER BY name,path")]

    def get(self, workspace=None):
        with self.bridge.connection() as db:
            row = db.execute("SELECT * FROM workspaces WHERE id=?", (workspace or self.default,)).fetchone()
            if row is None and not workspace and not self.default:
                row = db.execute("SELECT * FROM workspaces ORDER BY rowid LIMIT 1").fetchone()
            if row is None:
                raise ValueError("请先选择一个已登记的项目。")
            return dict(row)

    def folder(self, path):
        with self.bridge.connection() as db:
            row = db.execute("SELECT * FROM workspaces WHERE path_key=?", (path_key(path),)).fetchone()
            if row is None:
                raise ValueError(f"此文件夹尚未登记 (restricted): {path}")
            return dict(row)

    def connections(self, workspace):
        with self.bridge.connection() as db:
            return {r["host"]: dict(r) for r in db.execute(
                "SELECT * FROM project_connections WHERE workspace=?", (workspace,))}

    def _select(self, host, path, selected):
        adapter = self.bridge.adapters.get(host)
        if hasattr(adapter, "selected_projects"):
            if selected:
                adapter.selected_projects[Path(path).resolve()] = selected
            else:
                adapter.selected_projects.pop(Path(path).resolve(), None)

    def connect(self, space, host, selected=None):
        adapter = self.bridge._adapter(host)
        path = space["path"]
        with self.bridge.native_locks[host]:
            previous = self.connections(space["id"]).get(host, {}).get("native_id")
            configured = getattr(adapter, "selected_projects", {}).get(Path(path))
            target = selected or previous or configured
            choices = []
            try:
                if not Path(path).is_dir():
                    raise ValueError(f"找不到文件夹 {path}")
                def matches():
                    return [r for r in adapter.projects() if path_key(r["project"]) == path_key(path)]
                rows = matches()
                if not rows and not target:
                    adapter.create_project(path, space["name"])
                    rows = matches()
                chosen = next((r for r in rows if target and native_id(r) == target), None)
                if not chosen and (len(rows) > 1 or (target and rows)):
                    choices = [{"id": native_id(r), "name": r["label"] + (
                        " · 已配置收发程序" if r.get("sidecar") else "")} for r in rows if native_id(r)]
                    status, detail = "choose", "请选择原 App 里的项目。"
                elif rows:
                    chosen = chosen or rows[0]
                    if host == "codex" and not native_id(chosen):
                        raise ValueError("Codex 仅返回了工作目录，请在桌面添加该项目后重新检查。")
                    target = native_id(chosen)
                    self._select(host, path, target)
                    if host == "antigravity":
                        adapter.create_project(path, space["name"])  # check the running sidecar's identity
                    status, detail = "connected", chosen["label"]
                else:
                    raise ValueError("原 App 尚未列出这个项目，请重新检查。")
            except (RuntimeError, ValueError, OSError) as exc:
                self._select(host, path, previous or configured)
                status, detail = "pending", str(exc)
            with self.bridge.connection(write=True) as db:
                db.execute("INSERT OR REPLACE INTO project_connections VALUES (?,?,?,?,?)",
                           (space["id"], host, target if status == "connected" else previous, status, detail))
            return {"status": status, "detail": detail, "choices": choices}

    def locate(self, host, session):
        adapter = self.bridge._adapter(host)
        if hasattr(adapter, "session_folder"):
            folder = self.bridge._native(host, "session_folder", session)
            if folder:
                return self.folder(folder)
        else:
            found = []
            # Only ask about folders that this host actually knows.
            rows = self.bridge._native(host, "projects")
            paths = {path_key(row["project"]) for row in rows}
            for space in self.all():
                if path_key(space["path"]) in paths and any(r["session"] == session for r in
                        self.bridge._native(host, "sessions", space["path"])):
                    found.append(space)
            if len(found) == 1:
                return found[0]
        raise ValueError("无法确定这条聊天的工作文件夹。请在原 App 查看该聊天的项目。")

    def candidates(self, space, host):
        with self.bridge.connection() as db:
            saved = list(db.execute("""SELECT session,title FROM chat_creations
                         WHERE workspace=? AND host=? AND session IS NOT NULL ORDER BY rowid DESC""",
                                    (space["id"], host)))
            groups = {r["session"]: r["detail"] for r in db.execute(
                "SELECT session,detail FROM chat_groups WHERE workspace=? AND host=?", (space["id"], host))}
        try:
            live = self.bridge.sessions(host, space["path"])
        except (RuntimeError, ValueError, OSError):
            if not saved:
                raise
            live = []
        by_id = {r["session"]: r for r in live}
        for row in saved:
            sid = row["session"]
            chat = by_id.setdefault(sid, {"session": sid, "address": f"{host}:{sid}"})
            if not chat.get("title") or chat["title"] == sid:
                chat["title"] = row["title"]
        return [{**chat, "last_check": groups.get(sid)} for sid, chat in by_id.items()]

    def group(self, host, session, space, *, assist=False):
        adapter = self.bridge._adapter(host)
        path = space["path"]
        guidance = {
            "codex": "在 Codex 的「聊天操作 → 移至项目」中选择对应项目。",
            "dsh": "在 DSH 打开对应工作区并核对这条聊天的工作目录。",
            "astrbot": "在 ChatUI 的聊天菜单中将这条聊天加入对应项目。",
            "antigravity": "在 Antigravity 打开该项目，检查侧栏聊天和项目连接。",
        }
        try:
            if hasattr(adapter, "group_session"):
                status, detail = self.bridge._native(host, "group_session", path, session, assist)
            elif any(r["session"] == session for r in self.bridge._native(host, "sessions", path)):
                status, detail = "grouped", "原 App 的项目清单已列出这条聊天。"
            else:
                raise ValueError("原项目清单还没有这条聊天。")
        except (ValueError, RuntimeError, OSError) as exc:
            status = "pending"
            detail = str(exc)
            if assist:
                detail += " " + guidance.get(host, "") + " 目标文件夹：" + path
        with self.bridge.connection(write=True) as db:
            db.execute("INSERT OR REPLACE INTO chat_groups VALUES (?,?,?,?,?)",
                       (host, session, space["id"], status, detail))
        return {"status": status, "detail": detail, "workspace": space["id"], "path": path}

    def assist(self, host, session):
        with self.bridge.native_locks[host]:
            try:
                space = self.locate(host, session)
            except ValueError:
                # A freshly created AstrBot chat can still be unattached after an interrupted POST.
                if host != "astrbot" or self.bridge._native(host, "session_folder", session):
                    raise
                with self.bridge.connection() as db:
                    receipt = db.execute("SELECT workspace FROM chat_creations WHERE host=? AND session=?",
                                         (host, session)).fetchone()
                if not receipt:
                    raise
                space = self.get(receipt["workspace"])
            return self.group(host, session, space, assist=True)

    def create_chat(self, space, host, title, request):
        request = str(UUID(request))
        title = title.strip()
        if not title:
            raise ValueError("请填写聊天名称。")
        adapter = self.bridge._adapter(host)
        with self.bridge.native_locks[host]:
            with self.bridge.connection() as db:
                exists = db.execute("SELECT 1 FROM chat_creations WHERE request=?", (request,)).fetchone()
            if not exists and hasattr(adapter, "projects"):
                connection = self.connect(space, host)
                if connection["status"] != "connected":
                    raise ValueError(connection["detail"])
            with self.bridge.connection(write=True) as db:
                row = db.execute("SELECT * FROM chat_creations WHERE request=?", (request,)).fetchone()
                if row and (row["workspace"], row["host"], row["title"]) != (space["id"], host, title):
                    raise ValueError("这次新建操作的项目、App 或名称已经改变。")
                if row and not row["session"]:
                    raise ValueError("上次新建没有返回聊天编号。请在已有聊天中核对后再操作。")
                if not row:
                    db.execute("INSERT INTO chat_creations VALUES (?,?,?,?,NULL)", (request, space["id"], host, title))
            def record(session):
                with self.bridge.connection(write=True) as db:
                    db.execute("UPDATE chat_creations SET session=? WHERE request=?", (session, request))
                    db.execute("INSERT OR IGNORE INTO pending_chat_names VALUES (?)", (request,))
            def named():
                with self.bridge.connection(write=True) as db:
                    db.execute("DELETE FROM pending_chat_names WHERE request=?", (request,))
            if row:
                session = row["session"]
            else:
                try:
                    if hasattr(adapter, "create_tracked"):
                        session = adapter.create_tracked(space["path"], title, record)
                    else:
                        session = adapter.create_session(space["path"], title)
                    record(session)
                    named()
                except (ValueError, RuntimeError, OSError):
                    with self.bridge.connection() as db:
                        session = db.execute("SELECT session FROM chat_creations WHERE request=?", (request,)).fetchone()[0]
                    if not session:
                        raise
            with self.bridge.connection() as db:
                pending_name = db.execute("SELECT 1 FROM pending_chat_names WHERE request=?", (request,)).fetchone()
            warning = ""
            if pending_name and hasattr(adapter, "rename_session"):
                try:
                    adapter.rename_session(session, title)
                    named()
                except (RuntimeError, ValueError, OSError) as exc:
                    warning = "原聊天已创建，名称尚未确认。" + str(exc)
            group = self.group(host, session, space)
            return {"address": f"{host}:{session}", "status": "created", "project": space["path"],
                    "group": group, "warning": warning}
