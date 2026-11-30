# -*- coding: utf-8 -*-
"""播放游標輪詢的 deadline 排程（`next_poll`）。

背景：`self.after(30, ...)` 是「30ms **之後**」才排，callback 自己用掉的時間
（實測 ~16ms：PIL 縮放 + Tk 重畫）不會被扣回，實際間隔變成 ~40ms；30fps 的
影片因此只出 24–26fps。改為固定節奏：記住本次 tick 的預定起始時間，下一次
排在 `起始 + interval`，於是 callback 越快、等待越長，平均間隔恆定。

本檔只測純函數，不需要 Tk。
"""

from __future__ import annotations

from ui.pages.editor import POLL_INTERVAL_MS, next_poll

INTERVAL = POLL_INTERVAL_MS / 1000.0     # 0.02s


def test_first_tick_waits_full_interval() -> None:
    """``due=0``（首次／被重設）→ 由現在起算，等足一個間隔。"""
    delay, due = next_poll(100.0, 0.0)

    assert delay == POLL_INTERVAL_MS
    assert due == 100.0 + INTERVAL


def test_steady_tick_deducts_callback_cost() -> None:
    """callback 花了 16ms → 只需再等 4ms，總間隔仍然是 20ms。"""
    delay, due = next_poll(100.016, 100.0)

    assert delay == 4, "冇扣返 callback 成本 = 舊 after(30) 的問題"
    assert due == 100.0 + INTERVAL


def test_slow_tick_restarts_instead_of_catching_up() -> None:
    """工作超過間隔（落後）→ 由現在重新起算，唔追債、唔忙等。"""
    delay, due = next_poll(100.030, 100.0)

    assert delay == POLL_INTERVAL_MS
    assert due == 100.030 + INTERVAL


def test_stale_deadline_after_pause_is_reset() -> None:
    """停播很久後重播，舊 deadline 已經過時 → 唔可以排 0ms 或負數。"""
    delay, due = next_poll(500.0, 100.0)

    assert delay == POLL_INTERVAL_MS
    assert due == 500.0 + INTERVAL


def test_delay_is_never_zero_or_negative() -> None:
    """任何輸入都不能產生 0／負延遲（0ms 會在 Tk 事件迴圈造成忙等）。"""
    for now, due in [(100.0, 0.0), (100.0, 100.0), (100.0, 99.999),
                     (100.0, 100.02), (100.0, 100.001)]:
        delay, _ = next_poll(now, due)
        assert delay >= 1, (now, due, delay)
