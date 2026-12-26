"""叮叮智能 - 门锁实体"""
import logging
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from homeassistant.components.lock import LockEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, Event, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import (
    DOMAIN,
    DingDingCoordinator,
    EVENT_DOOR_CALL,
    EVENT_DOOR_LOCK,
    EVENT_DOOR_UNLOCK,
)
from .entity import DingDingEntity
from .event_rules import UNLOCK_METHOD_NAMES

_LOGGER = logging.getLogger(__name__)

# 按下开锁后保持"正在开锁"等待门铃唤醒的最长时间（秒）
UNLOCKING_TIMEOUT = 60
# 门铃按响后的唤醒在线窗口（秒）：此窗口内点开锁失败时用通道A立刻开门
DOORBELL_WAKE_WINDOW = 60
# 真实开锁成功后保持"已开启"状态，自动恢复"已关闭"的延迟时间（秒）
AUTO_LOCK_DELAY = 15


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """设置门锁实体"""
    coordinator: DingDingCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    devices = coordinator.devices

    entities = []

    for device in devices:
        uid = device.get("uid", "")
        name = device.get("name", f"设备 {uid}")
        entities.append(DingDingLock(coordinator, uid, name))

    if not entities:
        _LOGGER.warning("未找到设备，未创建门锁实体")

    async_add_entities(entities)


