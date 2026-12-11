#!/usr/bin/env bash
# 在 Mac 上安裝：裝相依套件、把 API 金鑰存進鑰匙圈、在桌面放啟動捷徑。
# 用法：bash scripts/install_mac.sh              安裝（重跑可換金鑰）
#       bash scripts/install_mac.sh --uninstall  移除鑰匙圈那一筆與桌面捷徑（資料夾不刪）
# 金鑰只交給 macOS 的 security 指令，不寫進任何檔案、不印在畫面上。
set -u

SERVICE="jobapply-anthropic"
ACCOUNT="${USER:-$(id -un)}"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DATA_DIR="$HOME/JobApply"
SHORTCUT="$HOME/Desktop/履歷小幫手.command"

die() {
  echo "$1" >&2
  exit 1
}

# 印給使用者貼的路徑：沒有特殊字元就用雙引號包起來、保留原樣（中文才看得懂）；
# 有 " $ ` \ 時雙引號擋不住，退回 %q 跳脫。
shell_path() {
  case "$1" in
    *'"'* | *'$'* | *'`'* | *'\'*) printf '%q' "$1" ;;
    *) printf '"%s"' "$1" ;;
  esac
}

if [ "$(uname)" != "Darwin" ]; then
  die "這支安裝腳本只能在 Mac 上用。"
fi

if [ "${1:-}" = "--uninstall" ]; then
  security delete-generic-password -a "$ACCOUNT" -s "$SERVICE" >/dev/null 2>&1
  delete_rc=$?
  uninstall_rc=0
  shortcut_failed=0
  if [ -e "$SHORTCUT" ] || [ -L "$SHORTCUT" ]; then
    rm -f "$SHORTCUT" 2>/dev/null
    if [ -e "$SHORTCUT" ] || [ -L "$SHORTCUT" ]; then
      shortcut_msg="桌面的「履歷小幫手」沒有刪掉，請自己把它丟進垃圾桶。"
      shortcut_failed=1
      uninstall_rc=1
    else
      shortcut_msg="已移除桌面的「履歷小幫手」。"
    fi
  else
    shortcut_msg="桌面本來就沒有「履歷小幫手」。"
  fi
  # 離開碼 0 是刪掉了，44 是本來就沒有；其他都是沒刪成。
  case "$delete_rc" in
    0) echo "已移除鑰匙圈裡的金鑰。" ;;
    44) echo "鑰匙圈裡本來就沒有金鑰。" ;;
    *)
      echo "鑰匙圈裡的金鑰沒有刪掉（security 回傳 ${delete_rc}）。請打開「鑰匙圈存取」，搜尋 $SERVICE 自己刪除。" >&2
      uninstall_rc=1
      ;;
  esac
  if [ "$shortcut_failed" = 1 ]; then
    echo "$shortcut_msg" >&2
  else
    echo "$shortcut_msg"
  fi
  echo "你的資料（履歷與申請紀錄）還留在 ${DATA_DIR}，要刪請自己刪。"
  exit "$uninstall_rc"
elif [ $# -gt 0 ]; then
  die "用法：bash scripts/install_mac.sh [--uninstall]"
fi

if ! command -v uv >/dev/null 2>&1; then
  echo "找不到 uv。請先在終端機貼上這一行安裝，再重跑這支腳本：" >&2
  echo "  curl -LsSf https://astral.sh/uv/install.sh | sh" >&2
  exit 1
fi

cd "$REPO" || die "找不到專案資料夾：$REPO"
echo "安裝相依套件（第一次會比較久）..."
uv sync --no-dev || die "相依套件安裝失敗，請把上面的錯誤訊息給提供工具的人。"
uv run --no-dev playwright install chromium || die "瀏覽器元件安裝失敗，請把上面的錯誤訊息給提供工具的人。"

# 讀金鑰一次：不回顯。JOBAPPLY_INSTALL_KEY_FILE 只給測試用。
if [ -n "${JOBAPPLY_INSTALL_KEY_FILE:-}" ]; then
  IFS= read -r key < "$JOBAPPLY_INSTALL_KEY_FILE"
else
  # 輸入時關了回顯；中途被中斷就先把終端機還原，不然使用者的視窗會停在不回顯。
  tty_state=""
  if [ -t 0 ]; then
    tty_state="$(stty -g 2>/dev/null)"
  fi
  restore_tty() {
    [ -z "$tty_state" ] || stty "$tty_state" 2>/dev/null
  }
  trap 'trap "" INT TERM HUP; restore_tty; exit 130' INT
  trap 'trap "" INT TERM HUP; restore_tty; exit 143' TERM
  trap 'trap "" INT TERM HUP; restore_tty; exit 129' HUP
  printf '請貼上 API 金鑰（輸入時畫面不會顯示）：' >&2
  IFS= read -rs key
  printf '\n' >&2
  trap - INT TERM HUP
fi
key="${key#"${key%%[![:space:]]*}"}"
key="${key%"${key##*[![:space:]]}"}"
if [ -z "$key" ]; then
  die "沒有輸入金鑰，什麼都沒存。請重跑安裝。"
fi
case "$key" in
  sk-ant-*) ;;
  *) die "金鑰的格式不對（應該以 sk-ant- 開頭），什麼都沒存。請重跑安裝。" ;;
