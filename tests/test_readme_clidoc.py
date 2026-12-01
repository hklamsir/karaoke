# -*- coding: utf-8 -*-
"""README 的 CLIDOC_TABLE 必須同 argparse 保持同步。

README 冇幫助頁嘅即時替換，表格係 ``tools/gen_readme_clidoc.py`` 寫入嘅靜態快照；
``main.py`` 加／改 flag 而唔重新生成，文件就會靜靜過時，呢個 test 用嚟鎖住。
"""

from __future__ import annotations

from tools.gen_readme_clidoc import BEGIN, README, generate


def _read() -> str:
    return README.read_text(encoding="utf-8")


def test_readme_clidoc_tables_match_argparse() -> None:
    text = _read()
    assert generate(text) == text


def test_readme_covers_all_three_commands() -> None:
    commands = {
        match.group("command")
        for line in _read().splitlines()
        if (match := BEGIN.fullmatch(line.strip()))
    }
    assert commands == {"generate", "render", "burn"}
