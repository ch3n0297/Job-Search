"""命令列入口：`jobapply serve` 啟動本機 Web 服務。"""

import argparse
import sys
from pathlib import Path

import uvicorn

from jobapply.llm import LLMError, get_llm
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
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        llm = get_llm(args.llm)
        screen_llm = get_llm(args.llm, "screen")
    except LLMError as exc:
        print(f"無法啟動：{exc}", file=sys.stderr)
        return 2
    args.data.mkdir(parents=True, exist_ok=True)
    store = Store(args.data / "jobapply.db")
    try:
        app = create_app(store, llm, args.data, screen_llm=screen_llm)
        print(f"http://{HOST}:{args.port}")
        uvicorn.run(app, host=HOST, port=args.port)
    finally:
        store.close()
    return 0
