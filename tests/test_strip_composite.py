# -*- coding: utf-8 -*-
"""A3：scrub strip 合成單圖契約。

鎖住四件事：
1. ``compose_strip_image`` 輸出尺寸正確，壞檔／唔存在嘅路徑會跳過。
2. 完全冇可用縮圖時返 ``None``（caller 靜靜保留空條）。
3. ``_apply_strip_image`` 認 token；舊 worker 嘅結果要作廢。
4. strip click 的 ms↔x 映射維持不變。
"""

from __future__ import annotations

from types import SimpleNamespace

from PIL import Image

from ui.widgets.preview import STRIP_H, PreviewPane, compose_strip_image


def _png(path, size=(160, 90), color=(120, 30, 30)) -> None:
    Image.new("RGB", size, color).save(path)


def test_compose_strip_skips_missing_and_returns_exact_size(tmp_path) -> None:
    _png(tmp_path / "00000.png")
    _png(tmp_path / "00005.png", size=(200, 100), color=(30, 120, 30))
    paths = [tmp_path / "00000.png", tmp_path / "99999.png", tmp_path / "00005.png"]

    image = compose_strip_image(paths, width=300, height=STRIP_H)

    assert image is not None
    assert image.size == (300, STRIP_H)


def test_compose_strip_returns_none_when_no_images(tmp_path) -> None:
    assert compose_strip_image([tmp_path / "nope.png"], 300, STRIP_H) is None
    assert compose_strip_image([], 300, STRIP_H) is None


def test_apply_strip_image_ignores_stale_token() -> None:
    deleted: list[str] = []
    stub = SimpleNamespace(
        _strip_token=5,
        _strip=SimpleNamespace(delete=lambda tag: deleted.append(tag)),
    )

    PreviewPane._apply_strip_image(stub, object(), token=4)

    assert deleted == [], "舊 generation 嘅合成圖唔可以覆蓋新版"


def test_strip_configure_only_rebuilds_on_big_resize() -> None:
    calls: list[tuple] = []
    stub = SimpleNamespace(
        _thumbs=SimpleNamespace(on_demand=False),
        _strip_built_w=1000,
        _strip_resize_after=None,
        after=lambda ms, fn: calls.append((ms, fn)) or "after-id",
        _build_strip=lambda **kwargs: calls.append(("build", kwargs)),
    )

    PreviewPane._on_strip_configure(stub, SimpleNamespace(width=950))
    assert calls == [], "小幅 resize 唔應該重建"

    PreviewPane._on_strip_configure(stub, SimpleNamespace(width=600))
    assert calls and calls[0][0] == 250
    calls[0][1]()                    # 執行 debounce callback
    assert ("build", {"force": True}) in calls


def test_strip_click_maps_x_to_ms() -> None:
    seeks: list[int] = []
    stub = SimpleNamespace(
        _thumbs=SimpleNamespace(duration_ms=10_000),
        _strip=SimpleNamespace(winfo_width=lambda: 500),
        _state=SimpleNamespace(set_cursor=lambda ms: seeks.append(("cursor", ms))),
        _on_seek=lambda ms: seeks.append(("seek", ms)),
    )

    PreviewPane._on_strip_click(stub, SimpleNamespace(x=250))

    assert seeks == [("cursor", 5000), ("seek", 5000)]
