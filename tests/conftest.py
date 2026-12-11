"""測試共用：本機跑測試前，樣式過期就自動重編（只在快取裡已有 Tailwind 執行檔時；不下載）。

另外，只跑一部分測試（沒收集到 tests/test_lint.py）時，
對改過的 .py 跑 ruff，有問題就讓這次 pytest 失敗。
"""

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "build_css.py"
GUARD_KEY = pytest.StashKey[list[str]]()


@pytest.fixture(scope="session", autouse=True)
def rebuild_stale_css() -> None:
    if not SCRIPT.exists():
        return
    spec = importlib.util.spec_from_file_location("build_css", SCRIPT)
    assert spec is not None and spec.loader is not None
    build_css = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build_css)
    binary = build_css.cached_binary()
    if build_css.is_stale() and binary.exists():
        build_css.build(binary)


def git_lines(root: Path, *args: str) -> list[str]:
    result = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=True
    )
    return result.stdout.splitlines()


def changed_python_files(root: Path) -> list[Path]:
    """這次改過或新增（含未追蹤、不含被忽略）、現在還存在的 .py。"""
    names = git_lines(root, "diff", "--name-only", "HEAD")
    names += git_lines(root, "ls-files", "--others", "--exclude-standard")
    paths = {root / name for name in names if name.endswith(".py")}
    return sorted(path for path in paths if path.exists())


def ruff_problems(root: Path, files: list[Path]) -> str:
    """對 files 跑 ruff check 與 ruff format --diff，回傳有問題的輸出；乾淨就回傳空字串。"""
    problems = ""
    for args in (("check",), ("format", "--diff")):
        result = subprocess.run(
            [sys.executable, "-m", "ruff", *args, *map(str, files)],
            cwd=root,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            problems += result.stdout + result.stderr
    return problems


def guard_report(root: Path) -> list[str]:
    """要印出的行；空的就是沒事。"""
    try:
        files = changed_python_files(root)
    except (OSError, subprocess.CalledProcessError) as error:
        return [f"[lint 守衛] 略過：無法用 git 找出改過的檔（{error}）"]
    if not files:
        return []
    problems = ruff_problems(root, files)
    if not problems:
        return []
    names = " ".join(str(path.relative_to(root)) for path in files)
    return [
        problems,
        "[lint 守衛] 改過的檔有 lint 問題，請修好再跑；"
        f"自己重跑：ruff check {names} 與 ruff format --diff {names}",
    ]


def pytest_collection_finish(session: pytest.Session) -> None:
    if session.config.option.collectonly:
        return
    if any(item.path.name == "test_lint.py" for item in session.items):
        return
    session.config.stash[GUARD_KEY] = guard_report(ROOT)


def pytest_sessionfinish(session: pytest.Session) -> None:
    report = session.config.stash.get(GUARD_KEY, [])
    if any(line.startswith("[lint 守衛] 改過") for line in report):
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_terminal_summary(
    terminalreporter: pytest.TerminalReporter, config: pytest.Config
) -> None:
    for line in config.stash.get(GUARD_KEY, []):
        terminalreporter.write_line(line)
