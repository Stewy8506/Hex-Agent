"""Standard Agent Client Protocol (ACP) compatibility helpers.

HEX answers its own ACP dialect by default. A client that sends the standard
initialize parameters (an integer ``protocolVersion`` plus
``clientCapabilities``, instead of HEX's ``hexContractVersion``) switches the
server into standard mode: the initialize result gains the standard fields and
every ``session/update`` gains a standard ``update`` object alongside HEX's
private fields, so both kinds of client can consume the same stream.
"""

from __future__ import annotations

from typing import Any

STANDARD_PROTOCOL_VERSION = 1


def is_standard_initialize(params: dict[str, Any]) -> bool:
    """True when the client speaks standard ACP rather than HEX's dialect."""
    if not isinstance(params, dict) or params.get("hexContractVersion") is not None:
        return False
    version = params.get("protocolVersion")
    return isinstance(version, int) and not isinstance(version, bool)


def standard_initialize_fields(agent_version: str) -> dict[str, Any]:
    """The standard ACP initialize result fields."""
    return {
        "protocolVersion": STANDARD_PROTOCOL_VERSION,
        "agentCapabilities": {
            "loadSession": True,
            "promptCapabilities": {
                "image": True,
                "audio": False,
                "embeddedContext": True,
            },
        },
        "authMethods": [],
        "agentInfo": {"name": "HEX", "version": agent_version},
    }


def standard_update(params: dict[str, Any]) -> dict[str, Any] | None:
    """Map a HEX ``session/update`` payload onto the standard ACP update shape."""
    update_type = params.get("updateType")
    if update_type in ("agent_response", "agent_thought"):
        text = str(params.get("delta") or "")
        if not text:
            return None
        return {
            "sessionUpdate": (
                "agent_message_chunk" if update_type == "agent_response" else "agent_thought_chunk"
            ),
            "content": {"type": "text", "text": text},
        }
    if update_type == "tool":
        tool = params.get("tool") if isinstance(params.get("tool"), dict) else {}
        call_id = str(tool.get("callId") or tool.get("toolId") or "tool")
        event_type = tool.get("eventType")
        if event_type == "start":
            return {
                "sessionUpdate": "tool_call",
                "toolCallId": call_id,
                "title": str(tool.get("toolId") or "tool"),
                "status": "in_progress",
            }
        return {
            "sessionUpdate": "tool_call_update",
            "toolCallId": call_id,
            "status": "failed" if event_type == "error" else "completed",
        }
    if update_type == "mode":
        return {
            "sessionUpdate": "current_mode_update",
            "currentModeId": str(params.get("mode") or "agent"),
        }
    return None
