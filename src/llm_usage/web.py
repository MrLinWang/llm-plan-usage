"""Web dashboard: FastAPI app serving the usage overview with a TTL cache.

会话认证:未登录访问页面重定向到 /login,API 返回 401。首次启动(无用户)
通过 /api/auth/setup 创建首个管理员。用户/会话存储在 history.db(store.py)。
开放注册:管理员经 PUT /api/settings 打开开关后,访客可经 POST
/api/auth/register 自助注册(永远是普通用户,注册即登录);开关默认关闭,
存 history.db settings 表。
PWA:四个页面内联注册 Service Worker(/sw.js,根作用域);/manifest.webmanifest
与 /icons/{name} 为无认证静态路由(登录页也要能取清单并注册 SW)。导航壳
页面保留网络优先缓存;``/api/*`` 响应是用户私有的,SW 一律网络直连不入缓存,
服务端同时下发 ``Cache-Control: no-store``,离线时 API 读取失败而非回退
其它会话的数据。
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import threading
import time
import tomllib
from collections import OrderedDict
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
from importlib.resources import files
from pathlib import Path
from time import monotonic as _monotonic
from typing import Annotated, Any

from fastapi import Body, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

from llm_usage import i18n, store
from llm_usage.changelog import changelog
from llm_usage.config import (
    config_path,
    get_platform_config,
    get_platform_order,
    load_config,
    mutate_config,
    remove_platform_config,
    save_config,
    set_platform_order,
    update_platform_config,
)
from llm_usage.config_schema import ConfigFormatError, to_accounts_config, to_runtime_config
from llm_usage.display import results_to_dict
from llm_usage.models import PlatformResult
from llm_usage.opendesign_auth import (
    Authorization,
    DeviceAuthorizationError,
    DeviceAuthorizationManager,
)
from llm_usage.platform_keys import (
    PlatformKeyConflict,
    canonical_platform_key,
)
from llm_usage.providers import (
    DISPLAY_NAMES,
    PROVIDERS,
    fetch_all,
    instance_number,
    next_instance_key,
    registry_index,
    resolve_provider_key,
    split_instance_key,
)
from llm_usage.providers.opendesign import parse_max_balance
from llm_usage.version import app_commit, app_version

logger = logging.getLogger(__name__)

MIN_INTERVAL = 5.0    # 与 tui.py 一致
MAX_INTERVAL = 3600.0
ACTIVE_WINDOW = 600.0
REFRESH_TICK = 1.0

SESSION_COOKIE = "llm_usage_session"

# 各平台可在 Web 端编辑的凭证字段(与 providers._prepare_config 的字段一致)
CREDENTIAL_FIELDS: dict[str, list[str]] = {
    "kimi": ["api_key"],
    "volcengine-coding": ["access_key", "secret_key"],
    "volcengine-agent": ["access_key", "secret_key"],
    "ollama": ["api_key"],
    "opencode-go": ["api_key"],
    "clinepass": ["api_key"],
    "commandcode": ["api_key"],
    "opendesign": ["control_key"],
    "devpass": ["api_key"],
    "sub2api": [],  # 纯组式:凭证以 groups[].api_keys 配置,无顶层凭证字段
}

_CONFIG_FIELDS = {
    "enabled", "display_name", "base_url", "api_key", "control_key", "access_key", "secret_key",
    "groups",
}
_CREDENTIAL_NAMES = {"api_key", "control_key", "access_key", "secret_key"}
_GATEWAY_GROUP_FIELDS = {"index", "name", "daily_limit", "api_keys"}
_GATEWAY_KEY_FIELDS = {"index", "value", "name"}

# PUT /api/settings 允许的字段(站点策略,存 history.db settings 表)
_SETTINGS_KEYS = {"registration_enabled", "allow_user_providers"}


class _LoginLimiter:
    """Per-client sliding-window login throttle.

    同 IP 在 _window 秒内失败满 _max 次 → 锁 _lockout 秒（429）。
    进程内存态：单 worker 部署下有效，重启清零。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._fails: OrderedDict[str, list[float]] = OrderedDict()
        self._blocked: dict[str, float] = {}
        self._max = 5
        self._window = 60.0
        self._lockout = 300.0
        # 有界内存:只保留最近 _max_entries 个活跃客户端,防止
        # 大量不同 IP 的失败尝试无限累积(条目过期后自然被淘汰)
        self._max_entries = 10_000

    def check(self, key: str) -> float | None:
        """None = 放行；否则返回还需等待的秒数（>0）。"""
        now = time.monotonic()
        with self._lock:
            until = self._blocked.get(key)
            if until is not None:
                if now < until:
                    return until - now
                del self._blocked[key]
            stamps = self._fails.setdefault(key, [])
            stamps[:] = [t for t in stamps if now - t < self._window]
            if len(stamps) >= self._max:
                self._blocked[key] = now + self._lockout
                self._fails.pop(key, None)
                logger.warning("rate limit engaged for %s", key)
                return self._lockout
            stamps.append(now)
            if len(self._fails) > self._max_entries:
                self._fails.popitem(last=False)  # 淘汰最久未活动的客户端
            if len(self._blocked) > self._max_entries:
                # 锁定期条目同样有界:淘汰最旧的(该 IP 可重新尝试,内存优先)
                self._blocked.pop(next(iter(self._blocked)))
            return None

    def clear(self, key: str) -> None:
        with self._lock:
            self._fails.pop(key, None)
            self._blocked.pop(key, None)


def _client_key(request: Request) -> str:
    return request.client.host if request.client else "unknown"

class UsageCache:
    """TTL cache around fetch_all, kept fresh in the background while in use.

    A cache requested within the last ``ACTIVE_WINDOW`` seconds is active:
    ``get()`` returns its last result immediately, even past the TTL, and
    ``UserCaches`` refetches it in the background (``claim_refresh`` +
    ``run_refresh``). A cold cache, an invalidated one, or one that went stale
    while idle fetches synchronously inside ``get()``.

    ``_fetched_at`` 是上次拉取完成时的 ``_monotonic()`` 读数,``None`` 表示从未
    拉取或已失效。monotonic 的零点未定义(Linux 上约等于主机开机时长),读数只能
    与另一次读数相减:若用 ``0.0`` 之类的常数代表"很久以前",开机时长不足
    interval 时失效会被静默忽略。测试替换模块级别名 ``llm_usage.web._monotonic``。

    ``_lock`` 只保护缓存状态,从不跨拉取持有;``_fetch_lock`` 在每次拉取期间
    持有,同一配置的拉取不会重叠。
    """

    def __init__(self, config: dict[str, Any], interval: float) -> None:
        self._config = config
        self._interval = max(min(interval, MAX_INTERVAL), MIN_INTERVAL)
        self._lock = threading.Lock()
        self._fetch_lock = threading.Lock()
        self._results: list[PlatformResult] | None = None
        self._fetched_at: float | None = None  # _monotonic();None = 必须重新拉取
        self._fetched_at_iso: str = ""
        self._last_access: float | None = None
        self._refreshing = False

    @property
    def interval(self) -> float:
        return self._interval

    def _is_stale(self) -> bool:
        """Whether the cached results are past the TTL or invalidated.

        Caller must hold ``self._lock``.
        """
        fetched_at = self._fetched_at
        return fetched_at is None or _monotonic() - fetched_at >= self._interval

    def _is_active(self) -> bool:
        """Whether get() was called within ACTIVE_WINDOW. Caller must hold ``self._lock``."""
        last = self._last_access
        return last is not None and _monotonic() - last < ACTIVE_WINDOW

    def set_config(self, config: dict[str, Any]) -> None:
        """Replace config and force the next get() to refetch."""
        with self._fetch_lock, self._lock:
            self._config = config
            self._fetched_at = None

    def invalidate(self) -> None:
        """Force the next get() to refetch (used by POST /api/refresh).

        必须获取拉取期间持有的 ``_fetch_lock``:有在途拉取(含后台刷新)时先等它
        结束再置失效,保证随后的 get() 拿到的是失效之后才开始的拉取。若改成不加锁,
        点击前就已开始的拉取完成时会覆盖 ``None``,届时需改用代数计数。
        """
        with self._fetch_lock, self._lock:
            self._fetched_at = None

    def set_interval(self, interval: float) -> float:
        """Update the TTL interval (clamped to [MIN, MAX]); return the clamped value."""
        with self._lock:
            self._interval = max(min(interval, MAX_INTERVAL), MIN_INTERVAL)
            return self._interval

    def get(self) -> tuple[list[PlatformResult], str]:
        """Return (results, fetched_at_utc_iso) without waiting while active.

        Only a cold, invalidated, or idle-and-stale cache fetches here;
        concurrent callers then wait for that one fetch instead of thundering
        the provider APIs.
        """
        with self._lock:
            results = self._results
            usable = self._fetched_at is not None and (self._is_active() or not self._is_stale())
            self._last_access = _monotonic()
            if results is not None and usable:
                return results, self._fetched_at_iso
        with self._fetch_lock:
            with self._lock:
                if self._results is not None and not self._is_stale():
                    return self._results, self._fetched_at_iso
            return self._fetch()

    def claim_refresh(self) -> bool:
        """Mark a background refresh as started if this active cache is past its TTL."""
        with self._lock:
            if (
                self._refreshing or self._results is None or self._fetched_at is None
                or not self._is_active() or not self._is_stale()
            ):
                return False
            self._refreshing = True
            return True

    def run_refresh(self) -> None:
        """Refetch a refresh claimed by claim_refresh(), unless already fresh again."""
        try:
            with self._fetch_lock:
                with self._lock:
                    if self._fetched_at is None or not self._is_stale():
                        return
                self._fetch()
        finally:
            with self._lock:
                self._refreshing = False

    def refresh_if_due(self) -> bool:
        """Synchronously run a due background refresh; return whether one ran."""
        if not self.claim_refresh():
            return False
        self.run_refresh()
        return True

    def _fetch(self) -> tuple[list[PlatformResult], str]:
        """Fetch and store results. Caller must hold ``self._fetch_lock``."""
        with self._lock:
            config = self._config
        results = fetch_all(config)
        with self._lock:
            self._results = results
            self._fetched_at = _monotonic()
            self._fetched_at_iso = datetime.now(timezone.utc).isoformat()
            return results, self._fetched_at_iso


