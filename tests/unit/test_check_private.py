import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent.parent / "scripts" / "check_private.py"

EMAIL = "jane@example.com"
PHONE = "+886 912 345 678"
HANDLE = "j4ne0297"


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    return root


def write_values(repo: Path, *values: str) -> Path:
    path = repo.parent / "private-values.txt"
    path.write_text("\n".join(values) + "\n", encoding="utf-8")
    return path


def run_check(repo: Path, values: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--values", str(values), "--root", str(repo)],
        capture_output=True,
        text=True,
    )


def test_tracked_file_with_value_fails_with_location(repo: Path) -> None:
    (repo / "notes.md").write_text(f"first\ncontact {EMAIL}\n", encoding="utf-8")
    git(repo, "add", "notes.md")
    result = run_check(repo, write_values(repo, EMAIL))
    assert result.returncode == 1, result.stdout + result.stderr
    assert "notes.md:2" in result.stdout


def test_untracked_but_not_ignored_file_is_scanned(repo: Path) -> None:
    (repo / "new.txt").write_text(EMAIL, encoding="utf-8")
    result = run_check(repo, write_values(repo, EMAIL))
    assert result.returncode == 1, result.stdout + result.stderr


def test_gitignored_file_is_not_scanned(repo: Path) -> None:
    (repo / ".gitignore").write_text("secret.txt\n", encoding="utf-8")
    (repo / "secret.txt").write_text(EMAIL, encoding="utf-8")
    result = run_check(repo, write_values(repo, EMAIL))
    assert result.returncode == 0, result.stdout + result.stderr


def test_match_is_case_insensitive(repo: Path) -> None:
    (repo / "a.txt").write_text(HANDLE.upper(), encoding="utf-8")
    result = run_check(repo, write_values(repo, HANDLE))
    assert result.returncode == 1, result.stdout + result.stderr


@pytest.mark.parametrize("written", ["+886-912-345-678", "886912345678"])
def test_phone_with_other_separators_is_caught(repo: Path, written: str) -> None:
    (repo / "a.txt").write_text(f"tel: {written}\n", encoding="utf-8")
    result = run_check(repo, write_values(repo, PHONE))
    assert result.returncode == 1, result.stdout + result.stderr


def test_output_never_contains_the_values(repo: Path) -> None:
    (repo / "a.txt").write_text(f"{EMAIL} {PHONE} {HANDLE}\n", encoding="utf-8")
    result = run_check(repo, write_values(repo, EMAIL, PHONE, HANDLE))
    assert result.returncode == 1, result.stdout + result.stderr
    output = (result.stdout + result.stderr).lower()
    for secret in (EMAIL, PHONE, HANDLE, "886912345678", "+886912345678"):
        assert secret.lower() not in output


def test_too_short_values_are_ignored(repo: Path) -> None:
    (repo / "a.txt").write_text("ab abc cab\n", encoding="utf-8")
    git(repo, "add", "a.txt")
    result = run_check(repo, write_values(repo, "ab"))
    assert result.returncode == 0, result.stdout + result.stderr


def test_missing_values_file_says_check_not_run(repo: Path) -> None:
    (repo / "a.txt").write_text(EMAIL, encoding="utf-8")
    result = run_check(repo, repo.parent / "does-not-exist.txt")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "沒有執行" in result.stdout + result.stderr


def test_replacing_the_value_turns_it_green(repo: Path) -> None:
    target = repo / "a.txt"
    target.write_text(EMAIL, encoding="utf-8")
    values = write_values(repo, EMAIL)
    assert run_check(repo, values).returncode == 1
    target.write_text("someone@example.org", encoding="utf-8")
    result = run_check(repo, values)
    assert result.returncode == 0, result.stdout + result.stderr
