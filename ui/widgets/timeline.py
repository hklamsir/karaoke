# -*- coding: utf-8 -*-
"""timeline — Canvas 時間軸（計劃書 §6.2；版面依據 docs/線框圖/02_編輯器.html）。

R2 對策：
- 縮放收窄到 4 級固定值（state.ZOOM_LEVELS）
- hit-test 幾何全部喺**純函數** ``compute_layout`` / ``hit_test`` 內，方便 V3 單元測試
R7 對策：拖曳期間唔 delete("all")，只 update 受影響 item；全程 redraw 用 after debounce。
"""

from __future__ import annotations

import tkinter as tk
from typing import Any, Callable

from .. import theme

#: 時間軸各段高度（§6.1：波形 + 刻度 + 字塊 + 概覽）
RULER_H = 18
# 用戶需求 #4：波形／字幕塊再拉高 50%（128 → 192、22 → 33）。
# ⚠️ 波形高度係「目標值」—— 實際會按畫布高度夾（見 _wave_h_for），因為時間軸
#    同時要讓 100px 出嚟（editor.PREVIEW_EXTRA_H），192px 未必擠得落。
WAVE_H = 192
LANE_H = 33
BLOCK_GAP = 6        # 字塊底距（22-4=18 → 33-6=27，剛好 +50%）
MIN_WAVE_H = 48      # 波形最少高度（再細就冇參考價值）
OVERVIEW_H = 16
EDGE_PX = 5          # 字塊邊界 5px 內 = 拖邊界
CHAR_MIN_W = 3       # §4.3：細過就唔畫（聚合顯示）


# ---------------------------------------------------------------------------
# 純幾何（無 Tk，V3 測試對象）
# ---------------------------------------------------------------------------

def compute_layout(lines: list[dict], px_per_ms: float, view_start_ms: int,
                   canvas_w: int, y_top: int, y_offset_px: int = 0,
                   indices: list[int] | None = None,
                   n_lanes: int | None = None
                   ) -> list[tuple[int, int, int, float, float, float, float, str]]:
    """計算畫面內所有字塊矩形（§4.3 聚合顯示 + 固定 lane 分配）。

    - fit 縮放下逐字方塊會細過 3px（實測用戶：見唔到字塊）→ 自動降級：
      逐字 → 逐詞 → 逐行，每層塊闊度夠 3px 先用。
    - ``n_lanes``：固定 lane 數（= 畫面容到幾多行）。句子按**時間 first-fit**
      分配入 lane —— 全部句子永遠同時可見，冇垂直捲動（用戶兩次回報垂直
      堆疊＋跟播捲動體感極差）。None = 每行一條 lane（舊行為，測試用）。

    Returns:
        list of (line_i, word_i, char_i, x0, y0, x1, y1, label)；
        label = 該塊要顯示嘅文字（逐字=字 / 逐詞=詞 / 逐行=整句）。
    """
    rects: list[tuple[int, int, int, float, float, float, float, str]] = []
    lane_end: list[int] = [-1] * n_lanes if n_lanes else []
    for row_i, line in enumerate(lines):
        line_i = row_i if indices is None else indices[row_i]
        if n_lanes:
            # first-fit：揀第一條時間冇重疊嘅 lane（N5 保證行間唔重疊，
            # 實務上兩三條 lane 就夠循環用）
            start_ms = int(line.get("start_ms", 0))
            lane = next((l for l in range(n_lanes) if lane_end[l] <= start_ms),
                        row_i % n_lanes)
            lane_end[lane] = int(line.get("end_ms", 0))
        else:
            lane = row_i
        y0 = y_top + lane * LANE_H - y_offset_px
        words = list(enumerate(line.get("words") or []))
        flat = [(wi, ci, c) for wi, w in words for ci, c in enumerate(w.get("chars") or [])]
        if not flat:
            continue
        lx0 = (int(line.get("start_ms", 0)) - view_start_ms) * px_per_ms
        lx1 = (int(line.get("end_ms", 0)) - view_start_ms) * px_per_ms
        if lx1 < -CHAR_MIN_W or lx0 > canvas_w + CHAR_MIN_W:
            continue

        def _rect(b_ms: int, e_ms: int, ref: tuple[int, int, int], label: str) -> None:
            x0 = (b_ms - view_start_ms) * px_per_ms
            x1 = (e_ms - view_start_ms) * px_per_ms
            if x1 < -CHAR_MIN_W or x0 > canvas_w + CHAR_MIN_W:
                return
            rects.append((ref[0], ref[1], ref[2], x0, y0, max(x0 + 1.0, x1),
                          y0 + LANE_H - BLOCK_GAP, label))

        char_px = (lx1 - lx0) / max(1, len(flat))
        if char_px >= CHAR_MIN_W:
            # 逐字模式（原行為）
            for wi, ci, c in flat:
                _rect(int(c.get("begin_ms", 0)), int(c.get("end_ms", 0)),
                      (line_i, wi, ci), c.get("text", ""))
            continue
        word_px = (lx1 - lx0) / max(1, len(words))
        if word_px >= CHAR_MIN_W:
            # 逐詞模式
            for wi, w in words:
                _rect(int(w.get("begin_ms", 0)), int(w.get("end_ms", 0)),
                      (line_i, wi, 0), w.get("text", ""))
            continue
        # 逐行模式（fit 縮放）
        _rect(int(line.get("start_ms", 0)), int(line.get("end_ms", 0)),
              (line_i, 0, 0), line.get("text", ""))
    return rects


