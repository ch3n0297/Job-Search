"""SQLite 儲存層：資料以 JSON 存在文字欄位。"""

import functools
import json
import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Concatenate

from jobapply.fill import Profile
from jobapply.models import Application, Company, Job, MatchScore, Pending, ResumeOutline

_SCHEMA = """
CREATE TABLE IF NOT EXISTS resume (
    slot INTEGER PRIMARY KEY CHECK (slot = 1),
    markdown TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS profile (
    slot INTEGER PRIMARY KEY CHECK (slot = 1),
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS applications (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS matches (
    job_id TEXT PRIMARY KEY,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS companies (
    source TEXT NOT NULL,
    board TEXT NOT NULL,
    name TEXT NOT NULL,
    tags TEXT NOT NULL,
    enabled INTEGER NOT NULL,
    fetched_at TEXT,
    job_count INTEGER,
    last_error TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (source, board)
);
"""

_UPSERT_COMPANY = (
    "INSERT INTO companies (source, board, name, tags, enabled) VALUES (?, ?, ?, ?, ?) "
    "ON CONFLICT(source, board) DO UPDATE SET "
    "name = excluded.name, tags = excluded.tags, enabled = excluded.enabled"
)


def _company_row(company: Company) -> tuple[str, str, str, str, int]:
    return (
        company.source,
        company.board,
        company.name,
        json.dumps(company.tags),
        int(company.enabled),
    )


def _locked[**P, R](
    method: Callable[Concatenate["Store", P], R],
) -> Callable[Concatenate["Store", P], R]:
    """同一時間只讓一個執行緒碰連線（Web 服務的路由跑在執行緒池裡）。"""

    @functools.wraps(method)
    def wrapper(self: "Store", *args: P.args, **kwargs: P.kwargs) -> R:
        with self._lock:
            return method(self, *args, **kwargs)

    return wrapper


