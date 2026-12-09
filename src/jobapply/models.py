"""所有模組共用的資料模型。"""

from typing import Any, Literal, Self

from pydantic import BaseModel, model_validator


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


class Job(BaseModel):
    id: str
    source: Literal["greenhouse", "lever", "ashby", "manual"]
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

    @model_validator(mode="after")
    def _check_salary_range(self) -> Self:
        if (
            self.salary_min is not None
            and self.salary_max is not None
            and self.salary_min > self.salary_max
        ):
            raise ValueError("salary_min 不能大於 salary_max")
        return self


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
