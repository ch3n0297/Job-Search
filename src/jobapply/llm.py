"""可替換的模型後端：Anthropic API、本機 `claude -p`、測試與示範用的假後端。

AnthropicLLM 這一輪沒有金鑰可以實跑，只用注入的假 client 測過，沒有對真的 API 驗證過。
"""

import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from typing import Literal, Protocol

import anthropic
from pydantic import BaseModel, ValidationError

_SITES = ("linkedin.com", "github.com")
_DEMO_SKILLS = ("Python", "React", "TypeScript", "FastAPI", "SQL")


class LLMError(Exception):
    """模型後端失敗。不接住，讓呼叫端看到。"""


class LLM(Protocol):
    name: str

    def complete[T: BaseModel](self, system: str, user: str, schema: type[T]) -> T: ...


class FakeLLM:
    """照 schema 找 handler 回答，並記錄每次呼叫。"""

    name = "fake"

    def __init__(
        self,
        handlers: dict[type[BaseModel], Callable[[str, str], BaseModel]] | None = None,
    ) -> None:
        self.handlers = handlers or {}
        self.calls: list[tuple[str, str, type[BaseModel]]] = []

    def complete[T: BaseModel](self, system: str, user: str, schema: type[T]) -> T:
        self.calls.append((system, user, schema))
        handler = self.handlers.get(schema)
        if handler is None:
            raise LLMError(f"FakeLLM 沒有 {schema.__name__} 的 handler")
        result = handler(system, user)
        if not isinstance(result, schema):
            raise LLMError(
                f"FakeLLM 的 handler 回了 {type(result).__name__}，不是 {schema.__name__}"
            )
        return result


class ClaudeCliLLM:
    """用本機 `claude -p`，吃使用者已登入的訂閱。"""

    name = "cli"

    def __init__(
        self,
        model: str = "opus",
        binary: str = "claude",
        runner=subprocess.run,
        timeout: int = 300,
    ) -> None:
        self.model = model
        self.binary = binary
        self.runner = runner
        self.timeout = timeout

    def complete[T: BaseModel](self, system: str, user: str, schema: type[T]) -> T:
        cmd = [
            self.binary,
            "-p",
            "--output-format",
            "json",
            "--model",
            self.model,
            "--tools",
            "",
            "--strict-mcp-config",
            "--setting-sources",
            "",
            "--system-prompt",
            system,
            "--json-schema",
            json.dumps(schema.model_json_schema()),
        ]
        try:
            proc = self.runner(
                cmd, input=user, capture_output=True, text=True, timeout=self.timeout
            )
        except subprocess.TimeoutExpired as exc:
            raise LLMError(f"claude 逾時（{self.timeout} 秒）") from exc
        except OSError as exc:
            raise LLMError(f"無法執行 {self.binary}：{exc}") from exc
        if proc.returncode != 0:
            raise LLMError(f"claude 離開碼 {proc.returncode}：{proc.stderr[:500]}")
        try:
            envelope = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise LLMError("claude 的輸出不是 JSON") from exc
        if not isinstance(envelope, dict):
            raise LLMError("claude 的輸出不是 JSON 物件")
        if envelope.get("is_error") or envelope.get("subtype") != "success":
            raise LLMError(f"claude 回報錯誤：{str(envelope.get('result', ''))[:500]}")
        payload = envelope.get("structured_output")
        if payload is None:
            try:
                payload = json.loads(envelope.get("result") or "")
            except (json.JSONDecodeError, TypeError) as exc:
                raise LLMError("claude 沒有回結構化結果") from exc
        try:
            return schema.model_validate(payload)
        except ValidationError as exc:
            raise LLMError(f"claude 的結果不符 schema：{exc}") from exc


class AnthropicLLM:
    """用 Anthropic API（需要 ANTHROPIC_API_KEY）。"""

    name = "api"

    def __init__(self, model: str = "claude-opus-5-5", client=None) -> None:
        self.model = model
        self.client = client

    def complete[T: BaseModel](self, system: str, user: str, schema: type[T]) -> T:
        try:
            if self.client is None:
                self.client = anthropic.Anthropic()
            response = self.client.messages.parse(
                model=self.model,
                max_tokens=16000,
                system=system,
                messages=[{"role": "user", "content": user}],
                output_format=schema,
            )
        except anthropic.AnthropicError as exc:
            raise LLMError(f"Anthropic API 失敗：{exc}") from exc
        except ValueError as exc:  # 含 pydantic.ValidationError：結果不符 schema
            raise LLMError(f"模型的結果無法解析：{exc}") from exc
        if response.stop_reason == "max_tokens":
            raise LLMError("模型的輸出被截斷（max_tokens）")
        if response.stop_reason == "refusal":
            raise LLMError("模型拒絕了這個請求")
        if response.parsed_output is None:
            raise LLMError("模型沒有回可解析的結果")
        return response.parsed_output


_MODELS = {
    "api": {"write": "claude-sonnet-5-5", "screen": "claude-haiku-5-5"},
    "cli": {"write": "sonnet", "screen": "haiku"},
}
_MODEL_ENV = {"write": "JOBAPPLY_MODEL", "screen": "JOBAPPLY_SCREEN_MODEL"}


