#!/usr/bin/env bash
# 專案閘門：本機、jocow 閘門、CI 都跑這一支。離開碼 0 通過，1 沒過。
set -u
cd "$(dirname "$0")/.."
fail=0
python3 scripts/check_private.py || fail=1
uv run ruff check . || fail=1
uv run ruff format --check . || fail=1
uv run pytest -q || fail=1
exit $fail
