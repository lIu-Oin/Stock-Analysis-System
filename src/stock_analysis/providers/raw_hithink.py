"""Capture a complete Fuyao response before SDK payload extraction."""

import json
from datetime import datetime, timezone
from decimal import Decimal

from ..models import ProviderError
from .hithink import _load_sdk


def _contains_credential_field(value):
    if isinstance(value, dict):
        return any(
            name.lower().replace("-", "").replace("_", "") in
            {"authorization", "apikey", "xapikey", "cookie", "setcookie", "accesstoken", "refreshtoken", "token"}
            or _contains_credential_field(item) for name, item in value.items()
        )
    if isinstance(value, list):
        return any(_contains_credential_field(item) for item in value)
    return False


def fetch_raw(endpoint, params):
    sdk, _ = _load_sdk()
    try:
        key = sdk.resolve_api_key()
    except (RuntimeError, OSError, UnicodeError):
        raise ProviderError("无法读取同花顺凭据") from None
    if not key:
        raise ProviderError("未配置同花顺 API Key")
    try:
        response = sdk._session().get(
            f"https://fuyao.aicubes.cn{endpoint}", params=params,
            headers={"X-api-key": key}, timeout=sdk._default_config.timeout,
            allow_redirects=False,
        )
        text = response.content.decode("utf-8")
        envelope = json.loads(text, parse_float=Decimal)
    except Exception:
        raise ProviderError("接口请求失败或响应无法解析") from None
    if (key in text or key in json.dumps(envelope, default=str, ensure_ascii=False)
            or _contains_credential_field(envelope)):
        raise ProviderError("响应包含凭据相关内容，未保存")
    if not isinstance(envelope, dict) or type(envelope.get("code")) is not int:
        raise ProviderError("接口响应缺少有效业务状态")
    return response.status_code, envelope, text, datetime.now(timezone.utc)