def get_llm(name: str | None = None, role: Literal["write", "screen"] = "write") -> LLM:
    """write 產生修改提案與整理履歷；screen 逐則打分，用比較便宜的模型。"""
    name = name or os.environ.get("JOBAPPLY_LLM") or "auto"
    model = os.environ.get(_MODEL_ENV[role])
    if name == "auto":
        if os.environ.get("ANTHROPIC_API_KEY"):
            name = "api"
        elif shutil.which("claude"):
            name = "cli"
        else:
            raise LLMError(
                "找不到可用的模型：請設定環境變數 ANTHROPIC_API_KEY（用 API），"
                "或安裝並登入 Claude Code，讓 `claude` 指令可用（用本機 CLI）"
            )
    if name == "fake":
        return demo_llm()
    if name == "cli":
        return ClaudeCliLLM(model=model or _MODELS["cli"][role])
    if name == "api":
        return AnthropicLLM(model=model or _MODELS["api"][role])
    raise LLMError(f"不認得的模型後端：{name}（可用：auto、cli、api、fake）")


def demo_llm() -> FakeLLM:
    """不用模型也能走完整個流程的固定行為。"""
    from jobapply.match import Rating, RatingBatch
    from jobapply.outline import ResumeFacts
    from jobapply.resume_import import MarkdownDoc
    from jobapply.tailor import Proposal, ProposedEdit

    def import_md(system: str, user: str) -> MarkdownDoc:
        lines = [line for line in user.splitlines() if line.strip()]
        if any(line.startswith("# ") for line in lines):
            return MarkdownDoc(markdown=user)
        name, rest = (lines[0], lines[1:]) if lines else ("", [])
        body = "\n\n".join(rest)
        return MarkdownDoc(markdown=f"# {name}\n\n## Summary\n\n{body}\n")

    def propose(system: str, user: str) -> Proposal:
        listing = user.rpartition("TARGETS:\n")[2]
        bullets = []
        for line in listing.splitlines():
            target_id, _, text = line.partition("\t")
            if ".b" in target_id and text:
                bullets.append((target_id, text))
        edits = []
        if len(bullets) >= 1:
            target_id, text = bullets[0]
            edits.append(
                ProposedEdit(
                    target_id=target_id,
                    op="rewrite",
                    after=f"Successfully {text[:1].lower()}{text[1:]}",
                    reason="示範：句首加上強調詞，守衛會直接放行。",
                )
            )
        if len(bullets) >= 2:
            target_id, text = bullets[1]
            edits.append(
                ProposedEdit(
                    target_id=target_id,
                    op="rewrite",
                    after=f"{text.rstrip('.')} on Kubernetes with 99.9% uptime.",
                    reason="示範：加了履歷沒有的技術與數字，守衛會擋下。",
                )
            )
        if len(bullets) >= 3:
            edits.append(
                ProposedEdit(
                    target_id=bullets[-1][0],
                    op="hide",
                    after="",
                    reason="示範：這條和職缺關聯較低，建議隱藏。",
                )
            )
        return Proposal(edits=edits)

    def extract_facts(system: str, user: str) -> ResumeFacts:
        lines = [line.strip("# ").strip() for line in user.splitlines() if line.strip()]
        name = lines[0].split() if lines else []
        email = re.search(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", user)
        phone = re.search(r"(?:\+\d{1,2}[\s.-])?\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}", user)
        words = [word.strip(",;|()") for word in user.split()]
        link = {site: next((w for w in words if site in w), "") for site in _SITES}
        lowered = user.lower()
        return ResumeFacts(
            first_name=name[0] if name else "",
            last_name=name[-1] if len(name) > 1 else "",
            email=email[0] if email else "",
            phone=phone[0] if phone else "",
            linkedin=link["linkedin.com"],
            github=link["github.com"],
            website="",
            location="",
            titles=[],
            seniority="mid",
            years=None,
            skills=[skill for skill in _DEMO_SKILLS if skill.lower() in lowered],
            domains=["Web applications"],
            target_roles=["Software Engineer", "Full-Stack Engineer", "Solutions Engineer"],
            summary="Engineer with hands-on experience in the skills listed on the resume.",
        )

    def rate_jobs(system: str, user: str) -> RatingBatch:
        outline_json, _, listing = user.removeprefix("RESUME OUTLINE:\n").partition("\n\nJOBS:\n")
        skills = [skill.lower() for skill in json.loads(outline_json)["skills"]]
        ratings = []
        for block in re.split(r"^--- job_id: ", listing, flags=re.MULTILINE)[1:]:
            job_id, _, text = block.partition("\n")
            hits = sum(1 for skill in skills if skill in text.lower())
            ratings.append(
                Rating(
                    job_id=job_id,
                    skills=min(5, 2 * hits),
                    level=4 if hits else 1,
                    domain=3 if hits else 1,
                    reason=f"示範：職缺文字提到履歷的 {hits} 項技能。",
                    gap="" if hits else "示範：職缺文字沒有提到履歷的任何技能。",
                )
            )
        return RatingBatch(ratings=ratings)

    return FakeLLM(
        {
            MarkdownDoc: import_md,
            Proposal: propose,
            ResumeFacts: extract_facts,
            RatingBatch: rate_jobs,
        }
    )
