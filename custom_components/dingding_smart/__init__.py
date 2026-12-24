"""
叮叮智能 - Home Assistant集成
支持开门事件监控、远程开锁等功能
基于逆向的Python推送实现
"""
import asyncio
import base64
import hashlib
import json
import logging
import socket
import ssl
import struct
import threading
import time
import random
import platform
from datetime import timedelta
from dataclasses import dataclass
from typing import Any, Callable, Optional, Dict

import aiohttp
import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigEntryNotReady
from homeassistant.const import (
    CONF_PASSWORD,
    CONF_USERNAME,
    Platform,
)
from homeassistant.core import HomeAssistant, Event, HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

DOMAIN = "dingding_smart"
PLATFORMS = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.LOCK,
    Platform.CAMERA,
    Platform.EVENT,
]

# 配置常量
CONF_SERVER_REGION = "server_region"
CONF_DEVICE_UID = "device_uid"
CONF_USER_ID = "user_id"
CONF_IMEI = "imei"
CONF_TOKEN = "token"
CONF_REFLASH_KEY = "reflash_key"
CONF_LOGOUT_STATUS = "logout_status"
CONF_TIME = "time"

# 服务器区域
REGION_CN = "cn"
REGION_EU = "eu"
REGION_US = "us"

# 服务器配置
SERVERS = {
    REGION_CN: {
        "api_host": "https://chniot.lancens.com:6448/",
        "iot_host": "chniot.lancens.com",
        "iot_port": 11201,
        "push_host": "chnpush.lancens.com",
        "push_port": 11001,  # 推送端口
    },
    REGION_EU: {
        "api_host": "https://euriot.lancens.com:6448/",
        "iot_host": "euriot.lancens.com",
        "iot_port": 11201,
        "push_host": "eurpush.lancens.com",
        "push_port": 11001,
    },
    REGION_US: {
        "api_host": "https://usaiot.lancens.com:6448/",
        "iot_host": "usaiot.lancens.com",
        "iot_port": 11201,
        "push_host": "usapush.lancens.com",
        "push_port": 11001,
    },
}

# IVIEWSAVAPIs 通道 A 协议常量
IOT_CMD_LOGIN = 10001
IOT_CMD_UNLOCK = 100
IOT_CMD_UNLOCK_RESP = 101
IOT_CMD_EXT = 1000
IOT_SUBCMD_USERNAME = 244


def decode_image_url(raw: Optional[str]) -> str:
    """解码叮叮智能返回的抓拍图地址（支持原始 URL 或 Base64 编码的 OSS URL）"""
    if not raw or not isinstance(raw, str):
        return ""
    val = raw.strip()
    if not val:
        return ""
    if val.startswith(("http://", "https://")):
        return val
    try:
        # 兼容部分推送或接口缺失 Base64 padding
        padded = val + "=" * (-len(val) % 4)
        decoded = base64.b64decode(padded).decode("utf-8", errors="ignore").strip()
        if decoded.startswith(("http://", "https://")):
            return decoded
    except Exception:
        pass
    return ""


def get_device_event_type(device: Optional[dict]) -> str:
    """按设备类型返回 event/new 接口的 type 参数（与官方 App BaseDevice.getDeviceEventType 一致）

    - 7/4/3（Firefly/IPC 类）: "0"
    - 6/1（MCCardy/H264 门铃）: "1"
    - 其余（2/16/9/5/13 等门锁、可视门锁、可视门铃）: "6"
    """
    device_type = str((device or {}).get("device") or "").strip()
    if device_type in ("7", "4", "3"):
        return "0"
    if device_type in ("6", "1"):
        return "1"
    return "6"

IOT_LOGIN_ERRORS = {
    -1: "设备离线或不存在 (device offline)",
    -2: "注册信息无效 (invalid registration info)",
    -3: "重复登录 (duplicate login)",
    -4: "设备令牌无效或不在分享时段 (invalid live token)",
}

# 云端 HTTP 开锁 (与叮叮智能 App 点击“开锁”一致)
# POST v1/api/app/open/lock
# sign = sha1(token + API_KEY + uuid + API_PUBLIC_KEY + time)
OPEN_LOCK_API_KEY = "599dddd296b3be82bec52a8e09ead75e"
OPEN_LOCK_API_PUBLIC_KEY = (
    "5a66sj247hfe7jxfpbtryaes6pjrzisw8ey7zjy62ki56cizwhctsfzjdny5yhwzc8rx7wt7k7xbcpw8jpzik"
    "8775b4f5ajdptib4phd5h3zpnzfrmedmatmhbphh5eiba6tm3535kdpxiidtrkb5h4wbdk57kxxnhxip443hjf2p"
    "pe283rscdarrhzesc33md3a84fahansbedrxmnf2b74k2tsx65k4xkhhf6kd6f6abtyp6654peeb4bjpiip"
)
OPEN_LOCK_RESULT_ERRORS = {
    "device offline": "设备离线或不存在 (device offline)",
    "not sharing time": "不在分享时段 (not sharing time)",
    "safe_password error": "安全密码错误 (safe_password error)",
}

# 推送事件类型
PUSH_TYPE_PIR = "0"
PUSH_TYPE_CALL = "1"
PUSH_TYPE_FINGERPRINT_UNLOCK = "2"
PUSH_TYPE_PASSWORD_UNLOCK = "3"
PUSH_TYPE_LOW_POWER = "4"
PUSH_TYPE_UART = "5"
PUSH_TYPE_LOCK = "6"
PUSH_TYPE_LOW_TEMP_ALARM = "8"
PUSH_TYPE_HIGH_TEMP_ALARM = "9"
PUSH_TYPE_SOUND_ALARM = "10"
PUSH_TYPE_OFFLINE = "20"
PUSH_TYPE_ONLINE = "21"
PUSH_TYPE_TRANSFER = "100"

# Home Assistant事件
EVENT_DOOR_UNLOCK = f"{DOMAIN}_door_unlock"
EVENT_DOOR_LOCK = f"{DOMAIN}_door_lock"
EVENT_DOOR_CALL = f"{DOMAIN}_door_call"
EVENT_DOOR_OFFLINE = f"{DOMAIN}_door_offline"
EVENT_DOOR_ONLINE = f"{DOMAIN}_door_online"
EVENT_ALARM = f"{DOMAIN}_alarm"

# 定期刷新设备信息（电量、WiFi信号等）的间隔
DEVICE_POLL_INTERVAL = timedelta(minutes=30)

