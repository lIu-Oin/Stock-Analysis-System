import json
import unittest
from datetime import date
from unittest.mock import Mock, patch

from stock_analysis.models import ProviderError
from stock_analysis.providers.hithink import HiThinkProvider
from stock_analysis.queries import CLIENT_ONLY_QUERIES


class FakeApiError(Exception):
    def __init__(self, code):
        super().__init__("upstream text must not appear in the error")
        self.code = code


def sdk_response(sdk, payload, code=0, http=200):
    response = Mock(status_code=http, headers={})
    response.iter_content.return_value = [json.dumps({"code": code, "data": payload}).encode()]
    sdk._session.return_value.get.return_value = response
    return sdk._session.return_value.get


class HiThinkProviderTests(unittest.TestCase):
    def test_client_only_queries_fail_before_loading_sdk(self):
        with patch("stock_analysis.providers.hithink._load_sdk") as load_sdk:
            for name in CLIENT_ONLY_QUERIES:
                with self.subTest(name=name):
                    with self.assertRaisesRegex(ProviderError, "AI 客户端专用"):
                        HiThinkProvider().query(name, {})
        load_sdk.assert_not_called()

    def test_public_query_uses_sdk_credential_resolver(self):
        sdk = Mock()
        sdk.resolve_api_key.return_value = "test-only-placeholder"
        get = sdk_response(sdk, {"item": []})
        with patch("stock_analysis.providers.hithink._load_sdk", return_value=(sdk, "test")):
            result = HiThinkProvider().query("market-quotes", {"limit": 1})
        self.assertEqual(result.data, {"item": []})
        sdk.resolve_api_key.assert_called_once_with()
        self.assertEqual(get.call_args.args, ("https://fuyao.aicubes.cn/api/a-share/prices/snapshot",))
        self.assertEqual(get.call_args.kwargs["params"], {"limit": 1})

    def test_missing_and_unreadable_credentials_do_not_call_api(self):
        sdk = Mock()
        sdk.resolve_api_key.return_value = None
        with patch("stock_analysis.providers.hithink._load_sdk", return_value=(sdk, "test")):
            with self.assertRaisesRegex(ProviderError, "未配置"):
                HiThinkProvider().query("market-quotes", {})
            sdk.resolve_api_key.side_effect = RuntimeError("private credential path")
            with self.assertRaisesRegex(ProviderError, "无法读取") as error:
                HiThinkProvider().query("market-quotes", {})
        self.assertNotIn("private credential path", str(error.exception))
        sdk._session.assert_not_called()

    def test_index_daily_sends_explicit_interval(self):
        sdk = Mock()
        sdk.resolve_api_key.return_value = "test-only-placeholder"
        get = sdk_response(sdk, {"item": []})
        day = date(2025, 1, 6)
        with patch("stock_analysis.providers.hithink._load_sdk", return_value=(sdk, "test")):
            HiThinkProvider().query("index-daily", {"thscode": "000001.SH", "start": day, "end": day})
        self.assertEqual(get.call_args.kwargs["params"]["interval"], "1d")

    def test_business_permission_error_is_categorized_and_redacted(self):
        sdk = Mock(FuyaoApiError=FakeApiError)
        sdk.resolve_api_key.return_value = "test-only-placeholder"
        sdk_response(sdk, {"message": "upstream text"}, code=2004)
        with patch("stock_analysis.providers.hithink._load_sdk", return_value=(sdk, "test")):
            with self.assertRaisesRegex(ProviderError, "未获接口授权.*2004") as error:
                HiThinkProvider().query("market-quotes", {})
        self.assertNotIn("upstream text", str(error.exception))
