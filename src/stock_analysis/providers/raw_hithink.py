"""Bounded GET transport shared by queries and collection."""

import json
import random
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from email.utils import parsedate_to_datetime
from hashlib import sha256
from uuid import UUID

from ..models import ProviderError
from .hithink import _load_sdk

MAX_BYTES = 16 * 1024 * 1024
INVALID_ENVELOPE = -1
RETRYABLE = {"RATE_LIMITED", "NETWORK_TIMEOUT", "DATA_NOT_READY", "UPSTREAM_ERROR"}


class TransportError(ProviderError):
    def __init__(self, category, message, **diagnostics):
        super().__init__(message)
        self.category = category
        self.diagnostics = {"category": category, "retryable": category in RETRYABLE, **diagnostics}


@dataclass
class Response:
    http: int
    envelope: dict
    text: str
    fetched_at: datetime
    diagnostics: dict

    def __iter__(self):
        yield from (self.http, self.envelope, self.text, self.fetched_at)

    def __getitem__(self, index):
        return tuple(self)[index]


def classify(http, code):
    if http == 401 or code == 2001:
        return "AUTH_FAILED"
    if http == 403 or code in (2003, 2004):
        return "PERMISSION_DENIED"
    if http == 429 or code == 4001:
        return "RATE_LIMITED"
    if code == 3004:
        return "SOURCE_LIMITED"
    if code == 3002:
        return "DATA_NOT_READY"
    if http >= 500 or code in (5001, 5002, 5003):
        return "UPSTREAM_ERROR"
    if http != 200 or code != 0:
        return "REQUEST_REJECTED"
    return "SUCCESS"


def _contains_credential_field(value):
    pending = [value]
    names = {"authorization", "apikey", "xapikey", "cookie", "setcookie",
             "accesstoken", "refreshtoken", "token"}
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            if any(name.lower().replace("-", "").replace("_", "") in names for name in item):
                return True
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return False


def credentials(sdk):
    try:
        key = sdk.resolve_api_key()
    except (RuntimeError, OSError, UnicodeError):
        raise TransportError("AUTH_FAILED", "无法读取同花顺凭据") from None
    if not isinstance(key, str) or not key.strip():
        raise TransportError("AUTH_FAILED", "未配置同花顺 API Key")
    return key


def _delay(header, clock):
    if header:
        try:
            return max(0, int(header))
        except ValueError:
            try:
                return max(0, (parsedate_to_datetime(header) - clock()).total_seconds())
            except (ValueError, TypeError, OverflowError):
                pass
    return 0


def fetch_raw(endpoint, params, *, sdk=None, key=None, sleep=time.sleep, monotonic=time.monotonic,
              clock=lambda: datetime.now(timezone.utc), jitter=random.random, budget=3,
              preserve_invalid_envelope=False):
    if not endpoint.startswith("/api/") or any(char in endpoint for char in "?#\\"):
        raise TransportError("REQUEST_REJECTED", "接口路径无效")
    if sdk is None:
        try:
            sdk, _ = _load_sdk()
        except ProviderError:
            raise TransportError("SDK_UNAVAILABLE", "无法加载固定版本同花顺 SDK", attempts=0) from None
    if key is None:
        key = credentials(sdk)
    if not 1 <= budget <= 3:
        raise TransportError("REQUEST_REJECTED", "传输尝试预算无效")
    configured_timeout = sdk._default_config.timeout
    timeout = min(configured_timeout, 5) if type(configured_timeout) in (int, float) and configured_timeout > 0 else 5
    started = monotonic()
    history = []
    for attempt in range(1, budget + 1):
        header = None
        result = None
        details = {"attempts": attempt}
        try:
            response = sdk._session().get(
                f"https://fuyao.aicubes.cn{endpoint}", params=params,
                headers={"X-api-key": key}, timeout=timeout,
                allow_redirects=False, stream=True,
            )
            try:
                http = response.status_code
                details["http_status"] = http
                headers = response.headers
                header = headers.get("Retry-After") if hasattr(headers, "get") else None
                header = header if isinstance(header, str) else None
                content = bytearray()
                for chunk in response.iter_content(chunk_size=65536):
                    if len(content) + len(chunk) > MAX_BYTES or monotonic() - started > 18:
                        raise TransportError("SCHEMA_MISMATCH", "响应超过大小或读取时限", **details)
                    content.extend(chunk)
                details.update(length=len(content), sha256=sha256(content).hexdigest())
            finally:
                response.close()
            try:
                text = content.decode("utf-8")
                envelope = json.loads(text, parse_float=Decimal)
                if (key in text or key in json.dumps(envelope, default=str, ensure_ascii=False)
                        or _contains_credential_field(envelope)):
                    raise TransportError("SCHEMA_MISMATCH", "响应包含凭据相关内容，未保存", **details)
                if (not isinstance(envelope, dict) or type(envelope.get("code")) is not int
                        or not -(2 ** 31) <= envelope["code"] < 2 ** 31):
                    if not preserve_invalid_envelope:
                        raise ValueError
                    envelope = {"code": INVALID_ENVELOPE}
            except (UnicodeError, ValueError, RecursionError):
                category = classify(http, 0) if http != 200 else "SCHEMA_MISMATCH"
                raise TransportError(category, "响应不是有效业务 JSON", **details) from None
            details["business_code"] = envelope["code"]
            request_id = envelope.get("request_id")
            if isinstance(request_id, str) and key not in request_id:
                try:
                    details["request_id"] = str(UUID(request_id))
                except ValueError:
                    pass
            category = classify(http, envelope["code"])
            result = Response(http, envelope, text, clock(), details)
        except TransportError as exc:
            category, error = exc.category, exc
        except Exception as exc:
            category = ("NETWORK_TIMEOUT" if isinstance(exc, TimeoutError) or "timeout" in type(exc).__name__.lower()
                        else "UPSTREAM_ERROR")
            error = TransportError(category, "上游连接失败或超时", **details)
        elapsed = monotonic() - started
        details.update(category=category, retryable=category in RETRYABLE, elapsed_ms=int(elapsed * 1000))
        retry_after = _delay(header, clock)
        if retry_after:
            details["retry_after_seconds"] = retry_after
        history.append({name: details[name] for name in
                        ("category", "http_status", "business_code", "elapsed_ms", "retry_after_seconds")
                        if name in details})
        delay = max(retry_after, 0.25 * 2 ** (attempt - 1) + jitter() * 0.1)
        if category in RETRYABLE and attempt < budget and elapsed + delay + 5 <= 18:
            sleep(delay)
            continue
        details["retry_history"] = history
        if result is not None:
            return result
        error.diagnostics.update(details)
        raise error
