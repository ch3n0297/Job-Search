import hashlib
import importlib.util
import re
import shutil
from collections import Counter
from pathlib import Path
from types import ModuleType

import pytest

PROJECT = Path(__file__).resolve().parents[2]
SCRIPT = PROJECT / "scripts" / "build_css.py"


def load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("build_css", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


build_css = load_script()


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """專案裡會影響樣式的檔，複製一份到暫存資料夾，app.css 先記下目前的摘要。"""
    root = tmp_path / "project"
    for path in build_css.digest_files(PROJECT):
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(PROJECT / path, root / path)
    vendor = root / "src/jobapply/web/static/vendor"
    vendor.mkdir(parents=True)
    (vendor / "alpine.min.js").write_text("alpine", encoding="utf-8")
    output = root / build_css.OUTPUT
    output.write_text(f"/* input-digest: {build_css.input_digest(root)} */\nbody{{}}", "utf-8")
    return root


def append(path: Path, text: str = "\n/* 改 */") -> None:
    path.write_text(path.read_text(encoding="utf-8") + text, encoding="utf-8")


def test_fresh_css_is_not_stale(project: Path) -> None:
    assert build_css.is_stale(project) is False


def test_editing_a_template_makes_css_stale(project: Path) -> None:
    append(project / "src/jobapply/web/templates/base.html", " ")
    assert build_css.is_stale(project) is True


def test_missing_css_is_stale(project: Path) -> None:
    (project / build_css.OUTPUT).unlink()
    assert build_css.is_stale(project) is True


OLD_CLASSES = {
    "button", "primary", "secondary", "small", "muted", "columns", "inline", "refresh",
    "filters", "pager", "actions", "status-list", "step-nav", "grid",
}  # fmt: skip
# real_run.py 讀申請頁修改卡片裡的 p.muted，所以那兩句留著這個 class
KEEPS_MUTED = {"application.html": 2}


def test_frontend_has_no_transition_stylesheet() -> None:
    assert not (PROJECT / "frontend" / "legacy.css").exists()
    assert "legacy" not in (PROJECT / "frontend" / "input.css").read_text(encoding="utf-8")
    assert Path("frontend/legacy.css") not in build_css.digest_files(PROJECT)


def test_templates_no_longer_use_the_old_stylesheet_classes() -> None:
    found: list[str] = []
    for path in sorted((PROJECT / "src/jobapply/web/templates").glob("*.html")):
        text = path.read_text(encoding="utf-8")
        for value in re.findall(r'class="([^"]*)"', text):
            for token in value.split():
                if token == "grid" and "grid-cols-" in value:
                    continue
                if token in OLD_CLASSES:
                    found.append(f"{path.name}: {token}")
    leftover = Counter(found)
    expected = {f"{name}: muted": count for name, count in KEEPS_MUTED.items()}
    assert dict(leftover) == expected


@pytest.mark.parametrize(
    "changed",
    [
        "frontend/input.css",
        "frontend/daisyui.mjs",
        "src/jobapply/web/templates/base.html",
        "src/jobapply/web/static/app.js",
    ],
)
def test_digest_covers_each_kind_of_input(project: Path, changed: str) -> None:
    before = build_css.input_digest(project)
    append(project / changed)
    assert build_css.input_digest(project) != before


def test_digest_covers_the_tailwind_version(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    before = build_css.input_digest(project)
    monkeypatch.setattr(build_css, "TAILWIND_VERSION", "0.0.0")
    assert build_css.input_digest(project) != before


def test_digest_ignores_vendor_files_and_the_output_itself(project: Path) -> None:
    before = build_css.input_digest(project)
    append(project / "src/jobapply/web/static/vendor/alpine.min.js")
    append(project / build_css.OUTPUT)
    assert build_css.input_digest(project) == before


def test_committed_css_is_up_to_date() -> None:
    assert not build_css.is_stale(), "app.css 過期：跑 python3 scripts/build_css.py 重編"


@pytest.mark.parametrize("stale, code", [(True, 1), (False, 0)])
def test_check_flag_reports_staleness_through_the_exit_code(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], stale: bool, code: int
) -> None:
    monkeypatch.setattr(build_css, "is_stale", lambda: stale)
    assert build_css.main(["--check"]) == code
    assert ("過期" in capsys.readouterr().out) is stale


NAME = "tailwindcss-linux-x64"


def test_download_with_wrong_hash_is_discarded(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="雜湊"):
        build_css.fetch_binary(tmp_path, lambda url: b"fake", NAME)
    assert list(tmp_path.iterdir()) == []


def test_download_with_right_hash_is_kept_and_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = b"real binary"
    monkeypatch.setitem(build_css.SHA256, NAME, hashlib.sha256(content).hexdigest())
    urls: list[str] = []

    def fetch(url: str) -> bytes:
        urls.append(url)
        return content

    path = build_css.fetch_binary(tmp_path, fetch, NAME)
    assert path.read_bytes() == content
    assert path.stat().st_mode & 0o111
    assert urls == [f"{build_css.RELEASE_URL}/{NAME}"]
    assert build_css.fetch_binary(tmp_path, fetch, NAME) == path
    assert len(urls) == 1
