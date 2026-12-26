"""叮叮智能 - 门锁事件/推送规则解析（基于叮叮智能 App 1.6.5.9 解包规则）

包含三类规则：

1. 推送消息 `PushInfo`：顶层字段 uid/device/type/guid/other/info/aps(aps2)，
   其中 aps/aps2 为 JSON（内含 alert/message/name），`info` 为 Base64(JSON) 结构化的
   `LockEventInfo`。

2. `LockEventInfo`（event_device 为 LOCK_PUSH / BLE_PUSH / LOCK）：
   - LOCK_PUSH / BLE_PUSH 的 `event_type` 按 **十六进制** 解析：
     21(0x15)=开锁事件、20(0x14)=关锁、19(0x13)=反锁；
     开锁事件的 `content` 同样按十六进制解析：
       0=指纹开锁、1=用户密码开锁、2=刷卡开锁、3=遥控开锁、4=钥匙开锁、
       5=瞳孔开锁、6=掌静脉开锁、7=指静脉开锁、8=人脸开锁、9=App远程开锁、
       10=门内开锁、11=组合开锁、12=临时密码开锁、13=机械钥匙开锁、
       14=掌纹开锁、15=虚位密码开锁、17=蓝牙开锁、18=离线密码开锁
   - 旧版 `LOCK` 事件：`event_type` 为十进制字符串，"10"=开锁、"11"=关锁；
     开锁 `content` 为两位字符串："00"=指纹、"01"=用户密码、"02"=刷卡、
     "03"=App远程、"04"=钥匙、"05"=人脸。

3. 历史消息 `MessageEntity`（v1/api/user/app/event/time/stamp）：
   - type "2"：指纹开锁（旧版）
   - type "3"：用户密码开锁（旧版）
   - type "5"：BLE 事件，LockEventInfo 存放在 `img` 字段（Base64 JSON）
   - type "6"：门锁推送事件，LockEventInfo 存放在 `info` 字段（Base64 JSON）
"""
from __future__ import annotations

import base64
import json
import time
from datetime import datetime
from typing import Any, Dict, Optional

# ---------------------------------------------------------------------------
# 推送消息类型（PushInfo.TYPE_*）
# ---------------------------------------------------------------------------
PUSH_TYPE_PIR = "0"
PUSH_TYPE_CALL = "1"
PUSH_TYPE_FINGERPRINT_UNLOCK = "2"
PUSH_TYPE_PASSWORD_UNLOCK = "3"
PUSH_TYPE_LOW_POWER = "4"
PUSH_TYPE_UART = "5"
PUSH_TYPE_LOCK = "6"
PUSH_TYPE_OFFLINE = "20"
PUSH_TYPE_ONLINE = "21"

# ---------------------------------------------------------------------------
# LockEventInfo 事件类型（十六进制解析）
# ---------------------------------------------------------------------------
LOCK_EVENT_TYPE_BACK_LOCK = 19   # 0x13
LOCK_EVENT_TYPE_LOCK = 20        # 0x14
LOCK_EVENT_TYPE_UNLOCK = 21      # 0x15

# LOCK_PUSH / BLE_PUSH 开锁方式（content 十六进制）
LOCK_PUSH_UNLOCK_CONTENT_METHODS: Dict[int, str] = {
    0: "fingerprint",
    1: "password",        # 用户密码开锁
    2: "card",            # 刷卡开锁
    3: "remote",
    4: "key",
    5: "pupil",
    6: "palm_vein",
    7: "finger_vein",
    8: "face",
    9: "app_remote",
    10: "inside_lock",
    11: "combination",
    12: "temp_password",
    13: "mechanical",
    14: "palm_print",
    15: "scramble_pin",
    17: "bluetooth",
    18: "offline_password",
}

