"""Versioned JSON evidence shared by research and report workflows."""

import json
from datetime import date, datetime
from hashlib import sha256
from uuid import UUID


def _encode(value):
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    raise TypeError(f"Unsupported evidence field: {type(value).__name__}")


def encode_evidence(payload):
    content = json.dumps(payload, default=_encode, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), allow_nan=False)
    return sha256(content.encode("utf-8")).hexdigest(), content
