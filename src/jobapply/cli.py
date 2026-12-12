"""命令列入口：`jobapply serve` 啟動本機 Web 服務。"""

import argparse
import sys
import time
from pathlib import Path

import httpx
import uvicorn

from jobapply import discover
from jobapply.llm import LLMError, get_llm
from jobapply.models import Job
from jobapply.pagefetch import LATER_PREFIX, PoliteClient, fill_missing
from jobapply.store import Store
from jobapply.web.app import create_app

HOST = "127.0.0.1"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="jobapply")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="啟動本機 Web 服務")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--data", type=Path, default=Path("./data"))
    serve.add_argument("--llm", choices=["auto", "api", "cli", "fake"], default="auto")
    fetch = commands.add_parser("fetch-content", help="替沒有內文的職缺讀職缺頁、補上內文")
    fetch.add_argument("--data", type=Path, default=Path("./data"))
    fetch.add_argument("--limit", type=_limit, default=None)
    fetch.add_argument("--retry", action="store_true")
    return parser


def _printable(text: str) -> str:
    return "".join(char if char.isprintable() else " " for char in text)


def _print_job(job: Job) -> None:
    later = job.content_status == "" and job.content_note.startswith(LATER_PREFIX)
    status = "later" if later else job.content_status
    print(f"{status}\t{_printable(job.company)}\t{_printable(job.title)}", flush=True)


def _limit(text: str) -> int:
    value = int(text)
    if value < 0:
        raise argparse.ArgumentTypeError("不能是負數")
    return value


def _fetch_content(args: argparse.Namespace) -> int:
    args.data.mkdir(parents=True, exist_ok=True)
    http: httpx.Client | None = None
    store = Store(args.data / "jobapply.db")
    try:
        http = httpx.Client(timeout=20.0)
        client = PoliteClient(http, sleep=time.sleep)
        summary = fill_missing(
            store, client, limit=args.limit, retry=args.retry, progress=_print_job
        )
    finally:
        if http is not None:
            http.close()
        store.close()
    skipped = f"、略過 {summary.skipped}" if summary.skipped > 0 else ""
    print(
        f"處理 {summary.tried} 則：有內文 {summary.ok}、沒有結構化資料 {summary.no_data}、"
        f"被擋 {summary.blocked}、{LATER_PREFIX} {summary.later}、錯誤 {summary.error}{skipped}"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "fetch-content":
        return _fetch_content(args)
    try:
        llm = get_llm(args.llm)
        screen_llm = get_llm(args.llm, "screen")
    except LLMError as exc:
        print(f"無法啟動：{exc}", file=sys.stderr)
        return 2
    args.data.mkdir(parents=True, exist_ok=True)
    store = Store(args.data / "jobapply.db")
    try:
        app = create_app(
            store, llm, args.data, screen_llm=screen_llm, lister=discover.default_lister
        )
        print(f"http://{HOST}:{args.port}")
        uvicorn.run(app, host=HOST, port=args.port)
    finally:
        store.close()
    return 0
