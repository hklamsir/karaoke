# -*- coding: utf-8 -*-
"""把 argparse 的完整參數表寫入 README 的 CLIDOC_TABLE 標記區。

README 唔似幫助頁有 ``ui.pages.help`` 即時替換，所以標記區內嘅表格係靜態快照：

    <!-- CLIDOC_TABLE:generate -->
    | 旗標 | 預設 | 說明 |
    |---|---|---|
    | `-i, --input` | （必填） | ... |
    <!-- /CLIDOC_TABLE -->

用法：

    python tools/gen_readme_clidoc.py            # 重新生成（覆寫 README）
    python tools/gen_readme_clidoc.py --check    # 只檢查有冇同 argparse 脫節

``main.py`` 加／改 flag 後請執行第一次；CI 由 ``tests/test_readme_clidoc.py`` 跑 --check
等價檢查，防止文件靜靜過時。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ui.clidoc import collect  # noqa: E402

README = ROOT / "README.md"
BEGIN = re.compile(r"<!-- CLIDOC_TABLE:(?P<command>[A-Za-z0-9_-]+) -->")
END = "<!-- /CLIDOC_TABLE -->"


def _table(command: str) -> list[str]:
    rows = collect().get(command, [])
    lines = ["| 旗標 | 預設 | 說明 |", "|---|---|---|"]
    for param in rows:
        help_text = param.help.replace("|", "／")
        lines.append(f"| `{param.flags}` | {param.default_text()} | {help_text} |")
    return lines


def generate(markdown: str) -> str:
    """回傳替換咗所有 CLIDOC_TABLE 區塊嘅 README 文字。"""
    out: list[str] = []
    lines = markdown.splitlines()
    i = 0
    while i < len(lines):
        match = BEGIN.fullmatch(lines[i].strip())
        if not match:
            out.append(lines[i])
            i += 1
            continue
        out.append(lines[i])
        out.extend(_table(match.group("command")))
        i += 1
        while i < len(lines) and lines[i].strip() != END:
            i += 1
        if i < len(lines):
            out.append(lines[i])
            i += 1
    return "\n".join(out) + "\n"


def main() -> int:
    original = README.read_text(encoding="utf-8")
    updated = generate(original)
    if "--check" in sys.argv[1:]:
        if updated != original:
            print(f"{README.name} 的 CLIDOC_TABLE 與 argparse 不一致；"
                  f"請執行 python tools/gen_readme_clidoc.py")
            return 1
        print("README CLIDOC_TABLE 與 argparse 一致")
        return 0
    if updated != original:
        README.write_text(updated, encoding="utf-8")
        print(f"已更新 {README.name}")
    else:
        print("README CLIDOC_TABLE 已是最新")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
