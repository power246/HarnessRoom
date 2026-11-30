"""HarnessRoom MCP stdio server for native hosts."""

import json
import sys
from uuid import UUID

from .__main__ import call
from .native_tool import OPERATIONS


PROTOCOL_VERSIONS = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}


TOOL = {
    "name": "harnessroom",
    "description": (
        "Collaborate through HarnessRoom as the current native session. "
        "Arrange a goal with arrange {room,goal,branch?}. For local Git delivery pass files for edited paths or revision for the tested commit; read plan; submit-plan {room,plan,nodes}; "
        "finish-plan {room,plan,text}. Use the fields in your plan request. "
        "Use stop with room, target and the message or task you initiated to interrupt that work. "
        "If your send result includes stop_reference, keep it private and pass it as message for stop. "
        "Use rooms, invite, post (mentions or reply_to), history and search for room chat. Use room to find participants; send a question or reply; deliver finished work to its initiator."
    ),
    "inputSchema": {
        "type": "object",
        "required": ["operation", "arguments"],
        "additionalProperties": False,
        "properties": {
            "operation": {"type": "string", "enum": list(OPERATIONS)},
            "arguments": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    name: {"type": "array", "items": {"type": "string"}} if name in {"artifacts", "mentions", "files"}
                    else {"type":"array","items":{"type":"object","additionalProperties":True}} if name == "nodes"
                    else {"type":"object","additionalProperties":True} if name == "changes"
                    else {"type": "integer"} if name in {"after", "limit"}
                    else {"type": "string"}
                    for name in sorted(set().union(*OPERATIONS.values()))
                },
            },
        },
    },
}


def invoke(config, sender, params):
    if params.get("name") != "harnessroom":
        raise ValueError("Unknown HarnessRoom tool.")
    if sender is None:
        thread = params.get("_meta", {}).get("threadId")
        if not isinstance(thread, str):
            raise ValueError("Codex did not supply the native threadId.")
        sender = f"codex:{UUID(thread)}"
    tool_args = params["arguments"]
    return call(config, "native-tool", {"sender": sender, "operation": tool_args["operation"],
                                        "arguments": tool_args["arguments"]})


def dispatch(config, sender, message):
    packet = {"jsonrpc": "2.0", "id": message.get("id")}
    if "id" not in message:
        return None
    method = message.get("method")
    if method == "initialize":
        params = message.get("params")
        requested = params.get("protocolVersion") if isinstance(params, dict) else None
        result = {
            "protocolVersion": requested if isinstance(requested, str)
            and requested in PROTOCOL_VERSIONS else "2025-06-18",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "harnessroom", "version": "0.1.0"},
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [TOOL]}
    elif method == "tools/call":
        try:
            data = invoke(config, sender, message.get("params", {}))
            body = json.dumps(data, ensure_ascii=False)
            error = False
        except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
            body, error = str(exc), True
        result = {"content": [{"type": "text", "text": body}], "isError": error}
    else:
        return {**packet, "error": {"code": -32601, "message": "Method not found"}}
    return {**packet, "result": result}


def serve(config, sender=None):
    for line in sys.stdin.buffer:
        try:
            packet = json.loads(line)
            if not isinstance(packet, dict) or packet.get("jsonrpc") != "2.0":
                result = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}}
            else:
                result = dispatch(config, sender, packet)
        except (UnicodeError, json.JSONDecodeError):
            result = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        if result is not None:
            sys.stdout.buffer.write(json.dumps(result).encode("utf-8") + b"\n")
            sys.stdout.buffer.flush()
