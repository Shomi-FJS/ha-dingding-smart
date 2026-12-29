# 叮叮智能 - Home Assistant 集成

基于逆向的Python推送实现的Home Assistant自定义集成，支持叮叮智能门铃/摄像头的开门事件监控、远程开锁等功能。

## 功能特性

- ✅ 门锁设备映射（原生支持 HA `lock` 平台，开锁状态联动，5秒自动上锁）
- ✅ 设备与实体归入（支持 HA 设备注册表，将门锁、传感器、二进制传感器归入统一设备）
- ✅ 实时推送监听（基于SSL/TLS）
- ✅ 开锁状态推送（结构化解析用户密码开锁、刷卡开锁、指纹、人脸、临时密码等）
- ✅ 开锁历史记录查看（开锁记录传感器 + `dingding_smart.get_unlock_history` 服务）
- ✅ 用户密码 / 刷卡开锁实时推送到局域网小爱音箱（`POST http://192.168.1.2:8765/lock-event`，自动排除 App / 巴法云 / API 远程开锁）
- ✅ 门铃呼叫通知
- ✅ 设备在线/离线状态
- ✅ 多种报警事件（PIR移动侦测、低电量、温度报警等）
- ✅ 门锁状态传感器（自动5秒恢复）
- ✅ 完全脱离Android系统运行
- ✅ Token持久化存储
- ✅ 线程安全的事件处理

## GitHub仓库

📦 **GitHub地址**: https://github.com/roundRekt/ha-dingding-smart

## 安装指南

### 方法 1：通过 HACS 自定义存储库安装（推荐）

本集成支持通过 HACS（Home Assistant Community Store）添加自定义存储库安装，后续可直接在 HACS 内一键更新：

1. 打开 Home Assistant，在左侧边栏点击 **HACS**
2. 点击右上角 **三个点 (⋮)** 菜单，选择 **自定义存储库**（Custom repositories）
3. 在弹出的窗口中填入：
   - **存储库**：`https://github.com/roundRekt/ha-dingding-smart`
   - **类别**：选择 **集成**（Integration）
4. 点击 **添加**（Add），等待添加完成
5. 在 HACS 集成列表中搜索并进入 **叮叮智能**，点击右下角 **下载**（Download）
6. 下载完成后，**重启 Home Assistant**

---

### 方法 2：手动安装（备用）

如果不使用 HACS，也可以直接手动部署：

1. 下载或克隆本仓库代码
2. 将 `custom_components/dingding_smart` 文件夹复制到你的 Home Assistant 配置目录的 `custom_components/` 目录下：
   ```bash
   # 默认配置目录
   cp -r custom_components/dingding_smart ~/.homeassistant/custom_components/

   # 对于 Docker 安装环境
   cp -r custom_components/dingding_smart /path/to/your/homeassistant/config/custom_components/

   # 对于 Home Assistant OS
   # 通过 Samba、FTP 或 SSH 传输到 /config/custom_components/ 目录下
   ```
3. 重启 Home Assistant

---

### 添加集成与配置

重启完成后，即可在 Home Assistant 界面中添加设备：

1. 打开 Home Assistant，进入 **设置** → **设备与服务**
2. 点击右下角 **添加集成**
3. 搜索 **叮叮智能**（或 `dingding`）并点击
4. 在配置界面填写账号信息：
   - **用户名/手机号**：叮叮智能 App 的登录账号（手机号）
   - **密码**：叮叮智能 App 登录密码
   - **服务器区域**：选择账号所在的服务器区域（中国 / 欧洲 / 美国）
5. 点击 **提交**，系统将自动验证登录并自动发现加载所有门锁与传感器设备

## 配置

### 基本配置

| 字段 | 说明 | 示例 |
|------|------|------|
| 用户名 | 叮叮智能App的登录账号 | `13800138000` |
| 密码 | 叮叮智能App的登录密码 | `your_password` |
| 服务器区域 | 选择服务器所在区域 | `中国` / `欧洲` / `美国` |

### 可选配置

在 `configuration.yaml` 中添加以下可选配置：

