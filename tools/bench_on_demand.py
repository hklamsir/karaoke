#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""A5：長片（>30 分鐘）on-demand 模式量測。

長片唔會整批抽 2fps 縮圖（會係幾千張 PNG），而係：
- ``ThumbCache.on_demand = True``，``prepare()`` 即時返回、唔寫碟；
- ``frame_path()`` 按需用 ffmpeg ``-ss`` 抽單幀；
- scrub strip 只畫空條 + 播放頭；
- ``FrameSource`` 用 rolling window（``-t 5s``）＋ ``-ss`` 重啟。

量測四組數字：
1. 批量抽取是否真的跳過（cache 檔案數、prepare 耗時）。
2. 單幀抽取延遲（p50 / p95 / max）。
3. GUI：strip 是否只有播放頭、FrameSource 是否 long_video、seek 追上時間。
4. RSS 增幅。

用法：
    .venv-ui/Scripts/python.exe tools/bench_on_demand.py
    .venv-ui/Scripts/python.exe tools/bench_on_demand.py --minutes 31 --width 320 --height 180
    .venv-ui/Scripts/python.exe tools/bench_on_demand.py --video D:/long.mp4 --no-gui
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
for _p in (str(ROOT), str(ROOT / "tools")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

GATES = {
    "prepare_ms": 1000.0,          # 長片 prepare 應該即時（唔抽圖）
    "single_frame_p95_ms": 1500.0,  # 單幀 -ss 抽取
    "seek_ms": 500.0,              # 畫面追上游標
    "rss_growth_mb": 60.0,
}
#: FrameSource 內部 rolling window（同 ui/frames.py DEFAULT_WINDOW_S 一致）
WINDOW_S = 5.0


def _no_window_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def rss_mb() -> float:
    """目前 process 的 working set（MB）；拎唔到就返 0。"""
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            class PMC(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            get_process = ctypes.windll.kernel32.GetCurrentProcess
            get_process.restype = ctypes.c_void_p
            get_process.argtypes = []
            get_info = ctypes.windll.psapi.GetProcessMemoryInfo
            get_info.argtypes = [ctypes.c_void_p, ctypes.POINTER(PMC), wintypes.DWORD]
            get_info.restype = wintypes.BOOL
            pmc = PMC()
            pmc.cb = ctypes.sizeof(PMC)
            ok = get_info(get_process(), ctypes.byref(pmc), pmc.cb)
            return pmc.WorkingSetSize / 1_048_576 if ok else 0.0
        except Exception:  # noqa: BLE001
            return 0.0
    try:
        import resource
        value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return value / 1024 if sys.platform == "linux" else value / 1_048_576
    except Exception:  # noqa: BLE001
        return 0.0


def resolve_tools() -> tuple[str, str]:
    from ui import settings as ui_settings
    env_ffmpeg = os.environ.get("KARAOKE_FFMPEG", "").strip()
    ffmpeg = env_ffmpeg if env_ffmpeg and Path(env_ffmpeg).is_file() \
        else ui_settings.detect_ffmpeg()
    ffprobe = ui_settings.detect_ffprobe()
    if not ffmpeg or not Path(ffmpeg).is_file():
        raise RuntimeError("搵唔到 ffmpeg（設 KARAOKE_FFMPEG 或喺 UI 設定路徑）")
    return ffmpeg, ffprobe


def ensure_long_video(path: Path, seconds: int, width: int, height: int,
                      ffmpeg: str) -> Path:
    """生成 / 重用合成長片：1fps、低解析度、ultrafast，避免等幾分鐘。"""
    if path.is_file():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg, "-y", "-v", "error",
        "-f", "lavfi", "-i",
        f"testsrc2=size={width}x{height}:rate=1:duration={seconds}",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "51",
        "-pix_fmt", "yuv420p", "-an", str(path),
    ]
    start = time.perf_counter()
    proc = subprocess.run(cmd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace",
                          creationflags=_no_window_flags())
    if proc.returncode != 0:
        raise RuntimeError(f"生成長片失敗：{(proc.stderr or '')[-500:]}")
    print(f"  合成 {seconds}s 長片：{time.perf_counter() - start:.1f}s "
          f"（{path.stat().st_size / 1_048_576:.1f} MB）", flush=True)
    return path


def percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, int(len(ordered) * pct) - 1))]


