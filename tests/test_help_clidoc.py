# -*- coding: utf-8 -*-
"""幫助頁 CLIDOC 佔位符替換：動態參數表必須真係出到資料列。

Regression：標記寫成 ``<!-- CLIDOC:generate -->``（``-->`` 前有空格），
舊解析取出 ``"generate "`` 去查 ``collect()`` → 空表；而且原始標記行
無被移除，直接喺幫助頁當文字顯示。
"""

from __future__ import annotations

from ui.clidoc import collect
from ui.pages.help import DOC_PATH, _insert_clidoc_tables


def _table_rows(rendered: str, command: str | None = None) -> list[str]:
    """取 ``command`` 章節之後第一張 CLIDOC 表的資料列（不含表頭／分隔線）。"""
    lines = rendered.splitlines()
    start_at = 0
    if command:
        heading = next((i for i, line in enumerate(lines)
                        if line.strip() == f"## {command}"), None)
        if heading is not None:
            start_at = heading
    header = next((i for i in range(start_at, len(lines))
                   if lines[i] == "| 旗標 | 預設 | 說明 |"), None)
    if header is None:
        return []
    out: list[str] = []
    for line in lines[header + 2:]:
        if not line.startswith("| "):
            break
        out.append(line)
    return out


def test_placeholder_with_trailing_space_is_replaced() -> None:
    rendered = _insert_clidoc_tables("<!-- CLIDOC:generate -->\n")
    assert "<!-- CLIDOC:" not in rendered
    assert "| 旗標 | 預設 | 說明 |" in rendered
    rows = _table_rows(rendered, "generate")
    assert len(rows) == len(collect()["generate"])
    assert any("`-i, --input`" in row for row in rows)


def test_placeholder_without_trailing_space_is_replaced() -> None:
    rendered = _insert_clidoc_tables("<!-- CLIDOC:render -->\n")
    assert "<!-- CLIDOC:" not in rendered
    rows = _table_rows(rendered, "render")
    assert len(rows) == len(collect()["render"])


def test_unknown_command_leaves_empty_table_without_raw_marker() -> None:
    rendered = _insert_clidoc_tables("<!-- CLIDOC:nope -->\n")
    assert "<!-- CLIDOC:" not in rendered
    assert _table_rows(rendered, "nope") == []


def test_real_help_document_tables_are_populated() -> None:
    rendered = _insert_clidoc_tables(DOC_PATH.read_text(encoding="utf-8"))
    assert "<!-- CLIDOC:" not in rendered
    for command in ("generate", "render", "burn"):
        assert f"## {command}" in rendered
        assert len(_table_rows(rendered, command)) == len(collect()[command])