```yaml
dingding_smart:
  username: 13800138000
  password: your_password
  server_region: cn  # cn, eu, us
  device_uid: "your_device_uid"  # 可选：只监听指定设备
  user_id: 12742576  # 可选：用户ID
  imei: "your_imei"  # 可选：设备IMEI号，用于推送绑定
```

## 实体与设备归入

本集成支持 Home Assistant 设备注册表（Device Registry），会将每个门锁设备的门锁实体、传感器、二进制传感器统一归入到同一个设备卡片下。

### 摄像头实体 (Camera)

| 实体ID | 名称 | 说明 |
|---------|------|------|
| `camera.{device_name}_门铃画面` | 门铃画面 | 可视门铃抓拍摄像头。支持静态抓拍与实时流（走 HA 原生 `/api/camera_proxy_stream`，不额外开本地服务，适配 Web / Android / iOS App）；打开实时画面时会自动轮询云端最新抓拍，观看结束后停止轮询。 |

### 门锁实体 (Lock)

| 实体ID | 名称 | 说明 |
|---------|------|------|
| `lock.{device_name}_lock` | 门锁 | 原生门锁实体。平时为已锁定状态；检测到开门事件后自动切换为开锁状态，并在 5 秒后自动恢复为已锁定。支持在 HA 中手动锁定。 |

### 传感器实体 (Sensor)

集成会为每个设备创建以下传感器：

| 实体ID | 名称 | 说明 |
|---------|------|------|
| `sensor.{device_name}_battery` | 电池电量 | 设备电池电量百分比 |
| `sensor.{device_name}_wifi_signal` | WiFi信号 | 设备WiFi信号强度 |
| `sensor.{device_name}_status` | 设备状态 | 设备当前状态 |
| `sensor.{device_name}_last_unlock` | 最后开锁 | 最后一次开锁事件信息（含开锁方式与用户） |
| `sensor.{device_name}_unlock_history` | 开锁记录 | 最近开锁历史记录列表（默认缓存 30 条，含用户密码开锁、刷卡开锁） |
| `sensor.{device_name}_online` | 在线状态 | 设备在线状态布尔值 |
| `sensor.{device_name}_version` | 固件版本 | 设备固件版本信息 |
| `sensor.{device_name}_uid` | 设备UID | 设备唯一标识符 |
| `sensor.{device_name}_online_type` | 在线类型 | 连接类型（WiFi/有线/4G） |
| `sensor.{device_name}_update_time` | 最后更新 | 设备最后更新时间 |

### 二进制传感器实体 (Binary Sensor)

| 实体ID | 名称 | 说明 |
|---------|------|------|
| `binary_sensor.{device_name}_door_lock` | 门内开锁状态 | 门内开锁状态（5秒自动恢复） |
| `binary_sensor.{device_name}_outside_door_unlock` | 门外开锁状态 | 门外开锁状态（5秒自动恢复） |

## 事件

集成会触发以下Home Assistant事件：

### 开门事件

**事件名**: `dingding_smart_door_unlock`

**数据**:
```json
{
  "uid": "device_uid",
  "method": "password|card|fingerprint|inside_lock",
  "method_name": "用户密码开锁|刷卡开锁|指纹开锁|门内开锁",
  "user_name": "张三",
  "summary": "用户密码开锁 - 张三",
  "event_device": "LOCK_PUSH",
  "event_type": "15",
  "content": "1",
  "event_guid": "推送guid",
  "time_stamp": 1766600000,
  "message": "开门消息",
  "alert": "提示信息",
  "name": "设备名称",
  "img_url": "抓拍图地址"
}
```

**开锁方法 (`method`)**:
- `fingerprint`: 指纹开锁
- `password`: 用户密码开锁
- `card`: 刷卡开锁
- `face`: 人脸开锁
- `temp_password`: 临时密码开锁
- `offline_password`: 离线密码开锁
- `remote`: 遥控开锁
- `app_remote`: App远程开锁
- `key`: 钥匙开锁
- `inside_lock`: 门内开锁
- `combination`: 组合开锁
- `pupil` / `palm_vein` / `finger_vein` / `palm_print` / `mechanical` / `scramble_pin` / `bluetooth`: 其他开锁方式

