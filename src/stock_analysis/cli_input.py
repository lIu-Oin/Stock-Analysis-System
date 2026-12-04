"""Bounded UTF-8 CLI inputs with strict JSON object parsing."""

import json
from pathlib import Path

from .models import DataError

PACKET_LIMIT = 8_000_000


def read_text(path, *, limit=1_000_000):
    if path is None:
        return None
    with Path(path).open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise DataError("报告输入或清单文件超过大小限制")
    try:
        return raw.decode("utf-8-sig").replace("\r\n", "\n")
    except UnicodeError:
        raise DataError("报告输入须为 UTF-8") from None


def _pairs(values):
    result = {}
    for key, value in values:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def read_json(path, *, stdin=None, file_limit=1_000_000):
    if path == "-" and stdin is not None:
        try:
            text = stdin.read(PACKET_LIMIT + 1).removeprefix("\ufeff")
        except UnicodeError:
            raise DataError("研判数据包须为 UTF-8") from None
        if len(text.encode("utf-8")) > PACKET_LIMIT:
            raise DataError("研判数据包超过大小限制")
    else:
        text = read_text(path, limit=file_limit)
    if text is None:
        return None
    try:
        data = json.loads(text, object_pairs_hook=_pairs, parse_constant=_invalid_json_number)
        if not isinstance(data, dict):
            raise ValueError
        return data
    except (ValueError, RecursionError):
        raise DataError("JSON 清单须为无重复键对象") from None


def _invalid_json_number(value):
    raise ValueError("non-finite JSON number")
