from pathlib import Path

import pytest
import uvicorn

from jobapply import cli
from jobapply.llm import LLMError


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> dict:
    calls: dict = {}

    def fake_run(app, **kwargs) -> None:
        calls["app"] = app
        calls["kwargs"] = kwargs

    monkeypatch.setattr(uvicorn, "run", fake_run)
    return calls


def test_serve_defaults_bind_to_localhost(
    served: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.chdir(tmp_path)
    assert cli.main(["serve", "--llm", "fake"]) == 0
    assert served["kwargs"] == {"host": "127.0.0.1", "port": 8765}
    assert (tmp_path / "data" / "jobapply.db").is_file()
    assert "http://127.0.0.1:8765" in capsys.readouterr().out


def test_serve_uses_given_port_data_and_backend(
    served: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = []
    monkeypatch.setattr(
        cli, "get_llm", lambda name, role="write": seen.append((name, role)) or cli_fake_llm()
    )
    data = tmp_path / "mine"
    assert cli.main(["serve", "--port", "9000", "--data", str(data), "--llm", "cli"]) == 0
    assert served["kwargs"]["port"] == 9000
    assert seen == [("cli", "write"), ("cli", "screen")]
    assert (data / "jobapply.db").is_file()


def test_serve_gives_the_app_a_separate_screening_model(
    served: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    models = {"write": cli_fake_llm(), "screen": cli_fake_llm()}
    monkeypatch.setattr(cli, "get_llm", lambda name, role="write": models[role])
    given = {}

    def spy(store, llm, data, **kwargs):
        given.update(llm=llm, **kwargs)
        return object()

    monkeypatch.setattr(cli, "create_app", spy)
    assert cli.main(["serve", "--data", str(tmp_path / "d"), "--llm", "fake"]) == 0
    assert given["llm"] is models["write"]
    assert given["screen_llm"] is models["screen"]


def cli_fake_llm():
    from jobapply.llm import demo_llm

    return demo_llm()


def test_serve_reports_missing_llm_without_traceback(
    served: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    def broken(name: str, role: str = "write"):
        raise LLMError("找不到可用的模型")

    monkeypatch.setattr(cli, "get_llm", broken)
    assert cli.main(["serve", "--data", str(tmp_path / "d")]) == 2
    captured = capsys.readouterr()
    assert "找不到可用的模型" in captured.err
    assert "Traceback" not in captured.err
    assert "app" not in served
    assert not (tmp_path / "d").exists()


def test_unknown_command_or_backend_is_a_usage_error() -> None:
    with pytest.raises(SystemExit) as no_command:
        cli.main([])
    assert no_command.value.code == 2
    with pytest.raises(SystemExit):
        cli.main(["serve", "--llm", "nope"])