**关锁事件**: `dingding_smart_door_lock`（`method` 为 `lock` 关锁或 `back_lock` 反锁）

### 门铃呼叫事件

**事件名**: `dingding_smart_door_call`

**数据**:
```json
{
  "uid": "device_uid",
  "message": "呼叫消息",
  "alert": "提示信息",
  "name": "设备名称"
}
```

### 设备离线事件

**事件名**: `dingding_smart_door_offline`

**数据**:
```json
{
  "uid": "device_uid",
  "message": "离线消息",
  "alert": "提示信息",
  "name": "设备名称"
}
```

### 设备上线事件

**事件名**: `dingding_smart_door_online`

**数据**:
```json
{
  "uid": "device_uid",
  "message": "上线消息",
  "alert": "提示信息",
  "name": "设备名称"
}
```

### 报警事件

**事件名**: `dingding_smart_alarm`

**数据**:
```json
{
  "uid": "device_uid",
  "type": "0|4|8|9|10",
  "message": "报警消息",
  "alert": "提示信息",
  "name": "设备名称"
}
```

**报警类型**:
- `0`: PIR移动侦测
- `4`: 低电量
- `8`: 低温报警
- `9`: 高温报警
- `10`: 声音报警

## 开锁历史记录查看

集成新增 `sensor.{device_name}_unlock_history`（开锁记录）传感器和 `dingding_smart.get_unlock_history` 服务，数据来自官方 App 消息页历史接口 `POST v1/api/user/app/event/time/stamp`。默认只保留开锁记录，包含**用户密码开锁**与**刷卡开锁**。

### 1. 开锁记录传感器

- 实体：`sensor.{device_name}_unlock_history`
- 状态：最新一条开锁记录摘要，例如 `张三 - 用户密码开锁`、`李四 - 刷卡开锁`
- 属性：
  - `records`：最近开锁记录列表（时间、`method`、`method_name`、`user_name`、`message`、`event_guid` 等）
  - `count`：缓存记录条数（最多 30 条）
  - `method_counts`：按开锁方式统计，例如 `{"password": 2, "card": 1}`
  - `last_unlock_time` / `last_unlock_method` / `last_unlock_user`
  - `updated_at` / `start_time` / `end_time`
- 启动后自动加载最近 7 天记录；每次收到开锁推送会立即写入缓存，并在 6 秒后回查云端补齐用户名、抓拍图等信息。
- 手动刷新：在“开发者工具 → 动作”中调用 `homeassistant.update_entity` 并选择该传感器，即可重新拉取最近 24 小时记录。

### 2. 查询开锁历史服务

服务名：`dingding_smart.get_unlock_history`（开发者工具 → 动作 → 叮叮智能: 查看开锁历史，支持返回响应数据）

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `uid` | 字符串 | 全部设备 | 指定门锁设备 UID |
| `hours` | 整数 | 24 | 查询最近 N 小时（1–720） |
| `start_time` | 时间戳/字符串 | - | 开始时间（Unix 秒或 ISO 时间），填写后忽略 `hours` |
| `end_time` | 时间戳/字符串 | 当前时间 | 结束时间 |
| `limit` | 整数 | 50 | 返回条数上限（1–200） |
| `only_unlock` | 布尔 | true | 仅返回开锁记录；false 时同时返回关锁/反锁等事件 |
| `methods` | 列表 | 全部 | 按开锁方式过滤，如 `[password, card]` |

调用示例（自动化 / 脚本）：

```yaml
action: dingding_smart.get_unlock_history
data:
  hours: 24
  methods:
    - password
    - card
  limit: 20
response_variable: unlock_history
```

返回结构：

```json
{
  "count": 2,
  "start_time": 1766500000,
  "end_time": 1766586400,
  "records": [
    {
      "uid": "device_uid",
      "device_name": "客厅门锁",
      "time": "2026-12-26 09:01:00",
      "time_stamp": 1766710860,
      "method": "card",
      "method_name": "刷卡开锁",
      "user_name": "李四",
      "message": "李四 - 刷卡开锁",
      "event_device": "LOCK_PUSH",
      "event_type": "15",
      "content": "2",
      "has_image": true,
      "img_url": "https://..."
    }
  ]
}
```

