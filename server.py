"""轻量音乐流媒体服务入口：aiohttp 路由、静态文件、启动恢复。"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import mimetypes
import os
import re
import shutil
import sys
import uuid
from pathlib import Path
from typing import Any

from aiohttp import web, multipart
from mutagen.oggopus import OggOpus

from config import (
    API_TOKEN, BASE_DIR, DATA_DIR, DEVICE_RE, ESP32_BITRATE,
    ESP32_FRAME_DURATION_MS, ESP32_INPUT_SAMPLE_RATE, ESP32_MAX_PACKET_BYTES,
    HOST, MAX_UPLOAD_MB, MUSIC_DIR, OPUS_BITRATE, PORT, SAMPLE_RATE,
    TRACK_ID_RE, UPLOADS_DIR, ensure_dirs, esp32_path, make_filename,
    now_iso, parse_filename_meta, utc_stamp, valid_category,
)
from classifier import classify_upload
from store import DeviceState, Store
from transcoder import Transcoder, probe, probe_duration, probe_tags

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("music-server")

CHUNK_SIZE = 64 * 1024
CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, PATCH, DELETE, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, X-API-Token",
}


def err(code: str, detail: str, status: int) -> web.Response:
    return web.json_response({"error": code, "detail": detail}, status=status, headers=CORS_HEADERS)


def ok(data: Any, *, status: int = 200) -> web.Response:
    return web.json_response(data, status=status, headers=CORS_HEADERS)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(CHUNK_SIZE), b""):
            h.update(chunk)
    return h.hexdigest()


def check_id(track_id: str) -> web.Response | None:
    if not TRACK_ID_RE.fullmatch(track_id or ""):
        return err("bad_id", "曲目 ID 格式错误", 400)
    return None


def check_device(device: str) -> web.Response | None:
    if not DEVICE_RE.fullmatch(device or ""):
        return err("bad_device", "设备名格式错误", 400)
    return None


@web.middleware
async def cors_and_auth(request: web.Request, handler):
    if request.method == "OPTIONS":
        return web.Response(status=204, headers=CORS_HEADERS)
    path = request.path
    if (path.startswith("/api/") or path.startswith("/stream/")) and API_TOKEN:
        token = request.headers.get("X-API-Token") or request.query.get("token")
        if token != API_TOKEN:
            return err("unauthorized", "需要有效的 API Token", 401)
    try:
        resp = await handler(request)
    except web.HTTPException:
        raise
    except Exception as exc:
        log.exception("unhandled error on %s %s", request.method, path)
        return err("internal_error", str(exc)[:500], 500)
    if path.startswith("/api/") or path.startswith("/stream/"):
        resp.headers.update(CORS_HEADERS)
    return resp


async def resolve_metadata_ex(
    form: dict[str, str], src: Path, orig_name: str,
) -> tuple[str, str, str, dict[str, str], float]:
    """表单字段 > 源文件标签 > 文件名解析；同时返回源文件标签与时长。"""
    info = await probe(src)
    tags = probe_tags(info)
    fn_artist, fn_title = parse_filename_meta(orig_name)
    artist = form.get("artist") or tags.get("artist") or fn_artist or ""
    title = form.get("title") or tags.get("title") or fn_title or ""
    album = form.get("album") or tags.get("album") or ""
    return title.strip(), artist.strip(), album.strip(), tags, probe_duration(info)


def write_ogg_tags(src: Path, target: Path, *, title: str, artist: str,
                   album: str, genre: str, track_id: str) -> None:
    """复制 src 到同目录 tmp 并写入 Vorbis comment，再落盘到 target。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".{uuid.uuid4().hex}.tags.ogg"
    try:
        shutil.copyfile(src, tmp)
        audio = OggOpus(str(tmp))
        audio["title"] = title
        audio["artist"] = artist
        audio["album"] = album
        audio["genre"] = genre
        audio["track_id"] = track_id
        audio.save()
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def rewrite_esp32_tags(
    tid: str, *, title: str, artist: str, album: str, category: str,
) -> tuple[int | None, str | None]:
    """编辑/移动时同步 ESP32 派生文件标签；返回 (新大小, 更新时间) 供版本识别。"""
    path = esp32_path(tid)
    if not path.is_file():
        return None, None
    tmp = path.parent / f".{tid}.{uuid.uuid4().hex}.tags.ogg"
    try:
        write_ogg_tags(path, tmp, title=title, artist=artist, album=album,
                       genre=category, track_id=tid)
        os.replace(tmp, path)
        return path.stat().st_size, now_iso()
    except OSError as exc:
        log.warning("rewrite esp32 tags failed for %s: %s", tid, exc)
        return None, None
    finally:
        tmp.unlink(missing_ok=True)