CONFIG_SCHEMA = vol.Schema(
    {
        DOMAIN: vol.Schema(
            {
                vol.Required(CONF_USERNAME): cv.string,
                vol.Required(CONF_PASSWORD): cv.string,
                vol.Required(CONF_SERVER_REGION, default=REGION_CN): vol.In(
                    [REGION_CN, REGION_EU, REGION_US]
                ),
                vol.Optional(CONF_DEVICE_UID): cv.string,
                vol.Optional(CONF_USER_ID): cv.positive_int,
                vol.Optional(CONF_IMEI): cv.string,
            }
        )
    },
    extra=vol.ALLOW_EXTRA,
)


async def async_setup(hass: HomeAssistant, config: dict):
    """设置叮叮智能集成"""
    if DOMAIN not in config:
        return True

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN]["config"] = config[DOMAIN]

    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry):
    """设置配置项"""
    config = entry.data
    username = config[CONF_USERNAME]
    password = config[CONF_PASSWORD]
    region = config.get(CONF_SERVER_REGION, REGION_CN)
    device_uid = config.get(CONF_DEVICE_UID)
    user_id = config.get(CONF_USER_ID, 0)
    imei = config.get(CONF_IMEI)
    token = config.get(CONF_TOKEN)
    reflash_key = config.get(CONF_REFLASH_KEY)
    logout_status = config.get(CONF_LOGOUT_STATUS)
    time = config.get(CONF_TIME)

    # 创建API客户端
    api_client = DingDingAPI(username, password, region)
    
    # 从配置中加载持久化的token
    if token:
        api_client.token = token
        api_client.user_id = user_id
        api_client.reflash_key = reflash_key
        api_client.logout_status = logout_status
        api_client.time = time
        _LOGGER.info("从配置中加载token成功, 用户ID: %s", user_id)

    # 创建推送监听器（使用逆向的实现）
    push_listener = PushListener(
        hass,
        api_client,
        SERVERS[region]["push_host"],
        SERVERS[region]["push_port"],
        device_uid,
        user_id,
        imei,
    )

    # 创建协调器
    coordinator = DingDingCoordinator(hass, api_client, push_listener)

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = {
        "api": api_client,
        "push": push_listener,
        "coordinator": coordinator,
    }

    # 尝试登录
    try:
        await coordinator.async_refresh()
        
        # 登录成功后更新配置，保存token
        if api_client.token:
            new_config = {
                CONF_USER_ID: api_client.user_id,
                CONF_TOKEN: api_client.token,
                CONF_REFLASH_KEY: api_client.reflash_key,
                CONF_LOGOUT_STATUS: api_client.logout_status,
                CONF_TIME: api_client.time,
            }
            # 合并现有配置
            updated_config = {**config, **new_config}
            # 使用正确的方法更新配置
            hass.config_entries.async_update_entry(entry, data=updated_config)
            _LOGGER.info("token已持久化保存")
    except Exception as err:
        _LOGGER.error("登录失败: %s", err)
        raise ConfigEntryNotReady from err

    # 设置平台
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # 启动推送监听
    await push_listener.async_start()

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry):
    """卸载配置项"""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        data = hass.data[DOMAIN].pop(entry.entry_id)
        coordinator: DingDingCoordinator = data["coordinator"]
        if coordinator._refresh_timer is not None:
            coordinator._refresh_timer.cancel()
            coordinator._refresh_timer = None
        await data["push"].async_stop()
        await data["api"].close()

    return unload_ok