### 3. 仪表盘展示示例

```yaml
type: markdown
title: 最近开锁记录
content: |
  {% set records = state_attr('sensor.ke_ting_men_suo_kai_suo_ji_lu', 'records') or [] %}
  {% for r in records[:10] %}
  - {{ r.time }} · {{ r.method_name }}{% if r.user_name %} · {{ r.user_name }}{% endif %}
  {% endfor %}
```

## 局域网小爱音箱开锁播报

当门锁收到**用户密码开锁**（`method=password`）或**刷卡开锁**（`method=card`）的实时推送时，集成会立即向局域网小爱音箱的 `LockEventServer` 发送一条开锁事件，由音箱播放“开锁”语音（接口说明见 `D:\a\mico-ha\home-assistant\lock-event-api.md`）。

- 推送地址：`POST http://192.168.1.2:8765/lock-event`（JSON，读取超时 5 秒）
- 请求体示例：

```json
{
  "state": "unlocked",
  "method": "password",
  "lock": "我家的智能锁",
  "ts": 1798268603,
  "event": "unlock",
  "message": "用户密码开锁 - 张三"
}
```

- 仅 `method` 为 `password`（用户密码）或 `card`（刷卡）的开锁事件会触发推送；指纹、人脸、临时密码、离线密码、指纹/掌静脉等不会播报
- **不播报远程开锁**：
  - App 远程开锁（`app_remote` / 推送 `event_type=33` 等）按开锁方式直接过滤
  - 巴法云开锁、HA / 外部 API 调用 `lock.unlock`、门铃唤醒自动开锁都走 `DingDingLock.async_unlock` / `_execute_channel_a_unlock`，发起时会打标并在 5 秒抑制窗口内忽略可能回推的远程开锁事件（远程事件本身也会按 `method` 过滤）
- 同一事件（按 `event_guid` 或 `uid + method + time_stamp`）60 秒内只推送一次，避免重复播报；发送失败不会占用去重缓存，便于回推或重试
- 推送复用同一个异步 HTTP 会话，不阻塞 HA 事件循环；建连类瞬时失败自动快速重试（最多 3 次），HTTP 5xx 也会重试，请求超时后不盲目重发以免重复播报

## 自动化示例

### 1. 开门时发送通知

```yaml
automation:
  - alias: "门铃开门通知"
    trigger:
      - platform: event
        event_type: dingding_smart_door_unlock
    action:
      - service: notify.mobile_app_your_phone
        data:
          title: "门铃开门通知"
          message: "{{ trigger.event.data.summary or trigger.event.data.method_name or trigger.event.data.method }}"
```

### 1.1 用户密码 / 刷卡开锁推送通知

```yaml
automation:
  - alias: "密码或刷卡开锁通知"
    trigger:
      - platform: event
        event_type: dingding_smart_door_unlock
    condition:
      - condition: template
        value_template: "{{ trigger.event.data.method in ['password', 'card'] }}"
    action:
      - service: notify.mobile_app_your_phone
        data:
          title: "{{ trigger.event.data.method_name }}"
          message: "{{ trigger.event.data.summary }}"
```

### 2. 门内开锁时发送通知

```yaml
automation:
  - alias: "门内开锁提醒"
    trigger:
      - platform: event
        event_type: dingding_smart_door_unlock
    condition:
      - condition: template
        value_template: "{{ trigger.event.data.method == 'inside_lock' }}"
    action:
      - service: notify.mobile_app_your_phone
        data:
          title: "门内开锁"
          message: "有人在门内开锁了！"
```

### 3. 门铃呼叫时播放声音

```yaml
automation:
  - alias: "门铃呼叫提醒"
    trigger:
      - platform: event
        event_type: dingding_smart_door_call
    action:
      - service: media_player.play_media
        target:
          entity_id: media_player.speaker
        data:
          media_content_id: "doorbell_sound.mp3"
          media_content_type: music
```

