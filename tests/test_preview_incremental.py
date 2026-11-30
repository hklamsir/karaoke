# -*- coding: utf-8 -*-
"""方案 A / M2：retained canvas 快路徑契約。

鎖住三件事：
1. ``draw_overlay`` 所有 item 有 OVERLAY_TAG，逐字本體另有 FILL_TAG + begin tag。
2. ``update_overlay_colors`` 只改 fill，唔重建 item。
3. ``_put_image`` 重用同一個 image item。
"""

from __future__ import annotations

from typing import Any

from ui.widgets import overlay as ov
from ui.widgets.preview import PreviewPane

LINES: list[dict[str, Any]] = [
    {"start_ms": 0, "end_ms": 5000,
     "words": [{"chars": [{"text": ch, "begin_ms": i * 300}
                          for i, ch in enumerate("卡拉OK")]}]},
]
STYLE = {"play_res_x": 640, "play_res_y": 360, "font_size": 48,
         "lead_in_ms": 0, "countdown_dots": False,
         "primary_color": "#FF0000", "secondary_color": "#00FF00"}


class FakeCanvas:
    """只实现 M2 用到嘅 Canvas 介面；同時記錄 delete/itemconfigure。"""

    def __init__(self) -> None:
        self.items: dict[int, tuple[str, tuple[str, ...]]] = {}
        self._next = 1
        self.deletes: list[str] = []
        self.configs: list[tuple[int, str, Any]] = []
        self.coords_calls: list[tuple[int, tuple[float, ...]]] = []
        self.created_images = 0

    def _add(self, kind: str, tags: tuple[str, ...] = ()) -> int:
        item = self._next
        self._next += 1
        self.items[item] = (kind, tuple(tags))
        return item

    def create_text(self, *_args: Any, **kwargs: Any) -> int:
        return self._add("text", tuple(kwargs.get("tags") or ()))

    def create_rectangle(self, *_args: Any, **kwargs: Any) -> int:
        return self._add("rect", tuple(kwargs.get("tags") or ()))

    def create_image(self, *_args: Any, **kwargs: Any) -> int:
        self.created_images += 1
        return self._add("image", tuple(kwargs.get("tags") or ()))

    def delete(self, tag: str) -> None:
        self.deletes.append(tag)
        if tag == "all":
            self.items.clear()
            return
        for item, (_, tags) in list(self.items.items()):
            if tag in tags:
                del self.items[item]

    def find_withtag(self, tag: str) -> tuple[int, ...]:
        return tuple(i for i, (_, tags) in self.items.items() if tag in tags)

    def gettags(self, item: int) -> tuple[str, ...]:
        return self.items[item][1]

    def itemconfigure(self, item: int, **kwargs: Any) -> None:
        for key, value in kwargs.items():
            self.configs.append((item, key, value))

    def coords(self, item: int, *values: float) -> None:
        self.coords_calls.append((item, tuple(values)))


# ----------------------------------------------------------------------
# 疊圖 tag / 快路徑
# ----------------------------------------------------------------------


def test_draw_overlay_tags_overlay_and_fill_items(tk_app) -> None:
    canvas = FakeCanvas()
    ov.draw_overlay(canvas, 0, 0, 640, 360, LINES, STYLE, cursor_ms=1000)

    texts = canvas.find_withtag(ov.OVERLAY_TAG)
    fills = canvas.find_withtag(ov.FILL_TAG)
    assert texts, "疊圖應該至少畫到一行字"
    assert len(fills) == 4, "四個字本體各一個 FILL_TAG"
    for item in fills:
        tags = canvas.gettags(item)
        assert any(t.startswith(ov.BEGIN_PREFIX) for t in tags)
        assert ov.OVERLAY_TAG in tags


def test_update_overlay_colors_only_touches_fill_items(tk_app) -> None:
    canvas = FakeCanvas()
    ov.draw_overlay(canvas, 0, 0, 640, 360, LINES, STYLE, cursor_ms=0)
    canvas.configs.clear()

    ov.update_overlay_colors(canvas, cursor_ms=1000, style=STYLE)

    fills = set(canvas.find_withtag(ov.FILL_TAG))
    assert canvas.configs, "快路徑應該改到颜色"
    assert {item for item, _key, _value in canvas.configs} <= fills
    assert all(key == "fill" for _item, key, _value in canvas.configs)
    assert all(value == "#FF0000" for _item, _key, value in canvas.configs)


def test_overlay_state_key_changes_when_visible_line_changes() -> None:
    lines = [
        {"start_ms": 0, "end_ms": 3000, "words": []},
        {"start_ms": 3000, "end_ms": 6000, "words": []},
    ]
    style = {**STYLE, "lead_in_ms": 0}
    assert ov.overlay_state_key(lines, style, 1000) != \
        ov.overlay_state_key(lines, style, 4000)


# ----------------------------------------------------------------------
# retained image item
# ----------------------------------------------------------------------


def test_put_image_reuses_single_canvas_item() -> None:
    canvas = FakeCanvas()

    PreviewPane._put_image(canvas, "photo-a", 10, 20)
    PreviewPane._put_image(canvas, "photo-b", 12, 22)

    assert canvas.created_images == 1
    assert canvas.find_withtag("pv-image") == (1,)
    assert any(key == "image" and value == "photo-b" for _i, key, value in canvas.configs)
    assert canvas.coords_calls[-1] == ("pv-image", (12, 22))
    assert canvas.deletes == [], "快路徑唔可以 delete 任何 item"