class DingDingAPI:
    """叮叮智能API客户端"""

    def __init__(self, username: str, password: str, region: str = REGION_CN):
        self.username = username
        self.password = password
        self.region = region
        self.token = None
        self.user_id = None
        self.reflash_key = None
        self.logout_status = None
        self.time = None
        self._session: Optional[aiohttp.ClientSession] = None

    @property
    def api_host(self) -> str:
        """获取API主机地址"""
        return SERVERS[self.region]["api_host"]

    @property
    def iot_host(self) -> str:
        """获取IoT通道A主机地址"""
        return SERVERS[self.region]["iot_host"]

    @property
    def iot_port(self) -> int:
        """获取IoT通道A端口"""
        return SERVERS[self.region]["iot_port"]

    async def _get_session(self) -> aiohttp.ClientSession:
        """获取或创建HTTP会话"""
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def login(self) -> bool:
        """登录"""
        _LOGGER.info("=" * 60)
        _LOGGER.info("开始登录流程")
        _LOGGER.info("=" * 60)
        _LOGGER.info("用户名: %s", self.username)
        _LOGGER.info("API主机: %s", self.api_host)
        
        session = await self._get_session()
        url = f"{self.api_host}v1/api/user/login"

        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Connection": "close",
            "formal": "formal",
        }

        data = {"username": self.username, "password": self.password}

        try:
            _LOGGER.info("发送登录请求到: %s", url)
            async with session.post(url, headers=headers, json=data) as resp:
                _LOGGER.info("登录响应状态码: %s", resp.status)
                _LOGGER.info("登录响应头: %s", dict(resp.headers))
                
                if 200 <= resp.status < 300:
                    try:
                        result = await resp.json()
                        _LOGGER.info("登录响应内容: %s", result)
                        if isinstance(result, dict) and "token" in result:
                            # 只支持直接包含token的格式
                            self.token = result.get("token")
                            self.user_id = result.get("id")  # 使用id字段作为user_id
                            self.reflash_key = result.get("reflash_key")
                            self.logout_status = result.get("logout_status")
                            self.time = result.get("time")
                            _LOGGER.info("=" * 60)
                            _LOGGER.info("登录成功")
                            _LOGGER.info("=" * 60)
                            _LOGGER.info("用户ID: %s", self.user_id)
                            _LOGGER.info("Token: %s", self.token[:10] + "..." if self.token else "无")
                            _LOGGER.info("Token长度: %s", len(self.token) if self.token else 0)
                            _LOGGER.info("Reflash Key: %s", self.reflash_key)
                            _LOGGER.info("Logout Status: %s", self.logout_status)
                            _LOGGER.info("Time: %s", self.time)
                            _LOGGER.info("=" * 60)
                            return True
                        _LOGGER.error("登录响应格式错误，缺少token: %s", result)
                        return False
                    except Exception as e:
                        _LOGGER.error("解析登录响应失败: %s", e)
                        return False
                response_text = await resp.text()
                _LOGGER.error("登录失败: %s", response_text)
                return False
        except Exception as err:
            _LOGGER.error("登录异常: %s", err)
            return False

    async def get_device_list(self) -> list:
        """获取设备列表"""
        if not self.token:
            _LOGGER.info("token为空，开始登录")
            if not await self.login():
                _LOGGER.error("登录失败，无法获取设备列表")
                return []
        _LOGGER.debug("使用token: %s", self.token[:10] + "..." if self.token else "无")

        session = await self._get_session()
        url = f"{self.api_host}v1/api/user/device"

        headers = {
            "baseUrl": "formal",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Connection": "close",
            "bundleid": "com.lancens.wxdoorbell",
            "Token": self.token
        }

        try:
            async with session.get(url, headers=headers) as resp:
                _LOGGER.debug("获取设备列表响应状态码: %s", resp.status)

                if 200 <= resp.status < 300:
                    response_text = await resp.text()
                    content_type = resp.headers.get("Content-Type", "")

                    try:
                        result = json.loads(response_text)
                        if isinstance(result, dict) and result.get("message") == "no token":
                            _LOGGER.warning("Token无效，尝试重新登录")
                            if await self.login():
                                headers["Token"] = self.token
                                async with session.get(url, headers=headers) as resp2:
                                    if resp2.status == 200:
                                        return await resp2.json()
                                    _LOGGER.error("重试获取设备列表失败: %s", await resp2.text())
                                    return []
                            _LOGGER.error("重新登录失败，无法获取设备列表")
                            return []
                        return result if isinstance(result, list) else []
                    except json.JSONDecodeError:
                        _LOGGER.error("响应不是有效的JSON，内容类型: %s", content_type)
                        return []
                elif resp.status in [401, 400]:
                    response_text = await resp.text()
                    if "no token" in response_text or resp.status == 401:
                        _LOGGER.warning("Token无效或已过期，尝试重新登录")
                        if await self.login():
                            headers["Token"] = self.token
                            async with session.get(url, headers=headers) as resp2:
                                if resp2.status == 200:
                                    return await resp2.json()
                                _LOGGER.error("重试获取设备列表失败: %s", await resp2.text())
                                return []
                        _LOGGER.error("重新登录失败，无法获取设备列表")
                        return []
                    _LOGGER.error("获取设备列表失败，状态码: %s, 响应: %s", resp.status, response_text)
                    return []
                else:
                    response_text = await resp.text()
                    _LOGGER.error("获取设备列表失败，状态码: %s, 响应: %s", resp.status, response_text)
                    return []
        except Exception as err:
            _LOGGER.error("获取设备列表异常: %s", err)
            return []

    async def close(self):
        """关闭会话"""
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None

    async def get_device_token(self, uid: str) -> Optional[str]:
        """获取通道A设备连接令牌 (v1/api/user/device/all/{uid}/token)"""
        if not self.token:
            if not await self.login():
                _LOGGER.error("登录失败，无法获取设备连接令牌")
                return None

        session = await self._get_session()
        url = f"{self.api_host}v1/api/user/device/all/{uid}/token"
        headers = {
            "baseUrl": "formal",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Connection": "close",
            "bundleid": "com.lancens.wxdoorbell",
            "Token": self.token,
        }

        for attempt in range(2):
            try:
                async with session.get(url, headers=headers) as resp:
                    response_text = await resp.text()
                    if 200 <= resp.status < 300:
                        result = json.loads(response_text)
                        if isinstance(result, dict) and result.get("token"):
                            return result["token"]
                        if isinstance(result, dict) and result.get("message") == "no token" and attempt == 0:
                            _LOGGER.warning("获取设备令牌时Token失效，尝试重新登录")
                            if await self.login():
                                headers["Token"] = self.token
                                continue
                        _LOGGER.error("获取设备连接令牌失败: %s", result)
                        return None
                    if resp.status in (400, 401) and attempt == 0:
                        _LOGGER.warning("获取设备令牌返回 HTTP %s，尝试重新登录", resp.status)
                        if await self.login():
                            headers["Token"] = self.token
                            continue
                    _LOGGER.error("获取设备连接令牌失败 HTTP %s: %s", resp.status, response_text)
                    return None
            except Exception as err:
                _LOGGER.error("获取设备连接令牌异常: %s", err)
                return None
        return None

    @staticmethod
    def _create_iot_ssl_context() -> ssl.SSLContext:
        """创建通道A TLS上下文"""
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        try:
            context.min_version = ssl.TLSVersion.TLSv1
            context.max_version = ssl.TLSVersion.TLSv1_3
        except AttributeError:
            pass
        context.options |= ssl.OP_NO_SSLv3
        try:
            context.set_ciphers("DEFAULT@SECLEVEL=1")
        except ssl.SSLError:
            pass
        return context

    @staticmethod
    def _recv_exact(sock: ssl.SSLSocket, length: int) -> Optional[bytes]:
        """从TLS套接字精确读取指定字节数"""
        buf = b""
        while len(buf) < length:
            chunk = sock.recv(length - len(buf))
            if not chunk:
                return None
            buf += chunk
        return buf

    def _iot_unlock_sync(
        self, uid: str, device_token: str, timeout: float = 10.0
    ) -> tuple[bool, int, str]:
        """通过通道A (IVIEWSAVAPIs TLS:11201) 同步执行远程开锁"""
        ssl_sock: Optional[ssl.SSLSocket] = None
        raw_sock: Optional[socket.socket] = None
        try:
            ctx = self._create_iot_ssl_context()
            raw_sock = socket.create_connection((self.iot_host, self.iot_port), timeout=timeout)
            ssl_sock = ctx.wrap_socket(raw_sock, server_hostname=self.iot_host)
            ssl_sock.settimeout(timeout)

            # 1. 发送通道A登录帧 (cmd=10001)
            login_payload = json.dumps(
                {"UID": uid, "token": device_token}, separators=(",", ":")
            ).encode("utf-8")
            login_pkt = struct.pack("<HHI", IOT_CMD_LOGIN, 0, len(login_payload)) + login_payload
            ssl_sock.sendall(login_pkt)

            login_resp = self._recv_exact(ssl_sock, 8)
            if not login_resp:
                return False, -100, "登录响应连接关闭"
            _, _, login_code = struct.unpack("<HHi", login_resp)
            if login_code != 0:
                reason = IOT_LOGIN_ERRORS.get(login_code, f"登录失败 (code={login_code})")
                return False, login_code, reason

            _LOGGER.info("通道A登录设备 %s 成功，发送开锁指令", uid)

            # 2. 发送操作用户名扩展帧 (cmd=1000, subcmd=244)
            if self.username:
                user_bytes = self.username.encode("utf-8")
                inner = struct.pack("<II", IOT_SUBCMD_USERNAME, len(user_bytes)) + user_bytes
                ext_pkt = struct.pack("<HHI", IOT_CMD_EXT, 0, len(inner)) + inner
                ssl_sock.sendall(ext_pkt)

            # 3. 发送实际开锁指令 (cmd=100, len=0)
            unlock_pkt = struct.pack("<HHI", IOT_CMD_UNLOCK, 0, 0)
            ssl_sock.sendall(unlock_pkt)

            # 4. 等待门锁回包 (cmd=101)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                remaining = max(0.5, deadline - time.monotonic())
                ssl_sock.settimeout(remaining)
                header = self._recv_exact(ssl_sock, 8)
                if not header:
                    return False, -101, "等待开锁结果时连接关闭"
                resp_cmd, _, resp_len = struct.unpack("<HHi", header)
                payload = b""
                if resp_len > 0:
                    if resp_len > 2 * 1024 * 1024:
                        return False, -102, f"异常响应长度: {resp_len}"
                    payload = self._recv_exact(ssl_sock, resp_len)
                    if payload is None:
                        return False, -101, "读取开锁响应载荷时连接关闭"

                if resp_cmd == IOT_CMD_UNLOCK_RESP:
                    result_code = struct.unpack("b", payload[:1])[0] if payload else 0
                    if result_code == 1:
                        return True, 1, "开锁成功"
                    if result_code == -2:
                        return True, -2, "门锁已处于开锁状态"
                    if result_code == -1:
                        return False, -1, "门锁拒绝或开锁失败 (code=-1)"
                    return False, result_code, f"门锁返回未知开锁结果 (code={result_code})"

            return False, -103, "等待门锁开锁回包超时"
        except socket.timeout:
            return False, -103, "通道A通信超时"
        except Exception as err:
            return False, -104, f"通道A通信异常: {err}"
        finally:
            if ssl_sock:
                try:
                    ssl_sock.close()
                except Exception:
                    pass
            elif raw_sock:
                try:
                    raw_sock.close()
                except Exception:
                    pass

    async def unlock_device_via_iot(
        self, uid: str, max_retries: int = 4, retry_delay: float = 1.0
    ) -> tuple[bool, str]:
        """通过通道A远程开锁（门铃刚唤醒时若设备尚未注册完成自动重试）"""
        device_token = await self.get_device_token(uid)
        if not device_token:
            return False, "无法获取设备连接令牌"

        last_msg = "未知错误"
        for attempt in range(1, max_retries + 1):
            ok, code, msg = await asyncio.to_thread(
                self._iot_unlock_sync, uid, device_token
            )
            if ok:
                _LOGGER.info("设备 %s 通道A远程开锁成功 (第%d次尝试): %s", uid, attempt, msg)
                return True, msg
            last_msg = msg
            # 门铃刚唤醒时，设备可能尚未完成 IoT 上线注册 (login_code == -1)，短暂等待后重试
            if code == -1 and attempt < max_retries:
                _LOGGER.warning(
                    "设备 %s 通道A尚未上线 (%s)，%.1f秒后进行第%d/%d次重试",
                    uid,
                    msg,
                    retry_delay,
                    attempt + 1,
                    max_retries,
                )
                await asyncio.sleep(retry_delay)
                continue
            _LOGGER.error("设备 %s 通道A远程开锁失败 (code=%d): %s", uid, code, msg)
            break
        return False, last_msg

    @staticmethod
    def _open_lock_sign(token: str, uid: str, ts: int) -> str:
        """计算云端开锁签名: sha1(Token + API_KEY + uuid + API_PUBLIC_KEY + time)"""
        raw = f"{token}{OPEN_LOCK_API_KEY}{uid}{OPEN_LOCK_API_PUBLIC_KEY}{ts}"
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()

    async def unlock_device_via_http(
        self, uid: str, max_retries: int = 1, retry_delay: float = 0.6
    ) -> tuple[bool, str]:
        """通过官方 App 同款云端接口 (POST v1/api/app/open/lock) 远程开锁

        该路径不依赖设备是否已完成 P2P/IoT 上线注册，只要设备在线即可立即开锁。
        """
        if not self.token:
            if not await self.login():
                return False, "未登录，无法获取开锁令牌"

        session = await self._get_session()
        url = f"{self.api_host}v1/api/app/open/lock"

        last_msg = "未知错误"
        for attempt in range(max_retries + 2):
            ts = int(time.time())
            headers = {
                "baseUrl": "formal",
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Connection": "close",
                "bundleid": "com.lancens.wxdoorbell",
                "Token": self.token,
            }
            payload = {
                "apikey": OPEN_LOCK_API_KEY,
                "uuid": uid,
                "time": ts,
                "sign": self._open_lock_sign(self.token or "", uid, ts),
            }
            try:
                async with session.post(url, headers=headers, json=payload) as resp:
                    response_text = await resp.text()
                    result: dict = {}
                    try:
                        parsed = json.loads(response_text)
                        if isinstance(parsed, dict):
                            result = parsed
                    except (ValueError, TypeError):
                        pass
                    message = result.get("message") if isinstance(result.get("message"), str) else ""

                    if 200 <= resp.status < 300:
                        if message == "success":
                            _LOGGER.info("设备 %s 云端 HTTP 开锁成功 (第%d次尝试)", uid, attempt + 1)
                            return True, "开锁成功"
                        if message:
                            reason = OPEN_LOCK_RESULT_ERRORS.get(message, message)
                            _LOGGER.warning("设备 %s 云端 HTTP 开锁失败: %s", uid, reason)
                            return False, reason
                        return False, f"云端开锁响应异常: {response_text[:200]}"

                    # Token 失效时重新登录后重试一次
                    if resp.status in (400, 401) and attempt == 0 and (
                        "no token" in response_text or resp.status == 401
                    ):
                        _LOGGER.warning("云端开锁返回 HTTP %s (%s)，尝试重新登录", resp.status, message or response_text[:100])
                        if await self.login():
                            continue

                    reason = OPEN_LOCK_RESULT_ERRORS.get(message, "") or message or f"HTTP {resp.status}: {response_text[:200]}"
                    _LOGGER.error("设备 %s 云端 HTTP 开锁失败: %s", uid, reason)
                    return False, reason
            except Exception as err:
                last_msg = f"云端开锁请求异常: {err}"
                _LOGGER.warning("设备 %s 云端开锁请求异常 (第%d次): %s", uid, attempt + 1, err)
                if attempt < max_retries:
                    await asyncio.sleep(retry_delay)
                    continue
                return False, last_msg
        return False, last_msg

    async def get_latest_event_snapshot(
        self, uid: str, event_type: str = "1"
    ) -> Optional[dict]:
        """获取指定设备最新可用抓拍图（带历史回溯）

        背景：`v1/api/user/device/event/new` 只返回最近 3 条事件且不带按 type 过滤，
        开锁/事件推送（type 6）通常没有 `img`，连续几条无图事件就会把带图事件挤出前 3，
        导致拿永远拿不到旧图。官方 App 消息页使用 `v1/api/user/app/event/time/stamp`
        拉取时间范围内的事件列表（顶层 `data`），这里优先从该接口按 `uid` 筛选最新带图事件。
        """
        if not self.token:
            if not await self.login():
                return None

        session = await self._get_session()
        headers = {
            "baseUrl": "formal",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Connection": "close",
            "bundleid": "com.lancens.wxdoorbell",
            "Token": self.token,
        }

        def _candidates_from(items) -> list:
            if not isinstance(items, list):
                return []
            result = []
            for item in items:
                if not isinstance(item, dict) or item.get("uid") not in (None, uid):
                    continue
                img_url = decode_image_url(item.get("img"))
                if not img_url:
                    continue
                ts = item.get("time_stamp")
                ts_str = (
                    time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(ts))
                    if isinstance(ts, (int, float)) and ts > 0
                    else item.get("time")
                )
                result.append(
                    {
                        "img_url": img_url,
                        "time": ts_str,
                        "type": item.get("type"),
                        "event_guid": item.get("event_guid"),
                    }
                )
            return result

        # 1. 官方消息页历史事件接口（范围查询，不按前 3 条截断）
        hist_url = f"{self.api_host}v1/api/user/app/event/time/stamp"
        now_ts = int(time.time())
        for window in (7 * 86400, 30 * 86400):
            try:
                async with session.post(
                    hist_url,
                    headers=headers,
                    json={
                        "raw_time": 0,
                        "start_time": now_ts - window,
                        "end_time": now_ts,
                        "page": 0,
                        "page_number": 50,
                    },
                    timeout=aiohttp.ClientTimeout(total=8),
                ) as resp:
                    if 200 <= resp.status < 300:
                        result = json.loads(await resp.text())
                        if isinstance(result, dict):
                            if result.get("message") == "no token":
                                if await self.login():
                                    headers["Token"] = self.token
                                    continue
                            candidates = _candidates_from(result.get("data"))
                            if not candidates:
                                candidates = _candidates_from(
                                    (result.get("resultData") or {}).get("data")
                                    if isinstance(result.get("resultData"), dict)
                                    else None
                                )
                            if candidates:
                                first = dict(candidates[0])
                                first["candidates"] = candidates[:8]
                                return first
                        break
                    _LOGGER.debug("event/time/stamp 返回 HTTP %s", resp.status)
            except Exception as err:
                _LOGGER.warning("调用 event/time/stamp 获取设备 %s 历史抓拍异常: %s", uid, err)
                break

        # 2. 旧接口兜底：最近几条事件（eventList 不筛选 uid，兼容该接口只返回本设备的情况）
        new_event_url = f"{self.api_host}v1/api/user/device/event/new"
        try:
            async with session.post(
                new_event_url,
                headers=headers,
                json={"uuid": uid, "type": event_type},
                timeout=aiohttp.ClientTimeout(total=6),
            ) as resp:
                if 200 <= resp.status < 300:
                    result = json.loads(await resp.text())
                    if isinstance(result, dict):
                        rd = result.get("resultData")
                        event_list = (rd.get("eventList") or []) if isinstance(rd, dict) else []
                        candidates = _candidates_from(event_list)
                        if candidates:
                            first = dict(candidates[0])
                            first["candidates"] = candidates[:5]
                            return first
        except Exception as err:
            _LOGGER.warning("调用 event/new 获取设备 %s 抓拍异常: %s", uid, err)

        # 3. 兜底：设备列表的 img 字段
        try:
            devices = await asyncio.wait_for(self.get_device_list(), timeout=10)
            for dev in devices:
                if isinstance(dev, dict) and dev.get("uid") == uid:
                    img_url = decode_image_url(dev.get("img"))
                    if img_url:
                        info = {
                            "img_url": img_url,
                            "time": dev.get("dev_update_time"),
                            "type": "device_img",
                            "event_guid": None,
                        }
                        info["candidates"] = [dict(info)]
                        return info
        except Exception as err:
            _LOGGER.debug("拉取设备列表获取 %s 最新 img 异常: %s", uid, err)

        return None

    async def fetch_image_bytes(self, url: str) -> Optional[bytes]:
        """下载抓拍图二进制内容"""
        if not url:
            return None
        session = await self._get_session()
        try:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if 200 <= resp.status < 300:
                    data = await resp.read()
                    if data:
                        return data
                _LOGGER.debug("下载抓拍图失败 HTTP %s: %s", resp.status, url[:80])
                return None
        except Exception as err:
            _LOGGER.debug("下载抓拍图异常: %s", err)
            return None


