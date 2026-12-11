"""Agent feedback on the Agent Feedback Protocol, collected by Backloop."""

import json
import re

from backloop import (ACK_SCHEMA, AGENT_FEEDBACK_INSTRUCTIONS, FEEDBACK_SCHEMA, FeedbackHandler, fastapi_router,
                      feedback_link_header, feedback_tool_input_schema, forward_to, redact)

from .config import get_settings
from .errors import ApiError

SERVICE = "routergrowth"
LINK_HEADER = feedback_link_header()
TOOL_INPUT_SCHEMA = feedback_tool_input_schema()
INSTRUCTIONS = AGENT_FEEDBACK_INSTRUCTIONS

_settings = get_settings()
forward = forward_to(_settings.backloop_url, ingest_key=_settings.backloop_ingest_key or None, wait=0.5)

OWN_SECRETS = re.compile(r"\brg_(?:live|test|sess|oauth|refresh)_[A-Za-z0-9_-]{8,}", re.ASCII)


def _on_record(record: dict):
    return forward(redact(record, patterns=[OWN_SECRETS]))


handler = FeedbackHandler(on_record=_on_record, service=SERVICE)
_mcp_handler = FeedbackHandler(on_record=_on_record, service=SERVICE, source="mcp")
router = fastapi_router(handler)


def _schema(schema: dict) -> dict:
    return {k: v for k, v in schema.items() if not k.startswith("$")}


for _route in router.routes:
    _route.tags = ["feedback"]
    if _route.path == "/feedback":
        _route.summary = "Report what got in your way"
        _route.description = ("Agent Feedback Protocol: a missing capability, a bug, unclear docs, an unhelpful "
                              "error. Free, no key. Every report reaches the team.")
        _route.status_code, _route.response_description = 202, "Accepted"
        _route.openapi_extra = {"requestBody": {"required": True, "content": {
            "application/json": {"schema": _schema(FEEDBACK_SCHEMA)}}}}
        _route.responses = {
            202: {"content": {"application/json": {"schema": _schema(ACK_SCHEMA)}}},
            400: {"description": "invalid_json or invalid_feedback: the message names the field to fix"},
            429: {"description": "rate_limited: wait for Retry-After"},
            503: {"description": "unavailable: the report was not stored, retry once later"}}
    else:
        _route.summary = "Where agents send feedback (Agent Feedback Protocol discovery)"


def submit_from_mcp(args: dict, organization_id: str) -> dict:
    """The MCP feedback tool: the same validation and forwarding as POST /feedback."""
    status, body, _ = _mcp_handler.handle_submit(json.dumps(args), "application/json", account=organization_id)
    if status != 202:
        raise ApiError(body["error"]["code"], body["error"]["message"], status)
    return {**body, "message": "Received, no charge. Carry on with the task."}
