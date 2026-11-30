from __future__ import annotations

import json
from typing import Any


def response_from_evidence(events: list[Any]) -> object | None:
    """Return the stored image observation, preferring the validator's parsed copy."""
    parsed: list[object] = []
    raw: list[object] = []
    for item in events:
        if not isinstance(item, dict) or item.get("source") != "validator":
            continue
        event = item.get("event")
        if not isinstance(event, dict):
            continue
        parsed_evidence = event.get("parsedEvidence")
        if isinstance(parsed_evidence, dict):
            parsed.append(parsed_evidence)
        response = event.get("rawResponse")
        if isinstance(response, (dict, str)):
            raw.append(response)
    return parsed[-1] if parsed else (raw[0] if raw else None)


def has_http_200(events: list[Any]) -> bool:
    return any(
        isinstance(item, dict)
        and item.get("source") == "provider"
        and isinstance(item.get("event"), dict)
        and item["event"].get("event") == "response_received"
        and item["event"].get("http_status") == 200
        for item in events
    )


def settled_response(paid_call: Any) -> object | None:
    """The usable response of a paid call that is already SETTLED, or None."""
    if paid_call is None or paid_call["state"] != "SETTLED":
        return None
    text = paid_call["provider_response_json"]
    if not isinstance(text, str) or not text:
        return None
    try:
        events = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(events, list) or not has_http_200(events):
        return None
    return response_from_evidence(events)
