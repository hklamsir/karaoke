# -*- coding: utf-8 -*-
"""FrameSource 解碼錯誤的判死與恢復契約。

背景：`_read_loop` 出錯原本只寫 `_error`，`_running` 仍為 True；ring 一空，
`frame_at()` 便在 0.3s 節流後不斷 `restart()` —— 永久壞檔會以 ~3 次/秒永遠
spawn ffmpeg，畫面黑屏但行程照樣開 process，而且永遠不會跌去 2fps 後備路徑。
本檔鎖住：連續錯誤達上限即判死（`running=False`）、成功解出一幀就清零、
pipe handle 在迴圈結束時關閉。
"""

from __future__ import annotations

from pathlib import Path

from ui import frames

W, H = 4, 2
FRAME_BYTES = W * H * 3


class _FakeStdout:
    def __init__(self, chunks) -> None:
        self._chunks = list(chunks)
        self.closed = False

    def read(self, n: int):
        if self.closed or not self._chunks:
            return b""
        chunk = self._chunks.pop(0)
        if isinstance(chunk, Exception):
            raise chunk
        return chunk

    def close(self) -> None:
        self.closed = True


class _FakeProc:
    """poll() 回 0 → `_read_loop` finally 不會 terminate，方便重複呼叫。"""

    def __init__(self, chunks) -> None:
        self.stdout = _FakeStdout(chunks)

    def poll(self) -> int:
        return 0

    def terminate(self) -> None:
        pass

    def kill(self) -> None:
        pass

    def wait(self, timeout=None) -> int:
        return 0


def _source() -> frames.FrameSource:
    return frames.FrameSource(Path("v.mp4"), "ffmpeg",
                              fps=30, width=W, height=H)


def _error_loop(source: frames.FrameSource) -> None:
    source._read_loop(_FakeProc([OSError("pipe broken")]),
                      source._generation, source._stop, 0)


def _ok_loop(source: frames.FrameSource, n: int = 1) -> None:
    chunks: list = [b"\x01" * FRAME_BYTES for _ in range(n)]
    chunks.append(b"")                       # EOF → 正常收工
    source._read_loop(_FakeProc(chunks), source._generation, source._stop, 0)


def test_decode_error_recorded_but_source_still_running() -> None:
    source = _source()
    source._running = True

    _error_loop(source)

    assert source.error and "OSError" in source.error
    assert source._decode_errors == 1
    assert source.running is True, "一次錯誤唔可以即刻判死（要畀 restart 機會）"


def test_consecutive_errors_kill_source() -> None:
    source = _source()
    source._running = True

    for _ in range(frames.MAX_DECODE_ERRORS):
        _error_loop(source)

    assert source._running is False, \
        "永久壞檔要判死，否則以 ~3 次/秒永遠 spawn ffmpeg、永遠不回落縮圖"


def test_successful_frame_resets_error_counter() -> None:
    source = _source()
    source._running = True

    _error_loop(source)
    _error_loop(source)
    _ok_loop(source)                          # 中間成功一次 → 計數歸零

    assert source._decode_errors == 0
    assert source.running is True
    assert source.frame_count == 1 and source._ring[0].idx == 0


def test_stdout_closed_after_loop() -> None:
    proc = _FakeProc([b"\x02" * FRAME_BYTES, b""])
    source = _source()

    source._read_loop(proc, source._generation, source._stop, 0)

    assert proc.stdout.closed, "pipe handle 唔應該留畀 GC"
    assert source.frame_count == 1
