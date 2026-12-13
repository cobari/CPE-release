"""Count the complete MCP tool result, including its compatibility text copy."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

RESPONSE_LIMIT = 256 * 1024
PROTOCOL_RESERVE = 512
_RESPONSE_LIMIT_ID_KEYS = ("search_id", "id", "job")
_MAX_RESPONSE_LIMIT_ID_LENGTH = 128
_WIRE_PREFIX_BYTES = len(b'{"content":[{"type":"text","text":')
_WIRE_MID_BYTES = len(b'}],"structuredContent":')
_WIRE_SUFFIX_TRUE_BYTES = len(b',"isError":true}')
_WIRE_SUFFIX_FALSE_BYTES = len(b',"isError":false}')


def _payload_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _wire_size_from_text(payload: dict[str, Any], text: str) -> int:
    escaped = json.dumps(text, ensure_ascii=False, separators=(",", ":"))
    suffix = (
        _WIRE_SUFFIX_TRUE_BYTES if payload.get("error") else _WIRE_SUFFIX_FALSE_BYTES
    )
    return (
        PROTOCOL_RESERVE
        + _WIRE_PREFIX_BYTES
        + len(escaped.encode("utf-8"))
        + _WIRE_MID_BYTES
        + len(text.encode("utf-8"))
        + suffix
    )


def result_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Keep the text JSON identical to structuredContent for older clients."""
    return {
        "content": [{"type": "text", "text": _payload_json(payload)}],
        "structuredContent": payload,
        "isError": bool(payload.get("error")),
    }


def _serialized_wire_size(envelope: dict[str, Any]) -> int:
    return PROTOCOL_RESERVE + len(
        json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )


def wire_size(payload: dict[str, Any]) -> int:
    """Reserve framing space in addition to both serialized result copies.

    The host controls request IDs; an arbitrarily long client-supplied ID is not
    part of the server's bounded result. Normal JSON-RPC framing fits the reserve.
    """
    return _wire_size_from_text(payload, _payload_json(payload))


def wire_fragment_size(value: Any) -> int:
    """Bytes one JSON fragment adds to both result copies.

    The structured copy carries the fragment once; the compatibility text copy
    carries its JSON-escaped form once. Separators and surrounding field length
    changes are accounted for by the caller.
    """
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    escaped = json.dumps(text, ensure_ascii=False, separators=(",", ":"))
    return len(text.encode("utf-8")) + len(escaped.encode("utf-8")) - 2


def bounded_result_payload(payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Return both wire byte size and envelope in a single inner JSON pass."""
    envelope = result_payload(payload)
    return _wire_size_from_text(payload, envelope["content"][0]["text"]), envelope


def response_limit_error(
    payload: Mapping[str, Any] | None = None,
    *,
    size: int | None = None,
    limit: int | None = None,
    revision: int | None = None,
    try_smaller_page: bool | None = None,
) -> dict[str, Any]:
    """Build a bounded ``response_limit`` error payload with safe metadata.

    Only short identifier strings and boolean flags are copied from ``payload``
    so a malformed or oversized field cannot push the error response itself past
    ``RESPONSE_LIMIT``.
    """
    error: dict[str, Any] = {"error": "response_limit"}
    if size is not None and type(size) is int:
        error["bytes"] = size
    if limit is not None and type(limit) is int:
        error["limit"] = limit
    if payload is not None:
        for key in _RESPONSE_LIMIT_ID_KEYS:
            value = payload.get(key)
            if isinstance(value, str) and len(value) <= _MAX_RESPONSE_LIMIT_ID_LENGTH:
                error[key] = value
        done = payload.get("done")
        if type(done) is bool:
            error["done"] = done
    if revision is not None and type(revision) is int:
        error["revision"] = revision
    if try_smaller_page is not None and type(try_smaller_page) is bool:
        error["try_smaller_page"] = try_smaller_page
    return error
