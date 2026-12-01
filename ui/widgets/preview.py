# -*- coding: utf-8 -*-
"""preview — 大 preview 窗（計劃書 §6.7；版面依據 02_編輯器.html）。

三部分：所選成品比例的影片畫面框（ADR-051，+字幕疊圖）｜當前字幕卡｜2fps scrub strip。
**大畫面（方案 A / M1+M2）**：ffmpeg rawvideo pipe → 跟原片幀率的 frame ring → retained Canvas item；
播放時跟音訊時間逐幀更新，唔係早年「每 0.5s 換一張縮圖」嘅粗略預覽。
2fps ``ThumbCache`` 而家只負責 scrub strip 同失敗時嘅後備；strip 由 worker 用 PIL
合成**一張**長條圖（A3），主線程只有一個 Canvas image item；「高清單幀」仍可手動抽。
長片（>30 分鐘）嘅按需單幀抽取已搬去 worker（A4），等緊期間顯示上一幀。
"""

from __future__ import annotations

import logging
import subprocess
import threading
import time
import tkinter as tk
from collections import deque
from pathlib import Path

import ttkbootstrap as ttkb

from .. import theme
from ..uicall import ui_call
from .overlay import (OVERLAY_TAG, draw_overlay, overlay_state_key,
                      update_overlay_colors)

LOGGER = logging.getLogger("karaoke.ui.preview")

STRIP_H = 40
#: A3：strip 每格最少闊度（px）；太薄會變色條，睇唔出場景。
STRIP_MIN_CELL_W = 20
#: A3：最多合成幾多格，防止超長片把一張圖撐到幾萬 px。
STRIP_MAX_CELLS = 120


def compose_strip_image(paths: list[Path], width: int,
                        height: int = STRIP_H):
    """把抽稀縮圖併成一張長條（worker thread 用）。

    A3 目的：舊版每個縮圖係一個 Canvas image item + 一個邊框 item，
    500 張片就有 1000+ item，載入要分 13 批、每批 freeze UI 24ms；
    合成單圖之後主線程只需要一個 ``ImageTk.PhotoImage``。

    Args:
        paths: 已抽稀嘅縮圖 PNG 路徑（可以包含唔存在／壞檔）。
        width: 目標長條闊度（等於 strip 畫布闊度）；每格按比例分配。
        height: 長條高度（預設 ``STRIP_H``）。

    Returns:
        PIL ``Image``；冇可用縮圖／缺 Pillow 就返 ``None``。
    """
    try:
        from PIL import Image, ImageDraw
    except ImportError:                      # 缺 Pillow：caller 靜靜回落
        return None
    images = []
    for path in paths:
        try:
            with Image.open(path) as im:
                im.load()
                images.append(im.convert("RGB"))
        except (OSError, ValueError):
            continue
    if not images or width <= 0 or height <= 0:
        return None
    n = len(images)
    out = Image.new("RGB", (max(n, width), height), "#101010")
    draw = ImageDraw.Draw(out)
    for k, im in enumerate(images):
        x0 = round(k * width / n)
        x1 = max(x0 + 1, round((k + 1) * width / n))
        cell_w = x1 - x0
        iw, ih = im.size
        target = cell_w / height
        # 置中裁切再縮放，避免 16:9 縮圖被硬拉變形
        if iw / ih > target:
            crop_w = max(1, int(ih * target))
            left = (iw - crop_w) // 2
            im = im.crop((left, 0, left + crop_w, ih))
        else:
            crop_h = max(1, int(iw / target))
            top = (ih - crop_h) // 2
            im = im.crop((0, top, iw, top + crop_h))
        out.paste(im.resize((cell_w, height), Image.Resampling.BILINEAR), (x0, 0))
        draw.line([(x0, 0), (x0, height)], fill="#2a2a2a")
    return out

#: ADR-032：預覽解析度（"auto" = 跟 timings.json 的 PlayRes，即輸出影片的真實解析度）
RES_PRESETS: list[tuple[str, str]] = [
    ("跟原片", "auto"),
    ("1920×1080", "1920x1080"),
    ("1280×720", "1280x720"),
    ("854×480", "854x480"),
    ("自訂…", "custom"),
]
#: 縮放：fit = 填滿窗格；其餘為相對 1:1 的倍率（超出窗格時自動降級並顯示實際比例）
ZOOM_PRESETS: list[tuple[str, str]] = [
    ("適合視窗", "fit"),
    ("50%", "0.5"),
    ("100%", "1.0"),
]

#: value → 下拉標籤。settings.json 存的是 **value**（``"1920x1080"``），
#: 而 ``dict(RES_PRESETS)`` 是 label→value，方向相反會永遠查唔到 ——
#: 之前就係咁，重開 App 之後「解析度」永遠跳回「跟原片」。
_RES_BY_VALUE = {value: label for label, value in RES_PRESETS}
_ZOOM_BY_VALUE = {value: label for label, value in ZOOM_PRESETS}


def fit_frame(w: float, h: float, base_w: int, base_h: int,
              res_w: int, res_h: int, zoom: float | None) -> tuple[float, float, float]:
    """按**原片比例**把畫面塞入窗格，回傳 ``(fw, fh, scale)``。

    Args:
        w, h: 窗格可用尺寸（px）。
        base_w, base_h: 原片／timings 的 PlayRes（決定比例）。
        res_w, res_h: 使用者選的「輸出模擬」解析度；只用嚟封頂放大倍率，
            唔會改變畫面比例。
        zoom: ``None`` = 適合視窗；否則為相對原片 1:1 的倍率。

    Returns:
        ``(畫面闊, 畫面高, 縮放比例)``。

    Examples:
        4:3 原片（640×480）在 16:9 窗格 + 1920×1080 輸出模擬 → 仍然 4:3，
        唔會像以前咁被拉闊裁走上下。
    """
    base_w = max(1, int(base_w))
    base_h = max(1, int(base_h))
    fit = min(w / base_w, h / base_h)
    want = fit if zoom is None else float(zoom)
    cap = min(res_w / base_w, res_h / base_h) if res_w and res_h else 1.0
    scale = max(0.01, min(want, fit, max(0.01, cap)))
    return base_w * scale, base_h * scale, scale


