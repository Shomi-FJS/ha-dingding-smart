"""将真实用户密码/刷卡开锁事件推送到局域网小爱音箱（LockEventServer）。

接口说明见 D:/a/mico-ha/home-assistant/lock-event-api.md：
POST http://192.168.1.2:8765/lock-event
只转发用户密码开锁与刷卡开锁；App 远程开锁、巴法云/HA API/门铃自动开锁等
远程开锁事件会被过滤或抑制，避免音箱误播报。
"""
import asyncio
import logging
import time
from typing import Any, Dict, Optional, Tuple

import aiohttp

_LOGGER = logging.getLogger(__name__)

# 局域网小爱音箱内的门锁事件接收服务
MICO_LOCK_EVENT_URL = "http://192.168.1.2:8765/lock-event"
# 只允许用户密码开锁 / 刷卡开锁触发播报
MICO_LOCK_EVENT_METHODS = ("password", "card")
# 接收端读超时 5 秒（与接口文档一致）
MICO_LOCK_EVENT_TIMEOUT = 5.0
# 建连超时：音箱在同一局域网，正常应在百毫秒内完成连接
MICO_LOCK_EVENT_CONNECT_TIMEOUT = 1.5
# 建连类瞬时失败的重试次数与退避（秒）
MICO_LOCK_EVENT_MAX_ATTEMPTS = 3
MICO_LOCK_EVENT_RETRY_DELAYS = (0.15, 0.4)
# 本集成发起的远程开锁（巴法云 / HA API / 门铃自动开锁）后的抑制窗口（秒）。
# 远程开锁事件本身会按 method=app_remote 过滤，这里只需覆盖命令下发到云端回推的短暂窗口。
REMOTE_UNLOCK_SUPPRESS_SECONDS = 5.0
# 同一事件重复推送去重窗口（秒）
EVENT_DEDUPE_SECONDS = 60.0
# 去重缓存最多保留条目
_DEDUPE_CACHE_MAX = 100


def _normalize_ts(raw: Any) -> int:
    """将推送时间戳统一为 epoch 秒；无效或设备相对秒数则使用当前时间"""
    try:
        ts = int(raw or 0)
    except (TypeError, ValueError):
        ts = 0
    if ts > 10**12:
        ts //= 1000
    if ts <= 1_000_000_000:
        return int(time.time())
    return ts