class PushListener:
    """推送监听器（基于逆向的Python实现）"""

    FLAG_PUSH_CLIENT_TOKEN = "token"
    keepAlive = True
    release = True

    # 命令常量
    CMD_HEARTBEAT = 0
    CMD_REGISTER = 1
    CMD_TOKEN = 2
    CMD_PUSH = 3

    def __init__(
        self,
        hass: HomeAssistant,
        api: DingDingAPI,
        push_host: str,
        push_port: int,
        device_uid: Optional[str] = None,
        user_id: int = 0,
        imei: Optional[str] = None,
    ):
        self.hass = hass
        self.api = api
        self.push_host = push_host
        self.push_port = push_port
        self.device_uid = device_uid
        self.user_id = user_id
        self.imei = imei
        self.push_token = None
        self.http_token = None

        self._push_thread: Optional[threading.Thread] = None
        self._ssl_socket: Optional[ssl.SSLSocket] = None
        self._socket_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._ssl_context = self._create_ssl_context()
        self._bind_completed = False

        # 生成注册信息
        self._register_info = self._get_register_info()

    def _create_ssl_context(self):
        """创建自定义SSL安全上下文"""
        # 使用更基础的方式创建SSL上下文
        context = ssl.SSLContext()
        
        # 禁用证书验证（临时解决方案）
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        
        # 启用所有TLS版本
        try:
            # 尝试使用TLSVersion常量
            context.min_version = ssl.TLSVersion.TLSv1
            context.max_version = ssl.TLSVersion.TLSv1_3
        except AttributeError:
            # 兼容旧版本Python
            context.min_version = ssl.TLSVersion.TLSv1 if hasattr(ssl, 'TLSVersion') else ssl.PROTOCOL_TLSv1
            context.max_version = ssl.TLSVersion.TLSv1_3 if hasattr(ssl, 'TLSVersion') else ssl.PROTOCOL_TLSv1_2
        
        # 禁用SSLv3
        context.options |= ssl.OP_NO_SSLv3
        
        # 禁用证书验证（再次确认）
        context.verify_mode = ssl.CERT_NONE
        context.check_hostname = False
        
        # 使用更宽松的密码套件
        try:
            context.set_ciphers('DEFAULT@SECLEVEL=1')
        except ssl.SSLError:
            # 如果设置失败，使用默认密码套件
            _LOGGER.warning("无法设置自定义密码套件，使用默认值")
        
        return context

    def _get_register_info(self) -> str:
        """获取注册信息"""
        # 使用真实的IMEI（如果提供）
        if self.imei:
            imei = self.imei
        else:
            imei = self._generate_random_string(12)
        
        # 生成随机IMSI
        imsi = self._generate_random_string(12)

        register_data = {
            "imei": imei,
            "imsi": imsi,
            "type": "Android",
            "brand": "Xiaomi",
            "bundle_id": "com.lancens.wxdoorbell",
        }

        return json.dumps(register_data, separators=(",", ":"))

    def _generate_random_string(self, length: int) -> str:
        """生成随机字符串"""
        return "".join(
            random.choices(
                "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ",
                k=length,
            )
        )

    async def async_start(self):
        """启动推送监听"""
        if self._push_thread and self._push_thread.is_alive():
            return

        self._stop_event.clear()
        self._push_thread = threading.Thread(
            target=self._push_loop, name="DingDingPushThread", daemon=True
        )
        self._push_thread.start()
        _LOGGER.info("推送监听器已启动")

    async def async_stop(self):
        """停止推送监听"""
        self._stop_event.set()
        self._disconnect()

        if self._push_thread:
            self._push_thread.join(timeout=5)

        _LOGGER.info("推送监听器已停止")

    def _push_loop(self):
        """推送线程主循环"""
        PushListener.release = False
        _LOGGER.info("推送线程已启动")

        retry_interval = 2  # 初始重试间隔（秒）
        max_retry_interval = 60  # 最大重试间隔（秒）

        while not self._stop_event.is_set():
            try:
                # 建立连接
                if not self._connect():
                    _LOGGER.warning("连接失败，%d秒后重试", retry_interval)
                    time.sleep(retry_interval)
                    # 指数退避
                    retry_interval = min(retry_interval * 2, max_retry_interval)
                    continue

                # 连接成功，重置重试间隔
                retry_interval = 2

                # 发送注册信息
                if not self._send_register():
                    _LOGGER.warning("注册失败，%d秒后重试", retry_interval)
                    self._disconnect()
                    time.sleep(retry_interval)
                    # 指数退避
                    retry_interval = min(retry_interval * 2, max_retry_interval)
                    continue

                # 主消息循环
                self._message_loop()

            except Exception as e:
                _LOGGER.error("推送循环异常: %s", e)
                self._disconnect()
                _LOGGER.warning("异常，%d秒后重试", retry_interval)
                time.sleep(retry_interval)
                # 指数退避
                retry_interval = min(retry_interval * 2, max_retry_interval)

        PushListener.release = True
        _LOGGER.info("推送线程已停止")

    def _connect(self) -> bool:
        """连接到推送服务器"""
        client_socket = None
        try:
            _LOGGER.info("连接到推送服务器: %s:%d", self.push_host, self.push_port)

            client_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            client_socket.settimeout(10)

            # 创建SSL socket
            self._ssl_socket = self._ssl_context.wrap_socket(
                client_socket, server_hostname=self.push_host
            )

            # 建立连接
            self._ssl_socket.connect((self.push_host, self.push_port))
            self._ssl_socket.settimeout(130)

            _LOGGER.info("已连接到推送服务器")
            return True

        except ssl.SSLError as e:
            _LOGGER.error("SSL握手失败: %s", e)
            return False
        except socket.error as e:
            _LOGGER.error("连接失败: %s", e)
            return False
        except Exception as e:
            _LOGGER.error("连接异常: %s", e)
            return False
        finally:
            # 如果连接失败，确保关闭客户端socket
            if client_socket and not self._ssl_socket:
                try:
                    client_socket.close()
                except:
                    pass

    def _disconnect(self):
        """断开连接"""
        with self._socket_lock:
            if self._ssl_socket:
                try:
                    self._ssl_socket.close()
                except:
                    pass
                self._ssl_socket = None

        _LOGGER.info("已断开连接")

    def _send_register(self) -> bool:
        """发送注册信息"""
        try:
            register_data = self._register_info.encode("utf-8")
            _LOGGER.info("发送注册信息: %s", self._register_info)
            result = self._send_message(self.CMD_REGISTER, register_data)
            if result:
                _LOGGER.info("注册信息发送成功")
            else:
                _LOGGER.error("注册信息发送失败")
            return result
        except Exception as e:
            _LOGGER.error("发送注册信息失败: %s", e)
            return False

    def _message_loop(self):
        """主消息处理循环"""
        while not self._stop_event.is_set() and self._ssl_socket:
            try:
                # 接收消息头（8字节）
                header = self._receive_data(8)
                if not header:
                    _LOGGER.warning("服务器关闭连接")
                    break

                if not self._ssl_socket:
                    break

                # 解析命令和长度（小端序）
                cmd, length = struct.unpack("<II", header)
                _LOGGER.debug("收到命令: %d, 长度: %d", cmd, length)

                # 接收消息体
                if length > 0:
                    data = self._receive_data(length)
                    if data is None:
                        _LOGGER.warning("接收消息体失败，连接可能已断开")
                        break
                else:
                    data = b""

                if not self._ssl_socket:
                    break

                # 处理消息
                self._handle_message(cmd, data)

                if not self._ssl_socket:
                    break

                # 发送心跳响应
                if not self._send_heartbeat():
                    _LOGGER.warning("发送心跳响应失败，连接可能已断开")
                    break

            except socket.timeout:
                _LOGGER.info("发送心跳包")
                if self._ssl_socket:
                    if not self._send_heartbeat():
                        _LOGGER.warning("发送心跳包失败，连接可能已断开")
                        break
                else:
                    _LOGGER.warning("连接已断开，无法发送心跳包")
                    break
            except (ConnectionResetError, BrokenPipeError):
                _LOGGER.warning("连接丢失")
                break
            except OSError as e:
                if e.errno == 9:
                    _LOGGER.warning("文件描述符错误，连接已关闭")
                else:
                    _LOGGER.error("消息循环异常: %s", e)
                break
            except Exception as e:
                _LOGGER.error("消息循环异常: %s", e)
                break

    def _handle_message(self, cmd: int, data: bytes):
        """处理接收到的消息"""
        try:
            _LOGGER.debug("收到消息: cmd=%d, data_length=%d", cmd, len(data))
            
            if cmd == self.CMD_TOKEN:
                _LOGGER.info("收到CMD_TOKEN命令")
                token_data = json.loads(data.decode("utf-8"))
                _LOGGER.debug("Token数据: %s", token_data)
                token = token_data.get(self.FLAG_PUSH_CLIENT_TOKEN, "")
                self.push_token = token
                _LOGGER.info("收到token: %s", token)
                
                # 收到token后，绑定到服务器
                asyncio.run_coroutine_threadsafe(
                    self._bind_push_token(),
                    self.hass.loop
                )

            elif cmd == self.CMD_PUSH:
                _LOGGER.info("收到CMD_PUSH命令")
                push_data = data.decode("utf-8")
                push_info = json.loads(push_data)
                _LOGGER.info("收到推送: %s", push_info)

                # 在Home Assistant事件循环中处理推送
                self.hass.loop.call_soon_threadsafe(
                    lambda: self._handle_push_info(push_info)
                )

            elif cmd == self.CMD_HEARTBEAT:
                _LOGGER.debug("收到CMD_HEARTBEAT命令")
                _LOGGER.debug("收到心跳响应")

            else:
                _LOGGER.warning("未知命令: %d", cmd)

        except json.JSONDecodeError:
            _LOGGER.error("JSON解析失败")
        except UnicodeDecodeError:
            _LOGGER.error("数据解码失败")

    def _handle_push_info(self, push_info: dict):
        """处理推送信息（在Home Assistant事件循环中）"""
        event_type = push_info.get("type")
        uid = push_info.get("uid")
        message = push_info.get("message", "")
        alert = push_info.get("alert", "")
        name = push_info.get("name", "")
        other = push_info.get("other", "")

        # 检查aps字段中的消息内容
        if "aps" in push_info:
            aps = push_info.get("aps", {})
            if message == "" and "message" in aps:
                message = aps.get("message", "")
            if alert == "" and "alert" in aps:
                alert = aps.get("alert", "")
            if name == "" and "name" in aps:
                name = aps.get("name", "")
            if other == "" and "other" in aps:
                other = aps.get("other", "")

        img_url = decode_image_url(other)

        # 过滤设备UID
        if self.device_uid and uid != self.device_uid:
            return

        _LOGGER.info("处理推送事件: type=%s, uid=%s, message=%s, alert=%s, name=%s", event_type, uid, message, alert, name)

        # 触发Home Assistant事件
        if event_type == PUSH_TYPE_FINGERPRINT_UNLOCK:
            _LOGGER.info("触发指纹开锁事件: %s", EVENT_DOOR_UNLOCK)
            self._fire_event(
                EVENT_DOOR_UNLOCK,
                {
                    "uid": uid,
                    "method": "fingerprint",
                    "message": message,
                    "alert": alert,
                    "name": name,
                },
            )
        elif event_type == PUSH_TYPE_PASSWORD_UNLOCK:
            _LOGGER.info("触发密码开锁事件: %s", EVENT_DOOR_UNLOCK)
            self._fire_event(
                EVENT_DOOR_UNLOCK,
                {
                    "uid": uid,
                    "method": "password",
                    "message": message,
                    "alert": alert,
                    "name": name,
                },
            )
        elif event_type == PUSH_TYPE_LOCK:
            # 门锁事件 - 从message或alert中判断是关锁还是各类开锁方式（支持中英文）
            combined_message = f"{message} {alert}"
            if (
                "关锁" in combined_message
                or "反锁" in combined_message
                or "Door Locked" in combined_message
                or "Back Locking" in combined_message
            ):
                self._fire_event(
                    EVENT_DOOR_LOCK,
                    {
                        "uid": uid,
                        "message": message,
                        "alert": alert,
                        "name": name,
                    },
                )
                return

            unlock_method = "lock"
            if "指纹开锁" in combined_message or "Finger Unlock" in combined_message:
                unlock_method = "fingerprint"
            elif "人脸解锁" in combined_message or "人脸开锁" in combined_message or "Face" in combined_message:
                unlock_method = "face"
            elif "临时密码" in combined_message or "Temporary Password" in combined_message:
                unlock_method = "temp_password"
            elif "密码开锁" in combined_message or "Password Unlock" in combined_message:
                unlock_method = "password"
            elif "远程开锁" in combined_message or "Remote" in combined_message:
                unlock_method = "remote"
            elif "卡开锁" in combined_message or "Card Unlock" in combined_message:
                unlock_method = "card"
            elif "钥匙开锁" in combined_message or "Key Unlock" in combined_message:
                unlock_method = "key"
            elif "门内开锁" in combined_message or "Inside Unlock" in combined_message:
                unlock_method = "inside_lock"

            self._fire_event(
                EVENT_DOOR_UNLOCK,
                {
                    "uid": uid,
                    "method": unlock_method,
                    "message": message,
                    "alert": alert,
                    "name": name,
                    "img_url": img_url,
                },
            )
        elif event_type == PUSH_TYPE_CALL:
            self._fire_event(
                EVENT_DOOR_CALL,
                {
                    "uid": uid,
                    "message": message,
                    "alert": alert,
                    "name": name,
                    "img_url": img_url,
                },
            )
        elif event_type == PUSH_TYPE_OFFLINE:
            self._fire_event(
                EVENT_DOOR_OFFLINE,
                {
                    "uid": uid,
                    "message": message,
                    "alert": alert,
                    "name": name,
                },
            )
        elif event_type == PUSH_TYPE_ONLINE:
            self._fire_event(
                EVENT_DOOR_ONLINE,
                {
                    "uid": uid,
                    "message": message,
                    "alert": alert,
                    "name": name,
                },
            )
        elif event_type in [
            PUSH_TYPE_PIR,
            PUSH_TYPE_LOW_POWER,
            PUSH_TYPE_LOW_TEMP_ALARM,
            PUSH_TYPE_HIGH_TEMP_ALARM,
            PUSH_TYPE_SOUND_ALARM,
        ]:
            self._fire_event(
                EVENT_ALARM,
                {
                    "uid": uid,
                    "type": event_type,
                    "message": message,
                    "alert": alert,
                    "name": name,
                    "img_url": img_url,
                },
            )

    def _fire_event(self, event_type: str, event_data: dict):
        """触发Home Assistant事件"""
        self.hass.bus.async_fire(event_type, event_data)
        _LOGGER.debug("触发事件: %s, 数据: %s", event_type, event_data)

    async def _bind_push_token(self):
        """绑定推送Token到服务器"""
        if self._bind_completed:
            return
        
        if not self.push_token:
            _LOGGER.warning("没有可用的push_token，无法绑定")
            return

        try:
            _LOGGER.info("开始绑定推送Token到服务器")
            
            # 步骤1: 登录获取http_token
            if not self.api.token:
                await self.api.login()
            
            self.http_token = self.api.token
            if not self.http_token:
                _LOGGER.error("登录失败，无法获取http_token")
                return

            _LOGGER.info("登录成功，获取到http_token")

            # 步骤2: 绑定来电推送token
            call_success = await self._bind_call_push_token()
            if not call_success:
                _LOGGER.error("绑定来电推送token失败，停止绑定流程")
                return

            # 步骤3: 绑定消息推送token
            notify_success = await self._bind_notify_push_token()
            if not notify_success:
                _LOGGER.error("绑定消息推送token失败，停止绑定流程")
                return

            self._bind_completed = True
            _LOGGER.info("推送Token绑定完成")

        except Exception as e:
            _LOGGER.error("绑定推送Token失败: %s", e)

    async def _bind_call_push_token(self):
        """绑定来电推送token"""
        if not self.http_token or not self.push_token:
            return

        url = f"{self.api.api_host}v1/api/user/token"
        
        headers = {
            "baseUrl": "formal",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Connection": "close",
            "bundleid": "com.lancens.wxdoorbell",
            "Token": self.http_token
        }

        data = {
            "push_token": self.push_token,
            "push_platform": "android",
            "language": "zh",
            "os_token": "",
            "os": "Android",
            "os_push_version": 1,
            "bundleid": "com.lancens.wxdoorbell",
            "phone_model": "phone:Xiaomi_Mi_10/App:叮叮智能_1.0.0/Android_11"
        }

        try:
            session = await self.api._get_session()
            async with session.post(url, json=data, headers=headers) as resp:
                if 200 <= resp.status < 300:
                    result = await resp.json()
                    if result.get("message") == "success":
                        _LOGGER.info("绑定来电推送token成功")
                        return True
                    else:
                        _LOGGER.error("绑定来电推送token失败: %s", result)
                        return False
                else:
                    _LOGGER.error("绑定来电推送token失败: HTTP %s", resp.status)
                    return False
        except Exception as e:
            _LOGGER.error("绑定来电推送token异常: %s", e)
            return False

    async def _bind_notify_push_token(self):
        """绑定消息推送token"""
        if not self.http_token or not self.push_token:
            return

        url = f"{self.api.api_host}v1/api/user/message/token"
        
        headers = {
            "baseUrl": "formal",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Connection": "close",
            "bundleid": "com.lancens.wxdoorbell",
            "Token": self.http_token
        }

        data = {
            "push_token": self.push_token,
            "push_platform": "android",
            "language": "zh",
            "os_token": "",
            "os": "Android",
            "os_push_version": 1,
            "bundleid": "com.lancens.wxdoorbell",
            "phone_model": "phone:Xiaomi_Mi_10/App:叮叮智能_1.0.0/Android_11"
        }

        try:
            session = await self.api._get_session()
            async with session.post(url, json=data, headers=headers) as resp:
                if 200 <= resp.status < 300:
                    result = await resp.json()
                    if result.get("message") == "success":
                        _LOGGER.info("绑定消息推送token成功")
                        return True
                    else:
                        _LOGGER.error("绑定消息推送token失败: %s", result)
                        return False
                else:
                    _LOGGER.error("绑定消息推送token失败: HTTP %s", resp.status)
                    return False
        except Exception as e:
            _LOGGER.error("绑定消息推送token异常: %s", e)
            return False

    def _send_message(self, cmd: int, data: bytes) -> bool:
        """发送消息到服务器"""
        with self._socket_lock:
            if not self._ssl_socket:
                _LOGGER.debug("无法发送消息: 连接未建立")
                return False

            try:
                # 构造消息头（小端序）
                header = struct.pack("<II", cmd, len(data))
                self._ssl_socket.sendall(header + data)
                _LOGGER.debug("发送命令: %d, 长度: %d", cmd, len(data))
                return True
            except (OSError, BrokenPipeError, ConnectionResetError, ssl.SSLError) as e:
                _LOGGER.error("发送失败: %s", e)
                self._disconnect()
                return False
            except Exception as e:
                _LOGGER.error("发送消息时发生未知错误: %s", e)
                self._disconnect()
                return False

    def _send_heartbeat(self) -> bool:
        """发送心跳包"""
        return self._send_message(self.CMD_HEARTBEAT, b"")

    def _receive_data(self, length: int) -> bytes:
        """接收指定长度的数据"""
        data = b""
        while len(data) < length:
            try:
                chunk = self._ssl_socket.recv(length - len(data))
                if not chunk:
                    _LOGGER.warning("接收数据时连接关闭")
                    return None
                data += chunk
            except OSError as e:
                if e.errno == 9:
                    _LOGGER.warning("文件描述符错误，连接已关闭")
                else:
                    _LOGGER.error("接收数据失败: %s", e)
                self._disconnect()
                return None
            except (BrokenPipeError, ConnectionResetError, ssl.SSLError) as e:
                _LOGGER.error("接收数据失败: %s", e)
                self._disconnect()
                return None
            except Exception as e:
                _LOGGER.error("接收数据时发生未知错误: %s", e)
                self._disconnect()
                return None
        return data