class DingDingLock(DingDingEntity, LockEntity):
    """叮叮智能门锁实体"""

    def __init__(self, coordinator: DingDingCoordinator, uid: str, name: str) -> None:
        """初始化门锁实体"""
        super().__init__(coordinator, uid, name)
        self._attr_unique_id = f"{DOMAIN}_{uid}_lock"
        self._attr_name = f"{name} 门锁"
        self._is_locked = True
        self._is_unlocking = False
        self._armed_for_doorbell = False
        self._armed_until: Optional[datetime] = None
        self._unlocking_via_doorbell = False
        self._last_door_call_time: Optional[datetime] = None
        self._last_unlock_time: Optional[datetime] = None
        self._last_unlock_method: Optional[str] = None
        self._last_unlock_message: Optional[str] = None
        self._last_unlock_alert: Optional[str] = None
        self._last_unlock_extra: Dict[str, Any] = {}
        self._cancel_timer = None

    @property
    def is_locked(self) -> bool:
        """返回门锁是否已锁定"""
        return self._is_locked

    @property
    def is_unlocking(self) -> bool:
        """返回门锁是否正在开锁（HomeKit 显示为“正在解锁…”）"""
        return self._is_unlocking

    def _cancel_active_timer(self) -> None:
        if self._cancel_timer:
            self._cancel_timer.cancel()
            self._cancel_timer = None

    def _mark_remote_unlock(self, source: str) -> None:
        """标记即将由本集成发起的远程开锁，避免小爱音箱把远程开锁误播报为密码/刷卡"""
        listener = getattr(self.coordinator, "push_listener", None)
        marker = getattr(listener, "mark_remote_unlock", None)
        if callable(marker):
            try:
                marker(self._uid, source)
            except Exception as err:  # pragma: no cover - 防御性兜底
                _LOGGER.debug("门锁 %s 标记远程开锁失败: %s", self._name, err)

    @callback
    def _mark_unlocked(
        self,
        method_display: str,
        message: str = "",
        alert: str = "",
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        """标记门锁已真实开锁，并在 15 秒后自动恢复为已关闭"""
        self._cancel_active_timer()
        self._is_unlocking = False
        self._is_locked = False
        self._armed_for_doorbell = False
        self._armed_until = None
        self._last_unlock_time = datetime.now()
        self._last_unlock_method = method_display
        self._last_unlock_message = message
        self._last_unlock_alert = alert
        self._last_unlock_extra = dict(extra or {})
        self.async_write_ha_state()

        self._cancel_timer = self.hass.loop.call_later(AUTO_LOCK_DELAY, self._auto_lock)

    @callback
    def _handle_door_unlock_event(self, event: Event) -> None:
        """处理云端真实开门事件（含用户密码开锁、刷卡开锁等）"""
        if event.data.get("uid") != self._uid:
            return

        method = event.data.get("method", "unknown")
        message = event.data.get("message", "")
        alert = event.data.get("alert", "")
        method_name = event.data.get("method_name") or UNLOCK_METHOD_NAMES.get(method, method)
        user_name = event.data.get("user_name", "")

        _LOGGER.info(
            "门锁 %s 收到开锁事件: method=%s (%s), user=%s, message=%s, alert=%s",
            self._name,
            method,
            method_name,
            user_name,
            message,
            alert,
        )
        self._mark_unlocked(
            method_name,
            message,
            alert,
            extra={
                "method": method,
                "method_name": method_name,
                "user_name": user_name,
                "event_device": event.data.get("event_device", ""),
                "event_type": event.data.get("event_type", ""),
                "content": event.data.get("content", ""),
                "push_type": event.data.get("push_type", ""),
                "event_guid": event.data.get("event_guid", ""),
                "time_stamp": event.data.get("time_stamp", 0),
            },
        )

    @callback
    def _handle_door_lock_event(self, event: Event) -> None:
        """处理云端关锁事件（若设备固件支持上报）"""
        if event.data.get("uid") != self._uid:
            return

        _LOGGER.info("门锁 %s 收到关锁事件，立即恢复为已锁定", self._name)
        self._cancel_active_timer()
        self._is_unlocking = False
        self._is_locked = True
        self._armed_for_doorbell = False
        self._armed_until = None
        self.async_write_ha_state()

    @callback
    def _handle_door_call_event(self, event: Event) -> None:
        """处理门铃呼叫事件：记录唤醒时间；若正在等待门铃开锁，则自动执行云端开锁"""
        if event.data.get("uid") != self._uid:
            return

        self._last_door_call_time = datetime.now()

        if not self._armed_for_doorbell:
            return

        if self._unlocking_via_doorbell:
            _LOGGER.debug("门锁 %s 正在执行门铃自动开锁，忽略重复呼叫事件", self._name)
            return

        _LOGGER.info(
            "门锁 %s 在正在开锁等待期内收到门铃呼叫，立即执行远程开锁",
            self._name,
        )
        self._cancel_active_timer()
        self._armed_for_doorbell = False
        self._armed_until = None
        self._is_unlocking = True
        self._is_locked = True
        self._unlocking_via_doorbell = True
        self.async_write_ha_state()

        self.hass.async_create_task(self._execute_channel_a_unlock())

    async def _execute_channel_a_unlock(self) -> None:
        """门铃唤醒后执行远程开锁：优先云端 HTTP 开锁，失败再走通道A (IVIEWSAVAPIs TLS:11201)"""
        self._mark_remote_unlock("doorbell_auto")
        try:
            ok, msg = await self.coordinator.api.unlock_device_via_http(self._uid)
            if not ok:
                _LOGGER.warning(
                    "门锁 %s 门铃唤醒后云端 HTTP 开锁失败 (%s)，改用通道A", self._name, msg
                )
                ok, msg = await self.coordinator.api.unlock_device_via_iot(self._uid)
            if not self._is_unlocking:
                return
            if ok:
                _LOGGER.info("门锁 %s 门铃触发自动开锁成功: %s", self._name, msg)
                self._last_door_call_time = None
                self._mark_unlocked("门铃自动开锁", msg, "门铃唤醒自动开锁")
                self._mark_remote_unlock("doorbell_auto_success")
                self.coordinator.schedule_refresh()
            else:
                _LOGGER.error("门锁 %s 门铃触发自动开锁失败: %s", self._name, msg)
                self._cancel_active_timer()
                self._is_unlocking = False
                self._is_locked = True
                self.async_write_ha_state()
        finally:
            self._unlocking_via_doorbell = False

    @callback
    def _auto_lock(self) -> None:
        """超时或自动恢复为已锁定状态"""
        was_waiting = self._is_unlocking or self._armed_for_doorbell
        self._is_unlocking = False
        self._is_locked = True
        self._armed_for_doorbell = False
        self._armed_until = None
        self._cancel_timer = None
        if was_waiting:
            _LOGGER.info(
                "门锁 %s 正在开锁等待超时（%d秒内未收到门铃），恢复为已锁定",
                self._name,
                UNLOCKING_TIMEOUT,
            )
        else:
            _LOGGER.info("门锁 %s 开锁 %d 秒后自动恢复为已锁定", self._name, AUTO_LOCK_DELAY)
        self.async_write_ha_state()

    @callback
    def _handle_coordinator_update(self) -> None:
        """处理协调器更新"""
        self.async_write_ha_state()

    async def async_lock(self, **kwargs: Any) -> None:
        """上锁（同时取消正在开锁的等待状态）"""
        self._cancel_active_timer()
        self._is_unlocking = False
        self._is_locked = True
        self._armed_for_doorbell = False
        self._armed_until = None
        _LOGGER.info("门锁 %s 手动设置为已锁定状态", self._name)
        self.async_write_ha_state()

    @callback
    def _enter_waiting_for_doorbell(self) -> None:
        """进入 60 秒正在开锁状态，等待门铃唤醒后自动执行云端开锁"""
        self._cancel_active_timer()
        self._is_unlocking = True
        self._is_locked = True
        self._armed_for_doorbell = True
        self._armed_until = datetime.now() + timedelta(seconds=UNLOCKING_TIMEOUT)
        self._cancel_timer = self.hass.loop.call_later(
            UNLOCKING_TIMEOUT, self._auto_lock
        )

        _LOGGER.info(
            "门锁 %s 进入正在开锁状态（%d秒内收到门铃将自动云端开锁）",
            self._name,
            UNLOCKING_TIMEOUT,
        )
        self.async_write_ha_state()

    async def async_unlock(self, **kwargs: Any) -> None:
        """开锁：优先走官方 App 同款云端 HTTP 开锁接口 (v1/api/app/open/lock)；
        失败时若刚收到门铃唤醒则尝试通道A，否则保持正在开锁状态等待门铃最多 60 秒"""
        now = datetime.now()
        recently_called = (
            self._last_door_call_time is not None
            and (now - self._last_door_call_time).total_seconds() <= DOORBELL_WAKE_WINDOW
        )

        self._cancel_active_timer()
        self._armed_for_doorbell = False
        self._armed_until = None
        self._unlocking_via_doorbell = True
        self._is_unlocking = True
        self._is_locked = True
        self.async_write_ha_state()

        ok = False
        msg = ""
        # 巴法云开锁、HA/外部 API 调用 lock.unlock 都会走到这里：先打标抑制窗口
        self._mark_remote_unlock("ha_lock_unlock")
        try:
            ok, msg = await self.coordinator.api.unlock_device_via_http(self._uid)
            if not ok and recently_called:
                _LOGGER.warning(
                    "门锁 %s 云端 HTTP 开锁失败 (%s)，距上次门铃呼叫在 %d 秒内，尝试通道A立即开门",
                    self._name,
                    msg,
                    DOORBELL_WAKE_WINDOW,
                )
                ok, msg = await self.coordinator.api.unlock_device_via_iot(
                    self._uid, max_retries=2, retry_delay=0.8
                )
        finally:
            self._unlocking_via_doorbell = False

        if not self._is_unlocking:
            return

        if ok:
            _LOGGER.info("门锁 %s 远程开锁成功: %s", self._name, msg)
            self._last_door_call_time = None
            self._mark_unlocked("远程开锁", msg, "云端开锁")
            # 请求耗时后重新打标，确保云端稍后回推的远程开锁事件仍处于抑制窗口内
            self._mark_remote_unlock("ha_lock_unlock_success")
            self.coordinator.schedule_refresh()
            return

        _LOGGER.warning(
            "门锁 %s 远程开锁失败 (%s)，继续等待门铃唤醒（%d秒）",
            self._name,
            msg,
            UNLOCKING_TIMEOUT,
        )
        self._enter_waiting_for_doorbell()

    async def async_open(self, **kwargs: Any) -> None:
        """打开门锁"""
        await self.async_unlock(**kwargs)

    async def async_added_to_hass(self) -> None:
        """当实体添加到Home Assistant时注册事件监听"""
        await super().async_added_to_hass()
        self.async_on_remove(
            self.hass.bus.async_listen(EVENT_DOOR_UNLOCK, self._handle_door_unlock_event)
        )
        self.async_on_remove(
            self.hass.bus.async_listen(EVENT_DOOR_LOCK, self._handle_door_lock_event)
        )
        self.async_on_remove(
            self.hass.bus.async_listen(EVENT_DOOR_CALL, self._handle_door_call_event)
        )

    async def async_will_remove_from_hass(self) -> None:
        """当实体从Home Assistant移除时清理定时器"""
        self._cancel_active_timer()
        self._is_unlocking = False
        self._armed_for_doorbell = False
        self._armed_until = None
        await super().async_will_remove_from_hass()

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        """获取门锁额外属性"""
        device = self._get_device()
        attrs: Dict[str, Any] = {
            "uid": self._uid,
            "battery": device.get("battery"),
            "wifi_signal": device.get("rssi"),
            "online_type": device.get("online_type"),
            "waiting_for_doorbell": self._armed_for_doorbell,
        }
        if self._armed_until:
            attrs["waiting_until"] = self._armed_until.isoformat()
        if self._last_unlock_time:
            attrs["last_unlock_time"] = self._last_unlock_time.isoformat()
        if self._last_unlock_method:
            attrs["last_unlock_method"] = self._last_unlock_method
        if self._last_unlock_message:
            attrs["last_unlock_message"] = self._last_unlock_message
        if self._last_unlock_alert:
            attrs["last_unlock_alert"] = self._last_unlock_alert
        if self._last_unlock_extra:
            attrs["last_unlock_method_key"] = self._last_unlock_extra.get("method")
            attrs["last_unlock_method_name"] = self._last_unlock_extra.get("method_name")
            attrs["last_unlock_user"] = self._last_unlock_extra.get("user_name") or ""
            attrs["last_unlock_event_type"] = self._last_unlock_extra.get("event_type") or ""
            attrs["last_unlock_content"] = self._last_unlock_extra.get("content") or ""
            attrs["last_unlock_event_device"] = self._last_unlock_extra.get("event_device") or ""
        return attrs