esac

security add-generic-password -a "$ACCOUNT" -s "$SERVICE" -w "$key" -U >/dev/null 2>&1 \
  || die "金鑰存進鑰匙圈失敗。請重跑安裝。"
key=""

mkdir -p "$DATA_DIR" || die "無法建立資料夾 ${DATA_DIR}。"

mkdir -p "$HOME/Desktop" || die "無法建立桌面資料夾。"
printf '#!/bin/bash\nexec bash %q\n' "$REPO/scripts/launch_mac.sh" > "$SHORTCUT" || die "無法建立桌面捷徑。"
chmod +x "$SHORTCUT" || die "無法設定桌面捷徑。"

# 自我檢查：用示範模型與暫時的資料夾，在沒被占用的連接埠啟動，確認網頁有回應。
# 不管怎麼結束（成功、失敗、被中斷），服務與暫時資料夾都要收掉。
check_dir=""
pid=""

# 服務放在自己的行程群組，連它開的子行程一起停；TERM 不理就補 KILL，不能卡住。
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

cleanup() {
  stop_service
  if [ -n "$check_dir" ]; then
    rm -rf "$check_dir"
    check_dir=""
  fi
}

trap cleanup EXIT
trap 'trap "" INT TERM HUP; exit 130' INT
trap 'trap "" INT TERM HUP; exit 143' TERM
trap 'trap "" INT TERM HUP; exit 129' HUP

check_dir="$(mktemp -d "${TMPDIR:-/tmp}/jobapply-check.XXXXXX")" || die "無法建立暫時資料夾。"
port=$((20000 + RANDOM % 30000))
while (exec 3<>"/dev/tcp/127.0.0.1/$port") 2>/dev/null; do
  port=$((20000 + RANDOM % 30000))
done
set -m
(cd "$REPO" && exec uv run --no-dev jobapply serve --data "$check_dir" --llm fake --port "$port") \
  </dev/null >"$check_dir/serve.log" 2>&1 &
pid=$!
set +m

is_up() {
  [ "$(curl -s --max-time 2 -o /dev/null -w '%{http_code}' "http://127.0.0.1:$port/")" = "200" ]
}

ok=0
i=0
while [ "$i" -lt 60 ]; do
  if is_up; then
    ok=1
    break
  fi
  if ! kill -0 "$pid" 2>/dev/null; then
    is_up && ok=1
    break
  fi
  sleep 0.5
  i=$((i + 1))
done
stop_service
if [ "$ok" != 1 ]; then
  echo "服務的輸出（最後 20 行）：" >&2
  tail -n 20 "$check_dir/serve.log" >&2
fi
cleanup

if [ "$ok" != 1 ]; then
  die "安裝的東西都放好了，但自我檢查沒通過：網頁沒有回應。請把這個訊息給提供工具的人。"
fi

echo
echo "裝好了。"
echo "啟動：點桌面的「履歷小幫手」。"
echo "資料放在：$DATA_DIR"
echo "要移除的話，把下面這一行貼到終端機（資料夾不會被刪）："
printf 'bash %s --uninstall\n' "$(shell_path "$REPO/scripts/install_mac.sh")"
