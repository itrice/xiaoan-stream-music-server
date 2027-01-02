# 音乐流媒体服务 v2.1

单进程 aiohttp 音乐服务，输出 **Ogg Opus**（ESP32-S3 `OggDemuxer` + `esp_opus_dec_decode` 链路），另预生成 **ESP32 专用单声道 Ogg/Opus** 派生流，部署于内网单节点 k3s。

- 访问地址：`http://xiaoan-stream-music.home.arpa`（Traefik Ingress，80 端口）或 `http://192.168.1.66:30876`（NodePort）
- 稳定只读接口契约：[docs/API.md](docs/API.md)，机器可读版 `GET /api/docs`

## 1. 启动

本地开发（Linux / Windows 均可）：

```bash
pip install -r requirements.txt
python server.py
# 打开 http://127.0.0.1:8765
```

k3s 部署：按 `D:\Andy\Projects\CICD\docs\application-onboarding.md` 接入，本仓库自带 `.platform-ci.json`、`Dockerfile`、`deploy/k8s/overlays/production`、`scripts/smoke-test.sh`。镜像推送至 `registry.cn-hangzhou.aliyuncs.com/ayzr/xiaoan-stream-music-server`，Service 为 NodePort 30876（容器内监听 8765），重启后访问路径与数据不变。

## 2. 配置（环境变量）

| 变量 | 默认 | 说明 |
|---|---|---|
| `SOURCE_MUSIC_DIR` | `/srv/extend/Music` | 源曲库（只读挂载） |
| `MUSIC_DIR` | `/mnt/extend/Music` | 转码输出曲库 |
| `DATA_DIR` | `/mnt/extend/music-server/data` | SQLite / devices.json / uploads / trash |
| `HOST` / `PORT` | `0.0.0.0` / `8765` | 监听地址与端口 |
| `API_TOKEN` | 空 | 非空时 `/api/*` 与 `/stream/*` 需 `X-API-Token` 或 `?token=` |
| `MAX_UPLOAD_MB` | `200` | 单文件上传上限 |
| `TRANSCODE_CONCURRENCY` | `2` | 运行时 ffmpeg 并发 |
| `IMPORT_CONCURRENCY` | `4` | 导入工具 ffmpeg 并发 |
| `OPUS_BITRATE` | `64k` | 双声道主输出 libopus 码率 |
| `SAMPLE_RATE` | `24000` | 双声道送入编码器的重采样率（Ogg Opus 容器采样率恒为 48000） |
| `ESP32_BITRATE` | `48k` | ESP32 单声道派生流码率 |
| `ESP32_INPUT_SAMPLE_RATE` | `24000` | ESP32 送入编码器采样率 |
| `ESP32_FRAME_DURATION_MS` | `60` | ESP32 音频包时长（固定，单包 ≤ 2048 字节） |

k3s 清单通过 hostPath 将宿主机 `/mnt/extend` 挂到容器 `/mnt/extend`，`/srv/extend/Music` 只读挂载；initContainer 负责创建目录并授权 UID 1000。

## 3. 曲库导入

```bash
python import_library.py --dry-run   # 只统计 487 条、分类与重名处理计划
python import_library.py             # 幂等导入（已入库的 (category, filename) 跳过）
python import_library.py --force     # 忽略现有记录重来
```

分类优先读 `tools/zmusic_classify_preview.csv`，缺失时直接调用 `classifier.py` 现场推演（无路径依赖）。导入时同步生成 ESP32 单声道派生文件。结果写入 `DATA_DIR/import_report.json` 与 `DATA_DIR/catalog_preview.csv`。

对已入库但缺少 ESP32 派生文件的曲库，执行补生成（幂等）：

```bash
python backfill_esp32.py --dry-run
python backfill_esp32.py
```

## 4. API 速查

完整只读契约见 [docs/API.md](docs/API.md)，机器可读版 `GET /api/docs`。

```bash
curl http://xiaoan-stream-music.home.arpa/api/health
curl http://xiaoan-stream-music.home.arpa/api/docs
curl "http://xiaoan-stream-music.home.arpa/api/tracks?status=ready&q=周杰伦&limit=30&offset=0"
curl http://xiaoan-stream-music.home.arpa/api/categories
curl -H "Range: bytes=0-999" http://xiaoan-stream-music.home.arpa/stream/trk_0001/esp32 -o esp32.ogg
curl -X POST http://xiaoan-stream-music.home.arpa/api/play \
  -H 'Content-Type: application/json' \
  -d '{"device":"esp32","ids":["trk_0001","trk_0002"]}'
```

