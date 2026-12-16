"""Provider registry + concurrent dispatch with error isolation.

A single platform failure never breaks the others: each provider's ``fetch``
is run in a thread and any exception is caught into ``PlatformResult.error``.
Transient failures (network/timeout, HTTP 408/429/5xx, parse failures, internal
errors) are retried with exponential backoff; permanent failures (auth,
unconfigured, 404, config errors, no subscription) are not — see ``fetch_all``.
"""

from __future__ import annotations

import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from time import monotonic as _clock
from time import sleep as _sleep
from typing import Any

from llm_usage.config import get_platform_order
from llm_usage.config_schema import to_runtime_config
from llm_usage.models import PlatformResult, UsageEntry
from llm_usage.platform_keys import canonical_platform_key, normalize_platform_config
from llm_usage.providers.base import Provider
from llm_usage.providers.clinepass import ClinePassProvider
from llm_usage.providers.commandcode import CommandCodeProvider
from llm_usage.providers.devpass import DevPassProvider
from llm_usage.providers.kimi import KimiProvider
from llm_usage.providers.ollama import OllamaProvider
from llm_usage.providers.opencode_go import OpenCodeGoProvider
from llm_usage.providers.opendesign import OpenDesignProvider
from llm_usage.providers.sub2api import Sub2ApiProvider
from llm_usage.providers.volcengine import VolcengineProvider

logger = logging.getLogger(__name__)

# 自动重试:仅瞬时故障(网络/超时、HTTP 408/429/5xx、解析失败、内部异常)。
# 次数由 config.toml 顶层 max_retries 配置(默认 3,0 = 关闭)。
# 语义 = 首次失败后的**额外**尝试次数:3 → 最多 4 次请求、3 次退避等待。
# 每个任务从首次请求起最多重试 RETRY_TIME_BUDGET 秒:退避结束会超出预算时不再重试。
DEFAULT_MAX_RETRIES = 3
MAX_RETRIES_CAP = 10
RETRY_BACKOFF_BASE = 0.5
RETRY_BACKOFF_CAP = 5.0
RETRY_TIME_BUDGET = 20.0

# 瞬时错误文案标记:provider 层的中文脱敏文案,以及火山 OpenAPI 的瞬时错误码
# (provider 直接回显 ResponseMetadata.Error.Code)。
_RETRYABLE_MARKERS = (
    "网络错误",
    "内部错误",
    "响应中未找到用量数据",
    "响应不是有效 JSON",
    "InternalError",
    "ServiceUnavailable",
    "Throttling",
)

# HTTP 状态码出现在文案里时(如「请求失败(HTTP 503)」「HTTP 500」)单独判定。
_HTTP_STATUS_RE = re.compile(r"HTTP\s+(\d{3})")

# 退避等待与重试计时使用模块级别名 _sleep/_clock(见文件头部 import;不是全局
# time.sleep/time.monotonic),便于测试注入,避免污染其他模块的 time 行为。


# Registry: platform key -> provider instance.
# Volcengine covers both coding & agent plans; we register two keys pointing
# at separate instances so config sections map cleanly.
PROVIDERS: dict[str, Provider] = {
    "kimi": KimiProvider(),
    "volcengine-coding": VolcengineProvider(),
    "volcengine-agent": VolcengineProvider(),
    "ollama": OllamaProvider(),
    "opencode-go": OpenCodeGoProvider(),
    "clinepass": ClinePassProvider(),
    "commandcode": CommandCodeProvider(),
    "opendesign": OpenDesignProvider(),
    "devpass": DevPassProvider(),
    "sub2api": Sub2ApiProvider(),
}

# Registry order as a lookup table; the fallback for platforms not listed in
# the config's ``platform_order``.
_REGISTRY_INDEX: dict[str, int] = {plat: i for i, plat in enumerate(PROVIDERS)}


def registry_index() -> dict[str, int]:
    """Return a copy of the registry-order lookup (platform key -> index)."""
    return dict(_REGISTRY_INDEX)