# 旧版 LOCK 事件开锁方式（content 两位字符串）
LEGACY_LOCK_UNLOCK_CONTENT_METHODS: Dict[str, str] = {
    "00": "fingerprint",
    "01": "password",     # 用户密码开锁
    "02": "card",         # 刷卡开锁
    "03": "app_remote",
    "04": "key",
    "05": "face",
}

# 开锁方式中文显示名（method -> 中文）
UNLOCK_METHOD_NAMES: Dict[str, str] = {
    "fingerprint": "指纹开锁",
    "password": "用户密码开锁",
    "card": "刷卡开锁",
    "face": "人脸开锁",
    "temp_password": "临时密码开锁",
    "offline_password": "离线密码开锁",
    "remote": "遥控开锁",
    "app_remote": "App远程开锁",
    "key": "钥匙开锁",
    "inside_lock": "门内开锁",
    "combination": "组合开锁",
    "pupil": "瞳孔开锁",
    "palm_vein": "掌静脉开锁",
    "finger_vein": "指静脉开锁",
    "palm_print": "掌纹开锁",
    "mechanical": "机械钥匙开锁",
    "scramble_pin": "虚位密码开锁",
    "bluetooth": "蓝牙开锁",
    "unlock": "开锁",
    "lock": "关锁",
    "back_lock": "反锁",
}

# LOCK_PUSH / BLE_PUSH 非开锁事件名称（十六进制 event_type）
LOCK_PUSH_EVENT_NAMES: Dict[int, str] = {
    0: "防撬报警",
    1: "强行开锁报警",
    2: "低温指纹开锁",
    3: "低温密码开锁",
    4: "低温刷卡开锁",
    5: "低温钥匙开锁",
    6: "低温遥控开锁",
    7: "门锁低电量",
    8: "窗户打开",
    9: "万能钥匙开锁",
    10: "停留超时报警",
    11: "烟雾报警",
    12: "燃气泄漏报警",
    13: "SOS紧急呼叫",
    14: "移动侦测报警",
    15: "钥匙未拔报警",
    16: "门未关好报警",
    17: "敲门报警",
    18: "门虚掩报警",
    19: "反锁",
    20: "关锁",
    21: "开锁",
    22: "门锁故障",
    23: "人脸开锁被冻结",
    24: "掌纹开锁被冻结",
    25: "防拆报警",
    26: "防劫持报警",
    27: "设备信息变更报警",
    28: "布防报警",
    29: "指静脉开锁被冻结",
    30: "添加用户",
    31: "删除用户",
    32: "删除用户",
    33: "App远程开锁",
    34: "离家模式开启",
    35: "离家模式关闭",
    36: "掌静脉开锁被冻结",
    37: "门铃报警",
    38: "门锁长时间未操作",
}

# 旧版 LOCK 事件的 event_type（十进制字符串）
LEGACY_LOCK_EVENT_NAMES: Dict[str, str] = {
    "11": "关锁",
    "12": "添加用户",
    "13": "删除用户",
    "14": "修改密码",
}

# MessageEntity.type 顶层历史消息类型（非 LockEventInfo 事件）
MESSAGE_TYPE_NAMES: Dict[str, str] = {
    "0": "移动侦测",
    "1": "门铃呼叫",
    "2": "指纹开锁",
    "3": "用户密码开锁",
    "4": "门锁低电量",
    "7": "低温报警",
    "8": "高温报警",
    "9": "噪音报警",
    "10": "紧急呼叫",
    "11": "滞留报警",
    "12": "室内呼叫",
    "20": "设备离线",
    "22": "解绑设备",
    "23": "添加设备",
}


def _to_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    try:
        text = str(value).strip()
        if not text:
            return default
        return int(float(text))
    except (TypeError, ValueError):
        return default