class UserCaches:
    """Per-config TTL cache pool: one UsageCache per distinct config hash.

    Each user's own config (and every distinct shared config) gets its own
    cache entry, keyed by the config's content hash so edits invalidate by
    hash mismatch on the next get() — no explicit invalidation needed.

    Manual refresh invalidates the caller's own config and visible shared
    owners' configs, never unrelated entries in this pool.

    ``start()`` runs a scheduler thread that calls ``refresh_due()`` every
    ``REFRESH_TICK`` seconds; ``create_app`` ties it to the app lifespan.

    锁顺序:持有池锁 ``self._lock`` 时绝不获取单个 UsageCache 的锁——其
    ``_fetch_lock`` 在拉取上游期间一直被占用,否则一个配置的慢拉取会卡住所有用户的 get()。
    池锁内只做查找/快照,释放后再调用缓存方法。
    """

    MAX_CACHES = 32

    def __init__(self, interval: float) -> None:
        self._lock = threading.Lock()
        # 串行化并发的 set_interval:逐个设置缓存时已释放池锁,防止两个改间隔
        # 请求交错执行,让各缓存停在与池不一致的间隔上
        self._interval_lock = threading.Lock()
        self._caches: OrderedDict[str, UsageCache] = OrderedDict()
        self._interval = max(min(interval, MAX_INTERVAL), MIN_INTERVAL)
        self._scheduler: tuple[threading.Thread, threading.Event] | None = None

    @property
    def interval(self) -> float:
        return self._interval

    def _key(self, config: dict[str, Any]) -> str:
        return hashlib.sha1(
            json.dumps(config, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()

    def get(self, config: dict[str, Any]) -> tuple[list[PlatformResult], str]:
        """Return (results, fetched_at) for the given config's cache entry."""
        key = self._key(config)
        with self._lock:
            cache = self._caches.get(key)
            if cache is None:
                cache = UsageCache(config, self._interval)
                self._caches[key] = cache
                if len(self._caches) > self.MAX_CACHES:
                    self._caches.popitem(last=False)  # 淘汰最旧条目
        return cache.get()

    def invalidate_all(self) -> None:
        """Force every cached config to refetch on its next get()."""
        with self._lock:
            caches = list(self._caches.values())
        for cache in caches:
            cache.invalidate()

    def invalidate_for(self, config: dict[str, Any]) -> None:
        """仅失效指定配置的缓存条目(下一次 get() 重新拉取)。

        可能要等该配置的在途拉取结束,但此时已释放池锁,不阻塞其他配置。
        """
        key = self._key(config)
        with self._lock:
            cache = self._caches.get(key)
        if cache is not None:
            cache.invalidate()

    def set_interval(self, interval: float) -> float:
        """Update the TTL for the pool (clamped to [MIN, MAX]); return it."""
        with self._interval_lock:
            with self._lock:
                self._interval = max(min(interval, MAX_INTERVAL), MIN_INTERVAL)
                value = self._interval
                caches = list(self._caches.values())
            # 快照之后新建的缓存已读到新间隔;被淘汰的缓存改了也无妨
            for cache in caches:
                cache.set_interval(value)
            return value

    def refresh_due(self) -> list[threading.Thread]:
        """Start a daemon thread per active cache past its TTL; return the threads."""
        with self._lock:
            caches = list(self._caches.values())
        threads = []
        for cache in caches:
            if cache.claim_refresh():
                thread = threading.Thread(
                    target=self._refresh, args=(cache,), name="usage-refresh", daemon=True
                )
                thread.start()
                threads.append(thread)
        return threads

    @staticmethod
    def _refresh(cache: UsageCache) -> None:
        try:
            cache.run_refresh()
        except Exception:  # noqa: BLE001 - background thread must not die silently
            logger.exception("background usage refresh failed")

    def start(self) -> None:
        """Start the background refresh scheduler (idempotent)."""
        with self._lock:
            if self._scheduler is not None:
                return
            stopped = threading.Event()
            thread = threading.Thread(
                target=self._schedule, args=(stopped,), name="usage-refresh-scheduler",
                daemon=True,
            )
            self._scheduler = (thread, stopped)
        thread.start()

    def stop(self) -> None:
        """Stop the scheduler; refreshes already running finish on their own."""
        with self._lock:
            scheduler, self._scheduler = self._scheduler, None
        if scheduler is not None:
            thread, stopped = scheduler
            stopped.set()
            thread.join()

    def _schedule(self, stopped: threading.Event) -> None:
        while not stopped.wait(REFRESH_TICK):
            try:
                self.refresh_due()
            except Exception:  # noqa: BLE001 - keep scheduling after unexpected errors
                logger.exception("background usage refresh scheduling failed")


# ---- 认证辅助 ----

def _current_user(request: Request) -> dict[str, Any] | None:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    return store.get_session_user(token)


def _secure_cookie_enabled() -> bool:
    """HTTPS 反代场景设 LLM_USAGE_SECURE_COOKIE=1 给会话 Cookie 加 Secure。"""
    return os.environ.get("LLM_USAGE_SECURE_COOKIE", "").lower() in {"1", "true", "yes"}

def _set_session_cookie(response: JSONResponse, token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE, token,
        max_age=store.SESSION_TTL_DAYS * 86400,
        httponly=True, samesite="lax", path="/",
        secure=_secure_cookie_enabled(),
    )


_USERNAME_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")

def _valid_username(value: Any) -> bool:
    return isinstance(value, str) and bool(_USERNAME_RE.fullmatch(value))


def _valid_password(value: Any) -> bool:
    return isinstance(value, str) and len(value) >= 6


def api_user(request: Request) -> dict[str, Any]:
    """FastAPI 依赖:要求已登录用户,否则 401。"""
    user = _current_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="未登录")
    return user


def api_admin(user: dict[str, Any] = Depends(api_user)) -> dict[str, Any]:
    """FastAPI 依赖:要求管理员,否则 403(未登录由 api_user 抛 401)。"""
    if not user["is_admin"]:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user


# ---- 供应商配置视图 ----

def _credential_view(raw: Any) -> dict[str, Any]:
    """脱敏凭证视图:不返回明文,仅标记是否设置/env 引用/前缀提示。"""
    if not raw or not isinstance(raw, str):
        return {"set": False, "env": None, "hint": None}
    if raw.startswith("env:"):
        return {"set": True, "env": raw, "hint": None}
    hint = raw[:4] + "…" + raw[-2:] if len(raw) >= 8 else "••••"
    return {"set": True, "env": None, "hint": hint}


def _gateway_group_raw_entries(group: dict[str, Any]) -> list[Any]:
    """Raw group key entries with dicts preserved (``{"name", "value"}``)."""
    values = group.get("api_keys")
    if values is None:
        values = group.get("keys")
    if isinstance(values, str):
        return [values]
    if isinstance(values, list):
        return values
    envs = group.get("api_key_envs")
    if isinstance(envs, str):
        return [f"env:{envs}"]
    if isinstance(envs, list):
        return [f"env:{value}" for value in envs if isinstance(value, str)]
    return []


def _gateway_key_name(value: Any, index: int, group: dict[str, Any]) -> str | None:
    """Per-key display name: ``{"name": …}`` entry wins, then the legacy name array."""
    if isinstance(value, dict):
        raw_name = value.get("name")
        if isinstance(raw_name, str) and raw_name.strip():
            return raw_name.strip()
    aliases = group.get("key_names")
    if aliases is None:
        aliases = group.get("api_key_names")
    if isinstance(aliases, list) and index < len(aliases):
        alias = aliases[index]
        if isinstance(alias, str) and alias.strip():
            return alias.strip()
    return None


def _gateway_groups_view(section: dict[str, Any]) -> list[dict[str, Any]]:
    groups = section.get("groups")
    if not isinstance(groups, list):
        groups = []
    if not groups and isinstance(section.get("api_key"), str) and section["api_key"].strip():
        # 兼容旧单 Key 配置:合成一组,Web 保存时即完成迁移
        return [{
            "index": 0,
            "name": "组1",
            "daily_limit": section.get("daily_limit"),
            "api_keys": [{"name": None, **_credential_view(section["api_key"])}],
        }]
    views: list[dict[str, Any]] = []
    for index, group in enumerate(groups):
        if not isinstance(group, dict):
            continue
        name = group.get("name") or group.get("label") or f"组{index + 1}"
        raw_entries = _gateway_group_raw_entries(group)
        views.append({
            "index": index,
            "name": str(name),
            "daily_limit": group.get("daily_limit"),
            "api_keys": [
                {
                    "name": _gateway_key_name(value, key_index, group),
                    **_credential_view(
                        value.get("value") if isinstance(value, dict) else value
                    ),
                }
                for key_index, value in enumerate(raw_entries)
            ],
        })
    return views


def _gateway_existing_group(
    existing_groups: list[Any], index: Any, position: int,
) -> dict[str, Any]:
    source_index = index if isinstance(index, int) and not isinstance(index, bool) else position
    if source_index < 0 or source_index >= len(existing_groups):
        return {}
    group = existing_groups[source_index]
    return group if isinstance(group, dict) else {}


def _gateway_preserved_entry(old_keys: list[Any], index: Any) -> Any:
    """The existing raw entry (string, env ref, or named dict) to keep."""
    if not isinstance(index, int) or isinstance(index, bool):
        raise ValueError("api_keys 的 index 必须是非负整数")
    if index < 0 or index >= len(old_keys):
        raise ValueError("要保留的 API key 不存在")
    entry = old_keys[index]
    value = entry.get("value") if isinstance(entry, dict) else entry
    if not isinstance(value, str) or not value.strip():
        raise ValueError("要保留的 API key 不存在")
    return entry


def _gateway_key_value(value: Any, old_keys: list[Any], position: int) -> Any:
    """Canonicalize one key payload entry to a plain string or a named dict.

    ``None`` / empty string / ``{"index": n, "value": null}`` mean "keep the
    saved key" — resolved through ``old_keys`` (string or dict, name intact).
    """
    if value is None:
        return _gateway_preserved_entry(old_keys, position)
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return _gateway_preserved_entry(old_keys, position)
        if value == "env:" or value.startswith("env:") and not value[4:].strip():
            raise ValueError("API key 的 env 引用不能为空")
        return value
    if not isinstance(value, dict):
        raise ValueError("api_keys 中每项必须是字符串或对象")
    extra = sorted(set(value) - _GATEWAY_KEY_FIELDS)
    if extra:
        raise ValueError("api_keys 未知字段: " + ", ".join(extra))
    key_index = value.get("index", position)
    raw_value = value.get("value")
    if raw_value is None:
        key = _gateway_preserved_entry(old_keys, key_index)
    else:
        key = _gateway_key_value(raw_value, old_keys, position)
    raw_name = value.get("name")
    if raw_name is None:
        return key
    if not isinstance(raw_name, str) or not raw_name.strip():
        # 名称留空 = 清除名称(否则 UI 无法移除名称);保留的 key 本身不变
        if isinstance(key, dict):
            key = dict(key)
            key.pop("name", None)
        return key
    if len(raw_name.strip()) > 100:
        raise ValueError("API key 名称需为 1-100 个字符")
    name = raw_name.strip()
    if isinstance(key, dict):
        return {**key, "name": name}
    return {"name": name, "value": key}


def _validate_gateway_groups(
    raw_groups: Any, current_section: dict[str, Any],
) -> list[dict[str, Any]]:
    """Validate and canonicalize the Web groups payload without exposing keys."""
    if not isinstance(raw_groups, list):
        raise ValueError("groups 必须是数组")
    if not raw_groups:
        raise ValueError("至少需要一个分组")
    existing = current_section.get("groups")
    existing_groups = existing if isinstance(existing, list) else []
    if not existing_groups and (
        isinstance(current_section.get("api_key"), str)
        and current_section["api_key"].strip()
    ):
        # 旧单 Key 配置:合成一组作为 keep/留空 的解析来源,首次保存即迁移
        existing_groups = [{
            "name": "组1",
            "daily_limit": current_section.get("daily_limit"),
            "api_keys": [current_section["api_key"]],
        }]
    names: set[str] = set()
    seen_keys: set[str] = set()
    groups: list[dict[str, Any]] = []
    for position, raw_group in enumerate(raw_groups):
        if not isinstance(raw_group, dict):
            raise ValueError("groups 中每项必须是对象")
        extra = sorted(set(raw_group) - _GATEWAY_GROUP_FIELDS)
        if extra:
            raise ValueError("group 未知字段: " + ", ".join(extra))
        group_index = raw_group.get("index")
        if group_index is not None and (
            isinstance(group_index, bool) or not isinstance(group_index, int)
            or group_index < 0
        ):
            raise ValueError("group 的 index 必须是非负整数")
        name = raw_group.get("name")
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 100:
            raise ValueError("分组名称需为 1-100 个字符")
        name = name.strip()
        if name in names:
            raise ValueError(f"分组名称重复：{name}")
        names.add(name)
        old_group = _gateway_existing_group(existing_groups, raw_group.get("index"), position)
        old_raw = _gateway_group_raw_entries(old_group)

        canonical: dict[str, Any] = {"name": name}
        if "daily_limit" in raw_group:
            limit = raw_group["daily_limit"]
            if limit is not None and (
                isinstance(limit, bool) or not isinstance(limit, (int, float))
                or not math.isfinite(float(limit)) or not float(limit) >= 0
            ):
                raise ValueError("daily_limit 必须是非负数字或 null")
            if limit is not None:
                canonical["daily_limit"] = limit
        elif "daily_limit" in old_group and old_group["daily_limit"] is not None:
            canonical["daily_limit"] = old_group["daily_limit"]

        if "api_keys" not in raw_group:
            if not old_raw:
                raise ValueError(f"分组 {name} 至少需要一个 API key")
            keys = list(old_raw)
        else:
            raw_keys = raw_group["api_keys"]
            if not isinstance(raw_keys, list) or not raw_keys:
                raise ValueError(f"分组 {name} 至少需要一个 API key")
            keys = [_gateway_key_value(value, old_raw, key_position)
                    for key_position, value in enumerate(raw_keys)]
        for key in keys:
            identity = key.get("value") if isinstance(key, dict) else key
            if not isinstance(identity, str) or not identity.strip():
                raise ValueError(f"分组 {name} 包含无效 API key")
            if identity in seen_keys:
                raise ValueError("同一个 API key 不能属于多个分组或重复配置")
            seen_keys.add(identity)
        canonical["api_keys"] = keys
        groups.append(canonical)
    return groups


def _credential_slots_view(section: dict[str, Any], fields: list[str]) -> list[dict[str, Any]]:
    """凭证槽视图:每个槽 = 一个独立计费套餐的凭证,不返回明文。

    - ``credentials`` 非空列表 → 每项一槽(index = 数组下标)。
    - 否则顶层凭证字段任一非空 → 合成单槽(index 0, 无名称):
      legacy 单 Key 以槽 0 呈现,Web 首次保存即迁移为 credentials 数组。
    - 否则空列表(页面渲染默认一个空槽)。
    """
    slots = section.get("credentials")
    if isinstance(slots, list) and slots:
        views: list[dict[str, Any]] = []
        for index, slot in enumerate(slots):
            if not isinstance(slot, dict):
                continue
            views.append({
                "index": index,
                "name": slot.get("name") or None,
                "credentials": {f: _credential_view(slot.get(f)) for f in fields},
            })
        return views
    if any(
        isinstance(section.get(f), str) and section.get(f).strip() for f in fields
    ):
        return [{
            "index": 0,
            "name": None,
            "credentials": {f: _credential_view(section.get(f)) for f in fields},
        }]
    return []


def _existing_slot(
    current_section: dict[str, Any], index: Any, position: int,
) -> dict[str, Any]:
    """取某槽的既有值来源:credentials[index],或 legacy 顶层凭证(仅 index 0)。"""
    slots = current_section.get("credentials")
    if isinstance(slots, list) and slots:
        if not isinstance(index, int) or isinstance(index, bool):
            return {}
        if index < 0 or index >= len(slots) or not isinstance(slots[index], dict):
            return {}
        return slots[index]
    if index == 0 or (index is None and position == 0):
        return {
            "name": None,
            "api_key": current_section.get("api_key"),
            "control_key": current_section.get("control_key"),
            "access_key": current_section.get("access_key"),
            "secret_key": current_section.get("secret_key"),
        }
    return {}


def _validate_credential_slots(
    raw_slots: Any, current_section: dict[str, Any], fields: list[str],
) -> list[dict[str, Any]]:
    """Validate and canonicalize the Web credential slots payload.

    Each slot = one independent billing plan.  Empty field values mean
    "keep the existing value" (no value to keep → 400).  The canonical
    output has no ``index`` and no empty values.
    """
    if not isinstance(raw_slots, list):
        raise ValueError("credential_slots 必须是数组")
    if not raw_slots:
        raise ValueError("至少需要一个凭证")
    allowed = {"index", "name"} | set(fields)
    names: set[str] = set()
    canonical: list[dict[str, Any]] = []
    for position, raw_slot in enumerate(raw_slots):
        if not isinstance(raw_slot, dict):
            raise ValueError("credential_slots 中每项必须是对象")
        extra = sorted(set(raw_slot) - allowed)
        if extra:
            raise ValueError("凭证未知字段: " + ", ".join(extra))
        slot_index = raw_slot.get("index")
        if slot_index is not None and (
            isinstance(slot_index, bool) or not isinstance(slot_index, int)
            or slot_index < 0
        ):
            raise ValueError("凭证的 index 必须是非负整数")
        existing = _existing_slot(current_section, slot_index, position)

        name = raw_slot.get("name")
        if name is None or (isinstance(name, str) and not name.strip()):
            # 留空 = 保留既有名称;无既有 → 默认 套餐N
            name = existing.get("name")
            if not isinstance(name, str) or not name.strip():
                name = None
        else:
            if not isinstance(name, str):
                raise ValueError("凭证名称需为字符串")
            name = name.strip()
            if not 1 <= len(name) <= 100:
                raise ValueError("凭证名称需为 1-100 个字符")
        if not name:
            name = f"套餐{position + 1}"
        if name in names:
            raise ValueError(f"凭证名称重复：{name}")
        names.add(name)

        out_slot: dict[str, Any] = {"name": name}
        for field in fields:
            value = raw_slot.get(field)
            if value is None or (isinstance(value, str) and not value.strip()):
                # 留空 = 保留既有值
                keep = existing.get(field)
                if not isinstance(keep, str) or not keep.strip():
                    raise ValueError(f"凭证 {name} 缺少 {field}")
                out_slot[field] = keep
                continue
            if not isinstance(value, str):
                raise ValueError(f"{field} 需为字符串")
            value = value.strip()
            if value.startswith("env:") and not value[4:].strip():
                raise ValueError(f"{field} 的 env 引用不能为空")
            out_slot[field] = value
        # 完整性:每槽必须凭证齐全
        if "api_key" in fields and not (out_slot.get("api_key") or "").strip():
            raise ValueError(f"凭证 {name} 需要 API key")
        if "access_key" in fields and "secret_key" in fields:
            if not (out_slot.get("access_key") or "").strip() \
                    or not (out_slot.get("secret_key") or "").strip():
                raise ValueError(f"凭证 {name} 需要 AK/SK")
        canonical.append(out_slot)
    return canonical


def _slot_migrated_fields(ptype: str) -> set[str]:
    """Keep OpenDesign's independent model API key when moving control keys to slots."""
    return {"control_key"} if ptype == "opendesign" else _CREDENTIAL_NAMES


def _opendesign_slots(section: dict[str, Any]) -> list[dict[str, Any]]:
    raw_slots = section.get("credentials")
    if isinstance(raw_slots, list) and raw_slots:
        if not all(isinstance(slot, dict) for slot in raw_slots):
            raise HTTPException(status_code=400, detail="凭证配置无效，请先修正配置")
        return [dict(slot) for slot in raw_slots]
    if section.get("control_key"):
        return [{"control_key": section["control_key"], "name": "套餐1"}]
    return []


def _opendesign_auth_fingerprint(section: dict[str, Any] | None) -> str:
    """Detect account edits or deletion while the user is authorizing."""
    target = {
        "present": section is not None,
        "credentials": section.get("credentials") if section is not None else None,
        "control_key": section.get("control_key") if section is not None else None,
    }
    return hashlib.sha256(json.dumps(target, sort_keys=True).encode()).hexdigest()


def _platform_view(key: str) -> dict[str, Any]:
    """从磁盘读最新配置,返回单个平台的可编辑视图。"""
    key = canonical_platform_key(key)
    ptype = _require_platform_type(key)
    section = get_platform_config(load_config(), key)
    view = {
        "key": key,
        "type": ptype,
        "display_name": section.get("display_name") or DISPLAY_NAMES.get(ptype, key),
        "enabled": section.get("enabled", True),
    }
    if CREDENTIAL_FIELDS[ptype]:
        view["credential_slots"] = _credential_slots_view(
            section, CREDENTIAL_FIELDS[ptype]
        )
    if ptype == "opendesign":
        view["max_balance"] = section.get("max_balance")
    if ptype == "sub2api":
        view["base_url"] = section.get("base_url")
        view["groups"] = _gateway_groups_view(section)
    return view


def _visibility_view(username: str) -> dict[str, Any]:
    """某用户所有平台的可见性聚合:``{platform: {type, targets}}``。"""
    rows = store.list_my_visibility(username)
    view: dict[str, dict[str, Any]] = {}
    for row in rows:
        entry = view.setdefault(row["platform"], {"type": "private", "targets": []})
        if row["target"] == "*":
            entry["type"] = "public"
            entry["targets"] = []
        else:
            entry["type"] = "shared"
            entry["targets"].append(row["target"])
    return view


def _validate_visibility(
    raw: Any, username: str,
) -> dict[str, Any]:
    """校验并规范化可见性:``{"type": "public"|"shared"|"private", "targets": [...]}``。

    返回 ``{"targets": [...]}`` —— public 写 ``["*"]``,private/shared 写目标列表。
    未知 type / 不存在的 target / target 是自己 → ValueError。
    """
    if not isinstance(raw, dict):
        raise ValueError("visibility 需为对象")
    extra = sorted(set(raw) - {"type", "targets"})
    if extra:
        raise ValueError("visibility 未知字段: " + ", ".join(extra))
    vtype = raw.get("type")
    if vtype not in ("public", "shared", "private"):
        raise ValueError("visibility.type 需为 public/shared/private")
    targets = raw.get("targets")
    if vtype == "public":
        if targets:
            raise ValueError("visibility.public 不接受 targets")
        return {"targets": ["*"]}
    if vtype == "private":
        if targets:
            raise ValueError("visibility.private 不接受 targets")
        return {"targets": []}
    if not isinstance(targets, list) or not targets:
        raise ValueError("visibility.shared 需要 targets 用户名列表")
    deduped: list[str] = []
    seen: set[str] = set()
    for target in targets:
        if not isinstance(target, str) or not target.strip():
            raise ValueError("visibility.targets 需为用户名列表")
        target = target.strip()
        if target == username:
            raise ValueError("不能共享给自己")
        if target in seen:
            continue
        if store.get_user(target) is None:
            raise ValueError(f"目标用户不存在：{target}")
        seen.add(target)
        deduped.append(target)
    return {"targets": deduped}


def _apply_visibility(
    username: str, platform: str, visibility: dict[str, Any],
) -> None:
    """把规范化后的可见性写入 user_shares(先清后插,原子替换)。"""
    store.replace_platform_visibility(username, platform, visibility["targets"])


def _platform_type(key: str) -> str | None:
    """实例键 → 基础类型键(``kimi#2`` → ``kimi``);未知返回 None。"""
    return resolve_provider_key(key)


def _require_platform_type(key: str) -> str:
    """同 _platform_type,但未知键直接 404(调用方均为已校验路径)。"""
    ptype = _platform_type(key)
    if ptype is None:
        raise HTTPException(status_code=404, detail="未知平台")
    return ptype


def _sorted_platform_keys(
    keys: Iterable[str], cfg_order: list[str],
) -> list[str]:
    """平台列表排序:配置顺序优先、注册表顺序次之、同类型实例按 #N 升序。"""
    order = {k: i for i, k in enumerate(cfg_order)}
    reg = registry_index()

    def sort_key(key: str) -> tuple[int, int, int]:
        base, n = split_instance_key(key)
        return (order.get(base, len(cfg_order)), reg.get(base, len(reg)), n or 0)

    return sorted(dict.fromkeys(canonical_platform_key(key) for key in keys), key=sort_key)


def _validate_platform_fields(
    key: str, body: dict[str, Any], allow_top_level_creds: bool,
) -> None:
    """404 未知平台 + 400 未知字段/平台支持性校验(两个 PUT handler 共用)。"""
    ptype = _require_platform_type(key)
    allowed = {
        "enabled", "visibility", "credential_slots", "base_url", "groups",
        "display_name", "max_balance",
    }
    if allow_top_level_creds:
        allowed |= _CREDENTIAL_NAMES
    extra = sorted(set(body) - allowed)
    if extra:
        raise HTTPException(status_code=400, detail="未知字段: " + ", ".join(extra))
    if "max_balance" in body:
        if ptype != "opendesign":
            raise HTTPException(status_code=400, detail=f"平台 {key} 不支持字段: max_balance")
        try:
            parse_max_balance(body["max_balance"])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    display_name = body.get("display_name")
    if isinstance(display_name, str) and len(display_name.strip()) > 64:
        raise HTTPException(status_code=400, detail="显示名称最长 64 字符")
    if "groups" in body and ptype != "sub2api":
        raise HTTPException(status_code=400, detail=f"平台 {key} 不支持字段: groups")
    if "base_url" in body and ptype != "sub2api":
        raise HTTPException(status_code=400, detail=f"平台 {key} 不支持字段: base_url")
    if "credential_slots" in body and ptype == "sub2api":
        raise HTTPException(
            status_code=400, detail="平台 sub2api 不支持字段: credential_slots"
        )
    if "credential_slots" in body and not CREDENTIAL_FIELDS[ptype]:
        raise HTTPException(
            status_code=400, detail=f"平台 {key} 不支持字段: credential_slots"
        )
    if allow_top_level_creds:
        for field in _CREDENTIAL_NAMES & set(body):
            if field not in CREDENTIAL_FIELDS[ptype]:
                raise HTTPException(
                    status_code=400, detail=f"平台 {key} 不支持字段: {field}"
                )


def _gateway_updates(
    key: str, body: dict[str, Any], section: dict[str, Any],
) -> dict[str, Any]:
    """sub2api 专用:base_url 留空不改;groups 校验 + use_groups=True。

    display_name 由调用方统一处理(两个端点均全平台支持)。
    """
    updates: dict[str, Any] = {}
    ptype = _platform_type(key)
    if ptype != "sub2api":
        return updates
    base_url = body.get("base_url")
    if isinstance(base_url, str) and base_url.strip():
        updates["base_url"] = base_url.strip()
    if "groups" in body:
        try:
            updates["groups"] = _validate_gateway_groups(body["groups"], section)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        # 覆盖历史遗留的 use_groups=false:保存后 fetch 一定走分组模式
        updates["use_groups"] = True
    return updates


def _validate_visibility_body(
    body: dict[str, Any], username: str,
) -> dict[str, Any] | None:
    """visibility 校验 + 规范化;无 visibility 字段返回 None。"""
    if "visibility" not in body:
        return None
    try:
        return _validate_visibility(body["visibility"], username)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


_STATIC_DIR = Path(str(files("llm_usage") / "static"))
_ICON_FILES = {"icon-192.png", "icon-512.png", "apple-touch-icon.png"}


def inject_i18n_page(page: str, locale: str) -> str:
    """Add the selected locale, catalog and shared i18n runtime to a page."""
    catalog = json.dumps(i18n.catalog(locale), ensure_ascii=False).replace("</", "<\\/")
    bootstrap = (
        '<link rel="stylesheet" href="/i18n.css">'
        '<script>window.__LLM_USAGE_LOCALE__='
        + json.dumps(locale)
        + ';window.__LLM_USAGE_I18N__='
        + catalog
        + ';</script><script src="/i18n.js" defer></script>'
        + '<script>setTimeout(function(){document.documentElement.removeAttribute("data-i18n-pending")},1500)</script>'
    )
    page = re.sub(r'<html lang="[^"]*"', f'<html lang="{locale}" data-i18n-pending', page, count=1)
    return page.replace("</head>", bootstrap + "</head>", 1)


def create_app(config: dict[str, Any], interval: float = 60.0) -> FastAPI:
    cache = UserCaches(interval)
    limiter = _LoginLimiter()

    @asynccontextmanager
    async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
        cache.start()
        try:
            yield
        finally:
            cache.stop()

    app = FastAPI(title="llm-usage", lifespan=_lifespan)
    app.state.usage_cache = cache

    @app.exception_handler(HTTPException)
    async def _localized_http_error(request: Request, exc: HTTPException) -> JSONResponse:
        detail = exc.detail
        if isinstance(detail, str):
            detail = i18n.translate_message(detail)
        return JSONResponse(
            {"detail": detail}, status_code=exc.status_code, headers=exc.headers or {}
        )
    app.state.opendesign_auth = DeviceAuthorizationManager()

    @app.middleware("http")
    async def _locale(request: Request, call_next: Any) -> Response:
        query = request.query_params.get("lang")
        locale = i18n.resolve_locale(
            query,
            cookie=request.cookies.get("llm_usage_lang"),
            accept_language=request.headers.get("accept-language"),
        )
        token = i18n.set_locale(locale)
        try:
            response = await call_next(request)
        finally:
            i18n.reset_locale(token)
        response.headers.setdefault("Vary", "Accept-Language, Cookie")
        normalized = i18n.normalize_locale(query)
        if normalized:
            response.set_cookie(
                "llm_usage_lang", normalized, max_age=31536000, path="/",
                samesite="lax", secure=_secure_cookie_enabled(),
            )
        return response

    @app.middleware("http")
    async def _security_headers(request: Request, call_next: Any) -> Response:
        resp = await call_next(request)
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        if request.url.path.startswith("/api/"):
            # API 响应是用户私有的(用量/配置/认证),禁止任何缓存层留存
            resp.headers["Cache-Control"] = "no-store"
        return resp
    pages = {
        name: (files("llm_usage") / "static" / name).read_text(encoding="utf-8")
        for name in ("index.html", "login.html", "users.html", "config.html")
    }

    def _render_page(name: str) -> HTMLResponse:
        return HTMLResponse(inject_i18n_page(pages[f"{name}.html"], i18n.current_locale()))

    # ---- 配置来源与按用户合并 ----

    def _config_for(user: dict[str, Any]) -> dict[str, Any]:
        """单管理员模型:admin 永远用 config.toml;普通用户用自己存 DB 的配置。"""
        if user["is_admin"]:
            return load_config()
        return store.get_user_config(user["username"])

    def _usage_payload_for(
        user: dict[str, Any], *, force_refresh: bool = False,
    ) -> JSONResponse:
        """合并自身及可见共享平台;force_refresh 仅绕过这些来源的配置缓存。"""
        try:
            own = _config_for(user)
            shares = store.list_shared_platforms(user["username"])
            shared_configs: dict[str, dict[str, Any]] = {}
            for share in shares:
                owner = share["owner"]
                if owner == user["username"] or owner in shared_configs:
                    continue
                owner_user = store.get_user(owner)
                if owner_user is not None:
                    shared_configs[owner] = _config_for(owner_user)
            # 先统一失效再读取:多张共享卡片或不同所有者可能复用同一
            # 配置哈希,不能在逐卡片合并时重复失效并重拉。
            if force_refresh:
                cache.invalidate_for(own)
                for shared_config in shared_configs.values():
                    cache.invalidate_for(shared_config)
            results, fetched_at = cache.get(own)
            # 自己的平台保留裸名;共享来的平台一律带 (owner) 后缀,
            # 同名冲突时每个来源都保留展示,不丢弃任何来源。
            merged: dict[str, PlatformResult] = {r.platform: r for r in results}
            extra: list[PlatformResult] = []
            for share in shares:
                owner = share["owner"]
                owner_cfg = shared_configs.get(owner)
                if owner_cfg is None:
                    continue
                shared_results, shared_at = cache.get(owner_cfg)
                if shared_at > fetched_at:
                    fetched_at = shared_at
                for r in shared_results:
                    if r.platform != share["platform"]:
                        continue
                    # 副本上标注来源,不改动缓存里的共享结果(避免二次合并叠加后缀)
                    tagged = replace(r)
                    tagged.display_name = f"{r.display_name}({owner})"
                    if r.platform not in merged:
                        merged[r.platform] = tagged  # 无冲突:收录
                    elif merged[r.platform].display_name != tagged.display_name:
                        extra.append(tagged)  # 同名冲突:来源区分,不丢弃
            platforms = list(merged.values()) + extra
        except Exception:  # noqa: BLE001 - fetch_all 内部已隔离单平台失败,这里兜底
            logger.error("usage payload failed", exc_info=True)
            return JSONResponse(
                {"error": "获取用量失败，请查看服务端日志"}, status_code=500
            )
        return JSONResponse({
            "fetched_at": fetched_at,
            "interval": cache.interval,
            "platforms": results_to_dict(platforms, localize_errors=True)["platforms"],
        })

    # ---- 页面 ----

    @app.get("/favicon.ico")
    def favicon() -> Response:
        """浏览器默认请求 /favicon.ico;页面已声明内联 data URI 图标,这里兜底返回 204 避免 404 日志。"""
        return Response(status_code=204)

    @app.get("/i18n.js")
    def i18n_js() -> Response:
        return FileResponse(_STATIC_DIR / "i18n.js", media_type="text/javascript")

    @app.get("/i18n.css")
    def i18n_css() -> Response:
        return FileResponse(_STATIC_DIR / "i18n.css", media_type="text/css")

    @app.get("/manifest.webmanifest")
    def webmanifest() -> Response:
        """PWA 清单:application/manifest+json 是浏览器识别安装条件的媒体类型。"""
        data = json.loads((_STATIC_DIR / "manifest.webmanifest").read_text(encoding="utf-8"))
        data["name"] = i18n.t("app.title")
        data["short_name"] = i18n.t("pwa.short_name")
        data["description"] = i18n.t("app.description")
        data["lang"] = i18n.current_locale()
        return JSONResponse(data, media_type="application/manifest+json")

    @app.get("/sw.js")
    def service_worker() -> Response:
        """Service worker 必须挂在根作用域才能控制全部页面。"""
        return FileResponse(_STATIC_DIR / "sw.js", media_type="text/javascript")

    @app.get("/icons/{name}")
    def icon(name: str) -> Response:
        if name not in _ICON_FILES:
            raise HTTPException(status_code=404)
        return FileResponse(_STATIC_DIR / "icons" / name, media_type="image/png")

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request) -> Response:
        if _current_user(request) is None:
            return RedirectResponse("/login", status_code=302)
        return _render_page("index")

    @app.get("/login", response_class=HTMLResponse)
    def login_page() -> HTMLResponse:
        return _render_page("login")

    @app.get("/users", response_class=HTMLResponse)
    def users_page(request: Request) -> Response:
        user = _current_user(request)
        if user is None:
            return RedirectResponse("/login", status_code=302)
        if not user["is_admin"]:
            return RedirectResponse("/", status_code=302)
        return _render_page("users")

    @app.get("/config", response_class=HTMLResponse)
    def config_page(request: Request) -> Response:
        """配置页对登录用户开放:页面 JS 按 /api/auth/state 分流 admin/普通用户模式。"""
        user = _current_user(request)
        if user is None:
            return RedirectResponse("/login", status_code=302)
        return _render_page("config")

    # ---- 认证 API ----

    @app.get("/api/auth/state")
    def auth_state(request: Request) -> dict[str, Any]:
        user = _current_user(request)
        return {
            "authenticated": user is not None,
            "needs_setup": store.count_users() == 0,
            "registration_enabled": store.get_setting("registration_enabled") == "1",
            "allow_user_providers": store.get_setting("allow_user_providers") != "0",
            "user": (
                {"username": user["username"], "is_admin": user["is_admin"]}
                if user else None
            ),
        }

    @app.post("/api/auth/setup")
    def auth_setup(
        request: Request,
        body: dict[str, Any] = Body(...),
    ) -> JSONResponse:
        wait = limiter.check(_client_key(request))
        if wait is not None:
            seconds = int(wait) + 1
            raise HTTPException(
                status_code=429, detail=f"尝试过于频繁，请 {seconds} 秒后再试"
            )
        username = body.get("username")
        password = body.get("password")
        if not isinstance(username, str) or not _valid_username(username):
            raise HTTPException(
                status_code=400,
                detail="用户名需为 1-64 位字母、数字、下划线、点或连字符",
            )
        if not isinstance(password, str) or not _valid_password(password):
            raise HTTPException(status_code=400, detail="密码至少 6 位")
        username = username.strip()
        if not store.create_first_admin(username, password):
            raise HTTPException(status_code=409, detail="已完成初始化")
        token = store.create_session(username)
        resp = JSONResponse({"username": username, "is_admin": True})
        _set_session_cookie(resp, token)
        limiter.clear(_client_key(request))
        return resp

    @app.post("/api/auth/register")
    def auth_register(
        request: Request,
        body: dict[str, Any] = Body(...),
    ) -> JSONResponse:
        wait = limiter.check(_client_key(request))
        if wait is not None:
            seconds = int(wait) + 1
            raise HTTPException(
                status_code=429, detail=f"尝试过于频繁，请 {seconds} 秒后再试"
            )
        if store.get_setting("registration_enabled") != "1":
            raise HTTPException(status_code=403, detail="注册已关闭")
        username = body.get("username")
        password = body.get("password")
        if not isinstance(username, str) or not _valid_username(username):
            raise HTTPException(
                status_code=400,
                detail="用户名需为 1-64 位字母、数字、下划线、点或连字符",
            )
        if not isinstance(password, str) or not _valid_password(password):
            raise HTTPException(status_code=400, detail="密码至少 6 位")
        username = username.strip()
        try:
            store.create_user(username, password, is_admin=False)  # 自助注册永远是普通用户
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        token = store.create_session(username)
        resp = JSONResponse({"username": username, "is_admin": False})
        _set_session_cookie(resp, token)  # 注册即登录,与 auth_setup 一致
        limiter.clear(_client_key(request))
        return resp

    @app.post("/api/auth/login")
    def auth_login(
        request: Request,
        body: dict[str, Any] = Body(...),
    ) -> JSONResponse:
        wait = limiter.check(_client_key(request))
        if wait is not None:
            seconds = int(wait) + 1
            raise HTTPException(
                status_code=429, detail=f"尝试过于频繁，请 {seconds} 秒后再试"
            )
        username = body.get("username")
        password = body.get("password")
        user = (
            store.verify_user(username, password)
            if isinstance(username, str) and isinstance(password, str)
            else None
        )
        if user is None:
            raise HTTPException(status_code=401, detail="用户名或密码错误")
        token = store.create_session(user["username"])
        resp = JSONResponse(user)
        _set_session_cookie(resp, token)
        limiter.clear(_client_key(request))
        return resp

    @app.post("/api/auth/logout")
    def auth_logout(request: Request) -> JSONResponse:
        token = request.cookies.get(SESSION_COOKIE)
        if token:
            store.delete_session(token)
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(SESSION_COOKIE, path="/")
        return resp

    @app.post("/api/auth/password")
    def auth_password(
        request: Request,
        body: dict[str, Any] = Body(...),
        user: dict[str, Any] = Depends(api_user),
    ) -> dict[str, bool]:
        old = body.get("old_password")
        if not isinstance(old, str) or store.verify_user(user["username"], old) is None:
            raise HTTPException(status_code=401, detail="原密码错误")
        new = body.get("new_password")
        if not _valid_password(new):
            raise HTTPException(status_code=400, detail="密码至少 6 位")
        store.set_user_password(user["username"], new)
        store.delete_user_sessions(
            user["username"], keep_token=request.cookies.get(SESSION_COOKIE)
        )
        return {"ok": True}

    # ---- 用量 API ----

    @app.get("/api/usage")
    def usage(user: dict[str, Any] = Depends(api_user)) -> JSONResponse:
        return _usage_payload_for(user)

    @app.post("/api/refresh")
    def usage_refresh(user: dict[str, Any] = Depends(api_user)) -> JSONResponse:
        """立即刷新当前仪表盘涉及的配置,不失效无关用户的缓存。"""
        return _usage_payload_for(user, force_refresh=True)

    @app.post("/api/interval")
    def usage_interval(
        body: dict[str, Any] = Body(...),
        user: dict[str, Any] = Depends(api_admin),
    ) -> dict[str, Any]:
        """管理员调整服务端刷新间隔(运行期、进程级,不写入 config.toml)。"""
        value = body.get("interval")
        if (
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or not math.isfinite(value)
        ):
            raise HTTPException(status_code=400, detail="间隔需为 5-3600 秒内的数字")
        return {"interval": cache.set_interval(float(value))}

    @app.get("/api/version")
    def app_version_endpoint(
        user: dict[str, Any] = Depends(api_user),
    ) -> dict[str, Any]:
        """为「关于」面板返回版本号、短提交 SHA 和更新日志。"""
        return {
            "version": app_version(),
            "commit": app_commit(),
            "changelog": changelog(),
        }

    # ---- 用户管理 API ----
    # GET 放开到任意登录用户(普通用户配置页需要共享目标列表);写操作保持管理员。

    @app.get("/api/users")
    def users_list(user: dict[str, Any] = Depends(api_user)) -> list[dict[str, Any]]:
        return store.list_users()

    @app.post("/api/users", status_code=201)
    def users_create(
        body: dict[str, Any] = Body(...),
        admin: dict[str, Any] = Depends(api_admin),
    ) -> dict[str, Any]:
        """新建用户。单管理员模型:is_admin 一律拒绝,所有新用户都是普通用户。"""
        if body.get("is_admin") is True:
            raise HTTPException(
                status_code=400,
                detail="系统只存在一个管理员：不能创建新的管理员账号",
            )
        username = body.get("username")
        if not _valid_username(username):
            raise HTTPException(
                status_code=400,
                detail="用户名需为 1-64 位字母、数字、下划线、点或连字符",
            )
        password = body.get("password")
        if not _valid_password(password):
            raise HTTPException(status_code=400, detail="密码至少 6 位")
        username = username.strip()
        try:
            store.create_user(username, password, is_admin=False)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return store.get_user(username)

    @app.delete("/api/users/{username}")
    def users_delete(
        username: str,
        admin: dict[str, Any] = Depends(api_admin),
    ) -> dict[str, bool]:
        target = store.get_user(username)
        if target is None:
            raise HTTPException(status_code=404, detail="用户不存在")
        if username == admin["username"]:
            raise HTTPException(status_code=400, detail="不能删除当前登录用户")
        if target["is_admin"] and store.count_admins() == 1:
            raise HTTPException(status_code=400, detail="至少保留一个管理员")
        store.delete_user(username)
        return {"ok": True}

    @app.post("/api/users/{username}/password")
    def users_reset_password(
        username: str,
        body: dict[str, Any] = Body(...),
        admin: dict[str, Any] = Depends(api_admin),
    ) -> dict[str, bool]:
        if store.get_user(username) is None:
            raise HTTPException(status_code=404, detail="用户不存在")
        password = body.get("password")
        if not _valid_password(password):
            raise HTTPException(status_code=400, detail="密码至少 6 位")
        store.set_user_password(username, password)
        store.delete_user_sessions(username)
        return {"ok": True}

    # ---- 站点设置 API(管理员) ----

    @app.get("/api/settings")
    def settings_get(admin: dict[str, Any] = Depends(api_admin)) -> dict[str, Any]:
        return {
            "registration_enabled": store.get_setting("registration_enabled") == "1",
            "allow_user_providers": _user_providers_allowed(),
        }

    @app.put("/api/settings")
    def settings_put(
        body: dict[str, Any] = Body(...),
        admin: dict[str, Any] = Depends(api_admin),
    ) -> dict[str, Any]:
        extra = sorted(set(body) - _SETTINGS_KEYS)
        if extra:
            raise HTTPException(status_code=400, detail="未知字段: " + ", ".join(extra))
        known = sorted(set(body) & _SETTINGS_KEYS)
        if not known:
            raise HTTPException(status_code=400, detail="至少提供一个设置字段")
        for name in known:
            value = body[name]
            if not isinstance(value, bool):
                raise HTTPException(status_code=400, detail=f"{name} 需为布尔值")
            store.set_setting(name, "1" if value else "0")
        return {
            "registration_enabled": store.get_setting("registration_enabled") == "1",
            "allow_user_providers": _user_providers_allowed(),
        }

    @app.get("/api/provider-types")
    def provider_types_list(
        user: dict[str, Any] = Depends(api_user),
    ) -> dict[str, Any]:
        """可添加的供应商类型(添加栏下拉的服务端真源)。"""
        return {"types": [{"key": k, "label": DISPLAY_NAMES[k]} for k in PROVIDERS]}

    # ---- 普通用户平台配置 API ----
    # 普通用户的平台配置存 history.db(user_configs),与 config.toml 完全隔离;
    # 与 admin /api/config 同构:凭证槽 / gateway base_url+组 / 可见性均可编辑。
    # 管理员调用 → 400。

    def _user_providers_allowed() -> bool:
        """站点策略:普通用户能否自行配置供应商。缺省开,显式 "0" 才关。"""
        return store.get_setting("allow_user_providers") != "0"

    def _non_admin(user: dict[str, Any]) -> dict[str, Any]:
        if user["is_admin"]:
            raise HTTPException(status_code=400, detail="管理员请使用 /api/config")
        if not _user_providers_allowed():
            raise HTTPException(
                status_code=403, detail="未开放普通用户自行配置供应商"
            )
        return user

    def _ensure_deletable(key: str, platforms_cfg: dict[str, Any]) -> None:
        """删除实例的公共校验:类型已知、非内置裸键、配置中存在。"""
        if _platform_type(key) is None:
            raise HTTPException(status_code=404, detail="未知平台")
        if "#" not in key:
            raise HTTPException(status_code=400, detail="内置平台不可删除")
        if key not in platforms_cfg:
            raise HTTPException(status_code=404, detail="平台未配置")

    def _parse_import_body(body: dict[str, Any]) -> dict[str, Any]:
        """校验并解析导入的 TOML 文本,返回整体替换用的配置字典。"""
        extra = sorted(set(body) - {"content"})
        if extra:
            raise HTTPException(status_code=400, detail="未知字段: " + ", ".join(extra))
        content = body.get("content")
        if not isinstance(content, str) or not content.strip():
            raise HTTPException(status_code=400, detail="content 需为非空字符串")
        try:
            imported = tomllib.loads(content)
        except tomllib.TOMLDecodeError as exc:
            raise HTTPException(status_code=400, detail=f"TOML 解析失败: {exc}") from exc
        platforms = imported.get("platforms")
        if platforms is not None and not isinstance(platforms, dict):
            raise HTTPException(status_code=400, detail="platforms 需为表(字典)")
        try:
            decoded = to_runtime_config(imported)
            to_accounts_config(decoded)  # Validate before replacing either user's stored config.
            return decoded
        except (PlatformKeyConflict, ConfigFormatError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    def _import_summary(imported: dict[str, Any]) -> dict[str, Any]:
        """导入结果摘要:平台总数 + 启用数(缺省 enabled 视为启用,与 fetch_all 一致)。"""
        platforms = imported.get("platforms")
        if not isinstance(platforms, dict):
            return {"ok": True, "platforms": 0, "enabled": 0}
        enabled = sum(
            1
            for p in platforms.values()
            if isinstance(p, dict) and p.get("enabled", True)
        )
        return {"ok": True, "platforms": len(platforms), "enabled": enabled}

    def _my_platform_view(user: dict[str, Any], key: str) -> dict[str, Any]:
        key = canonical_platform_key(key)
        ptype = _require_platform_type(key)
        section = get_platform_config(
            store.get_user_config(user["username"]), key
        )
        visibility = _visibility_view(user["username"]).get(
            key, {"type": "private", "targets": []}
        )
        view: dict[str, Any] = {
            "key": key,
            "type": ptype,
            "display_name": section.get("display_name") or DISPLAY_NAMES.get(ptype, key),
            "enabled": section.get("enabled", True),
            "visibility": visibility,
        }
        if CREDENTIAL_FIELDS[ptype]:
            view["credential_slots"] = _credential_slots_view(
                section, CREDENTIAL_FIELDS[ptype]
            )
        if ptype == "opendesign":
            view["max_balance"] = section.get("max_balance")
        if ptype == "sub2api":
            view["base_url"] = section.get("base_url")
            view["groups"] = _gateway_groups_view(section)
        return view

    # Device grants belong to this signed-in user and one persisted credential
    # target. The browser only receives the official approval link and code.
    def _opendesign_auth_user(user: dict[str, Any]) -> dict[str, Any]:
        return user if user["is_admin"] else _non_admin(user)

    def _opendesign_auth_owner(user: dict[str, Any]) -> str:
        return f"{user['username']}:{user['created_at']}"

    def _opendesign_section(cfg: dict[str, Any], key: str) -> dict[str, Any] | None:
        platforms = cfg.get("platforms", {})
        if not isinstance(platforms, dict):
            raise HTTPException(status_code=400, detail="供应商配置无效")
        section = platforms.get(key)
        if "#" in key and section is None:
            raise HTTPException(status_code=404, detail="平台未配置")
        if section is not None and not isinstance(section, dict):
            raise HTTPException(status_code=400, detail="供应商配置无效")
        return section

    @app.post("/api/opendesign/auth")
    def opendesign_auth_start(
        body: Annotated[dict[str, Any], Body()],
        user: Annotated[dict[str, Any], Depends(api_user)],
    ) -> dict[str, Any]:
        user = _opendesign_auth_user(user)
        if set(body) - {"platform", "index", "name"}:
            raise HTTPException(status_code=400, detail="授权请求包含未知字段")
        key = body.get("platform")
        if not isinstance(key, str):
            raise HTTPException(status_code=400, detail="platform 需为供应商键")
        if _require_platform_type(key) != "opendesign":
            raise HTTPException(status_code=400, detail="仅 OpenDesign 支持此授权方式")
        index = body.get("index")
        if index is not None and (
            isinstance(index, bool) or not isinstance(index, int) or index < 0
        ):
            raise HTTPException(status_code=400, detail="index 需为非负整数或 null")
        name = body.get("name")
        if name is not None:
            if not isinstance(name, str) or len(name.strip()) > 100:
                raise HTTPException(status_code=400, detail="凭证名称需为 1-100 个字符")
            name = name.strip() or None
        section = _opendesign_section(_config_for(user), key)
        slots = _opendesign_slots(section or {})
        if index is not None and index >= len(slots):
            raise HTTPException(status_code=400, detail="要授权的凭证不存在")
        if name and any(
            slot.get("name") == name for position, slot in enumerate(slots) if position != index
        ):
            raise HTTPException(status_code=400, detail="凭证名称重复")
        try:
            return app.state.opendesign_auth.start(
                _opendesign_auth_owner(user), key, index=index, name=name,
                fingerprint=_opendesign_auth_fingerprint(section),
            )
        except DeviceAuthorizationError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None

    @app.post("/api/opendesign/auth/{authorization_id}")
    def opendesign_auth_poll(
        authorization_id: str,
        request: Request,
        body: Annotated[dict[str, Any], Body()],
        user: Annotated[dict[str, Any], Depends(api_user)],
    ) -> dict[str, Any]:
        user = _opendesign_auth_user(user)
        if body:
            raise HTTPException(status_code=400, detail="授权查询不接受额外字段")
        owner = _opendesign_auth_owner(user)

        def save_authorization(authorization: Authorization) -> dict[str, Any]:
            def apply(cfg: dict[str, Any]) -> int:
                current_user = _current_user(request)
                if current_user is None or _opendesign_auth_owner(current_user) != owner:
                    raise HTTPException(status_code=401, detail="请重新登录")
                _opendesign_auth_user(current_user)
                section = _opendesign_section(cfg, authorization.platform)
                if _opendesign_auth_fingerprint(section) != authorization.fingerprint:
                    raise HTTPException(
                        status_code=409, detail="凭证已被修改，请刷新配置后重新授权",
                    )
                section = section if section is not None else {}
                slots = _opendesign_slots(section)
                index = authorization.index
                if index is None:
                    index = len(slots)
                    slots.append({})
                elif index >= len(slots):
                    raise HTTPException(status_code=409, detail="凭证已被删除，请重新授权")
                names = {
                    slot["name"] for i, slot in enumerate(slots)
                    if i != index and isinstance(slot.get("name"), str)
                }
                name = authorization.name or slots[index].get("name")
                if not isinstance(name, str) or not name.strip():
                    suffix = index + 1
                    while f"套餐{suffix}" in names:
                        suffix += 1
                    name = f"套餐{suffix}"
                if name in names:
                    raise HTTPException(status_code=409, detail="凭证名称已被占用，请重新授权")
                slots[index].update(name=name, control_key=authorization.control_key)
                section["credentials"] = slots
                section.pop("control_key", None)
                section.setdefault("enabled", True)
                cfg.setdefault("platforms", {})[authorization.platform] = section
                return index

            if user["is_admin"]:
                _, slot_index = mutate_config(apply)
                view = {
                    **_platform_view(authorization.platform),
                    "visibility": _visibility_view(user["username"]).get(
                        authorization.platform, {"type": "private", "targets": []},
                    ),
                }
            else:
                _, slot_index = store.mutate_user_config(user["username"], apply)
                view = _my_platform_view(user, authorization.platform)
            return {"platform": view, "slot_index": slot_index}

        try:
            return app.state.opendesign_auth.poll(owner, authorization_id, save_authorization)
        except DeviceAuthorizationError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None
        except HTTPException:
            app.state.opendesign_auth.cancel(owner, authorization_id)
            raise

    @app.delete("/api/opendesign/auth/{authorization_id}")
    def opendesign_auth_cancel(
        authorization_id: str,
        body: Annotated[dict[str, Any], Body()],
        user: Annotated[dict[str, Any], Depends(api_user)],
    ) -> dict[str, str]:
        user = _opendesign_auth_user(user)
        if body:
            raise HTTPException(status_code=400, detail="取消授权不接受额外字段")
        try:
            app.state.opendesign_auth.cancel(_opendesign_auth_owner(user), authorization_id)
        except DeviceAuthorizationError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None
        return {"status": "cancelled"}

    @app.get("/api/my/platforms")
    def my_platforms(
        user: dict[str, Any] = Depends(api_user),
    ) -> dict[str, Any]:
        user = _non_admin(user)
        ucfg = store.get_user_config(user["username"])
        keys = _sorted_platform_keys(
            [*PROVIDERS, *(k for k in ucfg.get("platforms", {})
                           if _platform_type(k) is not None)],
            get_platform_order(ucfg),
        )
        return {"platforms": [_my_platform_view(user, key) for key in keys]}

    @app.put("/api/my/platforms/{key}")
    def my_platforms_put(
        key: str,
        body: dict[str, Any] = Body(...),
        user: dict[str, Any] = Depends(api_user),
    ) -> dict[str, Any]:
        user = _non_admin(user)
        key = canonical_platform_key(key)
        _validate_platform_fields(key, body, allow_top_level_creds=False)
        ptype = _require_platform_type(key)
        visibility = _validate_visibility_body(body, user["username"])
        cfg = store.get_user_config(user["username"])
        platforms = cfg.setdefault("platforms", {})
        section = platforms.setdefault(key, {})
        if isinstance(body.get("enabled"), bool):
            section["enabled"] = body["enabled"]
        if "credential_slots" in body:
            # 校验来源是用户自己已存的 section;留空 = 保留既有值
            try:
                section["credentials"] = _validate_credential_slots(
                    body["credential_slots"], section, CREDENTIAL_FIELDS[ptype]
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            # 槽式保存后清除顶层凭证字段(单 JSON 原子写,无中间态问题)
            for field in _slot_migrated_fields(ptype):
                section.pop(field, None)
        display_name = body.get("display_name")
        # 全平台通用;留空 = 不修改;仅非空字符串写回(与 admin 约定一致)
        if isinstance(display_name, str) and display_name.strip():
            section["display_name"] = display_name.strip()
        if "max_balance" in body:
            section["max_balance"] = body["max_balance"] or 0
        if ptype == "sub2api":
            section.update(_gateway_updates(key, body, section))
        store.set_user_config(user["username"], cfg)
        if visibility is not None:
            _apply_visibility(user["username"], key, visibility)
        return _my_platform_view(user, key)

    @app.post("/api/my/providers")
    def my_add_provider(
        body: dict[str, Any] = Body(...),
        user: dict[str, Any] = Depends(api_user),
    ) -> dict[str, Any]:
        """给当前普通用户新增一个供应商实例(写入其 user_configs)。"""
        user = _non_admin(user)
        extra = sorted(set(body) - {"type"})
        if extra:
            raise HTTPException(status_code=400, detail="未知字段: " + ", ".join(extra))
        ptype = body.get("type")
        if isinstance(ptype, str):
            ptype = canonical_platform_key(ptype)
        if not isinstance(ptype, str) or ptype not in PROVIDERS:
            raise HTTPException(status_code=400, detail=f"未知供应商类型: {ptype}")
        cfg = store.get_user_config(user["username"])
        platforms = cfg.setdefault("platforms", {})
        counters = cfg.get("instance_counters")
        if not isinstance(counters, dict):
            counters = {}
        new_key = next_instance_key(platforms, ptype, counters)
        n = instance_number(new_key)
        # 高水位计数器随删除保留,保证实例编号不复用
        counters[ptype] = n
        cfg["instance_counters"] = counters
        platforms[new_key] = {
            "enabled": False,
            "display_name": f"{DISPLAY_NAMES[ptype]} #{n}",
        }
        store.set_user_config(user["username"], cfg)
        return _my_platform_view(user, new_key)

    @app.delete("/api/my/platforms/{key}")
    def my_delete_provider(
        key: str,
        user: dict[str, Any] = Depends(api_user),
    ) -> dict[str, bool]:
        """删除自己的供应商实例,级联清理其共享行。"""
        user = _non_admin(user)
        key = canonical_platform_key(key)
        cfg = store.get_user_config(user["username"])
        _ensure_deletable(key, cfg.get("platforms", {}))
        cfg.get("platforms", {}).pop(key, None)
        store.set_user_config(user["username"], cfg)
        store.delete_platform_visibility(user["username"], key)
        return {"ok": True}

    @app.post("/api/my/import")
    def my_import(
        body: dict[str, Any] = Body(...),
        user: dict[str, Any] = Depends(api_user),
    ) -> dict[str, Any]:
        """普通用户整体导入 TOML 配置,替换自己在 history.db 的 user_configs。"""
        user = _non_admin(user)
        imported = _parse_import_body(body)
        store.set_user_config(user["username"], imported)
        return _import_summary(imported)

    # ---- 供应商配置 API(管理员) ----

    @app.get("/api/config")
    def config_get(admin: dict[str, Any] = Depends(api_admin)) -> dict[str, Any]:
        cfg = load_config()
        keys = _sorted_platform_keys(
            [*PROVIDERS, *(k for k in cfg.get("platforms", {})
                           if _platform_type(k) is not None)],
            get_platform_order(cfg),
        )
        vis = _visibility_view(admin["username"])
        return {
            "platforms": [
                {**_platform_view(key), "visibility": vis.get(
                    key, {"type": "private", "targets": []}
                )}
                for key in keys
            ]
        }

    @app.put("/api/config/platforms/{key}")
    def config_put(
        key: str,
        body: dict[str, Any] = Body(...),
        admin: dict[str, Any] = Depends(api_admin),
    ) -> dict[str, Any]:
        key = canonical_platform_key(key)
        _validate_platform_fields(key, body, allow_top_level_creds=True)
        ptype = _require_platform_type(key)
        visibility = _validate_visibility_body(body, admin["username"])
        current_section = (
            get_platform_config(load_config(), key)
            if "credential_slots" in body or "groups" in body
            else {}
        )
        updates: dict[str, Any] = {}
        if isinstance(body.get("enabled"), bool):
            updates["enabled"] = body["enabled"]
        display_name = body.get("display_name")
        # 全平台通用;留空 = 不修改;仅非空字符串写回
        if isinstance(display_name, str) and display_name.strip():
            updates["display_name"] = display_name.strip()
        if "max_balance" in body:
            updates["max_balance"] = body["max_balance"] or 0
        for field in CREDENTIAL_FIELDS[ptype]:
            value = body.get(field)
            # 留空 = 不修改;仅非空字符串写回
            if isinstance(value, str) and value.strip():
                updates[field] = value.strip()
        if "credential_slots" in body:
            try:
                updates["credentials"] = _validate_credential_slots(
                    body["credential_slots"], current_section, CREDENTIAL_FIELDS[ptype]
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        updates.update(_gateway_updates(key, body, current_section))
        if updates:
            # 单事务:credentials 数组与顶层凭证字段清除同一次原子落盘
            update_platform_config(
                key,
                updates,
                remove_fields=_slot_migrated_fields(ptype) if "credential_slots" in body else (),
            )
        if visibility is not None:
            _apply_visibility(admin["username"], key, visibility)
        return {
            **_platform_view(key),
            "visibility": _visibility_view(admin["username"]).get(
                key, {"type": "private", "targets": []}
            ),
        }

    @app.post("/api/config/providers")
    def config_add_provider(
        body: dict[str, Any] = Body(...),
        admin: dict[str, Any] = Depends(api_admin),
    ) -> dict[str, Any]:
        """新增一个管理员侧供应商实例(写入 config.toml)。"""
        extra = sorted(set(body) - {"type"})
        if extra:
            raise HTTPException(status_code=400, detail="未知字段: " + ", ".join(extra))
        ptype = body.get("type")
        if isinstance(ptype, str):
            ptype = canonical_platform_key(ptype)
        if not isinstance(ptype, str) or ptype not in PROVIDERS:
            raise HTTPException(status_code=400, detail=f"未知供应商类型: {ptype}")

        def _add_instance(cfg: dict[str, Any]) -> str:
            platforms = cfg.get("platforms")
            if not isinstance(platforms, dict):
                platforms = {}
                cfg["platforms"] = platforms
            counters = cfg.get("instance_counters")
            if not isinstance(counters, dict):
                counters = {}
                cfg["instance_counters"] = counters
            new_key = next_instance_key(platforms, ptype, counters)
            n = instance_number(new_key)
            # 高水位计数器随删除保留,保证实例编号不复用
            counters[ptype] = n
            platforms[new_key] = {
                "enabled": False,
                "display_name": f"{DISPLAY_NAMES[ptype]} #{n}",
            }
            return new_key

        _, new_key = mutate_config(_add_instance)
        return {
            **_platform_view(new_key),
            "visibility": {"type": "private", "targets": []},
        }

    @app.post("/api/config/import")
    def config_import(
        body: dict[str, Any] = Body(...),
        admin: dict[str, Any] = Depends(api_admin),
    ) -> dict[str, Any]:
        """管理员整体导入 TOML 配置,整体替换 config.toml(初始化/迁移语义)。"""
        imported = _parse_import_body(body)
        save_config(imported)
        return _import_summary(imported)

    @app.get("/api/config/export", dependencies=[Depends(api_admin)])
    def config_export() -> Response:
        """下载管理员配置的原始字节，保留注释、格式和凭证。"""
        try:
            content = config_path().read_bytes()
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="config.toml 不存在") from None
        except OSError:
            raise HTTPException(status_code=500, detail="无法读取 config.toml") from None
        return Response(
            content=content,
            media_type="application/toml; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="config.toml"'},
        )

    @app.delete("/api/config/platforms/{key}")
    def config_delete_provider(
        key: str,
        admin: dict[str, Any] = Depends(api_admin),
    ) -> dict[str, bool]:
        """删除管理员侧实例并级联清理其共享行。"""
        key = canonical_platform_key(key)
        _ensure_deletable(key, load_config().get("platforms", {}))
        remove_platform_config(key)
        store.delete_platform_visibility(admin["username"], key)
        return {"ok": True}

    @app.put("/api/config/order")
    def config_put_order(
        body: dict[str, Any] = Body(...),
        admin: dict[str, Any] = Depends(api_admin),
    ) -> dict[str, Any]:
        order = body.get("order")
        if not isinstance(order, list) or not all(isinstance(k, str) for k in order):
            raise HTTPException(status_code=400, detail="order 需为字符串数组")
        canonical_order = dict.fromkeys(canonical_platform_key(key) for key in order)
        known = [k for k in canonical_order if _platform_type(k) is not None]
        missing = [k for k in PROVIDERS if k not in known]
        full_order = known + missing
        set_platform_order(full_order)
        return {"order": full_order}

    return app
