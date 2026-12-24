"""叮叮智能 - 可视门铃抓拍摄像头实体（适配 HomeKit 可视门铃规范）"""
import asyncio
import hashlib
import io
import logging
import os
import tempfile
import time
from contextlib import suppress
from datetime import datetime
from typing import Any, Dict, Optional

from aiohttp import web
from PIL import Image

from homeassistant.components.camera import Camera
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import (
    DOMAIN,
    DingDingCoordinator,
    EVENT_ALARM,
    EVENT_DOOR_CALL,
    EVENT_DOOR_UNLOCK,
    decode_image_url,
    get_device_event_type,
)
from .entity import DingDingEntity

_LOGGER = logging.getLogger(__name__)

# 有人观看实时画面时，轮询云端最新抓拍的间隔（秒）
LIVE_POLL_INTERVAL = 2.0
# 停止观看后继续轮询的宽限时间（秒）
LIVE_IDLE_GRACE = 8.0
# 两次云端抓拍请求之间的最小间隔（秒）
SNAPSHOT_MIN_REFRESH_INTERVAL = 1.0
# 按需取图时，抓拍超过该时间未刷新则重新拉取（秒）
SNAPSHOT_STALE_SECONDS = 2.0
# MJPEG 分帧边界
STREAM_BOUNDARY = "dingdingframe"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """设置门铃摄像头实体"""
    coordinator: DingDingCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    devices = coordinator.devices

    entities = []
    for device in devices:
        uid = device.get("uid", "")
        name = device.get("name", f"设备 {uid}")
        if uid:
            entities.append(DingDingCamera(coordinator, uid, name))

    if not entities:
        _LOGGER.warning("未找到设备，未创建门铃摄像头实体")

    async_add_entities(entities)