def decode_base64_text(value: Any) -> str:
    """解码 Base64 文本（兼容缺失 padding / URL-safe / 未编码的明文）"""
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    text = str(value).strip()
    if not text:
        return ""
    # 去掉 JSON 中可能出现的空白换行
    compact = "".join(text.split())
    try:
        padded = compact + "=" * (-len(compact) % 4)
        return base64.b64decode(padded, validate=False).decode("utf-8", errors="ignore").strip()
    except Exception:
        pass
    try:
        padded = compact + "=" * (-len(compact) % 4)
        return base64.urlsafe_b64decode(padded).decode("utf-8", errors="ignore").strip()
    except Exception:
        return ""


def decode_image_url(raw: Any) -> str:
    """解码抓拍图地址（原始 URL 或 Base64 编码的 OSS URL）"""
    if not raw or not isinstance(raw, str):
        return ""
    val = raw.strip()
    if not val:
        return ""
    if val.startswith(("http://", "https://")):
        return val
    decoded = decode_base64_text(val)
    if decoded.startswith(("http://", "https://")):
        return decoded
    return ""


def decode_event_info(raw: Any) -> Optional[Dict[str, Any]]:
    """解析 LockEventInfo（Base64(JSON) 或 JSON 字符串/字典）"""
    if raw is None:
        return None
    data: Any = raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        if not text.startswith("{"):
            text = decode_base64_text(text)
        if not text.startswith("{"):
            return None
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            return None
    if not isinstance(data, dict):
        return None
    return {
        "user_id": _to_int(data.get("user_id")),
        "user_name": str(data.get("user_name") or "").strip(),
        "event_type": str(data.get("event_type") if data.get("event_type") is not None else "").strip(),
        "event_device": str(data.get("event_device") or "").strip().upper(),
        "content": str(data.get("content") if data.get("content") is not None else "").strip(),
        "other": str(data.get("other") or ""),
        "app_user": str(data.get("app_user") or ""),
        "time_stamp": _to_int(data.get("time_stamp")),
        "orientation": _to_int(data.get("orientation")),
    }


def _parse_hex(value: Any) -> Optional[int]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return int(text, 16)
    except (TypeError, ValueError):
        return None


def classify_event_info(info: Dict[str, Any]) -> Dict[str, Any]:
    """根据 LockEventInfo 判断事件类型与开锁方式"""
    event_device = str(info.get("event_device") or "").upper()
    event_type_raw = str(info.get("event_type") or "").strip()
    content_raw = str(info.get("content") or "").strip()

    result: Dict[str, Any] = {
        "event_device": event_device,
        "event_type": event_type_raw,
        "event_type_value": None,
        "content": content_raw,
        "content_value": None,
        "kind": "other",
        "is_unlock": False,
        "method": None,
        "method_name": "",
        "event_name": "门锁事件",
    }

    if event_device in ("LOCK_PUSH", "BLE_PUSH"):
        event_type = _parse_hex(event_type_raw)
        result["event_type_value"] = event_type
        content_value = _parse_hex(content_raw)
        result["content_value"] = content_value

        if event_type == LOCK_EVENT_TYPE_UNLOCK:
            method = LOCK_PUSH_UNLOCK_CONTENT_METHODS.get(content_value, "unlock")
            result.update(
                {
                    "kind": "unlock",
                    "is_unlock": True,
                    "method": method,
                    "method_name": UNLOCK_METHOD_NAMES.get(method, "开锁"),
                    "event_name": UNLOCK_METHOD_NAMES.get(method, "开锁"),
                }
            )
        elif event_type == LOCK_EVENT_TYPE_LOCK:
            result.update(
                {
                    "kind": "lock",
                    "method": "lock",
                    "method_name": UNLOCK_METHOD_NAMES["lock"],
                    "event_name": UNLOCK_METHOD_NAMES["lock"],
                }
            )
        elif event_type == LOCK_EVENT_TYPE_BACK_LOCK:
            result.update(
                {
                    "kind": "back_lock",
                    "method": "back_lock",
                    "method_name": UNLOCK_METHOD_NAMES["back_lock"],
                    "event_name": UNLOCK_METHOD_NAMES["back_lock"],
                }
            )
        else:
            result["event_name"] = LOCK_PUSH_EVENT_NAMES.get(
                event_type, f"门锁事件({event_type_raw})"
            )
        return result

    if event_device == "LOCK":
        result["event_type_value"] = _to_int(event_type_raw, default=-1)
        content_norm = content_raw.zfill(2) if content_raw.isdigit() else content_raw
        result["content"] = content_norm
        result["content_value"] = _to_int(content_norm, default=-1)

        if event_type_raw == "10":
            method = LEGACY_LOCK_UNLOCK_CONTENT_METHODS.get(content_norm, "unlock")
            result.update(
                {
                    "kind": "unlock",
                    "is_unlock": True,
                    "method": method,
                    "method_name": UNLOCK_METHOD_NAMES.get(method, "开锁"),
                    "event_name": UNLOCK_METHOD_NAMES.get(method, "开锁"),
                }
            )
        elif event_type_raw == "11":
            result.update(
                {
                    "kind": "lock",
                    "method": "lock",
                    "method_name": UNLOCK_METHOD_NAMES["lock"],
                    "event_name": UNLOCK_METHOD_NAMES["lock"],
                }
            )
        else:
            result["event_name"] = LEGACY_LOCK_EVENT_NAMES.get(
                event_type_raw, f"门锁事件({event_type_raw})"
            )
        return result

    return result


