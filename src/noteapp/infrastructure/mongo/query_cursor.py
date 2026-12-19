"""Opaque, versioned, HMAC-authenticated query-bound seek cursors; never accept query fragments."""

import base64
import hashlib
import hmac
import json
import secrets
from dataclasses import asdict
from datetime import datetime
from typing import Any

from noteapp.domain.errors import ValidationError

_CURSOR_MAC_KEY = secrets.token_bytes(32)


def cursor_mac(body: Any, mac_key: bytes | None = None) -> str:
    key = _CURSOR_MAC_KEY if mac_key is None else mac_key
    canonical = json.dumps(body, separators=(",", ":"), ensure_ascii=False, sort_keys=True).encode(
        "utf-8"
    )
    return hmac.new(key, canonical, hashlib.sha256).hexdigest()


def fingerprint(criteria: Any) -> str:
    values = asdict(criteria) if hasattr(criteria, "__dataclass_fields__") else dict(criteria)
    values.pop("cursor", None)
    payload = json.dumps(
        values,
        default=lambda item: item.isoformat() if isinstance(item, datetime) else item.value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def encode_seek(
    namespace: str,
    signature: str,
    keys: list[Any],
    note_id: str,
    *,
    mac_key: bytes | None = None,
) -> str:
    body = {"v": 1, "ns": namespace, "q": signature, "keys": keys, "id": note_id}
    payload = {**body, "mac": cursor_mac(body, mac_key=mac_key)}
    result = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).decode("ascii")
    if len(result) > 2048:
        raise ValidationError("Seek key exceeds cursor bounds.")
    return result


def decode_seek(
    cursor: str,
    namespace: str,
    signature: str,
    *,
    mac_key: bytes | None = None,
) -> tuple[list[Any], str]:
    try:
        if not isinstance(cursor, str) or not cursor or len(cursor) > 2048:
            raise ValueError
        payload = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
        if not isinstance(payload, dict) or set(payload) != {"v", "ns", "q", "keys", "id", "mac"}:
            raise ValueError
        if (
            type(payload["v"]) is not int
            or payload["v"] != 1
            or payload["ns"] != namespace
            or payload["q"] != signature
            or not isinstance(payload["mac"], str)
        ):
            raise ValueError
        if not isinstance(payload["keys"], list) or not isinstance(payload["id"], str):
            raise ValueError
        body = {
            "v": payload["v"],
            "ns": payload["ns"],
            "q": payload["q"],
            "keys": payload["keys"],
            "id": payload["id"],
        }
        expected_mac = cursor_mac(body, mac_key=mac_key)
        if not hmac.compare_digest(payload["mac"], expected_mac):
            raise ValueError
        return payload["keys"], payload["id"]
    except (ValueError, TypeError, UnicodeError, OverflowError):
        raise ValidationError("Invalid cursor for this query.") from None
