# -*- coding: utf-8 -*-
"""pages.editor — 字幕編輯器（計劃書 §6；版面依據 docs/線框圖/02_編輯器.html）。

C1 雙軌：上歌詞樹（Treeview）／下 Canvas 時間軸／右逐字微調精確 ms —— 三者雙向同步，
全部由 EditorState 單一數據源推導（R22）。
音訊（commit 6）／大 preview 窗（commit 7）／估算字功能（commit 8）／燒錄（commit 9）逐步填入。
"""

from __future__ import annotations

import logging
import subprocess
import threading
import time
import tkinter as tk
import tkinter.filedialog as filedialog
import tkinter.messagebox as messagebox
from pathlib import Path

import ttkbootstrap as ttkb

from .. import models, settings, state, theme, timefmt
from ..uicall import ui_call
from ..commands import (DeleteChar, DeleteLine, InsertCharAfter, InsertCharBefore,
                        InsertWord, MergeLines, NudgeChars, RedistributeSpan, RepairLine,
                        SetCharText, SetCharTiming, SetCharTimingRipple, SetLineText,
                        SplitLine)
from ..widgets.lyric_tree import LyricTree
from ..widgets.progress import QueueLogHandler
from ..widgets.timeline import TimelineCanvas
from ..widgets.time_spinbox import TimeSpinbox
from ..widgets.tooltip import Tooltip

FETCH_MS = 100      # ←→ 游標步長
FINE_MS = 10        # Shift ←→
FRAME_MS = 17       # Ctrl ←→ ≈ 1 帧 @60fps

#: 播放游標輪詢間隔（ms）。原本固定 ``after(30)``，但 `after` 係「30ms 之後才
#: 排」，唔會扣返 callback 自己用咗嘅時間：實測每個 tick 約 16ms（PIL 縮放 +
#: Tk 重畫），實際間隔變成 ~40ms，30fps 片只出到 24–26fps。
#: 改為 20ms 並按 deadline 排程：重複幀直接命中 `_frame_photo_cache`，成本近零，
#: 但每次真換幀都一定捉得到（30fps 內容 → 30 次不同幀／秒）。
POLL_INTERVAL_MS = 20


def next_poll(now: float, due: float,
              interval_ms: int = POLL_INTERVAL_MS) -> tuple[int, float]:
    """計算下一次輪詢的延遲（deadline 式，非固定 ``after``）。

    ``after(30)`` 的問題是「30ms **之後**」才排，callback 自己用掉的 16ms 不會
    被扣回，實際間隔變成 ~46ms。改為固定節奏：每次記住本次 tick 的預定起始
    時間 ``due``，下一次就排 ``due + interval``，於是 callback 越快，等待越長，
    平均間隔恆定在 ``interval_ms``。

    Args:
        now: 現在時間（``time.monotonic()`` 秒）。
        due: 今次 tick 的預定起始時間；``0`` 或位於未來代表首次／被重設。
        interval_ms: 目標間隔（ms）。

    Returns:
        ``(delay_ms, next_due)``；``delay_ms`` 永遠 >= 1，避免 0ms 忙等。
    """
    interval = interval_ms / 1000.0
    if due <= 0 or due > now:
        due = now
    next_start = due + interval
    if next_start <= now:        # 落後（工作超過間隔）：由現在重新起算，唔追債
        next_start = now + interval
    return max(1, int(round((next_start - now) * 1000))), next_start

PREVIEW_EXTRA_H = 80    # 用戶需求：影片預覽窗格 +80px（時間軸相應 -80px）→ 波形 192 擠得落
MIN_TIMELINE_H = 200    # 時間軸最少高度：再縮就見唔到波形 + 字幕塊
LEFT_W = 386            # 左欄闊度：歌詞樹 5 欄 370 + scrollbar 8 + 邊框/內距 8

LOGGER = logging.getLogger("karaoke.ui.editor")