class DingDingCoordinator(DataUpdateCoordinator):
    """叮叮智能数据协调器"""

    def __init__(
        self,
        hass: HomeAssistant,
        api: DingDingAPI,
        push_listener: PushListener,
    ):
        self.api = api
        self.push_listener = push_listener
        self.devices = []
        self.last_unlock_events: Dict[str, dict] = {}
        self._refresh_timer = None

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=DEVICE_POLL_INTERVAL,
        )

    async def _async_update_data(self) -> dict:
        """定期或事件触发后刷新设备列表（同步电池电量、WiFi信号等）"""
        if not self.api.token:
            if not await self.api.login():
                _LOGGER.error("登录失败，无法获取设备列表")
                return {"devices": self.devices, "last_unlock_events": self.last_unlock_events}

        devices = await self.api.get_device_list()
        if devices:
            self.devices = devices

        return {
            "devices": self.devices,
            "last_unlock_events": self.last_unlock_events,
        }

    def schedule_refresh(self, delay: float = 4.0) -> None:
        """防抖延迟刷新设备列表（在设备唤醒上报事件后同步最新电池电量与信号）"""
        def _do_schedule():
            if self._refresh_timer is not None:
                self._refresh_timer.cancel()
            self._refresh_timer = self.hass.loop.call_later(
                delay,
                lambda: self.hass.async_create_task(self._async_run_scheduled_refresh()),
            )

        self.hass.loop.call_soon_threadsafe(_do_schedule)

    async def _async_run_scheduled_refresh(self) -> None:
        self._refresh_timer = None
        await self.async_request_refresh()

    def update_unlock_event(self, event_data: dict):
        """按设备 UID 记录最新开门事件"""
        uid = event_data.get("uid")
        if uid:
            self.last_unlock_events[uid] = event_data
        self.hass.loop.call_soon_threadsafe(
            lambda: self.async_update_listeners()
        )

    def update_device_online_type(self, uid: str, online_type: int):
        """根据实时推送更新设备在线/休眠状态 (21=在线, 20=离线/休眠)"""
        updated = False
        for device in self.devices:
            if device.get("uid") == uid:
                if device.get("online_type") != online_type:
                    device["online_type"] = online_type
                    updated = True
                break
        if updated:
            self.hass.loop.call_soon_threadsafe(
                lambda: self.async_update_listeners()
            )
