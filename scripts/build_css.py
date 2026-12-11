"""把 frontend/input.css 編成 src/jobapply/web/static/app.css（Tailwind 獨立執行檔，不需要 Node）。

python3 scripts/build_css.py          編出 app.css
python3 scripts/build_css.py --check  只比對 app.css 的輸入摘要，過期就回 1
"""

import argparse
import hashlib
import os
import platform
import re
import subprocess
import sys
import tempfile
import urllib.request
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TAILWIND_VERSION = "4.3.5"
RELEASE_URL = f"https://github.com/tailwindlabs/tailwindcss/releases/download/v{TAILWIND_VERSION}"
CACHE_DIR = Path.home() / ".cache" / "jobapply"

# 官方雜湊（v4.3.5）
SHA256 = {
    "tailwindcss-macos-arm64": "f3f4f5d1727e2b693b8f1c9a1492b5dd87008c86ea286bee1589cb458e6235fc",
    "tailwindcss-macos-x64": "a63702686a3ed048b3135d84a73be49ea9d47f880c9b20e54b3ef60934ad8cdf",
    "tailwindcss-linux-x64": "e47695cee3f0d90623a91f3939b08bdee610eb5ad99340adff9d4145b284d6cc",
    "tailwindcss-linux-arm64": "ffcd0d21dbd7c605dc12743ff0c0b47debc963c86b399674084c1c8f2c96ecad",
}

INPUT = Path("frontend/input.css")
OUTPUT = Path("src/jobapply/web/static/app.css")
DIGEST_LINE = re.compile(r"^/\* input-digest: ([0-9a-f]{64}) \*/")


def digest_files(root: Path) -> list[Path]:
    """會影響編出結果的檔（相對於 root，已排序）。不含 vendor/ 與 app.css 自己。"""
    found = [INPUT, Path("frontend/daisyui.mjs")]
    found += [p.relative_to(root) for p in (root / "src/jobapply/web/templates").glob("*.html")]
    found += [p.relative_to(root) for p in (root / "src/jobapply/web/static").glob("*.js")]
    return sorted(found)


def input_digest(root: Path = ROOT) -> str:
    """所有輸入檔（路徑加內容）與 Tailwind 版本號的 SHA-256。"""
    digest = hashlib.sha256()
    digest.update(f"tailwind {TAILWIND_VERSION}\n".encode())
    for path in digest_files(root):
        digest.update(path.as_posix().encode() + b"\0")
        digest.update((root / path).read_bytes() + b"\0")
    return digest.hexdigest()


def recorded_digest(root: Path = ROOT) -> str | None:
    """app.css 第一行記下的輸入摘要；沒有檔或沒有這一行回 None。"""
    output = root / OUTPUT
    if not output.exists():
        return None
    first_line = output.read_text(encoding="utf-8").split("\n", 1)[0]
    match = DIGEST_LINE.match(first_line)
    return match.group(1) if match else None


def is_stale(root: Path = ROOT) -> bool:
    return recorded_digest(root) != input_digest(root)


def asset_name() -> str:
    system = {"Darwin": "macos", "Linux": "linux"}.get(platform.system())
    machine = {"arm64": "arm64", "aarch64": "arm64", "x86_64": "x64", "AMD64": "x64"}.get(
        platform.machine()
    )
    name = f"tailwindcss-{system}-{machine}"
    if name not in SHA256:
        raise RuntimeError(
            f"沒有這個平台的 Tailwind 執行檔：{platform.system()} {platform.machine()}"
        )
    return name


def cached_binary(cache_dir: Path = CACHE_DIR, name: str | None = None) -> Path:
    name = name or asset_name()
    return cache_dir / f"tailwindcss-v{TAILWIND_VERSION}-{name.removeprefix('tailwindcss-')}"


def download(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=120) as response:
        return response.read()


def fetch_binary(
    cache_dir: Path = CACHE_DIR, fetch: Callable[[str], bytes] = download, name: str | None = None
) -> Path:
    """取得執行檔：快取有就用；沒有就下載、驗雜湊，對了才留下。"""
    name = name or asset_name()
    target = cached_binary(cache_dir, name)
    if target.exists():
        return target
    content = fetch(f"{RELEASE_URL}/{name}")
    if hashlib.sha256(content).hexdigest() != SHA256[name]:
        raise RuntimeError(f"下載的 {name} 雜湊與官方不符，已丟棄")
    cache_dir.mkdir(parents=True, exist_ok=True)
    partial = target.parent / f"{target.name}.part"
    partial.write_bytes(content)
    partial.chmod(0o755)
    os.replace(partial, target)
    return target


def build(binary: Path, root: Path = ROOT) -> Path:
    """用執行檔編出 app.css，第一行寫入輸入摘要。"""
    output = root / OUTPUT
    with tempfile.TemporaryDirectory() as scratch:
        compiled = Path(scratch) / "out.css"
        subprocess.run(
            [str(binary), "-i", str(root / INPUT), "-o", str(compiled), "--minify"],
            check=True,
            cwd=root,
        )
        css = compiled.read_text(encoding="utf-8")
    output.write_text(f"/* input-digest: {input_digest(root)} */\n{css}", encoding="utf-8")
    return output


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="只檢查 app.css 有沒有過期")
    args = parser.parse_args(argv)
    if args.check:
        if is_stale():
            print("app.css 已過期：請跑 python3 scripts/build_css.py 重編並一起提交。")
            return 1
        return 0
    output = build(fetch_binary())
    print(f"已寫出 {output.relative_to(ROOT)}（{output.stat().st_size} 位元組）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