def _iso_time(ts: int, fallback: str = "") -> str:
    if ts and ts > 0:
        try:
            return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")
        except (OverflowError, OSError, ValueError):
            pass
    return fallback or ""


def parse_message_record(item: Dict[str, Any], uid: Optional[str] = None) -> Dict[str, Any]:
    """将历史消息接口返回的 MessageEntity 转为统一的记录结构"""
    if not isinstance(item, dict):
        item = {}
    item_uid = str(item.get("uid") or "")

    msg_type = str(item.get("type") if item.get("type") is not None else "").strip()
    time_stamp = _to_int(item.get("time_stamp"))
    event_guid = str(item.get("event_guid") or "")
    remarks = str(item.get("remarks") or "").strip()
    name = str(item.get("name") or "").strip()

    info: Optional[Dict[str, Any]] = None
    classified: Dict[str, Any] = {
        "event_device": "",
        "event_type": "",
        "event_type_value": None,
        "content": "",
        "content_value": None,
        "kind": "other",
        "is_unlock": False,
        "method": None,
        "method_name": "",
        "event_name": MESSAGE_TYPE_NAMES.get(msg_type, "门锁事件"),
    }

    if msg_type == "6":
        info = decode_event_info(item.get("info"))
        if info:
            classified = classify_event_info(info)
    elif msg_type == "5":
        # 旧版 BLE 事件：LockEventInfo 放在 img 字段
        info = decode_event_info(item.get("img"))
        if info:
            classified = classify_event_info(info)
    elif msg_type == "2":
        classified.update(
            {
                "kind": "unlock",
                "is_unlock": True,
                "method": "fingerprint",
                "method_name": UNLOCK_METHOD_NAMES["fingerprint"],
                "event_name": UNLOCK_METHOD_NAMES["fingerprint"],
            }
        )
    elif msg_type == "3":
        classified.update(
            {
                "kind": "unlock",
                "is_unlock": True,
                "method": "password",
                "method_name": UNLOCK_METHOD_NAMES["password"],
                "event_name": UNLOCK_METHOD_NAMES["password"],
            }
        )

    user_name = remarks or (info.get("user_name") if info else "") or ""
    user_id = info.get("user_id", 0) if info else _to_int(item.get("user_id"))

    img_url = decode_image_url(item.get("img"))
    if not img_url:
        img_url = decode_image_url(item.get("m_oss_url"))

    method = classified.get("method")
    method_name = classified.get("method_name") or ""
    is_unlock = bool(classified.get("is_unlock"))

    if is_unlock and method_name:
        message = f"{user_name} - {method_name}" if user_name else method_name
    else:
        message = f"{user_name} - {classified.get('event_name', '门锁事件')}".strip(" -")

    record: Dict[str, Any] = {
        "uid": item_uid,
        "record_id": event_guid or f"history-{msg_type}-{time_stamp}-{item.get('id', '')}",
        "source": "history",
        "type": msg_type,
        "time": str(item.get("time") or "") or _iso_time(time_stamp),
        "time_iso": _iso_time(time_stamp),
        "time_stamp": time_stamp,
        "event_device": classified.get("event_device", ""),
        "event_type": classified.get("event_type", ""),
        "event_type_value": classified.get("event_type_value"),
        "content": classified.get("content", ""),
        "content_value": classified.get("content_value"),
        "kind": classified.get("kind", "other"),
        "is_unlock": is_unlock,
        "method": method,
        "method_name": method_name,
        "event_name": classified.get("event_name", "门锁事件"),
        "user_id": user_id,
        "user_name": user_name,
        "remarks": remarks,
        "member_name": name,
        "event_user_id": str(item.get("event_user_id") or ""),
        "message": message,
        "event_guid": event_guid,
        "img_url": img_url,
        "has_image": bool(img_url),
    }
    if uid is not None and item_uid and item_uid != uid:
        record["_wrong_uid"] = True
    return record