class EditorPage(ttkb.Frame):
    """字幕編輯器。"""

    def __init__(self, master) -> None:
        super().__init__(master, bootstyle="light")
        self._state = state.EditorState()
        self._audio = None          # commit 6
        self._audio_note = ""
        self._thumbs = None         # commit 7
        # §2.4：游標輪詢鏈只准有一條。以前每次 _on_audio_ready 都叫一次
        # _poll_position()，而該方法尾又自我重排 → 開 3 個檔就有 3 條
        # 永不停止的 30ms 鏈，每條都觸發全量重繪（CPU 白燒、越用越卡）。
        self._polling = False
        #: 下一個輪詢 deadline（``time.monotonic()`` 秒）；0 = 未排程。
        self._poll_due = 0.0
        self._edit_target_i = None  # inline 修改歌詞目標行
        # ▲▼ 連撳合併 undo 用：記住上一個 timing command、目標字、時間戳
        self._spin_cmd: SetCharTiming | None = None
        self._spin_sel: tuple[int, int, int] | None = None
        self._spin_at = 0.0

        self._build_toolbar()
        body = ttkb.Frame(self, bootstyle="light")
        body.pack(fill="both", expand=True, pady=(theme.SPACE, 0))

        # --- 左欄：歌詞樹 + 逐字微調 ---
        # 用戶需求：歌詞樹 5 欄總寬 = 370px → 欄寬要 370，加埋垂直 scrollbar(8)、
        # LabelFrame 邊框(4)、內距(4) = LEFT_W 386，先可以一欄都唔裁。
        self._left = left = ttkb.Frame(body, bootstyle="light", width=LEFT_W)
        left.pack(side="left", fill="y", padx=(0, theme.SPACE))
        left.pack_propagate(False)

        # ⚠️ 逐字微調**必須先 pack**（side="bottom"）—— pack 係按加入次序分配
        # 空間：先 pack 嘅 widget 先攞夠自己需要的高度，最後嗰個唔夠位就被裁。
        # 之前微調面板 pack 喺歌詞樹之後，加多兩行掣之後 reqheight 370px > 剩餘
        # 319px，成行「✂ 斷句 ／ ＋ 插字 ／ ↻ 重劃」連提示列**完全冇顯示**
        # （實測 winfo_ismapped()=0）—— 同用戶 2026-10 回報「冇確定掣」同一個坑。
        self._build_finetune(left)

        tree_box = ttkb.LabelFrame(left, text="歌詞樹", bootstyle="light")
        tree_box.pack(fill="both", expand=True)
        self._tree = LyricTree(tree_box, self._state,
                               on_play_line=self._play_line,
                               on_insert_line_at=self._insert_line_at,
                               on_delete_line=self._delete_line,
                               on_edit_line=self._edit_selected_line)
        self._tree.pack(fill="both", expand=True, padx=2, pady=2)

        row = ttkb.Frame(left, bootstyle="light")
        row.pack(fill="x", pady=(2, 0))
        ttkb.Button(row, text="✏ 修改", bootstyle="secondary", takefocus=False,
                    command=self._edit_selected_line).pack(side="left", padx=(0, 2))
        # 2026-11-11：歌詞樹「斷句」同逐字微調「斷句」重複 → 移除，改為前後插新行
        b_before_line = ttkb.Button(row, text="+ 此行前", bootstyle="secondary",
                                    takefocus=False,
                                    command=lambda: self._new_line_relative(-1))
        b_before_line.pack(side="left", padx=2)
        Tooltip(b_before_line, "喺目前句子**之前**插入新歌詞行（時間自動塞入前面空隙）")
        b_after_line = ttkb.Button(row, text="+ 此行後", bootstyle="secondary",
                                   takefocus=False,
                                   command=lambda: self._new_line_relative(+1))
        b_after_line.pack(side="left", padx=2)
        Tooltip(b_after_line, "喺目前句子**之後**插入新歌詞行（時間自動塞入後面空隙）")
        ttkb.Button(row, text="🔗 合併", bootstyle="secondary", takefocus=False,
                    command=self._merge_selected).pack(side="left", padx=2)
        ttkb.Button(row, text="🗑 刪行", bootstyle="secondary", takefocus=False,
                    command=self._delete_line).pack(side="left", padx=2)

        # --- 可拖曳分隔條（用戶需求 #2）：調整左欄（歌詞樹/逐字微調）闊度 ---
        self._left_w = LEFT_W
        self._left_sep = tk.Canvas(body, width=5, bg=theme.BG_HOVER,
                                   highlightthickness=0, cursor="sb_h_double_arrow")
        self._left_sep._theme_token = "BG_HOVER"   # 換主題時 _restyle_tree 用
        self._left_sep.pack(side="left", fill="y")
        self._left_sep.bind("<Button-1>", self._on_leftsep_press)
        self._left_sep.bind("<B1-Motion>", self._on_leftsep_drag)

        # --- inline 修改歌詞列（用戶回報彈窗「確定」兩次都冇生效 → 改 inline，
        #     冇 grab/focus 陷阱；Enter 套用 / Esc 取消）---
        self._edit_frame = ttkb.LabelFrame(left, text="修改歌詞", bootstyle="light")
        erow = ttkb.Frame(self._edit_frame, bootstyle="light")
        erow.pack(fill="x", padx=theme.SPACE, pady=(theme.SPACE, 2))
        self._edit_line_label = ttkb.Label(erow, text="第 -- 行", width=8,
                                           bootstyle="secondary")
        self._edit_line_label.pack(side="left")
        self._edit_line_var = tk.StringVar()
        self._edit_entry = ttkb.Entry(self._edit_frame, textvariable=self._edit_line_var)
        self._edit_entry.pack(fill="x", padx=theme.SPACE)
        self._edit_entry.bind("<Return>", lambda _e: self._apply_line_edit())
        self._edit_entry.bind("<Escape>", lambda _e: self._hide_line_edit())
        ebtns = ttkb.Frame(self._edit_frame, bootstyle="light")
        ebtns.pack(fill="x", padx=theme.SPACE, pady=(2, theme.SPACE))
        self._apply_btn = ttkb.Button(ebtns, text="✓ 套用 (Enter)",
                                      bootstyle=theme.ACCENT, takefocus=False,
                                      command=self._apply_line_edit)
        self._apply_btn.pack(side="right", padx=2)
        ttkb.Button(ebtns, text="取消 (Esc)", bootstyle="secondary", takefocus=False,
                    command=self._hide_line_edit).pack(side="right")
        # 預設收埋；pack 時用 after=self._ft_box 插喺逐字微調**上面**

        # --- inline 插字 / 新增歌詞行列（用戶回報 _ask_text 彈窗冇生效 →
        #     同「修改歌詞」一樣改 inline，徹底鏟走 Toplevel 焦點陷阱）---
        self._ask_mode: str | None = None      # "char" | "char_after" | "line" | None
        self._ask_ref: tuple[int, int, int] | None = None
        #: 新增行用嘅 (start_ms, end_ms, at_line_i)；由 _show_add_line_bar 計算
        self._ask_span: tuple[int, int, int | None] | None = None
        self._ask_frame = ttkb.LabelFrame(left, text="插入", bootstyle="light")
        arow = ttkb.Frame(self._ask_frame, bootstyle="light")
        arow.pack(fill="x", padx=theme.SPACE, pady=(theme.SPACE, 2))
        self._ask_label = ttkb.Label(arow, text="", bootstyle="secondary")
        self._ask_label.pack(side="left")
        self._ask_var = tk.StringVar()
        self._ask_entry = ttkb.Entry(self._ask_frame, textvariable=self._ask_var)
        self._ask_entry.pack(fill="x", padx=theme.SPACE)
        self._ask_entry.bind("<Return>", lambda _e: self._apply_ask())
        self._ask_entry.bind("<Escape>", lambda _e: self._hide_ask())
        self._ask_ok_btn = ttkb.Button(self._ask_frame, text="✓ 確定 (Enter)",
                                       bootstyle=theme.ACCENT, takefocus=False,
                                       command=self._apply_ask)
        self._ask_ok_btn.pack(side="right", padx=(2, theme.SPACE),
                              pady=(2, theme.SPACE))
        ttkb.Button(self._ask_frame, text="取消 (Esc)", bootstyle="secondary",
                    takefocus=False, command=self._hide_ask) \
            .pack(side="right", pady=(2, theme.SPACE))
        # 預設收埋；pack 時用 after=self._ft_box 插喺逐字微調**上面**

        # --- 右欄：大 preview 窗 + 可拖曳分隔條 + 時間軸 ---
        self._right = ttkb.Frame(body, bootstyle="light")
        self._right.pack(side="left", fill="both", expand=True)

        self._preview_slot = ttkb.LabelFrame(self._right, text="影片預覽", bootstyle="light")
        from ..widgets.preview import PreviewPane
        self._preview = PreviewPane(self._preview_slot, self._state, on_seek=self._on_seek,
                                    on_video_changed=self._on_video_changed)
        self._preview.pack(fill="both", expand=True, padx=2, pady=2)

        # 可拖曳分隔條（§6.7.2：預覽 30%–75%；V17）
        self._separator = tk.Canvas(self._right, height=8, bg=theme.BG_HOVER,
                                    highlightthickness=0, cursor="sb_v_double_arrow")
        self._separator._theme_token = "BG_HOVER"   # 換主題時 _restyle_tree 用
        self._separator.bind("<Button-1>", self._on_separator_press)
        self._separator.bind("<B1-Motion>", self._on_separator_drag)

        # 用戶需求 #4：時間軸要讓 100px 出嚟 → 圖例由獨立一行搬上 LabelFrame 標題
        # （原本獨立一行食 ~20px 垂直空間；搬上標題後零成本，訊息一樣睇得到）
        self._tl_box = ttkb.LabelFrame(
            self._right,
            text="時間軸 · 波形　字塊＝逐字時間（拖曳校）｜橙虛線＝估算字｜藍＝波形",
            bootstyle="light")
        self._timeline = TimelineCanvas(self._tl_box, self._state, on_seek=self._on_seek)
        # 縮放掣移入時間軸區域（用戶需求 #2）：同一行放 🔍－/🔍＋ + 水平捲軸
        zoombar = ttkb.Frame(self._tl_box, bootstyle="light")
        zoombar.pack(side="bottom", fill="x")
        ttkb.Button(zoombar, text="🔍－", width=3, bootstyle="secondary", takefocus=False,
                    command=lambda: self._state.zoom(-1)).pack(side="left", padx=(2, 1))
        ttkb.Button(zoombar, text="🔍＋", width=3, bootstyle="secondary", takefocus=False,
                    command=lambda: self._state.zoom(+1)).pack(side="left", padx=(1, 2))
        # 用戶需求：水平平移 slider 拆走 —— 底部概覽條（可拖）＋ Shift+滾輪
        # 已經做到同一件事，兩套控制容易混淆。呢度只留一句提示。
        ttkb.Label(zoombar,
                   text="拖底部藍色概覽條，或用 Shift + 滾輪左右平移；滾輪縮放",
                   bootstyle="secondary", font=(theme.ui_font_family(), 8)) \
            .pack(side="left", padx=(8, 0))
        self._timeline.pack(fill="both", expand=True, padx=2, pady=2)
        # 開檔後 fit（用戶需求 #3）：timeline 真正 layout 好（<Configure>，w>100）先量得準
        self._timeline.bind("<Configure>", lambda _e: self._zoom_fit_once())

        # 預覽窗格高度（px）——用戶需求 #3：由「比例制」改「像素制」，
        # 舊比例 0.55 × 右欄高 + 100px（-1 = 未量度，等 <Configure> 有高度先算）
        self._preview_ratio = 0.55
        self._preview_h = -1
        self._right.bind("<Configure>", lambda _e: self._relayout_right())
        self._relayout_right()

        # --- 狀態列 ---
        self._build_statusbar()

        self._state.add_observer(self._on_state_change)

    # ------------------------------------------------------------------
    # 工具列
    # ------------------------------------------------------------------

    def _build_toolbar(self) -> None:
        bar = ttkb.Frame(self, height=theme.TOOLBAR_H, bootstyle="light")
        bar.pack(fill="x")
        self._save_btn = ttkb.Button(bar, text="💾 儲存", bootstyle="secondary",
                                     takefocus=False, command=self.save)
        self._save_btn.pack(side="left", padx=(0, 2))
        self._burn_btn = ttkb.Button(bar, text="🔥 燒錄", bootstyle=theme.ACCENT,
                                     takefocus=False, command=self._burn)
        self._burn_btn.pack(side="left", padx=2)
        # ↶/↷ glyph JhengHei UI 冇 → 專屬 style 用 Segoe UI Symbol
        # （ttk Button 唔收 font 選項，要 style.configure）
        self._symbol_styles()
        self._undo_btn = ttkb.Button(bar, text="↶", width=3, takefocus=False,
                                     command=self.undo, style="Symbol.TButton")
        self._undo_btn.pack(side="left", padx=2)
        self._redo_btn = ttkb.Button(bar, text="↷", width=3, takefocus=False,
                                     command=self.redo, style="Symbol.TButton")
        self._redo_btn.pack(side="left", padx=2)
        # 用戶需求：↶/↷ 係純圖示，唔講明就唔知係 undo/redo（亦唔知做過乜）
        Tooltip(self._undo_btn, self._undo_hint)
        Tooltip(self._redo_btn, self._redo_hint)
        Tooltip(self._save_btn, "儲存 timings.json（Ctrl+S）")
        Tooltip(self._burn_btn, "依主頁樣式燒錄成 mp4（可換成自備的純音樂 MV）")

        ttkb.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=6)
        self._btn_home = ttkb.Button(bar, text="⏮", width=3, bootstyle="secondary",
                                     takefocus=False, command=lambda: self._jump_line(-1))
        self._btn_home.pack(side="left", padx=2)
        self._play_btn = ttkb.Button(bar, text="▶", width=3, bootstyle="secondary",
                                     takefocus=False, command=self._toggle_play)
        self._play_btn.pack(side="left", padx=2)
        ttkb.Button(bar, text="⏭", width=3, bootstyle="secondary", takefocus=False,
                    command=lambda: self._jump_line(+1)).pack(side="left", padx=2)
        self._replay_btn = ttkb.Button(bar, text="重播3秒", bootstyle="secondary",
                                       takefocus=False, command=self._replay_3s)
        self._replay_btn.pack(side="left", padx=2)

        ttkb.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=6)
        self._est_on = tk.BooleanVar(value=False)
        self._est_chip = ttkb.Checkbutton(bar, text="只顯示估算字", variable=self._est_on,
                                          bootstyle="primary-round-toggle",
                                          command=self._toggle_est_filter)
        self._est_chip.pack(side="left", padx=2)
        self._overlay_on = tk.BooleanVar(value=True)
        self._overlay_chip = ttkb.Checkbutton(
            bar, text="字幕疊圖", variable=self._overlay_on,
            bootstyle="primary-round-toggle", command=self._toggle_overlay)
        self._overlay_chip.pack(side="left", padx=2)
        ttkb.Button(bar, text="🎨", width=3, bootstyle="secondary", takefocus=False,
                    command=self._edit_style).pack(side="left", padx=2)
        # （時間軸縮放掣已移入時間軸區域，用戶需求 #2）

        self._time_var = tk.StringVar(value="00:00.000 / 00:00.000")
        ttkb.Label(bar, textvariable=self._time_var, bootstyle="info",
                   font=(theme.mono_font_family(), 11)).pack(side="right", padx=theme.SPACE)

    def _symbol_styles(self) -> None:
        """↶/↷ 專屬 style：Segoe UI Symbol 字型 + 跟 secondary 按鈕配色。

        顏色照抄 ``secondary.TButton``（同旁邊嘅 💾/🔥 一致）；換主題後要重跑，
        所以抽成獨立方法（``restyle`` 會再叫一次）。
        """
        _s = ttkb.Style()

        def _lk(opt: str, fallback: str) -> str:
            try:
                return _s.lookup("secondary.TButton", opt) or fallback
            except Exception:      # noqa: BLE001
                return fallback

        sec_bg, sec_fg = _lk("background", theme.BG_HOVER), _lk("foreground", theme.FG_MAIN)
        sec_bd = _lk("bordercolor", theme.BORDER)
        _s.configure("Symbol.TButton", font=("Segoe UI Symbol", 12),
                     background=sec_bg, foreground=sec_fg,
                     bordercolor=sec_bd, lightcolor=sec_bg,
                     darkcolor=sec_bg, relief="flat", padding=(4, 2))
        # disabled 狀態唔可以用近底色（掣會「消失」）；同底色一樣灰 + 淡字
        _s.map("Symbol.TButton",
               background=[("active", theme.BG_HOVER), ("disabled", sec_bg)],
               foreground=[("disabled", theme.FG_DIMMER)])

    def restyle(self) -> None:
        """換主題後重設自訂 style 與 tag 色（ttk 控件本身會跟 style 自動變）。"""
        self._symbol_styles()
        self._ft_tree.tag_configure("estimated", foreground=theme.WARNING)
        for spin in (getattr(self, "_begin_spin", None), getattr(self, "_end_spin", None)):
            if spin is not None:
                spin.restyle()      # Canvas 箭頭唔會跟 ttk style 自動變色
        for btn in (self._burn_btn, getattr(self, "_apply_btn", None),
                    getattr(self, "_ask_ok_btn", None)):
            if btn is None:
                continue
            try:
                btn.configure(bootstyle=theme.ACCENT)
            except Exception:      # noqa: BLE001
                pass


    def _build_statusbar(self) -> None:
        bar = ttkb.Frame(self, bootstyle="light")
        bar.pack(fill="x", pady=(2, 0))
        self._status_var = tk.StringVar(value="未開檔")
        ttkb.Label(bar, textvariable=self._status_var, bootstyle="secondary",
                   font=(theme.mono_font_family(), 9)).pack(side="left", padx=theme.SPACE)

    # ------------------------------------------------------------------
    # 逐字微調面板（§6.3）
    # ------------------------------------------------------------------

    def _build_finetune(self, parent) -> None:
        self._ft_box = box = ttkb.LabelFrame(parent, text="逐字微調", bootstyle="light")
        # side="bottom"：先 pack（喺歌詞樹之前）攞夠自己需要的高度，歌詞樹
        # 之後 pack 用 expand 食剩餘空間。倒過來做的話，面板底部兩行掣會被裁。
        box.pack(side="bottom", fill="x", pady=(theme.SPACE, 0))

        mono = theme.mono_font_family()
        # selectmode="extended"：⊞ 均分 / ± 平移要**跨字多選**。AI 漏詞通常係
        # 連續幾個字（例如「那裡保證何時能突破」8 個字），逐個改等於冇工具。
        self._ft_tree = ttkb.Treeview(box, columns=("ch", "word", "begin", "end"),
                                      show="headings", height=6, bootstyle="light",
                                      selectmode="extended")
        # 用戶需求：**「詞」要靠左對齊** —— 之前只設 column anchor="w"，但標題
        # 仍然置中，結果「詞」字浮喺右邊同下面嘅詞語對唔上，讀起上嚟唔知邊欄
        # 打邊欄。而家 heading 同 cell 用**同一個 anchor**，四欄一致。
        # begin/end 由 64 → 84px：時間碼「3:41.995」比裸 ms「221995」長兩個字，
        # 唔加闊最後一位會被裁（2026-11-03）。
        for key, label, width, anchor, stretch in (
                ("ch", "字", 30, "center", False),
                ("word", "詞", 104, "w", True),
                ("begin", "開始", 84, "e", False),
                ("end", "結束", 84, "e", True)):
            self._ft_tree.heading(key, text=label, anchor=anchor)
            self._ft_tree.column(key, width=width, anchor=anchor, stretch=stretch)
        self._ft_tree.tag_configure("estimated", foreground=theme.WARNING)
        self._ft_tree.pack(fill="both", expand=True, padx=2, pady=2)
        self._ft_tree.bind("<<TreeviewSelect>>", self._on_ft_select)
        self._ft_syncing = False   # 防 selection_set ↔ <<TreeviewSelect>> 無限循環

        # 時間欄改時間碼（用戶回報：純毫秒唔人性化，唔知個字喺曲中第幾分幾秒）。
        # Entry 而唔係 Spinbox：時間碼冇「加一格」的語意，用 ± 掣平移更直接。
        row = ttkb.Frame(box, bootstyle="light")
        row.pack(fill="x", padx=2, pady=2)
        ttkb.Label(row, text="開始", bootstyle="secondary",
                   font=(mono, 9)).pack(side="left")
        self._begin_var = tk.StringVar(value="—")
        # ▲▼ 用自繪箭頭（TimeSpinbox）：ttk.Spinbox 對「3:41.995」加減會靜靜
        # 咁唔郁 —— 有箭頭但撳咗冇反應，比冇箭頭更難察覺。
        self._begin_spin = TimeSpinbox(
            row, textvariable=self._begin_var, width=10,
            on_step=lambda ms: self._spin_edge("begin", ms))
        self._begin_spin.pack(side="left", padx=(2, theme.SPACE))
        self._begin_entry = self._begin_spin.entry
        ttkb.Label(row, text="結束", bootstyle="secondary",
                   font=(mono, 9)).pack(side="left")
        self._end_var = tk.StringVar(value="—")
        self._end_spin = TimeSpinbox(
            row, textvariable=self._end_var, width=10,
            on_step=lambda ms: self._spin_edge("end", ms))
        self._end_spin.pack(side="left", padx=2)
        self._end_entry = self._end_spin.entry
        for entry in (self._begin_entry, self._end_entry):
            entry.bind("<Return>", lambda _e: self._apply_ft())
            entry.bind("<Escape>", lambda _e: self._sync_ft_spinboxes())
        for spin, name in ((self._begin_spin, "開始"), (self._end_spin, "結束")):
            Tooltip(spin,
                    f"{name}：接受 3:41.995 / 3:41 / 221.995（秒）/ 221995（毫秒）。"
                    f"▲▼ 每次 ±10ms，即時生效（連撳合併成一個 undo 步驟）")
        # ⚠️ 套用掣原本喺呢行尾——左欄 260px 唔夠闊，被裁出畫面外（用戶實測
        # 「冇確定掣」）。搬落 row2 頭，同斷句/插入字並排。

        nudge = ttkb.Frame(box, bootstyle="light")
        nudge.pack(fill="x", padx=2, pady=(0, 2))
        ttkb.Label(nudge, text="平移", bootstyle="secondary",
                   font=(mono, 8)).pack(side="left", padx=(0, 2))
        for label, delta in (("-100", -100), ("-10", -10), ("+10", 10), ("+100", 100)):
            btn = ttkb.Button(nudge, text=label, width=4, bootstyle="secondary",
                              takefocus=False, command=lambda d=delta: self._nudge(d))
            btn.pack(side="left", padx=1)
            Tooltip(btn, f"選取字整體平移 {delta:+d} ms（字距不變）")
        # 連動順延（ADR-026 補記）：改一個字撞到鄰字時，是否自動把整段推開？
        # 預設**關** —— 音軌係事實，字幕只係描述；默默改掉已用耳對好的字
        # 比「要自己再撳一下」危險得多。需要時開，設定會記住。
        self._ripple_var = tk.BooleanVar(value=bool(settings.load().get("ripple_edit")))
        self._ripple_cb = ttkb.Checkbutton(nudge, text="連動",
                                           variable=self._ripple_var,
                                           bootstyle="secondary", takefocus=False,
                                           command=self._on_ripple_toggle)
        self._ripple_cb.pack(side="right", padx=(2, 0))
        Tooltip(self._ripple_cb,
                "連動順延：改一個字的開始／結束時間撞到旁邊的字時，自動把後面"
                "（或前面）整段推開，字距不變。預設關閉。")

        row2 = ttkb.Frame(box, bootstyle="light")
        row2.pack(fill="x", padx=2, pady=(0, 2))
        ttkb.Button(row2, text="✓ 確定", bootstyle="secondary", takefocus=False,
                    command=self._apply_ft).pack(side="left", padx=(0, 2))
        b_split = ttkb.Button(row2, text="⊞ 均分", bootstyle="secondary",
                              takefocus=False,
                              command=lambda: self._redistribute(keep_ends=True))
        b_split.pack(side="left", padx=2)
        Tooltip(b_split, "選 3 個字以上：保留首末字，中間平均攤（你已對好兩個錨）")
        b_full = ttkb.Button(row2, text="⊞ 全段", bootstyle="secondary",
                             takefocus=False,
                             command=lambda: self._redistribute(keep_ends=False))
        b_full.pack(side="left", padx=2)
        Tooltip(b_full, "選 2 個字以上：由首字開始到末字結束，全部重攤（漏字用）")
        b_fix = ttkb.Button(row2, text="✚ 修補", bootstyle="secondary",
                            takefocus=False, command=self._repair_line)
        b_fix.pack(side="left", padx=2)
        Tooltip(b_fix, "自動偵測本行時長崩壞（一堆短字 + 一個超長字）並重攤")
        b_resp = ttkb.Button(row2, text="↻ 重劃", bootstyle="secondary",
                             takefocus=False,
                             command=self._respawn_selected_word)
        b_resp.pack(side="left", padx=2)
        Tooltip(b_resp, "選中詞內部逐字時間按字數重新平均（清 estimated 旗標）")

        row3 = ttkb.Frame(box, bootstyle="light")
        row3.pack(fill="x", padx=2, pady=(0, 2))
        b_split3 = ttkb.Button(row3, text="✂ 斷句", bootstyle="secondary", takefocus=False,
                               command=self._split_at_word)
        b_split3.pack(side="left", padx=(0, 2))
        Tooltip(b_split3, "喺選中字之後斷成新一行（可以切穿一個詞）")
        b_edit3 = ttkb.Button(row3, text="✏ 修改", bootstyle="secondary", takefocus=False,
                              command=self._edit_char)
        b_edit3.pack(side="left", padx=2)
        Tooltip(b_edit3, "修改**選中嗰一個字**的文字（唔係改整句；要改整句用歌詞樹「✏ 修改」）")
        b_del3 = ttkb.Button(row3, text="✕ 刪字", bootstyle="secondary", takefocus=False,
                             command=self._delete_char)
        b_del3.pack(side="left", padx=2)
        Tooltip(b_del3, "刪除選中的**一個字**；行只剩一個字時請用歌詞樹「🗑 刪行」")
        b_before = ttkb.Button(row3, text="+字前", bootstyle="secondary",
                               takefocus=False, command=self._insert_char)
        b_before.pack(side="left", padx=2)
        Tooltip(b_before, "新字插喺選中字**前面**（長度 = 主頁「插字時長」，預設 100ms）")
        b_after = ttkb.Button(row3, text="+字後", bootstyle="secondary",
                              takefocus=False, command=self._append_char)
        b_after.pack(side="left", padx=2)
        Tooltip(b_after,
                "新字插喺選中字**後面**；冇選中就加喺當前行尾"
                "（行尾加字：選最後一個字最穩）")

        # 最後一次操作的人話回饋（「已均分 6 字：3:42.958 → 3:53.158」）——
        # 純改表格數字的話，用戶唔知究竟改咗幾多個字、攤咗幾長。
        self._ft_hint_var = tk.StringVar(value="")
        ttkb.Label(box, textvariable=self._ft_hint_var, bootstyle="secondary",
                   font=(theme.ui_font_family(), 8), anchor="w", justify="left",
                   wraplength=LEFT_W - 20).pack(fill="x", padx=2, pady=(0, 2))
    # ------------------------------------------------------------------
    # 開檔 / 存檔（§5.3 / E2）
    # ------------------------------------------------------------------

    def load_timings(self, path: str | Path) -> bool:
        """主頁 / 快捷鍵入口：讀 timings.json + 驗證原片存在（R8）+ 背景載入音訊。

        Returns:
            ``True`` 表示已載入；``False`` 表示用戶取消（有未儲存修改）或
            讀檔失敗 —— 呼叫方不應切換到編輯器。

        ⚠️ 先問「未儲存修改」再 ``state.load()``：``EditorState.load`` 會重置
        dirty 與 undo 棧，跳過此檢查等於靜默丟棄用戶的編輯（審查報告 UI-S7）。
        """
        if not self._confirm_discard():
            return False
        try:
            self._state.load(path)
        except Exception as exc:   # noqa: BLE001
            messagebox.showerror("開檔失敗", f"{path}\n\n{exc}")
            return False
        # 預設縮放：成條片啱啱好塞滿時間軸（0 至片尾，用戶需求 #3）。
        # ⚠️ 要等右欄 layout 完成先量到準確畫布闊度 → 用 _zoom_fit_pending
        # 喺 _relayout_right 落手；300ms fallback 防視窗已 layout 唔再觸發 Configure。
        self._zoom_fit_pending = True
        self.after(300, self._zoom_fit_once)
        video = self._state.video_path
        if video and not video.is_file():
            if messagebox.askyesno("原片已移動",
                                   f"原片搵唔到：\n{video}\n\n重新指定原片？（燒錄要用）"):
                new = filedialog.askopenfilename(
                    title="重新指定原片",
                    filetypes=[("影片 / 音檔", "*.mp4 *.mkv *.mov *.webm *.avi "
                                               "*.m4v *.ts *.mp3 *.wav *.m4a *.flac"),
                               ("全部檔案", "*.*")])
                if new:
                    self._state.reassign_video(new)
        self._load_audio()
        self._load_thumbs()
        # ADR-044：原片換過（例如 480p → 1080p）而 timings 仍記住舊座標系時，
        # 預覽同燒錄會用兩個唔同基準，字幕大小睇落唔一致 —— 開檔即對齊。
        self._align_play_res()
        # ADR-015：開檔即把該片樣式反映去主頁面板（所見即所燒）
        self._sync_home_style()
        # ADR-051：下拉要顯示**這份文件**的成品解析度，唔係上次的全域偏好
        try:
            self._preview.sync_res_from_doc()
        except Exception:      # noqa: BLE001 — 顯示同步失敗唔應該阻住開檔
            LOGGER.exception("同步輸出解析度下拉失敗")
        return True

    def _output_res(self) -> tuple[int, int] | None:
        """文件指定的成品解析度 ``(闊, 高)``；``None`` = 跟原片（ADR-051）。"""
        raw = (self._state.doc or {}).get("output_res")
        try:
            w, h = int(raw[0]), int(raw[1])
        except (TypeError, IndexError, ValueError):
            return None
        return (w, h) if w > 0 and h > 0 else None

    def _align_play_res(self) -> None:
        """把 timings 的 PlayRes 對齊原片真實解析度（ADR-044）。

        換原片（480p → 1080p）之後 ``style.play_res_*`` 仍然停在舊片的值：
        預覽按舊座標系縮字（96px 相對 480 = 20% 高），燒錄卻按新片解析度
        套用主頁字級（96px 相對 1080 = 8.9%）—— 兩邊見到的字幕大小不同。

        對齊時**唔改字級**：字級是使用者直接調的 px 值，換片後應以新片為基準；
        純音檔（冇視訊軌）唔動座標系，因為它沿用固定的 1920×1080。

        ADR-051：文件已用「解析度」下拉指定成品尺寸（``doc["output_res"]``）時
        **唔覆寫** PlayRes —— 以前每次開檔都抹走用戶的選擇，令預覽揀的解析度
        其實存唔住，燒錄亦永遠跟原片。指定了解析度就以該值為準，畫面在燒錄時
        縮放補邊。
        """
        video = self._state.video_path
        if video is None or not Path(video).is_file():
            return
        from .. import settings as ui_settings
        ffprobe = ui_settings.detect_ffprobe(self.master.settings_data)
        if not ffprobe:
            return
        import main as _main
        try:
            if not _main.probe_has_video(ffprobe, video):
                return
            w, h = _main.probe_video_size(ffprobe, video)
        except Exception as exc:      # noqa: BLE001 — 讀唔到就沿用原座標系
            LOGGER.warning("讀取原片解析度失敗（%s），沿用 timings 座標系", exc)
            return
        # 畫面比例用真實尺寸（ADR-046）；字幕基準見 style.play_res_*
        self._preview.set_source_size(w, h)
        pinned = self._output_res()
        if pinned is not None:
            style = self._state.doc.setdefault("style", {})
            cur = (int(style.get("play_res_x") or 0), int(style.get("play_res_y") or 0))
            if cur != pinned:
                style["play_res_x"], style["play_res_y"] = pinned
                self._state.dirty = True
                self._state.notify("edit")
            LOGGER.info("已指定成品解析度 %d×%d（原片 %d×%d），唔對齊 PlayRes",
                        pinned[0], pinned[1], w, h)
            return
        style = self._state.doc.setdefault("style", {})
        old_w = int(style.get("play_res_x") or 0)
        old_h = int(style.get("play_res_y") or 0)
        if (old_w, old_h) == (w, h):
            return
        LOGGER.info("座標系對齊原片：%d×%d → %d×%d（字級不變）", old_w, old_h, w, h)
        style["play_res_x"], style["play_res_y"] = w, h
        self._state.dirty = True
        self._state.notify("edit")

    def _sync_home_style(self) -> None:
        """``doc.style`` → 主頁樣式面板（燒錄以主頁為權威，兩者必須一致）。"""
        style = self._state.doc.get("style") or {}
        if not style:
            return
        getter = getattr(self.master, "page", None)
        home = getter("home") if callable(getter) else None
        if home is not None and hasattr(home, "apply_style"):
            try:
                home.apply_style(style)
            except Exception:   # noqa: BLE001 — 同步失敗唔應該阻住開檔
                LOGGER.exception("同步主頁樣式失敗")

    def on_home_style_changed(self, style: dict) -> None:
        """主頁改樣式 → 更新現有 doc.style 並重繪疊圖（ADR-015 單一來源）。

        Args:
            style: 主頁 ``style_snapshot()`` 結果（唔含 play_res）。
        """
        if not style or self._state.path is None:
            return
        current = self._state.doc.setdefault("style", {})
        changed = {k: v for k, v in style.items() if current.get(k) != v}
        if not changed:
            return
        current.update(changed)
        self._state.dirty = True
        self._state.notify("style")

    def _load_thumbs(self) -> None:
        """縮圖抽取（§6.7.4）：背景 thread + 快取；冇原片就顯示提示。

        2026-11-11：按預覽「來源」決定載邊條片（原片／燒錄成品）。
        """
        from .. import settings as ui_settings
        video = self._state.video_path
        data = self.master.settings_data
        ffmpeg = ui_settings.detect_ffmpeg(data)
        ffprobe = ui_settings.detect_ffprobe(data)
        if video is None or not video.is_file() or not ffmpeg or not ffprobe:
            self._preview.start_thumbs(None, "", "")
            return
        self._preview.reload_source()

    def _load_audio(self) -> None:
        """背景解碼音訊 + 波形（§6.6）；失敗靜音降級，其他功能照用。"""
        video = self._state.video_path
        if video is None or not video.is_file():
            self._audio_status("冇原片，靜音模式")
            return
        from .. import settings as ui_settings
        from ..audio import AudioEngine
        if self._audio is None:
            self._audio = AudioEngine()
        if not self._audio.available:
            self._audio_status("未裝 pygame，無法播放音訊（pip install pygame）")
            return
        ffmpeg = ui_settings.detect_ffmpeg(self.master.settings_data)
        if not ffmpeg:
            self._audio_status("搵唔到 ffmpeg，無法解碼音訊")
            return
        self._audio_status("抽取音訊中…")

        def on_done(engine) -> None:
            if engine is None or engine.peaks is None:
                self._ui_call(lambda: self._audio_status("音訊解碼失敗（其他功能照用）"))
                return
            self._ui_call(self._on_audio_ready)

        engine = self._audio
        engine.load_video_async(
            ffmpeg, video, on_done,
            on_progress=lambda msg: self._ui_call(lambda m=msg: self._audio_status(m)))

    def _ui_call(self, fn) -> None:
        """由 worker thread 排 callback 落主線程（視窗已關就靜靜放棄）。

        ⚠️ 冇 mainloop（或者正在關窗）時 ``after()`` 會拋
        ``RuntimeError: main thread is not in main loop`` —— 唔好等 uncaught
        例外喺背景 thread 度爆（實測：探測腳本／關窗瞬間）。
        """
        ui_call(self, fn)

    def _on_audio_ready(self) -> None:
        engine = self._audio
        if engine is None or engine.peaks is None:
            return
        self._timeline.set_waveform(engine.peaks, engine.duration_ms)
        status = f"● 音訊 {engine.duration_ms / 1000:.0f}s 已載入"
        if getattr(engine, "playback_degraded", False):
            status += "（長片：只顯示波形，播放已停用）"
        self._audio_status(status)
        self._ensure_polling()

    def _audio_status(self, text: str) -> None:
        self._audio_note = text
        self._refresh_status()

    def _status_tail(self) -> str:
        st = self._state
        if st.path is None:
            return "未開檔"
        s = st.stats()
        est_pct = f"{s['estimated_ratio'] * 100:.0f}%" if s["estimated_total_words"] else "—"
        dirty = "●未儲存" if st.dirty else "已儲存"
        total = models.total_duration_ms(st.doc)
        # 零時長字 = AI 漏詞／時長崩壞的直接徵狀。唔顯示的話，用戶要逐句查
        # 成首歌幾百行先搵到（2026-11-03 用戶就係咁漏咗第 39 句）。
        zero = int(s.get("zero_chars") or 0)
        zero_note = f" ⚠{zero}字冇時長" if zero else ""
        return (f"游標 {_fmt_ms(st.cursor_ms)}/{_fmt_ms(total)} │ "
                f"{s['num_lines']}行·{s['num_chars']}字{zero_note} │ "
                f"●估算 {s['estimated_words']}詞 {est_pct} │ "
                f"{dirty} │ {st.path.name}")

    def _ensure_polling(self) -> None:
        """啟動游標輪詢鏈 —— 但只准一條（§2.4 P0）。

        以前 ``_on_audio_ready`` 直接叫 ``_poll_position()``，而該方法尾部
        無條件 ``self.after(30, self._poll_position)``：每換一次音源就多一條
        永不停止的定時鏈。三條鏈同時跑 = 每 30ms 三次全量重繪（timeline +
        preview + 字幕卡），而且每條都獨立計算，關掉檔案亦唔會停。

        用旗標保證冪等；鏈條自己結束（engine 不在）時會清旗標，令下次載入
        音源仍然可以重新啟動。
        """
        if self._polling:
            return
        self._polling = True
        self._poll_due = 0.0        # 重新起算，唔好帶住停播前嘅舊 deadline
        self._poll_position()

    def _poll_position(self) -> None:
        """播放中每 :data:`POLL_INTERVAL_MS` 更新游標（§6.6）。

        ⚠️ 唔可以再寫 ``self.after(30, ...)``：``after`` 係「N ms **之後**」才排，
        唔會扣返 callback 自己用咗嘅時間。實測每 tick 約 16ms（PIL 縮放＋Tk
        重畫），實際間隔就變成 ~40ms，30fps 片只出 24–26fps。改為按 deadline
        排程，令平均間隔貼近 :data:`POLL_INTERVAL_MS`。
        """
        engine = self._audio
        if engine is None or not engine.available:
            # 鏈條到此結束：唔重排，但**必須**清旗標，否則之後永遠唔會再啟動
            self._polling = False
            return
        playing = bool(engine.playing)
        if playing != getattr(self._state, "playing", False):
            self._state.playing = playing
            # 播放頭高度跟狀態轉變：播放時刻度短線，停播回復全高線。
            # 只通知時間軸一次，唔經 state.notify() 免得其他 observer 全量重畫。
            timeline = getattr(self, "_timeline", None)
            if timeline is not None and hasattr(timeline, "refresh_playhead_height"):
                timeline.refresh_playhead_height()
        if playing:
            self._state.set_cursor(engine.position_ms())
            if self._play_btn["text"] != "⏸":
                self._play_btn.configure(text="⏸")
        else:
            if self._play_btn["text"] != "▶":
                self._play_btn.configure(text="▶")
        delay, self._poll_due = next_poll(time.monotonic(), self._poll_due,
                                          POLL_INTERVAL_MS)
        self.after(delay, self._poll_position)

    def _toggle_play(self) -> None:
        engine = self._audio
        if engine is None or not engine.available:
            messagebox.showinfo("靜音模式", "音訊未載入（未裝 pygame 或冇原片）。")
            return
        if getattr(engine, "playback_degraded", False):
            # §2.6：長片只載 peaks（省記憶體），播放功能主動停用並講明原因，
            # 唔可以「按了冇反應」—— 用戶會以為程式壞。
            messagebox.showinfo(
                "長片模式",
                "音訊超過 30 分鐘，為節省記憶體只載入波形，播放已停用。\n"
                "可用工具列的「外部播放器」跟住唱。", parent=self)
            return
        if engine.playing:
            # 暫停：記住而家位置做下次起點
            self._state.set_cursor(engine.position_ms())
        engine.toggle(self._state.cursor_ms)

    def toggle_play(self) -> None:
        """播放／暫停的公開入口（App 空白鍵用；實作見 :meth:`_toggle_play`）。

        ⚠️ ``ui/app.py::_dispatch`` 以方法名查 ``hasattr(editor, method)``，
        以前只有私有 ``_toggle_play``，所以空白鍵一直是「按了冇反應」。
        """
        self._toggle_play()

    def _replay_3s(self) -> None:
        """「重播 3 秒」跟唱：播 [游標−1s, 游標+2s]（§6.6）。"""
        engine = self._audio
        if engine is None or not engine.available:
            return
        engine.play_range(self._state.cursor_ms - 1000, self._state.cursor_ms + 2000)

    # ------------------------------------------------------------------
    # 燒錄（F1：入 UI，喺編輯器工具列；背景 thread + 分階段進度）
    # ------------------------------------------------------------------

    def _burn(self) -> None:
        st = self._state
        if st.path is None:
            messagebox.showinfo("燒錄", "先開一份 *_timings.json。")
            return
        video = st.video_path
        if video is None or not video.is_file():
            messagebox.showerror("燒錄", "原片唔存在（先喺開檔時「重新指定原片」）。")
            return
        from .. import settings as ui_settings
        ffmpeg = ui_settings.detect_ffmpeg(self.master.settings_data)
        if not ffmpeg:
            messagebox.showerror("燒錄", "搵唔到 ffmpeg（設定頁填路徑）。")
            return
        ffprobe = ui_settings.detect_ffprobe(self.master.settings_data)

        # ADR-015：主頁樣式 = 燒錄權威來源（用戶回報「燒錄冇跟主頁設定」）
        home_style = self._home_style()

        # ADR-020：燒錄音源可換成用戶自備的純音樂 MV（AI 去人聲已否決）
        from ..widgets.burn_dialog import ask_burn_source

        last_dir = Path(self.master.settings_data.get("last_burn_dir") or video.parent)
        plan = ask_burn_source(
            self,
            default_video=video,
            style_text=_describe_style(home_style),
            ffprobe=ffprobe,
            last_dir=last_dir,
            out_size=self._output_res(),
        )
        if plan is None:
            return
        source: Path = plan["source"]
        # ADR-039：來源係純音檔（mp3/wav）時的背景（純色／圖片）；
        # 有視訊軌時 burn_video 會自動忽略
        background = {
            "mode": plan.get("bg_mode", "color"),
            "color": plan.get("bg_color", "#000000"),
            "image": plan.get("bg_image"),
            "fit": plan.get("bg_fit", "cover"),
        }
        # 記住揀檔資料夾（同「已儲存的值」比較，唔係同預設值比較 ——
        # 否則第一次揀同一個資料夾就永遠唔會寫入）
        stored_dir = str(self.master.settings_data.get("last_burn_dir") or "")
        if str(source.parent) != stored_dir:
            data = dict(self.master.settings_data)
            data["last_burn_dir"] = str(source.parent)
            self.master.save_settings(data)

        # 1) 把主頁樣式寫入 doc（令 timings.json 同燒錄結果一致）→ 儲存
        if home_style:
            st.doc.setdefault("style", {}).update(home_style)
            st.dirty = True
        try:
            st.save()
        except Exception as exc:   # noqa: BLE001
            messagebox.showerror("燒錄", f"儲存失敗：{exc}")
            return

        # 2) render 最新 ass（唔可以直接寫 ass 畀人手改 —— 係 burn 嘅中間產物）
        doc = st.doc
        ass_path = st.path.with_name(st.path.stem.replace("_timings", "_karaoke") + ".ass")
        # 輸出跟「實際燒錄的那條片」命名；換了純音樂 MV 就唔會覆蓋原片的成品
        output = source.with_name(f"{source.stem}_karaoke.mp4")
        strip_punct = bool((doc.get("source") or {}).get("strip_punctuation", True))
        import main as _main
        from dataclasses import replace as _replace
        _, doc_style = _main.timings_doc_to_lines(doc)
        # ADR-051：文件指定了成品解析度（預覽「解析度」下拉）→ 成品就係該尺寸，
        # PlayRes 跟它、字級 px 唔換算，燒錄時畫面縮放＋補黑邊（out_size）。
        # 舊 timings 可能來自 480p，直接沿用會令 16:9 的片字幕走位／變形。
        pinned = self._output_res()
        out_size: tuple[int, int] | None = None
        if pinned is not None:
            doc_style = _replace(doc_style, play_res_x=pinned[0], play_res_y=pinned[1])
            LOGGER.info("成品解析度（文件指定）：%d×%d", pinned[0], pinned[1])
            if ffprobe:
                try:
                    has_video = _main.probe_has_video(ffprobe, source)
                    src_w, src_h = _main.probe_video_size(ffprobe, source)
                    if has_video and (src_w, src_h) != pinned:
                        out_size = pinned
                        LOGGER.info("燒錄畫面 %d×%d → %d×%d（縮放＋補黑邊）",
                                    src_w, src_h, pinned[0], pinned[1])
                except Exception as exc:   # noqa: BLE001 — 讀唔到就唔縮放
                    LOGGER.warning("讀取燒錄片解析度失敗（%s），維持來源尺寸", exc)
        # ADR-006 補強：未指定成品解析度時，座標系要跟**燒錄片**（唔係 timings 出處），
        # 並按高度比例換算字級／留白／描邊，令視覺大小保持不變。
        elif ffprobe:
            try:
                src_w, src_h = _main.probe_video_size(ffprobe, source)
                old_h = doc_style.play_res_y or src_h
                if (src_w, src_h) != (doc_style.play_res_x, old_h):
                    k = src_h / old_h if old_h else 1.0
                    LOGGER.info("燒錄座標系 %dx%d → %dx%d（按高度 ×%.2f）",
                                doc_style.play_res_x, old_h, src_w, src_h, k)
                    doc_style = _replace(
                        doc_style, play_res_x=src_w, play_res_y=src_h,
                        font_size=max(8, round(doc_style.font_size * k)),
                        margin_v=round(doc_style.margin_v * k),
                        outline_width=round(doc_style.outline_width * k, 1),
                        # ADR-050：陰影同屬 PlayRes 座標系，唔按比例換算就會
                        # 喺 720p 專案上粗一倍（4px → 視覺 6px）
                        shadow_width=round(doc_style.shadow_width * k, 1))
            except Exception as exc:   # noqa: BLE001 — 讀唔到就沿用原座標系
                LOGGER.warning("讀取燒錄片解析度失敗（%s），沿用 timings 座標系", exc)
        if home_style:
            # 顯式覆寫：連舊檔 style 缺欄位都保證跟主頁
            doc_style = _replace(doc_style, **home_style)
        ass_text = _main.render_timings(doc, doc_style, strip_punctuation=strip_punct)
        # 原子寫入（§2.8）：燒錄中途斷電唔應該留下一份半截 .ass 覆蓋舊的
        _main.atomic_write_text(ass_path, ass_text)
        LOGGER.info("燒錄樣式：%s", _describe_style(home_style))
        LOGGER.info("燒錄來源：%s（字幕時間軸基準：%s）", source.name, video.name)

        # 3) 進度窗（置中 + log 預設展開；用戶回報 dialog 冇置中、睇唔到 log）
        from ..widgets.dialogs import center_window
        from ..widgets.progress import StageProgress
        win_size = (680, 460)
        win = ttkb.Toplevel(title="燒錄中…", size=win_size)
        win.transient(self.winfo_toplevel())
        win.minsize(560, 360)
        btn_row = ttkb.Frame(win, bootstyle="light")
        btn_row.pack(side="bottom", fill="x", padx=12, pady=(0, 12))
        # 取消燒錄（ADR-025）：燒錄長片可達數十分鐘，以前唯一選擇係等或殺程式
        cancel_event = threading.Event()
        cancel_btn = ttkb.Button(btn_row, text="✖ 取消燒錄", bootstyle="danger-outline",
                                 takefocus=False, command=lambda: request_cancel())
        cancel_btn.pack(side="right", padx=(0, 6))
        ttkb.Button(btn_row, text="關閉", bootstyle="secondary", takefocus=False,
                    command=win.destroy).pack(side="right")
        prog = StageProgress(win, stages=["燒錄"], log_open=True, log_height=14)
        prog.pack(fill="both", expand=True, padx=12, pady=(12, 6))
        center_window(win, self, win_size)
        self._burn_btn.configure(state="disabled")
        handler = QueueLogHandler(prog)
        logging.getLogger("karaoke").addHandler(handler)

        def request_cancel() -> None:
            """送出取消訊號。真正終止 ffmpeg 由 main._run_ffmpeg 的 poll 迴圈做。"""
            cancel_event.set()
            cancel_btn.configure(state="disabled", text="取消中…")
            prog.log("已送出取消訊號，正在終止 ffmpeg …")

        def on_error(msg: str) -> None:
            prog.fail(msg)
            self._safe_title(win, "燒錄失敗 ✕")
            # 燒錄已結束 → 取消鈕必須停用（用戶回報完成後仍可按「取消燒錄」）
            self._finish_cancel_btn(cancel_btn, "✕ 已失敗")
            messagebox.showerror("燒錄失敗", msg, parent=self)

        def worker() -> None:
            try:
                # ADR-052：把 UI 由 settings.json 讀出嘅路徑注入核心 ——
                # burn_video 內部原本只認 PATH，portable ffmpeg 會喺呢度假綠後失敗。
                _main.burn_video(source, ass_path, output, background=background,
                                 progress_cb=prog.report,
                                 percent_cb=prog.set_fraction,
                                 cancel_event=cancel_event,
                                 out_size=out_size,
                                 ffmpeg=ffmpeg,
                                 ffprobe=ffprobe)
            except _main.TaskCancelled:
                # 取消唔算失敗：唔彈 error dialog（半截輸出檔已由 burn_subtitles 刪除）
                prog.fail("已取消（未產生輸出檔）")
                self._ui_call(lambda: self._safe_title(win, "燒錄已取消"))
                self._ui_call(lambda: self._finish_cancel_btn(cancel_btn, "已取消"))
            except SystemExit as exc:
                # 保險層：ADR-024 起 burn_video 拋 BurnError（落到下面 Exception 分支，
                # 顯示「ffmpeg 燒錄失敗（rc=…）」而不是光禿禿一個 exit code）。
                # ⚠️ Python 3 喺 except block 結束時刪除 exc，lambda 延遲執行會 NameError
                code = exc.code
                self._ui_call(lambda code=code: on_error(
                    f"ffmpeg 失敗（exit {code}），詳見 log"))
            except Exception as exc:   # noqa: BLE001
                err = str(exc)
                self._ui_call(lambda err=err: on_error(err))
            else:
                prog.succeed("完成 ✅")
                # 唔自動關窗 —— log 預設打開，畀用戶自己睇完再關
                self._ui_call(lambda: self._safe_title(win, "燒錄完成 ✅"))
                # 完成後「取消燒錄」已經冇意義 → 停用並改字（唔會閃走，用戶照睇到結果）
                self._ui_call(lambda: self._finish_cancel_btn(cancel_btn, "✔ 已完成"))
                self._ui_call(lambda: self._on_burn_done(output))
            finally:
                logging.getLogger("karaoke").removeHandler(handler)
                self._ui_call(lambda: self._burn_btn.configure(state="normal"))

        threading.Thread(target=worker, daemon=True).start()

    @staticmethod
    def _finish_cancel_btn(btn, text: str) -> None:
        """燒錄結束後停用「取消燒錄」按鈕（視窗可能已被關 → 吞 TclError）。"""
        try:
            if btn.winfo_exists():
                btn.configure(state="disabled", text=text)
        except tk.TclError:
            pass

    @staticmethod
    def _safe_title(win, text: str) -> None:
        """視窗可能已被用戶關咗 → 改標題要吞 TclError。"""
        try:
            if win.winfo_exists():
                win.title(text)
        except tk.TclError:
            pass

    def _home_style(self) -> dict:
        """主頁樣式面板當前值；冇主頁（測試 / 單獨開 editor）就回空 dict。"""
        getter = getattr(self.master, "page", None)
        home = getter("home") if callable(getter) else None
        if home is None or not hasattr(home, "style_snapshot"):
            return {}
        try:
            return home.style_snapshot()
        except Exception:   # noqa: BLE001 — 樣式同步失敗唔應該阻住燒錄
            LOGGER.exception("讀取主頁樣式失敗，改用檔案內嵌樣式")
            return {}

    def _on_burn_done(self, output: Path) -> None:
        if messagebox.askyesno("燒錄完成 ✅", f"{output}\n\n開啟資料夾？", parent=self):
            subprocess.Popen(["explorer", "/select,", str(output)])

    def save(self) -> None:
        if self._state.path is None:
            messagebox.showinfo("未開檔", "先喺主頁開一份 *_timings.json。")
            return
        try:
            self._state.save()
        except Exception as exc:   # noqa: BLE001
            messagebox.showerror("儲存失敗", str(exc))
            return
        self._set_status_dirty()

    def _confirm_discard(self) -> bool:
        """關視窗 / 切檔前提示未儲存（E2）。"""
        if not self._state.dirty:
            return True
        return messagebox.askyesno("未儲存", "有未儲存嘅修改，照樣離開？（唔會自動儲存）")

    # ------------------------------------------------------------------
    # undo / redo / transport
    # ------------------------------------------------------------------

    #: command 類名 → 人話（提示用）
    _CMD_NAMES = {
        "SetCharTiming": "調整字時間",
        "SetWordShift": "平移字塊",
        "SetLineText": "修改歌詞",
        "SplitLine": "斷句",
        "MergeLines": "合併句子",
        "InsertWord": "插入字詞",
        "InsertCharAfter": "加字（後）",
        "InsertCharBefore": "加字（前）",
        "SetCharText": "改字",
        "DeleteChar": "刪字",
        "RespreadWord": "重新分配時間",
        "AddLine": "新增歌詞行",
        "DeleteLine": "刪除歌詞行",
    }

    def _cmd_name(self, cmd) -> str:
        return self._CMD_NAMES.get(type(cmd).__name__, type(cmd).__name__)

    def _undo_hint(self) -> str:
        """復原掣嘅提示：連「會回退邊一步」都講埋（純圖示要自解）。"""
        cmd = self._state.undo_stack.peek_undo()
        if cmd is None:
            return "復原（Ctrl+Z）\n目前沒有可復原的操作"
        return f"復原：{self._cmd_name(cmd)}（Ctrl+Z）\n快捷鍵：Ctrl+Z"

    def _redo_hint(self) -> str:
        cmd = self._state.undo_stack.peek_redo()
        if cmd is None:
            return "重做（Ctrl+Shift+Z / Ctrl+Y）\n目前沒有可重做的操作"
        return f"重做：{self._cmd_name(cmd)}（Ctrl+Shift+Z）\n快捷鍵：Ctrl+Shift+Z 或 Ctrl+Y"

    def undo(self) -> None:
        if not self._state.undo():
            self.winfo_toplevel().bell()

    def redo(self) -> None:
        if not self._state.redo():
            self.winfo_toplevel().bell()

    def _jump_line(self, direction: int) -> None:
        lines = self._state.lines
        if not lines:
            return
        target = max(0, min(len(lines) - 1, self._state.current_line_i + direction))
        self._state.set_current_line(target)
        ms = int(lines[target].get("start_ms", 0))
        self._state.set_cursor(ms)
        self._on_seek(ms)

    def _on_seek(self, ms: int) -> None:
        """時間軸 seek：音訊播放同步由 commit 6 接手（而家淨係移游標）。"""
        if self._audio is not None:
            self._audio.seek(ms)

    def _on_video_changed(self) -> None:
        """預覽窗格換咗「最終燒錄原片」→ 重載音訊波形（縮圖由 preview 自己處理）。"""
        # ADR-044：換片即刻把座標系對齊新片，否則預覽與燒錄用唔同基準
        self._align_play_res()
        self._load_audio()
        self._refresh_status()


    def _play_line(self, line_i: int) -> None:
        """雙擊歌詞樹句子：跳到該句開始時間並播放（預覽 + 時間軸同步）。"""
        lines = self._state.lines
        if not (0 <= line_i < len(lines)):
            return
        self._state.set_current_line(line_i)
        ms = int(lines[line_i].get("start_ms", 0))
        self._state.set_cursor(ms)
        self._on_seek(ms)
        engine = self._audio
        if engine is not None and engine.available and not engine.playing:
            engine.play(ms)

    def _edit_selected_line(self, line_i: int | None = None) -> None:
        """✏ 修改（inline 版）：點選句子 → 撳掣 → 歌詞樹下面出現編輯列。

        彈窗版（_ask_text）兩輪修 grab/focus 之後用戶實機仍然回報冇生效，
        改 inline 徹底鏟走 Toplevel 焦點問題。``line_i`` 由右鍵選單直接指定。
        """
        if line_i is None:
            sel = self._tree.selected_lines()
            if not sel:
                messagebox.showinfo("修改歌詞", "先喺歌詞樹點選一行。")
                return
            line_i = sel[0]
        if not (0 <= line_i < len(self._state.lines)):
            return
        self._edit_target_i = line_i
        self._edit_line_label.configure(text=f"第 {line_i + 1} 行")
        self._edit_line_var.set(self._state.lines[line_i].get("text") or "")
        self._edit_frame.pack(side="bottom", fill="x", pady=(2, 0), after=self._ft_box)
        self._edit_entry.focus_force()
        self._edit_entry.select_range(0, "end")

    def _apply_line_edit(self) -> None:
        if self._edit_target_i is None:
            return
        new = self._edit_line_var.get().strip()
        old = self._state.lines[self._edit_target_i].get("text") or ""
        if new and new != old:
            self._state.push(SetLineText(self._edit_target_i, new))
        self._hide_line_edit()

    def _hide_line_edit(self) -> None:
        self._edit_target_i = None
        self._edit_frame.pack_forget()

    # ------------------------------------------------------------------
    # 結構操作（斷句 / 合併 / 刪行 / 插入字）
    # ------------------------------------------------------------------

    def _split_at_word(self) -> None:
        """斷句：斷喺「選中字」之後（可以切穿一個詞，C5b）。

        2026-11-11 修訂：以前只可以喺 WordGroup 邊界斷，所以「逝去」呢類
        兩字詞永遠切唔開（用戶回報 #1）。而家選中邊個字就斷喺嗰個字之後；
        如果個字唔係詞尾，會先拆詞再斷行 —— 每個 char 本身已有 begin/end，
        所以時間軸完全無損。
        """
        sel = self._state.selected
        ref = self._state.selected_word
        if sel is None and ref is None:
            messagebox.showinfo("斷句", "先喺歌詞樹 / 時間軸選中一個字（喺佢之後斷開）。")
            return
        if sel is not None:
            line_i, word_i, char_i = sel
        else:
            line_i, word_i = ref          # type: ignore[misc]
            char_i = -1                   # 冇逐字選取 → 當「詞尾」
        line = self._state.lines[line_i]
        words = line.get("words") or []
        if not (0 <= word_i < len(words)):
            return
        chars = words[word_i].get("chars") or []
        at_word_end = char_i < 0 or char_i >= len(chars) - 1
        if at_word_end and word_i >= len(words) - 1:
            messagebox.showinfo("斷句", "選中嘅係最後一個字，後面冇嘢可以斷。")
            return
        if at_word_end:
            self._state.push(SplitLine(line_i, word_i + 1))
        else:
            self._state.push(SplitLine(line_i, word_i, char_i))

    def _merge_selected(self) -> None:
        sel = self._tree.selected_lines()
        if len(sel) != 2 or sel[1] - sel[0] != 1:
            messagebox.showinfo("合併", "揀住相鄰兩行（Ctrl+click 多選）再合併。")
            return
        self._state.push(MergeLines(sel[0], 2))

    def _delete_line(self, line_i: int | None = None) -> None:
        """🗑 刪行：有選取就刪選取；冇選取就刪**當前行**（唔再靜靜失敗）。

        ``line_i`` 由右鍵選單指定（用戶需求 #3：任意刪除一句錯誤歌詞）。
        """
        st = self._state
        if st.path is None or not st.lines:
            return
        targets = [line_i] if line_i is not None else self._tree.selected_lines()
        if not targets:
            targets = [st.clamp_line_i(st.current_line_i)]
        targets = sorted({i for i in targets if 0 <= i < len(st.lines)})
        if not targets:
            return
        texts = [(st.lines[i].get("text") or "").strip() for i in targets]
        for i in reversed(targets):
            st.push(DeleteLine(i))
        preview = " / ".join(t for t in texts if t)[:38]
        self._ft_hint_var.set(
            f"🗑 已刪 {len(targets)} 行{f'：{preview}' if preview else ''}（Ctrl+Z 可還原）")
    def _insert_char(self) -> None:
        """＋字前（inline 版）：新字插喺**選中字**之前，原字時間軸不變。

        2026-11-11 用戶回報：選「去」（屬於「逝去」一個兩字詞）時，新字會插咗
        喺「逝」之前 —— 舊版只插喺整個詞之前。而家用 `InsertCharBefore`：
        先切詞再插，位置精確到字。
        """
        ref = self._state.selected
        if ref is None:
            messagebox.showinfo("加字", "先喺時間軸 / 逐字微調選中一個字（新字會插喺佢前面）。")
            return
        line_i, word_i, char_i = ref
        # 插入後舊 ref 可能過期（words/chars 已變）→ 過期就要求重新選（用戶實測 IndexError）
        try:
            char = self._state.lines[line_i]["words"][word_i]["chars"][char_i]
        except IndexError:
            self._state.set_selection(None)
            messagebox.showinfo("加字", "之前選嘅字已經變咗（可能啱啱插過字），請重新選一次。")
            return
        dur = self._setting_int("char_insert_ms", 100)
        self._show_ask_bar(
            "char_before", ref,
            f"新字會插喺「{char.get('text', '')}」前面（預設長 {dur}ms，主頁可改）：")

    def _edit_char(self) -> None:
        """✏ 修改（逐字微調）：改**選中嗰一個字**的文字，唔係改整句。"""
        ref = self._state.selected
        if ref is None:
            messagebox.showinfo("改字", "先喺時間軸 / 逐字微調選中一個字。")
            return
        line_i, word_i, char_i = ref
        try:
            char = self._state.lines[line_i]["words"][word_i]["chars"][char_i]
        except IndexError:
            self._state.set_selection(None)
            messagebox.showinfo("改字", "之前選嘅字已經變咗，請重新選一次。")
            return
        text = char.get("text", "")
        self._show_ask_bar(
            "char_edit", ref,
            f"將「{text}」改為（只可輸入一個字；空格可用全形）：",
            preset=text, select_all=True)

    def _show_add_line_bar(self, at_line_i: int | None = None) -> None:
        """新增歌詞行（inline 版）。

        時間優先序：指定行之前的空隙 → 游標所在空白段 → 片尾。

        2026-11-17：移除「時間軸拖曳框選範圍」入口（見 ``timeline.py`` 註解），
        新增行一律由「＋ 此行前／後」或右鍵選單觸發，時間自動塞入空隙。
        """
        st = self._state
        if st.path is None:
            messagebox.showinfo("新增歌詞行", "先開一個 timings.json（或先完成一次辨識）。")
            return
        if at_line_i is not None:
            start, end = self._span_before_line(at_line_i)
            where = "該行前面的空隙"
        else:
            start, end = self._free_span(int(st.cursor_ms))
            where = "游標位置"
        if at_line_i is not None:
            where += f"，插喺第 {at_line_i + 1} 行之前"
        self._ask_span = (start, end, at_line_i)
        self._show_ask_bar(
            "line", None,
            f"新歌詞（{where} · {timefmt.fmt_ms(start)} → {timefmt.fmt_ms(end)}，"
            f"之後可喺時間軸拖）：")

    def _insert_line_at(self, at_line_i: int) -> None:
        """右鍵選單：喺第 ``at_line_i`` 行**之前**插入新行（時間自動搵空位）。"""
        self._show_add_line_bar(at_line_i=at_line_i)

    def _new_line_relative(self, delta: int) -> None:
        """工具列「＋ 此行前／後」：喺目前句子前後插入新行（用戶需求 #2）。"""
        st = self._state
        if st.path is None or not st.lines:
            messagebox.showinfo("新增歌詞行", "先開一個 timings.json（或先完成一次辨識）。")
            return
        i = st.clamp_line_i(st.current_line_i)
        self._show_add_line_bar(at_line_i=max(0, i + (1 if delta > 0 else 0)))

    def _span_before_line(self, at_line_i: int) -> tuple[int, int]:
        """「喺第 i 行之前插入」用嘅時間：塞入該行與前一行之間的空隙。

        空隙夠長就用預設長度（置中偏後），唔夠就照出預設長度（之後喺時間軸拖）。
        """
        dur = self._setting_int("new_line_ms", 3000)
        lines = self._state.lines
        if not (0 <= at_line_i < len(lines)):
            return self._free_span(int(self._state.cursor_ms))
        nxt = int(lines[at_line_i].get("start_ms", 0))
        prev_end = max((int(l.get("end_ms", 0)) for l in lines[:at_line_i]), default=0)
        room = nxt - prev_end - 100
        length = min(dur, room) if room >= 300 else dur
        start = max(prev_end + 50, nxt - length - 50) if at_line_i else max(0, nxt - length)
        start = max(0, start)
        return start, start + length

    def _free_span(self, at_ms: int) -> tuple[int, int]:
        """喺 ``at_ms`` 附近搵一段免費時間做新行（避開已有歌詞）。

        Returns:
            ``(start_ms, end_ms)``；長度 = settings 的 ``new_line_ms``（預設 3000）。
        """
        dur = self._setting_int("new_line_ms", 3000)
        cursor = max(0, int(at_ms))
        spans = sorted((int(l.get("start_ms", 0)), int(l.get("end_ms", 0)))
                       for l in self._state.lines)
        tail_end = 0
        for s, e in spans:
            if cursor < s:                       # 游標喺呢行之前 → 前面就係空位
                return cursor, max(cursor + 100, min(cursor + dur, s))
            if s <= cursor <= e:                 # 游標喺行內 → 讓去呢行後面
                cursor = e + 100
                continue
            tail_end = max(tail_end, e)
        start = max(cursor, tail_end + 300 if spans else 0)
        return start, start + dur

    @staticmethod
    def _setting_int(key: str, default: int) -> int:
        """由 settings.json 讀一個正整數設定（壞值／缺欄位用 default）。"""
        from .. import settings as ui_settings
        try:
            return max(1, int(ui_settings.load().get(key) or default))
        except (TypeError, ValueError):
            return default

    def _append_char(self) -> None:
        """＋ 字（後）：喺選中字之後加一個字；冇選取就加喺當前行尾。

        用戶 2026-11-11：「想在最後加一個字（如在「記」字後），時間可以是 0.1 秒」。
        新字時長讀 settings 的 ``char_insert_ms``（主頁可設）。
        """
        st = self._state
        if st.path is None or not st.lines:
            messagebox.showinfo("加字", "先開一個 timings.json。")
            return
        sel = st.selected
        if sel is not None:
            line_i, word_i, char_i = sel
        else:
            line_i = st.clamp_line_i(st.current_line_i)
            words = st.lines[line_i].get("words") or []
            if not words:
                messagebox.showinfo("加字", "呢一行未有字，請先按「✏ 修改」寫入歌詞。")
                return
            word_i = len(words) - 1
            char_i = max(0, len(words[-1].get("chars") or []) - 1)
        try:
            chars = st.lines[line_i]["words"][word_i].get("chars") or []
            anchor = chars[char_i].get("text", "")
        except IndexError:
            st.set_selection(None)
            messagebox.showinfo("加字", "之前選嘅字已經變咗，請重新選一次。")
            return
        dur = self._setting_int("char_insert_ms", 100)
        self._show_ask_bar(
            "char_after", (line_i, word_i, char_i),
            f"新字會插喺「{anchor}」之後（預設長 {dur}ms，主頁可改）：")

    def _delete_char(self) -> None:
        """✕ 刪字（逐字微調，用戶需求 #3）：刪除選中的一個字。

        行只剩一個字時拒絕（避免出現零字行）→ 提示改用歌詞樹「🗑 刪行」。
        """
        st = self._state
        if st.path is None or not st.lines:
            return
        sel = st.selected
        if sel is None:
            messagebox.showinfo("刪字", "先喺時間軸 / 逐字微調選中一個字。")
            return
        line_i, word_i, char_i = sel
        try:
            line = st.lines[line_i]
            char = line["words"][word_i]["chars"][char_i]
        except (IndexError, KeyError):
            st.set_selection(None)
            messagebox.showinfo("刪字", "之前選嘅字已經變咗，請重新選一次。")
            return
        total = sum(len(w.get("chars") or []) for w in line.get("words") or [])
        if total <= 1:
            messagebox.showinfo(
                "刪字", "呢行只剩一個字。\n\n要刪埋整句，請用歌詞樹工具列「🗑 刪行」。")
            return
        text = char.get("text", "")
        self._state.push(DeleteChar(line_i, word_i, char_i))
        self._state.set_selection(None)
        self._ft_hint_var.set(f"✕ 已刪字「{text}」（Ctrl+Z 可還原）")

    def _show_ask_bar(self, mode: str, ref, prompt: str, preset: str = "",
                      select_all: bool = False) -> None:
        self._ask_mode = mode
        self._ask_ref = ref
        self._ask_label.configure(text=prompt, bootstyle="secondary")
        self._ask_var.set(preset)
        self._ask_frame.pack(side="bottom", fill="x", pady=(2, 0), after=self._ft_box)
        self._ask_entry.focus_force()
        if select_all:
            self._ask_entry.select_range(0, "end")   # 打字即取代原本個字
        else:
            self._ask_entry.icursor("end")

    def _hide_ask(self) -> None:
        self._ask_mode = None
        self._ask_ref = None
        self._ask_frame.pack_forget()

    def _apply_ask(self) -> None:
        raw = self._ask_var.get()
        # ⚠️ 單字模式**唔可以**直接 strip：全形空格「　」同半形空格 strip 完會變空，
        # 但用戶正正要用空格做可見間隔（2026-11-11 回報「唔接受全形空格」）。
        # 有實字就照 strip；全部係空白就保留原字元（再由 len()==1 判斷）。
        one = raw.strip() or raw
        # 整行模式同樣唔可以只用 strip 判斷：全形空白「　」是合法輸入
        # （用作句中的可見間隔，或整句留白表示停頓），strip 完變空就會誤報
        # 「請輸入歌詞」（2026-11-12 回報）。只有完全冇打字（raw == ""）才算空。
        text = raw.strip() or raw
        mode = self._ask_mode
        if mode == "char_edit":
            # 用戶明確要求：只可以改**一個字**，多過一個字一律拒絕
            if len(one) != 1:
                self._ask_label.configure(
                    text="只可以輸入**一個**字（要加字用「+字前／+字後」，"
                         "要改整句用歌詞樹「✏ 修改」）",
                    bootstyle="danger")
                return
            line_i, word_i, char_i = self._ask_ref
            self._state.push(SetCharText(line_i, word_i, char_i, one))
            self._hide_ask()
            return
        if mode in ("char", "char_after", "char_before"):
            # 之前 len != 1 會靜默唔做（用戶以為冇生效）→ 而家 inline 提示
            if len(one) != 1:
                self._ask_label.configure(
                    text="請輸入**一個**字（空格可以用半形／全形，超過一個字請逐個加）",
                    bootstyle="danger")
                return
            dur = self._setting_int("char_insert_ms", 100)
            line_i, word_i, char_i = self._ask_ref
            if mode == "char_before":
                self._state.push(InsertCharBefore(
                    line_i, word_i, char_i, one, duration_ms=dur,
                    ripple=bool(self._ripple_var.get())))
                self._hide_ask()
                return
            if mode == "char":
                self._state.push(InsertWord(line_i, word_i, one, duration_ms=dur))
            else:
                self._state.push(InsertCharAfter(
                    line_i, word_i, char_i, one, duration_ms=dur,
                    ripple=bool(self._ripple_var.get())))
        elif mode == "line":
            if not text:
                self._ask_label.configure(text="請輸入歌詞", bootstyle="danger")
                return
            from ..commands import AddLine
            start, end, at_line_i = self._ask_span or (None, None, None)
            if start is None:                      # 保險：冇 span 就照舊尾行 +3 秒
                last_end = int(self._state.lines[-1].get("end_ms", 0)) if self._state.lines else 0
                start, end = last_end + 500, last_end + 3500
            self._state.push(AddLine(start, end, text, at_line_i=at_line_i))
            self._ask_span = None
        else:
            return
        self._hide_ask()

    # ------------------------------------------------------------------
    # 逐字微調
    # ------------------------------------------------------------------

    def _on_state_change(self, reason: str) -> None:
        if reason in ("load", "edit", "save", "select", "follow"):
            self._refresh_finetune()
        self._refresh_buttons()
        self._refresh_status()
        self._update_time_display()
    def _refresh_finetune(self) -> None:
        st = self._state
        # 重建前記住選取，重建後原樣還原（多選 + 每次編輯都 refresh，唔記住就
        # 每次撳掣都跳返去冇選中，根本冇法連續操作）。
        keep = list(self._ft_tree.selection())
        # ⚠️ selection_set 會同步觸發 <<TreeviewSelect>> → _on_ft_select → set_selection
        #    → notify → 呢度 —— 無限循環（實測 freeze）。程式化同步要 flag 擋住。
        self._ft_syncing = True
        try:
            self._ft_tree.delete(*self._ft_tree.get_children())
            if st.lines:
                line_i = st.clamp_line_i(st.current_line_i)
                line = st.lines[line_i]
                for word_i, word in enumerate(line.get("words") or []):
                    for char_i, char in enumerate(word.get("chars") or []):
                        # 時間一律顯示時間碼（3:41.995）——裸毫秒用戶要心算位置
                        self._ft_tree.insert(
                            "", "end", iid=f"{line_i},{word_i},{char_i}", values=(
                                char.get("text", ""), word.get("text", ""),
                                timefmt.fmt_ms(char.get("begin_ms", 0)),
                                timefmt.fmt_ms(char.get("end_ms", 0))),
                            tags=("estimated",) if word.get("estimated") else ())
                ids = [iid for iid in keep if self._ft_tree.exists(iid)]
                if not ids and st.selected is not None and st.selected[0] == line_i:
                    iid = ",".join(map(str, st.selected))
                    if self._ft_tree.exists(iid):
                        ids = [iid]
                if ids:
                    self._ft_tree.selection_set(ids)
                    self._ft_tree.focus(ids[-1])
                    self._ft_tree.see(ids[-1])
        finally:
            self._ft_syncing = False
        self._sync_ft_spinboxes()

    def _sync_ft_spinboxes(self) -> None:
        """把選中字的時間寫入兩個輸入框（時間碼格式）。"""
        sel = self._state.selected
        if sel is None:
            self._begin_var.set("—")
            self._end_var.set("—")
            return
        line = self._state.lines[sel[0]] if sel[0] < len(self._state.lines) else None
        char = models.char_of(line, sel[1], sel[2]) if line else None
        if char:
            self._begin_var.set(timefmt.fmt_ms(char["begin_ms"]))
            self._end_var.set(timefmt.fmt_ms(char["end_ms"]))

    def _on_ft_select(self, _event=None) -> None:
        if self._ft_syncing:
            return   # 程式化 selection_set 觸發嘅事件，唔好迴響
        sel = self._ft_tree.selection()
        if not sel:
            return
        # 多選時以「焦點」嗰個為準（輸入框顯示佢），其餘留畀 ⊞ 均分 / ± 平移
        focus = self._ft_tree.focus() or sel[0]
        iid = focus if focus in sel else sel[0]
        line_i, word_i, char_i = map(int, iid.split(","))
        self._state.set_selection((line_i, word_i, char_i))

    def _ft_selection(self) -> list[tuple[int, int, int]]:
        """面板目前選取的 ``(line_i, word_i, char_i)`` 清單（可多選）。"""
        out: list[tuple[int, int, int]] = []
        for iid in self._ft_tree.selection():
            try:
                line_i, word_i, char_i = (int(x) for x in iid.split(","))
            except ValueError:
                continue
            out.append((line_i, word_i, char_i))
        return out

    def _apply_ft(self) -> None:
        """精確輸入（C1 三軌之一）：時間碼 → SetCharTiming。

        接受 ``3:41.995`` / ``3:41`` / ``221.995``（秒）/ ``221995``（毫秒），
        見 :mod:`ui.timefmt` —— 舊用戶打慣純 ms，唔會被打斷。
        """
        sel = self._state.selected
        if sel is None:
            messagebox.showinfo("逐字微調", "先喺時間軸 / 面板選中一個字。")
            return
        try:
            begin = timefmt.parse_time(self._begin_var.get())
            end = timefmt.parse_time(self._end_var.get())
        except timefmt.TimeParseError as exc:
            messagebox.showwarning(
                "時間格式",
                f"{exc}\n\n可以填：3:41.995 ／ 3:41 ／ 221.995（秒）／ 221995（毫秒）")
            return
        if end <= begin:
            messagebox.showwarning(
                "時間格式",
                f"結束時間要大過開始時間"
                f"（{timefmt.fmt_ms(begin)} → {timefmt.fmt_ms(end)}）。")
            return
        line = self._state.lines[sel[0]]
        char = models.char_of(line, sel[1], sel[2])
        if char is None:
            return
        old = (int(char["begin_ms"]), int(char["end_ms"]))
        if (begin, end) != old:
            info = self._commit_timing(sel, begin, end, coalesce=False)
            self._set_timing_hint(char.get("text", ""), info["begin"], info["end"], info)

    def _on_ripple_toggle(self) -> None:
        """記住「連動順延」開關（跨 session），並即刻講清楚現在係開定關。"""
        on = bool(self._ripple_var.get())
        try:
            settings.save({**settings.load(), "ripple_edit": on})
        except OSError as exc:      # 寫唔到設定唔應該阻住編輯
            LOGGER.warning("連動順延設定儲存失敗：%s", exc)
        self._ft_hint_var.set(
            "連動順延：開 —— 改時間撞到鄰字會自動推開整段（一個 undo 可還原）"
            if on else "連動順延：關 —— 改時間只改嗰個字，撞到鄰字會提示重疊")

    def _commit_timing(self, sel: tuple[int, int, int], begin: int, end: int, *,
                       coalesce: bool = False) -> dict[str, int]:
        """統一套用逐字時間；「連動順延」開咗就先為該字騰位。

        Args:
            sel: ``(line_i, word_i, char_i)``。
            begin / end: 新時間（可能被夾）。
            coalesce: 連撳箭頭時合併 undo（見 :meth:`_push_timing`）。

        Returns:
            ``{"begin", "end" 實際套用值, "after" 其後順延 ms,
            "before" 其前前移 ms, "overlap" 未處理的重疊 ms}`` —— 提示列要用
            真實位移講嘢，唔好照抄 overlap。
        """
        line = self._state.lines[sel[0]]
        chars = models.iter_flat_chars(line)
        flat_i = models.flat_index_map(line).get((sel[1], sel[2]))
        info = {"begin": begin, "end": end, "after": 0, "before": 0, "overlap": 0}
        if flat_i is None:
            return info

        next_begin = (int(chars[flat_i + 1][2]["begin_ms"])
                      if flat_i + 1 < len(chars) else None)
        prev_end = (int(chars[flat_i - 1][2]["end_ms"]) if flat_i > 0 else None)
        after = max(0, end - next_begin) if next_begin is not None else 0
        before = max(0, prev_end - begin) if prev_end is not None else 0

        if self._ripple_var.get() and before:
            # 前面最多可以退到 0。唔夠位就**夾住自己**（唔好硬推去負數，
            # 亦唔好靜靜留低一個重疊）—— 手感同「拖到牆就停」一致。
            earliest = min(int(c["begin_ms"]) for _w, _c, c in chars[:flat_i])
            if before > earliest:
                before = earliest
                begin = prev_end - before
                info["begin"] = begin

        if self._ripple_var.get() and (after or before):
            cmd = SetCharTimingRipple(sel[0], flat_i, (begin, end),
                                      after_delta=after,
                                      before_delta=-before)
            self._state.push(cmd)
            info["after"] = cmd.shifted_after
            info["before"] = -cmd.shifted_before      # 負數 → 講「前移」
            return info

        info["overlap"] = max(after, before)
        if coalesce:
            self._push_timing(sel, begin, end)
        else:
            char = models.char_of(line, sel[1], sel[2])
            old = (int(char["begin_ms"]), int(char["end_ms"]))
            self._state.push(SetCharTiming(sel[0], sel[1], sel[2], old, (begin, end)))
        return info

    def _set_timing_hint(self, text: str, begin: int, end: int,
                         info: dict[str, int]) -> None:
        """提示列：講清楚改咗乜、有冇推鄰字、有冇未處理的重疊。"""
        msg = (f"「{text}」{timefmt.fmt_ms(begin)} → {timefmt.fmt_ms(end)}"
               f"（{end - begin}ms）")
        if info["after"]:
            msg += f"　其後順延 {info['after']:+d}ms"
        elif info["before"]:
            msg += f"　其前前移 {info['before']:+d}ms"
        elif info["overlap"]:
            msg += f"　⚠ 與鄰字重疊 {info['overlap']}ms（開「連動」可自動推開）"
        self._ft_hint_var.set(msg)

    def _spin_edge(self, which: str, new_ms: int) -> int | None:
        """▲▼ 改「開始」或「結束」其中一邊，**即時套用**。

        箭頭語意係「拉／縮這一邊」，唔係移動整個字 —— 移動整個字交返「平移」掣，
        兩個動作唔應該搶同一個控制。

        Args:
            which: ``"begin"`` 或 ``"end"``。
            new_ms: 箭頭試算出的新毫秒值（未夾）。

        Returns:
            實際套用的毫秒值（夾過邊界）；``None`` = 未選中字 → 輸入框唔郁
            （否則會出現「顯示 0:00.000 但其實乜都冇改」的假狀態）。
        """
        sel = self._state.selected
        if sel is None or sel[0] >= len(self._state.lines):
            return None
        char = models.char_of(self._state.lines[sel[0]], sel[1], sel[2])
        if char is None:
            return None
        begin, end = int(char["begin_ms"]), int(char["end_ms"])
        if which == "begin":
            begin = max(0, min(new_ms, end - 1))      # 最少留 1ms 畀這個字
        else:
            end = max(new_ms, begin + 1)
        if (begin, end) == (int(char["begin_ms"]), int(char["end_ms"])):
            return begin if which == "begin" else end
        info = self._commit_timing(sel, begin, end, coalesce=True)
        self._set_timing_hint(char.get("text", ""), info["begin"], info["end"], info)
        return info["begin"] if which == "begin" else info["end"]

    def _push_timing(self, sel: tuple[int, int, int], begin: int, end: int,
                     *, window_s: float = 1.5) -> None:
        """改一個字的 ``[begin, end]``；同一個字連續微調合併成**一個** undo 步驟。

        連撳 10 下 ▲ 如果入 10 個 command，用戶要 undo 10 次先返到原位 ——
        佢心目中係「一個動作」（2026-11-05 加箭頭時刻意處理）。
        """
        cmd = self._spin_cmd
        now = time.monotonic()
        if (cmd is not None and self._spin_sel == sel
                and now - self._spin_at < window_s
                and self._state.undo_stack.peek_undo() is cmd):
            cmd.new = (begin, end)
            self._state.reapply(cmd)          # 原地再套用，唔新增 undo 步驟
        else:
            char = models.char_of(self._state.lines[sel[0]], sel[1], sel[2])
            if char is None:
                return
            old = (int(char["begin_ms"]), int(char["end_ms"]))
            cmd = SetCharTiming(sel[0], sel[1], sel[2], old, (begin, end))
            self._state.push(cmd)
            self._spin_cmd, self._spin_sel = cmd, sel
        self._spin_at = now

    def _nudge(self, delta_ms: int) -> None:
        """± 平移：選取字整體移動，字距不變（最常見的修正動作）。"""
        sels = self._ft_selection()
        if not sels:
            sel = self._state.selected
            if sel is None:
                messagebox.showinfo("平移", "先喺上面揀一個字（Ctrl / Shift 可多選）。")
                return
            sels = [sel]
        line_i = sels[0][0]
        if any(s[0] != line_i for s in sels):
            messagebox.showinfo("平移", "一次只可以平移同一行嘅字。")
            return
        self._state.push(NudgeChars(line_i, [(s[1], s[2]) for s in sels], delta_ms))
        self._ft_hint_var.set(f"已平移 {len(sels)} 個字 {delta_ms:+d} ms")

    def _redistribute(self, *, keep_ends: bool) -> None:
        """⊞ 均分 / ⊞ 全段：把選取範圍的逐字時間平均重攤。

        ``keep_ends=True`` 保留首末字（用戶已用耳對好兩個錨），只攤中間；
        ``False`` 全段重攤 —— 漏字崩壞用呢個。
        """
        st = self._state
        sels = self._ft_selection()
        if not sels:
            if st.selected is None:
                messagebox.showinfo("均分", "先喺上面揀字（Ctrl / Shift 可多選）。")
                return
            sels = [st.selected]
        line_i = sels[0][0]
        if any(s[0] != line_i for s in sels):
            messagebox.showinfo("均分", "一次只可以均分同一行嘅字。")
            return
        line = st.lines[line_i]
        index = models.flat_index_map(line)
        flat = sorted(index[(s[1], s[2])] for s in sels if (s[1], s[2]) in index)
        if not flat:
            return
        plan = models.span_plan(line, flat[0], flat[-1], keep_ends=keep_ends)
        if plan is None:
            if keep_ends:
                messagebox.showwarning(
                    "均分",
                    "「⊞ 均分」要最少揀 3 個字，而且首字結束時間要早過末字開始時間"
                    "（中間要有位攤）。\n\n如果係漏了一大段字，改用「⊞ 全段」。")
            else:
                messagebox.showwarning("均分", "最少要揀 2 個字。")
            return
        st.push(RedistributeSpan(line_i, flat[0], flat[-1], keep_ends=keep_ends))
        label = "均分" if keep_ends else "全段重攤"
        self._ft_hint_var.set(
            f"已{label} {plan['count']} 字：{timefmt.fmt_span(plan['begin'], plan['end'])}"
            f"　每字 {plan['per_char_ms']:.0f}ms")

    def _repair_line(self) -> None:
        """✚ 修補：自動偵測本行時長崩壞（漏字）並重攤。"""
        st = self._state
        if not st.lines:
            return
        line_i = st.clamp_line_i(st.current_line_i)
        plan = models.repair_plan(st.lines[line_i])
        if plan["mode"] == "none":
            self._ft_hint_var.set("本行時長正常，冇嘢要修補。")
            return
        cmd = RepairLine(line_i)
        st.push(cmd)
        rep = cmd.report
        if rep.get("mode") == "line":
            self._ft_hint_var.set(
                f"本行時長崩壞（中位 {rep['median_ms']:.0f}ms、最長 {rep['longest_ms']}ms）"
                f" → 已重攤 {rep['count']} 字："
                f"{timefmt.fmt_span(rep['begin'], rep['end'])}")
        elif rep.get("mode") == "spans":
            self._ft_hint_var.set(f"已補 {rep['count']} 個冇時長嘅字。")
        else:
            self._ft_hint_var.set("冇改動。")

    # ------------------------------------------------------------------
    # 狀態顯示
    # ------------------------------------------------------------------

    def _toggle_overlay(self) -> None:
        self._preview.set_overlay_visible(self._overlay_on.get())

    def _toggle_est_filter(self) -> None:
        self._state.toggle_filter_estimated()

    # ------------------------------------------------------------------
    # 樣式色彩（用戶需求 #3）
    # ------------------------------------------------------------------

    def _edit_style(self) -> None:
        """🎨 樣式：直接改**現有 doc** 嘅唱過/未唱/描邊色（疊圖即時生效，
        儲存後持久）。主頁揀色只影響下次生成 —— 載入舊檔要喺呢度改。"""
        import tkinter.colorchooser as colorchooser
        style = self._state.doc.setdefault("style", {})
        defaults = {"primary_color": theme.SUB_PRIMARY,
                    "secondary_color": theme.SUB_SECONDARY,
                    "outline_color": "#000000"}
        labels = {"primary_color": "唱過色", "secondary_color": "未唱色",
                  "outline_color": "描邊色"}
        dlg = ttkb.Toplevel(title="樣式顏色", size=(330, 190))
        dlg.transient(self.winfo_toplevel())
        vars_: dict[str, tk.StringVar] = {}
        swatches: dict[str, tk.Canvas] = {}
        for key, label in labels.items():
            row = ttkb.Frame(dlg, bootstyle="light")
            row.pack(fill="x", padx=12, pady=4)
            ttkb.Label(row, text=label, width=8, bootstyle="secondary").pack(side="left")
            cur = style.get(key) or defaults[key]

            def pick(k=key, v=vars_) -> None:
                rgb = colorchooser.askcolor(color=swatches[k]["bg"], parent=dlg)
                if rgb and rgb[1]:
                    vars_[k].set("#{:02X}{:02X}{:02X}".format(*[round(c) for c in rgb[0]]))

            sw = tk.Canvas(row, width=26, height=20, bg=cur, highlightthickness=1,
                           highlightbackground=theme.BORDER, cursor="hand2")
            sw.pack(side="left")
            sw.bind("<Button-1>", lambda _e, p=pick: p())
            swatches[key] = sw
            var = tk.StringVar(value=cur)
            var.trace_add("write", lambda *_a, k=key: self._safe_swatch(swatches, k, vars_))
            ttkb.Entry(row, textvariable=var, width=10).pack(side="left", padx=(4, 0))
            vars_[key] = var

        def apply() -> None:
            changed = False
            for key, var in vars_.items():
                v = var.get().strip()
                if len(v) == 6:
                    v = "#" + v
                if len(v) == 7:
                    try:
                        int(v[1:], 16)
                    except ValueError:
                        continue
                    if style.get(key) != v:
                        style[key] = v
                        changed = True
            if changed:
                self._state.dirty = True
                self._state.notify("edit")
                self._sync_home_style()   # 主頁係燒錄權威 → 改色要同步過去
            dlg.destroy()

        btns = ttkb.Frame(dlg, bootstyle="light")
        btns.pack(fill="x", padx=12, pady=10)
        ttkb.Button(btns, text="確定", bootstyle=theme.ACCENT, command=apply) \
            .pack(side="right", padx=4)
        ttkb.Button(btns, text="取消", bootstyle="secondary",
                    command=dlg.destroy).pack(side="right")
        from ..widgets.dialogs import center_window
        center_window(dlg, self, (330, 190))
        try:
            dlg.wait_visibility()
            dlg.grab_set()
        except tk.TclError:
            pass

    @staticmethod
    def _safe_swatch(swatches: dict, key: str, vars_: dict) -> None:
        value = vars_[key].get().strip()
        if len(value) == 6:
            value = "#" + value
        if len(value) == 7:
            try:
                int(value[1:], 16)
                swatches[key]["bg"] = value
            except ValueError:
                pass

    def _respawn_selected_word(self) -> None:
        """↻ 重新劃分（C4）：選中 word 內部 char 按字數比例重分 → 清 estimated。"""
        ref = self._state.selected
        if ref is None:
            messagebox.showinfo("重新劃分", "先選中一個字（劃分佢所屬嘅詞）。")
            return
        from ..commands import RespreadWord
        self._state.push(RespreadWord(ref[0], ref[1]))

    def _relayout_right(self) -> None:
        """分隔條版面（§6.1）：預覽窗格用**像素高度**，其餘畀時間軸。

        用戶需求 #3／#4：預覽 +100px、時間軸相應 -100px。像素制（而唔係比例制）
        先可以保證「+100px」係實數 —— 比例制喺任何視窗高度下都會縮水。
        """
        h = self._right.winfo_height()
        if h < 120:
            return
        if self._preview_h <= 0:
            # 首次量度：舊比例 0.55 × 右欄高，再加 100px
            self._preview_h = self._clamp_preview_h(int(h * self._preview_ratio)
                                                   + PREVIEW_EXTRA_H, h)
        prev_h = self._clamp_preview_h(self._preview_h, h)
        self._preview_slot.place(x=0, y=0, relwidth=1.0, height=prev_h)
        sep_y = prev_h
        self._separator.place(x=0, y=sep_y, relwidth=1.0, height=8)
        tl_y = sep_y + 8
        self._tl_box.place(x=0, y=tl_y, relwidth=1.0, relheight=1.0, height=-tl_y)
        self._zoom_fit_once()

    @staticmethod
    def _clamp_preview_h(value: int, right_h: int) -> int:
        """夾住預覽高度：最少 120px、最多留 160px 畀時間軸（原本 30%–75% 嘅等價保護）。"""
        lo = 120
        hi = max(lo, right_h - MIN_TIMELINE_H)
        return int(max(lo, min(hi, value)))

    def _zoom_fit_once(self) -> None:
        """開檔後第一次 layout 就 fit（用戶需求 #3：時間軸預設 0 至片尾）。"""
        if getattr(self, "_zoom_fit_pending", False) and self._state.lines:
            w = self._timeline.winfo_width()
            if w > 100:
                self._zoom_fit_pending = False
                self._state.zoom_fit(w)

    def _on_separator_press(self, event) -> None:
        self._sep_y0 = event.y_root
        self._sep_h0 = self._clamp_preview_h(self._preview_h,
                                            self._right.winfo_height())

    def _on_separator_drag(self, event) -> None:
        h = max(self._right.winfo_height(), 1)
        dy = event.y_root - getattr(self, "_sep_y0", event.y_root)
        base = getattr(self, "_sep_h0", self._preview_h)
        new_h = self._clamp_preview_h(base + dy, h)
        if new_h != self._preview_h:
            self._preview_h = new_h
            self._relayout_right()

    # ------------------------------------------------------------------
    # 左欄闊度拖曳（用戶需求 #2：歌詞樹 / 逐字微調欄可調寬）
    # ------------------------------------------------------------------

    LEFT_MIN_W = 200   # 歌詞樹 4 欄最少要嘅闊度
    LEFT_MAX_W = 560   # 唔好食埋右欄（預覽 + 時間軸）

    def _on_leftsep_press(self, event) -> None:
        pass   # B1-Motion 直接用指標位置計

    def _on_leftsep_drag(self, event) -> None:
        pointer_x = self._left_sep.winfo_x() + event.x     # body 內指標位置
        new_w = max(self.LEFT_MIN_W, min(self.LEFT_MAX_W,
                                         pointer_x - theme.SPACE))
        if new_w != self._left_w:
            self._left_w = new_w
            self._left.configure(width=new_w)

    def _refresh_buttons(self) -> None:
        self._undo_btn.configure(
            state="normal" if self._state.undo_stack.can_undo() else "disabled")
        self._redo_btn.configure(
            state="normal" if self._state.undo_stack.can_redo() else "disabled")

    def _refresh_status(self) -> None:
        st = self._state
        if st.path is None:
            self._status_var.set(self._audio_note or "未開檔")
            return
        note = f"{self._audio_note}　│　" if self._audio_note else ""
        self._status_var.set(note + self._status_tail())

    def _set_status_dirty(self) -> None:
        self._refresh_status()

    def _update_time_display(self) -> None:
        st = self._state
        total = models.total_duration_ms(st.doc)
        self._time_var.set(f"{_fmt_ms(st.cursor_ms)} / {_fmt_ms(total)}")

    # ------------------------------------------------------------------
    # 快捷鍵（app 轉發）
    # ------------------------------------------------------------------

    def on_cursor_step(self, delta_ms: int) -> None:
        self._state.set_cursor(self._state.cursor_ms + delta_ms)

    def on_close_request(self) -> bool:
        """app 關窗前問；True = 可以關。"""
        return self._confirm_discard()

    def on_show(self) -> None:
        self._preview.redraw_now()
        self._refresh_status()
        self._refresh_finetune()

    def on_hide(self) -> None:
        """切走頁面 → 暫停播放（ADR-045）。

        播放期間每 30ms 更新游標、重繪預覽與時間軸；頁面隱藏後仍然跑，
        跳去主頁就會極慢。與其繼續燒 CPU，不如停播，游標停在當前位置，
        切返編輯器可以由同一點再播。
        """
        engine = self._audio
        if engine is not None and getattr(engine, "playing", False):
            self._state.set_cursor(engine.position_ms())
            engine.toggle(self._state.cursor_ms)


