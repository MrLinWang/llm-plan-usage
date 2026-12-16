"""Provider tests: parsing + HTTP behavior for every registered provider.

All live providers are exercised with ``httpx.MockTransport`` (no network):
  - Kimi: ``used = limit - remaining`` conversion, ms resetTime, 404 fallback
  - Volcengine: OpenAPI V4 signing, GetCodingPlanUsage (percent-only) + GetAFPUsage
  - Ollama: dual-shape /api/balance parsing (legacy windows + credits pool)
  - OpenCode Go / ClinePass / Command Code: window parsing + neutral errors
  - DevPass: monthly, daily and premium weekly USD allowances
  - Sub2API: ``actual_cost`` extraction, groups, sanitized per-key errors
  - Registry: dispatch, credential fan-out, instance keys, error isolation
"""

from __future__ import annotations

import json
import threading
from typing import Any

import httpx
import pytest

from llm_usage.models import PlatformResult, UsageEntry
from llm_usage.providers import (
    PROVIDERS,
    _resolve_env_value,
    fetch_all,
    next_instance_key,
    resolve_provider_key,
    split_instance_key,
)
from llm_usage.providers.kimi import (
    KimiProvider,
    _parse_usage_payload,
    _window_label,
)
from llm_usage.providers.sub2api import (
    Sub2ApiProvider,
    _key_usage,
)
from llm_usage.providers.clinepass import (
    ClinePassProvider,
    _parse_usage_payload as _parse_clinepass_payload,
)
from llm_usage.providers.commandcode import (
    CommandCodeProvider,
    _parse_usage_payload as _parse_commandcode_payload,
    _plan_monthly_credits,
)
from llm_usage.providers.ollama import OllamaProvider
from llm_usage.providers.opencode_go import OpenCodeGoProvider
from llm_usage.providers.volcengine import (
    VOLCENGINE_LIMITS,
    VolcengineProvider,
    _parse_coding_plan,
    _parse_agent_plan,
    _resolve_coding_limit,
)


# ---------------------------------------------------------------------------
# Kimi parsing
# ---------------------------------------------------------------------------

def _kimi_payload_5h_and_week() -> dict:
    """Kimi response with a 5h limit window and a weekly usage window."""
    return {
        "limits": [
            {
                "name": "5小时",
                "limit": 120,
                "remaining": 40,
                "resetTime": 1723968000000,  # epoch millis
            }
        ],
        "usage": {
            "limit": 9000,
            "remaining": 4500,
            "resetTime": "2026-08-25T00:00:00Z",
        },
    }