### ESP32-S3 轮询协议

终端每 2 s 轮询 `GET /api/devices/{device}/now`，返回：

```json
{"device":"esp32","seq":12,"state":"playing","volume":70,"index":0,"total":2,
 "track":{"id":"trk_0001","title":"七里香","artist":"周杰伦","duration":299.0},
 "url":"http://xiaoan-stream-music.home.arpa/stream/trk_0001/esp32"}
```

- `seq` 在 `index` 或 `state` 变化时 +1；`pause`/`resume`/`volume` 不改 `seq`
- 每次轮询都要比对 `state` 与 `volume`；仅当 `seq` 变化且 `state=="playing"` 时用 `url` 拉流播放
- `state != "playing"` 时 `track` 与 `url` 均为 `null`
- 播完 POST `/api/devices/{device}/ended`；播控用 `POST /api/control`（`pause|resume|next|prev|stop|volume`）
- `url` 由请求的 `Host` 头拼接并指向 `/stream/{id}/esp32`（单声道 24kHz/48kbps/60ms），`Content-Type: audio/ogg`

## 5. CI/CD（GitFlow）

分支模型：
- `main`：生产分支，合并即自动部署到内网 k3s
- `dev`：集成分支，推送只验证 + 构建开发镜像，不部署
- 功能开发从 `dev` 切分支 → PR 回 `dev` → 验证通过后 PR 合并到 `main` → 自动部署

`.github/workflows/ci-cd.yml` 流程：
1. `validate`（PR / push / 手动）：校验 `.platform-ci.json` 契约，安装 ffmpeg，执行 `python tests/smoke_test.py --self-start`
2. `build`（push 到 `dev`/`main` 或手动触发）：构建镜像并推送阿里云 ACR `registry.cn-hangzhou.aliyuncs.com/ayzr/xiaoan-stream-music-server`，tag 为 `sha-<12>`（`dev` 为 `dev-sha-<12>`），输出不可变 digest
3. `deploy`（仅 `main`）：在 `ea-k3s` 自托管 Runner 上刷新阿里云拉取 Secret、以 `image@digest` 部署、执行容器内冒烟测试，失败自动回滚

手动构建：Actions → `Application CI CD` → Run workflow，选择 `main`（会部署）或 `dev`（仅构建）。

需在 GitHub 配置（`build` 与 `deploy` 均绑定 `production` Environment，Repository secrets 或 Environment secrets 均可）：
- Secrets：`ALIYUN_ACR_USERNAME`、`ALIYUN_ACR_PASSWORD`（需有 ACR 推送权限；可选 `ALIYUN_ACR_PULL_USERNAME` / `ALIYUN_ACR_PULL_PASSWORD` 用于只读拉取）
- Variables（可选）：`ALIYUN_ACR_IMAGE`，默认 `registry.cn-hangzhou.aliyuncs.com/ayzr/xiaoan-stream-music-server`
- Environment：`production`（若尚未创建，需先在 Settings → Environments 创建）

## 6. 验收

```bash
python tests/smoke_test.py --self-start   # 自启隔离服务，跑完整 1-12 项
python tests/smoke_test.py --base http://192.168.1.66:30876 --quick  # 在线快速冒烟
```

## 7. 已知问题 / 偏离说明

- 仅输出 Ogg Opus（单格式）；iOS Safari 兼容与 MP3 内容协商暂不实现，留待 V2。
- 设备队列与转码任务为进程内状态；`devices.json` 与 SQLite 落盘持久化，重启不丢，但重启时未完成转码任务会重新入队。
- 回收站 `DATA_DIR/trash/` 与失败上传暂存 `DATA_DIR/uploads/` 无自动清理，需定期人工检查。
- Ogg Opus 通过 ffprobe 看到的 `sample_rate` 恒为 `48000`（Opus 规范），`-ar 24000` 仅限制送入编码器的音频带宽。
- 升级到 v2.1 后，已有曲目需执行一次 `python backfill_esp32.py` 生成 ESP32 单声道派生文件；在此之前 `/stream/{id}/esp32` 会返回 503。