def build_mico_lock_event_payload(event_data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """根据 HA 开锁事件构造 LockEventServer 请求体。

    仅接受 `is_unlock=True` 且 `method` 为 `password` 或 `card` 的事件；
    App 远程开锁（app_remote）、遥控开锁（remote）、临时密码、指纹、人脸、
    门内开锁等一律返回 None。
    """
    if not isinstance(event_data, dict) or not event_data.get("is_unlock"):
        return None

    method = str(event_data.get("method") or "").strip().lower()
    if method not in MICO_LOCK_EVENT_METHODS:
        return None

    uid = str(event_data.get("uid") or "")
    lock_name = str(event_data.get("name") or "").strip()
    lock = lock_name or uid or "lock"
    summary = str(
        event_data.get("summary")
        or event_data.get("method_name")
        or event_data.get("message")
        or method
    )
    return {
        "state": "unlocked",
        "method": method,
        "lock": lock,
        "ts": _normalize_ts(event_data.get("time_stamp")),
        "event": "unlock",
        "message": summary,
    }


class MicoLockEventNotifier:
    """带远程开锁抑制、重复事件去重与瞬时失败重试的小爱音箱推送器"""

    def __init__(self, hass, url: str = MICO_LOCK_EVENT_URL):
        self.hass = hass
        self.url = url
        self._remote_unlock_marks: Dict[str, float] = {}
        self._recent_events: Dict[str, float] = {}
        # 正在发送中的事件 key，避免同一事件重复调度；发送失败会释放
        self._pending_events: Dict[str, float] = {}
        # 复用一个 ClientSession，避免每次推送都重建连接器/DNS 解析器
        self._session: Optional[aiohttp.ClientSession] = None

    def mark_remote_unlock(self, uid: Optional[str] = None, source: str = "ha") -> None:
        """记录本集成发起的远程开锁，短时间内忽略可能被误判为密码/刷卡的推送。

        巴法云开锁、外部 API 调用 `lock.unlock`、门铃唤醒自动开锁等都会先走到
        DingDingLock.async_unlock / _execute_channel_a_unlock，由它们统一打标。
        """
        key = str(uid or "*")
        self._remote_unlock_marks[key] = time.monotonic()
        _LOGGER.debug("标记远程开锁抑制窗口: uid=%s source=%s", key, source)

    def _is_suppressed_by_remote(self, uid: str, now: float) -> bool:
        for key in (uid, "*"):
            mark = self._remote_unlock_marks.get(key)
            if mark is not None and now - mark <= REMOTE_UNLOCK_SUPPRESS_SECONDS:
                return True
        return False

    @staticmethod
    def _dedupe_key(event_data: Dict[str, Any]) -> str:
        guid = str(event_data.get("event_guid") or "").strip()
        if guid:
            return f"guid:{guid}"
        try:
            ts = int(event_data.get("time_stamp") or 0)
        except (TypeError, ValueError):
            ts = 0
        if ts > 0:
            method = str(event_data.get("method") or "").strip().lower()
            uid = str(event_data.get("uid") or "")
            return f"ts:{uid}:{method}:{ts}"
        return ""

    def _prune(self, now: float) -> None:
        cutoff = now - max(REMOTE_UNLOCK_SUPPRESS_SECONDS, EVENT_DEDUPE_SECONDS) - 1
        for store in (self._remote_unlock_marks, self._recent_events, self._pending_events):
            for key, mark in list(store.items()):
                if mark < cutoff:
                    store.pop(key, None)

    def should_push(
        self, event_data: Dict[str, Any], now: Optional[float] = None
    ) -> Tuple[bool, str]:
        """判断事件是否需要推送，返回 (是否推送, 原因)"""
        if not isinstance(event_data, dict) or not event_data.get("is_unlock"):
            return False, "not_unlock"

        method = str(event_data.get("method") or "").strip().lower()
        if method not in MICO_LOCK_EVENT_METHODS:
            return False, f"method:{method or 'unknown'}"

        now = time.monotonic() if now is None else now
        self._prune(now)

        uid = str(event_data.get("uid") or "")
        if self._is_suppressed_by_remote(uid, now):
            return False, "remote_unlock_window"

        key = self._dedupe_key(event_data)
        if key:
            last = self._recent_events.get(key)
            if last is not None and now - last <= EVENT_DEDUPE_SECONDS:
                return False, "duplicate"
            pending = self._pending_events.get(key)
            if pending is not None and now - pending <= EVENT_DEDUPE_SECONDS:
                return False, "duplicate"

        return True, ""

    def _remember(self, key: str, now: float) -> None:
        if not key:
            return
        self._recent_events[key] = now
        if len(self._recent_events) > _DEDUPE_CACHE_MAX:
            # 丢弃最早的一半，避免长期运行无限增长
            ordered = sorted(self._recent_events.items(), key=lambda item: item[1])
            for old_key, _ in ordered[: len(ordered) // 2]:
                self._recent_events.pop(old_key, None)

    def push_unlock_event(self, event_data: Dict[str, Any]) -> bool:
        """立即异步推送一条开锁事件（在 HA 事件循环中调用）"""
        ok, reason = self.should_push(event_data)
        if not ok:
            if reason in ("remote_unlock_window", "duplicate"):
                _LOGGER.info(
                    "跳过小爱音箱播报: reason=%s uid=%s method=%s summary=%s",
                    reason,
                    event_data.get("uid"),
                    event_data.get("method"),
                    event_data.get("summary"),
                )
            return False

        payload = build_mico_lock_event_payload(event_data)
        if payload is None:
            return False

        key = self._dedupe_key(event_data)
        if key:
            self._pending_events[key] = time.monotonic()
        _LOGGER.info(
            "推送开锁事件到小爱音箱: method=%s lock=%s ts=%s summary=%s",
            payload["method"],
            payload["lock"],
            payload["ts"],
            payload.get("message"),
        )
        try:
            self.hass.async_create_task(self._async_push(payload, key))
        except Exception as err:  # pragma: no cover - 事件循环关闭等兜底
            if key:
                self._pending_events.pop(key, None)
            _LOGGER.warning("调度小爱音箱推送任务失败: %s", err)
            return False
        return True

    async def _async_push(self, payload: Dict[str, Any], key: str) -> None:
        """执行单次推送并在成功后写去重缓存，失败时释放 pending 允许重试/回推"""
        success = False
        try:
            success = await self._async_post(payload)
        except Exception as err:  # pragma: no cover - _async_post 已有兜底
            _LOGGER.warning("推送开锁事件到小爱音箱异常: %s", err)
        finally:
            if key:
                self._pending_events.pop(key, None)
            if success and key:
                self._remember(key, time.monotonic())

    async def _get_session(self) -> aiohttp.ClientSession:
        """获取可复用的 HTTP 会话"""
        session = self._session
        if session is None or getattr(session, "closed", False):
            session = aiohttp.ClientSession()
            self._session = session
        return session

    async def async_close(self) -> None:
        """关闭推送会话（集成卸载时调用）"""
        session = self._session
        self._session = None
        if session is None:
            return
        close = getattr(session, "close", None)
        if callable(close) and not getattr(session, "closed", False):
            try:
                await close()
            except Exception as err:  # pragma: no cover - 关闭兜底
                _LOGGER.debug("关闭小爱音箱推送会话失败: %s", err)

    async def _async_post(self, payload: Dict[str, Any]) -> bool:
        """发送事件；仅在请求尚未送达的建连类失败时快速重试，避免重复播报"""
        session = await self._get_session()
        timeout = aiohttp.ClientTimeout(
            total=MICO_LOCK_EVENT_TIMEOUT,
            connect=MICO_LOCK_EVENT_CONNECT_TIMEOUT,
            sock_connect=MICO_LOCK_EVENT_CONNECT_TIMEOUT,
            sock_read=MICO_LOCK_EVENT_TIMEOUT,
        )
        connector_errors = tuple(
            cls
            for cls in (
                getattr(aiohttp, "ClientConnectorError", None),
                getattr(aiohttp, "ConnectionTimeoutError", None),
            )
            if isinstance(cls, type)
        )
        attempts = MICO_LOCK_EVENT_MAX_ATTEMPTS
        for attempt in range(1, attempts + 1):
            try:
                async with session.post(self.url, json=payload, timeout=timeout) as resp:
                    status = resp.status
                    body = await resp.text()
                if 200 <= status < 300:
                    _LOGGER.info(
                        "小爱音箱已接收开锁事件: HTTP %s %s",
                        status,
                        body[:200],
                    )
                    return True
                if status >= 500 and attempt < attempts:
                    _LOGGER.warning(
                        "小爱音箱返回异常状态 HTTP %s，准备重试 (%s/%s)",
                        status,
                        attempt,
                        attempts,
                    )
                else:
                    _LOGGER.warning(
                        "小爱音箱返回异常状态: HTTP %s %s",
                        status,
                        body[:200],
                    )
                    return False
            except connector_errors as err:
                if attempt < attempts:
                    _LOGGER.warning(
                        "连接小爱音箱失败，准备重试 (%s/%s): %s",
                        attempt,
                        attempts,
                        err,
                    )
                else:
                    _LOGGER.warning(
                        "推送开锁事件到小爱音箱失败 (%s次): %s (%s)",
                        attempts,
                        err,
                        self.url,
                    )
                    return False
            except asyncio.TimeoutError:
                # 请求可能已送达音箱（例如响应超时），不盲目重试以免播报两次
                _LOGGER.warning(
                    "推送开锁事件到小爱音箱超时 (%ss): %s",
                    MICO_LOCK_EVENT_TIMEOUT,
                    self.url,
                )
                return False
            except aiohttp.ClientError as err:
                _LOGGER.warning("推送开锁事件到小爱音箱失败: %s (%s)", err, self.url)
                return False
            except Exception as err:  # pragma: no cover - 防御性兜底
                _LOGGER.warning("推送开锁事件到小爱音箱异常: %s (%s)", err, self.url)
                return False

            # 仅 HTTP 5xx / 建连失败走到这里；短暂退避后重试
            delay = MICO_LOCK_EVENT_RETRY_DELAYS[
                min(attempt - 1, len(MICO_LOCK_EVENT_RETRY_DELAYS) - 1)
            ]
            await asyncio.sleep(delay)
        return False