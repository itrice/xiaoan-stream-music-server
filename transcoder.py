"""ffmpeg 转码封装、内存任务队列、进度解析与命名/标签处理。"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import uuid
from pathlib import Path
from typing import Any

from config import (
    MUSIC_DIR, OPUS_BITRATE, SAMPLE_RATE, TMP_DIR, TRANSCODE_CONCURRENCY,
    UPLOADS_DIR, now_iso,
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
            fail(f"落盘失败: {exc}")
            return

        self.store.update_track(
            tid, duration=round(out_dur, 3), size=target.stat().st_size,
            status="ready", error=None, updated_at=now_iso(),
        )
        if not replace_ready and src.parent == UPLOADS_DIR:
            src.unlink(missing_ok=True)
        self.jobs[tid] = {"track_id": tid, "state": "done", "progress": 1.0, "error": None}