class Store:
    def __init__(self, path: str | Path) -> None:
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    @_locked
    def save_profile(self, profile: Profile) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO profile (slot, data) VALUES (1, ?) "
                "ON CONFLICT(slot) DO UPDATE SET data = excluded.data",
                (profile.model_dump_json(),),
            )

    @_locked
    def get_profile(self) -> Profile:
        row = self._conn.execute("SELECT data FROM profile WHERE slot = 1").fetchone()
        return Profile() if row is None else Profile.model_validate_json(row[0])

    @_locked
    def save_resume(self, md: str) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO resume (slot, markdown) VALUES (1, ?) "
                "ON CONFLICT(slot) DO UPDATE SET markdown = excluded.markdown",
                (md,),
            )

    @_locked
    def get_resume(self) -> str | None:
        row = self._conn.execute("SELECT markdown FROM resume WHERE slot = 1").fetchone()
        return None if row is None else row[0]

    @_locked
    def upsert_jobs(self, jobs: list[Job]) -> int:
        with self._conn:
            self._conn.executemany(
                "INSERT INTO jobs (id, data) VALUES (?, ?) "
                "ON CONFLICT(id) DO UPDATE SET data = excluded.data",
                [(job.id, job.model_dump_json()) for job in jobs],
            )
        return len(jobs)

    @_locked
    def list_jobs(self) -> list[Job]:
        rows = self._conn.execute("SELECT data FROM jobs ORDER BY rowid").fetchall()
        return [Job.model_validate_json(row[0]) for row in rows]

    @_locked
    def get_job(self, job_id: str) -> Job | None:
        row = self._conn.execute("SELECT data FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return None if row is None else Job.model_validate_json(row[0])

    @_locked
    def save_matches(self, scores: list[MatchScore]) -> None:
        with self._conn:
            self._conn.executemany(
                "INSERT INTO matches (job_id, data) VALUES (?, ?) "
                "ON CONFLICT(job_id) DO UPDATE SET data = excluded.data",
                [(score.job_id, score.model_dump_json()) for score in scores],
            )

    @_locked
    def list_matches(self) -> list[MatchScore]:
        rows = self._conn.execute("SELECT data FROM matches ORDER BY rowid").fetchall()
        return [MatchScore.model_validate_json(row[0]) for row in rows]

    @_locked
    def clear_matches(self) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM matches")

    @_locked
    def save_application(self, app: Application) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO applications (id, created_at, data) VALUES (?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET "
                "created_at = excluded.created_at, data = excluded.data",
                (app.id, app.created_at, app.model_dump_json()),
            )

    @_locked
    def get_application(self, app_id: str) -> Application | None:
        row = self._conn.execute("SELECT data FROM applications WHERE id = ?", (app_id,)).fetchone()
        return None if row is None else Application.model_validate_json(row[0])

    @_locked
    def list_applications(self) -> list[Application]:
        rows = self._conn.execute(
            "SELECT data FROM applications ORDER BY created_at DESC, rowid DESC"
        ).fetchall()
        return [Application.model_validate_json(row[0]) for row in rows]

    @_locked
    def set_meta(self, key: str, value: str) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    @_locked
    def get_meta(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else row[0]

    def save_outline(self, outline: ResumeOutline) -> None:
        self.set_meta("resume_outline", outline.model_dump_json())

    def get_outline(self) -> ResumeOutline | None:
        raw = self.get_meta("resume_outline")
        return None if raw is None else ResumeOutline.model_validate_json(raw)

    @_locked
    def clear_outline(self) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM meta WHERE key = 'resume_outline'")

    def save_pending(self, pending: Pending) -> None:
        self.set_meta("pending_extract", pending.model_dump_json())

    def get_pending(self) -> Pending | None:
        raw = self.get_meta("pending_extract")
        return None if raw is None else Pending.model_validate_json(raw)

    @_locked
    def clear_pending(self) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM meta WHERE key = 'pending_extract'")

    @_locked
    def list_companies(self, enabled_only: bool = False) -> list[Company]:
        where = " WHERE enabled = 1" if enabled_only else ""
        rows = self._conn.execute(
            "SELECT source, board, name, tags, enabled, fetched_at, job_count, last_error "
            f"FROM companies{where} ORDER BY name COLLATE NOCASE, source, board"
        ).fetchall()
        return [
            Company(
                source=source,
                board=board,
                name=name,
                tags=json.loads(tags),
                enabled=bool(enabled),
                fetched_at=fetched_at,
                job_count=job_count,
                last_error=last_error,
            )
            for source, board, name, tags, enabled, fetched_at, job_count, last_error in rows
        ]

    @_locked
    def save_company(self, company: Company) -> None:
        with self._conn:
            self._conn.execute(_UPSERT_COMPANY, _company_row(company))

    @_locked
    def set_company_enabled(self, source: str, board: str, enabled: bool) -> bool:
        with self._conn:
            cursor = self._conn.execute(
                "UPDATE companies SET enabled = ? WHERE source = ? AND board = ?",
                (int(enabled), source, board),
            )
        return cursor.rowcount > 0

    @_locked
    def record_fetch(
        self, source: str, board: str, *, at: str, job_count: int | None = None, error: str = ""
    ) -> None:
        with self._conn:
            if error:
                self._conn.execute(
                    "UPDATE companies SET last_error = ? WHERE source = ? AND board = ?",
                    (error, source, board),
                )
            else:
                self._conn.execute(
                    "UPDATE companies SET fetched_at = ?, job_count = ?, last_error = '' "
                    "WHERE source = ? AND board = ?",
                    (at, job_count, source, board),
                )

    @_locked
    def seed_companies(self, companies: list[Company]) -> int:
        with self._conn:
            if self._conn.execute("SELECT 1 FROM companies LIMIT 1").fetchone() is not None:
                return 0
            self._conn.executemany(_UPSERT_COMPANY, [_company_row(c) for c in companies])
        return len(companies)

    @_locked
    def last_fetched_at(self) -> str | None:
        row = self._conn.execute("SELECT MAX(fetched_at) FROM companies").fetchone()
        return row[0]

    @_locked
    def close(self) -> None:
        self._conn.close()
