import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "real_run.py"


def load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("real_run", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_offline_run_walks_all_five_steps(tmp_path: Path) -> None:
    code = load_script().main(["--offline", "--out", str(tmp_path)])

    transcript = (tmp_path / "transcript.md").read_text(encoding="utf-8")
    assert code == 0, transcript
    for title in (
        "步驟一：匯入公版履歷",
        "步驟二：從看板找職缺",
        "步驟三：確認修改",
        "步驟四：產生 PDF",
        "步驟五：填申請表",
    ):
        assert f"## {title}" in transcript
    assert "假申請表的 POST 計數：0" in transcript
    assert "released：False" in transcript
    assert "Backend Engineer" in transcript
    assert len(list(tmp_path.glob("*.png"))) >= 5
    assert (tmp_path / "resume-tailored.pdf").is_file()


def test_missing_resume_without_offline_is_a_usage_error(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as raised:
        load_script().main(["--out", str(tmp_path)])
    assert raised.value.code == 2