def hit_test(rects: list[tuple], x: float, y: float, edge_px: int = EDGE_PX
             ) -> tuple[str, tuple[int, int, int] | None]:
    """(x, y) → (mode, (line_i, word_i, char_i))；mode ∈ body/left/right/empty。

    V3 測試對象：字塊內 → body；字塊邊界 edge_px 內 → left/right；空白 → empty。
    """
    for r in reversed(rects):
        line_i, word_i, char_i, x0, y0, x1, y1 = r[:7]
        if y0 <= y <= y1 and x0 - edge_px <= x <= x1 + edge_px:
            if x - x0 <= edge_px and x1 - x0 > edge_px * 2:
                return "left", (line_i, word_i, char_i)
            if x1 - x <= edge_px and x1 - x0 > edge_px * 2:
                return "right", (line_i, word_i, char_i)
            return "body", (line_i, word_i, char_i)
    return "empty", None


def ms_at_x(x: float, px_per_ms: float, view_start_ms: int) -> int:
    return int(view_start_ms + x / px_per_ms)


def playhead_line_height(playing: bool, canvas_h: int) -> int:
    """播放頭線高度：播放時刻度短線，停播回復全高（靜態，無移動成本）。"""
    return RULER_H + 2 if playing else max(1, canvas_h - OVERVIEW_H)


def nice_tick_interval(px_per_ms: float, canvas_w: int) -> int:
    """揀一個靚嘅刻度間隔（ms）：目標每 80px 一格。

    ⚠️ 80 / px_per_ms（px per ms → ms per 80px）；之前寫 80_000 差 1000 倍，
    令 ruler 粗到成個畫面只有一個 0m 標記（用戶回報）。
    用戶需求 #2：細縮放時要見到 1m/2m/5m 等分鐘標記 → 補 2m/20m 步進。
    """
    target_ms = 80 / max(px_per_ms, 1e-9)
    for step in (100, 250, 500, 1000, 2500, 5000, 10_000, 30_000, 60_000,
                 120_000, 300_000, 600_000, 1_200_000):
        if step >= target_ms:
            return step
    return 1_800_000


# ---------------------------------------------------------------------------
# Widget
# ---------------------------------------------------------------------------