class TestKimiParsing:
    def test_parse_5h_window_used_is_limit_minus_remaining(self) -> None:
        entries = _parse_usage_payload(_kimi_payload_5h_and_week(), "kimi")
        assert len(entries) == 2
        e5h = entries[0]
        assert e5h.label == "5小时"
        assert e5h.used == 80.0  # 120 - 40
        assert e5h.limit == 120.0
        assert e5h.remaining == 40.0
        assert e5h.percent == round(80 / 120 * 100, 1)

    def test_parse_week_window(self) -> None:
        entries = _parse_usage_payload(_kimi_payload_5h_and_week(), "kimi")
        wk = entries[1]
        assert wk.label == "每周"
        assert wk.used == 4500.0  # 9000 - 4500
        assert wk.limit == 9000.0
        assert wk.percent == 50.0

    def test_millisecond_resetime_parsed_to_iso(self) -> None:
        entries = _parse_usage_payload(_kimi_payload_5h_and_week(), "kimi")
        e5h = entries[0]
        assert e5h.reset_at is not None
        assert "T" in e5h.reset_at  # ISO 8601 from epoch millis
        # weekly resetTime is a string passthrough
        assert entries[1].reset_at == "2026-08-25T00:00:00Z"

    def test_empty_payload_returns_no_entries(self) -> None:
        assert _parse_usage_payload({}, "kimi") == []

    def test_nested_detail_shape_parsed(self) -> None:
        """Live API shape: limits[] items nest numbers under ``detail``."""
        payload = {
            "usage": {
                "limit": "100",
                "used": "27",
                "remaining": "73",
                "resetTime": "2026-08-19T16:48:27.482983Z",
            },
            "limits": [
                {
                    "window": {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"},
                    "detail": {
                        "limit": "100",
                        "used": "68",
                        "remaining": "32",
                        "resetTime": "2026-08-19T10:48:27.482983Z",
                    },
                }
            ],
        }
        entries = _parse_usage_payload(payload, "kimi")
        assert len(entries) == 2
        e5h = entries[0]
        assert e5h.label == "5小时"  # derived from window duration
        assert e5h.used == 68.0  # 100 - 32, string numbers accepted
        assert e5h.limit == 100.0
        assert e5h.remaining == 32.0
        assert e5h.reset_at == "2026-08-19T10:48:27.482983Z"

    def test_usages_ratio_fills_windows_when_legacy_block_missing(self) -> None:
        payload = {
            "usages": {
                "limit_5h": {"used_ratio": 0.0002,
                             "reset_time": "2026-10-29T06:48:26Z"},
                "limit_7d": {"used_ratio": 0.25,
                             "reset_time": "2026-11-04T16:48:26Z"},
            }
        }
        entries = _parse_usage_payload(payload, "kimi")
        assert [e.label for e in entries] == ["5小时", "每周"]
        assert entries[0].percent == 0.0  # 0.02% rounds to 0.0
        assert entries[1].percent == 25.0
        for e in entries:
            assert e.used == 0.0
            assert e.limit is None
            assert e.remaining is None
            assert e.unit == "%"
        assert entries[1].reset_at == "2026-11-04T16:48:26Z"

    def test_usages_does_not_duplicate_legacy_windows(self) -> None:
        payload = _kimi_payload_5h_and_week()
        payload["usages"] = {
            "limit_5h": {"used_ratio": 0.9},
            "limit_7d": {"used_ratio": 0.9},
        }
        entries = _parse_usage_payload(payload, "kimi")
        assert [e.label for e in entries] == ["5小时", "每周"]
        assert entries[0].used == 80.0  # legacy absolute numbers still win
        assert entries[1].used == 4500.0

    @pytest.mark.parametrize(
        ("duration", "unit", "label"),
        [
            (300, "TIME_UNIT_MINUTE", "5小时"),
            (45, "TIME_UNIT_MINUTE", "45分钟"),
            (12, "TIME_UNIT_HOUR", "12小时"),
            (1, "TIME_UNIT_DAY", "1天"),
            (7, "TIME_UNIT_DAY", "7天"),
        ],
    )
    def test_window_label_derivation(
        self, duration: int, unit: str, label: str
    ) -> None:
        assert _window_label({"duration": duration, "timeUnit": unit}) == label

    def test_window_label_unknown_unit_returns_none(self) -> None:
        assert _window_label({"duration": 5, "timeUnit": "TIME_UNIT_SECOND"}) is None
        assert _window_label(None) is None
        assert _window_label({}) is None


# ---------------------------------------------------------------------------
# Kimi HTTP via MockTransport
# ---------------------------------------------------------------------------

def _mock_client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


class TestKimiHttp:
    def test_fetch_success(self) -> None:
        payload = _kimi_payload_5h_and_week()

        def handler(req: httpx.Request) -> httpx.Response:
            assert req.url.path == "/coding/v1/usages"
            assert req.headers["Authorization"] == "Bearer sk-test"
            return httpx.Response(200, json=payload)

        provider = KimiProvider(client=_mock_client(handler))
        res = provider.fetch({"api_key": "sk-test", "display_name": "Kimi Code"})
        assert res.ok
        assert len(res.entries) == 2
        assert res.entries[0].used == 80.0

    def test_fetch_404_fallback_to_usage(self) -> None:
        payload = _kimi_payload_5h_and_week()
        calls = {"count": 0}

        def handler(req: httpx.Request) -> httpx.Response:
            calls["count"] += 1
            if req.url.path == "/coding/v1/usages":
                return httpx.Response(404)
            assert req.url.path == "/coding/v1/usage"
            return httpx.Response(200, json=payload)

        provider = KimiProvider(client=_mock_client(handler))
        res = provider.fetch({"api_key": "sk-test"})
        assert res.ok
        assert calls["count"] == 2
        assert len(res.entries) == 2

    def test_fetch_401_gives_hint_error(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(401)

        provider = KimiProvider(client=_mock_client(handler))
        res = provider.fetch({"api_key": "sk-test"})
        assert not res.ok
        assert "401" in res.error
        assert "sk-kimi" in res.error

    def test_fetch_no_key_returns_unconfigured(self) -> None:
        res = KimiProvider().fetch({})
        assert not res.ok
        assert res.error == "未配置"


# ---------------------------------------------------------------------------
# Volcengine parsing
# ---------------------------------------------------------------------------

def _coding_plan_payload() -> dict:
    """GetCodingPlanUsage response: percent-only, no used/total."""
    return {
        "Status": "Running",
        "QuotaUsage": [
            {"Level": "session", "Percent": 25.0, "ResetTimestamp": 1723968000},
            {"Level": "weekly", "Percent": 50.0, "ResetTimestamp": 1723968000},
            {"Level": "monthly", "Percent": 10.0, "ResetTimestamp": 1723968000},
        ],
    }


def _agent_plan_payload() -> dict:
    """GetAFPUsage response: AFPFiveHour/AFPWeekly/AFPMonthly with Quota/Used/ResetTime."""
    return {
        "Result": {
            "PlanType": "medium",
            "AFPFiveHour": {"Quota": 10000, "Used": 250.0, "ResetTime": 1723968000000},
            "AFPWeekly": {"Quota": 35000, "Used": 8750.0, "ResetTime": 1723968000000},
            "AFPMonthly": {"Quota": 100000, "Used": 25000.0, "ResetTime": 1723968000000},
            "AFPDaily": {"Quota": 50000, "Used": 0, "ResetTime": 1723968000000},
        },
    }


class TestVolcengineCodingParsing:
    def test_parse_coding_plan_percent_only(self) -> None:
        entries = _parse_coding_plan(_coding_plan_payload(), "volcengine-coding", "pro", None)
        assert len(entries) == 3
        labels = [e.label for e in entries]
        assert labels == ["5小时", "每周", "每月"]
        # session window: 25% of pro limit (6000) = 1500
        e = entries[0]
        assert e.percent == 25.0
        assert e.limit == 6000.0
        assert e.used == 1500.0  # derived: 25% * 6000
        assert e.remaining == 4500.0

    def test_parse_coding_plan_no_tier_shows_percent_only(self) -> None:
        entries = _parse_coding_plan(_coding_plan_payload(), "volcengine-coding", None, None)
        e = entries[0]
        assert e.percent == 25.0
        assert e.limit is None
        assert e.used == 0.0
        assert e.remaining is None

    def test_coding_limit_override_from_config(self) -> None:
        override = {"session": 999, "weekly": 9999, "monthly": 99999}
        entries = _parse_coding_plan(_coding_plan_payload(), "volcengine-coding", "lite", override)
        assert entries[0].limit == 999.0
        assert entries[0].used == round(25.0 / 100 * 999, 0)

    def test_coding_resettimestamp_seconds_to_iso(self) -> None:
        entries = _parse_coding_plan(_coding_plan_payload(), "volcengine-coding", "pro", None)
        assert entries[0].reset_at is not None
        assert "T" in entries[0].reset_at

    def test_resolve_coding_limit_pro_values(self) -> None:
        assert _resolve_coding_limit("session", "pro", None) == 6000
        assert _resolve_coding_limit("weekly", "pro", None) == 45000
        assert _resolve_coding_limit("monthly", "pro", None) == 90000
        assert _resolve_coding_limit("session", "lite", None) == 1200


class TestVolcengineAgentParsing:
    def test_parse_agent_plan_used_quota(self) -> None:
        entries = _parse_agent_plan(_agent_plan_payload(), "volcengine-agent", "medium")
        assert len(entries) == 3  # 5h + weekly + monthly (daily skipped)
        e5h = entries[0]
        assert e5h.label == "5小时"
        assert e5h.used == 250.0
        assert e5h.limit == 10000.0  # Quota
        assert e5h.remaining == 9750.0
        assert e5h.percent == 2.5  # 250/10000*100

    def test_agent_daily_skipped(self) -> None:
        entries = _parse_agent_plan(_agent_plan_payload(), "volcengine-agent", "medium")
        labels = [e.label for e in entries]
        assert "每日" not in labels

    def test_agent_resettimestamp_ms_to_iso(self) -> None:
        entries = _parse_agent_plan(_agent_plan_payload(), "volcengine-agent", "medium")
        assert entries[0].reset_at is not None
        assert "T" in entries[0].reset_at


class TestVolcengineHttp:
    def _openapi_handler(self, action: str, coding_data: dict, agent_data: dict):
        def handler(req: httpx.Request) -> httpx.Response:
            assert req.url.params.get("Action") == action
            assert req.url.params.get("Version") == "2024-01-01"
            # V4 signing headers present
            assert "Authorization" in req.headers
            assert req.headers["Authorization"].startswith("HMAC-SHA256")
            assert "X-Date" in req.headers
            if "GetCodingPlanUsage" in action:
                return httpx.Response(200, json={"Result": coding_data})
            return httpx.Response(200, json=agent_data)
        return handler

    def test_coding_plan_fetch(self) -> None:
        handler = self._openapi_handler(
            "GetCodingPlanUsage", _coding_plan_payload(), _agent_plan_payload()
        )
        provider = VolcengineProvider(client=_mock_client(handler))
        res = provider.fetch({
            "access_key": "AKLT-test",
            "secret_key": "sk-test",
            "plan_type": "coding",
            "tier": "pro",
            "_platform_key": "volcengine-coding",
            "display_name": "火山方舟 Coding Plan",
        })
        assert res.ok
        assert len(res.entries) == 3
        assert res.entries[0].percent == 25.0
        assert res.entries[0].limit == 6000.0

    def test_agent_plan_fetch(self) -> None:
        handler = self._openapi_handler(
            "GetAFPUsage", _coding_plan_payload(), _agent_plan_payload()
        )
        provider = VolcengineProvider(client=_mock_client(handler))
        res = provider.fetch({
            "access_key": "AKLT-test",
            "secret_key": "sk-test",
            "plan_type": "agent",
            "tier": "medium",
            "_platform_key": "volcengine-agent",
            "display_name": "火山方舟 Agent Plan",
        })
        assert res.ok
        assert len(res.entries) == 3
        assert res.entries[0].used == 250.0
        assert res.entries[0].limit == 10000.0  # Quota from AFPFiveHour

    def test_no_aksk_returns_unconfigured(self) -> None:
        res = VolcengineProvider().fetch({})
        assert not res.ok
        assert "AK/SK" in res.error

    def test_openapi_error_response(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={
                "ResponseMetadata": {"Error": {"Code": "AccessDenied", "Message": "权限不足"}}
            })
        provider = VolcengineProvider(client=_mock_client(handler))
        res = provider.fetch({
            "access_key": "AKLT-test", "secret_key": "sk-test",
            "plan_type": "coding", "tier": "pro",
            "_platform_key": "volcengine-coding", "display_name": "火山方舟",
        })
        assert not res.ok
        # 脱敏:只透出错误码,不回显上游 Message
        assert res.error == "AccessDenied"

    def test_http_error(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(500)
        provider = VolcengineProvider(client=_mock_client(handler))
        res = provider.fetch({
            "access_key": "AKLT-test", "secret_key": "sk-test",
            "plan_type": "coding", "tier": "pro",
            "_platform_key": "volcengine-coding", "display_name": "火山方舟",
        })
        assert not res.ok
        assert res.error == "HTTP 500"  # 不回显上游响应体


# ---------------------------------------------------------------------------
# Ollama Cloud (live API)
# ---------------------------------------------------------------------------

def _ollama_balance_payload_legacy() -> dict:
    """Ollama /api/balance response for legacy plans (session/weekly limits)."""
    return {
        "included": {
            "session": {"remaining_percent": 66.7,
                        "resets_at": "2026-10-09T10:00:00Z"},
            "weekly": {"remaining_percent": 86.4,
                       "resets_at": "2026-10-12T00:00:00Z"},
        },
        "purchased": {"balance_usd": 25},
    }


def _ollama_balance_payload_credits() -> dict:
    """Ollama /api/balance response for credits-based plans (monthly pool)."""
    return {
        "included": {
            "balance_usd": 72.5,
            "allowance_usd": 100,
            "period": {"from": "2026-09-15T09:30:00Z",
                       "until": "2026-10-15T09:30:00Z"},
        },
        "purchased": {"balance_usd": 25},
    }


class TestOllamaHttp:
    def test_fetch_success_legacy_windows(self) -> None:
        payload = _ollama_balance_payload_legacy()
        def handler(req: httpx.Request) -> httpx.Response:
            assert req.url.path == "/api/balance"
            assert req.headers["Authorization"] == "Bearer test-key"
            return httpx.Response(200, json=payload)
        provider = OllamaProvider(client=_mock_client(handler))
        res = provider.fetch({"api_key": "test-key", "display_name": "Ollama Cloud",
                              "_platform_key": "ollama"})
        assert res.ok
        assert len(res.entries) == 2
        # remaining_percent 66.7 → 33.3 used; 86.4 → 13.6 used
        assert res.entries[0].label == "5小时"
        assert res.entries[0].percent == 33.3
        assert res.entries[0].reset_at == "2026-10-09T10:00:00Z"
        assert res.entries[0].unit == "%"
        assert res.entries[1].label == "每周"
        assert res.entries[1].percent == 13.6
        assert res.entries[1].reset_at == "2026-10-12T00:00:00Z"
        assert res.entries[0].is_manual is False

    def test_fetch_success_credits_monthly(self) -> None:
        payload = _ollama_balance_payload_credits()
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=payload)
        provider = OllamaProvider(client=_mock_client(handler))
        res = provider.fetch({"api_key": "test-key", "display_name": "Ollama Cloud"})
        assert res.ok
        assert len(res.entries) == 1
        entry = res.entries[0]
        assert entry.label == "每月"
        assert entry.unit == "$"
        assert entry.used == 27.5  # allowance 100 - balance 72.5
        assert entry.limit == 100
        assert entry.remaining == 72.5
        assert entry.percent == 27.5
        assert entry.reset_at == "2026-10-15T09:30:00Z"

    def test_fetch_no_usable_limits(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"included": {}, "purchased": {"balance_usd": 0}})
        provider = OllamaProvider(client=_mock_client(handler))
        res = provider.fetch({"api_key": "test-key"})
        assert not res.ok
        assert res.error == "响应中未找到用量数据"

    def test_fetch_clamps_out_of_range_percent(self) -> None:
        # 上游异常值(remaining_percent > 100 或负数)必须夹到 0-100,
        # 否则显示层进度条填充会越界串行。
        payload = {
            "included": {
                "session": {"remaining_percent": 120, "resets_at": "2026-10-09T10:00:00Z"},
                "weekly": {"remaining_percent": -5, "resets_at": "2026-10-12T00:00:00Z"},
            },
            "purchased": {"balance_usd": 0},
        }
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=payload)
        provider = OllamaProvider(client=_mock_client(handler))
        res = provider.fetch({"api_key": "test-key"})
        assert res.ok
        assert [e.percent for e in res.entries] == [0.0, 100.0]

    def test_fetch_401(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(401)
        provider = OllamaProvider(client=_mock_client(handler))
        res = provider.fetch({"api_key": "test-key", "display_name": "Ollama Cloud"})
        assert not res.ok
        assert "401" in res.error

    def test_no_key_returns_unconfigured(self) -> None:
        res = OllamaProvider().fetch({})
        assert not res.ok
        assert res.error == "未配置"


# ---------------------------------------------------------------------------
# OpenCode Go (live API)
# ---------------------------------------------------------------------------

def _opencode_go_usage_payload() -> dict:
    """opencode.ai/zen/go/v1/usage response: percent + resetsAt per window."""
    return {
        "usage": {
            "rolling": {"status": "ok", "percent": 3, "resetsAt": "2026-08-19T04:23:00.867Z"},
            "weekly": {"status": "ok", "percent": 25, "resetsAt": "2026-08-24T00:00:00.867Z"},
            "monthly": {"status": "ok", "percent": 12, "resetsAt": "2026-09-17T17:37:53.867Z"},
        }
    }


class TestOpenCodeGoHttp:
    def test_fetch_success(self) -> None:
        payload = _opencode_go_usage_payload()
        def handler(req: httpx.Request) -> httpx.Response:
            assert req.url.path == "/zen/go/v1/usage"
            assert req.headers["Authorization"] == "Bearer test-key"
            return httpx.Response(200, json=payload)
        provider = OpenCodeGoProvider(client=_mock_client(handler))
        res = provider.fetch({"api_key": "test-key", "display_name": "OpenCode Go",
                              "_platform_key": "opencode-go"})
        assert res.ok
        assert len(res.entries) == 3
        labels = [e.label for e in res.entries]
        assert labels == ["5小时", "每周", "每月"]
        # 新版 Go 计划额度按模型不同,$ 池不可推导 → 百分比行
        e = res.entries[0]
        assert e.percent == 3.0
        assert e.limit is None
        assert e.used == 0.0
        assert e.remaining is None
        assert e.unit == "%"
        assert e.is_manual is False
        assert e.reset_at == "2026-08-19T04:23:00.867Z"
        assert [x.percent for x in res.entries] == [3.0, 25.0, 12.0]

    def test_fetch_401(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(401)
        provider = OpenCodeGoProvider(client=_mock_client(handler))
        res = provider.fetch({"api_key": "test-key", "display_name": "OpenCode Go"})
        assert not res.ok
        assert "401" in res.error

    def test_expired_key_gets_regeneration_hint(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"error": {
                "type": "authentication_error",
                "code": "api_key_expired",
                "message": "This API key has expired.",
            }})
        provider = OpenCodeGoProvider(client=_mock_client(handler))
        res = provider.fetch({"api_key": "expired"})
        assert not res.ok
        assert res.error == "API key 已过期，请在 OpenCode Console 重新生成"

    def test_403_means_not_subscribed(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(403, json={"error": {"type": "AuthError"}})
        provider = OpenCodeGoProvider(client=_mock_client(handler))
        res = provider.fetch({"api_key": "k"})
        assert not res.ok
        assert res.error == "未订阅 OpenCode Go"

    def test_workspace_header_is_optional(self) -> None:
        seen: list[str | None] = []

        def handler(req: httpx.Request) -> httpx.Response:
            seen.append(req.headers.get("x-opencode-org-id"))
            return httpx.Response(200, json=_opencode_go_usage_payload())

        provider = OpenCodeGoProvider(client=_mock_client(handler))
        provider.fetch({"api_key": "k"})
        provider.fetch({"api_key": "k", "workspace_id": "wrk_123"})
        assert seen == [None, "wrk_123"]

    def test_rate_limited_and_bad_percent(self) -> None:
        payload = {"usage": {
            "rolling": {"status": "rate-limited", "percent": 100,
                        "resetsAt": "2026-08-19T04:23:00.867Z"},
            "weekly": {"status": "ok", "percent": "abc"},
            "monthly": {"status": "ok"},
        }}
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=payload)
        provider = OpenCodeGoProvider(client=_mock_client(handler))
        res = provider.fetch({"api_key": "k"})
        assert res.ok
        assert [(e.label, e.percent) for e in res.entries] == [("5小时", 100.0)]

    def test_no_key_returns_unconfigured(self) -> None:
        res = OpenCodeGoProvider().fetch({})
        assert not res.ok
        assert res.error == "未配置"


# ---------------------------------------------------------------------------
# ClinePass (live API)
# ---------------------------------------------------------------------------

def _clinepass_usage_payload() -> dict:
    """ClinePass usage-limits response: percent-only windows in an envelope."""
    return {
        "success": True,
        "data": {
            "limits": [
                {"type": "weekly", "percentUsed": 12.5,
                 "resetsAt": "2026-08-31T00:00:00Z"},
                {"type": "five_hour", "percentUsed": 42.5,
                 "resetsAt": "2026-08-26T18:00:00Z"},
                {"type": "monthly", "percentUsed": "3.1",
                 "resetsAt": "2026-09-01T00:00:00Z"},
                {"type": "daily", "percentUsed": 9.9,
                 "resetsAt": "2026-08-27T00:00:00Z"},  # 未知窗口 → 跳过
            ]
        },
    }


class TestClinePassParsing:
    def test_windows_mapped_in_fixed_order(self) -> None:
        entries = _parse_clinepass_payload(_clinepass_usage_payload(), "clinepass")
        assert [e.label for e in entries] == ["5小时", "每周", "每月"]
        five_hour, weekly, monthly = entries
        assert five_hour.percent == 42.5
        assert weekly.percent == 12.5
        assert monthly.percent == 3.1  # JSON 字符串数字也接受
        # reset_at 原样透传(ISO UTC)
        assert five_hour.reset_at == "2026-08-26T18:00:00Z"
        # 与 Ollama 同型的百分比形态:无绝对额度
        for e in entries:
            assert e.platform == "clinepass"
            assert e.unit == "%"
            assert e.used == 0.0
            assert e.limit is None
            assert e.remaining is None

    def test_percent_clamped_and_bad_values_skipped(self) -> None:
        payload = {"data": {"limits": [
            {"type": "five_hour", "percentUsed": 140},
            {"type": "weekly", "percentUsed": "abc"},
            {"type": "monthly"},
        ]}}
        entries = _parse_clinepass_payload(payload, "clinepass")
        assert len(entries) == 1
        assert entries[0].label == "5小时"
        assert entries[0].percent == 100.0

    def test_epoch_millis_reset_time_converted_to_utc_iso(self) -> None:
        payload = {"data": {"limits": [
            {"type": "five_hour", "percentUsed": 1, "resetsAt": 1798387200000},
        ]}}
        entries = _parse_clinepass_payload(payload, "clinepass")
        assert entries[0].reset_at is not None
        assert entries[0].reset_at.endswith("Z")

    def test_missing_or_malformed_data_yields_no_entries(self) -> None:
        assert _parse_clinepass_payload({}, "clinepass") == []
        assert _parse_clinepass_payload({"data": {}}, "clinepass") == []
        assert _parse_clinepass_payload(
            {"data": {"limits": "junk"}}, "clinepass") == []


class TestClinePassHttp:
    def test_fetch_success_hits_versioned_endpoint(self) -> None:
        payload = _clinepass_usage_payload()
        seen: dict = {}
        def handler(req: httpx.Request) -> httpx.Response:
            seen["path"] = req.url.path
            seen["auth"] = req.headers.get("Authorization")
            return httpx.Response(200, json=payload)
        provider = ClinePassProvider(client=_mock_client(handler))
        res = provider.fetch({
            "api_key": "test-key", "display_name": "ClinePass",
            "_platform_key": "clinepass",
        })
        assert res.ok
        # 默认 base_url(.../api) 归一化到版本根
        assert seen["path"] == "/api/v1/users/me/plan/usage-limits"
        assert seen["auth"] == "Bearer test-key"
        assert len(res.entries) == 3

    def test_base_url_variants_normalize_to_same_endpoint(self) -> None:
        variants = (
            "https://api.cline.bot",
            "https://api.cline.bot/api",
            "https://api.cline.bot/api/v1",
            "https://api.cline.bot/api/v1/",
        )
        paths: list[str] = []

        def handler(req: httpx.Request) -> httpx.Response:
            paths.append(req.url.path)
            return httpx.Response(200, json=_clinepass_usage_payload())

        provider = ClinePassProvider(client=_mock_client(handler))
        for base in variants:
            res = provider.fetch({
                "base_url": base, "api_key": "k",
                "_platform_key": "clinepass", "display_name": "ClinePass",
            })
            assert res.ok, base
        assert paths == ["/api/v1/users/me/plan/usage-limits"] * len(variants)

    def test_fetch_401_neutral_error(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(401)
        provider = ClinePassProvider(client=_mock_client(handler))
        res = provider.fetch({"api_key": "bad-key"})
        assert not res.ok
        assert res.error == "认证失败(401)"

    def test_no_plan_history_maps_to_subscription_hint(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(404, json={
                "data": None,
                "error": "no plan history found for user",
                "success": False,
            })
        provider = ClinePassProvider(client=_mock_client(handler))
        res = provider.fetch({"api_key": "k"})
        assert not res.ok
        assert res.error == "无 ClinePass 订阅"

    def test_plain_404_stays_http_error(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(404, json={"error": "Not Found"})
        provider = ClinePassProvider(client=_mock_client(handler))
        res = provider.fetch({"api_key": "k"})
        assert not res.ok
        assert res.error == "请求失败(HTTP 404)"

    def test_http_error_not_echoed(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(503, json={"error": "upstream detail xyz"})
        provider = ClinePassProvider(client=_mock_client(handler))
        res = provider.fetch({"api_key": "k"})
        assert not res.ok
        assert res.error == "请求失败(HTTP 503)"  # 不回显上游响应体

    def test_empty_limits_is_error(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, json={"success": True, "data": {"limits": []}})
        provider = ClinePassProvider(client=_mock_client(handler))
        res = provider.fetch({"api_key": "k"})
        assert not res.ok
        assert res.error == "响应中未找到用量数据"

    def test_no_key_returns_unconfigured(self) -> None:
        res = ClinePassProvider().fetch({})
        assert not res.ok
        assert res.error == "未配置"

    def test_network_error_sanitized(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("boom")
        provider = ClinePassProvider(client=_mock_client(handler))
        res = provider.fetch({"api_key": "k"})
        assert not res.ok
        assert res.error == "网络错误"


# ---------------------------------------------------------------------------
# Command Code (live API)
# ---------------------------------------------------------------------------

def _commandcode_credits_payload() -> dict:
    """/alpha/billing/credits response (GOAT plan, no envelope)."""
    return {
        "credits": {
            "belowThreshold": False,
            "creditThreshold": 0,
            "monthlyCredits": 69.9966468915,
            "purchasedCredits": 0,
            "freeCredits": 0,
        },
        "windowLimits": {
            "limited": True,
            "exceeded": None,
            "fiveHour": {"used": 0.0033531085, "cap": 14, "exceeded": False,
                         "resetAt": 1789716175624},
            "weekly": {"used": 0.0033531085, "cap": 35, "exceeded": False,
                       "resetAt": 1790302975624},
        },
        # Current API always includes Cloud fields; 0/0 must stay hidden.
        "sandboxAccess": True,
        "sandboxMinutes": {"usedMinutes": 0, "limitMinutes": 0,
                           "overageUsd": 0, "resetAt": 1793491200000},
    }


def _commandcode_subscription(status: str = "active",
                              plan_id: str = "individual-goat") -> dict:
    return {
        "success": True,
        "data": {
            "status": status,
            "planId": plan_id,
            "currentPeriodStart": "2026-09-18T02:14:30.000Z",
            "currentPeriodEnd": "2026-10-18T02:14:30.000Z",
        },
    }


class TestCommandCodeParsing:
    def test_windows_and_monthly_mapped_in_fixed_order(self) -> None:
        entries = _parse_commandcode_payload(
            _commandcode_credits_payload(),
            _commandcode_subscription()["data"],
            "commandcode",
        )
        assert [e.label for e in entries] == ["5小时", "每周", "每月"]
        five_hour, weekly, monthly = entries
        assert five_hour.used == 0.0033531085
        assert five_hour.limit == 14.0
        assert five_hour.remaining == 13.9966468915
        assert five_hour.percent == 0.0
        assert five_hour.reset_at == "2026-09-18T07:22:55.624000Z"
        assert weekly.limit == 35.0
        assert weekly.remaining == 34.9966468915
        assert weekly.reset_at == "2026-09-25T02:22:55.624000Z"
        # 每月 = 套餐总额 - 月度剩余
        assert monthly.used == pytest.approx(0.0033531085)
        assert monthly.limit == 70.0
        assert monthly.remaining == 69.9966468915
        assert monthly.reset_at == "2026-10-18T02:14:30.000Z"
        for e in entries:
            assert e.platform == "commandcode"
            assert e.unit == "$"

    def test_monthly_clamped_when_credits_exceed_plan_total(self) -> None:
        payload = _commandcode_credits_payload()
        payload["credits"]["monthlyCredits"] = 120.0  # 赠送额度推高剩余
        entries = _parse_commandcode_payload(
            payload, _commandcode_subscription()["data"], "commandcode"
        )
        monthly = entries[-1]
        assert monthly.label == "每月"
        assert monthly.used == 0.0
        assert monthly.remaining == 70.0

    def test_monthly_silently_skipped_for_unknown_or_inactive_plan(self) -> None:
        payload = _commandcode_credits_payload()
        for subscription in (
            _commandcode_subscription(plan_id="individual-future")["data"],
            _commandcode_subscription(status="canceled")["data"],
        ):
            entries = _parse_commandcode_payload(
                payload, subscription, "commandcode"
            )
            assert [e.label for e in entries] == ["5小时", "每周"]

    def test_incomplete_window_skipped_without_dropping_others(self) -> None:
        payload = _commandcode_credits_payload()
        del payload["windowLimits"]["fiveHour"]["cap"]
        payload["windowLimits"]["weekly"]["used"] = "x"
        entries = _parse_commandcode_payload(
            payload, _commandcode_subscription()["data"], "commandcode"
        )
        assert [e.label for e in entries] == ["每月"]

    def test_missing_or_malformed_payload_yields_no_entries(self) -> None:
        assert _parse_commandcode_payload({}, None, "commandcode") == []
        assert _parse_commandcode_payload(
            {"windowLimits": []}, None, "commandcode"
        ) == []
        assert _parse_commandcode_payload(
            {"credits": "junk"}, None, "commandcode"
        ) == []
        assert _parse_commandcode_payload(
            {"windowLimits": "junk"}, None, "commandcode"
        ) == []

    def test_non_dict_subscription_degrades_to_window_rows(self) -> None:
        entries = _parse_commandcode_payload(
            _commandcode_credits_payload(), {"data": "junk"}, "commandcode"
        )
        assert [e.label for e in entries] == ["5小时", "每周"]

    def test_sandbox_minutes_row_with_monthly_quota(self) -> None:
        payload = _commandcode_credits_payload()
        payload["sandboxAccess"] = True
        payload["sandboxMinutes"] = {
            "usedMinutes": 12, "limitMinutes": 60,
            "overageUsd": 0, "resetAt": 1793491200000,
        }
        entries = _parse_commandcode_payload(
            payload, _commandcode_subscription()["data"], "commandcode"
        )
        assert [e.label for e in entries] == ["5小时", "每周", "每月", "云端分钟"]
        sandbox = entries[-1]
        assert sandbox.used == 12.0
        assert sandbox.limit == 60.0
        assert sandbox.remaining == 48.0
        assert sandbox.percent == 20.0
        assert sandbox.reset_at == "2026-11-01T00:00:00Z"
        assert sandbox.unit == "分钟"

    def test_sandbox_minutes_used_only_without_quota(self) -> None:
        payload = _commandcode_credits_payload()
        payload["sandboxAccess"] = True
        payload["sandboxMinutes"] = {
            "usedMinutes": 7.5, "limitMinutes": 0,
            "overageUsd": 0.02, "resetAt": 1793491200000,
        }
        entries = _parse_commandcode_payload(
            payload, _commandcode_subscription()["data"], "commandcode"
        )
        sandbox = entries[-1]
        assert sandbox.label == "云端分钟"
        assert sandbox.used == 7.5
        assert sandbox.limit is None
        assert sandbox.remaining is None
        assert sandbox.percent is None
        assert sandbox.reset_at is None
        assert sandbox.unit == "分钟"

    def test_sandbox_minutes_hidden_without_access_or_usage(self) -> None:
        base = _commandcode_credits_payload()
        cases = [
            {**base, "sandboxAccess": True, "sandboxMinutes": {
                "usedMinutes": 0, "limitMinutes": 0}},
            {**base, "sandboxAccess": False, "sandboxMinutes": {
                "usedMinutes": 5, "limitMinutes": 60}},
            {**base, "sandboxAccess": True, "sandboxMinutes": "junk"},
            base,
        ]
        for payload in cases:
            entries = _parse_commandcode_payload(
                payload, _commandcode_subscription()["data"], "commandcode"
            )
            assert [e.label for e in entries] == ["5小时", "每周", "每月"]

    def test_plan_monthly_credits_longest_prefix(self) -> None:
        assert _plan_monthly_credits("individual-pro-v1") == 80.0
        assert _plan_monthly_credits("individual-pro") == 30.0
        assert _plan_monthly_credits("individual-goat") == 70.0
        assert _plan_monthly_credits("INDIVIDUAL-GOAT") == 70.0
        assert _plan_monthly_credits("individual_pro_v1") == 80.0
        assert _plan_monthly_credits("teams-pro") == 40.0
        assert _plan_monthly_credits("unknown") is None
        assert _plan_monthly_credits(None) is None
        assert _plan_monthly_credits(7) is None


class TestCommandCodeHttp:
    def test_fetch_success_hits_both_endpoints(self) -> None:
        seen: list[dict] = []

        def handler(req: httpx.Request) -> httpx.Response:
            seen.append({
                "path": req.url.path,
                "query": req.url.query,
                "auth": req.headers.get("Authorization"),
            })
            if req.url.path == "/alpha/billing/credits":
                return httpx.Response(200, json=_commandcode_credits_payload())
            return httpx.Response(200, json=_commandcode_subscription())

        provider = CommandCodeProvider(client=_mock_client(handler))
        res = provider.fetch({
            "api_key": "test-key", "display_name": "Command Code",
            "_platform_key": "commandcode",
        })
        assert res.ok
        assert res.platform == "commandcode"
        assert res.warning is None
        assert len(res.entries) == 3
        assert [s["path"] for s in seen] == [
            "/alpha/billing/credits", "/alpha/billing/subscriptions",
        ]
        # 个人 plan 不带 orgId 查询参数
        for s in seen:
            assert s["query"] == b""
            assert s["auth"] == "Bearer test-key"

    def test_subscription_failure_warns_and_keeps_windows(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            if req.url.path == "/alpha/billing/credits":
                return httpx.Response(200, json=_commandcode_credits_payload())
            return httpx.Response(500, json={"error": "boom"})

        provider = CommandCodeProvider(client=_mock_client(handler))
        res = provider.fetch({"api_key": "k"})
        assert res.ok
        assert len(res.entries) == 2
        assert res.warning == "订阅信息获取失败，已跳过每月额度"

    def test_all_empty_payload_is_error(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"windowLimits": {"limited": False}})

        provider = CommandCodeProvider(client=_mock_client(handler))
        res = provider.fetch({"api_key": "k"})
        assert not res.ok
        assert res.error == "响应中未找到用量数据"

    def test_credits_401_neutral_error(self) -> None:
        marker = "upstream-detail-xyz"

        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={
                "success": False,
                "error": {"code": "UNAUTHORIZED", "status": 401,
                          "message": marker},
            })

        provider = CommandCodeProvider(client=_mock_client(handler))
        res = provider.fetch({"api_key": "bad-key"})
        assert not res.ok
        assert res.error == "认证失败(401)"
        assert marker not in (res.error or "")
        assert marker not in (res.warning or "")

    def test_credits_http_error_not_echoed(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(500, json={"error": "upstream detail xyz"})

        provider = CommandCodeProvider(client=_mock_client(handler))
        res = provider.fetch({"api_key": "k"})
        assert not res.ok
        assert res.error == "请求失败(HTTP 500)"

    def test_network_error_sanitized(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("boom")

        provider = CommandCodeProvider(client=_mock_client(handler))
        res = provider.fetch({"api_key": "k"})
        assert not res.ok
        assert res.error == "网络错误"

    def test_no_key_returns_unconfigured(self) -> None:
        res = CommandCodeProvider().fetch({})
        assert not res.ok
        assert res.error == "未配置"


# ---------------------------------------------------------------------------
# Sub2API
# ---------------------------------------------------------------------------

def _gateway_usage_payload() -> dict:
    return {
        "usage": {
            "today": {
                "requests": 64,
                "input_tokens": 372417,
                "output_tokens": 13854,
                "cache_read_tokens": 3217408,
                "total_tokens": 3603679,
                "cost": "3.88",
                "actual_cost": "1.94",
                "remaining": "997859.27",
            },
            "daily_usage": [
                {"date": "2026-08-19", "actual_cost": "0.51"},
                {"date": "2026-08-20", "actual_cost": "1.94"},
            ],
        }
    }


class TestGatewayParsing:
    def test_today_falls_back_to_actual_cost(self) -> None:
        usage = _key_usage(_gateway_usage_payload())
        assert usage is not None
        assert usage.usages == {"每日": 1.94}
        # 老面板没有 subscription → 限额未知,由 config daily_limit 兜底
        assert usage.limits == {}
        assert usage.expires_at is None

    def test_subscription_windows_drive_usage_and_limits(self) -> None:
        usage = _key_usage({
            "usage": {"today": {"actual_cost": "9.99"}},
            "subscription": {
                "daily_usage_usd": "1.5", "daily_limit_usd": 200,
                "weekly_usage_usd": 19.5, "weekly_limit_usd": 1000,
                "monthly_usage_usd": "19.5", "monthly_limit_usd": "4000",
                "expires_at": "2027-10-10T03:23:54.367593-07:00",
            },
        })
        assert usage is not None
        # subscription 与 usage.today 口径不同时,以面板配额口径为准
        assert usage.usages == {"每日": 1.5, "每周": 19.5, "每月": 19.5}
        assert usage.limits == {"每日": 200.0, "每周": 1000.0, "每月": 4000.0}
        assert usage.expires_at == "2027-10-10T03:23:54.367593-07:00"

    def test_partial_subscription_reports_only_present_windows(self) -> None:
        usage = _key_usage({"subscription": {"daily_usage_usd": 1.0}})
        assert usage is not None
        assert usage.usages == {"每日": 1.0}
        assert usage.limits == {"每日": None}

    def test_daily_usage_is_fallback_when_today_missing(self) -> None:
        usage = _key_usage(
            {"usage": {"daily_usage": [{"actual_cost": "0.51"}, {"actual_cost": "1.94"}]}}
        )
        assert usage is not None
        assert usage.usages["每日"] == 1.94

    def test_top_level_daily_usage_is_fallback(self) -> None:
        usage = _key_usage({"usage": {}, "daily_usage": [{"actual_cost": "1.94"}]})
        assert usage is not None
        assert usage.usages["每日"] == 1.94

    def test_cost_is_fallback_for_older_payload(self) -> None:
        usage = _key_usage({"usage": {"today": {"cost": "3.88"}}})
        assert usage is not None
        assert usage.usages["每日"] == 3.88

    def test_missing_cost_returns_none(self) -> None:
        assert _key_usage({"usage": {"today": {}}}) is None


class TestGatewayHttp:
    def test_fetch_reads_top_level_api_key_env(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GATEWAY_TEST_KEY", "secret")

        def handler(req: httpx.Request) -> httpx.Response:
            assert req.url.path == "/v1/usage"
            assert req.headers["Authorization"] == "Bearer secret"
            return httpx.Response(200, json=_gateway_usage_payload())

        provider = Sub2ApiProvider(client=_mock_client(handler))
        result = provider.fetch({
            "api_key": "env:GATEWAY_TEST_KEY",
            "base_url": "http://sub2api.test",
            "_platform_key": "sub2api",
            "display_name": "Sub2API",
        })
        assert result.ok
        assert result.entries[0].used == 1.94

    def test_fetch_uses_explicit_config_overrides(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            assert req.url.path == "/custom-usage"
            assert req.headers["Authorization"] == "Bearer explicit"
            return httpx.Response(200, json=_gateway_usage_payload())

        provider = Sub2ApiProvider(client=_mock_client(handler))
        result = provider.fetch({
            "api_key": "explicit",
            "base_url": "http://sub2api.test",
            "usage_path": "/custom-usage",
        })
        assert result.ok

    def test_fetch_401_gives_hint(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"code": "INVALID_API_KEY"})

        provider = Sub2ApiProvider(client=_mock_client(handler))
        result = provider.fetch({
            "api_key": "invalid",
            "base_url": "http://sub2api.test",
        })
        assert not result.ok
        assert "401" in result.error
        assert "SUB2API_API_KEY" in result.error

    def test_no_key_returns_unconfigured(self) -> None:
        result = Sub2ApiProvider().fetch({"base_url": "http://sub2api.test"})
        assert not result.ok
        assert result.error == "未配置 API key"

    def test_no_base_url_returns_error(self) -> None:
        result = Sub2ApiProvider().fetch({"api_key": "secret"})
        assert not result.ok
        assert result.error == "未配置 base_url"

    def test_groups_sum_actual_cost_across_keys(self) -> None:
        seen_auth: list[str] = []

        def handler(req: httpx.Request) -> httpx.Response:
            seen_auth.append(req.headers["Authorization"])
            cost = "1.25" if req.headers["Authorization"] == "Bearer key-a" else "0.75"
            return httpx.Response(200, json={"usage": {"today": {"actual_cost": cost}}})

        provider = Sub2ApiProvider(client=_mock_client(handler))
        result = provider.fetch({
            "base_url": "http://sub2api.test",
            "groups": [
                {"name": "team-a", "daily_limit": 10, "api_keys": ["key-a", "key-b"]},
            ],
        })
        assert result.ok
        # 老面板没有 subscription → 单行;plan 用分组名,限额取 config 覆盖
        assert [(e.label, e.plan) for e in result.entries] == [("每日", "team-a")]
        assert result.entries[0].used == 2.0
        assert result.entries[0].limit == 10.0
        assert sorted(seen_auth) == ["Bearer key-a", "Bearer key-b"]

    def test_groups_are_requested_concurrently_in_config_order(self) -> None:
        """分组并发请求(串行时第一个请求会卡在栅栏上超时),结果仍按配置顺序。"""
        barrier = threading.Barrier(3, timeout=5)

        def handler(req: httpx.Request) -> httpx.Response:
            barrier.wait()
            cost = req.headers["Authorization"].removeprefix("Bearer key-")
            return httpx.Response(200, json={"usage": {"today": {"actual_cost": cost}}})

        provider = Sub2ApiProvider(client=_mock_client(handler))
        result = provider.fetch({
            "base_url": "http://sub2api.test",
            "groups": [
                {"name": name, "api_keys": [f"key-{cost}"]}
                for name, cost in (("组C", 3), ("组A", 1), ("组B", 2))
            ],
        })
        assert result.ok
        assert [(e.plan, e.used) for e in result.entries] == [
            ("组C", 3.0), ("组A", 1.0), ("组B", 2.0),
        ]

    def test_groups_partial_failure_keeps_successful_sum_with_warning(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            if req.headers["Authorization"] == "Bearer bad":
                return httpx.Response(401)
            return httpx.Response(200, json={"usage": {"today": {"actual_cost": "2"}}})

        provider = Sub2ApiProvider(client=_mock_client(handler))
        result = provider.fetch({
            "base_url": "http://sub2api.test",
            "groups": [{"name": "team", "api_keys": ["good", "bad"]}],
        })
        assert result.ok
        assert result.entries[0].used == 2.0
        assert result.warning is not None
        assert "team" in result.warning

    def test_groups_all_keys_fail_sets_error(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(401)

        provider = Sub2ApiProvider(client=_mock_client(handler))
        result = provider.fetch({
            "base_url": "http://sub2api.test",
            "groups": [{"name": "team", "api_keys": ["bad-a", "bad-b"]}],
        })
        assert not result.ok
        assert result.entries == []

    def test_duplicate_key_across_groups_is_a_config_error(self) -> None:
        provider = Sub2ApiProvider(client=_mock_client(lambda req: httpx.Response(200, json={})))
        result = provider.fetch({
            "base_url": "http://sub2api.test",
            "groups": [
                {"name": "a", "api_keys": ["shared"]},
                {"name": "b", "api_keys": ["shared"]},
            ],
        })
        assert not result.ok
        assert "多个分组" in result.error

    def test_groups_named_keys_flow_into_breakdown_and_errors(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            auth = req.headers["Authorization"]
            if auth == "Bearer key-bad":
                return httpx.Response(401)
            return httpx.Response(200, json={"usage": {"today": {"actual_cost": "1.25"}}})

        provider = Sub2ApiProvider(client=_mock_client(handler))
        result = provider.fetch({
            "base_url": "http://sub2api.test",
            "groups": [{
                "name": "team-a",
                "api_keys": [
                    {"name": "主 Key", "value": "key-good"},
                    {"name": "备份 Key", "value": "key-bad"},
                ],
            }],
        })
        assert result.ok
        breakdown = result.entries[0].key_breakdown
        assert breakdown is not None
        assert breakdown[0]["name"] == "主 Key"
        assert breakdown[0]["ok"] is True
        assert breakdown[1]["name"] == "备份 Key"
        assert breakdown[1]["ok"] is False
        assert "备份 Key" in breakdown[1]["error"]
        # 旧别名形式 key_names 同样生效
        result = provider.fetch({
            "base_url": "http://sub2api.test",
            "groups": [{
                "name": "team-b",
                "api_keys": ["key-good"],
                "key_names": ["团队 B"],
            }],
        })
        breakdown = result.entries[0].key_breakdown
        assert breakdown[0]["name"] == "团队 B"
        # 同时配置时,条目内 name 优先于 key_names 别名
        result = provider.fetch({
            "base_url": "http://sub2api.test",
            "groups": [{
                "name": "team-c",
                "api_keys": [{"name": "条目名", "value": "key-good"}],
                "key_names": ["别名"],
            }],
        })
        breakdown = result.entries[0].key_breakdown
        assert breakdown[0]["name"] == "条目名"

    def test_groups_key_breakdown_records_each_key(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            auth = req.headers["Authorization"]
            if auth == "Bearer key-b":
                return httpx.Response(401)
            cost = "1.25" if auth == "Bearer key-a" else "0.75"
            return httpx.Response(200, json={"usage": {"today": {"actual_cost": cost}}})

        provider = Sub2ApiProvider(client=_mock_client(handler))
        result = provider.fetch({
            "base_url": "http://sub2api.test",
            "groups": [{
                "name": "team-a", "daily_limit": 10,
                "api_keys": ["key-a", "key-b", "key-c"],
            }],
        })
        assert result.ok
        breakdown = result.entries[0].key_breakdown
        assert breakdown is not None
        by_number = {item["number"]: item for item in breakdown}
        assert by_number[1] == {"number": 1, "name": None, "used": 1.25, "ok": True, "error": None}
        assert by_number[2]["ok"] is False
        assert by_number[2]["used"] is None
        assert by_number[2]["name"] is None
        assert "401" in by_number[2]["error"]
        assert by_number[3] == {"number": 3, "name": None, "used": 0.75, "ok": True, "error": None}

    def test_single_key_entry_has_one_item_breakdown(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"usage": {"today": {"actual_cost": "1.94"}}})

        provider = Sub2ApiProvider(client=_mock_client(handler))
        result = provider.fetch({"base_url": "http://sub2api.test", "api_key": "solo"})
        assert result.ok
        breakdown = result.entries[0].key_breakdown
        assert breakdown == [{"number": 1, "name": None, "used": 1.94, "ok": True, "error": None}]

    def test_use_groups_true_ignores_single_key(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            assert req.headers["Authorization"] == "Bearer group-key"
            return httpx.Response(200, json={"usage": {"today": {"actual_cost": "1.25"}}})

        provider = Sub2ApiProvider(client=_mock_client(handler))
        # api_key 已配置但被忽略:显式分组模式只走 groups
        result = provider.fetch({
            "base_url": "http://sub2api.test",
            "api_key": "solo-key",
            "use_groups": True,
            "groups": [{"name": "team", "api_keys": ["group-key"]}],
        })
        assert result.ok
        assert [(e.label, e.plan) for e in result.entries] == [("每日", "team")]

    def test_use_groups_true_without_groups_is_error(self) -> None:
        provider = Sub2ApiProvider(client=_mock_client(lambda req: httpx.Response(200, json={})))
        result = provider.fetch({
            "base_url": "http://sub2api.test", "api_key": "solo",
            "use_groups": True,
        })
        assert not result.ok
        assert "分组" in result.error

    def test_use_groups_false_ignores_stored_groups(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            assert req.headers["Authorization"] == "Bearer solo-key"
            return httpx.Response(200, json={"usage": {"today": {"actual_cost": "1.94"}}})

        provider = Sub2ApiProvider(client=_mock_client(handler))
        # 磁盘上还留着分组,但显式单 Key 模式忽略它们
        result = provider.fetch({
            "base_url": "http://sub2api.test",
            "api_key": "solo-key",
            "use_groups": False,
            "groups": [{"name": "team", "api_keys": ["group-key"]}],
        })
        assert result.ok
        assert result.entries[0].label == "每日"
        assert result.entries[0].used == 1.94


def _gateway_subscription_payload(daily: object = "1.5", weekly: object = "19.5",
                                  monthly: object = "19.5") -> dict:
    """面板当前返回形态:subscription 带日/周/月用量与限额 + 到期时间。"""
    return {
        "subscription": {
            "daily_usage_usd": daily, "daily_limit_usd": 200,
            "weekly_usage_usd": weekly, "weekly_limit_usd": 1000,
            "monthly_usage_usd": monthly, "monthly_limit_usd": 4000,
            "expires_at": "2027-10-10T03:23:54.367593-07:00",
        }
    }


class TestGatewaySubscriptionWindows:
    def test_group_yields_three_window_rows(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=_gateway_subscription_payload())

        provider = Sub2ApiProvider(client=_mock_client(handler))
        result = provider.fetch({
            "base_url": "http://sub2api.test",
            "groups": [{"name": "测试组A", "api_keys": ["k1"]}],
        })
        assert result.ok
        assert [(e.label, e.plan, e.used, e.limit) for e in result.entries] == [
            ("每日", "测试组A", 1.5, 200.0),
            ("每周", "测试组A", 19.5, 1000.0),
            ("每月", "测试组A", 19.5, 4000.0),
        ]
        # 到期时间只挂在最长的窗口行;各 Key 明细只挂在每日行
        assert [e.reset_at for e in result.entries] == [
            None, None, "2027-10-10T03:23:54.367593-07:00",
        ]
        # 该时间是套餐到期:标记 reset_kind,过期后显示「已到期」而非「已重置」
        assert [e.reset_kind for e in result.entries] == [None, None, "expires"]
        assert [bool(e.key_breakdown) for e in result.entries] == [True, False, False]

    def test_config_daily_limit_overrides_only_daily_window(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=_gateway_subscription_payload())

        provider = Sub2ApiProvider(client=_mock_client(handler))
        result = provider.fetch({
            "base_url": "http://sub2api.test",
            "groups": [{"name": "组A", "daily_limit": 50, "api_keys": ["k1"]}],
        })
        assert [e.limit for e in result.entries] == [50.0, 1000.0, 4000.0]

    def test_multi_key_group_sums_windows_across_keys(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            daily = "1.5" if req.headers["Authorization"] == "Bearer k1" else "0.5"
            return httpx.Response(200, json=_gateway_subscription_payload(daily=daily))

        provider = Sub2ApiProvider(client=_mock_client(handler))
        result = provider.fetch({
            "base_url": "http://sub2api.test",
            "groups": [{"name": "组A", "api_keys": ["k1", "k2"]}],
        })
        assert (result.entries[0].label, result.entries[0].used) == ("每日", 2.0)
        assert [e.limit for e in result.entries] == [400.0, 2000.0, 8000.0]

    def test_failed_key_shrinks_limits_like_usage(self) -> None:
        """失败 key 不参与限额合计(与用量同口径);提示说明这是部分结果。"""
        def handler(req: httpx.Request) -> httpx.Response:
            if req.headers["Authorization"] == "Bearer bad":
                return httpx.Response(401)
            return httpx.Response(200, json=_gateway_subscription_payload())

        provider = Sub2ApiProvider(client=_mock_client(handler))
        result = provider.fetch({
            "base_url": "http://sub2api.test",
            "groups": [{"name": "组A", "api_keys": ["good", "bad"]}],
        })
        assert result.ok
        assert (result.entries[0].used, result.entries[0].limit) == (1.5, 200.0)
        assert result.warning is not None and "401" in result.warning

    def test_single_key_mode_windows_have_no_plan(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=_gateway_subscription_payload())

        provider = Sub2ApiProvider(client=_mock_client(handler))
        result = provider.fetch({
            "base_url": "http://sub2api.test", "api_key": "solo",
        })
        assert [(e.label, e.plan) for e in result.entries] == [
            ("每日", None), ("每周", None), ("每月", None),
        ]


# ---------------------------------------------------------------------------
# Registry / dispatch
# ---------------------------------------------------------------------------

class TestRegistry:
    def test_all_providers_registered(self) -> None:
        assert set(PROVIDERS.keys()) == {
            "kimi", "volcengine-coding", "volcengine-agent", "ollama",
            "opencode-go", "clinepass", "commandcode", "opendesign", "devpass", "sub2api",
        }

    def test_env_prefix_resolution(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TEST_KEY_VAR", "secret123")
        assert _resolve_env_value("env:TEST_KEY_VAR") == "secret123"
        assert _resolve_env_value("sk-literal") == "sk-literal"
        assert _resolve_env_value(None) is None
        assert _resolve_env_value("env:NONEXISTENT_VAR") is None

    def test_fetch_all_error_isolation(self) -> None:
        """A provider missing credentials should not break the batch."""
        # kimi without api_key → returns error, not crash
        cfg = {
            "platforms": {
                "kimi": {"enabled": True},  # no api_key → "未配置"
            }
        }
        results = fetch_all(cfg)
        assert len(results) == 1
        assert not results[0].ok  # error expected, not crash

    def test_fetch_all_crash_isolated_as_internal_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """fetch 抛异常 → 捕获为脱敏的「内部错误」,不向用户泄露异常串。"""

        class _BoomProvider:
            name = "kimi"
            display_name = "Kimi Code"
            is_manual = False

            def fetch(self, config):
                raise RuntimeError("boom secret detail")

        monkeypatch.setitem(PROVIDERS, "kimi", _BoomProvider())
        results = fetch_all({"platforms": {"kimi": {"enabled": True}}})
        assert len(results) == 1
        assert results[0].error == "内部错误"

    def test_fetch_all_disabled_platforms_skipped(self) -> None:
        cfg = {
            "platforms": {
                "kimi": {"enabled": False, "api_key": "env:KIMI_API_KEY"},
                "ollama": {"enabled": True, "api_key": "env:OLLAMA_API_KEY"},
            }
        }
        results = fetch_all(cfg)
        platforms = [r.platform for r in results]
        assert "ollama" in platforms
        assert "kimi" not in platforms

    def test_fetch_all_empty_config(self) -> None:
        assert fetch_all({}) == []

    def test_fetch_all_respects_platform_order(self) -> None:
        cfg = {
            "platforms": {
                "kimi": {"enabled": True},
                "ollama": {"enabled": True},
                "opencode-go": {"enabled": True},
            },
            "platform_order": ["opencode-go", "ollama", "kimi"],
        }
        assert [r.platform for r in fetch_all(cfg)] == ["opencode-go", "ollama", "kimi"]

    def test_fetch_all_platform_order_partial(self) -> None:
        """platform_order 只列部分 key:列出的排最前,其余保持注册表顺序。"""
        cfg = {
            "platforms": {
                "kimi": {"enabled": True},
                "ollama": {"enabled": True},
                "opencode-go": {"enabled": True},
            },
            "platform_order": ["ollama"],
        }
        assert [r.platform for r in fetch_all(cfg)] == ["ollama", "kimi", "opencode-go"]

    def test_fetch_all_platform_order_unknown_ignored(self) -> None:
        cfg = {
            "platforms": {
                "kimi": {"enabled": True},
                "ollama": {"enabled": True},
                "opencode-go": {"enabled": True},
            },
            "platform_order": ["ghost", "ollama"],
        }
        assert [r.platform for r in fetch_all(cfg)] == ["ollama", "kimi", "opencode-go"]

    def test_fetch_all_worker_cap(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """弹性线程池:20 个任务并发数封顶 16,平台合并与 plan 顺序保持稳定。"""
        from concurrent.futures import ThreadPoolExecutor

        seen: list[int] = []

        class _RecordingPool:
            def __init__(self, max_workers=None) -> None:
                seen.append(max_workers)
                self._pool = ThreadPoolExecutor(max_workers=max_workers)

            def __enter__(self):
                return self._pool.__enter__()

            def __exit__(self, *args):
                return self._pool.__exit__(*args)

        class _FakeProvider:
            name = "kimi"
            display_name = "Kimi Code"
            is_manual = False

            def fetch(self, config):
                return PlatformResult(
                    "kimi", "Kimi Code",
                    entries=[UsageEntry("kimi", "5小时", 1, 2, 1, 50.0,
                                        "2099-01-01T00:00:00Z", "%", False)],
                )

        monkeypatch.setattr(
            "llm_usage.providers.ThreadPoolExecutor", _RecordingPool
        )
        monkeypatch.setitem(PROVIDERS, "kimi", _FakeProvider())
        creds = [{"name": f"套餐{i}", "api_key": f"sk-{i}"} for i in range(20)]
        cfg = {"platforms": {"kimi": {"enabled": True, "credentials": creds}}}
        results = fetch_all(cfg)
        assert len(seen) == 1
        assert 0 < seen[0] <= 16
        assert [r.platform for r in results] == ["kimi"]
        # plan 标注顺序 = 提交顺序
        assert [e.plan for e in results[0].entries] == [f"套餐{i}" for i in range(20)]


class TestRegistryCredentialFanout:
    """credentials 数组 → 每凭证独立 fetch,合并为一个 PlatformResult 并标注 plan。"""

    @pytest.mark.parametrize("use_slots", [False, True])
    def test_opendesign_control_key_env_resolution(
        self, monkeypatch: pytest.MonkeyPatch, use_slots: bool,
    ) -> None:
        seen: list[str | None] = []

        class _ControlProvider:
            name = "opendesign"
            display_name = "OpenDesign"
            is_manual = False

            def fetch(self, config):
                seen.append(config.get("control_key"))
                return PlatformResult(config["_platform_key"], "OpenDesign")

        monkeypatch.setenv("OPENDESIGN_CONTROL_KEY", "vela_ctrl_test")
        monkeypatch.setitem(PROVIDERS, "opendesign", _ControlProvider())
        section: dict[str, Any] = {"control_key": "env:OPENDESIGN_CONTROL_KEY"}
        if use_slots:
            section = {"credentials": [section]}
        result = fetch_all({"platforms": {"opendesign#2": section}})
        assert seen == ["vela_ctrl_test"]
        assert [r.platform for r in result] == ["opendesign#2"]

    def _kimi_with_handler(self, handler) -> KimiProvider:
        return KimiProvider(client=_mock_client(handler))

    def test_fetch_all_credentials_fanout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """两凭证各自 fetch(不同 Authorization),entries 按凭证标注 plan。"""
        seen_auth: list[str] = []

        def handler(req: httpx.Request) -> httpx.Response:
            seen_auth.append(req.headers["Authorization"])
            return httpx.Response(200, json=_kimi_payload_5h_and_week())

        monkeypatch.setattr(
            "llm_usage.providers.PROVIDERS",
            {"kimi": self._kimi_with_handler(handler)},
        )
        cfg = {
            "platforms": {
                "kimi": {
                    "enabled": True,
                    "credentials": [
                        {"name": "套餐A", "api_key": "key-a"},
                        {"name": "套餐B", "api_key": "key-b"},
                    ],
                }
            }
        }
        results = fetch_all(cfg)
        assert len(results) == 1
        res = results[0]
        assert res.ok
        assert sorted(seen_auth) == ["Bearer key-a", "Bearer key-b"]
        assert len(res.entries) == 4  # 每凭证 2 条
        assert {e.plan for e in res.entries} == {"套餐A", "套餐B"}
        # 合并顺序 = 凭证配置顺序
        assert [e.plan for e in res.entries] == ["套餐A", "套餐A", "套餐B", "套餐B"]

    def test_fetch_all_credentials_partial_failure(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """部分凭证失败 → result 仍 OK,失败以 warning 呈现,plan 只标成功方。"""
        def handler(req: httpx.Request) -> httpx.Response:
            if req.headers["Authorization"] == "Bearer key-b":
                return httpx.Response(401)
            return httpx.Response(200, json=_kimi_payload_5h_and_week())

        monkeypatch.setattr(
            "llm_usage.providers.PROVIDERS",
            {"kimi": self._kimi_with_handler(handler)},
        )
        cfg = {
            "platforms": {
                "kimi": {
                    "enabled": True,
                    "credentials": [
                        {"name": "套餐A", "api_key": "key-a"},
                        {"name": "套餐B", "api_key": "key-b"},
                    ],
                }
            }
        }
        results = fetch_all(cfg)
        assert len(results) == 1
        res = results[0]
        assert res.ok
        assert res.warning is not None
        assert "套餐B" in res.warning
        assert len(res.entries) == 2
        assert {e.plan for e in res.entries} == {"套餐A"}

    def test_fetch_all_credentials_all_failed(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """全部失败 → error 汇总各凭证的失败原因。"""
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(401)

        monkeypatch.setattr(
            "llm_usage.providers.PROVIDERS",
            {"kimi": self._kimi_with_handler(handler)},
        )
        cfg = {
            "platforms": {
                "kimi": {
                    "enabled": True,
                    "credentials": [
                        {"name": "套餐A", "api_key": "key-a"},
                        {"name": "套餐B", "api_key": "key-b"},
                    ],
                }
            }
        }
        results = fetch_all(cfg)
        assert len(results) == 1
        res = results[0]
        assert not res.ok
        assert "套餐A" in res.error and "套餐B" in res.error

    def test_fetch_all_single_slot_behaves_like_legacy(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """单一凭证槽(无论有无 name)等价旧顶层形态:不标套餐、无分区头。"""
        seen_auth: list[str] = []

        def handler(req: httpx.Request) -> httpx.Response:
            seen_auth.append(req.headers["Authorization"])
            return httpx.Response(200, json=_kimi_payload_5h_and_week())

        monkeypatch.setattr(
            "llm_usage.providers.PROVIDERS",
            {"kimi": self._kimi_with_handler(handler)},
        )
        # Web 凭证槽保存的单槽会显式写上默认名 套餐1
        for creds in ([{"api_key": "key-a"}],
                      [{"name": "套餐1", "api_key": "key-a"}]):
            cfg = {"platforms": {"kimi": {"enabled": True, "credentials": creds}}}
            results = fetch_all(cfg)
            assert len(results) == 1
            res = results[0]
            assert res.ok
            assert len(res.entries) == 2
            assert all(e.plan is None for e in res.entries)
        assert seen_auth == ["Bearer key-a", "Bearer key-a"]

    def test_fetch_all_keeps_provider_set_plan_without_expansion(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """未做凭证展开的 provider 自带 plan(gateway 分组)不被覆盖成 None。"""
        class _PlanProvider:
            name = "sub2api"
            display_name = "Sub2API"
            is_manual = False

            def fetch(self, config: dict) -> PlatformResult:
                return PlatformResult(
                    config.get("_platform_key", self.name),
                    self.display_name,
                    entries=[
                        UsageEntry("sub2api", "每日", 1.0, 200.0, 199.0, 0.5,
                                   None, "$", False, "测试组A"),
                    ],
                )

        monkeypatch.setitem(PROVIDERS, "sub2api", _PlanProvider())
        results = fetch_all({"platforms": {"sub2api": {"enabled": True}}})
        assert [e.plan for e in results[0].entries] == ["测试组A"]

    def test_fetch_all_credentials_empty_list_uses_legacy_path(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """空 credentials 列表 → 顶层单凭证路径,plan 为 None。"""
        def handler(req: httpx.Request) -> httpx.Response:
            assert req.headers["Authorization"] == "Bearer top-key"
            return httpx.Response(200, json=_kimi_payload_5h_and_week())

        monkeypatch.setattr(
            "llm_usage.providers.PROVIDERS",
            {"kimi": self._kimi_with_handler(handler)},
        )
        cfg = {
            "platforms": {
                "kimi": {"enabled": True, "api_key": "top-key", "credentials": []},
            }
        }
        results = fetch_all(cfg)
        assert len(results) == 1
        res = results[0]
        assert res.ok
        assert len(res.entries) == 2
        assert all(e.plan is None for e in res.entries)

# ---------------------------------------------------------------------------
# 同类型供应商实例(实例键 <base>#N)
# ---------------------------------------------------------------------------

class TestInstanceKeys:
    def test_split_instance_key(self) -> None:
        assert split_instance_key("kimi#2") == ("kimi", 2)
        assert split_instance_key("kimi") == ("kimi", None)
        assert split_instance_key("kimi#10") == ("kimi", 10)
        # 非法后缀 / 空 base → 整体视为普通键
        assert split_instance_key("kimi#x") == ("kimi#x", None)
        assert split_instance_key("#5") == ("#5", None)
        # 多个 #:取最后一个分隔
        assert split_instance_key("a#2#3") == ("a#2", 3)

    def test_resolve_provider_key(self) -> None:
        assert resolve_provider_key("kimi") == "kimi"
        assert resolve_provider_key("kimi#2") == "kimi"
        assert resolve_provider_key("sub2api#3") == "sub2api"
        assert resolve_provider_key("foo") is None
        assert resolve_provider_key("foo#9") is None

    def test_next_instance_key_first_is_two(self) -> None:
        assert next_instance_key({}, "kimi") == "kimi#2"
        assert next_instance_key({"kimi": {}}, "kimi") == "kimi#2"

    def test_next_instance_key_monotonic_no_reuse(self) -> None:
        """从最大 N 递增,不复用空洞(删除后快照历史语义不混淆)。"""
        assert next_instance_key({"kimi": {}, "kimi#2": {}}, "kimi") == "kimi#3"
        assert next_instance_key({"kimi": {}, "kimi#9": {}}, "kimi") == "kimi#10"
        assert next_instance_key({"kimi": {}, "kimi#4": {}}, "kimi") == "kimi#5"

    def test_next_instance_key_scoped_to_base(self) -> None:
        assert next_instance_key({"kimi": {}, "kimi#9": {}}, "ollama") == "ollama#2"


class _StubProvider:
    """恒返回空成功结果的桩 provider;platform 键由 fetch_all 按配置键规范化。"""

    name = "stub"
    display_name = "Stub"
    is_manual = False

    def fetch(self, cfg: dict) -> PlatformResult:
        # 与真实 provider 一致:display_name 取自 _prepare_config 注入的配置
        return PlatformResult(
            "stub", cfg.get("display_name", "Stub"), entries=[]
        )


class TestFetchAllInstances:
    def test_instance_keys_yield_separate_results(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setitem(PROVIDERS, "kimi", _StubProvider())
        cfg = {
            "platforms": {
                "kimi": {"enabled": True},
                "kimi#2": {"enabled": True},
            }
        }
        results = fetch_all(cfg)
        assert [(r.platform, r.display_name) for r in results] == [
            ("kimi", "Kimi Code"),
            ("kimi#2", "Kimi Code"),  # display_name 回退到基础类型的默认名
        ]

    def test_instance_custom_display_name_respected(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setitem(PROVIDERS, "kimi", _StubProvider())
        cfg = {"platforms": {"kimi#2": {"enabled": True, "display_name": "工作号"}}}
        results = fetch_all(cfg)
        assert len(results) == 1
        assert results[0].platform == "kimi#2"
        assert results[0].display_name == "工作号"

    def test_unknown_base_and_disabled_instances_skipped(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setitem(PROVIDERS, "ollama", _StubProvider())
        cfg = {
            "platforms": {
                "foo#9": {"enabled": True},     # 未知基础类型 → 跳过
                "kimi#2": {"enabled": False},   # 禁用的实例 → 跳过
                "ollama": {"enabled": True},
            }
        }
        results = fetch_all(cfg)
        assert [r.platform for r in results] == ["ollama"]

    def test_instance_sorts_right_after_base(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setitem(PROVIDERS, "kimi", _StubProvider())
        monkeypatch.setitem(PROVIDERS, "opencode-go", _StubProvider())
        # 配置顺序故意打乱:kimi#2 在最前、kimi 在后
        cfg = {
            "platforms": {
                "kimi#2": {"enabled": True},
                "opencode-go": {"enabled": True},
                "kimi": {"enabled": True},
            }
        }
        assert [r.platform for r in fetch_all(cfg)] == [
            "kimi", "kimi#2", "opencode-go",
        ]

    def test_next_instance_key_uses_persisted_high_water(self) -> None:
        """删除最高实例后计数器仍在:不复用编号。"""
        assert next_instance_key({}, "kimi", {"kimi": 3}) == "kimi#4"
        # 现存键只会进一步抬高,不会低于计数器
        assert next_instance_key({"kimi#2": {}}, "kimi", {"kimi": 5}) == "kimi#6"
        assert next_instance_key({}, "ollama", {}) == "ollama#2"


# ---------------------------------------------------------------------------
# 自动重试(max_retries,仅瞬时故障)
# ---------------------------------------------------------------------------

class _FlakyProvider:
    """前 ``failures`` 次返回指定错误,之后返回成功用量。"""

    name = "stub"
    display_name = "Stub"
    is_manual = False

    def __init__(self, failures: int, error: str) -> None:
        self.remaining = failures
        self.error = error
        self.calls = 0

    def fetch(self, cfg: dict) -> PlatformResult:
        self.calls += 1
        if self.remaining > 0:
            self.remaining -= 1
            return PlatformResult(
                cfg.get("_platform_key", "stub"),
                cfg.get("display_name", "Stub"),
                error=self.error,
            )
        return PlatformResult(
            cfg.get("_platform_key", "stub"),
            cfg.get("display_name", "Stub"),
            entries=[UsageEntry("stub", "5小时", 1, 2, 1, 50.0,
                                "2099-01-01T00:00:00Z", "%", False)],
        )


def _fetch_with(monkeypatch: pytest.MonkeyPatch, provider: Any,
                platform: str = "kimi", **config: Any) -> list[PlatformResult]:
    monkeypatch.setitem(PROVIDERS, platform, provider)
    cfg: dict[str, Any] = {"platforms": {platform: {"enabled": True}}}
    cfg.update(config)
    return fetch_all(cfg)


class TestFetchAllRetry:
    def test_transient_failure_retries_until_success(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """网络错误 → 自动重试(默认 3 次预算内第 2 次成功)。"""
        provider = _FlakyProvider(failures=1, error="网络错误")
        results = _fetch_with(monkeypatch, provider)
        assert provider.calls == 2
        assert results[0].ok
        assert len(results[0].entries) == 1
        assert results[0].warning is None

    def test_default_budget_means_three_extra_retries(
        self, monkeypatch: pytest.MonkeyPatch, _no_retry_sleep: list[float],
    ) -> None:
        """max_retries=3 = 额外 3 次重试 → 最多 4 次请求、恰好 3 次退避等待。"""
        provider = _FlakyProvider(failures=99, error="网络错误")
        results = _fetch_with(monkeypatch, provider)
        assert provider.calls == 1 + 3 == 4
        assert len(_no_retry_sleep) == 3
        assert not results[0].ok
        assert results[0].error == "网络错误"  # 最后一次的错误原样保留

    def test_warning_only_partial_result_is_not_retried(
        self, monkeypatch: pytest.MonkeyPatch, _no_retry_sleep: list[float],
    ) -> None:
        """带 warning 的部分成功(error is None)→ 不重试、不 sleep。

        注:fetch_all 合并阶段不转发 provider 级 warning(既有行为,与本次重试
        功能无关),因此这里只钉重试契约:成功结果一律不重试。
        """

        class _PartialProvider:
            name = "sub2api"
            display_name = "Sub2API"
            is_manual = False

            def __init__(self) -> None:
                self.calls = 0

            def fetch(self, cfg: dict) -> PlatformResult:
                self.calls += 1
                return PlatformResult(
                    cfg.get("_platform_key", "sub2api"),
                    cfg.get("display_name", "Sub2API"),
                    entries=[UsageEntry("sub2api", "组1", 1.0, 10.0, 9.0,
                                        10.0, None, "$", False)],
                    warning="组1 key#2：网络错误",
                )

        provider = _PartialProvider()
        monkeypatch.setitem(PROVIDERS, "sub2api", provider)
        cfg = {"platforms": {"sub2api": {"enabled": True}}}
        results = fetch_all(cfg)
        assert provider.calls == 1
        assert results[0].ok
        assert len(results[0].entries) == 1
        assert _no_retry_sleep == []

    def test_retry_budget_configurable(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        provider = _FlakyProvider(failures=99, error="内部错误")
        results = _fetch_with(monkeypatch, provider, max_retries=1)
        assert provider.calls == 2
        assert not results[0].ok

    def test_zero_retries_disables_retry(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        provider = _FlakyProvider(failures=99, error="网络错误")
        _fetch_with(monkeypatch, provider, max_retries=0)
        assert provider.calls == 1

    def test_invalid_max_retries_falls_back_to_default(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        for bad in ("3", True, -1, 2.5, None):
            provider = _FlakyProvider(failures=99, error="网络错误")
            _fetch_with(monkeypatch, provider, max_retries=bad)
            assert provider.calls == 4, f"max_retries={bad!r}"

    def test_oversized_max_retries_clamped(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        provider = _FlakyProvider(failures=99, error="网络错误")
        _fetch_with(monkeypatch, provider, max_retries=999)
        assert provider.calls == 11  # 1 + MAX_RETRIES_CAP(10)

    def test_permanent_failures_are_not_retried(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """未配置/认证失败/404/配置错误/无订阅 → 只尝试一次。"""
        for error in (
            "未配置",
            "未配置（需要 AK/SK）",
            "未配置 API key",
            "未配置 base_url",
            "认证失败(401)",
            "认证失败(401)：请检查 API key",
            "端点未找到(404)：请检查 base_url 配置是否正确。",
            "配置错误：usage_path 必须以 / 开头",
            "HTTP 403",
            "无订阅或未找到用量数据",
            "请求失败(HTTP 404)",
        ):
            provider = _FlakyProvider(failures=99, error=error)
            results = _fetch_with(monkeypatch, provider)
            assert provider.calls == 1, f"should not retry: {error}"
            assert not results[0].ok

    def test_http_statuses_decide_retry_for_5xx_and_429(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """HTTP 500/503/408/429 重试;其余 4xx 不重试。"""
        for error, expected in (
            ("请求失败(HTTP 500)", 4),
            ("请求失败(HTTP 503)", 4),
            ("HTTP 500", 4),
            ("请求失败(HTTP 429)", 4),
            ("请求失败(HTTP 408)", 4),
            ("请求失败(HTTP 400)", 1),
            ("HTTP 403", 1),
            ("认证失败(401)", 1),
        ):
            provider = _FlakyProvider(failures=99, error=error)
            _fetch_with(monkeypatch, provider)
            assert provider.calls == expected, f"{error} → {provider.calls}"

    def test_parse_failures_retry(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """响应解析失败(瞬时)重试。"""
        for error in ("响应中未找到用量数据", "响应不是有效 JSON"):
            provider = _FlakyProvider(failures=99, error=error)
            _fetch_with(monkeypatch, provider)
            assert provider.calls == 4, error

    def test_crash_is_retried_then_sanitized(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """provider 抛异常 → 「内部错误」且重试;最终错误文案不泄露异常串。"""

        class _BoomProvider:
            name = "kimi"
            display_name = "Kimi Code"
            is_manual = False

            def __init__(self) -> None:
                self.calls = 0

            def fetch(self, config: dict) -> PlatformResult:
                self.calls += 1
                raise RuntimeError("boom secret detail")

        provider = _BoomProvider()
        results = _fetch_with(monkeypatch, provider)
        assert provider.calls == 4
        assert results[0].error == "内部错误"

    def test_backoff_is_exponential_and_capped(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """退避 0.5s→1s→2s,上限 5s。"""
        from llm_usage.providers import _retry_backoff

        assert [_retry_backoff(i) for i in range(5)] == [0.5, 1.0, 2.0, 4.0, 5.0]

    def test_retry_sleeps_between_attempts(
        self, monkeypatch: pytest.MonkeyPatch, _no_retry_sleep: list[float],
    ) -> None:
        provider = _FlakyProvider(failures=99, error="网络错误")
        _fetch_with(monkeypatch, provider)
        assert _no_retry_sleep == [0.5, 1.0, 2.0]

    def test_retry_stops_at_time_budget(
        self, monkeypatch: pytest.MonkeyPatch, _no_retry_sleep: list[float],
    ) -> None:
        """每次失败耗时 9s:第 3 次重试会超出 20s 总时长,只发 3 次请求。"""
        from llm_usage.providers import RETRY_TIME_BUDGET

        elapsed = [0.0]
        provider = _FlakyProvider(failures=99, error="网络错误")
        original = provider.fetch

        def slow_fetch(cfg: dict) -> PlatformResult:
            elapsed[0] += 9.0
            return original(cfg)

        provider.fetch = slow_fetch  # type: ignore[method-assign]
        monkeypatch.setattr(
            "llm_usage.providers._clock", lambda: elapsed[0] + sum(_no_retry_sleep)
        )
        results = _fetch_with(monkeypatch, provider)
        assert RETRY_TIME_BUDGET == 20.0
        assert provider.calls == 3
        assert _no_retry_sleep == [0.5, 1.0]
        assert results[0].error == "网络错误"

    def test_shared_http_timeout_caps_connect_wait(self) -> None:
        from llm_usage.providers import base, kimi, ollama, sub2api

        assert base.HTTP_TIMEOUT.connect == 5.0
        assert base.HTTP_TIMEOUT.read == 10.0
        assert kimi.TIMEOUT is ollama.TIMEOUT is sub2api.TIMEOUT is base.HTTP_TIMEOUT

    def test_retry_is_per_credential_task(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """多凭证:失败凭证独立重试,成功凭证不受影响(各 1 次)。"""

        class _OneBadCredential:
            name = "kimi"
            display_name = "Kimi Code"
            is_manual = False

            def __init__(self) -> None:
                self.calls: list[str] = []

            def fetch(self, cfg: dict) -> PlatformResult:
                key = cfg.get("api_key")
                self.calls.append(key)
                if key == "bad":
                    return PlatformResult(
                        "kimi", "Kimi Code", error="网络错误"
                    )
                return PlatformResult(
                    "kimi", "Kimi Code",
                    entries=[UsageEntry("kimi", "5小时", 1, 2, 1, 50.0,
                                        "2099-01-01T00:00:00Z", "%", False)],
                )

        provider = _OneBadCredential()
        monkeypatch.setitem(PROVIDERS, "kimi", provider)
        cfg = {
            "platforms": {
                "kimi": {
                    "enabled": True,
                    "credentials": [
                        {"name": "套餐A", "api_key": "good"},
                        {"name": "套餐B", "api_key": "bad"},
                    ],
                }
            }
        }
        results = fetch_all(cfg)
        assert provider.calls.count("bad") == 4
        assert provider.calls.count("good") == 1
        assert results[0].ok
        assert "套餐B" in (results[0].warning or "")

    def test_successful_fetch_does_not_sleep(
        self, monkeypatch: pytest.MonkeyPatch, _no_retry_sleep: list[float],
    ) -> None:
        provider = _FlakyProvider(failures=0, error="网络错误")
        results = _fetch_with(monkeypatch, provider)
        assert provider.calls == 1
        assert results[0].ok
        assert _no_retry_sleep == []

    def test_resolve_max_retries_defaults_and_bounds(self) -> None:
        from llm_usage.providers import (
            DEFAULT_MAX_RETRIES,
            MAX_RETRIES_CAP,
            resolve_max_retries,
        )

        assert resolve_max_retries({}) == DEFAULT_MAX_RETRIES == 3
        assert resolve_max_retries({"max_retries": 0}) == 0
        assert resolve_max_retries({"max_retries": 7}) == 7
        assert resolve_max_retries({"max_retries": MAX_RETRIES_CAP + 5}) == MAX_RETRIES_CAP
        assert resolve_max_retries({"max_retries": "5"}) == 3
        assert resolve_max_retries({"max_retries": True}) == 3

    def test_is_retryable_matrix(self) -> None:
        from llm_usage.providers import is_retryable

        assert is_retryable("网络错误")
        assert is_retryable("内部错误")
        assert is_retryable("请求失败(HTTP 502)")
        assert is_retryable("HTTP 500")
        assert is_retryable("请求失败(HTTP 429)")
        assert is_retryable("响应中未找到用量数据")
        assert is_retryable("InternalError")
        assert not is_retryable(None)
        assert not is_retryable("")
        assert not is_retryable("未配置")
        assert not is_retryable("认证失败(401)")
        assert not is_retryable("端点未找到(404)：请检查 base_url 配置是否正确。")
        assert not is_retryable("配置错误：a 与 b 重复")
        assert not is_retryable("无订阅或未找到用量数据")
        assert not is_retryable("HTTP 403")