def parse_range(header: str, total: int) -> tuple[int, int] | None:
    """RFC 9110 Range 解析：返回 [start, end] 或 None 表示 416。"""
    m = re.fullmatch(r"bytes=(\d*)-(\d*)", header.strip())
    if not m or (not m.group(1) and not m.group(2)):
        return None
    a, b = m.group(1), m.group(2)
    if not a:  # suffix: bytes=-n
        try:
            n = int(b)
        except ValueError:
            return None
        if n <= 0:
            return None
        return (max(0, total - n), total - 1)
    try:
        start = int(a)
        end = int(b) if b else total - 1
    except ValueError:
        return None
    if start >= total or start > end:
        return None
    return (start, min(end, total - 1))


SERVICE_VERSION = "2.1"
VALID_STATUSES = ("ready", "all", "pending", "converting", "failed")


async def handle_health(request: web.Request) -> web.Response:
    store: Store = request.app["store"]
    return ok({"ok": True, "tracks": store.healthy_count(), "version": SERVICE_VERSION})


async def handle_list_tracks(request: web.Request) -> web.Response:
    store: Store = request.app["store"]
    q = request.query.get("q", "")
    category = request.query.get("category") or None
    status = request.query.get("status", "ready")
    if status not in VALID_STATUSES:
        return err("bad_query", f"status 必须为 {' / '.join(VALID_STATUSES)} 之一", 400)
    try:
        limit = int(request.query.get("limit", "50"))
        offset = int(request.query.get("offset", "0"))
    except ValueError:
        return err("bad_query", "limit/offset 必须为整数", 400)
    if limit < 1 or offset < 0:
        return err("bad_query", "limit 必须 >=1，offset 必须 >=0", 400)
    total, items = store.list_tracks(q, category, status, limit, offset)
    return ok({"total": total, "limit": max(1, min(500, limit)),
               "offset": max(0, offset), "items": items})


async def handle_get_track(request: web.Request) -> web.Response:
    bad = check_id(request.match_info["id"])
    if bad:
        return bad
    track = request.app["store"].get_track(request.match_info["id"])
    if track is None:
        return err("not_found", "曲目不存在", 404)
    return ok(track)


async def handle_categories(request: web.Request) -> web.Response:
    return ok({"items": request.app["store"].category_counts()})


