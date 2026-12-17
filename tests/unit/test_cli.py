import json
import time
from pathlib import Path

import httpx
import pytest
import uvicorn

from jobapply import cli, discover
from jobapply.llm import LLMError
from jobapply.models import Job
from jobapply.store import Store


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


def test_serve_wires_the_public_list_into_the_app(
    served: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    given = {}

    def spy(store, llm, data, **kwargs):
        given.update(kwargs)
        return object()

    monkeypatch.setattr(cli, "create_app", spy)
    assert cli.main(["serve", "--data", str(tmp_path / "d"), "--llm", "fake"]) == 0
    assert given["lister"] is discover.default_lister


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


# --- fetch-content ---

POSTING_PAGE = (
    '<html><head><script type="application/ld+json">'
    + json.dumps(
        {
            "@type": "JobPosting",
            "title": "Robotics Engineer",
            "description": "<p>Build robots</p>",
        }
    )
    + "</script></head></html>"
)


class FetchWorld:
    """fetch-content 用的假世界：假網站、記下建出來的 httpx.Client 與 Store、不真的睡。"""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.clients: list[httpx.Client] = []
        self.stores: list[Store] = []
        self.closed_stores: list[Store] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.url.path.startswith("/later/"):
            return httpx.Response(429)
        if request.url.path.endswith("/nothing"):
            return httpx.Response(200, text="<p>nothing</p>")
        return httpx.Response(200, text=POSTING_PAGE)

    def jobs_requested(self) -> list[str]:
        return [str(r.url) for r in self.requests if r.url.path != "/robots.txt"]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> FetchWorld:
    world = FetchWorld()
    real_client = httpx.Client
    real_store = Store

    def make_client(**kwargs) -> httpx.Client:
        client = real_client(transport=httpx.MockTransport(world.handler), **kwargs)
        world.clients.append(client)
        return client

    class SpyStore(real_store):
        def __init__(self, path) -> None:
            super().__init__(path)
            world.stores.append(self)

        def close(self) -> None:
            world.closed_stores.append(self)
            super().close()

    def no_model(*args, **kwargs):
        raise AssertionError("fetch-content 不該要模型")

    monkeypatch.setattr(httpx, "Client", make_client)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    monkeypatch.setattr(cli, "Store", SpyStore)
    monkeypatch.setattr(cli, "get_llm", no_model)
    return world


def seed_jobs(data: Path, *jobs: Job) -> None:
    data.mkdir(parents=True, exist_ok=True)
    store = Store(data / "jobapply.db")
    store.upsert_jobs(list(jobs))
    store.close()


def listed(job_id: str, url: str, **fields: object) -> Job:
    values: dict[str, object] = {
        "id": job_id,
        "source": "list",
        "company": "Acme Robotics",
        "title": f"Engineer {job_id}",
        "url": url,
    }
    values.update(fields)
    return Job.model_validate(values)


def read_job(data: Path, job_id: str) -> Job:
    store = Store(data / "jobapply.db")
    found = store.get_job(job_id)
    store.close()
    assert found is not None
    return found


def test_fetch_content_fills_jobs_and_prints_each_line_and_a_summary(
    world: FetchWorld, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    data = tmp_path / "data"
    seed_jobs(
        data,
        listed("j1", "https://a.example.com/jobs/1"),
        listed("j2", "https://b.example.com/nothing"),
    )
    assert cli.main(["fetch-content", "--data", str(data)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines == [
        "ok\tAcme Robotics\tEngineer j1",
        "no_data\tAcme Robotics\tEngineer j2",
        "處理 2 則：有內文 1、沒有結構化資料 1、被擋 0、稍後再試 0、錯誤 0",
    ]
    assert read_job(data, "j1").description == "Build robots"
    assert read_job(data, "j2").content_status == "no_data"


def test_fetch_content_closes_the_client_and_the_store(world: FetchWorld, tmp_path: Path) -> None:
    data = tmp_path / "data"
    seed_jobs(data, listed("j1", "https://a.example.com/jobs/1"))
    assert cli.main(["fetch-content", "--data", str(data)]) == 0
    assert len(world.clients) == 1
    assert world.clients[0].is_closed
    assert world.closed_stores == world.stores
    assert len(world.stores) == 1


def test_fetch_content_closes_everything_when_the_run_blows_up(
    world: FetchWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def explode(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(cli, "fill_missing", explode)
    with pytest.raises(RuntimeError):
        cli.main(["fetch-content", "--data", str(tmp_path / "data")])
    assert world.clients[0].is_closed
    assert world.closed_stores == world.stores
    assert len(world.stores) == 1


def test_fetch_content_limit_and_retry_are_passed_on(
    world: FetchWorld, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    data = tmp_path / "data"
    seed_jobs(
        data,
        listed("j1", "https://a.example.com/jobs/1"),
        listed("j2", "https://a.example.com/jobs/2"),
        listed("j3", "https://a.example.com/nothing", content_status="no_data"),
        listed("j4", "https://b.example.com/nothing", content_status="no_data"),
    )
    assert cli.main(["fetch-content", "--data", str(data), "--limit", "1"]) == 0
    assert "處理 1 則" in capsys.readouterr().out
    assert read_job(data, "j2").content_status == ""
    assert cli.main(["fetch-content", "--data", str(data)]) == 0
    assert "處理 1 則" in capsys.readouterr().out
    assert cli.main(["fetch-content", "--data", str(data), "--retry"]) == 0
    summary = "處理 2 則：有內文 0、沒有結構化資料 2、被擋 0、稍後再試 0、錯誤 0"
    assert summary in capsys.readouterr().out
    assert world.jobs_requested().count("https://a.example.com/nothing") == 1


def test_fetch_content_negative_limit_is_a_usage_error(world: FetchWorld, tmp_path: Path) -> None:
    data = tmp_path / "data"
    seed_jobs(data, listed("j1", "https://a.example.com/jobs/1"))
    with pytest.raises(SystemExit) as refused:
        cli.main(["fetch-content", "--data", str(data), "--limit", "-1"])
    assert refused.value.code == 2
    assert world.stores == []
    assert world.requests == []
    assert read_job(data, "j1").content_status == ""


def test_fetch_content_closes_the_store_when_the_client_cannot_be_built(
    world: FetchWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(**kwargs):
        raise RuntimeError("no client")

    monkeypatch.setattr(httpx, "Client", broken)
    with pytest.raises(RuntimeError):
        cli.main(["fetch-content", "--data", str(tmp_path / "data")])
    assert len(world.stores) == 1
    assert world.closed_stores == world.stores


def test_fetch_content_summary_mentions_skipped_jobs_only_when_there_are_some(
    world: FetchWorld,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    class Summary:
        tried, ok, no_data, blocked, later, error = 6, 1, 0, 0, 3, 1

        def __init__(self, skipped: int) -> None:
            self.skipped = skipped

    for skipped, tail in ((1, "、略過 1"), (0, "")):
        monkeypatch.setattr(cli, "fill_missing", lambda *a, _s=skipped, **k: Summary(_s))
        assert cli.main(["fetch-content", "--data", str(tmp_path / "data")]) == 0
        expected = f"處理 6 則：有內文 1、沒有結構化資料 0、被擋 0、稍後再試 3、錯誤 1{tail}"
        assert capsys.readouterr().out.splitlines() == [expected]


def test_fetch_content_prints_one_clean_line_for_a_title_with_control_characters(
    world: FetchWorld, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    data = tmp_path / "data"
    odd = {"title": "Red\x1b[31m\nTitle", "company": "Ac\rme"}
    seed_jobs(data, listed("j1", "https://a.example.com/jobs/1", **odd))
    assert cli.main(["fetch-content", "--data", str(data)]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out
    assert "\r" not in out
    assert out.splitlines()[0] == "ok\tAc me\tRed [31m Title"
    assert len(out.splitlines()) == 2


def test_fetch_content_with_nothing_to_do_still_finishes(
    world: FetchWorld, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    assert cli.main(["fetch-content", "--data", str(tmp_path / "data")]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "處理 0 則：有內文 0、沒有結構化資料 0、被擋 0、稍後再試 0、錯誤 0"
    ]
    assert world.requests == []


def test_fetch_content_429_is_reported_as_later_and_tried_again_next_time(
    world: FetchWorld, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    data = tmp_path / "data"
    seed_jobs(
        data,
        listed("j1", "https://a.example.com/jobs/1"),
        listed("j2", "https://c.example.com/later/1"),
        listed("j3", "https://c.example.com/later/2"),
    )
    assert cli.main(["fetch-content", "--data", str(data)]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "ok\tAcme Robotics\tEngineer j1",
        "later\tAcme Robotics\tEngineer j2",
        "later\tAcme Robotics\tEngineer j3",
        "處理 3 則：有內文 1、沒有結構化資料 0、被擋 0、稍後再試 2、錯誤 0",
    ]
    assert world.jobs_requested().count("https://c.example.com/later/1") == 1
    assert "https://c.example.com/later/2" not in world.jobs_requested()
    assert read_job(data, "j2").content_status == ""
    assert cli.main(["fetch-content", "--data", str(data)]) == 0
    assert "處理 2 則" in capsys.readouterr().out
    assert world.jobs_requested().count("https://c.example.com/later/1") == 2
