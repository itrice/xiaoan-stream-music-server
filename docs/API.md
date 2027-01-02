# xiaoan-stream-music-server 接口契约（v2.1）

本服务是流媒体目录与音频流提供方的**稳定只读契约**。Agent 只做中文语音意图到查询参数的映射，不复制曲库。

- 服务版本：`2.1`
- 机器可读版本：`GET /api/docs`（返回本契约的结构化 JSON）
- 鉴权：`API_TOKEN` 非空时，`/api/*` 与 `/stream/*` 需 `X-API-Token` 请求头或 `?token=`

## 1. 健康检查与版本

`GET /api/health`

```json
{"ok": true, "tracks": 159, "version": "2.1"}
```

- `ok=true`：服务进程可用
- `tracks`：`status=ready` 且未删除的曲目总数（Agent 可用它判断目录是否为空）
- `version`：服务契约版本，升级后更新

## 2. 只读接口清单

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/api/health` | 健康检查与服务版本 |
| `GET` | `/api/categories` | 稳定分类名及就绪曲目数：`{"items":[{"name":"pop","count":76}, ...]}` |
| `GET` | `/api/tracks` | 曲目检索与分页；默认 `status=ready`，只返回就绪曲目 |
| `GET` | `/api/tracks/{id}` | 单曲详情（含状态与版本字段） |
| `GET`, `HEAD` | `/stream/{id}` | 双声道 Ogg/Opus 流，支持 Range/206 |
| `GET`, `HEAD` | `/stream/{id}/esp32` | ESP32 专用单声道 Ogg/Opus 流，支持 Range/206 |

管理类接口（`POST /api/tracks`、`PATCH/DELETE /api/tracks/{id}`、`/api/jobs`、`/api/play` 等）不在只读契约内。

### 查询参数（`/api/tracks`）

| 参数 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `q` | string | 空 | 关键词检索，至少覆盖**标题、歌手、专辑**，多词按空格 AND |
| `category` | string | 无 | 按分类名精确过滤 |
| `status` | string | `ready` | Agent 只读契约固定用 `ready`（默认）；管理界面可用 `all` / `pending` / `converting` / `failed` |
| `limit` | int | 50 | 每页条数，范围 1–500，至少支持 30 |
| `offset` | int | 0 | 分页偏移，>=0 |

响应：

```json
{"total": 159, "limit": 30, "offset": 0, "items": [ /* 曲目对象 */ ]}
```

### 目录稳定性保证

- 默认检索只返回 `status=ready` 且 `deleted_at IS NULL` 的曲目，服务端过滤 `pending`、`converting`、`failed` 与已删除曲目
- 排序固定为 `created_at DESC, id DESC`，分页结果不重复、不遗漏
- 曲目 `id` 形如 `trk_0164`，稳定且**永不复用**（删除为软删除）
- 返回 `size`、`updated_at`、`esp32_size`、`esp32_updated_at` 等版本信息，内容更换后可识别
- `limit` 至少支持 30，方便 Agent 建立有界播放队列
- 分类名由固定分类表与分类器规则确定，不随意改名

## 3. 曲目字段

| 字段 | 说明 |
|---|---|
| `id` | 稳定且永不复用的曲目 ID |
| `title` / `artist` / `album` | 标题 / 歌手 / 专辑 |
| `category` | 稳定分类名 |
| `filename` | 主文件名 |
| `duration` | 时长（秒） |
| `size` | 主文件大小（字节） |
| `updated_at` | 主文件/元数据更新时间（ISO8601） |
| `esp32_size` | ESP32 单声道文件大小（字节） |
| `esp32_updated_at` | ESP32 文件更新时间（ISO8601） |
| `status` | `ready` / `pending` / `converting` / `failed` |
| `stream_url` | 双声道流路径 `/stream/{id}` |
| `esp32_stream_url` | ESP32 单声道流路径 `/stream/{id}/esp32` |
| `created_at` | 入库时间（ISO8601） |
| `source_name` / `source_sha256` / `error` / `deleted_at` | 内部追溯字段 |

## 4. Ogg/Opus 输出规范

所有输出在**上传与转码阶段预生成**，不在每次请求时临时转码；主文件与 ESP32 文件均通过二次探测后才把曲目标记为 `ready`。

### 双声道（`/stream/{id}`）

| 项 | 值 |
|---|---|
| 容器 / 编码 | Ogg / Opus |
| 声道 | 2（stereo） |
| 送入编码器采样率 | 24000 Hz |
| 码率 | 64 kbps |
| 响应头 | `Content-Type: audio/ogg`、`Accept-Ranges: bytes` |

### ESP32 专用（`/stream/{id}/esp32`）

| 项 | 值 |
|---|---|
| 容器 / 编码 | Ogg / Opus |
| 声道 | 1（mono） |
| 送入编码器采样率 | 24000 Hz |
| 码率 | 约 48 kbps |
| 音频包时长 | 60 ms |
| 单 Opus 包上限 | 2048 字节（48 kbps × 60 ms 实测约 359 字节） |
| 派生文件路径 | `MUSIC_DIR/esp32/{id}.ogg` |
| 响应头 | 上述 + `X-Stream-Profile: esp32-mono` |

> 说明：ffprobe 读取 Ogg Opus 时 `sample_rate` 恒为 `48000`（Opus 规范要求）；`-ar 24000` 表示送入编码器的输入采样率/音频带宽为 24 kHz。设备队列 `GET /api/devices/{device}/now` 返回的 `url` 已指向 `/stream/{id}/esp32`。

## 5. 流响应行为

- 支持 `HEAD`（与 `GET` 相同的 `Content-Length` / `Accept-Ranges`，无响应体）
- 支持 `Range` 与 `206 Partial Content`，无效 Range 返回 `416`（带 `Content-Range: bytes */{total}`）
- 不存在或已删除的曲目返回 `404`；存在但未就绪（`pending`/`converting`/`failed`）返回 `409`
- 流文件缺失或损坏（非 `OggS` 头）返回 `503`，绝不返回空音频或半截文件
- 不重定向到其他地址
- 多台终端可同时访问同一首或不同曲目
- 客户端断开后立即结束响应并释放文件句柄

## 6. 状态码

| 状态码 | 含义 |
|---|---|
| `200` | 成功 |
| `201` | 创建成功（上传） |
| `206` | Partial Content（Range 命中） |
| `400` | 参数错误（如非法 `limit`/`status`、ID 格式错误） |
| `401` | 缺少或错误的 API Token |
| `404` | 曲目不存在或已删除 |
| `409` | 曲目未就绪或状态冲突 |
| `416` | Range 不满足 |
| `503` | 流文件缺失或损坏 |

错误响应格式：`{"error": "<code>", "detail": "<中文说明>"}`。