API_DOC: dict[str, Any] = {
    "service": "xiaoan-stream-music-server",
    "version": SERVICE_VERSION,
    "health_check": {
        "endpoint": "GET /api/health",
        "meaning": "ok=true 表示服务可用；tracks 为 status=ready 且未删除曲目数；version 为服务契约版本",
        "response": {"ok": True, "tracks": 0, "version": SERVICE_VERSION},
    },
    "read_only_endpoints": [
        {"method": "GET", "path": "/api/health", "description": "健康检查与服务版本"},
        {"method": "GET", "path": "/api/categories", "description": "稳定分类名及就绪曲目数"},
        {"method": "GET", "path": "/api/tracks", "description": "曲目检索与分页；默认只返回 status=ready"},
        {"method": "GET", "path": "/api/tracks/{id}", "description": "单曲详情（含状态与版本字段）"},
        {"method": "GET, HEAD", "path": "/stream/{id}", "description": "双声道 Ogg/Opus 音频流（支持 Range）"},
        {"method": "GET, HEAD", "path": "/stream/{id}/esp32", "description": "ESP32 专用单声道 Ogg/Opus 音频流（支持 Range）"},
    ],
    "query_parameters": {
        "q": {"type": "string", "default": "", "description": "关键词检索，覆盖标题、歌手、专辑，多词按空格 AND"},
        "category": {"type": "string", "default": None, "description": "按分类名精确过滤"},
        "status": {"type": "string", "default": "ready", "description": "Agent 只读契约固定用 ready（默认）；管理界面可用 all/pending/converting/failed"},
        "limit": {"type": "integer", "default": 50, "min": 1, "max": 500, "description": "每页条数，至少支持 30"},
        "offset": {"type": "integer", "default": 0, "min": 0, "description": "分页偏移"},
    },
    "track_fields": {
        "id": "稳定且永不复用的曲目 ID（trk_NNNN）",
        "title": "标题", "artist": "歌手", "album": "专辑", "category": "稳定分类名",
        "filename": "主文件名", "duration": "时长（秒）",
        "size": "主文件大小（字节）", "updated_at": "主文件/元数据更新时间（ISO8601）",
        "esp32_size": "ESP32 单声道文件大小（字节）",
        "esp32_updated_at": "ESP32 文件更新时间（ISO8601）",
        "status": "ready / pending / converting / failed",
        "stream_url": "双声道流路径 /stream/{id}",
        "esp32_stream_url": "ESP32 单声道流路径 /stream/{id}/esp32",
        "created_at": "入库时间（ISO8601）",
    },
    "ogg_specs": {
        "stereo": {
            "container": "Ogg", "codec": "Opus", "channels": 2,
            "input_sample_rate_hz": SAMPLE_RATE, "bitrate": OPUS_BITRATE,
            "note": "ffprobe 显示的 sample_rate 恒为 48000（Opus 规范）",
        },
        "esp32": {
            "container": "Ogg", "codec": "Opus", "channels": 1,
            "input_sample_rate_hz": ESP32_INPUT_SAMPLE_RATE,
            "bitrate": ESP32_BITRATE,
            "frame_duration_ms": ESP32_FRAME_DURATION_MS,
            "max_opus_packet_bytes": ESP32_MAX_PACKET_BYTES,
            "typical_opus_packet_bytes": 360,
            "pre_generated": True,
            "verified_before_ready": True,
        },
    },
    "catalog_contract": {
        "ready_only_default": True,
        "excluded": "已删除、pending、converting、failed 曲目不出现在默认检索结果中",
        "sort": "created_at DESC, id DESC（稳定排序，分页不重复）",
        "id_reuse": False,
        "version_fields": ["size", "updated_at", "esp32_size", "esp32_updated_at"],
        "category_stability": "分类名由固定分类表与分类器规则确定，不随意改名",
    },
    "status_codes": {
        "200": "成功", "201": "创建成功", "206": "Partial Content（Range 命中）",
        "400": "参数错误", "401": "缺少或错误的 API Token",
        "404": "曲目不存在或已删除", "409": "曲目未就绪或状态冲突",
        "416": "Range 不满足", "503": "流文件缺失或损坏",
    },
    "authentication": "API_TOKEN 非空时 /api/* 与 /stream/* 需 X-API-Token 或 ?token=",
}


async def handle_docs(request: web.Request) -> web.Response:
    return ok(API_DOC)


async def handle_jobs(request: web.Request) -> web.Response:
    return ok({"items": request.app["transcoder"].recent_jobs()})


