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
        "步驟二：找適合我的職缺",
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
    # 紀錄檔寫出每個階段的數字。3 家公司、每家 4 則：粗篩全留下，
    # 每家 2 則通過、2 則被擋；通過的 6 則只對前 5 則提案
    assert "抓了 3 家公司、0 家失敗，抓取花了 " in transcript
    assert "公司名單抓回 12 則、符合地點與簽證條件 12 則、進粗篩 12 則" in transcript
    assert "模型打分 12 則、通過 6 則、新建修改提案 5 份" in transcript
    assert "結果頁通過的清單 6 列" in transcript
    assert "展開「看被擋掉的」：6 列" in transcript
    assert "Field Engineer" in transcript
    assert (tmp_path / "02-通過的清單.png").is_file()
    assert (tmp_path / "02-被擋掉的.png").is_file()
    for name in (
        "01-匯入履歷",
        "02-通過的清單",
        "02-被擋掉的",
        "03-確認修改",
        "04-產生PDF",
        "05-填申請表",
    ):
        narrow = tmp_path / f"{name}-700.png"
        assert narrow.is_file() and narrow.stat().st_size > 0, name
    assert "橫向超出" not in transcript


def test_missing_resume_without_offline_is_a_usage_error(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as raised:
        load_script().main(["--out", str(tmp_path)])
    assert raised.value.code == 2