### 4. 设备离线时报警

```yaml
automation:
  - alias: "门铃离线报警"
    trigger:
      - platform: event
        event_type: dingding_smart_door_offline
    action:
      - service: notify.mobile_app_your_phone
        data:
          title: "门铃离线警告"
          message: "门铃设备 {{ trigger.event.data.name }} 已离线！"
```

### 5. 指纹开锁时记录日志

```yaml
automation:
  - alias: "指纹开锁记录"
    trigger:
      - platform: event
        event_type: dingding_smart_door_unlock
    condition:
      - condition: template
        value_template: "{{ trigger.event.data.method == 'fingerprint' }}"
    action:
      - service: logbook.log
        data:
          name: "门铃"
          message: "指纹开锁 - {{ trigger.event.data.name }}"
```

## 故障排除

### 登录失败

**错误**: `auth_error`

**解决方法**:
- 检查用户名和密码是否正确
- 确认账号可以在叮叮智能App中正常登录
- 检查服务器区域是否选择正确

### 未找到设备

**错误**: `no_devices`

**解决方法**:
- 确认账号下已绑定设备
- 在叮叮智能App中检查设备是否在线
- 尝试重新登录叮叮智能App

### 推送连接失败

**症状**: 无法接收推送消息

**解决方法**:
- 检查网络连接
- 确认推送服务器地址和端口正确
- 查看Home Assistant日志获取详细错误信息
- 尝试使用测试脚本单独测试推送连接

### SSL连接错误

**症状**: `SSL handshake failed`

**解决方法**:
- 检查系统时间是否正确
- 确认防火墙没有阻止SSL连接
- 尝试重启Home Assistant
- 查看日志确认SSL证书验证已禁用

### 门锁状态不更新

**症状**: 门锁状态一直显示开锁

**解决方法**:
- 检查Home Assistant日志是否有错误
- 确认推送服务已连接
- 查看事件日志确认收到开门事件
- 重启Home Assistant

## 技术细节

### 远程开锁协议（基于叮叮智能 App 1.6.5.9 逆向）

点击开锁时优先走官方 App 同款云端接口：

- **接口**: `POST https://{region}iot.lancens.com:6448/v1/api/app/open/lock`
- **请求头**: `baseUrl: formal`、`Token: <登录token>`、`bundleid: com.lancens.wxdoorbell`
- **请求体**:
  ```json
  {
    "apikey": "599dddd296b3be82bec52a8e09ead75e",
    "uuid": "<设备UID>",
    "time": 1798000000,
    "sign": "sha1(Token + apikey + uuid + API_PUBLIC_KEY + time)"
  }
  ```
- **结果**: `{"message":"success"}` 表示开锁成功；`device offline` 表示设备离线；`not sharing time` 表示不在分享时段

若云端开锁失败，会回退到原有通道 A（`IVIEWSAVAPIs` TLS:11201，命令 `10001` 登录 → `1000/244` 上报用户名 → `100` 开锁）以及等待门铃唤醒的机制。

### 开锁事件与历史记录解析规则（基于叮叮智能 App 1.6.5.9 解包）

推送 `CMD_PUSH` 的 JSON 包含顶层 `uid / type / guid / other / info / aps(aps2)`；其中 `aps`（或 Base64 编码的 `aps2`）为 `{alert, message, name}`，`info` 为 Base64(JSON) 的 `LockEventInfo`：

```json
{
  "user_id": 12,
  "user_name": "张三",
  "event_type": "15",
  "event_device": "LOCK_PUSH",
  "content": "1",
  "other": "",
  "time_stamp": 1766600000
}
```

- `event_device = LOCK_PUSH / BLE_PUSH` 时，`event_type` 按**十六进制**解析：
  - `15`(0x15=21) 开锁，`14`(20) 关锁，`13`(19) 反锁
  - 开锁时 `content` 按**十六进制**解析：`0` 指纹、`1` 用户密码开锁、`2` 刷卡开锁、`3` 遥控、`4` 钥匙、`5` 瞳孔、`6` 掌静脉、`7` 指静脉、`8` 人脸、`9` App远程、`A` 门内开锁、`B` 组合、`C` 临时密码、`D` 机械钥匙、`E` 掌纹、`F` 虚位密码、`11` 蓝牙、`12` 离线密码
