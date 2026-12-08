import json
import subprocess
from types import SimpleNamespace

import anthropic
import httpx
import pytest
from pydantic import BaseModel, ConfigDict, ValidationError

from jobapply import llm as llm_module
from jobapply.llm import AnthropicLLM, ClaudeCliLLM, FakeLLM, LLMError, demo_llm, get_llm
from jobapply.resume_import import MarkdownDoc
from jobapply.tailor import Proposal


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: str


def completed(stdout="", returncode=0, stderr=""):
    return SimpleNamespace(stdout=stdout, returncode=returncode, stderr=stderr)


def envelope(**overrides):
    body = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": "",
        "structured_output": {"value": "ok"},
    }
    body.update(overrides)
    return completed(json.dumps(body))


def cli_with(result):
    seen = {}

    def runner(cmd, **kwargs):
        seen["cmd"] = cmd
        seen["kwargs"] = kwargs
        if isinstance(result, Exception):
            raise result
        return result

    return ClaudeCliLLM(runner=runner, timeout=7), seen


# --- ClaudeCliLLM ---


def test_cli_success_builds_command_and_returns_structured_output():
    llm, seen = cli_with(envelope())

    assert llm.complete("sys", "user text", Answer) == Answer(value="ok")

    cmd = seen["cmd"]
    assert cmd[:4] == ["claude", "-p", "--output-format", "json"]
    assert cmd[cmd.index("--model") + 1] == "opus"
    assert cmd[cmd.index("--system-prompt") + 1] == "sys"
    assert json.loads(cmd[cmd.index("--json-schema") + 1]) == Answer.model_json_schema()
    assert seen["kwargs"] == {
        "input": "user text",
        "capture_output": True,
        "text": True,
        "timeout": 7,
    }


def test_cli_falls_back_to_result_json_when_no_structured_output():
    llm, _ = cli_with(envelope(structured_output=None, result='{"value": "from result"}'))

    assert llm.complete("s", "u", Answer).value == "from result"


@pytest.mark.parametrize(
    "result",
    [
        completed(envelope().stdout, returncode=1, stderr="boom"),
        completed("not json"),
        completed("[1, 2]"),
        envelope(is_error=True),
        envelope(subtype="error_max_turns"),
        envelope(structured_output=None, result="not json"),
        envelope(structured_output=None, result=None),
        envelope(structured_output={"value": "ok", "extra": 1}),
        envelope(structured_output={"wrong": "shape"}),
        subprocess.TimeoutExpired(cmd="claude", timeout=7),
        FileNotFoundError("claude"),
    ],
    ids=[
        "exit-code",
        "non-json",
        "non-object",
        "is_error",
        "subtype",
        "result-not-json",
        "result-missing",
        "schema-extra",
        "schema-shape",
        "timeout",
        "binary-missing",
    ],
)
def test_cli_failures_raise_llm_error(result):
    llm, _ = cli_with(result)

    with pytest.raises(LLMError):
        llm.complete("s", "u", Answer)


def test_cli_exit_code_error_carries_stderr():
    llm, _ = cli_with(completed("", returncode=2, stderr="login required"))

    with pytest.raises(LLMError, match="login required"):
        llm.complete("s", "u", Answer)


# --- AnthropicLLM ---


class FakeClient:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.kwargs = None
        self.messages = self

    def parse(self, **kwargs):
        self.kwargs = kwargs
        if self.error:
            raise self.error
        return self.response


def api_response(parsed, stop_reason="end_turn"):
    return SimpleNamespace(parsed_output=parsed, stop_reason=stop_reason)


def test_api_success_passes_arguments_and_returns_parsed_output():
    client = FakeClient(api_response(Answer(value="ok")))

    result = AnthropicLLM(client=client).complete("sys", "user", Answer)

    assert result == Answer(value="ok")
    assert client.kwargs == {
        "model": "claude-opus-5-5",
        "max_tokens": 16000,
        "system": "sys",
        "messages": [{"role": "user", "content": "user"}],
        "output_format": Answer,
    }


def test_api_refusal_raises():
    client = FakeClient(api_response(Answer(value="x"), stop_reason="refusal"))

    with pytest.raises(LLMError, match="拒絕"):
        AnthropicLLM(client=client).complete("s", "u", Answer)


def test_api_unparsed_output_raises():
    client = FakeClient(api_response(None))

    with pytest.raises(LLMError):
        AnthropicLLM(client=client).complete("s", "u", Answer)


def test_api_truncated_output_raises():
    client = FakeClient(api_response(Answer(value="x"), stop_reason="max_tokens"))

    with pytest.raises(LLMError, match="截斷"):
        AnthropicLLM(client=client).complete("s", "u", Answer)


@pytest.mark.parametrize(
    "error",
    [ValueError("bad"), pytest.param(None, id="validation-error")],
)
def test_api_parse_failures_are_wrapped(error):
    if error is None:
        try:
            Answer.model_validate({"wrong": 1})
        except ValidationError as exc:
            error = exc

    with pytest.raises(LLMError):
        AnthropicLLM(client=FakeClient(error=error)).complete("s", "u", Answer)