async def handle_upload(request: web.Request) -> web.Response:
    store: Store = request.app["store"]
    transcoder: Transcoder = request.app["transcoder"]
    if not request.content_type.startswith("multipart/"):
        return err("bad_request", "需要 multipart/form-data", 400)
    max_bytes = MAX_UPLOAD_MB * 1024 * 1024
    form: dict[str, str] = {}
    staged: list[dict[str, Any]] = []
    try:
        reader = await request.multipart()
        while True:
            part = await reader.next()
            if part is None:
                break
            if isinstance(part, multipart.BodyPartReader):
                name = part.name or ""
                if part.filename is None and name != "file":
                    form[name] = (await part.read(decode=True)).decode("utf-8", "replace")
                    continue
                if part.filename is None:
                    return err("bad_request", "file 字段缺少文件名", 400)
                ext = Path(part.filename).suffix.lower()
                if not re.fullmatch(r"\.[a-z0-9]{1,10}", ext):
                    ext = ".bin"
                dest = UPLOADS_DIR / f"{uuid.uuid4().hex}{ext}"
                dest.parent.mkdir(parents=True, exist_ok=True)
                size = 0
                with dest.open("wb") as f:
                    while True:
                        chunk = await part.read_chunk(CHUNK_SIZE)
                        if not chunk:
                            break
                        size += len(chunk)
                        if size > max_bytes:
                            f.close()
                            dest.unlink(missing_ok=True)
                            return err("payload_too_large", f"单文件超过 {MAX_UPLOAD_MB} MB", 413)
                        f.write(chunk)
                staged.append({
                    "src": dest, "orig": part.filename, "size": size,
                    "sha256": sha256_file(dest),
                })
    except Exception as exc:
        for s in staged:
            s["src"].unlink(missing_ok=True)
        return err("bad_request", f"上传解析失败: {exc}", 400)

    raw_cat = (form.get("category") or "").strip().lower()
    auto = (not raw_cat or raw_cat == "auto")
    if not auto and not valid_category(raw_cat):
        for s in staged:
            s["src"].unlink(missing_ok=True)
        return err("bad_category", "分类名不合法", 400)
    if not staged:
        return err("bad_request", "没有收到文件", 400)

    created: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    batch_seen: dict[str, dict[str, Any]] = {}
    try:
        for s in staged:
            sha = s["sha256"]
            dup = batch_seen.get(sha) or store.find_by_sha256(sha)
            title = artist = album = ""
            tags: dict[str, str] = {}
            if dup is None:
                title, artist, album, tags, dur = await resolve_metadata_ex(form, s["src"], s["orig"])
                dup = store.find_legacy_duplicate(
                    source_name=s["orig"], title=title, artist=artist, duration=dur,
                )
            if dup is not None:
                s["src"].unlink(missing_ok=True)
                skipped.append({
                    "source_name": s["orig"],
                    "duplicate_of": dup["id"],
                    "duplicate_title": dup.get("title") or dup.get("filename"),
                })
                continue
            guess = classify_upload(
                rel=s["orig"], title=title, artist=artist,
                album=album, genre_tag=tags.get("genre", ""),
            )
            category = guess["category"] if auto else raw_cat
            filename = store.unique_filename(category, make_filename(artist, title, Path(s["orig"]).stem))
            track = store.add_track(
                title=title, artist=artist, album=album, category=category,
                filename=filename, status="pending", source_name=s["orig"],
                source_sha256=sha,
            )
            batch_seen[sha] = track
            created.append({
                **track,
                "category_reason": "manual" if not auto else guess["reason"],
                "category_confidence": 1.0 if not auto else guess["confidence"],
                "needs_review": auto and guess["needs_review"],
            })
            transcoder.enqueue(track, s["src"])
    except Exception as exc:
        for s in staged:
            s["src"].unlink(missing_ok=True)
        return err("internal_error", f"入库失败: {exc}", 500)
    return ok({"items": created, "skipped": skipped}, status=201)


async def _patch_track(request: web.Request, tid: str) -> web.Response:
    store: Store = request.app["store"]
    track = store.get_track(tid)
    if track is None:
        return err("not_found", "曲目不存在", 404)
    if track["status"] != "ready":
        return err("not_ready", "仅可编辑已就绪的曲目", 409)
    try:
        body = await request.json()
    except ValueError:
        return err("bad_json", "JSON 格式错误", 400)
    if not isinstance(body, dict) or not any(
        k in body for k in ("title", "artist", "album", "category")
    ):
        return err("bad_request", "至少提供一个可编辑字段", 400)
    new_cat = body.get("category", track["category"])
    if not valid_category(new_cat):
        return err("bad_category", "分类名不合法", 400)
    new_title = str(body.get("title", track["title"]))
    new_artist = str(body.get("artist", track["artist"]))
    new_album = str(body.get("album", track["album"]))
    new_file = track["filename"]
    if "title" in body or "artist" in body:
        new_file = make_filename(new_artist, new_title, Path(track["filename"]).stem)
    new_file = store.unique_filename(new_cat, new_file, exclude_id=tid)

    src = MUSIC_DIR / track["category"] / track["filename"]
    target = MUSIC_DIR / new_cat / new_file
    if not src.is_file():
        return err("file_missing", "磁盘文件缺失", 404)
    try:
        tmp = src.parent / f".{tid}.{uuid.uuid4().hex}.tags.ogg"
        write_ogg_tags(src, tmp, title=new_title, artist=new_artist,
                       album=new_album, genre=new_cat, track_id=tid)
        if src.parent == target.parent:
            os.replace(tmp, target)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(tmp), str(target))
        if src != target:
            src.unlink(missing_ok=True)
    except OSError as exc:
        return err("io_error", f"文件操作失败: {exc}", 500)

    esp_size, esp_ts = rewrite_esp32_tags(
        tid, title=new_title, artist=new_artist, album=new_album, category=new_cat
    )
    extra = {"esp32_size": esp_size, "esp32_updated_at": esp_ts} if esp_size else {}
    updated = store.update_track(
        tid, title=new_title, artist=new_artist, album=new_album,
        category=new_cat, filename=new_file,
        size=target.stat().st_size, duration=track["duration"], **extra,
    )
    return ok(updated)


