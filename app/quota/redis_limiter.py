"""R010 B：基于 Redis 的跨进程模型短时限流与在途并发控制。

设计要点：
1. 跨进程共享：API 多进程与独立资料 worker 共用同一 Redis 实例，通过 Lua 脚本原子维护
   两个独立通道（``chat`` / ``material``）的在途并发槽位与滑动窗口短时 RPM 限流；
2. 通道隔离：资料生成占满 ``material`` 并发或短时 RPM 时，普通聊天 ``chat`` 通道不受影响；
3. 防进程崩溃泄漏：在途并发使用带过期时间戳（ms）的 ZSET 租约，执行期间后台续期，
   进程异常退出后到期自动被下一次获取清理；
4. 故障显式反馈（Fail-Closed）：配置启用 Redis 但 Redis 不可用/超时/断线时，抛出
   ``ModelLimiterUnavailableError``（503），不静默放开无限制并发，且不影响查卷、下载、历史回看。
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
import logging
import time
from typing import Any, Literal
import uuid

from app.quota.concurrency import normalize_lane
from app.quota.errors import ModelBusyError, ModelLimiterUnavailableError

Lane = Literal["chat", "material"]

logger = logging.getLogger(__name__)

# KEYS[1] = inflight zset, KEYS[2] = rpm zset
# ARGV[1] = now_ms, ARGV[2] = lease_ttl_ms, ARGV[3] = max_inflight,
# ARGV[4] = rpm_window_ms, ARGV[5] = max_rpm, ARGV[6] = token
_ACQUIRE_LUA = """
local inflight_key = KEYS[1]
local rpm_key = KEYS[2]
local now_ms = tonumber(ARGV[1])
local lease_ttl_ms = tonumber(ARGV[2])
local max_inflight = tonumber(ARGV[3])
local rpm_window_ms = tonumber(ARGV[4])
local max_rpm = tonumber(ARGV[5])
local token = ARGV[6]

redis.call('ZREMRANGEBYSCORE', inflight_key, '-inf', now_ms)
local inflight = redis.call('ZCARD', inflight_key)
if inflight >= max_inflight then
    return {0, 'concurrency', inflight}
end

if max_rpm > 0 then
    local cutoff = now_ms - rpm_window_ms
    redis.call('ZREMRANGEBYSCORE', rpm_key, '-inf', cutoff)
    local rpm_count = redis.call('ZCARD', rpm_key)
    if rpm_count >= max_rpm then
        return {0, 'rate_limit', rpm_count}
    end
end

redis.call('ZADD', inflight_key, now_ms + lease_ttl_ms, token)
redis.call('PEXPIRE', inflight_key, math.max(lease_ttl_ms * 2, 10000))

if max_rpm > 0 then
    redis.call('ZADD', rpm_key, now_ms, token)
    redis.call('PEXPIRE', rpm_key, math.max(rpm_window_ms * 2, 10000))
end

return {1, 'ok', inflight + 1}
"""

# KEYS[1] = inflight zset
# ARGV[1] = new_expire_ms, ARGV[2] = token, ARGV[3] = key_ttl_ms, ARGV[4] = now_ms
# 仅当槽位存在且尚未到期（score > now_ms）时允许续期，拒绝复活已过期但尚未被清理的旧槽位。
_RENEW_LUA = """
local inflight_key = KEYS[1]
local new_expire_ms = tonumber(ARGV[1])
local token = ARGV[2]
local key_ttl_ms = tonumber(ARGV[3])
local now_ms = tonumber(ARGV[4])
local current_score = redis.call('ZSCORE', inflight_key, token)
if current_score and tonumber(current_score) > now_ms then
    redis.call('ZADD', inflight_key, new_expire_ms, token)
    redis.call('PEXPIRE', inflight_key, math.max(key_ttl_ms, 10000))
    return 1