def parse_history_items(
    items: Any,
    uid: Optional[str] = None,
) -> list[Dict[str, Any]]:
    """解析历史接口 data 列表并按时间倒序返回"""
    if not isinstance(items, list):
        return []
    records: list[Dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        item_uid = str(item.get("uid") or "")
        if uid and item_uid and item_uid != uid:
            continue
        rec = parse_message_record(item)
        rec.pop("_wrong_uid", None)
        records.append(rec)
    records.sort(key=lambda r: r.get("time_stamp") or 0, reverse=True)
    return records


def normalize_push_payload(push_info: Dict[str, Any]) -> Dict[str, Any]:
    """展开推送 JSON 中的 aps / aps2 字段（兼容 JSON 字符串与对象）"""
    data: Dict[str, Any] = dict(push_info or {})

    aps_obj: Dict[str, Any] = {}
    aps = data.get("aps")
    if isinstance(aps, dict):
        aps_obj = aps
    elif isinstance(aps, str) and aps.strip():
        text = aps.strip()
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                aps_obj = parsed
        except (ValueError, TypeError):
            decoded = decode_base64_text(text)
            if decoded.startswith("{"):
                try:
                    parsed = json.loads(decoded)
                    if isinstance(parsed, dict):
                        aps_obj = parsed
                except (ValueError, TypeError):
                    pass

    if not aps_obj and isinstance(data.get("aps2"), str) and data["aps2"].strip():
        text = decode_base64_text(data["aps2"]) or data["aps2"]
        if text.startswith("{"):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    aps_obj = parsed
            except (ValueError, TypeError):
                pass

    for key in ("alert", "message", "name", "sound", "other"):
        if not data.get(key) and aps_obj.get(key):
            data[key] = aps_obj[key]
    return data


def _classify_message_text(text: str) -> Dict[str, Any]:
    """从推送 message/alert 文本回退识别开锁方式（支持中英文）"""
    low = (text or "").lower()
    result: Dict[str, Any] = {
        "kind": "other",
        "is_unlock": False,
        "method": None,
        "method_name": "",
        "event_name": "",
    }
    if not low.strip():
        return result

    # 关锁/反锁（先判断，避免 "unlocked" 中包含 "locked" 的误判）
    if "反锁" in low or "back lock" in low or "back locking" in low:
        result.update(
            {
                "kind": "back_lock",
                "method": "back_lock",
                "method_name": UNLOCK_METHOD_NAMES["back_lock"],
                "event_name": UNLOCK_METHOD_NAMES["back_lock"],
            }
        )
        return result
    if "关锁" in low or "上锁" in low or "door locked" in low or "door is locked" in low:
        result.update(
            {
                "kind": "lock",
                "method": "lock",
                "method_name": UNLOCK_METHOD_NAMES["lock"],
                "event_name": UNLOCK_METHOD_NAMES["lock"],
            }
        )
        return result

    # 开锁方式关键字（顺序很重要：临时/离线密码必须在“密码开锁”之前）
    patterns = [
        (("指纹开锁", "指纹", "finger unlock", "fingerprint"), "fingerprint"),
        (("人脸开锁", "人脸解锁", "人脸", "face unlock", "face"), "face"),
        (("临时密码", "temporary password", "temp password"), "temp_password"),
        (("离线密码", "offline password"), "offline_password"),
        (("用户密码", "密码开锁", "password unlock", "password"), "password"),
        (("远程开锁", "app unlock", "app remote", "remote unlock", "remote"), "app_remote"),
        (("刷卡开锁", "刷卡", "卡开锁", "card unlock", "card"), "card"),
        (("钥匙开锁", "钥匙", "key unlock", "key"), "key"),
        (("门内开锁", "inside unlock", "unlock from the inside"), "inside_lock"),
        (("组合开锁", "combination"), "combination"),
        (("掌静脉", "palm vein"), "palm_vein"),
        (("指静脉", "finger vein"), "finger_vein"),
        (("掌纹", "palm print"), "palm_print"),
        (("虚位密码", "scramble"), "scramble_pin"),
        (("蓝牙开锁", "bluetooth"), "bluetooth"),
    ]
    for keywords, method in patterns:
        if any(k in low for k in keywords):
            method_name = UNLOCK_METHOD_NAMES.get(method, method)
            result.update(
                {
                    "kind": "unlock",
                    "is_unlock": True,
                    "method": method,
                    "method_name": method_name,
                    "event_name": method_name,
                }
            )
            return result

    # 文案只写了“开锁/解锁”但看不出方式
    if "开锁" in low or "解锁" in low or "unlock" in low:
        result.update(
            {
                "kind": "unlock",
                "is_unlock": True,
                "method": "unlock",
                "method_name": UNLOCK_METHOD_NAMES["unlock"],
                "event_name": UNLOCK_METHOD_NAMES["unlock"],
            }
        )
    return result


def parse_push_event(push_info: Dict[str, Any]) -> Dict[str, Any]:
    """解析推送消息，返回统一的开锁状态事件字段"""
    data = normalize_push_payload(push_info)

    payload_type = str(data.get("type") if data.get("type") is not None else "").strip()
    uid = str(data.get("uid") or "")
    message = str(data.get("message") or "")
    alert = str(data.get("alert") or "")
    name = str(data.get("name") or "")
    other = data.get("other") or ""
    img_url = decode_image_url(other)
    event_guid = str(data.get("guid") or "")

    info = decode_event_info(data.get("info"))

    classified: Dict[str, Any] = {
        "event_device": "",
        "event_type": "",
        "event_type_value": None,
        "content": "",
        "content_value": None,
        "kind": "other",
        "is_unlock": False,
        "method": None,
        "method_name": "",
        "event_name": "",
    }
    if info:
        classified = classify_event_info(info)

    user_id = info.get("user_id", 0) if info else 0
    user_name = (info.get("user_name") or "").strip() if info else ""
    time_stamp = info.get("time_stamp", 0) if info else 0

    kind = classified.get("kind", "other")
    method = classified.get("method")
    method_name = classified.get("method_name") or ""
    is_unlock = bool(classified.get("is_unlock"))

    # 兼容旧版独立推送类型：2=指纹开锁、3=密码开锁
    if payload_type == PUSH_TYPE_FINGERPRINT_UNLOCK:
        if not is_unlock:
            method, method_name = "fingerprint", UNLOCK_METHOD_NAMES["fingerprint"]
        kind, is_unlock = "unlock", True
    elif payload_type == PUSH_TYPE_PASSWORD_UNLOCK:
        if not is_unlock:
            method, method_name = "password", UNLOCK_METHOD_NAMES["password"]
        kind, is_unlock = "unlock", True
    elif payload_type == PUSH_TYPE_LOCK and (not info or not info.get("event_device")):
        # type=6 无结构化 LockEventInfo 时按 message/alert 文案回退识别
        text_cls = _classify_message_text(f"{message} {alert}")
        if text_cls.get("kind") != "other":
            classified = {**classified, **text_cls}
            kind = classified.get("kind", "other")
            method = classified.get("method")
            method_name = classified.get("method_name") or ""
            is_unlock = bool(classified.get("is_unlock"))

    if is_unlock and method_name == "":
        method = method or "unlock"
        method_name = UNLOCK_METHOD_NAMES.get(method, "开锁")

    summary = ""
    if is_unlock:
        summary = f"{method_name} - {user_name}" if user_name else method_name
    elif kind in ("lock", "back_lock"):
        summary = method_name or UNLOCK_METHOD_NAMES.get(kind, "")

    return {
        "uid": uid,
        "push_type": payload_type,
        "type": payload_type,
        "message": message,
        "alert": alert,
        "name": name,
        "img_url": img_url,
        "event_guid": event_guid,
        "info": info,
        "event_device": classified.get("event_device", ""),
        "event_type": classified.get("event_type", ""),
        "event_type_value": classified.get("event_type_value"),
        "content": classified.get("content", ""),
        "content_value": classified.get("content_value"),
        "kind": kind,
        "is_unlock": is_unlock,
        "method": method,
        "method_name": method_name,
        "event_name": classified.get("event_name", ""),
        "user_id": user_id,
        "user_name": user_name,
        "time_stamp": time_stamp,
        "summary": summary,
    }


def record_from_push_event(event_data: Dict[str, Any]) -> Dict[str, Any]:
    """将推送触发的事件数据（dingding_smart_door_unlock）转成历史记录结构"""
    uid = str(event_data.get("uid") or "")
    time_stamp = _to_int(event_data.get("time_stamp"))
    if time_stamp <= 0:
        time_stamp = int(time.time())
    method = event_data.get("method") or "unlock"
    method_name = event_data.get("method_name") or UNLOCK_METHOD_NAMES.get(method, "开锁")
    event_type = str(event_data.get("event_type") or "")
    content = str(event_data.get("content") or "")
    event_guid = str(event_data.get("event_guid") or "")
    user_name = str(event_data.get("user_name") or "")
    summary = event_data.get("summary") or (
        f"{method_name} - {user_name}" if user_name else method_name
    )
    record_id = event_guid or f"push-{event_type}-{content}-{time_stamp}-{method}"
    img_url = str(event_data.get("img_url") or "")
    return {
        "uid": uid,
        "record_id": record_id,
        "source": "push",
        "type": str(event_data.get("push_type") or ""),
        "time": _iso_time(time_stamp),
        "time_iso": _iso_time(time_stamp),
        "time_stamp": time_stamp,
        "event_device": str(event_data.get("event_device") or ""),
        "event_type": event_type,
        "event_type_value": event_data.get("event_type_value"),
        "content": content,
        "content_value": event_data.get("content_value"),
        "kind": "unlock",
        "is_unlock": True,
        "method": method,
        "method_name": method_name,
        "event_name": method_name,
        "user_id": _to_int(event_data.get("user_id")),
        "user_name": user_name,
        "remarks": "",
        "event_user_id": "",
        "message": summary,
        "event_guid": event_guid,
        "img_url": img_url,
        "has_image": bool(img_url),
    }