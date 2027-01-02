"""自动化验收（仅标准库 + mutagen），覆盖方案 §11 的 1-11 项。

用法：
    python tests/smoke_test.py --self-start      # 自启隔离服务，完整验收
    python tests/smoke_test.py --base http://... # 对运行中服务验收
    python tests/smoke_test.py --base http://... --quick  # 部署后只读冒烟
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.parse
from pathlib import Path

from mutagen.oggopus import OggOpus

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

BASE_URL = "http://127.0.0.1:8765"
SELF_START = False
QUICK = False
PROC: subprocess.Popen | None = None
TMP_ROOT: Path | None = None
DATA_DIR: Path | None = None
MUSIC_DIR: Path | None = None


def req(method: str, path: str, body: bytes | None = None,
        headers: dict[str, str] | None = None,
        base: str = BASE_URL) -> tuple[int, dict[str, str], bytes]:
    u = urllib.parse.urlparse(base)
    conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=30)
    hdrs = dict(headers or {})
    safe_path = urllib.parse.quote(path, safe="/?=&%:@+,;~")
    try:
        conn.request(method, safe_path, body=body, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, raw
    finally:
        conn.close()


def jreq(method: str, path: str, obj: dict | None = None,
         base: str = BASE_URL) -> tuple[int, dict]:
    body = json.dumps(obj).encode("utf-8") if obj is not None else None
    hdrs = {"Content-Type": "application/json"} if body is not None else {}
    st, _, raw = req(method, path, body, hdrs, base)
    try:
        return st, json.loads(raw.decode("utf-8"))
    except ValueError:
        return st, {}


def make_mp3(path: Path, duration: float = 2.0) -> None:
    subprocess.run([
        "ffmpeg", "-y", "-v", "error", "-f", "lavfi",
        "-i", f"sine=frequency=440:duration={duration}",
        "-c:a", "libmp3lame", "-q:a", "5", str(path),
    ], check=True)


def multipart(fields: dict[str, str], files: list[tuple[str, Path]]) -> tuple[bytes, str]:
    boundary = "----xiaoan-smoke-boundary"
    parts: list[bytes] = []
    for k, v in fields.items():
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode())
    for field, p in files:
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field}\"; "
            f"filename=\"{p.name}\"\r\nContent-Type: application/octet-stream\r\n\r\n".encode()
            + p.read_bytes() + b"\r\n"
        )
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def wait_ready(tid: str, timeout: float = 60.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        st, data = jreq("GET", f"/api/tracks/{tid}")
        if st == 200 and data.get("status") == "ready":
            return data
        if st == 200 and data.get("status") == "failed":
            raise AssertionError(f"转码失败: {data.get('error')}")
        time.sleep(0.3)
    raise AssertionError(f"{tid} 在 {timeout}s 内未就绪")


def start_server() -> subprocess.Popen:
    global TMP_ROOT, DATA_DIR, MUSIC_DIR
    if TMP_ROOT is None:
        TMP_ROOT = Path(tempfile.mkdtemp(prefix="xiaoan-smoke-"))
        DATA_DIR = TMP_ROOT / "data"
        MUSIC_DIR = TMP_ROOT / "music"
    env = os.environ.copy()
    env.update({
        "DATA_DIR": str(DATA_DIR), "MUSIC_DIR": str(MUSIC_DIR),
        "SOURCE_MUSIC_DIR": str(TMP_ROOT / "source"),
        "HOST": "127.0.0.1", "PORT": str(urllib.parse.urlparse(BASE_URL).port or 8765),
    })
    proc = subprocess.Popen([sys.executable, str(BASE_DIR / "server.py")],
                            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.time() + 20
    while time.time() < deadline:
        try:
            st, _, _ = req("GET", "/api/health")
            if st == 200:
                return proc
        except OSError:
            pass
        time.sleep(0.2)
    proc.terminate()
    raise RuntimeError("服务启动超时")


class SmokeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        global PROC
        if SELF_START:
            PROC = start_server()
        make_mp3(TMP_ROOT / "test.mp3" if TMP_ROOT else Path(tempfile.gettempdir()) / "xiaoan_smoke.mp3")

    @classmethod
    def tearDownClass(cls):
        if PROC:
            PROC.terminate()
            try:
                PROC.wait(timeout=5)
            except subprocess.TimeoutExpired:
                PROC.kill()
        if TMP_ROOT:
            shutil.rmtree(TMP_ROOT, ignore_errors=True)

    def test_01_health(self):
        st, data = jreq("GET", "/api/health")
        self.assertEqual(st, 200)
        self.assertTrue(data["ok"])

    def test_02_to_04_upload_search_stream(self):
        if QUICK:
            st, data = jreq("GET", "/api/tracks")
            self.assertEqual(st, 200)
            self.assertIn("items", data)
            return
        mp3 = TMP_ROOT / "test.mp3" if TMP_ROOT else Path(tempfile.gettempdir()) / "xiaoan_smoke.mp3"
        body, ct = multipart({"category": "pop", "title": "烟雾测试曲", "artist": "测试歌手"},
                             [("file", mp3)])
        st, _, raw = req("POST", "/api/tracks", body, {"Content-Type": ct})
        self.assertEqual(st, 201, raw.decode("utf-8", "replace"))
        items = json.loads(raw.decode("utf-8"))["items"]
        tid = items[0]["id"]
        self.assertEqual(items[0]["status"], "pending")
        track = wait_ready(tid)

        st, data = jreq("GET", "/api/tracks?q=烟雾测试曲")
        self.assertEqual(st, 200)
        self.assertTrue(any(t["id"] == tid for t in data["items"]))
        st, data = jreq("GET", "/api/categories")
        self.assertIn("pop", {c["name"] for c in data["items"]})

        st, hdrs, raw = req("GET", f"/stream/{tid}")
        self.assertEqual(st, 200)
        self.assertEqual(hdrs["content-type"], "audio/ogg")
        self.assertEqual(hdrs["accept-ranges"], "bytes")
        total = len(raw)
        st, hdrs, raw = req("GET", f"/stream/{tid}", headers={"Range": "bytes=0-999"})
        self.assertEqual(st, 206)
        self.assertEqual(hdrs["content-range"], f"bytes 0-999/{total}")
        self.assertEqual(len(raw), 1000)
        st, hdrs, _ = req("GET", f"/stream/{tid}", headers={"Range": "bytes=99999999-"})
        self.assertEqual(st, 416)

        # ESP32 单声道派生流
        st, hdrs, esp_raw = req("GET", f"/stream/{tid}/esp32")
        self.assertEqual(st, 200)
        self.assertEqual(hdrs["content-type"], "audio/ogg")
        self.assertEqual(hdrs["x-stream-profile"], "esp32-mono")
        self.assertEqual(hdrs["accept-ranges"], "bytes")
        esp_file = TMP_ROOT / "esp32_profile.ogg" if TMP_ROOT else Path(tempfile.gettempdir()) / "xiaoan_esp32_profile.ogg"
        esp_file.write_bytes(esp_raw)
        info = json.loads(subprocess.check_output([
            "ffprobe", "-v", "error", "-print_format", "json",
            "-show_format", "-show_streams", str(esp_file),
        ]))
        audio_stream = next(s for s in info["streams"] if s["codec_type"] == "audio")
        self.assertEqual(info["format"]["format_name"], "ogg")
        self.assertEqual(audio_stream["codec_name"], "opus")
        self.assertEqual(int(audio_stream["channels"]), 1)
        packets = subprocess.check_output([
            "ffprobe", "-v", "error", "-select_streams", "a:0",
            "-show_entries", "packet=size,duration_time", "-of", "csv=p=0", str(esp_file),
        ]).decode().splitlines()
        sizes = [int(line.split(",")[1]) for line in packets if "," in line]
        durs = [float(line.split(",")[0]) for line in packets if "," in line]
        self.assertTrue(sizes and max(sizes) <= 2048)
        self.assertGreaterEqual(sum(1 for d in durs if 0.055 <= d <= 0.065) / len(durs), 0.95)

        # HEAD / Range / 416 on ESP32 profile
        st, hdrs, head_raw = req("HEAD", f"/stream/{tid}/esp32")
        self.assertEqual(st, 200)
        self.assertEqual(head_raw, b"")
        self.assertEqual(int(hdrs["content-length"]), len(esp_raw))
        st, hdrs, part = req("GET", f"/stream/{tid}/esp32", headers={"Range": "bytes=0-999"})
        self.assertEqual(st, 206)
        self.assertEqual(hdrs["content-range"], f"bytes 0-999/{len(esp_raw)}")
        self.assertEqual(len(part), 1000)

        # 只读契约与文档
        st, data = jreq("GET", "/api/docs")
        self.assertEqual(st, 200)
        self.assertEqual(data["version"], "2.1")
        self.assertIn("read_only_endpoints", data)
        self.assertIn("ogg_specs", data)
        st, data = jreq("GET", "/api/tracks?status=ready&limit=30&offset=0")
        self.assertEqual(st, 200)
        self.assertIn("items", data)
        self.assertIn("size", track)
        self.assertIn("updated_at", track)
        self.assertIn("esp32_size", track)
        self.assertIn("esp32_updated_at", track)
        self.assertEqual(track["esp32_stream_url"], f"/stream/{tid}/esp32")

        # 流文件损坏 -> 503（仅自启隔离模式，避免动线上数据）
        if SELF_START and MUSIC_DIR:
            esp_target = MUSIC_DIR / "esp32" / f"{tid}.ogg"
            if esp_target.is_file():
                backup = esp_target.read_bytes()
                esp_target.write_bytes(b"NOT_OGG_DATA")
                st, _, _ = req("GET", f"/stream/{tid}/esp32")
                self.assertEqual(st, 503)
                esp_target.write_bytes(backup)

        if not QUICK:
            self._test_05_to_10(tid, mp3)

    def _test_05_to_10(self, tid: str, mp3: Path):
        # 5. 设备队列
        st, data = jreq("POST", "/api/play", {"device": "esp32", "id": tid})
        self.assertEqual(st, 200)
        seq = data["now"]["seq"]
        self.assertEqual(data["now"]["state"], "playing")
        self.assertTrue(data["now"]["url"].endswith(f"/stream/{tid}/esp32"))
        st, data = jreq("GET", "/api/devices/esp32/now")
        self.assertEqual(data["seq"], seq)
        st, data = jreq("POST", "/api/devices/esp32/ended")
        self.assertEqual(data["state"], "stopped")
        self.assertIsNone(data["url"])
        self.assertGreater(data["seq"], seq)

        # 6. PATCH 改名 + 标签
        st, data = jreq("PATCH", f"/api/tracks/{tid}", {"title": "新歌名"})
        self.assertEqual(st, 200, str(data))
        self.assertEqual(data["filename"], "测试歌手 - 新歌名.ogg")
        new_path = MUSIC_DIR / "pop" / data["filename"] if MUSIC_DIR else None
        if new_path:
            self.assertTrue(new_path.is_file())
            self.assertFalse((MUSIC_DIR / "pop" / "测试歌手 - 烟雾测试曲.ogg").exists())
            audio = OggOpus(str(new_path))
            def tag_value(a, key):
                v = a[key]
                return v[0] if isinstance(v, list) else v
            self.assertEqual(tag_value(audio, "track_id"), tid)
            self.assertEqual(tag_value(audio, "title"), "新歌名")
        st, _, _ = req("GET", f"/stream/{tid}")
        self.assertEqual(st, 200)

        # 7. 移动
        st, data = jreq("POST", f"/api/tracks/{tid}/move", {"category": "classical"})
        self.assertEqual(st, 200, str(data))
        if MUSIC_DIR:
            self.assertTrue((MUSIC_DIR / "classical" / data["filename"]).is_file())
            self.assertFalse((MUSIC_DIR / "pop" / data["filename"]).exists())

        # 8. 删除
        st, _ = jreq("DELETE", f"/api/tracks/{tid}")
        self.assertEqual(st, 200)
        st, _ = jreq("GET", f"/api/tracks/{tid}")
        self.assertEqual(st, 404)
        st, _, _ = req("GET", f"/stream/{tid}")
        self.assertEqual(st, 404)
        st, _, _ = req("GET", f"/stream/{tid}/esp32")
        self.assertEqual(st, 404)
        if DATA_DIR:
            self.assertTrue(any(tid in p.name for p in (DATA_DIR / "trash").glob("*")))

        # 9. 重复上传同一文件 -> 内容去重跳过；删除后重传应允许
        body, ct = multipart({"category": "pop"}, [("file", mp3)])
        _, _, raw = req("POST", "/api/tracks", body, {"Content-Type": ct})
        first = json.loads(raw.decode("utf-8"))["items"][0]
        wait_ready(first["id"])
        body, ct = multipart({"category": "pop"}, [("file", mp3)])
        st, _, raw = req("POST", "/api/tracks", body, {"Content-Type": ct})
        self.assertEqual(st, 201)
        dup = json.loads(raw.decode("utf-8"))
        self.assertEqual(dup["items"], [])
        self.assertEqual(len(dup["skipped"]), 1)
        self.assertEqual(dup["skipped"][0]["duplicate_of"], first["id"])
        st, _ = jreq("DELETE", f"/api/tracks/{first['id']}")
        self.assertEqual(st, 200)
        body, ct = multipart({"category": "pop"}, [("file", mp3)])
        _, _, raw = req("POST", "/api/tracks", body, {"Content-Type": ct})
        second = json.loads(raw.decode("utf-8"))["items"][0]
        wait_ready(second["id"])
        self.assertNotEqual(first["id"], second["id"])

        # 10. 伪装 mp3 的 txt
        fake = (TMP_ROOT / "fake.mp3") if TMP_ROOT else Path(tempfile.gettempdir()) / "xiaoan_fake.mp3"
        fake.write_text("this is not audio", encoding="utf-8")
        body, ct = multipart({"category": "pop"}, [("file", fake)])
        st, _, raw = req("POST", "/api/tracks", body, {"Content-Type": ct})
        self.assertEqual(st, 201)
        fid = json.loads(raw.decode("utf-8"))["items"][0]["id"]
        deadline = time.time() + 30
        while time.time() < deadline:
            _, d = jreq("GET", f"/api/tracks/{fid}")
            if d.get("status") == "failed":
                self.assertTrue(d.get("error"))
                break
            time.sleep(0.3)
        else:
            self.fail("伪装文件未进入 failed 状态")

    def test_11_restart(self):
        global PROC
        if not SELF_START or QUICK or PROC is None:
            self.skipTest("仅 --self-start 完整模式验证重启")
        st, data = jreq("GET", "/api/health")
        before = data["tracks"]
        PROC.terminate()
        PROC.wait(timeout=10)
        PROC = start_server()
        st, data = jreq("GET", "/api/health")
        self.assertEqual(data["tracks"], before)
        st, now = jreq("GET", "/api/devices/esp32/now")
        self.assertEqual(now["state"], "stopped")
        self.assertGreater(now["seq"], 0)


def main():
    global BASE_URL, SELF_START, QUICK
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=BASE_URL)
    ap.add_argument("--self-start", action="store_true")
    ap.add_argument("--quick", action="store_true")
    args, extra = ap.parse_known_args()
    BASE_URL = args.base
    SELF_START = args.self_start
    QUICK = args.quick
    unittest.main(argv=[sys.argv[0]] + extra, verbosity=2)


if __name__ == "__main__":
    main()
