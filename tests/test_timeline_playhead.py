# -*- coding: utf-8 -*-
"""播放頭快路徑唔可以 invalidate 成個 284-item timeline canvas。

可見視窗實測：全高線由 y=0 到 y=h 每次 coords() 會令主 Canvas 全量重畫，
間接把 30fps 預覽拖到 5fps。呢度鎖住移動範圍只係刻度區。
"""

from __future__ import annotations

from types import SimpleNamespace

from ui.widgets.timeline import (OVERVIEW_H, RULER_H, TimelineCanvas,
                                 playhead_line_height)


class _Stub:
    def __init__(self) -> None:
        self._state = SimpleNamespace(cursor_ms=1000, view_start_ms=0,
                                      px_per_ms=0.2)
        self.calls: list[tuple] = []
        self.redraws = 0

    def winfo_width(self) -> int:
        return 800

    def winfo_height(self) -> int:
        return 500

    def find_withtag(self, tag: str) -> tuple[int, ...]:
        return (1,) if tag == "playhead_head" else ()

    def coords(self, *args) -> None:
        self.calls.append(args)

    def _request_redraw(self) -> None:
        self.redraws += 1


def test_move_playhead_only_touches_ruler_region() -> None:
    stub = _Stub()
    TimelineCanvas._move_playhead(stub)

    line_calls = [c for c in stub.calls if c[0] == "playhead_line"]
    assert len(line_calls) == 1
    _tag, x0, y0, x1, y1 = line_calls[0]
    assert (x0, y0, x1) == (200.0, 0, 200.0)
    assert y1 == RULER_H + 2
    assert y1 < 60, "播放頭線唔好再Cross成個 timeline 高度"
    assert stub.redraws == 0


def test_full_height_when_stopped_short_when_playing() -> None:
    """停播回復全高線；一播放就縮回刻度區（避免 5fps 瓶頸）。"""
    stopped = playhead_line_height(False, 500)
    playing = playhead_line_height(True, 500)

    assert stopped == 500 - OVERVIEW_H
    assert stopped > 60
    assert playing == RULER_H + 2
    assert playing < 60


def test_follow_while_playing_does_not_touch_block_items() -> None:
    """播放期間換行唔好郁字塊 item（Tk deferred repaint ~320ms）。"""
    config_calls: list[tuple] = []

    class FollowStub(_Stub):
        def itemconfigure(self, *_args, **_kwargs) -> None:
            config_calls.append(_args)

    stub = FollowStub()
    stub._state.playing = True
    stub._rects = [(0, 0, 0, 0, 0, 10, 10, "字")]
    stub._rect_items = [7]
    stub._shown_current_line = 0
    stub._state.current_line_i = 1
    stub._state.lines = [
        {"words": [{"chars": [{"text": "甲"}]}]},
        {"words": [{"chars": [{"text": "乙"}]}]},
    ]
    TimelineCanvas._on_state_change(stub, "follow")

    assert config_calls == [], "播放中 follow 唔可以 itemconfigure 字塊"
