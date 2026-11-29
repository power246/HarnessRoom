"""Expose HarnessRoom operations to the current native AstrBot WebChat session."""

import asyncio
import http.client
import json
import os
from pathlib import Path

from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star


OPERATIONS = {
    "stop": {"room", "target", "message", "task", "request"},
    "rooms": set(),
    "invite": {"room", "target"},
    "post": {"room", "text", "task", "mentions", "reply_to", "kind"},
    "history": {"room", "message", "after", "limit"},
    "search": {"room", "query", "author", "task"},
    "projects": {"harness"},
    "sessions": {"harness"},
    "create-project": {"harness", "label"},
    "create-session": {"harness", "title"},
    "create-room": {"project", "goal"},
    "room": {"room", "task"},
    "dispatch": {"room", "target", "role", "requirements", "context", "required_harness"},
    "send": {"room", "task", "target", "kind", "reply_to", "text"},
    "decision": {"room", "task", "text", "target"},
    "deliver": {"room", "task", "outcome", "text", "artifacts", "verified"},
}

ROOM_OPERATIONS = {"room", "dispatch", "send", "decision", "deliver"}


def request(config, operation, arguments):
    connection = http.client.HTTPConnection("127.0.0.1", config["port"], timeout=120)
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {config['token']}",
    }
    try:
        connection.request("POST", f"/{operation}", json.dumps(arguments), headers)
        response = connection.getresponse()
        data = json.load(response)
    finally:
        connection.close()
    if response.status != 200:
        raise ValueError(data.get("error", "HarnessRoom rejected the operation."))
    return data


class HarnessRoomPlugin(Star):
    def __init__(self, context: Context):
        super().__init__(context)
        context.register_web_api("/harnessroom/stop", self.stop_generation, ["POST"], "停止指定 WebChat 的当前生成")

    async def terminate(self):
        routes = self.context.registered_web_apis
        routes[:] = [r for r in routes if r[1] != self.stop_generation]

    async def stop_generation(self):
        from astrbot.api.web import request as web_request
        from astrbot.core.utils.active_event_registry import active_event_registry as registry

        body = await web_request.json()
        sid, expected = body["session"], body.get("expected")
        config = json.loads(Path(os.environ["HARNESSROOM_ASTRBOT_CONFIG"]).read_text(encoding="utf-8-sig"))
        project = await self.context.get_db().get_project_by_session(session_id=sid, creator=web_request.username)
        if not project or not project.workspace_path or Path(project.workspace_path).resolve() != Path(config["allow_project"]).resolve():
            return {"status": "error", "message": "这条聊天不在当前项目。"}
        origin = f"webchat:FriendMessage:webchat!{web_request.username}!{sid}"
        # The stock stop action acts on every event, including background work. Check
        # that exact set without yielding the host loop before invoking the same action.
        events = set(registry._events.get(origin, ()))
        events.update(e for t, e in registry._background_tasks.get(origin, {}).items() if not t.done())
        if not events:
            result = {"status": "idle"}
        elif expected and any(e.get_extra("llm_checkpoint_id") != expected for e in events):
            result = {"status": "unmatched"}
        else:
            registry.request_agent_stop_all(origin)
            for _ in range(80):
                if all(e.get_extra("agent_user_aborted") for e in events):
                    break
                await asyncio.sleep(.1)
            stopped = [e for e in events if e.get_extra("agent_user_aborted")]
            result = {"status": "stopped" if len(stopped) == len(events) else "unknown",
                      "stopped_receipts": [e.get_extra("llm_checkpoint_id") for e in stopped],
                      "detail": f"已中断 {len(stopped)} 个生成。" if len(stopped) > 1 else ""}
        return {"status": "ok", "data": result}

    async def _bridge_identity(self, event, config):
        if event.get_platform_id() != "webchat":
            raise ValueError("HarnessRoom is available in enrolled AstrBot WebChat projects.")
        owner = event.get_sender_id()
        label, username, session = (event.get_session_id().split("!", 2) + ["", ""])[:3]
        if label != "webchat" or not session or owner != username:
            raise ValueError("This event has no matching native WebChat session.")
        selected = await self.context.get_db().get_project_by_session(session_id=session, creator=owner)
        if not selected or selected.workspace_type != "custom" or not selected.workspace_path:
            raise ValueError("This WebChat session is not in an enrolled local project.")
        project = Path(config["allow_project"]).resolve()
        if Path(selected.workspace_path).resolve() != project:
            raise ValueError("This WebChat project is outside the configured HarnessRoom directory.")
        return f"astrbot:{session}", str(project)

    @filter.llm_tool(name="harnessroom")
    async def harnessroom(self, event: AstrMessageEvent, operation: str, arguments: dict):
        """Read a room, send messages, record decisions, or deliver through HarnessRoom.

        Args:
            operation(string): projects, sessions, create-project, create-session, create-room, rooms, room, invite, post, history, search, dispatch, send, decision, deliver, or stop. For stop supply room, target, and your original message or task.
            arguments(object): HarnessRoom operation parameters. Include room and task IDs when relevant. The current WebChat session supplies its own identity and project.
        """
        try:
            if (
                not isinstance(operation, str) or operation not in OPERATIONS
                or not isinstance(arguments, dict) or arguments.keys() - OPERATIONS[operation]
            ):
                raise ValueError("Use a supported operation and its documented arguments.")
            filename = os.environ.get("HARNESSROOM_ASTRBOT_CONFIG")
            if not filename:
                raise ValueError("HarnessRoom requires the local bridge configuration for this AstrBot host.")
            config = json.loads(Path(filename).read_text(encoding="utf-8-sig"))
            if not config.get("allow_project"):
                raise ValueError("The HarnessRoom configuration needs an allow_project workspace.")
            sender, project = await self._bridge_identity(event, config)
            args = dict(arguments)
            if operation in ROOM_OPERATIONS:
                if not isinstance(args.get("room"), str) or not args["room"]:
                    raise ValueError("Supply a HarnessRoom room ID.")
                room = await asyncio.to_thread(request, config, "room", {"room": args["room"]})
                if not any(member["address"] == sender for member in room["members"]):
                    raise ValueError("This WebChat session is not a member of that room.")
                if operation == "room" and "task" not in args:
                    return json.dumps(room, ensure_ascii=False)

            if operation in {"sessions", "create-session", "dispatch", "invite"}:
                args["project"] = project
            if operation == "create-project":
                args["path"] = project
            if operation == "create-room":
                args.update(owner=sender, owner_project=project)
            if operation in {"dispatch", "send", "decision", "deliver", "rooms", "invite", "post", "history", "search", "stop"}:
                args["sender"] = sender
            result = await asyncio.to_thread(request, config, operation, args)
        except ValueError as exc:
            return str(exc)
        except (KeyError, OSError, http.client.HTTPException):
            return "The local HarnessRoom bridge or plugin configuration is unavailable."
        else:
            return json.dumps(result, ensure_ascii=False)
