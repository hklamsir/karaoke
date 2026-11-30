# -*- coding: utf-8 -*-
"""A4：on_demand 單幀抽取搬去 worker。

長片（>30 分鐘）冇整批縮圖快取，舊版 ``_thumb_photo`` 會喺**主線程**同步跑
``ffmpeg -ss``（實測 ~120ms），raw frame 重啟期間就 freeze 一次。本檔鎖住：

1. ``has_single`` 只查快取，唔會觸發 ffmpeg。
2. 冇貨時 ``_thumb_photo`` 即刻返上一幀，並派 worker（主線程唔碰 ``frame_path``）。
3. 同一 idx 唔會重複派；同時最多兩個未完成請求。
4. worker 回來後舊 generation 作廢；游標已走遠亦唔重畫。
5. 一切正常時才 ``_redraw_video(reason="cursor")``。
"""

from __future__ import annotations

from types import SimpleNamespace

from ui.thumbs import ThumbCache
from ui.widgets.preview import PreviewPane


def _cache(tmp_path, *, on_demand: bool, expected: int = 100) -> ThumbCache:
    """建一個唔碰 ffprobe／ffmpeg 嘅 ThumbCache（直接覆寫路徑與旗標）。"""
    cache = ThumbCache.__new__(ThumbCache)
    cache.video = tmp_path / "v.mp4"
    cache.ffmpeg = "ffmpeg"
    cache.ffprobe = "ffprobe"
    cache.duration_ms = expected * 500
    cache.on_demand = on_demand
    cache.cache_dir = tmp_path
    cache.expected = expected
    cache._single = {}
    cache.cancelled = False
    return cache


def test_has_single_is_pure_cache_lookup(tmp_path, monkeypatch) -> None:
    cache = _cache(tmp_path, on_demand=True)

    def _boom(ms):                      # 任何 ffmpeg 呼叫都要即刻爆
        raise AssertionError("has_single 唔可以觸發抽取")

    monkeypatch.setattr(cache, "_extract_single", _boom)
    assert cache.has_single(7) is False

    (tmp_path / "s00007.png").write_bytes(b"png")
    assert cache.has_single(7) is True

    (tmp_path / "s00007.png").unlink()
    cache._single[7] = tmp_path / "s00007.png"
    assert cache.has_single(7) is True, "記憶體快取有貨就唔應該再查碟"


def test_on_demand_without_cache_returns_previous_and_spawns_worker(tmp_path) -> None:
    cache = _cache(tmp_path, on_demand=True)
    previous = object()
    requested: list[tuple[int, object]] = []
    stub = SimpleNamespace(
        _thumbs=cache,
        _photo_cache={},
        _last_thumb_photo=previous,
        _request_single=lambda idx, thumbs: requested.append((idx, thumbs)),
        _thumbs_frames_path_called=False,
    )

    photo = PreviewPane._thumb_photo(stub, 12, 800)

    assert photo is previous, "等 worker 期間要顯示上一幀，唔可以黑畫面"
    assert requested == [(12, cache)]


def test_request_single_dedupes_and_caps_concurrency(tmp_path, monkeypatch) -> None:
    cache = _cache(tmp_path, on_demand=True)
    spawned: list[str] = []

    class _Thread:
        def __init__(self, target=None, name=None, daemon=None):
            spawned.append(name)
            self._target = target

        def start(self) -> None:
            pass                    # 唔真跑 ffmpeg

    monkeypatch.setattr("ui.widgets.preview.threading.Thread", _Thread)
    stub = SimpleNamespace(_thumb_token=3, _single_pending=set(),
                           _ui_call=lambda fn: None)

    PreviewPane._request_single(stub, 5, cache)
    PreviewPane._request_single(stub, 5, cache)      # 同一 idx 唔可以再派
    assert len(spawned) == 1

    PreviewPane._request_single(stub, 6, cache)
    PreviewPane._request_single(stub, 7, cache)      # 已經兩個未完成 → 放棄
    assert len(spawned) == 2
    assert stub._single_pending == {5, 6}


def test_on_single_ready_ignores_stale_generation_and_stale_cursor(tmp_path) -> None:
    cache = _cache(tmp_path, on_demand=True)
    path = tmp_path / "s00005.png"
    path.write_bytes(b"png")
    redraws: list[str] = []
    stub = SimpleNamespace(
        _thumbs=cache,
        _thumb_token=9,
        _single_pending={5},
        _needed_thumb_idx=lambda: 5,
        _redraw_video=lambda **kwargs: redraws.append(kwargs.get("reason", "")),
    )

    PreviewPane._on_single_ready(stub, 5, path, 8, cache)     # 舊 generation
    assert redraws == []

    stub._thumb_token = 9
    PreviewPane._on_single_ready(stub, 5, path, 9, object())  # 已換咗另一條片
    assert redraws == []

    stub._needed_thumb_idx = lambda: 6                        # 游標已走遠
    PreviewPane._on_single_ready(stub, 5, path, 9, cache)
    assert redraws == []
    assert stub._single_pending == set(), "無論如何都要清走 pending 標記"


def test_on_single_ready_redraws_when_still_needed(tmp_path) -> None:
    cache = _cache(tmp_path, on_demand=True)
    path = tmp_path / "s00005.png"
    path.write_bytes(b"png")
    redraws: list[str] = []
    stub = SimpleNamespace(
        _thumbs=cache,
        _thumb_token=4,
        _single_pending={5},
        _needed_thumb_idx=lambda: 5,
        _redraw_video=lambda **kwargs: redraws.append(kwargs.get("reason", "")),
    )

    PreviewPane._on_single_ready(stub, 5, path, 4, cache)

    assert redraws == ["cursor"], "抽好嘅幀要用快路徑補上，唔好全量重畫"


def test_non_on_demand_still_reads_disk_synchronously(tmp_path) -> None:
    """短片整批快取有貨，主線程直接讀 PNG（唔應該派 worker）。"""
    cache = _cache(tmp_path, on_demand=False)
    requested: list[int] = []
    loaded: list[tuple] = []
    stub = SimpleNamespace(
        _thumbs=cache,
        _photo_cache={},
        _last_thumb_photo=object(),
        _request_single=lambda idx, thumbs: requested.append(idx),
        _load_thumb_photo=lambda thumbs, idx, ms, w: loaded.append((idx, ms)),
    )

    result = PreviewPane._thumb_photo(stub, 3, 800)

    assert requested == [], "短片路徑唔應該派 worker"
    assert loaded == [(3, 1500)], "非 on_demand 直接查快取（idx 3 → 1.5s）"
    assert result is None