# ---------------------------------------------------------------------------
# Part A：ThumbCache（無 GUI）
# ---------------------------------------------------------------------------

def measure_thumb_cache(video: Path, ffmpeg: str, ffprobe: str) -> dict[str, Any]:
    from ui.thumbs import ThumbCache

    cache = ThumbCache(video, ffmpeg, ffprobe)
    if cache.on_demand and cache.cache_dir.is_dir():
        # 只清 on-demand 單幀（s#####.png），保留批量縮圖；否則會量到 0ms 快取命中
        for stale in cache.cache_dir.glob("s*.png"):
            stale.unlink(missing_ok=True)
    files_before = cache.count_files()
    start = time.perf_counter()
    ok = cache.prepare()
    prepare_ms = (time.perf_counter() - start) * 1000
    files_after = cache.count_files()

    duration_s = cache.duration_ms / 1000
    positions = [0.02, 0.3, 0.5, 0.8, 0.97]
    latencies: list[float] = []
    extracted = 0
    for ratio in positions:
        ms = int(duration_s * ratio * 1000)
        start = time.perf_counter()
        path = cache.frame_path(ms)
        latencies.append((time.perf_counter() - start) * 1000)
        if path is not None and Path(path).is_file():
            extracted += 1

    return {
        "duration_s": round(duration_s, 1),
        "on_demand": cache.on_demand,
        "expected_thumbs": cache.expected,
        "prepare_ok": ok,
        "prepare_ms": round(prepare_ms, 1),
        "cache_files_before": files_before,
        "cache_files_after_prepare": files_after,
        "single_frame_positions_s": [round(duration_s * r, 1) for r in positions],
        "single_frame_ms": [round(v, 1) for v in latencies],
        "single_frame_p50_ms": round(statistics.median(latencies), 1),
        "single_frame_p95_ms": round(percentile(latencies, 0.95), 1),
        "single_frame_max_ms": round(max(latencies), 1),
        "extracted_single": extracted,
        "cache_files_after_single": cache.count_files(),
    }


# ---------------------------------------------------------------------------
# Part B：GUI
# ---------------------------------------------------------------------------

