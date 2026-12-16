#!/usr/bin/env python3
"""個資檢查：進版控的檔不能出現本機清單上的真實值。

清單一行一個值（空行與 # 開頭略過）。輸出只印檔案與行號，不印值本身。
"""

import argparse
import re
import subprocess
import sys
from pathlib import Path

MIN_LENGTH = 4
MIN_DIGITS = 7
DEFAULT_ROOT = Path(__file__).resolve().parent.parent
STRIP_FOR_DIGITS = re.compile(r"[\s\-().]")


def load_values(path: Path) -> list[str]:
    values = []
    for line in path.read_text(encoding="utf-8").splitlines():
        value = line.strip()
        if value.startswith("#") or len(value) < MIN_LENGTH:
            continue
        values.append(value)
    return values


def digits_only(text: str) -> str:
    return re.sub(r"\D", "", text)


def squash(line: str) -> str:
    return STRIP_FOR_DIGITS.sub("", line)


def list_files(root: Path) -> list[str]:
    result = subprocess.run(
        ["git", "ls-files", "-co", "--exclude-standard", "-z"],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    )
    return [name for name in result.stdout.split("\0") if name]


def read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return None


def line_matches(line: str, value: str) -> bool:
    if value.lower() in line.lower():
        return True
    digits = digits_only(value)
    return len(digits) >= MIN_DIGITS and digits in squash(line)


def find_hits(root: Path, files: list[str], values: list[str]) -> list[str]:
    hits = []
    for name in files:
        text = read_text(root / name)
        if text is None:
            continue
        for number, line in enumerate(text.splitlines(), start=1):
            for index, value in enumerate(values, start=1):
                if line_matches(line, value):
                    hits.append(f"{name}:{number}：第 {index} 個值")
    return hits


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--values", type=Path, default=DEFAULT_ROOT / "data" / "private-values.txt")
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    args = parser.parse_args()

    if not args.values.is_file():
        print(f"沒有個資清單（{args.values}），這項檢查沒有執行")
        return 0
    values = load_values(args.values)
    files = list_files(args.root)
    hits = find_hits(args.root, files, values)
    if hits:
        print("\n".join(hits))
        return 1
    print(f"個資檢查通過：掃了 {len(files)} 個檔、{len(values)} 個值")
    return 0


if __name__ == "__main__":
    sys.exit(main())
