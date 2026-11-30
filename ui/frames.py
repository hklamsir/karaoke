# -*- coding: utf-8 -*-
"""frames — 連續解碼影片幀到 bounded ring（方案 A / M1，ADR-053）。

設計目標：取代「2fps PNG 寫碟 → 播放時逐張讀入」嘅舊路徑，改成
``ffmpeg -f rawvideo -pix_fmt rgb24 pipe:1`` 連續解碼，worker thread 只負責
讀 bytes，主 thread 先轉 ``ImageTk.PhotoImage``（Tk 執行緒限制）。

⚠️ 唔落碟、唔經 PNG；ring 有上限，內存唔會隨片長增長。
長片（>30 分鐘）用 rolling window + ``-ss`` 重啟，避免由頭解到尾。
"""

from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path

LOGGER = logging.getLogger("karaoke.ui.frames")

LONG_VIDEO_MS = 30 * 60 * 1000
DEFAULT_FPS = 30
DEFAULT_WIDTH = 480
DEFAULT_MAX_FRAMES = 45
DEFAULT_WINDOW_S = 5.0
#: 容許嘅幀偏差；超出就當 seek，重啟 pipe 而唔係攞過期幀。
TOLERANCE_FRAMES = 2
#: seek 重啟最短間隔，避免解碼落後時每個 cursor tick 都重開 pipe（thrash）。
RESTART_MIN_S = 0.3
#: 連續解碼錯誤上限：超過就判死（``running=False``），等 preview 回落 2fps 縮圖。
#: 冇呢個嘅話，永久壞檔會以 RESTART_MIN_S 節流嘅節奏永遠 spawn ffmpeg
#: （~3 次/秒），畫面黑屏但行程照樣開process。
MAX_DECODE_ERRORS = 3


@dataclass(frozen=True)
class Frame:
    """一幀 raw RGB 影像。``idx`` 係以影片 0ms 為基準嘅解碼幀序。"""

    idx: int
    width: int
    height: int
    data: bytes


def probe_frame_rate(ffprobe: str, video: Path) -> float:
    """原片幀率（fps）；讀唔到返 ``0.0``。

    用 ``r_frame_rate``（如 ``30000/1001``）而唔係 ``avg_frame_rate``：
    前者對 CFR 片最準，VFR 片亦會給出最大幀率，取整後仍合理。
    超出 1–240 的值視為垃圾資料（部分容器會填 ``0/0``）。

    Args:
        ffprobe: ffprobe 可執行檔路徑。
        video: 原片路徑。

    Returns:
        幀率；無法判斷時 ``0.0``。
    """
    try:
        proc = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=r_frame_rate",
             "-of", "default=nw=1:nk=1", str(video)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0)
        raw = (proc.stdout or "").strip().splitlines()
        num, _, den = raw[0].partition("/") if raw else ("", "", "")
        den_f = float(den or 1)
        value = float(num) / den_f if den_f else 0.0
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return 0.0
    return value if 1.0 <= value <= 240.0 else 0.0


