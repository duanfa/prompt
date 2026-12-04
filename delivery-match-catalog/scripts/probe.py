#!/usr/bin/env python3
"""环境探测：确认平台的脚本执行器支持什么。

只读、无副作用，用来一次性回答三个问题：

1. Python 版本到底是多少（平台不给 shell，只能让脚本自己报）
2. 调用时能不能传 stdin（还是只有 args）
3. 当前目录能不能写文件（决定要不要走内联 JSON）

用法（在 WanScope 里通过 RunSkillScript 调用）：

    delivery-match-catalog/scripts/probe.py --hello 1

返回一行 JSON，把整行原样贴回给我即可。
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path


def can_write(directory: Path) -> bool:
    try:
        target = directory / ".probe_write_test"
        target.write_text("ok", encoding="utf-8")
        target.unlink()
        return True
    except OSError:
        return False


def main() -> None:
    stdin_bytes = 0
    stdin_head = ""
    try:
        raw = sys.stdin.read()
        stdin_bytes = len(raw)
        stdin_head = raw[:80]
    except (OSError, ValueError):
        stdin_head = "<不可读>"

    cwd = Path.cwd()
    report = {
        "python": sys.version.split()[0],
        "implementation": sys.implementation.name,
        "executable": sys.executable,
        "cwd": str(cwd),
        "argv": sys.argv[1:],
        "stdinBytes": stdin_bytes,
        "stdinHead": stdin_head,
        "canWriteCwd": can_write(cwd),
        "canWriteTemp": can_write(Path(tempfile.gettempdir())),
        "hasWorkDir": (cwd / "work").exists(),
    }
    sys.stdout.write("PROBE " + json.dumps(report, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
