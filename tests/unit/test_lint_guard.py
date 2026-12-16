"""部分測試的 lint 守衛：沒收集到 tests/test_lint.py 時，對改過的 .py 跑 ruff。

突變與有錯的樣本只放在 tmp_path 底下的暫存 git repo，用子行程在裡面跑 pytest。
"""

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
GUARD_MARK = "[lint 守衛]"
CLEAN_MODULE = "def pair(a, b):\n    return list(zip(a, b, strict=True))\n"
ZIP_NO_STRICT = "def pair(a, b):\n    return list(zip(a, b))\n"
CLEAN_TEST = "def test_ok() -> None:\n    assert True\n"


def load_conftest():
    spec = importlib.util.spec_from_file_location("guard_conftest", ROOT / "tests" / "conftest.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "commit.gpgsign=false", *args],
        check=True,
        capture_output=True,
        text=True,
    )


def write(repo: Path, relative: str, text: str) -> None:
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def copy_settings(repo: Path) -> None:
    (repo / "tests").mkdir(exist_ok=True)
    shutil.copy(ROOT / "tests" / "conftest.py", repo / "tests" / "conftest.py")
    shutil.copy(ROOT / "pyproject.toml", repo / "pyproject.toml")
    write(repo, "tests/test_other.py", CLEAN_TEST)
    write(repo, "mod.py", CLEAN_MODULE)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Jane Doe")
    git(tmp_path, "config", "user.email", "jane@example.com")
    copy_settings(tmp_path)
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "clean")
    return tmp_path


def run_pytest(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("COV_CORE", "COVERAGE"))}
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-o", "addopts=", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        env=env,
    )


def output(result: subprocess.CompletedProcess[str]) -> str:
    return result.stdout + result.stderr


def test_changed_files_lists_modified_and_untracked_but_not_deleted(repo: Path) -> None:
    write(repo, "mod.py", CLEAN_MODULE + "\n\nx = 1\n")
    write(repo, "fresh.py", CLEAN_MODULE)
    write(repo, "notes.txt", "not python")
    (repo / "tests" / "test_other.py").unlink()

    found = load_conftest().changed_python_files(repo)

    assert sorted(path.name for path in found) == ["fresh.py", "mod.py"]


def test_changed_files_is_empty_when_nothing_changed(repo: Path) -> None:
    assert load_conftest().changed_python_files(repo) == []


@pytest.mark.parametrize(
    "extra",
    [[], ["-q"], ["-x"], ["-k", "test_ok"], ["--cov=tests", "--cov-fail-under=0"]],
)
def test_lint_error_in_changed_file_fails_partial_run(repo: Path, extra: list[str]) -> None:
    write(repo, "mod.py", ZIP_NO_STRICT)

    result = run_pytest(repo, "tests/test_other.py", *extra)

    assert result.returncode != 0, output(result)
    assert "B905" in output(result)
    assert GUARD_MARK in output(result)


def test_format_problem_in_changed_file_fails_partial_run(repo: Path) -> None:
    write(repo, "mod.py", CLEAN_MODULE + "x=1\n")

    result = run_pytest(repo, "tests/test_other.py")

    assert result.returncode != 0, output(result)
    assert "x = 1" in output(result)


def test_untracked_file_with_lint_error_fails_partial_run(repo: Path) -> None:
    write(repo, "fresh.py", ZIP_NO_STRICT)

    result = run_pytest(repo, "tests/test_other.py")

    assert result.returncode != 0, output(result)
    assert "fresh.py" in output(result)


def test_guard_stays_quiet_when_full_lint_gate_is_collected(repo: Path) -> None:
    write(repo, "tests/test_lint.py", "def test_stub() -> None:\n    assert True\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "stub gate")
    write(repo, "mod.py", ZIP_NO_STRICT)

    result = run_pytest(repo, "tests")

    assert result.returncode == 0, output(result)
    assert GUARD_MARK not in output(result)


def test_guard_stays_quiet_when_nothing_changed(repo: Path) -> None:
    result = run_pytest(repo, "tests/test_other.py")

    assert result.returncode == 0, output(result)
    assert GUARD_MARK not in output(result)


def test_deleted_tracked_file_does_not_break_the_run(repo: Path) -> None:
    (repo / "mod.py").unlink()

    result = run_pytest(repo, "tests/test_other.py")

    assert result.returncode == 0, output(result)
    assert GUARD_MARK not in output(result)


def test_not_a_git_repo_prints_one_line_and_skips(tmp_path: Path) -> None:
    copy_settings(tmp_path)

    result = run_pytest(tmp_path, "tests/test_other.py")

    assert result.returncode == 0, output(result)
    assert "略過" in output(result)


def test_missing_css_script_does_not_break_the_run(repo: Path) -> None:
    assert not (repo / "scripts" / "build_css.py").exists()

    result = run_pytest(repo, "tests/test_other.py")

    assert result.returncode == 0, output(result)


def test_zip_without_strict_fails_then_passes_once_fixed(repo: Path) -> None:
    """重現 main-review-page-gate：for a, b in zip(x, y) 沒寫 strict，只跑別的測試檔。"""
    write(repo, "mod.py", "def pair(x, y):\n    for a, b in zip(x, y):\n        print(a, b)\n")
    red = run_pytest(repo, "tests/test_other.py")

    write(
        repo,
        "mod.py",
        "def pair(x, y):\n    for a, b in zip(x, y, strict=True):\n        print(a, b)\n",
    )
    green = run_pytest(repo, "tests/test_other.py")

    assert red.returncode != 0, output(red)
    assert "B905" in output(red)
    assert green.returncode == 0, output(green)
