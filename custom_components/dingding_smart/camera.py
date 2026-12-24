"""叮叮智能 - 可视门铃抓拍摄像头实体（适配 HomeKit 可视门铃规范）"""
import asyncio
import hashlib
import io
import logging
import os
import secrets
import tempfile
import time
from contextlib import suppress
from datetime import datetime
from typing import Any, Dict, Optional

from aiohttp import web
from PIL import Image

from homeassistant.components.camera import Camera

try:  # Home Assistant 2024.x+
    from homeassistant.components.camera import CameraEntityFeature

    _STREAM_FEATURE = CameraEntityFeature.STREAM
except ImportError:  # 兼容较旧版本
    from homeassistant.components.camera import SUPPORT_STREAM

    _STREAM_FEATURE = SUPPORT_STREAM
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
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

# 本地 MJPEG 流服务在 hass.data 中的键
STREAM_SERVER_KEY = f"{DOMAIN}_camera_stream_server"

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


class _CameraStreamServer:
    """本机回环 MJPEG 流服务：持续输出最新抓拍帧，供 HA stream / HomeKit 消费

    原来的 stream_source 返回 `-loop 1 -i 静态文件`，ffmpeg 只读取一次文件，
    后续抓拍更新不会反映到已经建立的实时流里，画面就永远停在第一帧。
    这里改为从本机 HTTP 端口持续推送最新的 JPEG 帧，画面会随抓拍更新。
    """

    def __init__(self) -> None:
        self.port: Optional[int] = None
        self.token = secrets.token_urlsafe(12)
        self._runner: Optional[web.AppRunner] = None
        self._site: Optional[web.TCPSite] = None
        self._cameras: Dict[str, "DingDingCamera"] = {}

    def register(self, uid: str, camera: "DingDingCamera") -> None:
        self._cameras[uid] = camera

    def unregister(self, uid: str) -> None:
        self._cameras.pop(uid, None)

    async def async_start(self) -> None:
        """在 127.0.0.1 的随机端口启动服务"""
        app = web.Application()
        app.router.add_get("/live/{uid}", self._handle_live)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await self._site.start()
        server = getattr(self._site, "_server", None)
        if server is not None and server.sockets:
            self.port = server.sockets[0].getsockname()[1]

    async def async_stop(self) -> None:
        """停止服务（Home Assistant 退出时调用）"""
        if self._site is not None:
            await self._site.stop()
            self._site = None
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
        self.port = None

    def live_url(self, uid: str) -> str:
        """返回指定摄像头的本机 MJPEG 地址"""
        return f"http://127.0.0.1:{self.port}/live/{uid}?k={self.token}"

    async def _handle_live(self, request: web.Request) -> web.StreamResponse:
        if request.query.get("k") != self.token:
            raise web.HTTPUnauthorized()
        camera = self._cameras.get(request.match_info.get("uid", ""))
        if camera is None:
            raise web.HTTPNotFound()
        return await camera.async_handle_live_stream(request)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """设置门铃摄像头实体"""
    coordinator: DingDingCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    devices = coordinator.devices

    # 启动本地 MJPEG 流服务（整个 HA 生命周期只启动一次）
    data = hass.data.setdefault(DOMAIN, {})
    if not isinstance(data.get(STREAM_SERVER_KEY), _CameraStreamServer):
        stream_server = _CameraStreamServer()
        try:
            await stream_server.async_start()
            data[STREAM_SERVER_KEY] = stream_server
            _LOGGER.info("本地门铃实时流服务已启动: 127.0.0.1:%s", stream_server.port)

            async def _async_stop_stream_server(_event: Event) -> None:
                await stream_server.async_stop()

            hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_stop_stream_server)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("启动本地门铃实时流服务失败，实时画面将退回抓拍模式: %s", err)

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
      并通过本地 MJPEG 实时流（`stream_source`）把最新抓拍持续推给 HA / HomeKit；
      打开实时画面期间会自动轮询云端最新抓拍，避免画面停留在静态首帧。
    - 配合 `binary_sensor.<name>_doorbell` 作为 HomeKit `linked_doorbell_sensor` 使用，
      即可在 iPhone / Apple TV / HomePod 上触发标准 HomeKit 可视门铃弹窗与响铃。
    """

    def __init__(self, coordinator: DingDingCoordinator, uid: str, name: str) -> None:
        DingDingEntity.__init__(self, coordinator, uid, name)
        Camera.__init__(self)
        self._attr_unique_id = f"{DOMAIN}_{uid}_camera"
        self._attr_name = f"{name} 门铃画面"
        self._attr_icon = "mdi:doorbell-video"
        self._attr_supported_features = _STREAM_FEATURE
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
        server = self._get_stream_server()
        if server is not None:
            server.register(self._uid, self)
        # 启动后异步预加载最新抓拍图
        self.hass.async_create_task(self._async_refresh_snapshot(source="init"))

    async def async_will_remove_from_hass(self) -> None:
        """实体移除时注销流服务并停止轮询"""
        server = self._get_stream_server()
        if server is not None:
            server.unregister(self._uid)
        if self._poll_task is not None and not self._poll_task.done():
            self._poll_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._poll_task
        self._poll_task = None
        await super().async_will_remove_from_hass()

    def _get_stream_server(self) -> Optional[_CameraStreamServer]:
        """获取本地 MJPEG 流服务实例"""
        data = self.hass.data.get(DOMAIN)
        if isinstance(data, dict):
            server = data.get(STREAM_SERVER_KEY)
            if isinstance(server, _CameraStreamServer):
                return server
        return None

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
                    await self._async_refresh_snapshot(
                        source="live_poll", force_content_check=True
                    )
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("门铃 %s 实时抓拍轮询失败: %s", self._name, err)
                await asyncio.sleep(LIVE_POLL_INTERVAL)
        finally:
            self._poll_task = None

    async def async_handle_live_stream(self, request: web.Request) -> web.StreamResponse:
        """本机 MJPEG 实时流：有新抓拍立刻推送，无更新时每秒续一帧保持 HLS 存活"""
        response = web.StreamResponse(
            status=200,
            reason="OK",
            headers={
                "Content-Type": f"multipart/x-mixed-replace; boundary={STREAM_BOUNDARY}",
                "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                "Pragma": "no-cache",
                "Connection": "close",
            },
        )
        await response.prepare(request)
        self._active_streams += 1
        self._touch_viewer()
        if self._last_image is None:
            await self._async_refresh_snapshot(source="live_stream_init")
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
        except (ConnectionResetError, ConnectionAbortedError, RuntimeError):
            pass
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
            await self._async_refresh_snapshot(source=source, force_content_check=True)
            if self._image_version != prev_version:
                return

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
            if event_info and event_info.get("img_url"):
                ok = await self._async_download_and_cache(
                    event_info["img_url"],
                    snapshot_time=event_info.get("time"),
                    source=f"{source}_event_record",
                    force=force_content_check,
                )
                if ok:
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
        if hasattr(self, "async_update_token"):
            self.async_update_token()
        self.async_write_ha_state()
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

    async def async_camera_image(
        self, width: Optional[int] = None, height: Optional[int] = None
    ) -> Optional[bytes]:
        """返回最新抓拍图 JPEG 字节（HA 卡片与 HomeKit 快照均调用此方法）"""
        now = time.monotonic()
        self._touch_viewer()
        if (
            self._last_image is None
            or (now - self._last_refresh_monotonic) >= SNAPSHOT_STALE_SECONDS
        ):
            await self._async_refresh_snapshot(
                source="on_demand", force_content_check=True
            )
        return self._last_image

    async def stream_source(self) -> Optional[str]:
        """返回本机 MJPEG 实时流地址（画面会随云端最新抓拍持续更新）"""
        server = self._get_stream_server()
        if server is None or server.port is None:
            return None
        if self._last_image is None:
            await self._async_refresh_snapshot(
                source="stream_init", force_content_check=True
            )
        self._touch_viewer()
        return server.live_url(self._uid)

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