def run_gui(video: Path, duration_ms: int) -> dict[str, Any]:
    from ui.app import App

    fixture = ROOT / "tests" / "fixtures" / "sample_v3.json"
    doc = json.loads(fixture.read_text(encoding="utf-8"))
    doc["source"] = {
        "video": str(video), "video_width": 320, "video_height": 180,
        "source_has_video": True,
    }
    doc["lines"] = []
    timings = ROOT / "_smoke" / "long" / "on_demand_timings.json"
    timings.write_text(json.dumps(doc, ensure_ascii=False, indent=2),
                       encoding="utf-8")

    result: dict[str, Any] = {}
    app = App()
    app.geometry("1280x800")
    app.open_editor_with(timings)
    editor = app.page("editor")
    preview = editor._preview
    state = editor._state

    rss_start = rss_mb()
    frames_seen: list[int] = []
    original_photo = preview._frame_photo

    def wrapped_photo(frame, width):
        frames_seen.append(frame.idx)
        return original_photo(frame, width)

    preview._frame_photo = wrapped_photo

    seek_targets = [int(duration_ms * r) for r in (0.03, 0.5, 0.97)]
    seek_rows: list[dict[str, Any]] = []
    play_gaps: list[float] = []
    play_misses = 0

    def finish() -> None:
        result.update({
            "thumbs_on_demand": bool(preview._thumbs and preview._thumbs.on_demand),
            "strip_photo": None if preview._strip_photo is None
            else [preview._strip_photo.width(), preview._strip_photo.height()],
            "strip_items": len(preview._strip.find_all()),
            "strip_images": len(preview._strip.find_withtag("strip-img")),
            "strip_playheads": len(preview._strip.find_withtag("playhead")),
            "frames_long_video": bool(getattr(preview._frames, "long_video", False)),
            "frames_window_s": getattr(preview._frames, "window_s", None),
            "status": preview._thumb_progress_var.get(),
            "play_distinct_frames": len(set(frames_seen)),
            "play_misses": play_misses,
            "play_gap_p50_ms": round(statistics.median(play_gaps), 1) if play_gaps else 0,
            "play_gap_p95_ms": round(percentile(play_gaps, 0.95), 1) if play_gaps else 0,
            "play_gap_max_ms": round(max(play_gaps), 1) if play_gaps else 0,
            "seek": seek_rows,
            "rss_start_mb": round(rss_start, 1),
            "rss_end_mb": round(rss_mb(), 1),
            "rss_growth_mb": round(max(0.0, rss_mb() - rss_start), 1),
        })
        if preview._thumbs_task is not None:
            preview._thumbs_task.cancelled = True
        preview._stop_frames()
        app.destroy()

    def start_play() -> None:
        nonlocal play_misses
        play_misses = 0
        base = state.cursor_ms
        ticks = [0]

        def tick() -> None:
            nonlocal play_misses
            if ticks[0] >= 100:
                start_seek(0)
                return
            ticks[0] += 1
            state.set_cursor(base + ticks[0] * 30)
            if preview._frames is None or preview._frames.frame_at(state.cursor_ms) is None:
                play_misses += 1
            now = time.perf_counter()
            if ticks[0] > 1:          # 首 tick 嘅 gap 包住啟動成本，唔算播放節奏
                play_gaps.append((now - tick.last) * 1000)
            tick.last = now
            app.after(30, tick)

        tick.last = time.perf_counter()
        app.after(30, tick)

    def start_seek(index: int) -> None:
        if index >= len(seek_targets):
            start_strip_click()
            return
        target = seek_targets[index]
        # 計時要包住 set_cursor（preview 會即刻要 frame，可能觸發 pipe 重啟）
        started = time.perf_counter()
        state.set_cursor(target)
        editor._on_seek(target)

        def poll() -> None:
            frame = None
            if preview._frames is not None:
                frame = preview._frames.frame_at(target)
            elapsed = (time.perf_counter() - started) * 1000
            if frame is not None or elapsed > 5000:
                seek_rows.append({
                    "target_s": round(target / 1000, 1),
                    "catch_up_ms": round(elapsed, 1),
                    "frame_idx": None if frame is None else frame.idx,
                    "restarts": getattr(preview._frames, "restart_count", None),
                })
                app.after(500, lambda: start_seek(index + 1))
                return
            app.after(20, poll)

        poll()

    def start_strip_click() -> None:
        strip = preview._strip
        width = max(strip.winfo_width(), 100)
        before_files = preview._thumbs.count_files() if preview._thumbs else 0
        preview._on_strip_click(SimpleNamespace(x=int(width * 0.5)))
        result["strip_click_cursor_s"] = round(state.cursor_ms / 1000, 1)
        result["strip_click_new_thumbs"] = (
            (preview._thumbs.count_files() - before_files)
            if preview._thumbs else 0)
        app.after(300, finish)

    def wait_ready() -> None:
        if time.perf_counter() > wait_ready.deadline:
            result["error"] = "等待 thumbs/frames 超時"
            finish()
            return
        ready = (preview._thumbs is not None
                 and preview._frames is not None
                 and preview._frames.frame_count > 0)
        if ready:
            start_play()
        else:
            app.after(100, wait_ready)

    wait_ready.deadline = time.perf_counter() + 40
    app.after(100, wait_ready)
    app.mainloop()
    return result


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="A5 長片 on-demand 量測")
    parser.add_argument("--minutes", type=float, default=31.0,
                        help="合成長片分鐘數（預設 31，剛好 >30 分鐘門檻）")
    parser.add_argument("--width", type=int, default=320)
    parser.add_argument("--height", type=int, default=180)
    parser.add_argument("--video", type=Path, help="用既有影片（略過合成）")
    parser.add_argument("--no-gui", action="store_true", help="只量 ThumbCache")
    parser.add_argument("--out", type=Path,
                        default=ROOT / "_smoke" / "bench_on_demand_results.json")
    args = parser.parse_args(argv)

    ffmpeg, ffprobe = resolve_tools()
    seconds = int(args.minutes * 60)
    video = args.video or ROOT / "_smoke" / "long" / f"long_{seconds}s.mp4"
    print(f"ffmpeg={ffmpeg}", flush=True)
    print(f"長片：{video}", flush=True)
    ensure_long_video(video, seconds, args.width, args.height, ffmpeg)

    report: dict[str, Any] = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "video": str(video),
        "video_size_mb": round(video.stat().st_size / 1_048_576, 2),
        "gates": GATES,
    }
    print("量 ThumbCache（on-demand）…", flush=True)
    report["thumb_cache"] = measure_thumb_cache(video, ffmpeg, ffprobe)

    if not args.no_gui:
        print("量 GUI（strip / FrameSource / seek）…", flush=True)
        duration_ms = int(report["thumb_cache"]["duration_s"] * 1000)
        report["gui"] = run_gui(video, duration_ms)

    tc = report["thumb_cache"]
    print()
    print("=== 長片 on-demand 量測 ===")
    print(f"時長                {tc['duration_s']:.0f}s  on_demand={tc['on_demand']}  "
          f"預期縮圖 {tc['expected_thumbs']} 張")
    print(f"批量抽取            prepare {tc['prepare_ms']:.1f} ms  "
          f"（cache {tc['cache_files_before']} → {tc['cache_files_after_prepare']} 張）")
    print(f"單幀抽取 p50/p95    {tc['single_frame_p50_ms']:.0f} / "
          f"{tc['single_frame_p95_ms']:.0f} ms  gate p95<{GATES['single_frame_p95_ms']:.0f}")
    gui = report.get("gui")
    if gui and "error" not in gui:
        print(f"strip               items={gui['strip_items']}  "
              f"images={gui['strip_images']}  playheads={gui['strip_playheads']}  "
              f"photo={gui['strip_photo']}")
        print(f"FrameSource         long_video={gui['frames_long_video']}  "
              f"window={gui['frames_window_s']}s")
        print(f"播放（手動推游標）   {gui['play_distinct_frames']} 幀 / 100 ticks  "
              f"miss={gui['play_misses']}  gap p50/p95/max="
              f"{gui['play_gap_p50_ms']:.1f}/{gui['play_gap_p95_ms']:.1f}/"
              f"{gui['play_gap_max_ms']:.1f}ms")
        for row in gui["seek"]:
            print(f"seek {row['target_s']:>7.1f}s       追上 {row['catch_up_ms']:>7.1f} ms  "
                  f"frame_idx={row['frame_idx']}  restarts={row['restarts']}")
        print(f"strip click         cursor={gui['strip_click_cursor_s']}s  "
              f"新增縮圖={gui['strip_click_new_thumbs']}")
        print(f"RSS                 {gui['rss_start_mb']:.1f} → {gui['rss_end_mb']:.1f} MB  "
              f"（+{gui['rss_growth_mb']:.1f}）")
    elif gui:
        print(f"GUI 失敗：{gui.get('error')}")

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    print(f"\n結果寫入 {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