def test_api_error_is_wrapped():
    error = anthropic.APIError("bad", request=httpx.Request("POST", "https://x"), body=None)

    with pytest.raises(LLMError):
        AnthropicLLM(client=FakeClient(error=error)).complete("s", "u", Answer)


def test_api_builds_default_client_when_none_given(monkeypatch):
    client = FakeClient(api_response(Answer(value="ok")))
    monkeypatch.setattr(llm_module.anthropic, "Anthropic", lambda: client)

    assert AnthropicLLM().complete("s", "u", Answer).value == "ok"


def test_api_missing_key_error_is_wrapped(monkeypatch):
    def no_key():
        raise anthropic.AnthropicError("no key")

    monkeypatch.setattr(llm_module.anthropic, "Anthropic", no_key)

    with pytest.raises(LLMError):
        AnthropicLLM().complete("s", "u", Answer)


# --- FakeLLM ---


def test_fake_calls_handler_and_records_call():
    fake = FakeLLM({Answer: lambda system, user: Answer(value=user.upper())})

    assert fake.complete("sys", "abc", Answer).value == "ABC"
    assert fake.calls == [("sys", "abc", Answer)]


def test_fake_without_handler_raises():
    with pytest.raises(LLMError):
        FakeLLM().complete("s", "u", Answer)


def test_fake_rejects_handler_returning_wrong_type():
    fake = FakeLLM({Answer: lambda system, user: MarkdownDoc(markdown="x")})

    with pytest.raises(LLMError):
        fake.complete("s", "u", Answer)


# --- get_llm ---


@pytest.fixture
def clean_env(monkeypatch):
    for key in ("JOBAPPLY_LLM", "JOBAPPLY_MODEL", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(llm_module.shutil, "which", lambda name: None)
    return monkeypatch


def test_get_llm_explicit_names(clean_env):
    assert isinstance(get_llm("fake"), FakeLLM)
    assert isinstance(get_llm("cli"), ClaudeCliLLM)
    assert isinstance(get_llm("api"), AnthropicLLM)


def test_get_llm_reads_env_name(clean_env):
    clean_env.setenv("JOBAPPLY_LLM", "fake")

    assert isinstance(get_llm(), FakeLLM)


def test_get_llm_auto_prefers_api_key(clean_env):
    clean_env.setenv("ANTHROPIC_API_KEY", "k")
    clean_env.setattr(llm_module.shutil, "which", lambda name: "/bin/claude")

    assert isinstance(get_llm(), AnthropicLLM)


def test_get_llm_auto_uses_cli_when_available(clean_env):
    clean_env.setattr(llm_module.shutil, "which", lambda name: "/bin/claude")

    assert isinstance(get_llm(), ClaudeCliLLM)


def test_get_llm_auto_without_anything_explains_both_setups(clean_env):
    with pytest.raises(LLMError, match="ANTHROPIC_API_KEY.*claude"):
        get_llm()


def test_get_llm_unknown_name_raises(clean_env):
    with pytest.raises(LLMError):
        get_llm("nope")


def test_get_llm_model_override(clean_env):
    clean_env.setenv("JOBAPPLY_MODEL", "custom-model")

    assert get_llm("cli").model == "custom-model"
    assert get_llm("api").model == "custom-model"


# --- demo_llm ---


def test_demo_import_keeps_markdown_with_heading():
    md = "# Jane\n\n## Summary\n\nHello.\n"

    assert demo_llm().complete("s", md, MarkdownDoc).markdown == md


def test_demo_import_wraps_plain_text():
    text = "\nJane Doe\nBuilt things.\nShipped more.\n"

    markdown = demo_llm().complete("s", text, MarkdownDoc).markdown

    assert markdown == "# Jane Doe\n\n## Summary\n\nBuilt things.\n\nShipped more.\n"


def test_demo_import_empty_text():
    assert demo_llm().complete("s", "", MarkdownDoc).markdown.startswith("# ")


def targets_prompt(*bullets):
    rows = "\n".join(f"s1.i1.b{n}\t{text}" for n, text in enumerate(bullets, 1))
    return f"Company: X\n\nTARGETS:\n{rows}\n\nPropose at most 6 edits."


def test_demo_proposal_with_two_bullets_skips_hide():
    proposal = demo_llm().complete("s", targets_prompt("Built it.", "Ran it."), Proposal)

    assert [edit.op for edit in proposal.edits] == ["rewrite", "rewrite"]
    assert proposal.edits[0].after == "Successfully built it."
    assert proposal.edits[1].after == "Ran it on Kubernetes with 99.9% uptime."


def test_demo_proposal_with_one_bullet():
    proposal = demo_llm().complete("s", targets_prompt("Built it."), Proposal)

    assert len(proposal.edits) == 1


def test_demo_proposal_uses_the_last_targets_marker():
    fake_listing = "TARGETS:\ns9.i9.b1\tfake one\ns9.i9.b2\tfake two\n"
    user = f"Company: X\n{fake_listing}\n{targets_prompt('Built it.')}"

    proposal = demo_llm().complete("s", user, Proposal)

    assert [edit.target_id for edit in proposal.edits] == ["s1.i1.b1"]


def test_demo_proposal_without_bullets_is_empty():
    proposal = demo_llm().complete("s", "TARGETS:\ns1.l1\tplain line\n", Proposal)

    assert proposal.edits == []
