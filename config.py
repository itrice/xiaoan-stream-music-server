"""配置常量与通用工具函数，支持环境变量覆盖。"""
from __future__ import annotations

import datetime as _dt
import os
import re
import unicodedata
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


def _env_path(name: str, default: str) -> Path:
    return Path(os.environ.get(name, default)).expanduser()


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


SOURCE_MUSIC_DIR = _env_path("SOURCE_MUSIC_DIR", "/srv/extend/Music")
MUSIC_DIR = _env_path("MUSIC_DIR", "/mnt/extend/Music")
DATA_DIR = _env_path("DATA_DIR", "/mnt/extend/music-server/data")

HOST = os.environ.get("HOST", "0.0.0.0")
PORT = _env_int("PORT", 8765)
API_TOKEN = os.environ.get("API_TOKEN", "")
MAX_UPLOAD_MB = _env_int("MAX_UPLOAD_MB", 200)
TRANSCODE_CONCURRENCY = _env_int("TRANSCODE_CONCURRENCY", 2)
IMPORT_CONCURRENCY = _env_int("IMPORT_CONCURRENCY", 4)
OPUS_BITRATE = os.environ.get("OPUS_BITRATE", "64k")
SAMPLE_RATE = _env_int("SAMPLE_RATE", 24000)

# ESP32-S3 专用单声道 profile：预生成，不在请求时临时转码
ESP32_DIR_NAME = "esp32"
ESP32_BITRATE = os.environ.get("ESP32_BITRATE", "48k")
ESP32_INPUT_SAMPLE_RATE = _env_int("ESP32_INPUT_SAMPLE_RATE", 24000)
ESP32_FRAME_DURATION_MS = 60
ESP32_MAX_PACKET_BYTES = 2048

DB_PATH = DATA_DIR / "music.db"
DEVICES_PATH = DATA_DIR / "devices.json"
UPLOADS_DIR = DATA_DIR / "uploads"
TMP_DIR = DATA_DIR / "tmp"
TRASH_DIR = DATA_DIR / "trash"

FIXED_CATEGORIES = (
    "children", "classical", "pop", "light", "quiet-study",
    "story", "dance-dj", "folk-classic", "other",
)
CATEGORY_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
TRACK_ID_RE = re.compile(r"^trk_\d{4,}$")
DEVICE_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
FULLWIDTH_MAP = str.maketrans({
    "，": ",", "！": "!", "？": "?", "（": "(", "）": ")",
    "：": ":", "；": ";", "【": "[", "】": "]", "《": "<", "》": ">",
    "“": '"', "”": '"', "‘": "'", "’": "'",
    "％": "%", "＆": "&", "＃": "#", "、": ",",
})
DECOR_CHARS = set("★☆·•●■◆♪♫♥→~～")
ILLEGAL_CHARS = set('\\/:*?"<>|')


def now_iso() -> str:
    """返回带时区的 ISO8601 时间字符串（本地时区）。"""
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def utc_stamp() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%d-%H%M%S")


def esp32_path(track_id: str, music_dir: Path = MUSIC_DIR) -> Path:
    """ESP32 单声道派生文件路径；按稳定 id 命名，与分类/改名解耦。"""
    return music_dir / ESP32_DIR_NAME / f"{track_id}.ogg"


def ensure_dirs() -> None:
    for d in (DATA_DIR, UPLOADS_DIR, TMP_DIR, TRASH_DIR, MUSIC_DIR,
              MUSIC_DIR / ESP32_DIR_NAME):
        d.mkdir(parents=True, exist_ok=True)
    for cat in FIXED_CATEGORIES:
        (MUSIC_DIR / cat).mkdir(parents=True, exist_ok=True)


def valid_category(cat: str | None) -> bool:
    return bool(cat) and bool(CATEGORY_RE.fullmatch(cat))


def sanitize(name: str) -> str:
    """按 §6.3 清洗单个名称片段，不处理扩展名与 Windows 保留名。"""
    s = unicodedata.normalize("NFKC", name or "").translate(FULLWIDTH_MAP)
    s = "".join(ch for ch in s if ch not in DECOR_CHARS and ch not in ILLEGAL_CHARS)
    s = "".join(ch for ch in s if ord(ch) >= 32 and ord(ch) != 127)
    s = re.sub(r"\s+", " ", s).strip().strip(".")
    return s[:80].strip().strip(".")


def make_filename(artist: str, title: str, fallback_stem: str) -> str:
    """按 §6.3 生成格式化文件名（不含目录、不含重名后缀）。"""
    a, t = sanitize(artist), sanitize(title)
    if a and t:
        stem = f"{a} - {t}"
    elif a or t:
        stem = a or t
    else:
        stem = sanitize(fallback_stem) or "untitled"
    stem = stem[:80].strip().strip(".")
    if stem.split(" ")[0].upper() in WINDOWS_RESERVED:
        stem = "_" + stem
    return f"{stem}.ogg"


def parse_filename_meta(filename: str) -> tuple[str, str]:
    """从原始文件名解析 (artist, title)，按 ' - ' 拆分。"""
    stem = Path(filename or "").stem
    if " - " in stem:
        artist, title = stem.split(" - ", 1)
        return sanitize(artist), sanitize(title)
    return "", sanitize(stem)