- `event_device = LOCK`（旧版）时，`event_type` 为十进制字符串：`10` 开锁、`11` 关锁；`content` 为 `00` 指纹、`01` 用户密码、`02` 刷卡、`03` App远程、`04` 钥匙、`05` 人脸
- 旧版独立推送：`type=2` 指纹开锁、`type=3` 用户密码开锁
- 历史消息接口 `MessageEntity`：
  - `type=5`：LockEventInfo 放在 `img` 字段（Base64 JSON）
  - `type=6`：LockEventInfo 放在 `info` 字段（Base64 JSON），抓拍图地址在 `img`（Base64 URL）
  - `type=2` 指纹开锁（旧版）、`type=3` 用户密码开锁（旧版）
- 无结构化 `info` 的 `type=6` 推送回退按 `message/alert` 文案识别（兼容中英文）

历史接口：

- **接口**: `POST https://{region}iot.lancens.com:6448/v1/api/user/app/event/time/stamp`
- **请求体**: `{"raw_time": 当天0点秒级时间戳, "start_time": 开始秒级时间戳, "end_time": 结束秒级时间戳, "page": 0, "page_number": 50}`
- **返回**: `data` 为 `MessageEntity` 列表

### 推送协议

- **协议**: SSL/TLS over TCP
- **端口**: 11001
- **消息格式**: 8字节消息头 + JSON数据体
- **字节序**: 小端序
- **心跳超时**: 130秒
- **重连机制**: 自动重连，最大重试次数5次
- **SSL证书**: 已禁用证书验证（兼容性优化）

### 消息头格式

```
[0-3]   命令类型 (CMD) - 4字节，小端序
[4-7]   数据长度 (LENGTH) - 4字节，小端序
```

### 命令类型

| 命令 | 值 | 说明 |
|------|-----|------|
| CMD_HEARTBEAT | 0 | 心跳 |
| CMD_REGISTER | 1 | 注册 |
| CMD_TOKEN | 2 | Token |
| CMD_PUSH | 3 | 推送 |

### 实现原理

1. **认证流程**: 通过模拟叮叮智能App的登录请求获取token
2. **设备发现**: 使用token获取用户绑定的设备列表
3. **推送连接**: 建立SSL/TLS连接到推送服务器
4. **Token绑定**: 将推送Token绑定到API服务器
5. **事件处理**: 解析推送消息并转换为Home Assistant事件
6. **状态同步**: 定期同步设备状态
7. **持久化存储**: Token和配置信息持久化存储

## 开发

### 项目结构

```
homeassistant/
├── custom_components/
│   └── dingding_smart/
│       ├── __init__.py          # 主集成文件
│       ├── binary_sensor.py     # 二进制传感器实体
│       ├── config_flow.py       # 配置流程
│       ├── entity.py            # 基础实体
│       ├── event_rules.py       # 开锁事件/推送/历史消息解析规则（解包规则）
│       ├── lock.py              # 门锁实体
│       ├── manifest.json        # 集成清单
│       ├── sensor.py            # 传感器实体（含开锁记录传感器）
│       ├── services.yaml        # 服务定义（查看开锁历史）
│       ├── strings.json         # 本地化字符串模板
│       └── translations/        # 多语言翻译目录
│           ├── zh-Hans.json     # 简体中文
│           └── en.json          # 英文
├── hacs.json                    # HACS 集成配置文件
└── README.md                    # 本文件
```

### 开发环境设置

1. 克隆项目到本地
2. 安装依赖（如果需要）
3. 修改代码后测试
4. 提交Pull Request

### 贡献

欢迎提交Issue和Pull Request！

## 版本历史