def split_instance_key(key: str) -> tuple[str, int | None]:
    """Split an instance key ``"<base>#N"`` into ``(base, N)``.

    Keys without a ``#`` suffix (or with a non-numeric suffix) are plain
    keys and return ``(key, None)``.
    """
    base, sep, suffix = key.rpartition("#")
    if not sep or not base or not suffix.isdigit():
        return key, None
    return base, int(suffix)


def resolve_provider_key(key: str) -> str | None:
    """Resolve an instance key to its registered provider base key.

    Returns the base key (e.g. ``"kimi#2" -> "kimi"``) when it exists in
    :data:`PROVIDERS`; ``None`` for unknown types or unknown base keys.
    """
    base, _ = split_instance_key(canonical_platform_key(key))
    return base if base in PROVIDERS else None


def next_instance_key(
    platforms_cfg: dict[str, Any],
    base: str,
    counters: dict[str, int] | None = None,
) -> str:
    """Return the next instance key for ``base`` (monotonic, no reuse).

    The first added instance is ``<base>#2``.  ``counters`` is the persisted
    high-water mark per base (survives deletion of the highest instance —
    without it, deleting ``kimi#2`` and re-adding would hand out ``#2``
    again); existing config keys can only raise the result further.
    Malformed (non-int) persisted values are treated as absent.
    """
    base = canonical_platform_key(base)
    normalized = normalize_platform_config({
        "platforms": platforms_cfg, "instance_counters": counters or {},
    })
    platforms_cfg = normalized["platforms"]
    counter = normalized["instance_counters"].get(base)
    if not isinstance(counter, int):
        counter = 0
    max_n = max(counter, 1)
    for key in platforms_cfg:
        kbase, n = split_instance_key(key)
        if kbase == base and n is not None and n > max_n:
            max_n = n
    return f"{base}#{max_n + 1}"


def instance_number(key: str) -> int:
    """Numeric suffix of a well-formed instance key (allocator output).

    Raises ``ValueError`` on plain/malformed keys.
    """
    n = split_instance_key(key)[1]
    if n is None:
        raise ValueError(f"not an instance key: {key}")
    return n

# Display names (override-able from config).
DISPLAY_NAMES: dict[str, str] = {
    "kimi": "Kimi Code",
    "volcengine-coding": "火山方舟 Coding Plan",
    "volcengine-agent": "火山方舟 Agent Plan",
    "ollama": "Ollama Cloud",
    "opencode-go": "OpenCode Go",
    "clinepass": "ClinePass",
    "commandcode": "Command Code",
    "opendesign": "OpenDesign",
    "devpass": "DevPass",
    "sub2api": "Sub2API",
}


def _resolve_env_value(raw: str | None) -> str | None:
    """Expand an ``env:VARNAME`` reference; pass through literal values."""
    if raw and raw.startswith("env:"):
        return os.environ.get(raw[4:])
    return raw


def _prepare_config(platform: str, pcfg: dict[str, Any]) -> dict[str, Any]:
    """Normalize a platform config section before handing to a provider."""
    platform = canonical_platform_key(platform)
    out = dict(pcfg)
    out["_platform_key"] = platform
    # display name resolution
    if "display_name" not in out:
        base, _ = split_instance_key(platform)
        out["display_name"] = DISPLAY_NAMES.get(base, platform)
    # expand env: prefixed credentials
    out["api_key"] = _resolve_env_value(pcfg.get("api_key"))
    out["control_key"] = _resolve_env_value(pcfg.get("control_key"))
    out["access_key"] = _resolve_env_value(pcfg.get("access_key"))
    out["secret_key"] = _resolve_env_value(pcfg.get("secret_key"))
    return out


