#!/usr/bin/env bash
# 啟動履歷小幫手：從 macOS 鑰匙圈讀金鑰，啟動服務並打開網頁。桌面的捷徑呼叫這支。
# 金鑰只放在啟動服務的那個行程的環境裡，不 export、不印出來。
set -u

SERVICE="jobapply-anthropic"
ACCOUNT="${USER:-$(id -un)}"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
URL="http://127.0.0.1:8765"

# 印給使用者貼的路徑：沒有特殊字元就用雙引號包起來、保留原樣（中文才看得懂）；
# 有 " $ ` \ 時雙引號擋不住，退回 %q 跳脫。
shell_path() {
  case "$1" in
    *'"'* | *'$'* | *'`'* | *'\'*) printf '%q' "$1" ;;
    *) printf '"%s"' "$1" ;;
  esac
}

key="$(security find-generic-password -a "$ACCOUNT" -s "$SERVICE" -w 2>/dev/null)"
if [ -z "$key" ]; then
  echo "讀不到金鑰。可能是兩種情況：" >&2
  echo "  1. 還沒設定金鑰：請重跑安裝，把下面這一行貼到終端機：" >&2
  printf 'bash %s\n' "$(shell_path "$REPO/scripts/install_mac.sh")" >&2
  echo "  2. 鑰匙圈沒有允許讀取：如果剛才跳出視窗問，請按「允許」，再試一次。" >&2
  exit 1
fi

is_up() {
  [ "$(curl -s --max-time 2 -o /dev/null -w '%{http_code}' "$URL/")" = "200" ]
}

if is_up; then
  open "$URL"
  exit 0
fi

cd "$REPO" || exit 1

# 這支腳本不管怎麼結束（關視窗、被中斷、被終止），自己啟動的服務都要跟著停。
# 服務放在自己的行程群組，連子行程一起停；TERM 不理就補 KILL，不能卡住。
pid=""
stop_service() {
  # 清理做到一半又收到訊號，也要做完；離開碼仍是第一個訊號的。
  trap '' INT TERM HUP
  [ -n "$pid" ] || return 0
  kill -s TERM -- "-$pid" 2>/dev/null
  n=0
  while [ "$n" -lt 20 ] && kill -0 -- "-$pid" 2>/dev/null; do
    sleep 0.1
    n=$((n + 1))
  done
  if kill -0 -- "-$pid" 2>/dev/null; then
    kill -s KILL -- "-$pid" 2>/dev/null
  fi
  wait "$pid" 2>/dev/null
  pid=""
}
trap stop_service EXIT
trap 'trap "" INT TERM HUP; exit 130' INT
trap 'trap "" INT TERM HUP; exit 143' TERM
trap 'trap "" INT TERM HUP; exit 129' HUP

set -m
(ANTHROPIC_API_KEY="$key" exec uv run --no-dev jobapply serve --data "$HOME/JobApply" --llm api --port 8765) \
  </dev/null &
pid=$!
set +m
key=""

# 先等一段時間（JOBAPPLY_LAUNCH_POLLS 只給測試用，每次 0.5 秒）；
# 逾時了服務行程還在，就說還在啟動，繼續等到好了再打開網址。
max_polls="${JOBAPPLY_LAUNCH_POLLS:-60}"
i=0
told=0
while ! is_up; do
  if ! kill -0 "$pid" 2>/dev/null; then
    break
  fi
  if [ "$i" -ge "$max_polls" ] && [ "$told" = 0 ]; then
    echo "服務還在啟動（第一次啟動會比較久），好了之後會自己打開網址，請先不要關掉這個視窗。"
    told=1
  fi
  sleep 0.5
  i=$((i + 1))
done

if is_up; then
  open "$URL"
  echo "這個視窗開著的時候工具才能用；關掉視窗就會停止。"
  wait "$pid"
else
  echo "服務沒有啟動成功，請看上面的訊息。" >&2
  exit 1
fi
