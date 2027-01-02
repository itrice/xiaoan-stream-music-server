"""ffmpeg 转码封装、内存任务队列、进度解析与命名/标签处理。"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import uuid
from pathlib import Path
from typing import Any

from mutagen.oggopus import OggOpus

from config import (
    ESP32_BITRATE, ESP32_FRAME_DURATION_MS, ESP32_INPUT_SAMPLE_RATE,
    ESP32_MAX_PACKET_BYTES, MUSIC_DIR, OPUS_BITRATE, SAMPLE_RATE, TMP_DIR,
    TRANSCODE_CONCURRENCY, UPLOADS_DIR, esp32_path, now_iso,
)
from store import Store


async def probe(path: Path) -> dict[str, Any]:
    """调用 ffprobe 获取容器与音频流信息；失败返回空字典。"""
    cmd = [
        "ffprobe", "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(path),
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
        out, _ = await proc.communicate()
        if proc.returncode != 0:
            return {}
        return json.loads(out.decode("utf-8", "replace"))
    except (OSError, ValueError):
        return {}


def probe_duration(info: dict[str, Any]) -> float:
    try:
        return float(info.get("format", {}).get("duration") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def probe_tags(info: dict[str, Any]) -> dict[str, str]:
    """大小写不敏感地读取 format_tags。"""
    raw = info.get("format", {}).get("tags") or {}
    return {k.lower(): str(v) for k, v in raw.items() if v is not None}


def _tail_lines(text: str, n: int = 20) -> str:
    lines = [ln for ln in text.splitlines() if ln.strip()]
    return "\n".join(lines[-n:])


async def probe_packets(path: Path) -> tuple[int, list[float]]:
    """返回 (最大 Opus 包字节数, 包时长秒列表)；探测失败返回 (0, [])。"""
    cmd = [
        "ffprobe", "-v", "error", "-select_streams", "a:0",
        "-show_entries", "packet=size,duration_time",
        "-of", "csv=p=0", str(path),
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
        out, _ = await proc.communicate()
        if proc.returncode != 0:
            return 0, []
        max_size = 0
        durations: list[float] = []
        for line in out.decode("utf-8", "replace").splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 2:
                continue
            try:
                size = int(parts[1])
            except ValueError:
                continue
            max_size = max(max_size, size)
            try:
                durations.append(float(parts[0]))
            except ValueError:
                pass
        return max_size, durations
    except (OSError, ValueError):
        return 0, []


def _metadata_args(track: dict[str, Any], tid: str) -> list[str]:
    return [
        "-metadata", f"title={track.get('title', '')}",
        "-metadata", f"artist={track.get('artist', '')}",
        "-metadata", f"album={track.get('album', '')}",
        "-metadata", f"genre={track.get('category', 'other')}",
        "-metadata", f"track_id={tid}",
    ]


def esp32_ffmpeg_cmd(src: Path, dst: Path, track: dict[str, Any], tid: str) -> list[str]:
    """ESP32-S3 专用单声道 Ogg/Opus，预生成；60ms 帧、48kbps、24kHz 输入带宽。"""
    return [
        "ffmpeg", "-y", "-hide_banner", "-nostdin",
        "-i", str(src), "-vn", "-map", "0:a:0",
        "-ac", "1", "-ar", str(ESP32_INPUT_SAMPLE_RATE),
        "-c:a", "libopus", "-b:a", ESP32_BITRATE,
        "-frame_duration", str(ESP32_FRAME_DURATION_MS),
        *_metadata_args(track, tid),
        "-f", "ogg", str(dst),
    ]


async def verify_esp32(path: Path, expected_duration: float = 0.0) -> tuple[bool, str, int]:
    """二次探测确认单声道 Ogg/Opus、60ms 帧、单包 <= 2KB，返回 (通过, 原因, 字节数)。"""
    info = await probe(path)
    fmt = info.get("format", {})
    stream = next(
        (s for s in info.get("streams", []) if s.get("codec_type") == "audio"), {}
    )
    if fmt.get("format_name") != "ogg" or stream.get("codec_name") != "opus":
        return False, "输出校验失败：非 Ogg/Opus", 0
    if int(stream.get("channels") or 0) != 1:
        return False, "输出校验失败：非单声道", 0
    if stream.get("channel_layout") not in (None, "mono"):
        return False, "输出校验失败：声道布局非 mono", 0
    try:
        audio = OggOpus(str(path))
        if audio.info.channels != 1:
            return False, "输出校验失败：mutagen 检测到非单声道", 0
    except Exception as exc:
        return False, f"输出校验失败：无法解析 OggOpus ({exc})", 0

    dur = probe_duration(info)
    if dur <= 0:
        return False, "输出校验失败：时长为 0", 0
    if expected_duration > 0 and abs(dur - expected_duration) > max(2.0, expected_duration * 0.01):
        return False, f"输出时长偏差过大：{dur:.2f}s vs {expected_duration:.2f}s", 0

    max_size, durations = await probe_packets(path)
    if max_size <= 0 or max_size > ESP32_MAX_PACKET_BYTES:
        return False, f"输出校验失败：单包 {max_size} 字节超过 {ESP32_MAX_PACKET_BYTES} 字节限制", 0
    if durations:
        ok_frames = sum(1 for d in durations if 0.055 <= d <= 0.065)
        if ok_frames / len(durations) < 0.95:
            return False, "输出校验失败：音频包时长不是 60ms", 0
    return True, "", int(fmt.get("size") or path.stat().st_size)


async def generate_esp32(
    track: dict[str, Any], src: Path, music_dir: Path = MUSIC_DIR,
    expected_duration: float = 0.0,
) -> tuple[bool, str, int]:
    """从 src 生成并二次校验 ESP32 单声道文件，原子落盘到 MUSIC_DIR/esp32/{id}.ogg。"""
    tid = track["id"]
    tmp_out = TMP_DIR / f"{tid}.{uuid.uuid4().hex}.esp32.ogg"
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    try:
        proc = await asyncio.create_subprocess_exec(
            *esp32_ffmpeg_cmd(src, tmp_out, track, tid),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            return False, _tail_lines(stderr.decode("utf-8", "replace")) or "ESP32 ffmpeg 转码失败", 0
        passed, reason, size = await verify_esp32(tmp_out, expected_duration)
        if not passed:
            return False, reason, 0
        target = esp32_path(tid, music_dir)
        target.parent.mkdir(parents=True, exist_ok=True)
        local_tmp = target.parent / f".{tid}.{uuid.uuid4().hex}.tmp.ogg"
        try:
            shutil.copyfile(tmp_out, local_tmp)
            os.replace(local_tmp, target)
        except OSError as exc:
            local_tmp.unlink(missing_ok=True)
            return False, f"ESP32 文件落盘失败: {exc}", 0
        return True, "", size
    except OSError as exc:
        return False, f"无法启动 ESP32 ffmpeg: {exc}", 0
    finally:
        tmp_out.unlink(missing_ok=True)


class Transcoder:
    def __init__(self, store: Store, music_dir: Path = MUSIC_DIR,
                 concurrency: int = TRANSCODE_CONCURRENCY):
        self.store = store
        self.music_dir = music_dir
        self.concurrency = max(1, concurrency)
        self.jobs: dict[str, dict[str, Any]] = {}
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._sem = asyncio.Semaphore(self.concurrency)
        self._workers: list[asyncio.Task[None]] = []

    def start(self) -> None:
        if not self._workers:
            for _ in range(self.concurrency):
                self._workers.append(asyncio.create_task(self._worker()))

    async def stop(self) -> None:
        for w in self._workers:
            w.cancel()
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()

    def enqueue(self, track: dict[str, Any], src: Path, *, replace_ready: bool = False) -> None:
        tid = track["id"]
        self.jobs[tid] = {
            "track_id": tid, "state": "queued", "progress": 0.0, "error": None,
        }
        self._queue.put_nowait({
            "track": track, "src": Path(src), "replace_ready": replace_ready,
        })

    def recent_jobs(self) -> list[dict[str, Any]]:
        """返回排队中/进行中/最近失败的任务。"""
        return [
            dict(j) for j in self.jobs.values()
            if j["state"] in ("queued", "running", "failed")
        ]

    async def _worker(self) -> None:
        while True:
            job = await self._queue.get()
            try:
                async with self._sem:
                    await self._run(job)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # 兜底，避免单个任务打挂 worker
                tid = job["track"]["id"]
                self.jobs[tid] = {
                    "track_id": tid, "state": "failed", "progress": 0.0,
                    "error": f"内部异常: {exc}",
                }
                if not job.get("replace_ready"):
                    self.store.update_track(tid, status="failed", error=str(exc)[:1000])
            finally:
                self._queue.task_done()

    async def _run(self, job: dict[str, Any]) -> None:
        track: dict[str, Any] = job["track"]
        src: Path = job["src"]
        replace_ready: bool = job["replace_ready"]
        tid = track["id"]
        self.jobs[tid] = {"track_id": tid, "state": "running", "progress": 0.0, "error": None}
        if not replace_ready:
            self.store.update_track(tid, status="converting", error=None)

        def fail(msg: str) -> None:
            self.jobs[tid] = {"track_id": tid, "state": "failed", "progress": 0.0, "error": msg}
            if not replace_ready:
                self.store.update_track(tid, status="failed", error=msg[:2000])

        if not src.is_file():
            fail("源文件不存在")
            return

        src_info = await probe(src)
        src_dur = probe_duration(src_info)
        if src_dur <= 0:
            # 伪装的坏文件：让 ffmpeg 直接失败并给出真实错误
            src_dur = 0.0

        tmp_out = TMP_DIR / f"{tid}.{uuid.uuid4().hex}.ogg"
        tmp_out.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-nostdin",
            "-i", str(src), "-vn", "-map", "0:a:0",
            "-ac", "2", "-ar", str(SAMPLE_RATE),
            "-c:a", "libopus", "-b:a", OPUS_BITRATE,
            "-metadata", f"title={track.get('title', '')}",
            "-metadata", f"artist={track.get('artist', '')}",
            "-metadata", f"album={track.get('album', '')}",
            "-metadata", f"genre={track.get('category', 'other')}",
            "-metadata", f"track_id={tid}",
            "-progress", "pipe:1", "-nostats",
            "-f", "ogg", str(tmp_out),
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            stderr_task = asyncio.create_task(proc.stderr.read())  # type: ignore[union-attr]
            assert proc.stdout is not None
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                text = line.decode("utf-8", "replace").strip()
                if "=" not in text:
                    continue
                key, val = text.split("=", 1)
                if key in ("out_time_us", "out_time_ms") and src_dur > 0:
                    try:
                        us = float(val)
                    except ValueError:
                        continue
                    if us >= 0:
                        p = min(1.0, us / (src_dur * 1_000_000))
                        self.jobs[tid]["progress"] = round(p, 4)
            stderr_bytes = await stderr_task
            ret = await proc.wait()
        except OSError as exc:
            tmp_out.unlink(missing_ok=True)
            fail(f"无法启动 ffmpeg: {exc}")
            return

        if ret != 0:
            tmp_out.unlink(missing_ok=True)
            fail(_tail_lines(stderr_bytes.decode("utf-8", "replace")) or "ffmpeg 转码失败")
            return

        out_info = await probe(tmp_out)
        stream = next(
            (s for s in out_info.get("streams", []) if s.get("codec_type") == "audio"), {}
        )
        if stream.get("codec_name") != "opus" or int(stream.get("channels") or 0) != 2:
            tmp_out.unlink(missing_ok=True)
            fail("输出校验失败：非 opus 或声道数不为 2")
            return
        out_dur = probe_duration(out_info)
        if src_dur > 0 and abs(out_dur - src_dur) > max(2.0, src_dur * 0.01):
            tmp_out.unlink(missing_ok=True)
            fail(f"输出时长偏差过大：{out_dur:.2f}s vs {src_dur:.2f}s")
            return
        if out_dur <= 0:
            tmp_out.unlink(missing_ok=True)
            fail("输出时长为 0")
            return

        # 两个 profile 全部校验通过后才标记 ready；ESP32 单声道文件在转码阶段预生成
        ok_esp32, esp32_reason, esp32_size = await generate_esp32(
            track, src, self.music_dir, out_dur
        )
        if not ok_esp32:
            tmp_out.unlink(missing_ok=True)
            fail(esp32_reason)
            return

        target = self.music_dir / track["category"] / track["filename"]
        target.parent.mkdir(parents=True, exist_ok=True)
        # 临时文件写到目标同目录，确保 os.replace 原子且不跨卷
        local_tmp = target.parent / f".{tid}.{uuid.uuid4().hex}.tmp.ogg"
        try:
            shutil.copyfile(tmp_out, local_tmp)
            os.replace(local_tmp, target)
            tmp_out.unlink(missing_ok=True)
        except OSError as exc:
            local_tmp.unlink(missing_ok=True)
            tmp_out.unlink(missing_ok=True)
            esp32_path(tid, self.music_dir).unlink(missing_ok=True)
            fail(f"落盘失败: {exc}")
            return

        self.store.update_track(
            tid, duration=round(out_dur, 3), size=target.stat().st_size,
            esp32_size=esp32_size, esp32_updated_at=now_iso(),
            status="ready", error=None, updated_at=now_iso(),
        )
        if not replace_ready and src.parent == UPLOADS_DIR:
            src.unlink(missing_ok=True)
        self.jobs[tid] = {"track_id": tid, "state": "done", "progress": 1.0, "error": None}