def _credential_specs(prepared: dict[str, Any]) -> list[tuple[dict[str, Any], str | None]]:
    """Expand a prepared section into per-credential fetch specs.

    Returns a list of ``(sub_config, plan_name)``.  When the section has a
    non-empty ``credentials`` list (multi-credential billing plans), one spec
    per credential is produced — each is an independent fetch with its own
    plan name.  A section resolving to a single credential behaves like the
    legacy top-level form (``plan_name=None``): partition headers are only
    meaningful with ≥2 plans.  Sub2API keeps its own groups handling
    and is never expanded here.
    """
    platform = prepared["_platform_key"]
    slots = prepared.get("credentials")
    if resolve_provider_key(platform) == "sub2api" or not isinstance(slots, list) or not slots:
        return [(prepared, None)]
    specs: list[tuple[dict[str, Any], str | None]] = []
    for index, slot in enumerate(slots):
        if not isinstance(slot, dict):
            continue
        plan_name = slot.get("name")
        if not isinstance(plan_name, str) or not plan_name.strip():
            plan_name = f"套餐{index + 1}"
        sub = dict(prepared)
        sub["api_key"] = _resolve_env_value(slot.get("api_key"))
        sub["control_key"] = _resolve_env_value(slot.get("control_key"))
        sub["access_key"] = _resolve_env_value(slot.get("access_key"))
        sub["secret_key"] = _resolve_env_value(slot.get("secret_key"))
        sub.pop("credentials", None)
        specs.append((sub, plan_name))
    if not specs:
        return [(prepared, None)]
    # 单一凭证(无论存储形态)不打套餐标:分区头只在 ≥2 个套餐时有意义
    if len(specs) == 1:
        return [(specs[0][0], None)]
    return specs


def resolve_max_retries(config: dict[str, Any]) -> int:
    """Retry budget from the top-level ``max_retries`` config key.

    The value counts **extra attempts after the first failure**: the default
    ``3`` means up to 4 total attempts (and 3 backoff sleeps).  ``0`` disables
    retries.  Values that are not non-negative ints (including TOML booleans)
    fall back to the default; oversized values clamp to :data:`MAX_RETRIES_CAP`.
    """
    value = config.get("max_retries")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return DEFAULT_MAX_RETRIES
    return min(value, MAX_RETRIES_CAP)


def is_retryable(error: str | None) -> bool:
    """Whether a failed fetch is worth another attempt.

    Retries only transient failures: network/timeout, HTTP 408/429/5xx, and
    unusable responses (parse failures, missing usage data, provider crashes).
    Permanent failures — 未配置 / 认证失败 / 配置错误 / 404 / 无订阅 — are
    matched by nothing here and therefore never retried.
    """
    if not error:
        return False
    if any(marker in error for marker in _RETRYABLE_MARKERS):
        return True
    for status in _HTTP_STATUS_RE.findall(error):
        code = int(status)
        if code in (408, 429) or code >= 500:
            return True
    return False


def _retry_backoff(attempt: int) -> float:
    """Exponential backoff for retry ``attempt`` (0-based): 0.5s, 1s, 2s, … capped."""
    return min(RETRY_BACKOFF_BASE * (2 ** attempt), RETRY_BACKOFF_CAP)