async def handle_patch_track(request: web.Request) -> web.Response:
    bad = check_id(request.match_info["id"])
    if bad:
        return bad
    return await _patch_track(request, request.match_info["id"])


async def handle_move_track(request: web.Request) -> web.Response:
    tid = request.match_info["id"]
    bad = check_id(tid)
    if bad:
        return bad
    try:
        body = await request.json()
    except ValueError:
        return err("bad_json", "JSON 格式错误", 400)
    cat = (body or {}).get("category")
    if not valid_category(cat):
        return err("bad_category", "分类名不合法", 400)
    # /move 只改 category，不触发按 title/artist 重算文件名
    store: Store = request.app["store"]
    track = store.get_track(tid)
    if track is None:
        return err("not_found", "曲目不存在", 404)
    if track["status"] != "ready":
        return err("not_ready", "仅可编辑已就绪的曲目", 409)
    new_file = store.unique_filename(cat, track["filename"], exclude_id=tid)
    src = MUSIC_DIR / track["category"] / track["filename"]
    target = MUSIC_DIR / cat / new_file
    if not src.is_file():
        return err("file_missing", "磁盘文件缺失", 404)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = src.parent / f".{tid}.{uuid.uuid4().hex}.tags.ogg"
        write_ogg_tags(src, tmp, title=track["title"], artist=track["artist"],
                       album=track["album"], genre=cat, track_id=tid)
        shutil.move(str(tmp), str(target))
        src.unlink(missing_ok=True)
    except OSError as exc:
        return err("io_error", f"文件操作失败: {exc}", 500)
    esp_size, esp_ts = rewrite_esp32_tags(
        tid, title=track["title"], artist=track["artist"],
        album=track["album"], category=cat,
    )
    extra = {"esp32_size": esp_size, "esp32_updated_at": esp_ts} if esp_size else {}
    updated = store.update_track(
        tid, category=cat, filename=new_file, size=target.stat().st_size, **extra,
    )
    return ok(updated)


async def handle_delete_track(request: web.Request) -> web.Response:
    bad = check_id(request.match_info["id"])
    if bad:
        return bad
    store: Store = request.app["store"]
    tid = request.match_info["id"]
    track = store.get_track(tid)
    if track is None:
        return err("not_found", "曲目不存在", 404)
    if track["status"] not in ("ready", "failed"):
        return err("not_ready", "当前状态不可删除", 409)
    src = MUSIC_DIR / track["category"] / track["filename"]
    esp = esp32_path(tid)
    if src.is_file() or esp.is_file():
        dest_dir = DATA_DIR / "trash"
        dest_dir.mkdir(parents=True, exist_ok=True)
        try:
            if src.is_file():
                dest = dest_dir / f"{utc_stamp()}_{tid}_{track['filename']}"
                if dest.exists():
                    dest = dest_dir / f"{utc_stamp()}_{tid}_{uuid.uuid4().hex[:6]}_{track['filename']}"
                shutil.move(str(src), str(dest))
            if esp.is_file():
                shutil.move(str(esp), str(
                    dest_dir / f"{utc_stamp()}_{tid}_esp32_{uuid.uuid4().hex[:6]}.ogg"
                ))
            for up in UPLOADS_DIR.glob(f"{tid}.*"):
                up.unlink(missing_ok=True)
        except OSError as exc:
            return err("io_error", f"移入回收站失败: {exc}", 500)
    store.mark_deleted(tid)
    return ok({"ok": True})