end
return 0
"""

# KEYS[1] = inflight zset, ARGV[1] = token
_RELEASE_LUA = """
return redis.call('ZREM', KEYS[1], ARGV[1])
"""


class RedisConcurrencyPermit:
    """单次 Redis 跨进程并发许可，支持异步/同步幂等归还与失租实时通知。"""

    def __init__(
        self,
        limiter: "RedisModelLimiter",
        *,
        lane: Lane,
        token: str,
        renew_task: asyncio.Task[None] | None = None,
    ) -> None:
        self._limiter = limiter
        self._lane = lane
        self._token = token
        self._renew_task = renew_task
        self._released = False
        self._lost = False
        self._lost_reason: str | None = None
        self._lost_event = asyncio.Event()

    def _attach_renew_task(self, task: asyncio.Task[None]) -> None:
        self._renew_task = task

    @property
    def lane(self) -> Lane:
        return self._lane

    @property
    def token(self) -> str:
        return self._token

    @property
    def is_lost(self) -> bool:
        return self._lost

    @property
    def lost_reason(self) -> str | None:
        return self._lost_reason

    @property
    def lost_event(self) -> asyncio.Event:
        return self._lost_event

    async def wait_lost(self) -> None:
        await self._lost_event.wait()

    def lost_error(self) -> ModelLimiterUnavailableError:
        return ModelLimiterUnavailableError(
            "模型并发租约已失效，本次请求已安全中止，请稍后重试；查卷、下载和历史回看仍可正常使用。"
        )

    def _mark_lost(self, reason: str) -> None:
        if self._released or self._lost:
            return
        self._lost = True
        self._lost_reason = reason
        self._lost_event.set()

    async def arelease(self) -> None:
        if self._released:
            return
        self._released = True
        if self._renew_task is not None:
            self._renew_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._renew_task
        if not self._lost:
            await self._limiter._release_token(self._lane, self._token)

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        if self._renew_task is not None:
            self._renew_task.cancel()
        if self._lost:
            return
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self._limiter._release_token(self._lane, self._token))
        except RuntimeError:
            pass


class RedisModelLimiter:
    """基于 Redis 的跨进程模型限流与并发通道控制器。"""

    def __init__(
        self,
        *,
        redis_url: str | None,
        chat_limit: int = 8,
        material_limit: int = 2,
        chat_wait_seconds: float = 10.0,
        material_wait_seconds: float = 15.0,
        chat_rpm: int = 120,
        material_rpm: int = 30,
        rpm_window_seconds: float = 60.0,
        lease_ttl_seconds: float = 60.0,
        key_prefix: str = "hhu:r010",
        socket_timeout: float = 2.0,
        config_error: str | None = None,
    ) -> None:
        self._redis_url = redis_url
        self._config_error = config_error
        self._key_prefix = key_prefix.rstrip(":")
        self._lease_ttl_ms = max(300, int(lease_ttl_seconds * 1000))
        self._rpm_window_ms = max(1000, int(rpm_window_seconds * 1000))
        self._socket_timeout = max(0.2, float(socket_timeout))
        self._lanes: dict[Lane, dict[str, Any]] = {
            "chat": {
                "limit": max(1, int(chat_limit)),
                "wait_seconds": max(0.0, float(chat_wait_seconds)),
                "rpm": max(0, int(chat_rpm)),
                "max_in_flight": 0,
            },
            "material": {
                "limit": max(1, int(material_limit)),
                "wait_seconds": max(0.0, float(material_wait_seconds)),
                "rpm": max(0, int(material_rpm)),
                "max_in_flight": 0,
            },
        }
        self._client: Any | None = None
        self._client_loop: asyncio.AbstractEventLoop | None = None

    @classmethod
    def from_configs(cls, redis_cfg: Any, conc_cfg: Any) -> "RedisModelLimiter":
        return cls(
            redis_url=redis_cfg.redis_url,
            chat_limit=conc_cfg.chat_limit,
            material_limit=conc_cfg.material_limit,
            chat_wait_seconds=conc_cfg.chat_wait_seconds,
            material_wait_seconds=conc_cfg.material_wait_seconds,
            chat_rpm=redis_cfg.chat_rpm,
            material_rpm=redis_cfg.material_rpm,
            rpm_window_seconds=redis_cfg.rpm_window_seconds,
            lease_ttl_seconds=redis_cfg.lease_ttl_seconds,
            key_prefix=redis_cfg.key_prefix,
            socket_timeout=redis_cfg.socket_timeout_seconds,
            config_error=redis_cfg.error,
        )

    def _keys(self, lane: Lane) -> tuple[str, str]:
        return (
            f"{self._key_prefix}:inflight:{lane}",
            f"{self._key_prefix}:rpm:{lane}",
        )

    def _get_client(self) -> Any:
        if self._config_error:
            raise ModelLimiterUnavailableError(
                f"模型限流配置无效，模型入口暂不可用；查卷、下载和历史回看仍可正常使用。"
            )
        if not self._redis_url:
            raise ModelLimiterUnavailableError()
        import redis.asyncio as aioredis

        loop = asyncio.get_running_loop()
        if self._client is None or self._client_loop is not loop:
            self._client = aioredis.from_url(
                self._redis_url,
                socket_connect_timeout=self._socket_timeout,
                socket_timeout=self._socket_timeout,
                decode_responses=True,
            )
            self._client_loop = loop
        return self._client

    async def ping(self) -> bool:
        try:
            client = self._get_client()
            return bool(await client.ping())
        except Exception:
            return False

    async def acquire(self, lane: str | None) -> RedisConcurrencyPermit:
        target = normalize_lane(lane)
        cfg = self._lanes[target]
        inflight_key, rpm_key = self._keys(target)
        token = f"{uuid.uuid4().hex}"
        deadline = time.monotonic() + float(cfg["wait_seconds"])
        last_reason = "concurrency"

        while True:
            now_ms = int(time.time() * 1000)
            try:
                client = self._get_client()
                res = await client.eval(
                    _ACQUIRE_LUA,
                    2,
                    inflight_key,
                    rpm_key,
                    now_ms,
                    self._lease_ttl_ms,
                    cfg["limit"],
                    self._rpm_window_ms,
                    cfg["rpm"],
                    token,
                )
            except ModelLimiterUnavailableError:
                raise
            except Exception as exc:
                logger.warning("Redis 限流执行失败（lane=%s）：%s", target, type(exc).__name__)
                raise ModelLimiterUnavailableError() from exc

            granted = int(res[0]) == 1
            reason = str(res[1])
            count = int(res[2])
            if granted:
                if count > cfg["max_in_flight"]:
                    cfg["max_in_flight"] = count
                lease_ttl_s = self._lease_ttl_ms / 1000.0
                permit = RedisConcurrencyPermit(self, lane=target, token=token)
                renew_task = asyncio.create_task(
                    self._renew_loop(
                        target,
                        token,
                        permit,
                        lease_deadline=time.monotonic() + lease_ttl_s,
                    )
                )
                permit._attach_renew_task(renew_task)
                return permit

            last_reason = reason
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ModelBusyError(target, reason=last_reason)
            await asyncio.sleep(min(0.05, remaining))

    async def _renew_loop(
        self,
        lane: Lane,
        token: str,
        permit: RedisConcurrencyPermit,
        *,
        lease_deadline: float,
    ) -> None:
        lease_ttl_s = self._lease_ttl_ms / 1000.0
        interval = max(0.05, min(lease_ttl_s / 3.0, 20.0))
        retry_delay = min(0.1, interval)
        inflight_key, _ = self._keys(lane)
        next_sleep = interval

        while not permit._released:
            remaining_before_sleep = lease_deadline - time.monotonic()
            if remaining_before_sleep <= 0:
                logger.warning(
                    "Redis 并发许可已超过租约期限，中止在途请求（lane=%s）", lane
                )
                permit._mark_lost("lease_expired")
                return
            await asyncio.sleep(min(next_sleep, remaining_before_sleep))
            if permit._released:
                return
            call_started_mono = time.monotonic()
            remaining_for_io = lease_deadline - call_started_mono
            if remaining_for_io <= 0:
                logger.warning(
                    "Redis 并发许可已超过租约期限，中止在途请求（lane=%s）", lane
                )
                permit._mark_lost("lease_expired")
                return
            try:
                client = self._get_client()
                now_ms = int(time.time() * 1000)
                renewed = await asyncio.wait_for(
                    client.eval(
                        _RENEW_LUA,
                        1,
                        inflight_key,
                        now_ms + self._lease_ttl_ms,
                        token,
                        self._lease_ttl_ms * 2,
                        now_ms,
                    ),
                    timeout=remaining_for_io,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                remaining = lease_deadline - time.monotonic()
                if remaining <= 0:
                    logger.warning(
                        "Redis 并发许可续租失败或超时且已超租约期限（lane=%s, err=%s）",
                        lane,
                        type(exc).__name__,
                    )
                    permit._mark_lost("lease_expired")
                    return
                logger.warning(
                    "Redis 并发许可续租瞬时失败，将在租约期内重试（lane=%s, err=%s, remaining=%.2fs）",
                    lane,
                    type(exc).__name__,
                    remaining,
                )
                next_sleep = min(retry_delay, remaining)
                retry_delay = min(retry_delay * 2.0, interval)
                continue

            if time.monotonic() >= lease_deadline:
                logger.warning(
                    "Redis 并发许可续租回复已超过租约期限，按失租处理（lane=%s）", lane
                )
                permit._mark_lost("lease_expired")
                return

            if int(renewed or 0) != 1:
                # 槽位已从 Redis 消失或已过期（score <= now_ms），绝不重新 ZADD，立即标记失租。
                logger.warning(
                    "Redis 并发许可槽位已不存在或已过期，中止在途请求（lane=%s）", lane
                )
                permit._mark_lost("lease_missing")
                return

            lease_deadline = call_started_mono + lease_ttl_s
            retry_delay = min(0.1, interval)
            next_sleep = interval

    async def _release_token(self, lane: Lane, token: str) -> None:
        inflight_key, _ = self._keys(lane)
        try:
            client = self._get_client()
            await client.eval(_RELEASE_LUA, 1, inflight_key, token)
        except Exception:
            logger.debug("Redis 归还并发槽失败（将由 TTL 自动过期回收）", exc_info=True)

    async def current_in_flight(self, lane: str | None) -> int:
        target = normalize_lane(lane)
        inflight_key, _ = self._keys(target)
        client = self._get_client()
        now_ms = int(time.time() * 1000)
        await client.zremrangebyscore(inflight_key, "-inf", now_ms)
        return int(await client.zcard(inflight_key))

    def snapshot(self) -> dict[str, dict[str, int | float | str]]:
        return {
            lane: {
                "backend": "redis",
                "limit": cfg["limit"],
                "wait_seconds": cfg["wait_seconds"],
                "rpm": cfg["rpm"],
                "max_in_flight": cfg["max_in_flight"],
            }
            for lane, cfg in self._lanes.items()
        }

    async def aclose(self) -> None:
        if self._client is not None:
            try:
                await self._client.aclose()
            except Exception:
                pass
            finally:
                self._client = None
                self._client_loop = None