### v1.0.44 (2026-12-30)
- ✅ 修复推送监听重连后新 `push_token` 不重新绑定导致云推送丢失：记录当前已绑定的 token，每次重连/收到新 token 都重新绑定，绑定失败自动重试
- ✅ 修复推送连接空闲 130 秒读取超时被当作断线的问题：`socket.timeout` 正确交给心跳逻辑，保持长连接不再周期性断开重连
- ✅ 修复发送心跳失败路径的锁重入死锁（持锁调用 `_disconnect`）导致的推送线程永久卡死
- ✅ 修复连接失败时 SSLSocket 泄漏及重连前旧连接未关闭的问题
- ✅ 优化小爱音箱开锁推送：复用 HTTP 会话、建连失败与 HTTP 5xx 快速重试、发送失败释放去重缓存、远程开锁抑制窗口缩短为 5 秒（远程事件仍按 method 过滤）

### v1.0.43 (2026-12-26)
- ✅ 用户密码/刷卡开锁实时推送小爱音箱：收到 `dingding_smart_door_unlock` 实时推送后立即 `POST http://192.168.1.2:8765/lock-event`（`state=unlocked`、`method=password/card`、`lock`、`ts`、`event=unlock`）
- ✅ 严格只播报用户密码开锁与刷卡开锁：App 远程开锁（`app_remote`）及其他开锁方式直接过滤
- ✅ 排除巴法云开锁、HA/外部 API 调用 `lock.unlock` 及门铃自动开锁：在 `DingDingLock.async_unlock` / `_execute_channel_a_unlock` 发起远程开锁时打标，30 秒抑制窗口内忽略可能回推的事件
- ✅ 同一事件 60 秒去重，异步推送 5 秒超时，不阻塞 HA 事件循环；新增 `lock_event_push.py`

### v1.0.42 (2026-12-26)
- ✅ 开锁状态推送升级：按叮叮智能 App 1.6.5.9 解包规则解析推送 `info`（Base64 `LockEventInfo`），支持 `LOCK_PUSH / BLE_PUSH` 十六进制 `event_type=21` + `content`（`1` 用户密码开锁、`2` 刷卡开锁）与旧版 `LOCK` 事件（`event_type=10`、`content=01/02`），并兼容旧版 `type=2/3` 推送及 `aps/aps2` 字段格式
- ✅ 开锁事件数据新增 `method_name / user_name / summary / event_device / event_type / content / event_guid / time_stamp` 等字段，门锁实体与“最新开门”传感器同步显示用户密码开锁/刷卡开锁及用户
- ✅ 新增 `sensor.{device}_unlock_history` 开锁记录传感器：启动加载最近 7 天、推送实时写入、延迟回查云端刷新，属性提供 `records`、`count`、`method_counts` 等
- ✅ 新增 `dingding_smart.get_unlock_history` 服务（支持响应返回），可按设备、时间范围、条数、开锁方式过滤历史记录，默认包含用户密码开锁和刷卡开锁
- ✅ 新增 `event_rules.py` 集中维护解包解析规则，补充 `services.yaml` 服务界面

### v1.0.41 (2026-12-25)
- ✅ 修复 Token 失效后所有实体变 unavailable 的问题：服务端失效返回 HTTP 400 `{"message":"invalid token"}`，而旧逻辑只识别 `"no token"` / HTTP 401，不会重新登录，导致启动拿不到设备、全部实体不注册
- ✅ 新增统一 `_request_with_token()`，覆盖设备列表、设备连接令牌、云端开锁、事件历史/最新事件、来电/消息推送 Token 绑定，遇到 `no token` / `invalid token` / HTTP 401 均自动重新登录重试
- ✅ 云端开锁签名改为每次请求（含重登重试）实时计算，确保重登后使用新 Token 生成签名

### v1.0.40 (2026-12-25)
- ✅ 修复根源上拿不到抓拍图的问题：`v1/api/user/device/event/new` 只返回最新 3 条事件且不过滤 type，开锁推送（type 6）不带图，几条无图开锁事件就会把带图事件挤出前 3
- ✅ 优先使用官方消息页的 `v1/api/user/app/event/time/stamp` 时间范围历史接口（7 天 / 30 天回溯，按 `uid` 过滤）查找最新带图事件，再回退 `event/new` 与设备 `img`
- ✅ MJPEG 流冷启动先发送磁盘缓存或占位帧，确保流立即有帧可显示而不是空等超时

