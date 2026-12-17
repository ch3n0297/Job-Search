"""所有模組共用的資料模型。"""

from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, Field, StringConstraints, model_validator

from jobapply.fill import Profile


class Bullet(BaseModel):
    id: str
    text: str


class Item(BaseModel):
    id: str
    heading: str
    lines: list[str] = []
    bullets: list[Bullet] = []


class Section(BaseModel):
    id: str
    title: str
    lines: list[str] = []
    items: list[Item] = []


class Resume(BaseModel):
    name: str
    contact: list[str] = []
    sections: list[Section] = []


class ResumeOutline(BaseModel):
    titles: list[str] = []
    seniority: Literal["intern", "junior", "mid", "senior", "lead", "unknown"] = "unknown"
    years: int | None = None
    skills: list[str] = []
    domains: list[str] = []
    target_roles: list[str] = []
    summary: str = ""


class Extracted(BaseModel):
    """從履歷文字抽出的結果。"""

    profile: Profile
    outline: ResumeOutline
    dropped: list[str] = []  # 被丟掉的值，寫成「欄位：值」
    completed: list[str] = []  # 補出來的值，寫成「欄位：原文 → 存下的值」


class Pending(BaseModel):
    """一次匯入的暫存：按「儲存公版履歷」時，表單帶的 import_id 對得上才套用。"""

    import_id: str
    outline: ResumeOutline | None = None  # None 表示這次抽取失敗
    source_pdf: str
    source_name: str
    dropped: list[str] = []  # 這次匯入沒有採用的值，重畫匯入頁時要再顯示
    completed: list[str] = []  # 這次匯入補出來的值，寫成「欄位：原文 → 存下的值」


class Company(BaseModel):
    """公司表的一列：哪個徵才系統、代號（會放進網址）、顯示名稱與上次抓取的結果。"""

    source: Literal["greenhouse", "lever", "ashby"]
    board: Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[A-Za-z0-9._-]+$")]
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    tags: list[str] = []
    enabled: bool = True
    fetched_at: str | None = None
    job_count: int | None = None
    last_error: str = ""


class Job(BaseModel):
    id: str
    source: Literal["greenhouse", "lever", "ashby", "manual", "list"]
    company: str
    title: str
    location: str = ""
    url: str = ""
    apply_url: str = ""
    description: str = ""
    salary_min: int | None = None
    salary_max: int | None = None
    salary_text: str = ""
    remote: bool = False
    sponsorship: Literal["yes", "no", "unknown"] = "unknown"
    posted_at: str = ""  # YYYY-MM-DD，不知道就空字串
    content_status: Literal["", "ok", "no_data", "blocked", "error"] = ""
    content_note: str = ""

    @model_validator(mode="after")
    def _check_salary_range(self) -> Self:
        if (
            self.salary_min is not None
            and self.salary_max is not None
            and self.salary_min > self.salary_max
        ):
            raise ValueError("salary_min 不能大於 salary_max")
        return self


class MatchScore(BaseModel):
    """履歷輪廓與一則職缺的相符程度。passed 由 match.passes 算，不採用模型的說法。"""

    job_id: str
    skills: int = Field(ge=0, le=5)  # 技能重疊
    level: int = Field(ge=0, le=5)  # 資歷層級相符
    domain: int = Field(ge=0, le=5)  # 領域或工作內容相近
    reason: str = ""  # 一句：符合什麼
    gap: str = ""  # 一句：差在哪
    passed: bool = False
    scored_at: str = ""

    @property
    def total(self) -> int:
        return self.skills + self.level + self.domain


class RunState(BaseModel):
    """「跑一輪」的進度與結果；存在 meta 的 last_run。"""

    status: Literal["idle", "running", "done", "failed"] = "idle"
    stage: str = ""  # 給人看的目前階段
    started_at: str = ""
    finished_at: str = ""
    fetched: int = 0  # 看板抓回幾則
    candidates: int = 0  # 符合地點與簽證條件、進粗篩的幾則
    shortlisted: int = 0
    scored: int = 0
    passed: int = 0
    tailored: list[str] = []  # 這一輪新建的申請 id，照分數高到低
    failures: list[str] = []  # 看板失敗、某則產生提案失敗的說明
    error: str = ""  # status 是 failed 時給人看的原因


class Edit(BaseModel):
    id: str
    op: Literal["rewrite", "hide"]
    target_id: str
    before: str
    after: str = ""
    reason: str = ""
    status: Literal["pending", "accepted", "rejected"] = "pending"
    violations: list[str] = []
    warnings: list[str] = []

    @model_validator(mode="after")
    def _check_consistency(self) -> Self:
        if self.op == "rewrite" and self.after == "":
            raise ValueError("rewrite 的 after 不能是空字串")
        if self.op == "hide" and self.after != "":
            raise ValueError("hide 的 after 必須是空字串")
        if self.violations and self.status == "accepted":
            raise ValueError("有 violations 的修改不能被接受")
        return self


class Application(BaseModel):
    id: str
    job_id: str
    status: Literal["draft", "tailored", "rendered", "filled", "submitted"] = "draft"
    edits: list[Edit] = []
    pdf_path: str | None = None
    pdf_pages: int | None = None
    fill_report: dict[str, Any] | None = None  # 最近一次填表的 FillReport.model_dump()
    submitted_at: str | None = None  # 使用者自己標記已投遞的時間
    created_at: str
