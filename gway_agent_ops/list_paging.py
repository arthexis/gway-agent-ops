"""Versioned keyset cursors and response limits for AgentOps ledger reads."""
from __future__ import annotations

import base64
import binascii
import json
import re

MAX_LIMIT = 50
DEFAULT_LIMIT = 10
MAX_CURSOR = 768
TOKEN = r"^[A-Za-z0-9_-]+$"
HEX_ID = re.compile(r"[0-9a-f]{64}")
ISSUE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[1-9][0-9]*")
TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z")
PAGE_PROPERTIES = {
    "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIMIT},
    "cursor": {"type": "string", "pattern": TOKEN, "minLength": 1, "maxLength": MAX_CURSOR},
}
RECURRING_SECTIONS = ("definitions", "issues", "audit")


def _valid_key(section, key):
    def matches(pattern, value):
        return type(value) is str and pattern.fullmatch(value) is not None

    if section == "schedules":
        return len(key) == 2 and matches(TIME, key[0]) and matches(HEX_ID, key[1])
    if section == "definitions":
        return len(key) == 1 and matches(HEX_ID, key[0])
    if section == "issues":
        return (len(key) == 2 and matches(HEX_ID, key[0])
                and type(key[1]) is str and len(key[1]) <= 400 and matches(ISSUE, key[1]))
    if section == "audit":
        return len(key) == 1 and type(key[0]) is int and 0 < key[0] < 2**63
    return False


def _encode(section, key):
    raw = json.dumps([1, section, *key], separators=(",", ":")).encode("ascii")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def page_args(section, limit, cursor):
    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        raise ValueError("invalid_arguments")
    if cursor is None:
        return ()
    if type(cursor) is not str or not 1 <= len(cursor) <= MAX_CURSOR or not re.fullmatch(TOKEN, cursor):
        raise ValueError("invalid_list_cursor")
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        if (type(data) is not list or len(data) < 3 or type(data[0]) is not int
                or data[:2] != [1, section] or not _valid_key(section, data[2:])
                or _encode(section, data[2:]) != cursor):
            raise ValueError
    except (ValueError, UnicodeError, binascii.Error, RecursionError):
        raise ValueError("invalid_list_cursor") from None
    return tuple(data[2:])


def page_result(section, records, *, key=None):
    cursor = None
    if key is not None:
        if not _valid_key(section, key) or len(cursor := _encode(section, key)) > MAX_CURSOR:
            raise ValueError("list_page_key_unavailable")
    result = {section: records, "next_cursor": cursor}
    # Account for MCP's JSON text nested inside JSON-RPC, with room for IDs
    # and trace metadata. Never truncate a row or silently skip it.
    wire_text = json.dumps(json.dumps(result, ensure_ascii=False), ensure_ascii=False)
    if len(wire_text.encode("utf-8")) > 60 * 1024:
        raise ValueError("list_page_too_large")
    return result
