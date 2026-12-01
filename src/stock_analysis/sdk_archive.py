"""Validate a pinned SDK ZIP before bootstrap extracts it."""

from hashlib import file_digest
from pathlib import PurePosixPath
import stat

WINDOWS_DEVICES = {"CON", "PRN", "AUX", "NUL",
                   *(f"{prefix}{digit}" for prefix in ("COM", "LPT") for digit in range(1, 10))}

def archive_sha256(path, expected=None):
    with path.open("rb") as stream:
        result = file_digest(stream, "sha256").hexdigest()
    if expected and (len(expected) != 64 or result != expected.lower()):
        raise RuntimeError("同花顺 SDK 压缩包 SHA-256 与已配置值不符")
    return result


def validate_members(source, root, required):
    declared = source.infolist()
    if len(declared) > 20000 or sum(item.file_size for item in declared) > 512 * 1024 * 1024:
        raise RuntimeError("同花顺 SDK 压缩包超出体积限制")
    seen = set()
    files = set()
    for item in declared:
        raw = item.filename
        parts = PurePosixPath(raw).parts
        normalized = raw.rstrip("/").lower()
        invalid_component = any(part.rstrip(" .") != part or
                                part.split(".", 1)[0].upper() in WINDOWS_DEVICES or
                                any(char in part for char in '<>|?*"') for part in parts)
        if (not parts or parts[0] != root or ".." in parts or "\\" in raw or ":" in raw
                or raw.startswith("/") or normalized in seen or invalid_component
                or stat.S_ISLNK(item.external_attr >> 16)):
            raise RuntimeError("同花顺 SDK 压缩包包含不安全路径或重复成员")
        seen.add(normalized)
        if not item.is_dir():
            files.add(raw)
    if any(f"{root}/{member}" not in files for member in required):
        raise RuntimeError("同花顺 SDK 压缩包缺少预期文件")
    if source.testzip() is not None:
        raise RuntimeError("同花顺 SDK 压缩包 CRC 检查失败")
