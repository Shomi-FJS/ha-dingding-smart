"""叮叮智能 - 传感器实体"""
import logging
from datetime import datetime

from homeassistant.components.sensor import SensorEntity, SensorDeviceClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    PERCENTAGE,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
)
from homeassistant.core import HomeAssistant, Event
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import (
    DEFAULT_HISTORY_HOURS,
    DOMAIN,
    HISTORY_CACHE_MAX_RECORDS,
    DingDingCoordinator,
    EVENT_ALARM,
    EVENT_DOOR_CALL,
    EVENT_DOOR_OFFLINE,
    EVENT_DOOR_ONLINE,
    EVENT_DOOR_UNLOCK,
)
from .entity import DingDingEntity
from .event_rules import UNLOCK_METHOD_NAMES

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
):
    """设置传感器实体"""
    coordinator: DingDingCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    devices = coordinator.devices

    entities = []

    for device in devices:
        uid = device.get("uid", "")
        name = device.get("name", f"设备 {uid}")

        entities.extend(
            [
                LastUnlockSensor(coordinator, uid, name),
                UnlockHistorySensor(coordinator, uid, name),
                DeviceStatusSensor(coordinator, uid, name),
                DeviceBatterySensor(coordinator, uid, name),
                DeviceWifiSignalSensor(coordinator, uid, name),
            ]
        )

    if not entities:
        _LOGGER.warning("未找到设备，未创建传感器")

    async_add_entities(entities)

    def handle_unlock_event(event: Event):
        """处理开门事件：更新最新开锁状态、写入历史缓存并延迟刷新设备信息/云端历史"""
        coordinator.update_unlock_event(event.data)
        coordinator.record_push_unlock(event.data)
        coordinator.schedule_refresh()
        uid = event.data.get("uid")
        if uid:
            coordinator.schedule_history_refresh(uid, delay=6.0)

    def handle_online_event(event: Event):
        """处理设备上线/门铃唤醒事件并延迟刷新设备电量/信号"""
        uid = event.data.get("uid")
        if uid:
            coordinator.update_device_online_type(uid, 21)
        coordinator.schedule_refresh()

    def handle_offline_event(event: Event):
        """处理设备离线/休眠事件"""
        uid = event.data.get("uid")
        if uid:
            coordinator.update_device_online_type(uid, 20)

    def handle_alarm_event(event: Event):
        """处理报警/低电量事件并延迟刷新设备电量"""
        coordinator.schedule_refresh()

    entry.async_on_unload(
        hass.bus.async_listen(EVENT_DOOR_UNLOCK, handle_unlock_event)
    )
    entry.async_on_unload(
        hass.bus.async_listen(EVENT_DOOR_ONLINE, handle_online_event)
    )
    entry.async_on_unload(
        hass.bus.async_listen(EVENT_DOOR_CALL, handle_online_event)
    )
    entry.async_on_unload(
        hass.bus.async_listen(EVENT_DOOR_OFFLINE, handle_offline_event)
    )
    entry.async_on_unload(
        hass.bus.async_listen(EVENT_ALARM, handle_alarm_event)
    )


class LastUnlockSensor(DingDingEntity, SensorEntity):
    """最新开门事件传感器"""

    def __init__(self, coordinator: DingDingCoordinator, uid: str, name: str):
        super().__init__(coordinator, uid, name)
        self._attr_unique_id = f"{DOMAIN}_{uid}_last_unlock"
        self._attr_name = f"{name} 最新开门"
        self._attr_icon = "mdi:door-open"

    @property
    def native_value(self):
        """获取传感器值"""
        event = self.coordinator.last_unlock_events.get(self._uid)
        if event:
            method = event.get("method", "unknown")
            method_display = event.get("method_name") or UNLOCK_METHOD_NAMES.get(method, method)
            summary = event.get("summary")
            if summary:
                return summary
            user_name = event.get("user_name")
            if user_name:
                return f"{method_display} - {user_name}"
            message = event.get("message", "")
            if message:
                return message if method_display in message else f"{method_display}: {message}"
            return method_display
        return "无记录"

    @property
    def extra_state_attributes(self):
        """获取额外属性"""
        event = self.coordinator.last_unlock_events.get(self._uid)
        if event:
            method = event.get("method")
            attrs = {
                "method": method,
                "method_name": event.get("method_name") or UNLOCK_METHOD_NAMES.get(method, ""),
                "message": event.get("message"),
                "alert": event.get("alert"),
                "name": event.get("name"),
                "user_name": event.get("user_name", ""),
                "event_device": event.get("event_device", ""),
                "event_type": event.get("event_type", ""),
                "content": event.get("content", ""),
                "push_type": event.get("push_type", ""),
                "event_guid": event.get("event_guid", ""),
                "time_stamp": event.get("time_stamp", 0),
                "img_url": event.get("img_url", ""),
            }
            return attrs
        return {}