def probe_output_height(ffmpeg: str, video: Path, width: int) -> int:
    """問 ffmpeg 自己 ``scale=<width>:-2`` 實際出幾高。

    唔好攞 Python ``round`` 估 —— 同 ffmpeg 嘅 ``-2`` 捨入未必一致，差 2px
    就會令 reader 讀唔滿一幀，產生假掉幀。

    Args:
        ffmpeg: ffmpeg 可執行檔路徑。
        video: 原片路徑。
        width: 輸出寬度。

    Returns:
        輸出高度（px）。

    Raises:
        RuntimeError: ffmpeg 失敗或輸出唔係完整幀。
    """
    proc = subprocess.run(
        [ffmpeg, "-y", "-v", "error", "-i", str(video), "-an", "-frames:v", "1",
         "-vf", f"scale={width}:-2", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0)
    data = proc.stdout or b""
    frame_bytes = width * 3
    if not data or len(data) % frame_bytes:
        raise RuntimeError("無法判定 rawvideo 輸出高度")
    return len(data) // frame_bytes


class FrameSource:
    """背景 continuous decode + bounded ring；失敗時 caller 回落 ThumbCache。

    所有 public 方法都係主 thread 用；reader thread 只碰 ``_ring`` 同 ``_error``，
    並用 lock 保護，唔會掂 Tk。

    Args:
        video: 原片路徑。
        ffmpeg: ffmpeg 可執行檔路徑。
        fps: 目標解碼幀率；``None`` 且提供 ``ffprobe`` 時跟原片幀率。
            ⚠️ 固定用 30 解碼 25fps 的片，ffmpeg 會**複製幀**補成 30fps，
            狀態列就會報 30fps（實際內容仍是 25），所以預設改為跟原片。
        width: 輸出寬度（預設 480）。
        max_frames: ring 上限（預設 45，480×270×3 ≈ 17MB）。
        height: 輸出高度；``None`` 時用 ffmpeg 探測。測試可傳入避免外部程序。
        duration_ms: 片長；用嚟判斷長片模式。
        window_s: 長片 rolling window 長度（秒）。
        long_video: 覆寫長片判斷；``None`` = 按 ``duration_ms`` 自動判定。
        ffprobe: ffprobe 路徑；提供時用嚟探測原片幀率（``fps=None`` 時）。
    """

    def __init__(self, video: Path, ffmpeg: str, *,
                 fps: int | None = None,
                 width: int = DEFAULT_WIDTH,
                 max_frames: int = DEFAULT_MAX_FRAMES,
                 height: int | None = None,
                 duration_ms: int = 0,
                 window_s: float = DEFAULT_WINDOW_S,
                 long_video: bool | None = None,
                 ffprobe: str = "") -> None:
        self.video = Path(video)
        self.ffmpeg = ffmpeg
        if fps is None:
            rate = probe_frame_rate(ffprobe, self.video) if ffprobe else 0.0
            fps = max(1, min(60, round(rate))) if rate else DEFAULT_FPS
        self.fps = max(1, int(fps))
        self.width = max(1, int(width))
        self.height = max(2, int(height)) if height is not None else None
        self.max_frames = max(2, int(max_frames))
        self.window_s = max(1.0, float(window_s))
        self.long_video = (duration_ms > LONG_VIDEO_MS
                           if long_video is None else bool(long_video))

        self._ring: deque[Frame] = deque(maxlen=self.max_frames)
        self._lock = threading.Lock()
        self._space = threading.Condition(self._lock)
        self._error = ""
        self._generation = 0
        self._stop = threading.Event()
        self._proc: subprocess.Popen[bytes] | None = None
        self._thread: threading.Thread | None = None
        self._base_idx = 0
        self._last_idx = -1
        self._running = False
        self.restart_count = 0
        self._last_restart_at = 0.0
        #: 連續解碼錯誤數；成功解出一幀就清零（跨 restart 累計）。
        self._decode_errors = 0

    # ------------------------------------------------------------------
    # 生命週期
    # ------------------------------------------------------------------

    @property
    def running(self) -> bool:
        """reader thread 是否仍啟動中。"""
        return self._running

    @property
    def error(self) -> str:
        """最近一次解碼錯誤（空白 = 正常）。"""
        return self._error

    @property
    def frame_count(self) -> int:
        """ring 現有幀數。"""
        return len(self._ring)

    def start(self) -> bool:
        """啟動 pipe + reader thread。

        Returns:
            True = 啟動成功；False = ffmpeg 或探測失敗（caller 要回落舊路徑）。
        """
        if self._running:
            return True
        try:
            if self.height is None:
                self.height = probe_output_height(self.ffmpeg, self.video, self.width)
            self._spawn(0.0)
            return True
        except (OSError, RuntimeError, ValueError) as exc:
            self._error = f"{type(exc).__name__}: {exc}"
            LOGGER.warning("FrameSource 啟動失敗：%s", self._error)
            return False

    def stop(self) -> None:
        """叫停 reader、terminate ffmpeg、清空 ring；可重複呼叫。"""
        self._generation += 1
        self._stop.set()
        proc = self._proc
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2)
        with self._space:
            self._ring.clear()
            self._space.notify_all()
        self._proc = None
        self._thread = None
        self._running = False

    def restart(self, ms: int) -> bool:
        """由指定時間重開 pipe（seek / 長片翻 window 用）。

        Args:
            ms: 新起點（毫秒）。

        Returns:
            True = 成功重啟；False = 失敗（ring 保持清空）。
        """
        self.stop()
        self._error = ""
        try:
            self._spawn(max(0.0, ms / 1000.0))
            self.restart_count += 1
            self._last_restart_at = time.monotonic()
            return True
        except (OSError, RuntimeError, ValueError) as exc:
            self._error = f"{type(exc).__name__}: {exc}"
            LOGGER.warning("FrameSource 重啟失敗：%s", self._error)
            return False

    def _spawn(self, start_s: float) -> None:
        """建立新一代 ffmpeg pipe 同 reader thread。"""
        if self.height is None:
            raise RuntimeError("輸出高度未設定")
        cmd: list[str] = [self.ffmpeg, "-y", "-nostdin", "-v", "error"]
        if start_s > 0:
            cmd += ["-ss", f"{start_s:.3f}"]
        cmd += ["-i", str(self.video), "-an",
                "-vf", f"fps={self.fps},scale={self.width}:-2"]
        if self.long_video:
            cmd += ["-t", f"{self.window_s:.3f}"]
        cmd += ["-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"]

        self._generation += 1
        gen = self._generation
        self._stop = threading.Event()
        stop_event = self._stop
        proc = subprocess.Popen(
            cmd,             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0)
        self._proc = proc
        self._base_idx = int(start_s * self.fps)
        self._last_idx = self._base_idx - 1
        self._running = True
        thread = threading.Thread(target=self._read_loop,
                                  args=(proc, gen, stop_event, self._base_idx),
                                  name="frame-reader", daemon=True)
        self._thread = thread
        thread.start()

    def _read_loop(self, proc: subprocess.Popen[bytes], gen: int,
                   stop_event: threading.Event, base_idx: int) -> None:
        """worker thread：精確讀滿每幀 → 寫入 ring；唔掂 Tk。"""
        frame_bytes = self.width * self.height * 3
        local = 0
        try:
            stdout = proc.stdout
            if stdout is None:
                raise RuntimeError("ffmpeg stdout 不可用")
            while not stop_event.is_set() and gen == self._generation:
                # backpressure：解碼比播放快幾十倍，唔等嘅話 target 幀會被擠出 ring，
                # 造成「永遠 seek 重啟」嘅 live lock。
                with self._space:
                    while (len(self._ring) >= self.max_frames
                           and not stop_event.is_set()
                           and gen == self._generation):
                        self._space.wait(timeout=0.2)
                buf = bytearray(frame_bytes)
                off = 0
                while off < frame_bytes:
                    chunk = stdout.read(frame_bytes - off)
                    if not chunk:
                        break
                    buf[off:off + len(chunk)] = chunk
                    off += len(chunk)
                if off != frame_bytes:
                    break
                with self._lock:
                    if stop_event.is_set() or gen != self._generation:
                        break
                    idx = base_idx + local
                    self._ring.append(Frame(idx, self.width, self.height, bytes(buf)))
                    self._last_idx = idx
                    local += 1
                    self._decode_errors = 0      # 有真幀 → 之前嘅錯誤算暫時性
        except (OSError, ValueError, RuntimeError) as exc:
            with self._lock:
                self._error = f"{type(exc).__name__}: {exc}"
                self._decode_errors += 1
                if self._decode_errors >= MAX_DECODE_ERRORS:
                    # 永久壞檔（spawn 成功但立刻又錯）：判死，等 preview 回落
                    # 2fps 縮圖，唔好以 ~3 次/秒永遠 spawn ffmpeg。
                    self._running = False
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
            if proc.stdout is not None:
                try:
                    proc.stdout.close()          # pipe handle 唔好等 GC
                except OSError:
                    pass

    # ------------------------------------------------------------------
    # 取幀
    # ------------------------------------------------------------------

    def frame_at(self, ms: int) -> Frame | None:
        """攞最接近且唔遲過 ``ms`` 嘅幀；落後太多就重啟 pipe 追上。

        Args:
            ms: 播放位置（毫秒）。

        Returns:
            對應嘅 :class:`Frame`；未有幀／需要 seek 時返 ``None``。
        """
        target = int(max(0, ms) / 1000 * self.fps)

        # 長片：去到 window 尾就提前翻頁（A4 會做更完整嘅拖曳合併）。
        if self.long_video and self._last_idx >= 0:
            window_end = self._base_idx + int(self.window_s * self.fps)
            if (target >= window_end - self.fps
                    and time.monotonic() - self._last_restart_at >= RESTART_MIN_S):
                self.restart(ms)
                return None

        restart_ms: int | None = None
        with self._lock:
            while self._ring and self._ring[0].idx < target - TOLERANCE_FRAMES:
                self._ring.popleft()
            self._space.notify_all()   # 騰咗位，reader 可以繼續解下一幀
            if self._ring:
                if target < self._ring[0].idx - TOLERANCE_FRAMES:
                    restart_ms = ms
                else:
                    candidate: Frame | None = None
                    for frame in reversed(self._ring):
                        if frame.idx <= target:
                            candidate = frame
                            break
                    if candidate is not None and target - candidate.idx <= TOLERANCE_FRAMES:
                        return candidate
                    if candidate is None:
                        # target 落喺成個 ring 之前 / 之後都唔會再有幀，要重開 pipe。
                        restart_ms = ms
            elif self._last_idx >= 0 and abs(target - self._last_idx) > TOLERANCE_FRAMES:
                # 空白 ring 而 target 唔係最新幀：向前向後都要重開 pipe。
                restart_ms = ms

        if restart_ms is not None:
            if time.monotonic() - self._last_restart_at >= RESTART_MIN_S:
                self.restart(restart_ms)
            # 否則只係等新 pipe 出幀，唔好再重啟（避免 thrash）。
        return None
