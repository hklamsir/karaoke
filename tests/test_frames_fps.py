# -*- coding: utf-8 -*-
"""FrameSource 跟原片幀率解碼。

固定 `fps=30` 解碼 25fps 的片時，ffmpeg 會**複製幀**補成 30fps：畫面沒錯，
但狀態列的「實時幀」會報 30fps（實際內容 25fps），而且每 5 幀就有 1 幀是重複，
白做一次 PIL 縮放。改為 `fps=None` 時按 ffprobe 探測的原片幀率解碼。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ui import frames


class _Proc:
    def __init__(self, stdout: str = "", returncode: int = 0) -> None:
        self.stdout = stdout
        self.returncode = returncode


@pytest.mark.parametrize(("raw", "want"), [
    ("25/1\n", 25.0),
    ("30/1\n", 30.0),
    ("30000/1001\n", pytest.approx(29.97, abs=0.01)),
    ("24000/1001\n", pytest.approx(23.976, abs=0.01)),
])
def test_probe_frame_rate_parses_rational(monkeypatch, raw: str, want) -> None:
    monkeypatch.setattr(frames.subprocess, "run", lambda *a, **k: _Proc(raw))
    assert frames.probe_frame_rate("ffprobe", Path("v.mp4")) == want


@pytest.mark.parametrize("raw", ["", "\n", "0/0\n", "abc\n", "1000/1\n"])
def test_probe_frame_rate_rejects_junk(monkeypatch, raw: str) -> None:
    monkeypatch.setattr(frames.subprocess, "run", lambda *a, **k: _Proc(raw))
    assert frames.probe_frame_rate("ffprobe", Path("v.mp4")) == 0.0


def test_probe_frame_rate_survives_oserror(monkeypatch) -> None:
    def boom(*a, **k):
        raise OSError("ffprobe missing")

    monkeypatch.setattr(frames.subprocess, "run", boom)
    assert frames.probe_frame_rate("ffprobe", Path("v.mp4")) == 0.0


def test_source_uses_source_frame_rate_when_probed(monkeypatch) -> None:
    monkeypatch.setattr(frames, "probe_frame_rate", lambda probe, video: 25.0)
    source = frames.FrameSource(Path("v.mp4"), "ffmpeg", ffprobe="ffprobe")
    assert source.fps == 25


def test_source_falls_back_to_default_without_ffprobe() -> None:
    source = frames.FrameSource(Path("v.mp4"), "ffmpeg")
    assert source.fps == frames.DEFAULT_FPS


def test_source_falls_back_when_probe_fails(monkeypatch) -> None:
    monkeypatch.setattr(frames, "probe_frame_rate", lambda probe, video: 0.0)
    source = frames.FrameSource(Path("v.mp4"), "ffmpeg", ffprobe="ffprobe")
    assert source.fps == frames.DEFAULT_FPS


def test_source_clamps_absurd_frame_rate(monkeypatch) -> None:
    monkeypatch.setattr(frames, "probe_frame_rate", lambda probe, video: 1000.0)
    source = frames.FrameSource(Path("v.mp4"), "ffmpeg", ffprobe="ffprobe")
    assert source.fps == 60, "超高幀率要封頂，否則 ring 兩秒就爆"
