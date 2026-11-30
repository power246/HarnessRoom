"""Operations available to host tools with a native session identity."""

OPERATIONS = {
    "arrange": {"room","goal","request","branch"},
    "plan": {"room","plan"},
    "submit-plan": {"room","plan","nodes","turn_key"},
    "finish-plan": {"room","plan","text","turn_key"},
    "revise-step": {"room","plan","key","changes"},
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
    "deliver": {"room", "task", "outcome", "text", "artifacts", "verified", "files", "revision", "turn_key"},
}
ROOM_OPERATIONS = {"room", "dispatch", "send", "decision", "deliver"}


def invoke(request, project, sender, operation, args):
    if not isinstance(operation, str) or operation not in OPERATIONS or not isinstance(args, dict):
        raise ValueError("Choose a supported operation and supply its arguments object.")
    if args.keys() - OPERATIONS[operation]:
        raise ValueError("Unexpected operation arguments. This server binds its sender and project.")
    args = dict(args)
    if operation == "stop":
        args["sender"] = sender
    if operation in ROOM_OPERATIONS:
        if not args.get("room"):
            raise ValueError("Supply a room ID.")
        room = request("room", {"room": args["room"]})
        if not any(member["address"] == sender for member in room["members"]):
            raise ValueError("The native session is not a member of that room.")
        if operation == "room" and "task" not in args:
            return room
    if operation in {"sessions", "create-session", "dispatch", "invite"}:
        args["project"] = project
    if operation == "create-project":
        args["path"] = project
    if operation == "create-room":
        args.update(owner=sender, owner_project=project)
    if operation in {"dispatch", "send", "decision", "deliver", "rooms", "invite", "post", "history", "search",
                     "arrange", "plan", "submit-plan", "finish-plan", "revise-step"}:
        args["sender"] = sender
    return request(operation, args)
