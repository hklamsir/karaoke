# -*- coding: utf-8 -*-
"""bench_preview — M0 預覽效能基線量測（方案 A 用）。

只讀取現有模組，唔修改任何 app 程式碼／設定／快取：
  - 基線：``ui.thumbs.ThumbCache`` 原始 2fps PNG 抽取路徑
  - 候選：ffmpeg rawvideo rgb24 pipe（模擬 A1 FrameSource，未寫入 app）
  - 可選 UI：``ui.widgets.overlay.draw_overlay`` 全量重畫成本

六項指標（對應 ``_probe/方案A_預覽realtime改造清單.md``）：
  首幀延遲／解碼吞吐（realtime 倍率）／UI 重畫 p95／節奏掉幀／seek 延遲／RSS 增幅

用法（建議用 .venv-ui）：
  .venv-ui/Scripts/python.exe tools/bench_preview.py
  .venv-ui/Scripts/python.exe tools/bench_preview.py --video <mp4> --duration 5 --ui
  .venv-ui/Scripts/python.exe tools/bench_preview.py --probe-only

輸出：人類可讀表格 + JSON（預設 ``_smoke/bench_preview_results.json``）。
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

#: 方案 A 的 gate（M0 只記錄，唔強制 fail）
GATES = {
    "first_frame_ms": 1000.0,
    "decode_fps": 24.0,
    "ui_redraw_p95_ms": 30.0,
    "drop_rate_pct": 5.0,
    "seek_ms": 500.0,
    "rss_growth_mb": 60.0,
}


# ----------------------------------------------------------------------
# 工具
# ----------------------------------------------------------------------

def _no_window_flags() -> int:
    if os.name == "nt":
        return getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return 0


def rss_mb() -> float:
    """目前 process 的 working set（MB）；拎唔到就返 0。"""
    if os.name == "nt":
        try:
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


def git_info() -> dict[str, str]:
    out: dict[str, str] = {}
    for key, args in (("branch", ["rev-parse", "--abbrev-ref", "HEAD"]),
                      ("commit", ["rev-parse", "--short", "HEAD"])):
        try:
            proc = subprocess.run(["git", *args], cwd=ROOT, capture_output=True,
                                  text=True, creationflags=_no_window_flags())
            out[key] = proc.stdout.strip() if proc.returncode == 0 else ""
        except OSError:
            out[key] = ""
    return out


def resolve_tools() -> tuple[str, str]:
    from ui import settings as ui_settings
    env_ffmpeg = os.environ.get("KARAOKE_FFMPEG", "").strip()
    ffmpeg = env_ffmpeg if env_ffmpeg and Path(env_ffmpeg).is_file() else ui_settings.detect_ffmpeg()
    ffprobe = ui_settings.detect_ffprobe()
    if not ffmpeg or not Path(ffmpeg).is_file():
        raise RuntimeError("搵唔到 ffmpeg（設 KARAOKE_FFMPEG 或喺 UI 設定路徑）")
    return ffmpeg, ffprobe


def video_size(ffprobe: str, video: Path) -> tuple[int, int]:
    if not ffprobe:
        return 640, 360
    proc = subprocess.run(
        [ffprobe, "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height", "-of", "csv=p=0", str(video)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        creationflags=_no_window_flags())
    for line in (proc.stdout or "").splitlines():
        parts = line.strip().split(",")
        if len(parts) >= 2:
            try:
                return int(parts[0]), int(parts[1])
            except ValueError:
                continue
    return 640, 360


def output_height(ffmpeg: str, video: Path, width: int) -> int:
    """問 ffmpeg 自己 ``scale=<width>:-2`` 實際出幾高，唔好估。

    Python ``round`` 同 ffmpeg 對 ``-2`` 嘅捨入未必一致；差 2px 會令 reader
    讀唔滿一幀，量到假掉幀。用一幀 rawvideo 嘅 byte 數反推最穩陣。
    """
    proc = subprocess.run(
        [ffmpeg, "-y", "-v", "error", "-i", str(video), "-an", "-frames:v", "1",
         "-vf", f"scale={width}:-2", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        creationflags=_no_window_flags())
    data = proc.stdout or b""
    frame_bytes = width * 3
    if not data or len(data) % frame_bytes:
        raise RuntimeError("無法判定 rawvideo 輸出高度")
    return len(data) // frame_bytes


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    pos = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * pct))))
    return ordered[pos]


def ensure_video(args: argparse.Namespace, workdir: Path) -> tuple[Path, bool]:
    if args.video:
        video = Path(args.video).expanduser().resolve()
        if not video.is_file():
            raise RuntimeError(f"找不到影片：{video}")
        return video, False
    from tests.fixtures.media import make_video
    video = make_video(workdir / "bench.mp4", seconds=args.seconds, size="640x360")
    return video, True


# ----------------------------------------------------------------------
# M0 量測
# ----------------------------------------------------------------------

def measure_baseline(video: Path, ffmpeg: str, ffprobe: str,
                     workdir: Path) -> dict[str, Any]:
    """現行 ThumbCache 2fps 路徑：首張 PNG 時間、整批時間、碟用量。"""
    from ui import thumbs as thumbs_mod

    cache_root = workdir / "thumb_cache"
    original = thumbs_mod.settings.thumbs_cache_dir
    thumbs_mod.settings.thumbs_cache_dir = lambda: cache_root  # 只喺本 process 生效
    try:
        first: list[float] = []
        stop = threading.Event()

        def watcher() -> None:
            start = time.perf_counter()
            while not stop.is_set():
                if any(cache_root.glob("**/*.png")):
                    first.append((time.perf_counter() - start) * 1000)
                    return
                time.sleep(0.01)

        thread = threading.Thread(target=watcher, daemon=True)
        thread.start()
        rss0 = rss_mb()
        t0 = time.perf_counter()
        cache = thumbs_mod.ThumbCache(video, ffmpeg, ffprobe)
        probe_ms = (time.perf_counter() - t0) * 1000
        t1 = time.perf_counter()
        ok = cache.prepare()
        total_ms = (time.perf_counter() - t1) * 1000
        stop.set()
        thread.join(timeout=0.2)
        files = list(cache_root.glob("**/*.png")) if cache_root.is_dir() else []
        return {
            "ok": bool(ok),
            "probe_ms": round(probe_ms, 1),
            "first_frame_ms": round(first[0], 1) if first else -1,
            "total_ms": round(total_ms, 1),
            "frames": len(files),
            "expected": cache.expected,
            "disk_mb": round(sum(f.stat().st_size for f in files) / 1_048_576, 2),
            "rss_growth_mb": round(max(0.0, rss_mb() - rss0), 2),
            # 抽取吞吐唔係播放幀率；現行播放換幀率係 ThumbCache.FPS 嘅設計值。
            "extraction_fps": round(len(files) / (total_ms / 1000), 2) if total_ms else 0.0,
            "playback_fps": thumbs_mod.FPS,
        }
    finally:
        thumbs_mod.settings.thumbs_cache_dir = original


def rawpipe_with_size(video: Path, ffmpeg: str, width: int, height: int,
                      fps: int, sample_seconds: float) -> dict[str, Any]:
    """候選 A1：rawvideo rgb24 pipe，量首幀／實際幀率／幀間抖動。

    frame_bytes 由 ffprobe 量到嘅原片比例計好傳入，reader 先可以精確讀滿每幀。
    """
    frame_bytes = width * height * 3
    cmd = [ffmpeg, "-y", "-nostdin", "-v", "error", "-i", str(video), "-an",
           "-vf", f"fps={fps},scale={width}:-2", "-f", "rawvideo",
           "-pix_fmt", "rgb24", "pipe:1"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            creationflags=_no_window_flags())
    t_start = time.perf_counter()
    rss0 = rss_mb()
    stamps: list[float] = []
    total_bytes = 0
    first_ms = -1.0
    try:
        if proc.stdout is None:
            raise RuntimeError("ffmpeg stdout 不可用")
        while (time.perf_counter() - t_start) < sample_seconds:
            buf = bytearray()
            while len(buf) < frame_bytes:
                chunk = proc.stdout.read(frame_bytes - len(buf))
                if not chunk:
                    break
                buf.extend(chunk)
            if len(buf) != frame_bytes:
                break
            now = time.perf_counter()
            if first_ms < 0:
                first_ms = (now - t_start) * 1000
            stamps.append(now)
            total_bytes += frame_bytes
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()

    wall_end = stamps[-1] if stamps else time.perf_counter()
    elapsed = wall_end - t_start
    gaps = [(b - a) * 1000 for a, b in zip(stamps, stamps[1:])]
    median = statistics.median(gaps) if gaps else 0.0
    # 掉幀定義：以 1/fps 節奏計，遲過一個 frame budget 先算掉（唔好靠抖動比例）。
    frame_budget = 1.0 / fps
    late = 0
    if stamps:
        for i, stamp in enumerate(stamps[1:], start=1):
            if (stamp - stamps[0]) - i * frame_budget > frame_budget:
                late += 1
    decode_fps = len(stamps) / elapsed if elapsed else 0.0
    return {
        "width": width,
        "height": height,
        "first_frame_ms": round(first_ms, 1),
        "frames": len(stamps),
        "elapsed_s": round(elapsed, 2),
        "decode_fps": round(decode_fps, 2),
        "realtime_x": round(decode_fps / fps, 2),
        "gap_p50_ms": round(median, 2),
        "gap_p95_ms": round(percentile(gaps, 0.95), 2),
        "drop_rate_pct": round(100.0 * late / max(1, len(stamps) - 1), 2),
        "mb_per_s": round(total_bytes / max(elapsed, 0.001) / 1_048_576, 2),
        "rss_growth_mb": round(max(0.0, rss_mb() - rss0), 2),
        "note": "decode_fps 係解碼吞吐；realtime_x>=1 先代表有條件做 30fps playback",
    }


def measure_seek(video: Path, ffmpeg: str, count: int = 5,
                 duration_ms: int = 0) -> dict[str, Any]:
    """ffmpeg 精確單幀 seek 延遲（模擬 A4 拖曳重啟成本）。

    時間點按片長比例分佈，唔好寫死 1s／2s —— 短片會 seek 到片外，量到空輸出。
    """
    stamps: list[float] = []
    sizes: list[int] = []
    positions: list[float] = []
    duration_s = duration_ms / 1000 if duration_ms > 0 else 10.0
    for i in range(count):
        ts = max(0.1, duration_s * (i + 1) / (count + 1))
        positions.append(round(ts, 3))
        t0 = time.perf_counter()
        proc = subprocess.run(
            [ffmpeg, "-y", "-v", "error", "-ss", f"{ts:.3f}", "-i", str(video),
             "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "pipe:1"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=_no_window_flags())
        stamps.append((time.perf_counter() - t0) * 1000)
        sizes.append(len(proc.stdout or b""))
    return {
        "samples": count,
        "positions_s": positions,
        "seek_p50_ms": round(statistics.median(stamps), 1),
        "seek_p95_ms": round(percentile(stamps, 0.95), 1),
        "decoded_bytes": sum(sizes),
    }


def measure_ui(video: Path, cursor_ms: int = 1500) -> dict[str, Any]:
    """Tk Canvas 全量重畫成本（可選）；只開一個 root，用完即毀。"""
    import tkinter as tk
    from ui.widgets.overlay import draw_overlay

    doc_path = video.with_name(video.stem + "_timings.json")
    lines: list[dict[str, Any]] = []
    if doc_path.is_file():
        try:
            doc = json.loads(doc_path.read_text(encoding="utf-8"))
            lines = list(doc.get("lines") or [])
        except (OSError, json.JSONDecodeError):
            lines = []
    if not lines:
        lines = [
            {"start_ms": 1200 + i * 2000, "end_ms": 3000 + i * 2000,
             "words": [{"chars": [{"text": ch, "begin_ms": 1200 + i * 2000 + j * 100}
                                   for j, ch in enumerate("卡拉OK測試字幕")]}]}
            for i in range(8)
        ]
    style = {"play_res_x": 640, "play_res_y": 360, "font_size": 48,
             "dual_line": False, "countdown_dots": True}

    root = tk.Tk()
    root.withdraw()
    canvas = tk.Canvas(root, width=640, height=360)
    full: list[float] = []
    counts: list[int] = []
    intervals: list[float] = []
    prev = 0.0
    try:
        for i in range(40):
            tick = time.perf_counter()
            if prev:
                intervals.append((tick - prev) * 1000)
            prev = tick
            canvas.delete("all")
            draw_overlay(canvas, 0, 0, 640, 360, lines, style, cursor_ms + i * 30)
            root.update_idletasks()
            full.append((time.perf_counter() - tick) * 1000)
            counts.append(len(canvas.find_all()))
    finally:
        root.destroy()
    return {
        "lines": len(lines),
        "full_redraw_p50_ms": round(statistics.median(full), 2),
        "full_redraw_p95_ms": round(percentile(full, 0.95), 2),
        "canvas_items": round(statistics.median(counts)) if counts else 0,
        "tick_interval_p95_ms": round(percentile(intervals, 0.95), 2),
        "note": "idle scheduler + update_idletasks；唔代表播放中實際 jitter",
    }


# ----------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="M0 預覽效能基線量測（唔改 app 程式碼）")
    p.add_argument("--video", help="指定影片；缺省即場生成 10s testsrc2")
    p.add_argument("--seconds", type=int, default=10, help="合成片長度（秒）")
    p.add_argument("--duration", type=float, default=4.0, help="raw pipe 採樣秒數")
    p.add_argument("--fps", type=int, default=30, help="候選解碼幀率")
    p.add_argument("--width", type=int, default=480, help="候選縮圖寬度")
    p.add_argument("--seek-count", type=int, default=5)
    p.add_argument("--ui", action="store_true", help="加量 Tk Canvas 重畫成本")
    p.add_argument("--probe-only", action="store_true", help="只量工具/環境，唔跑量測")
    p.add_argument("--out", help="JSON 輸出路徑")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        ffmpeg, ffprobe = resolve_tools()
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    report: dict[str, Any] = {
        "when": time.strftime("%Y-%m-%d %H:%M:%S"),
        "python": sys.version.split()[0],
        "ffmpeg": ffmpeg,
        "ffprobe": ffprobe,
        "git": git_info(),
        "args": vars(args),
    }
    print(f"ffmpeg: {ffmpeg}")
    if args.probe_only:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    with tempfile.TemporaryDirectory(prefix="bench_preview_") as tmp:
        workdir = Path(tmp)
        try:
            video, generated = ensure_video(args, workdir)
        except RuntimeError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        report["video"] = str(video)
        report["generated"] = generated
        report["source_size"] = video_size(ffprobe, video)
        print(f"影片: {video} ({report['source_size'][0]}x{report['source_size'][1]})")

        report["baseline_2fps"] = measure_baseline(video, ffmpeg, ffprobe, workdir)
        print("  基線 2fps 量完")

        from ui.thumbs import probe_duration_ms
        duration_ms = probe_duration_ms(ffprobe, video) if ffprobe else 0
        try:
            height = output_height(ffmpeg, video, args.width)
        except RuntimeError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        report["rawpipe_height"] = height
        report["duration_ms"] = duration_ms
        report["rawpipe_candidate"] = rawpipe_with_size(
            video, ffmpeg, args.width, height, args.fps, args.duration)
        print("  raw pipe 候選量完")

        report["seek"] = measure_seek(video, ffmpeg, args.seek_count, duration_ms)
        print("  seek 量完")

        if args.ui:
            try:
                report["ui"] = measure_ui(video)
                print("  UI 量完")
            except Exception as exc:  # noqa: BLE001
                report["ui"] = {"error": f"{type(exc).__name__}: {exc}"}

    out = Path(args.out).expanduser() if args.out else ROOT / "_smoke" / "bench_preview_results.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n=== M0 基線摘要 ===")
    base = report["baseline_2fps"]
    cand = report["rawpipe_candidate"]
    print(f"首幀延遲   基線 {base['first_frame_ms']:>8.1f} ms   候選 {cand['first_frame_ms']:>8.1f} ms   gate <{GATES['first_frame_ms']:.0f}")
    print(f"播放幀率   基線 {base['playback_fps']:>8.2f} fps（設計值）"
          f"  抽取吞吐 {base['extraction_fps']:>8.2f} fps")
    print(f"解碼吞吐   候選 {cand['decode_fps']:>8.2f} fps = {cand['realtime_x']:.1f}x realtime"
          f"（gate >={GATES['decode_fps']:.0f} fps）")
    print(f"節奏掉幀   候選 {cand['drop_rate_pct']:>8.2f} %    gate <{GATES['drop_rate_pct']:.0f}")
    print(f"seek p50   候選 {report['seek']['seek_p50_ms']:>8.1f} ms   gate <{GATES['seek_ms']:.0f}")
    print(f"RSS 增幅   基線 {base['rss_growth_mb']:>8.2f} MB  候選 {cand['rss_growth_mb']:>8.2f} MB")
    if "ui" in report and "error" not in report["ui"]:
        ui = report["ui"]
        print(f"UI 全量重畫 p95 {ui['full_redraw_p95_ms']:.2f} ms / {ui['canvas_items']} items"
              f"（重畫 gate <{GATES['ui_redraw_p95_ms']:.0f}；播放中 heartbeat 未量）")
    elif "ui" in report:
        print(f"UI: {report['ui']['error']}")
    print(f"JSON: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