class TimelineCanvas(tk.Canvas):
    """時間軸：刻度 + 逐字方塊 + 播放頭 + 全片概覽（波形背景由 commit 6 疊加）。"""

    def __init__(self, master, state, *,
                 on_seek: Callable[[int], None] | None = None,
                 on_drag_char: Callable[[], None] | None = None) -> None:
        super().__init__(master, bg=theme.CANVAS_BG, highlightthickness=1,
                         highlightbackground=theme.BORDER)
        self._state = state
        self._on_seek = on_seek
        self._on_drag_done = on_drag_char
        self._rects: list[tuple] = []
        self._rect_items: list[int] = []
        self._shown_current_line = -1
        self._full_line_after: str | None = None
        self._drag: dict[str, Any] | None = None
        self._redraw_pending = False
        self._peaks = None            # np.ndarray（commit 6 波形）
        self._peaks_duration_ms = 0
        state.add_observer(self._on_state_change)
        self.bind("<Configure>", lambda _e: self._request_redraw())
        self.bind("<Button-1>", self._on_press)
        self.bind("<B1-Motion>", self._on_motion)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<MouseWheel>", self._on_wheel)
        self.bind("<Shift-MouseWheel>", self._on_wheel)
        self._redraw()

    # ------------------------------------------------------------------
    # 狀態同步
    # ------------------------------------------------------------------

    def _on_state_change(self, reason: str) -> None:
        if reason == "follow":
            # 播放跟播：播放頭出畫（近右邊界）就翻頁——播放頭移去畫面左 20%
            # （DAW 式 page-flip；用戶需求 #1：去到第 18 句要自動捲向右）
            st = self._state
            w = max(self.winfo_width(), 100)
            px = (st.cursor_ms - st.view_start_ms) * st.px_per_ms
            view_span = w / st.px_per_ms
            if px < 0 or px > w * 0.9:
                st.view_start_ms = int(max(0, st.cursor_ms - view_span * 0.2))
                st.notify("pan")       # 真係翻頁先需要全量重畫
            elif not getattr(st, "playing", False):
                # 停播先更新兩行 fill。播放期間**完全唔郁**字塊 item：
                # 實測 delete+重建（舊）同 itemconfigure 20 格（新）都會令
                # Tk 延遲 repaint 成個 235-item canvas，偶發 ~320ms 卡頓，
                # 把 25fps 拖到 14-17fps。播放頭短線照樣每 tick 郁得。
                self._refresh_current_line_blocks()
            return
        # 播放期間 notify("cursor") 每 30ms 一次：只移動播放頭，唔重建整個
        # 畫布（波形 polygon + 全部字塊 = 每幀幾百個 item；審查報告 UI-S10）。
        if reason == "cursor":
            self._move_playhead()
            return
        # 固定 lane 版：全部句子按時間 first-fit 分配入固定 lane，永遠全部同時可見
        self._request_redraw()

    def _move_playhead(self) -> None:
        """只移動播放頭（``cursor`` 專用快路徑）；出畫或未畫過就退回全量重繪。

        ⚠️ 全高線由 y=0 到 y=h 會 invalidate 成個 284-item canvas，可見視窗
        實測每 tick ~200ms，直接把 30fps 預覽拖到 5fps。改動**只限刻度區**
        (RULER_H+2 px) 嘅短線 + 小三角，成本極低；完整位置仍由概覽窗顯示。
        """
        st = self._state
        w = max(self.winfo_width(), 400)
        cx = (st.cursor_ms - st.view_start_ms) * st.px_per_ms
        if not (0 <= cx <= w) or not self.find_withtag("playhead_head"):
            self._request_redraw()
            return
        short = RULER_H + 2
        self.coords("playhead_line", cx, 0, cx, short)
        self.coords("playhead_head", cx - 4, 0, cx + 4, 0, cx, 6)
        if not getattr(st, "playing", False):
            # 停播拖曳：拖曳途中保持短線（全高 coords() 每次 ~200ms），
            # 停手 120ms 後先補回全高線。
            schedule = getattr(self, "_schedule_full_line", None)
            if callable(schedule):
                schedule()

    def _schedule_full_line(self) -> None:
        """停播拖曳結束後補回全高播放頭（debounce，避免拖曳期間卡死）。"""
        after = getattr(self, "after", None)
        if not callable(after):          # 測試 stub／未 realized widget
            return
        if self._full_line_after is not None:
            try:
                self.after_cancel(self._full_line_after)
            except (ValueError, tk.TclError):
                pass
        self._full_line_after = after(120, self._apply_full_line)

    def _apply_full_line(self) -> None:
        self._full_line_after = None
        st = self._state
        if getattr(st, "playing", False):
            return
        if not self.find_withtag("playhead_line"):
            return
        w = max(self.winfo_width(), 400)
        cx = (st.cursor_ms - st.view_start_ms) * st.px_per_ms
        if 0 <= cx <= w:
            self.coords("playhead_line", cx, 0, cx,
                        playhead_line_height(False, self.winfo_height()))

    def refresh_playhead_height(self) -> None:
        """播放狀態改變時由 EditorPage 呼叫：即刻重畫正確嘅播放頭高度。"""
        st = self._state
        if getattr(st, "playing", False) and self._full_line_after is not None:
            cancel = getattr(self, "after_cancel", None)
            if callable(cancel):
                try:
                    cancel(self._full_line_after)
                except (ValueError, tk.TclError):
                    pass
            self._full_line_after = None
        self._request_redraw()

    def _refresh_current_line_blocks(self) -> None:
        """換行時只改新／舊行字塊嘅 fill（``follow`` 局部快路徑）。

        全量 ``delete("all")`` + 重建 235 個 item 喺可見視窗會令 Tk 偶發
        ~350ms 卡頓，實測把預覽由 25fps 拖到 14-17fps。
        """
        st = self._state
        new = st.current_line_i
        old = self._shown_current_line
        if old == new or not self._rect_items:
            return
        for rect, item in zip(self._rects, self._rect_items):
            line_i, word_i, char_i = rect[0], rect[1], rect[2]
            if line_i not in (old, new) or line_i >= len(st.lines):
                continue
            words = st.lines[line_i].get("words") or []
            if word_i >= len(words):
                continue
            estimated = bool(words[word_i].get("estimated"))
            fill = (theme.BLOCK_EST_FILL if estimated else
                    theme.BLOCK_FILL if line_i != new else theme.BLOCK_FILL_CURRENT)
            if st.selected == (line_i, word_i, char_i):
                fill = theme.ACCENT_DIM
            self.itemconfigure(item, fill=fill)
        self._shown_current_line = new

    def _scroll_to_line(self, line_i: int) -> None:
        """垂直捲動令當前行 lane 入鏡——**已經入鏡就唔捲**。

        ⚠️ content_h 必須同 _redraw_now 嘅 scrollregion 一致（要計 y_top），
        唔係嘅話 fraction 偏大，跟播會愈捲愈上直至 lane 消失（用戶實測）。
        """
        lines = self._state.lines
        if not lines:
            return
        y_top = self._lanes_y_top()
        content_h = y_top + max(1, len(lines)) * LANE_H
        lane_y = y_top + max(0, line_i) * LANE_H
        view_top = self.yview()[0] * content_h
        view_h = max(1, self.winfo_height() - OVERVIEW_H - y_top)
        # 已入鏡（上下各留一行 buffer）就唔好郁
        if view_top + LANE_H <= lane_y <= view_top + view_h - LANE_H:
            return
        top = max(0.0, min(content_h - view_h, lane_y - y_top - LANE_H * 2))
        self.yview_moveto(top / content_h)

    def set_waveform(self, peaks, duration_ms: int) -> None:
        """音訊載入完成後畀時間軸畫波形背景（§6.6）。"""
        self._peaks = peaks
        self._peaks_duration_ms = duration_ms
        self._request_redraw()

    # ------------------------------------------------------------------
    # 波形
    # ------------------------------------------------------------------

    def _wave_h_for(self, canvas_h: int) -> int:
        """波形**實際**高度：目標 ``WAVE_H``（192），但最少要留一條 lane 畀字幕塊。

        用戶需求 #4 要求波形 +50%，同時時間軸要 -100px（editor）—— 兩者在 1009px
        高嘅視窗下互相爭位，所以呢度用「有幾多食幾多」：先扣刻度 + 概覽 + 一條
        lane，剩落嘅全部畀波形（上限 192）。
        """
        if self._peaks is None or len(self._peaks) == 0:
            return 0
        room = canvas_h - OVERVIEW_H - (RULER_H + 2) - 4 - LANE_H
        return max(MIN_WAVE_H, min(WAVE_H, room))

    def _lanes_y_top(self, canvas_h: int | None = None) -> int:
        """字幕 lane 區嘅頂部 y（有冇波形都計得啱）。"""
        h = self.winfo_height() if canvas_h is None else canvas_h
        y = RULER_H + 2
        wave = self._wave_h_for(h)
        return y + wave + 4 if wave else y

    def waveform_y_top(self) -> int:
        return RULER_H + 2

    def restyle(self) -> None:
        """換主題：畫布底色跟色票，再重畫（所有 item 顏色都係 draw 時讀 theme）。"""
        self.configure(bg=theme.CANVAS_BG, highlightbackground=theme.BORDER)
        self._request_redraw()

    def _request_redraw(self) -> None:
        """R7：拖曳連續重繪用 after debounce（~16ms 一幀）。"""
        if self._redraw_pending:
            return
        self._redraw_pending = True
        self.after(16, self._redraw_now)

    # ------------------------------------------------------------------
    # 繪製
    # ------------------------------------------------------------------

    def _redraw(self) -> None:
        self._redraw_now()

    def _redraw_now(self) -> None:
        self._redraw_pending = False
        self.delete("all")
        st = self._state
        w = max(self.winfo_width(), 400)
        ppm = st.px_per_ms
        view = st.view_start_ms
        lines = st.lines

        # --- 刻度 ---
        interval = nice_tick_interval(ppm, w)
        first = (view // interval) * interval
        t = first
        while True:
            x = (t - view) * ppm
            if x > w:
                break
            if x >= 0:
                sec_total = t // 1000
                label = f"{sec_total // 60}:{sec_total % 60:02d}"
                if interval >= 60_000:
                    label = f"{sec_total // 60}m"
                self.create_line(x, 0, x, RULER_H, fill=theme.BORDER)
                self.create_text(x + 3, 1, text=label, anchor="nw",
                                 fill=theme.FG_DIM, font=(theme.mono_font_family(), 8))
            t += interval

        # --- 波形（§6.6：filled polygon；載入音訊後先有）---
        canvas_h = self.winfo_height()
        y_top = RULER_H + 2
        wave_h = self._wave_h_for(canvas_h)
        if wave_h:
            wy0, wy1 = y_top, y_top + wave_h
            ms_per_bin = self._peaks_duration_ms / len(self._peaks)
            # 每 px 想畫 1 點：bins per px = 1 / (ms_per_bin * ppm)
            step = max(1, int(round(1.0 / (ms_per_bin * ppm))))
            pts_top: list[tuple[float, float]] = []
            pts_bot: list[tuple[float, float]] = []
            for i in range(0, len(self._peaks), step):
                x = (i * ms_per_bin - view) * ppm
                if x < -2:
                    continue
                if x > w + 2:
                    break
                h = max(0.5, float(self._peaks[i]) * (wave_h / 2))
                pts_top.append((x, (wy0 + wy1) / 2 - h))
                pts_bot.append((x, (wy0 + wy1) / 2 + h))
            if len(pts_top) >= 2:
                poly = pts_top + pts_bot[::-1]
                self.create_polygon(poly, fill=theme.WAVE_FILL, outline="", smooth=True)
                self.create_line(pts_top, fill=theme.WAVE_LINE, width=1)
            y_top = wy1 + 4

        # --- 逐字方塊（每行一條 lane；篩選模式只畫有估算字嘅行 §4.4）---
        visible = st.visible_lines()
        indices = [i for i, _ in visible]
        view_lines = [l for _, l in visible]
        # 固定 lane 數 = 畫布容到幾多行（至少 1）；全部句子永遠可見
        lane_area = max(LANE_H, canvas_h - OVERVIEW_H - y_top)
        n_lanes = max(1, int(lane_area // LANE_H))
        self._rects = compute_layout(view_lines, ppm, view, w, y_top,
                                     indices=indices, n_lanes=n_lanes)
        current_line = st.current_line_i
        selected = st.selected
        self._rect_items = []
        for line_i, word_i, char_i, x0, y0, x1, y1, label in self._rects:
            word = st.lines[line_i]["words"][word_i]
            estimated = bool(word.get("estimated"))
            is_sel = selected == (line_i, word_i, char_i)
            # 配色（用戶回報：普通字塊太暗以為冇用）—— 藍灰＝已確認，暗橙＝估算
            if estimated:
                fill = theme.BLOCK_EST_FILL
            else:
                fill = theme.BLOCK_FILL if line_i != current_line \
                    else theme.BLOCK_FILL_CURRENT
            outline = theme.WARNING if estimated else theme.BLOCK_OUTLINE
            width = 1
            if is_sel:
                fill, outline, width = theme.ACCENT_DIM, theme.ACCENT, 2
            self._rect_items.append(self.create_rectangle(
                x0, y0, x1, y1, fill=fill, outline=outline, width=width,
                dash=(2, 2) if estimated else ()))
            # 文字：夠寬先畫（聚合模式 label = 詞/整句）
            if x1 - x0 >= 14:
                self.create_text((x0 + x1) / 2, (y0 + y1) / 2,
                                 text=label,
                                 fill=theme.BLOCK_TEXT, font=(theme.ui_font_family(), 10))
        self._shown_current_line = current_line

        # --- 無字幕區段斜紋（R5）：>3 秒冇行覆蓋嘅 gap ---
        lane_bottom = y_top + n_lanes * LANE_H
        self._draw_gaps(view, ppm, w, y_top, lane_bottom)

        # --- 播放頭 ---
        cx = (st.cursor_ms - view) * ppm
        if 0 <= cx <= w:
            # 播放時只畫刻度區短線（全高 coords() 會拖垮 canvas）；
            # 停播係靜態，回復用戶原本想要嘅全高線，無移動成本。
            line_h = playhead_line_height(getattr(st, "playing", False),
                                          self.winfo_height())
            self.create_line(cx, 0, cx, line_h, fill=theme.ACCENT,
                             width=2, tags=("playhead_line",))
            self.create_polygon(cx - 4, 0, cx + 4, 0, cx, 6, fill=theme.ACCENT,
                                outline="", tags=("playhead_head",))

        # --- 全片概覽（§6.2：藍=視窗）---
        total = max(1, models_total_ms(st))
        oy = self.winfo_height() - OVERVIEW_H
        if oy > y_top:
            self.create_rectangle(0, oy, w, oy + OVERVIEW_H, fill=theme.OVERVIEW_BG,
                                  outline=theme.BORDER)
            vw = max(8, w * (w / ppm) / total)
            vx = w * view / total
            self.create_rectangle(vx, oy + 1, min(w, vx + vw), oy + OVERVIEW_H - 1,
                                  fill=theme.ACCENT_DIM, outline="")
            # 無字幕區段：有歌詞覆蓋嘅時間畫淡色（R5 嘅反面）
            for line in lines:
                x0 = int(line.get("start_ms", 0)) / total * w
                x1 = int(line.get("end_ms", 0)) / total * w
                self.create_rectangle(x0, oy + OVERVIEW_H - 4, max(x1, x0 + 1),
                                      oy + OVERVIEW_H - 2, fill=theme.OVERVIEW_MARK, outline="")
            self._overview_y = oy   # 畀 hit-test 知概覽條範圍（可㩒可拖嚟平移）

        # 固定 lane：scrollregion 鎖死畫布大小 —— 冇垂直捲動
        self.configure(scrollregion=(0, 0, w, self.winfo_height()))

    def _draw_gaps(self, view: int, ppm: float, w: int, y_top: int, y_bottom: int) -> None:
        """無字幕區段斜紋（R5）：>3 秒冇行覆蓋嘅時間段畫灰斜紋。"""
        st = self._state
        lines = st.lines
        if not lines or y_bottom <= y_top:
            return
        spans = sorted((int(l.get("start_ms", 0)), int(l.get("end_ms", 0))) for l in lines)
        gaps: list[tuple[int, int]] = []
        prev_end = 0
        for start, end in spans:
            if start - prev_end > 3000:
                gaps.append((prev_end, start))
            prev_end = max(prev_end, end)
        for g0, g1 in gaps:
            x0 = (g0 - view) * ppm
            x1 = (g1 - view) * ppm
            if x1 < 0 or x0 > w:
                continue
            x0, x1 = max(0, x0), min(w, x1)
            if x1 - x0 < 6:
                continue
            self.create_rectangle(x0, y_top, x1, y_bottom, fill=theme.GAP_FILL,
                                  outline=theme.BORDER, stipple="gray50")
            self.create_line(x0, y_bottom, x1, y_top, fill=theme.GAP_LINE)
            if x1 - x0 > 90:
                self.create_text((x0 + x1) / 2, (y_top + y_bottom) / 2,
                                 text="無字幕區段", fill=theme.FG_DIM,
                                 font=(theme.ui_font_family(), 9))

    # ------------------------------------------------------------------
    # 互動
    # ------------------------------------------------------------------

    def _on_press(self, event) -> None:
        st = self._state
        # 概覽條（底部藍色）＝可㩒／拖曳平移（用戶回報：放大後卷軸移唔返左）
        if event.y >= getattr(self, "_overview_y", 10 ** 9):
            self._drag = {"mode": "oview"}
            self._center_view_at(event.x)
            return
        mode, ref = hit_test(self._rects, event.x, event.y)
        st = self._state
        if mode == "empty":
            ms = ms_at_x(event.x, st.px_per_ms, st.view_start_ms)
            st.set_cursor(ms)
            if self._on_seek:
                self._on_seek(ms)
            # 空白處：按住拖曳 = 連續 scrub（2026-11-17：原本橫向拖 >4px 會
            # 轉做「框選範圍新增歌詞行」，該功能已移除，還原為單純拖拉定位）
            self._drag = {"mode": "scrub", "x": event.x}
            return
        line_i, word_i, char_i = ref
        st.set_selection(ref)
        line = st.lines[line_i]
        word = line["words"][word_i]
        char = word["chars"][char_i]
        self._drag = {
            "mode": mode, "ref": ref, "x": event.x,
            "orig_char": (int(char["begin_ms"]), int(char["end_ms"])),
            "orig_word_chars": [(int(c["begin_ms"]), int(c["end_ms"])) for c in word["chars"]],
            # 拖曳中 _on_motion 會直接清 estimated（繞過 command）；release 時
            # 要先還原成這個原值，否則 undo 之後旗標永久消失（UI-S6）。
            "orig_estimated": bool(word.get("estimated", False)),
        }

    def _center_view_at(self, x: float) -> None:
        """概覽條互動：將視窗中心移去 x 對應嘅時間（用戶需求 #2）。"""
        st = self._state
        w = max(self.winfo_width(), 100)
        total = max(1, models_total_ms(st))
        ms = x / w * total
        view_span = w / st.px_per_ms
        st.view_start_ms = int(max(0, min(ms - view_span / 2, max(0, total - view_span))))
        st.notify("pan")

    def _on_motion(self, event) -> None:
        drag = self._drag
        if not drag:
            return
        st = self._state
        ppm = st.px_per_ms
        if drag["mode"] == "oview":
            self._center_view_at(event.x)
            return
        if drag["mode"] == "scrub":
            ms = ms_at_x(event.x, ppm, st.view_start_ms)
            st.set_cursor(ms)
            if self._on_seek:
                self._on_seek(ms)
            return
        delta_ms = int((event.x - drag["x"]) / ppm)
        line_i, word_i, char_i = drag["ref"]
        line = st.lines[line_i]
        word = line["words"][word_i]
        char = word["chars"][char_i]
        if drag["mode"] == "body":
            # C3：拖 word 本體 = 平移 word 內所有 char
            for c, (b, e) in zip(word["chars"], drag["orig_word_chars"]):
                c["begin_ms"], c["end_ms"] = b + delta_ms, e + delta_ms
            word["begin_ms"], word["end_ms"] = word["chars"][0]["begin_ms"], word["chars"][-1]["end_ms"]
        elif drag["mode"] == "left":
            b0, e0 = drag["orig_char"]
            char["begin_ms"] = min(max(0, b0 + delta_ms), e0 - 1)
        elif drag["mode"] == "right":
            b0, e0 = drag["orig_char"]
            char["end_ms"] = max(e0 + delta_ms, b0 + 1)
        word["begin_ms"], word["end_ms"] = word["chars"][0]["begin_ms"], word["chars"][-1]["end_ms"]
        # 拖曳中已經算改過 → 清 estimated（最終由 command N7 收尾）
        word["estimated"] = False
        self._request_redraw()

    def _on_release(self, event) -> None:
        drag = self._drag
        self._drag = None
        if not drag:
            return
        st = self._state
        if drag["mode"] in ("scrub", "oview"):
            return
        if drag["mode"] in ("body", "left", "right"):
            line_i, word_i, char_i = drag["ref"]
            word = st.lines[line_i]["words"][word_i]
            char = word["chars"][char_i]
            new = (int(char["begin_ms"]), int(char["end_ms"]))
            # _on_motion 拖曳期間直接寫過 word["estimated"]=False（繞過
            # command）；push 之前必須還原，否則 command 首次 apply 會把
            # False 當成原值，undo 之後「估算字」旗標永久消失（UI-S6）。
            word["estimated"] = drag.get("orig_estimated", False)
            if drag["mode"] == "body":
                # command 記 word 級平移
                from ..commands import SetWordShift
                cmd = SetWordShift(line_i, word_i, new[0] - drag["orig_char"][0],
                                   drag["orig_word_chars"])
                # SetWordShift.apply 會由 originals 重算 —— 先還原再 push
                for c, (b, e) in zip(st.lines[line_i]["words"][word_i]["chars"],
                                     drag["orig_word_chars"]):
                    c["begin_ms"], c["end_ms"] = b, e
                st.lines[line_i]["words"][word_i]["begin_ms"] = \
                    st.lines[line_i]["words"][word_i]["chars"][0]["begin_ms"]
                st.lines[line_i]["words"][word_i]["end_ms"] = \
                    st.lines[line_i]["words"][word_i]["chars"][-1]["end_ms"]
                st.push(cmd)
            else:
                from ..commands import SetCharTiming
                old = drag["orig_char"]
                if new != old:
                    st.push(SetCharTiming(line_i, word_i, char_i, old, new))
                else:
                    st.notify("edit")
            if self._on_drag_done:
                self._on_drag_done()

    def _on_wheel(self, event) -> None:
        st = self._state
        if event.state & 0x0001:      # Shift = 水平捲動
            delta = -int(event.delta / 120) * 200 / st.px_per_ms
            st.view_start_ms = max(0, int(st.view_start_ms + delta))
            st.notify("pan")
        else:
            anchor = ms_at_x(event.x if event.x > 0 else self.winfo_width() / 2,
                             st.px_per_ms, st.view_start_ms)
            st.zoom(1 if event.delta > 0 else -1, anchor_ms=anchor)


def models_total_ms(state) -> int:
    from ..models import total_duration_ms
    return max(1, total_duration_ms(state.doc))