### v1.0.39 (2026-12-25)
- ✅ 消除 `/api/camera_proxy` 500：无可用图时不再返回 None，依次回退内存缓存 → 磁盘历史抓拍缓存 → 内置占位 JPEG
- ✅ 首次云端拉取上限缩短至 6 秒（HA 对单图请求 10 秒超时），磁盘兜底读取上限 1.5 秒
- ✅ 首次获取失败与长时间无图改为 `WARNING` 限频日志，方便在 HA 默认日志级别中直接看到具体原因

### v1.0.38 (2026-12-25)
- ✅ 修复 `/api/camera_proxy` 返回 HTTP 500：HA 对单张抓拍请求有 10 秒超时，此前每次取图都同步等待云端轮询/下载导致超时；改为已有缓存立即返回 + 后台异步刷新，首次无缓存时最长等待 7 秒，所有异常统一兜底
- ✅ `event/new`（8 秒）与设备列表兜底（10 秒）增加请求超时，防止刷新任务长时间挂起
- ✅ 事件抓拍返回多候选列表，最新事件无图或 OSS 链接下载失败时自动尝试下一张带图事件
- ✅ MJPEG 流与事件刷新全程异常捕获，客户端断开不再产生未处理异常日志

### v1.0.37 (2026-12-25)
- ✅ 移除插件内本地 aiohttp 流服务，改由 HA 原生 `handle_async_mjpeg_stream`（`/api/camera_proxy_stream`）提供 MJPEG 流，避免额外端口与跨端兼容问题
- ✅ 不再声明 STREAM 特性，HA 前端在 Web / Android / iOS App 中直接选择 MJPEG 实时流（不再走 HLS）

### v1.0.36 (2026-12-25)
- ✅ 修复实时门铃画面停留在静态首帧：`stream_source` 改为本机回环 MJPEG 实时流，持续推送最新抓拍帧
- ✅ 打开实时画面期间每 2 秒轮询云端最新抓拍，抓拍变化立即刷新流与实体图片，观看结束后自动停止轮询
- ✅ 修复相同图片地址内容更新被跳过的问题（改为按内容 SHA-1 比对，更新后刷新 access_token 防前端缓存）
- ✅ 声明 CameraEntityFeature.STREAM，HA 卡片/HomeKit 点开实时画面时走动态流
- ✅ 修复 `event/new` 的 type 参数硬编码为 `"1"` 的问题：按官方 App 规则根据设备类型传入（门锁/可视门锁/可视门铃为 `"6"`），此前门锁/门铃事件抓拍一直拉不到最新

### v1.0.35 (2026-12-25)
- ✅ 修复点击开锁失效：改用官方 App 同款云端开锁接口 `POST v1/api/app/open/lock`（含 apikey/time/sign 签名）
- ✅ 开锁失败时保留通道 A 与门铃唤醒回退逻辑
- ✅ 门铃唤醒后的自动开锁同样优先走云端接口，失败再回退通道 A

### v1.0.25 (2026-10-18)
- ✅ 新增门锁设备映射（支持 HA 原生 Lock 平台）
- ✅ 新增设备注册表支持，将门锁与各个传感器、二进制传感器归入对应设备
- ✅ 优化门锁与传感器定时器资源释放
- ✅ 修复配置界面文本本地化问题

### v1.0.12 (2026-02-25)
- ✅ 优化门锁状态自动恢复时间为5秒
- ✅ 添加中文方法显示

### v1.0.11 (2026-02-25)
- ✅ 调整门锁状态恢复时间为5秒

### v1.0.10 (2026-02-25)
- ✅ 修复推送服务和线程安全问题
- ✅ 新增门锁状态传感器
- ✅ 完全禁用SSL证书验证

### v1.0.9 (2026-02-24)
- ✅ Token持久化存储
- ✅ 优化API请求处理

## 许可证

本项目仅供学习和研究使用。

## 致谢

- 感谢叮叮智能设备的支持
- 基于逆向的Python推送实现
- Home Assistant社区的支持

