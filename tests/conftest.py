"""測試共用：本機跑測試前，樣式過期就自動重編（只在快取裡已有 Tailwind 執行檔時；不下載）。"""

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "build_css.py"


@pytest.fixture(scope="session", autouse=True)
def rebuild_stale_css() -> None:
    spec = importlib.util.spec_from_file_location("build_css", SCRIPT)
    assert spec is not None and spec.loader is not None
    build_css = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build_css)
    binary = build_css.cached_binary()
    if build_css.is_stale() and binary.exists():
        build_css.build(binary)