def fetch_all(
    config: dict[str, Any],
    enabled_only: bool = True,
    max_workers: int | None = None,
) -> list[PlatformResult]:
    """Fetch usage from every configured (enabled) platform concurrently.

    Each provider runs in its own thread.  Any exception is caught and turned
    into a ``PlatformResult`` with an ``error`` so partial results still render.
    Transient failures are retried per task (platform × credential) up to the
    top-level ``max_retries`` budget with exponential backoff, and no retry
    starts once it would end ``RETRY_TIME_BUDGET`` seconds after the first
    attempt; permanent failures surface immediately.  Platforms configured
    with a ``credentials`` list fan out into one independent fetch per
    credential (each = one billing plan); results are merged back into a
    single ``PlatformResult`` per platform with every entry tagged by its
    plan name.  Instance sections (``<base>#N``)
    dispatch to their base provider and keep the instance key as
    ``PlatformResult.platform``; results sort by base type so each instance
    renders right after it.
    """
    config = to_runtime_config(config)
    platforms_cfg: dict[str, Any] = config.get("platforms", {})
    tasks: list[tuple[str, Provider, dict[str, Any], str | None]] = []
    for platform, pcfg in platforms_cfg.items():
        if not isinstance(pcfg, dict):
            continue
        if enabled_only and not pcfg.get("enabled", True):
            continue
        ptype = resolve_provider_key(platform)
        if ptype is None:
            # unknown platform key / unknown instance type — skip silently
            continue
        for sub, plan_name in _credential_specs(_prepare_config(platform, pcfg)):
            tasks.append((platform, PROVIDERS[ptype], sub, plan_name))

    results: list[PlatformResult] = []
    if not tasks:
        return results

    retries = resolve_max_retries(config)

    def _run(p: Provider, cfg: dict[str, Any]) -> PlatformResult:
        attempt = 0
        started = _clock()
        while True:
            try:
                res = p.fetch(cfg)
                if res.platform and res.platform != cfg.get("_platform_key"):
                    # keep the canonical platform key
                    res.platform = cfg["_platform_key"]
            except Exception:  # noqa: BLE001 — isolate single-platform failure
                logger.exception("provider %s crashed", cfg.get("_platform_key"))
                res = PlatformResult(
                    cfg["_platform_key"],
                    cfg.get("display_name", cfg["_platform_key"]),
                    error="内部错误",
                )
            # 成功/永久失败/重试预算用尽 → 直接返回;只有瞬时故障继续重试
            if res.ok or attempt >= retries or not is_retryable(res.error):
                return res
            backoff = _retry_backoff(attempt)
            if _clock() - started + backoff >= RETRY_TIME_BUDGET:
                logger.warning(
                    "provider %s fetch failed (%s); retry time budget %.0fs exhausted",
                    cfg.get("_platform_key"), res.error, RETRY_TIME_BUDGET,
                )
                return res
            logger.warning(
                "provider %s fetch failed (%s); retry %d/%d",
                cfg.get("_platform_key"), res.error, attempt + 1, retries,
            )
            _sleep(backoff)
            attempt += 1

    # 提交顺序 = 配置顺序(platform_order 之前);合并时按提交顺序累积,
    # 与现有“结果按注册表/平台顺序重排”的展示语义一致。
    by_platform: dict[str, list[tuple[str | None, PlatformResult]]] = {
        plat: [] for plat, _, _, _ in tasks
    }
    # 任务数 = 平台 × 凭证,弹性并发:1~16(默认),不再按 5 个一波排队
    workers = (
        min(max(1, len(tasks)), 16) if max_workers is None else max(1, max_workers)
    )
    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending: list[tuple[str, str | None, Any]] = []
        for plat, prov, cfg, plan in tasks:
            pending.append((plat, plan, pool.submit(_run, prov, cfg)))
        # 任务已全部并发提交;这里按提交顺序收集,保证每平台的 plan 顺序稳定
        for plat, plan, fut in pending:
            by_platform[plat].append((plan, fut.result()))

    for plat, pairs in by_platform.items():
        display_name = next(
            (r.display_name for _, r in pairs if r.ok),
            next((r.display_name for _, r in pairs), None),
        )
        if display_name is None:
            display_name = plat
        entries: list[UsageEntry] = []
        failures: list[str] = []
        for plan, res in pairs:
            if res.error is None:
                for entry in res.entries:
                    # 凭证展开的平台以槽位名为准;未展开的 provider 可自带 plan
                    # (如 gateway 的分组行),不要覆盖成 None
                    if plan is not None:
                        entry.plan = plan
                    entries.append(entry)
            else:
                failures.append(f"{plan}：{res.error}" if plan else res.error)
        if entries:
            results.append(PlatformResult(
                plat, display_name, entries=entries,
                warning="；".join(failures) if failures else None,
            ))
        elif failures:
            results.append(PlatformResult(
                plat, display_name, error="；".join(failures),
            ))
        else:
            results.append(PlatformResult(plat, display_name, entries=[]))

    # stable order: config platform_order first, then registry order
    cfg_order = get_platform_order(config)
    order = {plat: i for i, plat in enumerate(cfg_order)}
    results.sort(
        key=lambda r: (
            order.get(r.platform, len(cfg_order)),
            _REGISTRY_INDEX.get(split_instance_key(r.platform)[0], 999),
            split_instance_key(r.platform)[1] or 0,
        )
    )
    return results