async def handle_convert(request: web.Request) -> web.Response:
    bad = check_id(request.match_info["id"])
    if bad:
        return bad
    store: Store = request.app["store"]
    transcoder: Transcoder = request.app["transcoder"]
    tid = request.match_info["id"]
    track = store.get_track(tid)
    if track is None:
        return err("not_found", "曲目不存在", 404)
    if track["status"] == "ready":
        src = MUSIC_DIR / track["category"] / track["filename"]
        replace_ready = True
    elif track["status"] == "failed":
        matches = sorted(UPLOADS_DIR.glob(f"{tid}.*"))
        if not matches:
            return err("source_missing", "上传源文件已丢失，无法重试", 409)
        src = matches[0]
        replace_ready = False
    else:
        return err("not_ready", "正在转码中", 409)
    if not src.is_file():
        return err("source_missing", "源文件不存在", 404)
    transcoder.enqueue(track, src, replace_ready=replace_ready)
    return ok({"ok": True}, status=202)


def _client_gone(request: web.Request) -> bool:
    """aiohttp 3.14 已移除 request.is_disconnected()，改用 transport 状态判断。"""
    transport = request.transport
    return transport is None or transport.is_closing()


async def handle_stream(request: web.Request, *, esp32: bool = False) -> web.StreamResponse:
    """流式输出预生成 Ogg/Opus；支持 HEAD/Range/206，缺失或损坏返回 503。"""
    tid = request.match_info["id"]
    bad = check_id(tid)
    if bad:
        return bad
    store: Store = request.app["store"]
    track = store.get_track(tid)
    if track is None:
        return err("not_found", "曲目不存在或已删除", 404)
    if track["status"] != "ready":
        return err("not_ready", "曲目尚未就绪，暂不可播放", 409)
    path = esp32_path(tid) if esp32 else MUSIC_DIR / track["category"] / track["filename"]
    if not path.is_file() or path.stat().st_size <= 0:
        return err("stream_unavailable", "流文件缺失或未生成", 503)
    total = path.stat().st_size
    try:
        with path.open("rb") as f:
            if f.read(4) != b"OggS":
                return err("stream_unavailable", "流文件损坏（缺少 Ogg 头）", 503)
    except OSError as exc:
        return err("stream_unavailable", f"流文件不可读: {exc}", 503)

    range_hdr = request.headers.get("Range")
    start, end = 0, total - 1
    status = 200
    if range_hdr:
        parsed = parse_range(range_hdr, total)
        if parsed is None:
            resp = web.Response(status=416, headers={
                "Content-Range": f"bytes */{total}", "Accept-Ranges": "bytes",
            })
            resp.headers.update(CORS_HEADERS)
            return resp
        start, end = parsed
        status = 206
    resp = web.StreamResponse(status=status, headers={
        "Content-Type": "audio/ogg",
        "Accept-Ranges": "bytes",
        "Content-Length": str(end - start + 1),
        "X-Stream-Profile": "esp32-mono" if esp32 else "stereo",
    })
    if status == 206:
        resp.headers["Content-Range"] = f"bytes {start}-{end}/{total}"
    resp.headers.update(CORS_HEADERS)
    await resp.prepare(request)
    if request.method == "HEAD":
        await resp.write_eof()
        return resp
    try:
        with path.open("rb") as f:
            f.seek(start)
            remaining = end - start + 1
            while remaining > 0:
                if _client_gone(request):
                    break
                chunk = f.read(min(CHUNK_SIZE, remaining))
                if not chunk:
                    log.warning("stream truncated: %s", path)
                    break
                await resp.write(chunk)
                remaining -= len(chunk)
        if not _client_gone(request):
            await resp.write_eof()
    except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError, OSError):
        return resp
    return resp


async def handle_stream_stereo(request: web.Request) -> web.StreamResponse:
    return await handle_stream(request, esp32=False)


async def handle_stream_esp32(request: web.Request) -> web.StreamResponse:
    return await handle_stream(request, esp32=True)


