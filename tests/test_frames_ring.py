# -*- coding: utf-8 -*-
"""方案 A / M1：FrameSource 的 ring、幀序映射同取消語義。

測試原則（tests/conftest.py §）：唔依賴 ffmpeg／Tk／網絡 —— subprocess.Popen
全部換成 fake，只驗 ``ui.frames`` 自己嘅邏輯。
"""

from __future__ import annotations

import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from ui.frames import Frame, FrameSource, probe_output_height

W = 2
H = 2
FRAME_BYTES = W * H * 3


def _payload(idx: int) -> bytes:
    """每幀 12 bytes，內容 = idx，方便判斷有冇攞錯幀。"""
    return bytes([idx % 256]) * FRAME_BYTES


class _FakeStdout:
    def __init__(self, count: int, *, gate: threading.Event | None = None) -> None:
        self._data = b"".join(_payload(i) for i in range(count))
        self._off = 0
        self._gate = gate

    def read(self, n: int) -> bytes:
        if self._gate is not None:
            self._gate.wait(timeout=2)
            return b""
        chunk = self._data[self._off:self._off + n]
        self._off += len(chunk)
        return chunk

    def close(self) -> None:
        """對齊真實 ``proc.stdout`` 介面（`_read_loop` finally 會呼叫）。"""
        self.closed = True


class _FakeProc:
    def __init__(self, count: int, *, gate: threading.Event | None = None) -> None:
        self.stdout = _FakeStdout(count, gate=gate)
        self.terminated = False
        self.killed = False

    def poll(self) -> None:
        return None

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True

    def wait(self, timeout: float | None = None) -> int:
        return 0


def _install_fake(monkeypatch, cmds: list[list[str]], *, count: int = 20,
                  gate: threading.Event | None = None) -> list[_FakeProc]:
    procs: list[_FakeProc] = []

    def fake_popen(cmd: list[str], **_kwargs: Any) -> _FakeProc:
        cmds.append(list(cmd))
        proc = _FakeProc(count, gate=gate)
        procs.append(proc)
        return proc

    monkeypatch.setattr("ui.frames.subprocess.Popen", fake_popen)
    return procs


def _wait_for(source: FrameSource, predicate, timeout: float = 2.0) -> bool:
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return False


def _source(**kwargs: Any) -> FrameSource:
    return FrameSource(Path("song.mp4"), "ffmpeg", fps=1,
                       width=W, height=H, **kwargs)


# ----------------------------------------------------------------------
# 幀序映射 / ring 淘汰
# ----------------------------------------------------------------------


def test_frame_at_returns_nearest_past_frame_and_drops_old() -> None:
    """target=6 → 攞 idx 6；idx<4 要被淘汰（ring max=8）。"""
    source = _source(max_frames=8)
    for i in range(10):
        source._ring.append(Frame(i, W, H, _payload(i)))
    source._last_idx = 9

    frame = source.frame_at(6500)

    assert frame is not None and frame.idx == 6
    assert frame.data == _payload(6)
    assert [f.idx for f in source._ring] == [4, 5, 6, 7, 8, 9]


def test_frame_at_before_ring_triggers_seek_restart(monkeypatch) -> None:
    """target 落喺 ring 之前 → 要重開 pipe，唔好無限返 None。"""
    cmds: list[list[str]] = []
    procs = _install_fake(monkeypatch, cmds, count=20)
    source = _source(max_frames=5)
    for i in range(10, 20):
        source._ring.append(Frame(i, W, H, _payload(i)))
    source._last_idx = 19
    source._running = True

    assert source.frame_at(1000) is None
    assert source.restart_count == 1
    assert "-ss" in cmds[-1] and cmds[-1][cmds[-1].index("-ss") + 1] == "1.000"
    assert _wait_for(source, lambda: source.frame_count > 0)
    # fake 由 base_idx=1 開始發帧；backpressure 令 reader 只讀到 idx 5。
    frame = source.frame_at(5000)
    assert frame is not None and frame.idx == 5
    assert source._base_idx == 1
    assert len(procs) == 1        # 沒有 start()，只有 restart 開咗一條 pipe


def test_reader_backpressure_waits_for_consumer(monkeypatch) -> None:
    """ring 滿咗 reader 要停；消費咗舊幀先繼續，唔好搶走 target 幀。"""
    cmds: list[list[str]] = []
    _install_fake(monkeypatch, cmds, count=20)
    source = _source(max_frames=5)

    assert source.start() is True
    assert _wait_for(source, lambda: source.frame_count == 5 and source._last_idx == 4)
    assert [f.idx for f in source._ring] == [0, 1, 2, 3, 4]
    assert source._ring[0].data == _payload(0)

    frame = source.frame_at(4500)         # target=4 → 淘汰 0,1，騰出兩個位
    assert frame is not None and frame.idx == 4
    assert _wait_for(source, lambda: source._last_idx > 4)
    assert source.frame_count <= 5
    source.stop()


def test_stop_invalidates_reader_generation(monkeypatch) -> None:
    """stop 之後放假 proc 先出 data，唔可以再寫入 ring（UI-S1 教訓）。"""
    gate = threading.Event()
    cmds: list[list[str]] = []
    procs = _install_fake(monkeypatch, cmds, count=20, gate=gate)
    source = _source(max_frames=5)

    assert source.start() is True
    source.stop()
    gate.set()                       # reader 呢時先讀完 b""
    time.sleep(0.05)

    assert source.frame_count == 0
    assert source._last_idx == -1
    assert procs[0].terminated is True


def test_long_video_window_uses_t_and_ss(monkeypatch) -> None:
    """長片要帶 ``-t``，去到 window 尾要帶 ``-ss`` 重開。"""
    cmds: list[list[str]] = []
    _install_fake(monkeypatch, cmds, count=5)
    source = FrameSource(Path("long.mp4"), "ffmpeg", fps=1,
                         width=W, height=H, long_video=True, window_s=2.0)

    assert source.start() is True
    assert "-t" in cmds[0] and cmds[0][cmds[0].index("-t") + 1] == "2.000"
    assert source.frame_at(3000) is None
    assert source.restart_count == 1
    assert "-ss" in cmds[-1] and cmds[-1][cmds[-1].index("-ss") + 1] == "3.000"
    source.stop()


def test_probe_output_height_reads_actual_frame(monkeypatch) -> None:
    """高度由 ffmpeg 輸出 byte 數反推，唔好信 Python round。"""
    def fake_run(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess([], 0, stdout=_payload(3))

    monkeypatch.setattr("ui.frames.subprocess.run", fake_run)
    assert probe_output_height("ffmpeg", Path("a.mp4"), W) == H