def _fmt_ms(ms: int) -> str:
    """時間碼 ``3:41.995``（委派 :func:`ui.timefmt.fmt_ms`，保留舊名畀舊 call site）。"""
    return timefmt.fmt_ms(ms)


def _describe_style(style: dict) -> str:
    """把樣式 dict 變成人讀嘅一句（燒錄確認 / log 用）。"""
    if not style:
        return "檔案內嵌樣式（主頁未提供）"
    align_names = {2: "底部置中", 3: "中下", 5: "中部置中", 8: "頂部置中"}
    margin = int(style.get("margin_v") or 0)
    outline = float(style.get("outline_width") or 0.0)
    shadow = float(style.get("shadow_width") or 0.0)
    shadow_text = "陰影關" if not shadow else (
        f"陰影 {shadow:g}px {style.get('shadow_color', '#000000')}"
        f" {int(style.get('shadow_opacity', 50))}%")
    # ADR-031：提前顯示／倒數圓點也要顯示，否則用戶唔知燒錄會唔會出圓點
    lead = int(style.get("lead_in_ms", 3000))
    lead_text = "唔提前" if lead <= 0 else f"提前 {lead / 1000:.1f}s"
    dots_text = "圓點開" if style.get("countdown_dots", True) else "圓點關"
    return (
        f"{style.get('font_name', '?')} {style.get('font_size', '?')}px · "
        f"唱過 {style.get('primary_color', '?')} / 未唱 {style.get('secondary_color', '?')} / "
        f"描邊 {style.get('outline_color', '?')}"
        f"（{'自動' if not outline else f'{outline:g}px'}）· "
        f"{align_names.get(int(style.get('alignment') or 2), '底部置中')} · "
        f"留白 {'自動' if not margin else f'{margin}px'} · "
        f"{shadow_text} · "
        f"{lead_text} · {dots_text}"
    )
