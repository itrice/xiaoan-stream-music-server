"""已有曲库一次性导入工具（直接调 store.py / transcoder.py，不走 HTTP）。

用法：
    python import_library.py --dry-run    # 只统计，不转码不写库
    python import_library.py              # 幂等导入
    python import_library.py --force      # 忽略已入库记录重来
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import json
import os
import shutil
import uuid
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from config import (
    BASE_DIR, DATA_DIR, IMPORT_CONCURRENCY, MUSIC_DIR, OPUS_BITRATE,
    SAMPLE_RATE, SOURCE_MUSIC_DIR, TMP_DIR, make_filename, now_iso,
)
from classifier import classify, repair
from store import Store, track_to_dict
import transcoder
from transcoder import generate_esp32, probe, probe_duration

TOOLS_DIR = BASE_DIR.parent / "tools"
INFOS_PATH = TOOLS_DIR / "zmusic_infos.json"
PLAN_PATH = TOOLS_DIR / "transcode_plan.json"
CSV_PATH = TOOLS_DIR / "zmusic_classify_preview.csv"


def load_classifier() -> dict[str, str]:
    """返回 {rel: category}；优先读现成 CSV，缺失时现场用 classifier.py 推演。"""
    if CSV_PATH.is_file():
        with CSV_PATH.open("r", encoding="utf-8-sig", newline="") as f:
            return {r["rel"]: r["category"].strip().lower() for r in csv.DictReader(f) if r.get("rel")}
    infos = json.loads(INFOS_PATH.read_text(encoding="utf-8"))
    return {info["rel"]: classify(info)[0] for info in infos}


def repair_text(s: str) -> str:
    return repair(s or "")


def build_plan(source: Path) -> list[dict[str, Any]]:
    infos = json.loads(INFOS_PATH.read_text(encoding="utf-8"))
    plan = {r["rel"]: r["name"] for r in json.loads(PLAN_PATH.read_text(encoding="utf-8"))}
    cats = load_classifier()
    rows = []
    for x in sorted(infos, key=lambda r: r["rel"]):
        rel = x["rel"]
        artist = repair_text(x.get("artist") or "")
        title = repair_text(x.get("title") or "")
        album = repair_text(x.get("album") or "")
        category = cats.get(rel, "other").lower()
        stem = plan.get(rel) or Path(rel).stem
        filename = make_filename(artist, title, stem)
        rows.append({
            "rel": rel, "src": source / rel, "ext": x.get("ext", ""),
            "size": x.get("size", 0), "dur": x.get("dur", 0),
            "artist": artist, "title": title, "album": album,
            "category": category, "filename": filename,
        })
    return rows


async def pcm_md5(path: Path) -> str:
    cmd = [
        "ffmpeg", "-v", "error", "-i", str(path),
        "-map", "0:a:0", "-ac", "2", "-ar", "24000", "-f", "md5", "-",
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
        out, _ = await proc.communicate()
        if proc.returncode != 0:
            return ""
        return out.decode("ascii", "replace").strip().replace("MD5=", "")
    except OSError:
        return ""


async def resolve_duplicates(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """同 (category, filename) 组：PCM md5 完全相同去重，不同则追加 (2)/(3)。"""
    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        groups[(r["category"], r["filename"])].append(r)
    kept: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    for (cat, fname), group in groups.items():
        if len(group) == 1:
            kept.append(group[0])
            continue
        seen: dict[str, str] = {}
        n = 1
        for r in group:
            digest = await pcm_md5(r["src"]) if r["src"].is_file() else ""
            if digest and digest in seen:
                skipped.append({"rel": r["rel"], "duplicate_of": seen[digest]})
                continue
            if digest:
                seen[digest] = r["rel"]
            stem, ext = os.path.splitext(fname)
            r["filename"] = fname if n == 1 else f"{stem} ({n}){ext}"
            n += 1
            kept.append(r)
    kept.sort(key=lambda r: r["rel"])
    return kept, skipped


async def transcode_one(
    row: dict[str, Any], tid: str, sem: asyncio.Semaphore,
    music_dir: Path, tmp_dir: Path,
) -> dict[str, Any]:
    async with sem:
        src: Path = row["src"]
        tmp_out = tmp_dir / f"{tid}.{uuid.uuid4().hex}.ogg"
        target = music_dir / row["category"] / row["filename"]
        target.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-nostdin",
            "-i", str(src), "-vn", "-map", "0:a:0",
            "-ac", "2", "-ar", str(SAMPLE_RATE),
            "-c:a", "libopus", "-b:a", OPUS_BITRATE,
            "-metadata", f"title={row['title']}",
            "-metadata", f"artist={row['artist']}",
            "-metadata", f"album={row['album']}",
            "-metadata", f"genre={row['category']}",
            "-metadata", f"track_id={tid}",
            "-progress", "pipe:1", "-nostats",
            "-f", "ogg", str(tmp_out),
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            tmp_out.unlink(missing_ok=True)
            return {"rel": row["rel"], "id": tid, "ok": False,
                    "error": stderr.decode("utf-8", "replace")[-1000:]}
        info = await probe(tmp_out)
        stream = next((s for s in info.get("streams", []) if s.get("codec_type") == "audio"), {})
        dur = probe_duration(info)
        if stream.get("codec_name") != "opus" or int(stream.get("channels") or 0) != 2 or dur <= 0:
            tmp_out.unlink(missing_ok=True)
            return {"rel": row["rel"], "id": tid, "ok": False, "error": "输出校验失败"}
        ok_esp32, esp32_reason, esp32_size = await generate_esp32(
            {"id": tid, "title": row["title"], "artist": row["artist"],
             "album": row["album"], "category": row["category"]},
            src, music_dir, dur,
        )
        if not ok_esp32:
            tmp_out.unlink(missing_ok=True)
            return {"rel": row["rel"], "id": tid, "ok": False, "error": esp32_reason}
        local_tmp = target.parent / f".{tid}.{uuid.uuid4().hex}.tmp.ogg"
        try:
            shutil.copyfile(tmp_out, local_tmp)
            os.replace(local_tmp, target)
            tmp_out.unlink(missing_ok=True)
        except OSError as exc:
            local_tmp.unlink(missing_ok=True)
            tmp_out.unlink(missing_ok=True)
            return {"rel": row["rel"], "id": tid, "ok": False, "error": f"落盘失败: {exc}"}
        return {"rel": row["rel"], "id": tid, "ok": True, "duration": round(dur, 3),
                "size": target.stat().st_size, "esp32_size": esp32_size}


def main() -> None:
    ap = argparse.ArgumentParser(description="导入已有曲库")
    ap.add_argument("--dry-run", action="store_true", help="只打印统计，不转码不写库")
    ap.add_argument("--force", action="store_true", help="忽略已入库记录重来")
    ap.add_argument("--source", type=Path, default=SOURCE_MUSIC_DIR)
    ap.add_argument("--music-dir", type=Path, default=MUSIC_DIR)
    ap.add_argument("--data-dir", type=Path, default=DATA_DIR)
    ap.add_argument("--concurrency", type=int, default=IMPORT_CONCURRENCY)
    args = ap.parse_args()

    music_dir, data_dir = args.music_dir, args.data_dir
    tmp_dir = data_dir / "tmp"
    transcoder.TMP_DIR = tmp_dir
    (data_dir / "uploads").mkdir(parents=True, exist_ok=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)

    rows = build_plan(args.source)
    print(f"扫描到 {len(rows)} 条记录")
    print("按分类计数：", dict(Counter(r["category"] for r in rows)))

    store = Store(db_path=data_dir / "music.db", music_dir=music_dir)
    store.init()
    active = {(t["category"], t["filename"]) for t in store.all_active()} if not args.force else set()

    if args.dry_run:
        kept, skipped = asyncio.run(resolve_duplicates(rows))
        todo = [r for r in kept if (r["category"], r["filename"]) not in active]
        print(f"完全重复跳过：{len(skipped)}；待导入：{len(todo)}；已存在跳过：{len(kept) - len(todo)}")
        print("重名组处理计划：")
        groups = defaultdict(list)
        for r in rows:
            groups[(r["category"], r["filename"].split(" (")[0])].append(r["rel"])
        for (cat, fname), items in groups.items():
            if len(items) > 1:
                print(f"  {cat}/{fname}: {len(items)} 个 -> {items}")
        return

    kept, skipped = asyncio.run(resolve_duplicates(rows))
    todo = [r for r in kept if (r["category"], r["filename"]) not in active]
    print(f"完全重复跳过 {len(skipped)}，已存在跳过 {len(kept) - len(todo)}，实际导入 {len(todo)}")

    sem = asyncio.Semaphore(max(1, args.concurrency))
    results: list[dict[str, Any]] = []
    start_id = store.max_id_number() + 1 if not args.force else 1

    async def run_all() -> None:
        tasks = []
        for i, r in enumerate(todo, start_id):
            tid = f"trk_{i:04d}"
            tasks.append(asyncio.create_task(transcode_one(r, tid, sem, music_dir, tmp_dir)))
        for task in asyncio.as_completed(tasks):
            results.append(await task)

    asyncio.run(run_all())
    ok_rows = [r for r in results if r["ok"]]
    failed = [r for r in results if not r["ok"]]

    # 成功项按 rel 顺序插库，保持标签 track_id 与 DB id 一致
    ok_by_rel = {r["rel"]: r for r in ok_rows}
    for r in todo:
        res = ok_by_rel.get(r["rel"])
        if not res:
            continue
        store.add_track(
            title=r["title"], artist=r["artist"], album=r["album"],
            category=r["category"], filename=r["filename"],
            status="ready", duration=res["duration"], size=res["size"],
            esp32_size=res.get("esp32_size"), esp32_updated_at=now_iso(),
            source_name=r["rel"], track_id=res["id"],
        )
    data_dir.mkdir(parents=True, exist_ok=True)
    report = {
        "total_source": len(rows), "imported": len(ok_rows),
        "skipped_duplicates": skipped, "failed": failed,
        "healthy_count": store.healthy_count(),
    }
    (data_dir / "import_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    with (data_dir / "catalog_preview.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["id", "category", "filename", "title", "artist", "duration", "rel"])
        w.writeheader()
        for t in store.all_active():
            w.writerow({
                "id": t["id"], "category": t["category"], "filename": t["filename"],
                "title": t["title"], "artist": t["artist"], "duration": t["duration"],
                "rel": t["source_name"] or "",
            })
    print(f"导入完成：成功 {len(ok_rows)}，失败 {len(failed)}，健康曲目 {store.healthy_count()}")
    if failed:
        print("失败明细：", json.dumps(failed[:10], ensure_ascii=False))


if __name__ == "__main__":
    main()