class UnlockHistorySensor(DingDingEntity, SensorEntity):
    """开锁历史记录传感器（包含用户密码开锁、刷卡开锁等）"""

    def __init__(self, coordinator: DingDingCoordinator, uid: str, name: str):
        super().__init__(coordinator, uid, name)
        self._attr_unique_id = f"{DOMAIN}_{uid}_unlock_history"
        self._attr_name = f"{name} 开锁记录"
        self._attr_icon = "mdi:history"

    def _history_bucket(self) -> dict:
        return self.coordinator.unlock_history.get(self._uid) or {}

    @property
    def native_value(self):
        """最新一条开锁记录摘要"""
        records = self._history_bucket().get("records") or []
        if not records:
            return "无记录"
        latest = records[0]
        return latest.get("message") or latest.get("method_name") or "无记录"

    async def async_update(self):
        """手动刷新（如调用 homeassistant.update_entity）时重新拉取最近 24 小时记录"""
        await self.coordinator.async_refresh_unlock_history(
            self._uid,
            hours=DEFAULT_HISTORY_HOURS,
            limit=HISTORY_CACHE_MAX_RECORDS,
        )

    @staticmethod
    def _compact_record(record: dict) -> dict:
        return {
            "record_id": record.get("record_id"),
            "time": record.get("time"),
            "time_stamp": record.get("time_stamp"),
            "method": record.get("method"),
            "method_name": record.get("method_name"),
            "user_name": record.get("user_name"),
            "message": record.get("message"),
            "source": record.get("source"),
            "has_image": record.get("has_image"),
            "event_type": record.get("event_type"),
            "content": record.get("content"),
            "event_guid": record.get("event_guid"),
        }

    @property
    def extra_state_attributes(self):
        """开锁记录列表与统计（含用户密码开锁/刷卡开锁）"""
        bucket = self._history_bucket()
        records = bucket.get("records") or []
        updated_at = bucket.get("updated_at")
        if isinstance(updated_at, (int, float)):
            try:
                updated_at = (
                    datetime.fromtimestamp(updated_at)
                    .astimezone()
                    .isoformat(timespec="seconds")
                )
            except (OverflowError, OSError, ValueError):
                updated_at = str(updated_at)

        attrs = {
            "uid": self._uid,
            "count": len(records),
            "records": [self._compact_record(r) for r in records],
            "updated_at": updated_at,
            "start_time": bucket.get("start_time"),
            "end_time": bucket.get("end_time"),
        }
        if bucket.get("error"):
            attrs["error"] = bucket["error"]
        if records:
            latest = records[0]
            attrs["last_unlock_time"] = latest.get("time")
            attrs["last_unlock_method"] = latest.get("method_name")
            attrs["last_unlock_user"] = latest.get("user_name")
            method_counts: dict = {}
            for rec in records:
                key = rec.get("method") or "unknown"
                method_counts[key] = method_counts.get(key, 0) + 1
            attrs["method_counts"] = method_counts
        return attrs


class DeviceStatusSensor(DingDingEntity, SensorEntity):
    """设备状态传感器（聚合在线状态、固件版本与最后上报时间）"""

    def __init__(self, coordinator: DingDingCoordinator, uid: str, name: str):
        super().__init__(coordinator, uid, name)
        self._attr_unique_id = f"{DOMAIN}_{uid}_status"
        self._attr_name = f"{name} 状态"
        self._attr_icon = "mdi:check-circle"

    @property
    def native_value(self):
        """获取传感器值"""
        device = self._get_device()
        if device:
            return "在线" if device.get("online_type") == 21 else "离线/休眠"
        return "离线"

    @property
    def extra_state_attributes(self):
        """获取额外属性"""
        device = self._get_device()
        if device:
            current_ver = device.get("current_version")
            latest_ver = device.get("latest_version")
            return {
                "uid": device.get("uid"),
                "product": device.get("product"),
                "online_type": device.get("online_type"),
                "last_update_time": device.get("dev_update_time"),
                "current_version": current_ver,
                "latest_version": latest_ver,
                "update_available": bool(current_ver and latest_ver and current_ver != latest_ver),
            }
        return {}


class DeviceBatterySensor(DingDingEntity, SensorEntity):
    """设备电池电量传感器"""

    def __init__(self, coordinator: DingDingCoordinator, uid: str, name: str):
        super().__init__(coordinator, uid, name)
        self._attr_unique_id = f"{DOMAIN}_{uid}_battery"
        self._attr_name = f"{name} 电池电量"
        self._attr_icon = "mdi:battery"
        self._attr_native_unit_of_measurement = PERCENTAGE
        self._attr_device_class = SensorDeviceClass.BATTERY

    @property
    def native_value(self):
        """获取传感器值"""
        device = self._get_device()
        if device:
            return device.get("battery")
        return None

    @property
    def extra_state_attributes(self):
        """获取额外属性"""
        device = self._get_device()
        if device:
            attrs = {"last_update_time": device.get("dev_update_time")}
            battery2 = device.get("battery2")
            if battery2 is not None and battery2 >= 0:
                attrs["battery2"] = battery2
            return attrs
        return {}


class DeviceWifiSignalSensor(DingDingEntity, SensorEntity):
    """设备WiFi信号传感器"""

    def __init__(self, coordinator: DingDingCoordinator, uid: str, name: str):
        super().__init__(coordinator, uid, name)
        self._attr_unique_id = f"{DOMAIN}_{uid}_wifi_signal"
        self._attr_name = f"{name} WiFi信号"
        self._attr_icon = "mdi:wifi"
        self._attr_native_unit_of_measurement = SIGNAL_STRENGTH_DECIBELS_MILLIWATT
        self._attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH

    @property
    def native_value(self):
        """获取传感器值"""
        device = self._get_device()
        if device:
            return device.get("rssi")
        return None

    @property
    def extra_state_attributes(self):
        """获取额外属性"""
        device = self._get_device()
        if device:
            rssi = device.get("rssi", 0)
            if rssi > -50:
                signal_quality = "优秀"
            elif rssi > -60:
                signal_quality = "良好"
            elif rssi > -70:
                signal_quality = "一般"
            else:
                signal_quality = "较差"

            return {
                "rssi": rssi,
                "signal_quality": signal_quality,
            }
        return {}