class PreviewPane(ttkb.Frame):
    """大 preview 窗：影片畫面 + 當前字幕卡 + scrub strip。"""

    def __init__(self, master, state, *,
                 on_seek=None, on_reshow=None, on_video_changed=None) -> None:
        super().__init__(master, bootstyle="light")
        self._state = state
        self._on_seek = on_seek
        self._on_video_changed = on_video_changed
        self._thumbs = None
        # §2.3：正在抽取中的 ThumbCache（同已完成的 _thumbs 分開存）——
        # 換片時要能夠叫停舊的抽取 thread，而 _thumbs 只會在完成後才賦值。
        self._thumbs_task = None
        self._photo: tk.PhotoImage | None = None       # 防 GC（Tk image 唔自動回收）
        #: 原片真實尺寸（畫面比例用；ADR-046）。``None`` = 未 probe，退回 PlayRes。
        self._source_size: tuple[int, int] | None = None
        self._photo_cache: dict[int, tk.PhotoImage] = {}   # ThumbCache frame idx → PhotoImage（LRU 3）
        # A4：on_demand 單幀抽取搬去 worker；等緊期間顯示上一幀。
        self._thumb_token = 0                          # 換片 generation 守衛
        self._single_pending: set[int] = set()         # 已派 worker 嘅 frame idx
        self._last_thumb_photo: tk.PhotoImage | None = None   # 重啟期間嘅替代畫面
        # 方案 A / M1：連續解碼嘅 raw frame（幀率跟原片），同 2fps strip 分開。
        self._frames = None
        self._frame_photo_cache: dict[int, tk.PhotoImage] = {}  # FrameSource idx → PhotoImage（LRU 3）
        # M2：retained canvas items + cursor 快路徑守衛
        self._overlay_key: tuple = ()
        self._last_card_at = 0.0
        self._last_card_line: int | None = None
        self._full_redraw_pending = False
        #: 相容舊測試／外部 monkeypatch：佢哋會無參數覆寫 ``_redraw_video``。
        self._redraw_reason = ""
        # M2：狀態列實際 delivered FPS（最近 1 秒），唔靠肉眼估。
        self._frame_times: deque[float] = deque()
        self._last_noted_idx = -1
        self._last_fps_at = 0.0
        self._fps_text = ""
        self._status_base = ""
        # A3：strip 合成單圖（舊版逐張 PhotoImage 保留欄位做相容，唔再填充）
        self._strip_photo: tk.PhotoImage | None = None
        self._strip_token = 0                          # worker generation 守衛
        self._strip_built_for: tuple | None = None     # (video_key, n_expected) 防重複建
        self._strip_built_w = 0
        self._strip_resize_after: str | None = None
        self._overlay_on = True
        self._thumb_progress_var = tk.StringVar(value="")
        self._progress: ttkb.Progressbar | None = None

        body = ttkb.Frame(self, bootstyle="light")
        body.pack(fill="both", expand=True)

        # --- 左：影片畫面（16:9）---
        self._video_canvas = tk.Canvas(body, bg=theme.VIDEO_BG, highlightthickness=1,
                                       highlightbackground=theme.BORDER)
        self._video_canvas.pack(side="left", fill="both", expand=True,
                                padx=(2, theme.SPACE), pady=2)
        self._video_canvas.bind("<Configure>", lambda _e: self._redraw_video())

        # --- 右：當前字幕卡 ---
        card = ttkb.Frame(body, bootstyle="light", width=240)
        card.pack(side="left", fill="y", padx=(0, 2), pady=2)
        card.pack_propagate(False)
        self._card_title = tk.StringVar(value="當前字幕")
        ttkb.Label(card, textvariable=self._card_title, bootstyle="secondary",
                   font=(theme.ui_font_family(), 10)).pack(anchor="w", padx=6, pady=(6, 2))
        self._card_text = tk.StringVar(value="—")
        ttkb.Label(card, textvariable=self._card_text, wraplength=210,
                   font=(theme.ui_font_family(), 13, "bold"),
                   bootstyle="inverse-dark").pack(fill="x", padx=6, pady=2)
        self._card_chars = tk.Canvas(card, height=34, bg=theme.BG_PANEL,
                                     highlightthickness=0)
        self._card_chars.pack(fill="x", padx=6, pady=2)
        self._card_stats = tk.StringVar(value="")
        ttkb.Label(card, textvariable=self._card_stats, bootstyle="secondary",
                   font=(theme.mono_font_family(), 8)).pack(anchor="w", padx=6)

        # --- scrub strip ---
        self._strip = tk.Canvas(self, height=STRIP_H, bg=theme.BG_DEEP,
                                highlightthickness=1, highlightbackground=theme.BORDER)
        self._strip.pack(fill="x", padx=2, pady=(2, 2))
        self._strip.bind("<Button-1>", self._on_strip_click)
        self._strip.bind("<B1-Motion>", self._on_strip_click)
        self._strip.bind("<Configure>", self._on_strip_configure)

        # --- 進度 / 狀態行（含 ADR-032 解析度與縮放）---
        row = ttkb.Frame(self, bootstyle="light")
        row.pack(fill="x", padx=4, pady=(0, 2))
        from .. import settings as ui_settings
        saved = ui_settings.load()
        self._res_var = tk.StringVar(
            value=_RES_BY_VALUE.get(str(saved.get("preview_res") or "auto"),
                                    RES_PRESETS[0][0]))
        self._zoom_var = tk.StringVar(
            value=_ZOOM_BY_VALUE.get(str(saved.get("preview_zoom") or "fit"),
                                     ZOOM_PRESETS[0][0]))
        ttkb.Label(row, text="解析度", bootstyle="secondary",
                   font=(theme.ui_font_family(), 8)).pack(side="left")
        res_combo = ttkb.Combobox(row, textvariable=self._res_var, width=10,
                                  state="readonly", values=[n for n, _ in RES_PRESETS])
        res_combo.pack(side="left", padx=(2, 6))
        res_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_view_setting())
        # ADR-051：以前只寫「解析度」，用戶以為揀 1920×1080 成品就會係 1920×1080，
        # 但燒錄一直跟原片尺寸。而家真嘅會縮放，所以 tooltip 要講清楚係成品尺寸。
        from .tooltip import Tooltip
        Tooltip(res_combo,
                "成品影片解析度（ADR-051）：燒錄時畫面會按比例縮入此框，"
                "不足部分補黑邊（唔會裁走畫面）；字幕字級的 px 值不變，"
                "所以預覽見到的大小＝成品大小。揀「跟原片」= 成品沿用 MV 原始解析度。")
        ttkb.Label(row, text="縮放", bootstyle="secondary",
                   font=(theme.ui_font_family(), 8)).pack(side="left")
        zoom_combo = ttkb.Combobox(row, textvariable=self._zoom_var, width=8,
                                   state="readonly", values=[n for n, _ in ZOOM_PRESETS])
        zoom_combo.pack(side="left", padx=(2, 6))
        zoom_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_view_setting())
        self._view_info_var = tk.StringVar(value="")
        ttkb.Label(row, textvariable=self._view_info_var, bootstyle="secondary",
                   font=(theme.mono_font_family(), 8)).pack(side="left", padx=(0, 6))
        ttkb.Label(row, textvariable=self._thumb_progress_var, bootstyle="secondary",
                   font=(theme.mono_font_family(), 8)).pack(side="left")
        ttkb.Button(row, text="高清單幀", bootstyle="secondary", takefocus=False,
                    command=self._extract_hd_frame).pack(side="right", padx=2)
        # 2026-11-11：換「最終要燒錄」原片（預覽／波形／燒錄一齊換；timings 不變）
        self._src_video_btn = ttkb.Button(row, text="換原片…", bootstyle="secondary",
                                          takefocus=False, command=self._pick_source_video)
        self._src_video_btn.pack(side="right", padx=2)
        ttkb.Button(row, text="外部播放器", bootstyle="secondary", takefocus=False,
                    command=self._open_external_player).pack(side="right")

        state.add_observer(self._on_state_change)
        # 關窗／拆頁要 terminated ffmpeg，唔好留孤兒 process。
        self.bind("<Destroy>", lambda _e: self._stop_frames())

    # ------------------------------------------------------------------
    # 對外
    # ------------------------------------------------------------------

    def restyle(self) -> None:
        """換主題：重設三個 Canvas 底色並重繪（字幕色係燒錄色，唔跟 UI 主題）。"""
        self._video_canvas.configure(bg=theme.VIDEO_BG,
                                     highlightbackground=theme.BORDER)
        self._strip.configure(bg=theme.BG_DEEP,
                              highlightbackground=theme.BORDER)
        self._card_chars.configure(bg=theme.BG_PANEL)
        self._redraw_video()

    def set_overlay_visible(self, on: bool) -> None:
        self._overlay_on = on
        self._redraw_video()

    def _ui_call(self, fn) -> None:
        """由 worker thread 排 callback 落主線程（冇 mainloop／已關窗就放棄）。"""
        ui_call(self, fn)

    # ------------------------------------------------------------------
    # 方案 A / M1：連續解碼 raw frame（失敗回落 ThumbCache）
    # ------------------------------------------------------------------

    def _stop_frames(self) -> None:
        """叫停 raw frame reader；用 getattr 兼容只实现部分介面的測試 stub。"""
        frames = getattr(self, "_frames", None)
        if frames is not None:
            frames.stop()
        self._frames = None
        cache = getattr(self, "_frame_photo_cache", None)
        if cache is not None:
            cache.clear()
        if getattr(self, "_fps_text", ""):
            self._fps_text = ""
            self._frame_times.clear()
            self._last_noted_idx = -1
            self._set_status(self._status_base)

    def _start_frames(self, video: Path, ffmpeg: str, duration_ms: int,
                      ffprobe: str = "") -> None:
        """啟動 FrameSource；設定旗標或啟動失敗就靜靜回落 2fps 路徑。"""
        from .. import settings as ui_settings
        if not ui_settings.load().get("preview_frames", True):
            return
        try:
            from ..frames import FrameSource
        except ImportError as exc:                  # 缺依賴唔好令預覽整個死掉
            LOGGER.warning("FrameSource 不可用，回落縮圖：%s", exc)
            return
        # fps 交畀 FrameSource 按原片探測：固定 30 會令 25fps 片被複製成 30fps，
        # 狀態列因此報大數（實際內容仍然 25fps）。
        source = FrameSource(video, ffmpeg, duration_ms=duration_ms,
                             ffprobe=ffprobe)
        if source.start():
            self._frames = source
        else:
            LOGGER.warning("raw frame 啟動失敗，回落縮圖：%s", source.error)

    def _frame_photo(self, frame, target_w: float):
        """主 thread 先好生 ``ImageTk.PhotoImage``；Tk 唔俾 worker thread 碰。

        Args:
            frame: :class:`ui.frames.Frame`（worker 只生 bytes）。
            target_w: 畫面目標闊度（px）。

        Returns:
            PhotoImage；無 Pillow 或轉換失敗返 ``None``（caller 回落縮圖）。
        """
        idx = frame.idx
        photo = self._frame_photo_cache.get(idx)
        if photo is not None:
            return photo
        try:
            from PIL import Image, ImageTk
            tw = max(1, min(1600, int(round(target_w))))
            th = max(1, int(round(frame.height * tw / frame.width)))
            image = Image.frombytes("RGB", (frame.width, frame.height), frame.data)
            if (tw, th) != image.size:
                image = image.resize((tw, th), Image.Resampling.BILINEAR)
            photo = ImageTk.PhotoImage(image)
        except Exception as exc:  # noqa: BLE001 — 缺 Pillow / TclError 都要有後路
            LOGGER.warning("raw frame 轉 PhotoImage 失敗：%s", exc)
            return None
        self._frame_photo_cache[idx] = photo
        while len(self._frame_photo_cache) > 3:
            self._frame_photo_cache.pop(next(iter(self._frame_photo_cache)))
        return photo

    # ------------------------------------------------------------------
    # M2：retained item 快路徑 helpers
    # ------------------------------------------------------------------

    def _thumb_photo(self, idx: int, target_w: float):
        """2fps 縮圖後備路徑（M1 保留 App 功能用）。

        A4：on_demand（>30 分鐘長片）嘅單幀抽取實測 ~120ms，唔可以喺主線程
        同步跑。快取冇貨就派 worker 抽，並即刻返**上一幀**——畫面唔會 freeze，
        抽好之後再由 :meth:`_on_single_ready` 補上。
        """
        if self._thumbs is None:
            return None
        photo = self._photo_cache.get(idx)
        if photo is not None:
            return photo
        thumbs = self._thumbs
        if thumbs.on_demand and not thumbs.has_single(idx):
            self._request_single(idx, thumbs)
            return self._last_thumb_photo
        return self._load_thumb_photo(thumbs, idx, idx * 1000 // thumbs.FPS, target_w)

    def _load_thumb_photo(self, thumbs, idx: int, ms: int, target_w: float):
        """主線程由 PNG 建 ``PhotoImage``（Tk 唔俾 worker thread 碰）。

        on_demand 模式加多一層保險：快取突然冇貨（例如被清）都唔好喺主線程
        觸發 ffmpeg，寧願繼續顯示上一幀。
        """
        photo = self._photo_cache.get(idx)
        if photo is not None:
            return photo
        if thumbs.on_demand and not thumbs.has_single(idx):
            return self._last_thumb_photo
        path = thumbs.frame_path(ms)
        if path is None or not Path(path).is_file():
            return self._last_thumb_photo
        try:
            photo = self._fit_photo(tk.PhotoImage(file=str(path)), target_w)
        except Exception as exc:   # noqa: BLE001
            LOGGER.warning("縮圖載入失敗：%s", exc)
            return self._last_thumb_photo
        self._photo_cache[idx] = photo
        while len(self._photo_cache) > 3:
            self._photo_cache.pop(next(iter(self._photo_cache)))
        self._last_thumb_photo = photo
        return photo

    def _request_single(self, idx: int, thumbs) -> None:
        """派 worker 抽 on_demand 單幀；同一 idx 只派一次。

        拖曳 scrub 時游標會快速跳過好多 idx，所以最多容許兩個未完成請求，
        其餘繼續顯示上一幀——寧願畫面停一停，都好過一次開幾十個 ffmpeg。
        """
        if idx in self._single_pending or len(self._single_pending) >= 2:
            return
        self._single_pending.add(idx)
        token = self._thumb_token
        ms = idx * 1000 // thumbs.FPS

        def worker() -> None:
            try:
                path = thumbs.frame_path(ms)
            except Exception as exc:   # noqa: BLE001
                LOGGER.warning("按需抽單幀失敗：%s", exc)
                path = None
            self._ui_call(
                lambda: self._on_single_ready(idx, path, token, thumbs))

        threading.Thread(target=worker, name="thumb-single", daemon=True).start()

    def _on_single_ready(self, idx: int, path, token: int, thumbs) -> None:
        """worker 抽完：先過作廢守衛，仲需要呢幀才重畫。"""
        self._single_pending.discard(idx)
        if token != self._thumb_token or thumbs is not self._thumbs:
            return
        if path is None or not Path(path).is_file():
            return
        if self._needed_thumb_idx() != idx:
            return          # 游標已走遠；檔案留在快取，下次真正需要時直接用
        self._redraw_video(reason="cursor")

    def _needed_thumb_idx(self) -> int:
        """目前游標對應嘅 thumb frame idx（``-1`` = 冇縮圖來源）。"""
        thumbs = self._thumbs
        if thumbs is None:
            return -1
        return max(0, min(thumbs.expected - 1,
                          int(self._state.cursor_ms / 1000 * thumbs.FPS)))

    def _current_photo(self, target_w: float):
        """優先 raw frame，失敗回落 2fps 縮圖。"""
        frames = getattr(self, "_frames", None)
        if frames is not None and frames.running:
            frame = frames.frame_at(self._state.cursor_ms)
            if frame is not None:
                photo = self._frame_photo(frame, target_w)
                if photo is not None:
                    self._note_frame(frame.idx)
                    return photo
        if self._thumbs is not None:
            idx = max(0, min(self._thumbs.expected - 1,
                             int(self._state.cursor_ms / 1000 * self._thumbs.FPS)))
            return self._thumb_photo(idx, target_w)
        return None

    @staticmethod
    def _put_image(canvas, photo, x: float, y: float) -> None:
        """保留同一個 image item；新幀只換圖／坐標，唔重建。"""
        if canvas.find_withtag("pv-image"):
            canvas.itemconfigure("pv-image", image=photo)
            canvas.coords("pv-image", x, y)
        else:
            canvas.create_image(x, y, image=photo, anchor="nw", tags=("pv-image",))

    def _overlay_key_now(self) -> tuple:
        style = self._state.doc.get("style") or {}
        return overlay_state_key(self._state.lines, style, self._state.cursor_ms)

    def _set_status(self, base: str) -> None:
        """狀態列統一出口：本體訊息 + 實際 delivered FPS。"""
        self._status_base = base
        suffix = f" · {self._fps_text}" if self._fps_text else ""
        self._thumb_progress_var.set(base + suffix)

    def _note_frame(self, idx: int) -> None:
        """記低一次新幀交付，每 500ms 更新狀態列嘅實際 FPS。

        FPS 以「視窗內首尾時間差」計算，而唔係直接數一秒內幾個 timestamp：
        後者會把邊界上剛好 1.0s 的那一幀也數進去，30fps 的片會顯示 31fps。
        """
        if idx == self._last_noted_idx:
            return
        self._last_noted_idx = idx
        now = time.monotonic()
        self._frame_times.append(now)
        while self._frame_times and now - self._frame_times[0] > 1.0:
            self._frame_times.popleft()
        if now - self._last_fps_at < 0.5:
            return
        self._last_fps_at = now
        times = self._frame_times
        fps = 0
        if len(times) >= 5:                       # 太少樣本會計出離譜數字
            span = times[-1] - times[0]
            if span > 0.05:
                fps = round((len(times) - 1) / span)
        text = f"實時幀 {fps}fps" if fps else "實時幀"
        if text != self._fps_text:
            self._fps_text = text
            self._set_status(self._status_base)

    def _request_full_redraw(self) -> None:
        """非 cursor 事件 debounce 到下一幀（~16ms），避免拖曳時連續重建。"""
        if self._full_redraw_pending:
            return
        self._full_redraw_pending = True
        try:
            self.after(16, self._do_full_redraw)
        except tk.TclError:       # 視窗已關
            self._full_redraw_pending = False

    def _do_full_redraw(self) -> None:
        self._full_redraw_pending = False
        self._redraw_video()

    def _pick_source_video(self) -> None:
        """換「最終要燒錄」原片（寫入 timings.json 的 ``source.video``）。"""
        from tkinter import filedialog
        current = self._state.video_path
        path = filedialog.askopenfilename(
            title="揀最終要燒錄嘅原片",
            initialdir=str(current.parent) if current is not None else None,
            filetypes=[("影片 / 音檔", "*.mp4 *.mkv *.mov *.webm *.avi "
                                       "*.m4v *.ts *.mp3 *.wav *.m4a *.flac"),
                       ("全部檔案", "*.*")])
        if not path:
            return
        self._state.reassign_video(path)      # 會 notify("edit") → 重繪
        self.reload_source()
        if self._on_video_changed is not None:
            self._on_video_changed()          # 叫 editor 重載音訊／波形

    def _start_thumbs_for(self, video: Path | None) -> None:
        """用指定影片重抽縮圖（換原片用）。"""
        from .. import settings as ui_settings
        if video is None or not Path(video).is_file():
            self.start_thumbs(None, "", "")
            return
        data = self.master.settings_data if hasattr(self.master, "settings_data") else None
        self.start_thumbs(Path(video), ui_settings.detect_ffmpeg(data),
                          ui_settings.detect_ffprobe(data))

    def reload_source(self) -> None:
        """開檔／換片後重載縮圖（editor 的入口）。"""
        self._start_thumbs_for(self._state.video_path)

    # ------------------------------------------------------------------
    # ADR-032：預覽解析度 / 縮放
    # ------------------------------------------------------------------

    def _res_mode(self) -> str:
        return dict(RES_PRESETS).get(self._res_var.get(), "auto")

    def _target_res(self) -> tuple[int, int]:
        """預覽用嘅「影片解析度」；預設跟 timings.json 的 PlayRes（= 輸出真實解析度）。"""
        style = self._state.doc.get("style") or {}
        auto = (int(style.get("play_res_x") or 1920),
                int(style.get("play_res_y") or 1080))
        mode = self._res_mode()
        if mode == "auto":
            return auto
        if mode == "custom":
            from .. import settings as ui_settings
            custom = ui_settings.load().get("preview_res_custom") or []
            try:
                return int(custom[0]), int(custom[1])
            except (IndexError, TypeError, ValueError):
                return auto
        try:
            w_str, h_str = mode.split("x")
            return int(w_str), int(h_str)
        except ValueError:
            return auto

    def set_source_size(self, width: int, height: int) -> None:
        """記錄原片真實尺寸（ADR-046）。

        畫面**比例**用原片真實尺寸，字幕**基準**用 timings 的 PlayRes ——
        兩者可以不同（例如原片 1080p、把 PlayRes 設成 720p 模擬低清輸出）。
        以前畫面比例借用 PlayRes，改解析度就會連比例一齊變，所以分開。
        """
        if width <= 0 or height <= 0:
            return
        size = (int(width), int(height))
        if size == self._source_size:
            return
        self._source_size = size
        # 原片尺寸變 → contain 後畫面闊度（vw）亦變，舊縮圖快取比例唔再啱用
        self._photo_cache.clear()
        self._frame_photo_cache.clear()
        self._redraw_video()

    def _frame_geometry(self, w: float, h: float) -> tuple[float, float, float, float, float]:
        """回傳 ``(x0, y0, fw, fh, scale)`` —— ``fw``/``fh`` 係**成品框**（含黑邊）。

        ``scale`` 係「成品像素 ÷ PlayRes 像素」的實際比例 —— 100% 就係 1:1。
        窗格唔夠大時自動降到「適合視窗」並喺狀態列顯示**實際**百分比，
        唔會靜靜畫到爆框。

        ADR-051 改變了語意：ADR-046 時成品框比例跟原片（燒錄亦永遠輸出原片
        尺寸），所以「揀 1920×1080 但成品仍然 1080×1080」根本反映唔到。
        現在成品框就是所選解析度的比例，原片畫面以 ``contain`` 方式置中
        （與 ffmpeg ``scale`` + ``pad`` 完全一致），字幕照成品框座標畫 ——
        預覽所見＝成品所見。原片真實尺寸仍然用 ``_content_box()`` 決定畫面位置。
        """
        res_w, res_h = self._target_res()
        zoom = dict(ZOOM_PRESETS).get(self._zoom_var.get(), "fit")
        fw, fh, scale = fit_frame(w, h, res_w, res_h, res_w, res_h,
                                  None if zoom == "fit" else float(zoom))
        return (w - fw) / 2, (h - fh) / 2, fw, fh, scale

    def _content_box(self, x0: float, y0: float, fw: float,
                     fh: float) -> tuple[float, float, float, float]:
        """成品框內「原片畫面」的位置 ``(x, y, w, h)``（contain，置中）。

        與 ``main._burn_base()`` 的 ``scale=…:force_original_aspect_ratio=decrease``
        ＋ ``pad`` 同一套算法，所以預覽見到的黑邊闊度＝成品黑邊闊度。
        """
        if not self._source_size:
            return x0, y0, fw, fh
        sw, sh = self._source_size
        if sw <= 0 or sh <= 0:
            return x0, y0, fw, fh
        k = min(fw / sw, fh / sh)
        vw, vh = sw * k, sh * k
        return x0 + (fw - vw) / 2, y0 + (fh - vh) / 2, vw, vh

    def _info_text(self, scale: float) -> str:
        """狀態列：原片尺寸 · 顯示比例（· 字幕基準）· 字級警告。

        字級警告用「最長一行字數 × 字級 > PlayRes 闊度」判斷 —— 這正是使用者
        見到「字幕爆框、預覽唔似成品」的原因：字級是相對 PlayRes 的。
        """
        style = self._state.doc.get("style") or {}
        res_w, res_h = self._target_res()
        if self._source_size:
            base_w, base_h = self._source_size
        else:
            base_w = int(style.get("play_res_x") or res_w) or res_w
            base_h = int(style.get("play_res_y") or res_h) or res_h
        play_w = int(style.get("play_res_x") or base_w) or base_w
        play_h = int(style.get("play_res_y") or base_h) or base_h
        text = f"{base_w}×{base_h} · {scale * 100:.0f}%"
        if (play_w, play_h) != (base_w, base_h):
            # ADR-051：呢個數字係**成品**尺寸（燒錄會縮放＋補黑邊），
            # 以前寫「字幕 WxH」令人以為只影響字幕。
            text += f" · 成品 {play_w}×{play_h}"
            if base_h and play_h and abs(base_w / base_h - play_w / play_h) > 0.01:
                text += "（加黑邊）"
        font = int(style.get("font_size") or 48)
        longest = max((len(str(ln.get("text") or "")) for ln in self._state.lines),
                      default=0)
        if longest and font * longest > play_w:
            text += f" · ⚠ {longest}×{font}>{play_w}"
        return text

    def _on_view_setting(self) -> None:
        """解析度／縮放變更 → 記入 settings.json、對齊字幕基準、重繪。"""
        from .. import settings as ui_settings
        mode = self._res_mode()
        if mode == "custom" and not self._ask_custom_res():
            self._res_var.set("跟原片")      # 取消 → 還原，唔好留住半套設定
            mode = "auto"
        data = ui_settings.load()
        data["preview_res"] = mode
        data["preview_zoom"] = dict(ZOOM_PRESETS).get(self._zoom_var.get(), "fit")
        ui_settings.save(data)
        self._sync_play_res(mode)
        self._photo_cache.clear()      # 舊尺寸的縮圖快取唔可以重用
        self._frame_photo_cache.clear()
        self._redraw_video()

    def _sync_play_res(self, mode: str) -> None:
        """把 timings 的 PlayRes 對齊「解析度」所選值（字級 px 不變，ADR-046）。

        Args:
            mode: ``_res_mode()`` 的結果；``"auto"`` = 跟原片真實尺寸。

        為何要改 PlayRes 而唔止改畫面比例：字級與留白都是相對 PlayRes 的 px 值，
        只改畫面比例的話，選 720p 模擬低清輸出時字幕仍然按舊基準縮放，
        見到的字級同所選解析度完全脫節。

        ADR-051：同時寫入根層 ``doc["output_res"]`` —— 燒錄靠這個欄位決定成品
        尺寸（``main._burn_base`` 會 scale + pad），``"auto"`` 時刪除該欄位。
        無此欄位的舊檔一律當「跟原片」，行為不變。
        """
        target = (self._source_size if mode == "auto" and self._source_size
                  else self._target_res())
        if not target:
            return
        doc = self._state.doc
        style = doc.setdefault("style", {})
        current = (int(style.get("play_res_x") or 0), int(style.get("play_res_y") or 0))
        changed = current != target
        if changed:
            style["play_res_x"], style["play_res_y"] = int(target[0]), int(target[1])
        if mode == "auto":
            if doc.pop("output_res", None) is not None:
                changed = True
        else:
            wanted = [int(target[0]), int(target[1])]
            # 所選解析度等於原片尺寸 → 成品同「跟原片」完全一樣，毋須標記，
            # 咁樣喺原片上重覆揀同一個值唔會無故令檔案變 dirty。
            same_as_source = (self._source_size is not None
                              and tuple(wanted) == tuple(self._source_size))
            if same_as_source:
                if doc.pop("output_res", None) is not None:
                    changed = True
            elif doc.get("output_res") != wanted:
                doc["output_res"] = wanted
                changed = True
        if not changed:
            return
        self._state.dirty = True
        self._state.notify("edit")

    def sync_res_from_doc(self) -> None:
        """開檔後把「解析度」下拉對齊 timings.json 記錄（ADR-051）。

        以前下拉只讀 ``settings.json`` 的全域偏好，開一份「跟原片」的檔時會顯示
        上次揀過的 1920×1080 —— 講一套做一套。現在以**文件**為準：
        有 ``output_res`` 就顯示該值（非預設值落到「自訂…」），冇就顯示「跟原片」。
        """
        doc = self._state.doc or {}
        res = doc.get("output_res")
        try:
            w, h = int(res[0]), int(res[1])
        except (TypeError, IndexError, ValueError):
            self._res_var.set(RES_PRESETS[0][0])
            return
        for label, value in RES_PRESETS:
            if value == f"{w}x{h}":
                self._res_var.set(label)
                return
        from .. import settings as ui_settings
        data = ui_settings.load()
        data["preview_res_custom"] = [w, h]
        ui_settings.save(data)
        self._res_var.set(_RES_BY_VALUE.get("custom", "自訂…"))

    def _ask_custom_res(self) -> bool:
        """問自訂闊×高；成功寫入 settings 並回傳 True。"""
        from tkinter import simpledialog
        from .. import settings as ui_settings
        cur = ui_settings.load().get("preview_res_custom") or [1920, 1080]
        answer = simpledialog.askstring(
            "自訂預覽解析度", "闊 × 高（例如 1920x1080）",
            initialvalue=f"{cur[0]}x{cur[1]}", parent=self)
        if not answer:
            return False
        try:
            w_str, h_str = answer.lower().replace("×", "x").split("x")
            width, height = int(w_str.strip()), int(h_str.strip())
        except ValueError:
            return False
        if not (160 <= width <= 7680 and 90 <= height <= 4320):
            return False
        data = ui_settings.load()
        data["preview_res_custom"] = [width, height]
        ui_settings.save(data)
        return True

    def start_thumbs(self, video: Path | None, ffmpeg: str, ffprobe: str) -> None:
        """開檔 / 原片指定後啟動縮圖抽取（背景 thread；§6.7.4）。

        方案 A / M1：同時啟動 raw frame reader 做**大畫面**；strip 仍用
        ThumbCache，兩條路徑互不影響。任何一條失敗都唔會拖累另一條。
        """
        stopper = getattr(self, "_stop_frames", None)
        if callable(stopper):
            stopper()
        # 換片：叫停上一條抽取 thread（§2.3 —— ThumbCache.cancelled 以前
        # 寫好檢查邏輯但全 codebase 冇一處設 True，是死代碼）。
        task = self._thumbs_task
        if task is not None:
            task.cancelled = True
            LOGGER.debug("已叫停上一條縮圖抽取")
        self._thumbs_task = None
        self._thumbs = None
        # A4：換片要作廢仲跑緊嘅單幀 worker，否則舊片縮圖可能補上畫面。
        self._thumb_token = getattr(self, "_thumb_token", 0) + 1
        self._single_pending = set()
        self._last_thumb_photo = None
        photo_cache = getattr(self, "_photo_cache", None)
        if photo_cache is not None:
            photo_cache.clear()
        # 清走上一條片嘅 strip，並作廢仲跑緊嘅合成 worker，避免換片後
        # 短暫見到舊片縮圖。
        self._strip_token = getattr(self, "_strip_token", 0) + 1
        self._strip_photo = None
        self._strip_built_for = None
        self._strip_built_w = 0
        strip = getattr(self, "_strip", None)
        if strip is not None:
            strip.delete("all")
        set_status = getattr(self, "_set_status", self._thumb_progress_var.set)
        set_status("")
        if video is None or not video.is_file():
            set_status("原片已移動，無法顯示預覽")
            return
        from ..thumbs import ThumbCache
        cache = ThumbCache(video, ffmpeg, ffprobe)
        self._thumbs_task = cache
        # 大畫面改食 raw frame；duration 直接 reuse ThumbCache 已 probe 嘅值。
        if ffmpeg:
            self._start_frames(video, ffmpeg, cache.duration_ms, ffprobe)

        def on_progress(done: int, total: int) -> None:
            # 換片後舊任務仍可能報進度 —— 只認目前這一條（UI-S1）
            if cache is not self._thumbs_task:
                return
            self._ui_call(lambda: set_status(f"抽縮圖中… {done}/{total}"))

        def on_done(ok: bool) -> None:
            self._ui_call(lambda: self._on_thumbs_ready(cache, ok))

        def worker() -> None:
            ok = cache.prepare(on_progress)
            on_done(ok)

        import threading
        if getattr(self, "_frames", None) is not None:
            if not getattr(self, "_fps_text", ""):
                self._fps_text = "實時幀"
            set_status("縮圖準備中…")
        else:
            set_status("準備縮圖…")
        threading.Thread(target=worker, daemon=True).start()

    def _on_thumbs_ready(self, cache, ok: bool) -> None:
        # generation 守衛：換片時舊任務即使 prepare() 早已完成，callback 仍可能
        # 排到隊尾。只認目前這一條任務，否則會把**舊片**縮圖設成目前預覽來源
        # （2026-11-12 審查報告 UI-S1）。
        if cache is not self._thumbs_task:
            return
        if not ok:
            self._set_status("無法抽取縮圖（其他功能全部照用）")
            return
        self._thumbs = cache
        self._set_status(
            f"縮圖快取 {cache.count_files()} 張" +
            ("（長片：按需抽）" if cache.on_demand else ""))
        self._build_strip()
        self._redraw_video()

    # ------------------------------------------------------------------
    # 繪製
    # ------------------------------------------------------------------

    def _page_visible(self) -> bool:
        """所屬頁面是否在前景（``App.current_key == "editor"``）。

        播放期間 ``notify("cursor")`` 每 30ms 一次，每次都重畫整個預覽 canvas
        （逐字 8 向描邊 = 每個字 9 個 item）。頁面隱藏時照畫就係「跳去主頁極慢」
        的主因 —— 隱藏時直接跳過，切返嚟由 :meth:`redraw_now` 補一次。
        """
        try:
            key = getattr(self.winfo_toplevel(), "current_key", None)
        except tk.TclError:      # 視窗已銷毀
            return True
        return key in (None, "editor")

    def redraw_now(self) -> None:
        """強制重畫（由 editor ``on_show`` 呼叫，補回隱藏期間漏掉的重繪）。"""
        self._redraw_video()
        self._redraw_strip_playhead()

    def _on_state_change(self, reason: str) -> None:
        if not self._page_visible():
            return
        # ⚠️ strip 重建只准喺 load —— "select"/"edit" 每次都重建會載入成百張
        # PNG 而 freeze UI（實測 542 張）；行編輯唔影響 strip 內容
        if reason == "load":
            self._build_strip()
        if reason in ("cursor", "follow"):
            # 只換 background 上嘅 image + 逐字顏色；其餘事件先重建。
            # "follow"（換行）以前行全量重畫，實測每次 ~350ms Tk 卡頓，
            # 把 25fps 間歇拖到 14-17fps；疊圖 key 本身已經包住可見行，
            # 快路徑會自己局部重建疊圖，所以跟 "cursor" 同一條路就夠。
            # 用 instance flag 而唔係 kwarg，留返舊測試無參數 monkeypatch 嘅相容性。
            self._redraw_reason = "cursor"
            try:
                self._redraw_video()
            finally:
                self._redraw_reason = ""
            self._redraw_strip_playhead()
            return
        self._request_full_redraw()
        self._redraw_strip_playhead()

    def _current_line(self) -> tuple[int, dict] | None:
        """游標所在行 → ``(索引, 行)``；冇行就 ``None``，唔喺任何行內就最近嘅一行。

        回傳索引而唔止 dict：``_update_card`` 以前用 ``lines.index(line)``
        定位行號（dict 深比較 = O(n)），而播放時每 30ms 叫一次
        （2026-11-12 審查報告 UI-S13）。
        """
        lines = self._state.lines
        if not lines:
            return None
        cur = self._state.cursor_ms
        for i, line in enumerate(lines):
            if int(line.get("start_ms", 0)) <= cur < int(line.get("end_ms", 0)):
                return i, line
        idx = min(range(len(lines)), key=lambda i: min(
            abs(int(lines[i].get("start_ms", 0)) - cur),
            abs(int(lines[i].get("end_ms", 0)) - cur)))
        return idx, lines[idx]

    def _draw_overlay(self, canvas, x0: float, y0: float, fw: float, fh: float) -> None:
        """疊圖（單行／雙行／倒數圓點）—— 窗計算同燒錄共用 ``main`` 的純函數。"""
        style = self._state.doc.get("style") or {}
        draw_overlay(canvas, x0, y0, fw, fh, self._state.lines, style,
                     self._state.cursor_ms)

    @staticmethod
    def _fit_photo(photo: tk.PhotoImage, target_w: float) -> tk.PhotoImage:
        """把縮圖縮／放到大約 ``target_w`` 闊（PhotoImage 只支援整數倍）。"""
        if photo.width() <= 0 or target_w <= 0:
            return photo
        ratio = target_w / photo.width()
        if ratio >= 1.5:
            return photo.zoom(max(1, int(round(ratio))))
        if ratio <= 0.66:
            return photo.subsample(max(1, int(round(1 / ratio))))
        return photo

    def _redraw_video(self, *, reason: str = "") -> None:
        """畫面重畫；``reason="cursor"`` 行 retained快路徑（M2）。

        cursor tick 每 30ms 一次，唔可以每次 ``delete("all")`` 重建背景／
        字幕（每個字 9–10 個 item）。快路徑只換 image item 同逐字 fill。

        Args:
            reason: ``"cursor"`` 行快路徑；其餘／空白 = 全量重畫。
                空白時會讀 ``_redraw_reason``（相容舊 monkeypatch）。
        """
        reason = reason or getattr(self, "_redraw_reason", "") or "full"
        canvas = self._video_canvas
        if reason == "cursor" and canvas.find_withtag("pv-bg"):
            self._update_video_cursor()
            return

        canvas.delete("all")
        w = max(canvas.winfo_width(), 100)
        h = max(canvas.winfo_height(), 60)
        # ADR-032：畫面框按所選解析度／縮放擺位（唔再寫死 16:9）
        x0, y0, fw, fh, scale = self._frame_geometry(w, h)
        self._view_info_var.set(self._info_text(scale))
        # ADR-051：先畫成品框（黑底 = 燒錄時補的黑邊），再把原片 contain 置中
        vx, vy, vw, vh = self._content_box(x0, y0, fw, fh)
        canvas.create_rectangle(x0, y0, x0 + fw, y0 + fh, fill="#000000",
                                outline="", tags=("pv-bg",))

        self._photo = None
        photo = self._current_photo(vw)
        if photo is not None:
            self._photo = photo
            self._put_image(canvas, photo, vx, vy)
        elif self._thumbs is None:
            canvas.create_text(x0 + fw / 2, y0 + fh / 2, text="冇預覽畫面",
                               fill=theme.FG_DIM, font=(theme.ui_font_family(), 11))
        canvas.create_rectangle(x0, y0, x0 + fw, y0 + fh, outline=theme.BORDER,
                                tags=("pv-frame",))

        if self._overlay_on:
            self._draw_overlay(canvas, x0, y0, fw, fh)
        self._overlay_key = self._overlay_key_now()
        self._update_card()

    def _update_video_cursor(self) -> None:
        """保留背景／邊框／image item，只換圖同字幕顏色。"""
        canvas = self._video_canvas
        w = max(canvas.winfo_width(), 100)
        h = max(canvas.winfo_height(), 60)
        x0, y0, fw, fh, _scale = self._frame_geometry(w, h)
        vx, vy, vw, _vh = self._content_box(x0, y0, fw, fh)

        photo = self._current_photo(vw)
        if photo is not None:
            self._photo = photo
            self._put_image(canvas, photo, vx, vy)

        if self._overlay_on:
            style = self._state.doc.get("style") or {}
            key = self._overlay_key_now()
            if key != self._overlay_key:
                # 可見行／圓點數變咗 —— 只拆疊圖，背景同影片 item 留低。
                canvas.delete(OVERLAY_TAG)
                self._draw_overlay(canvas, x0, y0, fw, fh)
                self._overlay_key = key
            else:
                update_overlay_colors(canvas, self._state.cursor_ms, style)
        self._update_card(throttle=True)

    def _update_card(self, *, throttle: bool = False) -> None:
        """字幕卡；``throttle=True`` 時同一行 60ms 內唔重畫 chip。"""
        cur = self._current_line()
        key = None if cur is None else cur[0]
        now = time.monotonic()
        if throttle and key == self._last_card_line and now - self._last_card_at < 0.06:
            return
        self._last_card_at = now
        self._last_card_line = key
        if cur is None:
            self._card_title.set("當前字幕")
            self._card_text.set("—")
            self._card_stats.set("")
            self._card_chars.delete("all")
            return
        idx, line = cur
        words = line.get("words") or []
        est = sum(1 for word in words if word.get("estimated"))
        self._card_title.set(f"當前字幕 · 第 {idx + 1} 行")
        self._card_text.set(line.get("text") or "")
        dur = (int(line.get("end_ms", 0)) - int(line.get("start_ms", 0))) / 1000
        n_chars = sum(len(word.get("chars") or []) for word in words)
        self._card_stats.set(f"字數 {n_chars} · 時長 {dur:.2f}s" +
                             (f" · 估算 {est}" if est else ""))
        # 逐字 chip（估算字橙虛線底）
        canvas = self._card_chars
        canvas.delete("all")
        x = 2
        for word in words:
            for char in word.get("chars") or []:
                sung = self._state.cursor_ms >= int(char.get("begin_ms", 0))
                color = theme.SUB_PRIMARY if sung else theme.FG_MAIN
                outline = theme.WARNING if word.get("estimated") else theme.BORDER
                canvas.create_rectangle(x, 4, x + 24, 30, fill=theme.BG_HOVER,
                                        outline=outline, dash=(2, 2) if word.get("estimated") else ())
                canvas.create_text(x + 12, 17, text=char.get("text", ""),
                                   fill=color, font=(theme.ui_font_family(), 12))
                x += 26

    # ------------------------------------------------------------------
    # scrub strip
    # ------------------------------------------------------------------

    def _build_strip(self, *, force: bool = False) -> None:
        """建 scrub strip（A3：worker 合成一張長條圖，主線程只有一個 image item）。

        舊版逐張載入 500+ 個 ``tk.PhotoImage`` + 邊框 rectangle，要分 13 批
        ``after(24)`` 逐批畫；換片／縮放時成個 UI 會 freeze。合成單圖後
        主線程只做一次 ``ImageTk.PhotoImage``。

        長片 on-demand 模式（>30 分鐘）行為不變：只畫空條 + 播放頭。
        """
        strip = self._strip
        if self._thumbs is None:
            return
        key = (str(self._thumbs.video), self._thumbs.expected)
        raw_w = strip.winfo_width()
        if raw_w < 80 and not force:
            return                      # 版面未 realized，等 <Configure>／thumbs ready 再建
        w = max(raw_w, 100)
        if (not force and self._strip_built_for == key
                and self._strip_photo is not None and self._strip_built_w == w):
            return   # 已用同一條片、同一闊度建過，唔好重建
        self._strip_built_for = key
        self._strip_built_w = w
        self._strip_token += 1          # 作廢任何仲跑緊嘅舊 worker
        token = self._strip_token
        strip.delete("all")
        self._strip_photo = None
        if self._thumbs.on_demand:
            self._redraw_strip_playhead()
            return
        cache = self._thumbs
        n = cache.expected
        target_cells = max(1, min(STRIP_MAX_CELLS, w // STRIP_MIN_CELL_W))
        step = max(1, -(-n // target_cells))
        paths = [cache.cache_dir / f"{i:05d}.png" for i in range(0, n, step)]

        def worker() -> None:
            image = compose_strip_image(paths, w, STRIP_H)
            if image is None or token != self._strip_token or cache.cancelled:
                return
            self._ui_call(lambda: self._apply_strip_image(image, token))

        threading.Thread(target=worker, name="strip-compose", daemon=True).start()

    def _apply_strip_image(self, image, token: int) -> None:
        """主線程：把合成圖轉做 ``ImageTk.PhotoImage`` 並放上 strip。"""
        if token != self._strip_token:
            return
        try:
            from PIL import ImageTk
            photo = ImageTk.PhotoImage(image, master=self._strip)
        except Exception as exc:       # noqa: BLE001 — 缺 Pillow／TclError 都要有後路
            LOGGER.warning("strip 合成圖轉換失敗：%s", exc)
            return
        self._strip_photo = photo
        strip = self._strip
        strip.delete("all")
        strip.create_image(0, 0, image=photo, anchor="nw", tags=("strip-img",))
        self._redraw_strip_playhead()

    def _on_strip_configure(self, event) -> None:
        """strip 闊度大變先重建（debounce），避免每次 resize 都合成一次。"""
        if self._thumbs is None or self._thumbs.on_demand:
            return
        built = self._strip_built_w
        if built and abs(event.width - built) < max(40, built * 0.15):
            return
        if self._strip_resize_after is not None:
            try:
                self.after_cancel(self._strip_resize_after)
            except (ValueError, tk.TclError):
                pass
        self._strip_resize_after = self.after(
            250, lambda: self._build_strip(force=True))

    def _redraw_strip_playhead(self) -> None:
        strip = self._strip
        strip.delete("playhead")
        if self._thumbs is None:
            return
        w = max(strip.winfo_width(), 100)
        total = max(1, self._thumbs.duration_ms)
        x = w * self._state.cursor_ms / total
        strip.create_line(x, 0, x, STRIP_H, fill=theme.ACCENT, width=2, tags=("playhead",))

    def _on_strip_click(self, event) -> None:
        if self._thumbs is None or self._on_seek is None:
            return
        w = max(self._strip.winfo_width(), 100)
        total = max(1, self._thumbs.duration_ms)
        ms = int(event.x / w * total)
        self._state.set_cursor(ms)
        self._on_seek(ms)

    # ------------------------------------------------------------------
    # L2 高清單幀 / 外部播放器（§6.7.8）
    # ------------------------------------------------------------------

    def _extract_hd_frame(self) -> None:
        """L2：抽原分辨率單幀取代縮圖顯示（背景執行，唔阻塞 UI）。

        舊版喺 UI 執行緒同步跑 ffmpeg（``-ss`` 精確 seek 長片可達秒級 → 整個
        界面凍結），而且每個時間戳留一張全解析度 PNG 喺臨時目錄永不清理。
        現在：背景 thread + 固定檔名（最壞情況只殘留一個檔）+ 載入後即刪
        （2026-11-12 審查報告 UI-S11）。
        """
        thumbs = self._thumbs
        if thumbs is None:
            return
        import tempfile
        import threading

        ts = self._state.cursor_ms / 1000
        out = Path(tempfile.gettempdir()) / "karaoke_hd_current.png"
        self._set_status(f"抽取高清單幀 @ {ts:.1f}s …")

        def worker() -> None:
            proc = subprocess.run(
                [thumbs.ffmpeg, "-y", "-v", "error", "-ss", f"{ts:.3f}",
                 "-i", str(thumbs.video), "-frames:v", "1", "-q:v", "2", str(out)],
                capture_output=True, text=True, encoding="utf-8", errors="replace")
            if proc.returncode != 0 or not out.is_file():
                self._ui_call(lambda: self._set_status("高清單幀抽取失敗"))
                return
            self._ui_call(lambda: self._show_hd_frame(out, ts))

        threading.Thread(target=worker, daemon=True).start()

    def _show_hd_frame(self, path: Path, ts: float) -> None:
        """主線程載入高清單幀並畫上畫布；載入後即刻刪臨時檔（UI-S11）。"""
        try:
            photo = tk.PhotoImage(file=str(path))
            canvas = self._video_canvas
            w = max(canvas.winfo_width(), 100)
            h = max(canvas.winfo_height(), 60)
            x0, y0, fw, fh, scale = self._frame_geometry(w, h)
            # ADR-032：高清單幀按「實際畫面闊度」縮放（唔再只係 16:9）
            photo = self._fit_photo(photo, fw)
            self._view_info_var.set(self._info_text(scale))
            self._photo = photo
            canvas.delete("all")
            canvas.create_image(x0, y0, image=photo, anchor="nw")
            canvas.create_rectangle(x0, y0, x0 + fw, y0 + fh, outline=theme.BORDER)
            if self._overlay_on:
                self._draw_overlay(canvas, x0, y0, fw, fh)
            self._set_status(f"高清單幀 @ {ts:.1f}s")
        except Exception as exc:   # noqa: BLE001
            self._set_status(f"高清單幀顯示失敗：{exc}")
        finally:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    def _open_external_player(self) -> None:
        """§6.7.8：ffplay 由當前時間開始播（~30 行零依賴對沖）。"""
        video = self._state.video_path
        if video is None or not video.is_file():
            messagebox = __import__("tkinter.messagebox", fromlist=["messagebox"])
            messagebox.showinfo("外部播放器", "冇原片可以播。", parent=self)
            return
        from .. import settings as ui_settings
        ffmpeg = ui_settings.detect_ffmpeg(self.master.settings_data
                                           if hasattr(self.master, "settings_data") else None)
        ffplay = str(Path(ffmpeg).with_name("ffplay.exe" if video.is_absolute() and
                                            __import__("os").name == "nt" else "ffplay")) \
            if ffmpeg else "ffplay"
        try:
            subprocess.Popen([ffplay, "-ss", str(self._state.cursor_ms / 1000),
                              "-autoexit", "-window_title", "Karaoke 預覽", str(video)])
        except OSError as exc:
            LOGGER.warning("ffplay 開唔到：%s", exc)