class DingDingCamera(DingDingEntity, Camera):
    """叮叮智能门铃抓拍摄像头实体

    说明：
    - 适配 HomeKit 可视门铃规范：提供 `async_camera_image` 返回最新抓拍 JPEG，
      并重写 HA 原生 MJPEG 流接口 `handle_async_mjpeg_stream`
      （由 HA 自带的 `/api/camera_proxy_stream/{entity_id}` 提供，不额外开本地端口），
      画面会随云端最新抓拍持续更新；打开实时画面期间自动轮询云端。
    - 不声明 STREAM 特性，HA 前端（Web / Android / iOS App）会自动退回 MJPEG 流播放。
    - 配合 `binary_sensor.<name>_doorbell` 作为 HomeKit `linked_doorbell_sensor` 使用，
      即可在 iPhone / Apple TV / HomePod 上触发标准 HomeKit 可视门铃弹窗与响铃。
    """

    def __init__(self, coordinator: DingDingCoordinator, uid: str, name: str) -> None:
        DingDingEntity.__init__(self, coordinator, uid, name)
        Camera.__init__(self)
        self._attr_unique_id = f"{DOMAIN}_{uid}_camera"
        self._attr_name = f"{name} 门铃画面"
        self._attr_icon = "mdi:doorbell-video"
        self._attr_is_streaming = False
        self._attr_motion_detection_enabled = False
        self.content_type = "image/jpeg"

        self._last_image: Optional[bytes] = None
        self._last_image_digest: Optional[str] = None
        self._image_version = 0
        self._last_snapshot_url: Optional[str] = None
        self._last_snapshot_time: Optional[str] = None
        self._last_snapshot_source: Optional[str] = None
        self._last_refresh_monotonic = 0.0
        self._last_viewer_activity = 0.0
        self._active_streams = 0
        self._poll_task: Optional[asyncio.Task] = None
        self._frame_event = asyncio.Event()
        self._placeholder_image: Optional[bytes] = None
        self._last_warn_monotonic = 0.0
        self._snapshot_path = os.path.join(
            tempfile.gettempdir(), f"{DOMAIN}_{uid}_snapshot.jpg"
        )
        self._fetch_lock = asyncio.Lock()

    async def async_added_to_hass(self) -> None:
        """实体加载时注册事件监听并拉取最新一张抓拍图"""
        await super().async_added_to_hass()
        self.async_on_remove(
            self.hass.bus.async_listen(EVENT_DOOR_CALL, self._handle_snapshot_event)
        )
        self.async_on_remove(
            self.hass.bus.async_listen(EVENT_DOOR_UNLOCK, self._handle_snapshot_event)
        )
        self.async_on_remove(
            self.hass.bus.async_listen(EVENT_ALARM, self._handle_snapshot_event)
        )
        # 启动后异步预加载最新抓拍图
        self.hass.async_create_task(self._async_safe_refresh("init", timeout=15.0))

    async def async_will_remove_from_hass(self) -> None:
        """实体移除时停止轮询"""
        if self._poll_task is not None and not self._poll_task.done():
            self._poll_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._poll_task
        self._poll_task = None
        await super().async_will_remove_from_hass()

    def _touch_viewer(self) -> None:
        """记录有人在看画面，并确保轮询任务在运行"""
        self._last_viewer_activity = time.monotonic()
        if self._poll_task is None or self._poll_task.done():
            self._poll_task = self.hass.async_create_task(self._async_poll_loop())

    async def _async_poll_loop(self) -> None:
        """观看实时画面期间持续轮询云端最新抓拍"""
        try:
            while (
                self._active_streams > 0
                or (time.monotonic() - self._last_viewer_activity) <= LIVE_IDLE_GRACE
            ):
                try:
                    await self._async_safe_refresh(
                        "live_poll", force_content_check=True, timeout=12.0
                    )
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("门铃 %s 实时抓拍轮询失败: %s", self._name, err)
                await asyncio.sleep(LIVE_POLL_INTERVAL)
        finally:
            self._poll_task = None

    async def _async_safe_refresh(
        self,
        source: str,
        force_content_check: bool = True,
        timeout: float = 12.0,
    ) -> Optional[bytes]:
        """带超时与异常兜底的刷新，保证任何失败都退回已有缓存图"""
        try:
            return await asyncio.wait_for(
                self._async_refresh_snapshot(
                    source=source, force_content_check=force_content_check
                ),
                timeout=timeout,
            )
        except Exception as err:  # noqa: BLE001
            if self._last_image is None:
                _LOGGER.warning(
                    "门铃 %s 首次获取抓拍失败 (%s): %s", self._name, source, err
                )
            else:
                _LOGGER.debug("门铃 %s 刷新抓拍失败 (%s): %s", self._name, source, err)
            return self._last_image

    async def handle_async_mjpeg_stream(self, request: web.Request) -> web.StreamResponse:
        """HA 原生 MJPEG 流接口：有新抓拍立刻推送，无更新时每秒续一帧保持连接

        由 Home Assistant 自带的 /api/camera_proxy_stream/{entity_id} 调用，
        鉴权、跨端兼容（Web / Android / iOS App）全部交给 HA 处理。
        """
        response = web.StreamResponse(
            status=200,
            reason="OK",
            headers={
                "Content-Type": f"multipart/x-mixed-replace; boundary={STREAM_BOUNDARY}",
                "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                "Pragma": "no-cache",
            },
        )
        await response.prepare(request)
        self._active_streams += 1
        self._touch_viewer()
        if self._last_image is None:
            await self._async_safe_refresh("live_stream_init", timeout=6.0)
        if self._last_image is None:
            try:
                disk_img = await asyncio.wait_for(
                    self.hass.async_add_executor_job(self._read_disk_snapshot), timeout=1.0
                )
                self._last_image = disk_img or self._get_placeholder_image()
            except Exception:  # noqa: BLE001
                self._last_image = self._get_placeholder_image()
        try:
            while True:
                frame = self._last_image
                if frame:
                    header = (
                        f"--{STREAM_BOUNDARY}\r\n"
                        "Content-Type: image/jpeg\r\n"
                        f"Content-Length: {len(frame)}\r\n\r\n"
                    ).encode("ascii")
                    await response.write(header + frame + b"\r\n")
                try:
                    await asyncio.wait_for(self._frame_event.wait(), timeout=1.0)
                except asyncio.TimeoutError:
                    pass
                self._frame_event.clear()
                self._last_viewer_activity = time.monotonic()
        except Exception as err:  # noqa: BLE001
            # 客户端断开连接或网络中断都属于正常结束，不向 HA 抛异常
            _LOGGER.debug("门铃 %s MJPEG 流结束: %s", self._name, err)
        finally:
            self._active_streams = max(0, self._active_streams - 1)
            self._last_viewer_activity = time.monotonic()
        return response

    @callback
    def _handle_snapshot_event(self, event: Event) -> None:
        """收到门铃呼叫/开门/报警事件时刷新抓拍图"""
        if event.data.get("uid") != self._uid:
            return
        img_url = event.data.get("img_url") or ""
        self.hass.async_create_task(
            self._async_refresh_on_event(
                direct_url=img_url,
                source=event.event_type,
            )
        )

    async def _async_refresh_on_event(
        self, direct_url: str = "", source: str = "event"
    ) -> None:
        """事件触发时优先拉取推送直链，并延迟补拉云端最新抓拍（应对门锁异步上传 OSS 延迟）"""
        try:
            prev_version = self._image_version
            if direct_url:
                ok = await self._async_download_and_cache(
                    direct_url,
                    snapshot_time=datetime.now().isoformat(),
                    source=f"{source}_push",
                    force=True,
                )
                if ok and self._image_version != prev_version:
                    return

            # 门锁上传抓拍到 OSS 可能有 2~5 秒延迟，最多尝试两次刷新
            for delay in (2.5, 4.0):
                await asyncio.sleep(delay)
                await self._async_safe_refresh(source, force_content_check=True, timeout=12.0)
                if self._image_version != prev_version:
                    return
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("门铃 %s 事件抓拍刷新异常: %s", self._name, err)

    async def _async_refresh_snapshot(
        self, source: str = "poll", force_content_check: bool = False
    ) -> Optional[bytes]:
        """从云端最新事件记录或设备信息拉取并缓存最新抓拍图"""
        async with self._fetch_lock:
            now = time.monotonic()
            if (
                self._last_image is not None
                and self._last_refresh_monotonic > 0
                and (now - self._last_refresh_monotonic) < SNAPSHOT_MIN_REFRESH_INTERVAL
            ):
                return self._last_image
            self._last_refresh_monotonic = now

            # 1. 优先拉取最新事件记录（按设备类型传 type，门锁/可视门锁为 "6"）
            device = self._get_device()
            event_info = await self.coordinator.api.get_latest_event_snapshot(
                self._uid, event_type=get_device_event_type(device)
            )
            if event_info:
                candidates = event_info.get("candidates") or [event_info]
                for cand in candidates:
                    if not isinstance(cand, dict) or not cand.get("img_url"):
                        continue
                    ok = await self._async_download_and_cache(
                        cand["img_url"],
                        snapshot_time=cand.get("time"),
                        source=f"{source}_event_record",
                        force=force_content_check,
                    )
                    if ok and self._last_image:
                        return self._last_image

            # 2. 兜底使用设备列表中的 img 字段
            raw_img = device.get("img", "") if device else ""
            fallback_url = decode_image_url(raw_img)
            if fallback_url:
                await self._async_download_and_cache(
                    fallback_url,
                    snapshot_time=device.get("dev_update_time"),
                    source=f"{source}_device_img",
                    force=force_content_check,
                )

            return self._last_image

    async def _async_download_and_cache(
        self,
        url: str,
        snapshot_time: Optional[str] = None,
        source: str = "unknown",
        force: bool = False,
    ) -> bool:
        """下载 JPEG 抓拍图并写入内存与临时文件；内容变化时刷新实体与实时流"""
        if not url:
            return False

        # 非强制刷新且 URL 未变化时跳过重复下载
        if not force and url == self._last_snapshot_url and self._last_image:
            return True

        data = await self.coordinator.api.fetch_image_bytes(url)
        if not data:
            return False

        # 即使 URL 相同，内容变化也要更新（例如设备 img 地址固定、覆盖写入的场景）
        new_digest = hashlib.sha1(data).hexdigest()
        if self._last_image is not None and new_digest == self._last_image_digest:
            self._last_snapshot_url = url
            if snapshot_time:
                self._last_snapshot_time = snapshot_time
            return True

        orientation = self._get_orientation()
        data = await self.hass.async_add_executor_job(
            self._process_image_bytes, data, orientation
        )

        self._last_image = data
        self._last_image_digest = new_digest
        self._image_version += 1
        self._last_snapshot_url = url
        self._last_snapshot_time = snapshot_time or datetime.now().isoformat()
        self._last_snapshot_source = source

        # 原子写入临时文件，供 HomeKit 点开视频卡片时展示最新抓拍
        await self.hass.async_add_executor_job(self._write_snapshot_file, data)
        # 刷新 access_token，使 entity_picture 地址变化，强制前端重新取图
        try:
            if hasattr(self, "async_update_token"):
                self.async_update_token()
            self.async_write_ha_state()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("门铃 %s 写入状态异常: %s", self._name, err)
        self._frame_event.set()
        _LOGGER.debug(
            "门铃 %s 抓拍图已更新 (%d bytes, orientation=%d, source=%s, version=%d)",
            self._name,
            len(data),
            orientation,
            source,
            self._image_version,
        )
        return True

    def _get_orientation(self) -> int:
        """获取设备上报的画面旋转角度（顺时针，如 90/180/270）"""
        device = self._get_device()
        if not device:
            return 0
        try:
            return int(device.get("orientation") or 0) % 360
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _process_image_bytes(data: bytes, clockwise_degrees: int) -> bytes:
        """按设备 orientation 顺时针旋转并居中裁剪为 1:1 正方形（适配 iOS 通知附图与 HomeKit）"""
        deg = clockwise_degrees % 360
        try:
            with Image.open(io.BytesIO(data)) as img:
                if deg == 90:
                    processed = img.transpose(Image.Transpose.ROTATE_270)
                elif deg == 180:
                    processed = img.transpose(Image.Transpose.ROTATE_180)
                elif deg == 270:
                    processed = img.transpose(Image.Transpose.ROTATE_90)
                elif deg != 0:
                    processed = img.rotate(-deg, expand=True)
                else:
                    processed = img

                w, h = processed.size
                target_ratio = 1.0
                if w > 0 and h > 0:
                    cur_ratio = w / h
                    if cur_ratio < target_ratio:
                        new_h = max(1, int(round(w / target_ratio)))
                        top = (h - new_h) // 2
                        processed = processed.crop((0, top, w, top + new_h))
                    elif cur_ratio > target_ratio:
                        new_w = max(1, int(round(h * target_ratio)))
                        left = (w - new_w) // 2
                        processed = processed.crop((left, 0, left + new_w, h))

                out = io.BytesIO()
                processed.convert("RGB").save(out, format="JPEG", quality=90)
                return out.getvalue()
        except Exception as err:
            _LOGGER.warning("处理门铃抓拍图失败 (orientation=%d): %s", deg, err)
            return data

    def _write_snapshot_file(self, data: bytes) -> None:
        """原子写入本地抓拍缓存文件"""
        tmp_path = f"{self._snapshot_path}.tmp"
        try:
            with open(tmp_path, "wb") as fp:
                fp.write(data)
            os.replace(tmp_path, self._snapshot_path)
        except OSError as err:
            _LOGGER.warning("写入门铃抓拍缓存文件失败: %s", err)

    def _read_disk_snapshot(self) -> Optional[bytes]:
        """读取磁盘上的历史抓拍缓存（容器重启后内存为空时兜底）"""
        try:
            if os.path.exists(self._snapshot_path):
                with open(self._snapshot_path, "rb") as fp:
                    data = fp.read()
                return data or None
        except OSError as err:
            _LOGGER.debug("读取本地历史抓拍失败: %s", err)
        return None

    def _get_placeholder_image(self) -> Optional[bytes]:
        """生成灰色占位 JPEG，避免无图时 HA camera_proxy 返回 500"""
        if self._placeholder_image:
            return self._placeholder_image
        try:
            out = io.BytesIO()
            Image.new("RGB", (480, 480), (70, 75, 85)).save(out, format="JPEG", quality=80)
            self._placeholder_image = out.getvalue()
            return self._placeholder_image
        except Exception:  # noqa: BLE001
            return None

    def _warn_missing_snapshot(self, reason: str) -> None:
        """限频告警（5 分钟一次），方便从 HA 默认 INFO/WARNING 日志定位原因"""
        now = time.monotonic()
        if now - self._last_warn_monotonic >= 300:
            self._last_warn_monotonic = now
            _LOGGER.warning(
                "门铃 %s (%s) 当前没有可用抓拍图，返回历史缓存/占位图。原因: %s",
                self._name,
                self._uid,
                reason,
            )

    async def async_camera_image(
        self, width: Optional[int] = None, height: Optional[int] = None
    ) -> Optional[bytes]:
        """返回最新抓拍图 JPEG 字节（HA 卡片与 HomeKit 快照均调用此方法）

        HA 对 camera_proxy 有 10 秒超时，超时/None 都会返回 500：
        - 已有缓存图时立即返回缓存图，后台异步刷新，不阻塞请求；
        - 首次无内存缓存时先尝试云端（上限 6 秒），再退回磁盘历史抓拍，最后退回占位图。
        """
        try:
            now = time.monotonic()
            self._last_viewer_activity = now
            self._touch_viewer()
            if self._last_image is not None:
                if (now - self._last_refresh_monotonic) >= SNAPSHOT_STALE_SECONDS:
                    self.hass.async_create_task(
                        self._async_safe_refresh("on_demand_bg", timeout=10.0)
                    )
                return self._last_image
            await self._async_safe_refresh("on_demand", timeout=6.0)
            if self._last_image is not None:
                return self._last_image

            disk_image = await asyncio.wait_for(
                self.hass.async_add_executor_job(self._read_disk_snapshot),
                timeout=1.5,
            )
            if disk_image:
                self._last_image = disk_image
                self._last_image_digest = hashlib.sha1(disk_image).hexdigest()
                self._image_version += 1
                self._last_snapshot_source = "disk_cache"
                return disk_image

            self._warn_missing_snapshot("云端未返回可下载的抓拍图，且无本地缓存")
            return self._get_placeholder_image()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("门铃 %s async_camera_image 异常，尝试兜底图片: %s", self._name, err)
            return self._last_image or self._get_placeholder_image()

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        """返回抓拍相关属性"""
        return {
            "uid": self._uid,
            "orientation": self._get_orientation(),
            "snapshot_time": self._last_snapshot_time,
            "snapshot_source": self._last_snapshot_source,
            "image_version": self._image_version,
            "is_live_streaming": self._active_streams > 0,
            "has_snapshot": self._last_image is not None,
        }