async def handle_play(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except ValueError:
        return err("bad_json", "JSON 格式错误", 400)
    body = body or {}
    dev = body.get("device") or "default"
    bad = check_device(dev)
    if bad:
        return bad
    ids = body.get("ids")
    if ids is None and body.get("id"):
        ids = [body["id"]]
    if not isinstance(ids, list) or not ids:
        return err("bad_request", "ids 或 id 不能为空", 400)
    now = await request.app["devices"].play(
        dev, [str(i) for i in ids], bool(body.get("shuffle", False)), request.host
    )
    return ok({"ok": True, "now": now})


async def handle_control(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except ValueError:
        return err("bad_json", "JSON 格式错误", 400)
    body = body or {}
    dev = body.get("device") or "default"
    bad = check_device(dev)
    if bad:
        return bad
    action = body.get("action", "")
    if action not in ("pause", "resume", "next", "prev", "stop", "volume"):
        return err("bad_action", "不支持的动作", 400)
    try:
        now = await request.app["devices"].control(
            dev, action, body.get("value"), request.host
        )
    except ValueError as exc:
        if str(exc) == "EMPTY_QUEUE":
            return err("empty_queue", "设备队列为空", 409)
        raise
    return ok({"ok": True, "now": now})


async def handle_device_now(request: web.Request) -> web.Response:
    dev = request.match_info["device"]
    bad = check_device(dev)
    if bad:
        return bad
    now = await request.app["devices"].get_now(dev, request.host)
    return ok(now)


async def handle_device_ended(request: web.Request) -> web.Response:
    dev = request.match_info["device"]
    bad = check_device(dev)
    if bad:
        return bad
    try:
        now = await request.app["devices"].ended(dev, request.host)
    except ValueError:
        return err("empty_queue", "设备队列为空", 409)
    return ok(now)


async def handle_devices(request: web.Request) -> web.Response:
    return ok({"items": await request.app["devices"].snapshot()})


async def handle_index(request: web.Request) -> web.Response:
    index = BASE_DIR / "static" / "index.html"
    return web.FileResponse(index, headers={"Cache-Control": "no-cache"})


async def on_startup(app: web.Application) -> None:
    ensure_dirs()
    store: Store = app["store"]
    store.init()
    devices: DeviceState = app["devices"]
    devices.load()
    transcoder: Transcoder = app["transcoder"]
    transcoder.start()
    for track in store.pending_or_converting():
        if track["status"] == "pending":
            srcs = sorted(UPLOADS_DIR.glob(f"{track['id']}.*"))
        else:
            srcs = sorted(UPLOADS_DIR.glob(f"{track['id']}.*")) or [
                MUSIC_DIR / track["category"] / track["filename"]
            ]
        if srcs and srcs[0].is_file():
            transcoder.enqueue(track, srcs[0])
        else:
            store.update_track(track["id"], status="failed", error="重启恢复时源文件缺失")
            transcoder.jobs[track["id"]] = {
                "track_id": track["id"], "state": "failed",
                "progress": 0.0, "error": "重启恢复时源文件缺失",
            }
    log.info("music-server started on %s:%s", HOST, PORT)


async def on_cleanup(app: web.Application) -> None:
    await app["transcoder"].stop()


def create_app() -> web.Application:
    # aiohttp 的 MultipartReader 把 client_max_size=0 当作「上限 0 字节」，
    # 必须用 sys.maxsize 放开框架层限制，再由上传 handler 逐文件按 MAX_UPLOAD_MB 计数。
    app = web.Application(middlewares=[cors_and_auth], client_max_size=sys.maxsize)
    app["store"] = Store()
    app["devices"] = DeviceState(app["store"])
    app["transcoder"] = Transcoder(app["store"])
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)

    app.router.add_get("/api/health", handle_health)
    app.router.add_get("/api/tracks", handle_list_tracks)
    app.router.add_post("/api/tracks", handle_upload)
    app.router.add_get("/api/tracks/{id}", handle_get_track)
    app.router.add_patch("/api/tracks/{id}", handle_patch_track)
    app.router.add_delete("/api/tracks/{id}", handle_delete_track)
    app.router.add_post("/api/tracks/{id}/move", handle_move_track)
    app.router.add_post("/api/tracks/{id}/convert", handle_convert)
    app.router.add_get("/api/categories", handle_categories)
    app.router.add_get("/api/docs", handle_docs)
    app.router.add_get("/api/jobs", handle_jobs)
    app.router.add_post("/api/play", handle_play)
    app.router.add_post("/api/control", handle_control)
    app.router.add_get("/api/devices", handle_devices)
    app.router.add_get("/api/devices/{device}/now", handle_device_now)
    app.router.add_post("/api/devices/{device}/ended", handle_device_ended)
    app.router.add_get("/stream/{id}", handle_stream_stereo)
    app.router.add_get("/stream/{id}/esp32", handle_stream_esp32)
    app.router.add_static("/static", BASE_DIR / "static", show_index=False)
    app.router.add_get("/", handle_index)
    return app


def main() -> None:
    web.run_app(create_app(), host=HOST, port=PORT, access_log=None)


if __name__ == "__main__":
    main()
