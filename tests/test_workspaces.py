from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch
from uuid import uuid4

from harnessroom.bridge import Bridge


class Host:
    name = "dsh"

    def __init__(self):
        self.folders = {}
        self.chats = {}
        self.selected_projects = {}
        self.moves = []

    def projects(self):
        return list(self.folders.values())

    def create_project(self, path, label):
        key = uuid4().hex
        self.folders[key] = {"project_id": key, "label": label, "project": path}

    def create_tracked(self, path, title, record):
        key = uuid4().hex
        self.chats[key] = (path, title)
        record(key)
        return key

    def sessions(self, path):
        return [{"session": sid, "title": title} for sid, (folder, title) in self.chats.items() if path == folder]

    def session_folder(self, session):
        return self.chats[session][0]

    def group_session(self, path, session, assist):
        self.moves.append((path, session, assist))
        return "grouped", "已归组"


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / ".harnessroom"
        root.mkdir(exist_ok=True)
        self.root = root / ("workspaces-" + uuid4().hex)
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.root)
        self.host = Host()
        self.db = self.root / "rooms.db"
        self.web = Bridge(self.db, [self.host]).web
        self.assertEqual(self.web.operate("workspaces", {})["items"], [])
        for name in ("a", "b"):
            p = self.root / name / "shop"
            p.mkdir(parents=True)
            setattr(self, name, self.web.operate("register", {"path": str(p), "name": "小店"}))

    def new(self, space, request=None):
        return self.web.operate("new-chat", dict(workspace=space["id"], harness="dsh", title="同名聊天",
                                                 request=request or str(uuid4())))

    def test_two_workspaces_with_same_name_and_room_names(self):
        alias = str(Path(self.a["path"]) / ".." / "shop")
        self.assertEqual(self.web.operate("register", {"path": alias})["id"], self.a["id"])
        rooms = []
        for w in (self.a, self.b):
            address = self.new(w)["address"]
            made = self.web.operate("create", dict(workspace=w["id"], owner=address, name="同名房间"))
            rooms.append(made["id"])
        for idx, w in enumerate((self.a, self.b)):
            self.assertEqual([r["id"] for r in self.web.rooms(w["id"])], [rooms[idx]])
            for action in ("snapshot", "search", "stop", "invite", "relations", "send"):
                with self.assertRaisesRegex(ValueError, "当前项目"):
                    self.web.operate(action, dict(workspace=w["id"], room=rooms[1-idx]))
        self.assertEqual(len(Bridge(self.db, [self.host]).workspaces.all()), 2)

    def test_selected_old_chat_uses_live_directory_not_picker_or_page(self):
        address = self.new(self.a)["address"]
        self.new(self.b)
        count = len(self.host.moves)
        self.web.operate("group-candidates", dict(workspace=self.a["id"], harness="dsh"))
        self.assertEqual(len(self.host.moves), count)
        self.host.chats[address.split(":")[1]] = (self.b["path"], "同名聊天")
        result = self.web.operate("group-chat", dict(workspace=self.a["id"], address=address))
        self.assertEqual((result["workspace"], self.host.moves[-1]),
                         (self.b["id"], (self.b["path"], address.split(":")[1], True)))

    def test_one_creation_across_retries_and_a_partial_native_failure(self):
        request = str(uuid4())
        create = self.host.create_tracked
        def fail_after_creation(path, title, record):
            create(path, title, record)
            raise RuntimeError("lost acknowledgement after native creation")
        with patch.object(self.host, "create_tracked", side_effect=fail_after_creation):
            with ThreadPoolExecutor(2) as pool:
                chats = list(pool.map(lambda _: self.new(self.a, request), range(2)))
        self.assertEqual(chats[0]["address"], chats[1]["address"])
        self.web = Bridge(self.db, [self.host]).web
        self.assertEqual(self.new(self.a, request)["address"], chats[0]["address"])
        self.assertEqual(len(self.host.chats), 1)

    def test_native_selection_persists_and_offline_host_does_not_hide_rooms(self):
        for _ in range(2):
            self.host.create_project(self.a["path"], "小店")
        args = dict(workspace=self.a["id"], harness="dsh")
        choices = self.web.operate("connect-host", args)["choices"]
        self.assertEqual(len(choices), 2)
        native_id = choices[-1]["id"]
        self.assertEqual(self.web.operate("connect-host", {**args, "native_id": native_id})["status"], "connected")
        self.host.selected_projects.clear()
        self.web = Bridge(self.db, [self.host]).web
        self.assertEqual(self.host.selected_projects[Path(self.a["path"])], native_id)
        with patch.object(self.host, "projects", side_effect=OSError("offline")):
            self.assertEqual(self.web.operate("connect-host", args)["status"], "pending")
            self.assertEqual(self.web.operate("rooms", {"workspace": self.b["id"]})["rooms"], [])

    def test_native_tool_uses_sender_folder_and_web_picker_lists_both_projects(self):
        owner = self.new(self.a)["address"]
        peer = self.new(self.b)["address"]
        room = self.web.operate("create", dict(workspace=self.a["id"], owner=owner, name="房间"))["id"]
        all_chats = self.web.operate("group-candidates", dict(workspace=self.b["id"], harness="dsh", all_projects=True))
        self.assertEqual({r["address"] for r in all_chats}, {owner, peer})
        own = self.web.bridge.native_tool(owner, "sessions", {"harness": "dsh"})
        self.assertEqual([r["address"] for r in own], [owner])
        with self.assertRaisesRegex(ValueError, "当前项目"):
            self.web.bridge.native_tool(owner, "post", {"room": room, "text": "wrong"}, project=self.b["path"])
