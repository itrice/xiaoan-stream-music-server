"""为已就绪曲目补生成 ESP32 单声道 Ogg/Opus 派生文件（幂等）。

用法：
    python backfill_esp32.py --dry-run     # 只统计缺多少
    python backfill_esp32.py               # 只补缺失/过期的
    python backfill_esp32.py --force       # 全部重新生成
"""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

import transcoder
from config import DATA_DIR, MUSIC_DIR, esp32_path, now_iso
from store import Store


async def main() -> None:
    ap = argparse.ArgumentParser(description="补生成 ESP32 单声道派生文件")
    ap.add_argument("--dry-run", action="store_true", help="只统计，不写文件")
    ap.add_argument("--force", action="store_true", help="忽略已有文件全部重生成")
    ap.add_argument("--music-dir", type=Path, default=MUSIC_DIR)
    ap.add_argument("--data-dir", type=Path, default=DATA_DIR)
    ap.add_argument("--concurrency", type=int, default=4)
    args = ap.parse_args()

    # 允许自定义目录时同步临时目录，保证临时文件与目标同卷
    transcoder.TMP_DIR = args.data_dir / "tmp"
    transcoder.TMP_DIR.mkdir(parents=True, exist_ok=True)

    store = Store(db_path=args.data_dir / "music.db", music_dir=args.music_dir)
    store.init()
    ready = [t for t in store.all_active() if t["status"] == "ready"]

    todo = []
    for t in ready:
        dst = esp32_path(t["id"], args.music_dir)
        if args.force or not dst.is_file() or not t.get("esp32_updated_at"):
            todo.append(t)
    print(f"就绪曲目 {len(ready)}，待补生成 {len(todo)}")

    if args.dry_run:
        return

    sem = asyncio.Semaphore(max(1, args.concurrency))
    ok_list: list[dict] = []
    failed: list[dict] = []

    async def one(t: dict) -> None:
        tid = t["id"]
        src = args.music_dir / t["category"] / t["filename"]
        if not src.is_file():
            failed.append({"id": tid, "error": "主文件缺失"})
            return
        async with sem:
            passed, reason, size = await transcoder.generate_esp32(
                t, src, args.music_dir, t.get("duration", 0.0)
            )
        if passed:
            store.update_track(tid, esp32_size=size, esp32_updated_at=now_iso())
            ok_list.append({"id": tid, "size": size})
        else:
            failed.append({"id": tid, "error": reason})
        print(f"  {tid}: {'OK' if passed else 'FAIL'} {reason}", flush=True)

    await asyncio.gather(*(one(t) for t in todo))
    report = {
        "ready": len(ready), "generated": len(ok_list), "failed": failed,
        "total_esp32": sum(1 for t in ready if esp32_path(t["id"], args.music_dir).is_file()),
    }
    (args.data_dir / "esp32_backfill_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"完成：成功 {len(ok_list)}，失败 {len(failed)}，ESP32 文件总数 {report['total_esp32']}")
    if failed:
        print("失败明细：", json.dumps(failed[:10], ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
