"""測 scripts/install_mac.sh 與 scripts/launch_mac.sh。

全程用假的家目錄與假的 uname、uv、security、open、curl（放在 PATH 最前面），
不碰真的家目錄、鑰匙圈、網路。金鑰一律是明顯的假值。
"""

import contextlib
import os
import pty
import select
import shutil
import signal
import stat
import subprocess
import termios
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
BASH = "/bin/bash" if Path("/bin/bash").exists() else (shutil.which("bash") or "bash")
KEY = "sk-ant-test-0000"
KEY2 = "sk-ant-test-1111"
ACCOUNT = "testuser"

# 假的系統指令：把收到的參數記到 $FAKE_STATE 底下，行為由環境變數決定。
FAKE_UNAME = """#!/bin/bash
printf '%s\\n' "${FAKE_UNAME:-Darwin}"
"""

FAKE_UV = """#!/bin/bash
printf '%s|%s\\n' "$*" "${ANTHROPIC_API_KEY-<unset>}" >> "$FAKE_STATE/uv.log"
case "$*" in
  *"sync"*) [ "${FAKE_UV_FAIL:-}" = sync ] && exit 1 ;;
  *"playwright"*) [ "${FAKE_UV_FAIL:-}" = playwright ] && exit 1 ;;
  *"jobapply serve"*)
    # FAKE_UV_HANG：留著不結束並開一個子行程，pid 寫到記錄檔
    if [ "${FAKE_UV_HANG:-}" = 1 ]; then
      [ "${FAKE_UV_IGNORE_TERM:-}" = 1 ] && trap '' TERM
      sleep 300 &
      printf '%s\\n%s\\n' "$$" "$!" >> "$FAKE_STATE/uv.pids"
      wait
    fi
    [ -n "${FAKE_UV_SERVE_EXIT:-}" ] && exit "$FAKE_UV_SERVE_EXIT"
    ;;
esac
exit 0
"""

FAKE_OPEN = """#!/bin/bash
printf '%s|%s\\n' "$*" "${ANTHROPIC_API_KEY-<unset>}" >> "$FAKE_STATE/open.log"
exit 0
"""

FAKE_CURL = """#!/bin/bash
printf '%s|%s\\n' "$*" "${ANTHROPIC_API_KEY-<unset>}" >> "$FAKE_STATE/curl.log"
up=0
case "${FAKE_CURL_MODE:-down}" in
  up) up=1 ;;
  after_uv) grep -q 'jobapply serve' "$FAKE_STATE/uv.log" 2>/dev/null && up=1 ;;
  after_file) [ -e "$FAKE_STATE/up" ] && up=1 ;;
esac
if [ "$up" = 1 ]; then
  printf 200
  exit 0
fi
printf 000
exit 7
"""

# 替身鑰匙圈：狀態檔 $FAKE_STATE/keychain 只放金鑰。沒有 -U 時已存在就失敗，和真的一樣。
FAKE_SECURITY = """#!/bin/bash
printf '%s\\n' "$*" >> "$FAKE_STATE/security.log"
store="$FAKE_STATE/keychain"
cmd="$1"
shift
case "$cmd" in
  add-generic-password)
    [ "${FAKE_SECURITY_ADD_FAIL:-}" = 1 ] && exit 1
    key=""
    update=0
    while [ $# -gt 0 ]; do
      case "$1" in
        -w) key="$2"; shift ;;
        -U) update=1 ;;
      esac
      shift
    done
    if [ -e "$store" ] && [ "$update" = 0 ]; then
      exit 45
    fi
    printf '%s' "$key" > "$store"
    exit 0
    ;;
  find-generic-password)
    [ -e "$store" ] || exit 44
    cat "$store"
    printf '\\n'
    exit 0
    ;;
  delete-generic-password)
    [ -n "${FAKE_SECURITY_DELETE_FAIL:-}" ] && exit "$FAKE_SECURITY_DELETE_FAIL"
    [ -e "$store" ] || exit 44
    rm -f "$store"
    exit 0
    ;;
esac
exit 2
"""


@dataclass
class Sandbox:
    root: Path
    home: Path
    state: Path
    fakes: Path
    repo: Path  # 名稱帶空白的假 repo，兩支腳本複製在裡面
    env: dict[str, str]

    @property
    def install(self) -> Path:
        return self.repo / "scripts" / "install_mac.sh"

    @property
    def launch(self) -> Path:
        return self.repo / "scripts" / "launch_mac.sh"

    @property
    def shortcut(self) -> Path:
        return self.home / "Desktop" / "履歷小幫手.command"

    @property
    def keychain(self) -> Path:
        return self.state / "keychain"

    def run(self, script: Path, *args: str, stdin: str = "", timeout: int = 60, **env: str):
        return self._run([BASH, str(script), *args], stdin, timeout, env)

    def run_exe(self, path: Path, stdin: str = "", timeout: int = 60, **env: str):
        """像點兩下一樣直接執行檔案本身（靠第一行的 #!）。"""
        return self._run([str(path)], stdin, timeout, env)

    def _run(self, cmd: list[str], stdin: str, timeout: int, env: dict[str, str]):
        try:
            return subprocess.run(
                cmd,
                env={**self.env, **env},
                input=stdin,
                capture_output=True,
                text=True,
                cwd=self.root,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            pytest.fail(f"腳本卡住沒有結束（{timeout} 秒）：{cmd}")

    def popen(self, script: Path, **env: str) -> subprocess.Popen:
        """在背景跑腳本，stdout 與 stderr 合在一起；呼叫端負責等它結束。"""
        return subprocess.Popen(
            [BASH, str(script)],
            env={**self.env, **env},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            cwd=self.root,
            start_new_session=True,
        )

    def service_pids(self) -> list[int]:
        """假的 uv 在 FAKE_UV_HANG 時記下的行程（uv 自己與它的子行程）。"""
        log = self.state / "uv.pids"
        return [int(x) for x in log.read_text().split()] if log.exists() else []

    def calls(self, name: str) -> list[tuple[str, str]]:
        """回傳 (參數, 當時看到的 ANTHROPIC_API_KEY) 的清單；沒被呼叫就是空的。"""
        log = self.state / f"{name}.log"
        if not log.exists():
            return []
        rows = []
        for line in log.read_text().splitlines():
            if "|" in line:
                args, _, key = line.rpartition("|")
            else:  # security 的記錄只有參數
                args, key = line, ""
            rows.append((args, key))
        return rows

    def called(self, name: str) -> bool:
        return (self.state / f"{name}.log").exists()


def write_exe(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    stat_ = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True
    ).stdout.strip()
    return bool(stat_) and not stat_.startswith("Z")  # 殭屍行程已經結束


def wait_until(predicate, timeout: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def all_dead(pids: list[int]) -> bool:
    return wait_until(lambda: not any(alive(p) for p in pids), timeout=3)


def make_box(tmp_path: Path, repo_name: str) -> Sandbox:
    home = tmp_path / "home"
    state = tmp_path / "state"
    fakes = tmp_path / "fakes"
    repo = tmp_path / repo_name
    for d in (home, state / "tmp", fakes, repo / "scripts"):
        d.mkdir(parents=True)
    for name, text in {
        "uname": FAKE_UNAME,
        "uv": FAKE_UV,
        "open": FAKE_OPEN,
        "curl": FAKE_CURL,
        "security": FAKE_SECURITY,
    }.items():
        write_exe(fakes / name, text)
    for name in ("install_mac.sh", "launch_mac.sh"):
        shutil.copy(SCRIPTS / name, repo / "scripts" / name)
    env = {
        "PATH": f"{fakes}:/usr/bin:/bin",
        "HOME": str(home),
        "USER": ACCOUNT,
        "TMPDIR": str(state / "tmp"),
        "FAKE_STATE": str(state),
        "FAKE_CURL_MODE": "after_uv",
    }
    # 保證兩支腳本呼叫到的是替身，不是真的系統指令
    for name in ("uname", "uv", "open", "curl", "security"):
        assert shutil.which(name, path=env["PATH"]) == str(fakes / name)
    return Sandbox(tmp_path, home, state, fakes, repo, env)


@pytest.fixture
def box(tmp_path: Path):
    sandbox = make_box(tmp_path, "my repo")
    yield sandbox
    # 不管測試怎麼結束，都把假服務留下的行程清掉
    for pid in sandbox.service_pids():
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)


@pytest.fixture
def box_cn(tmp_path: Path) -> Sandbox:
    return make_box(tmp_path, "我的 履歷 專案")


def install_ok(box: Sandbox, key: str = KEY, **env: str):
    result = box.run(box.install, stdin=key + "\n", **env)
    assert result.returncode == 0, result.stdout + result.stderr
    return result


def all_output(result) -> str:
    return result.stdout + result.stderr


def files_under(*roots: Path):
    for root in roots:
        for path in root.rglob("*"):
            if path.is_file():
                yield path


# ---- 風險：金鑰被寫進檔案 ----


def test_install_never_writes_key_to_any_file(box: Sandbox):
    install_ok(box)
    # 讓腳本有機會往家目錄與 repo 寫東西：重裝一次再掃
    install_ok(box, KEY2)
    scanned = list(files_under(box.home, box.repo))
    assert box.shortcut in scanned
    for path in scanned:
        data = path.read_bytes()
        assert KEY.encode() not in data, path
        assert KEY2.encode() not in data, path
    assert KEY not in box.shortcut.read_text()


# ---- 風險：金鑰被印到畫面 ----


def test_install_output_never_contains_key(box: Sandbox):
    result = install_ok(box)
    assert KEY not in all_output(result)


@pytest.mark.parametrize("bad", ["", "   \n", "abc123"])
def test_install_bad_key_output_never_contains_key(box: Sandbox, bad: str):
    result = box.run(box.install, stdin=bad + "\n")
    assert result.returncode == 1
    if bad.strip():
        assert bad.strip() not in all_output(result)


def test_launch_output_never_contains_key(box: Sandbox):
    box.keychain.write_text(KEY)
    result = box.run(box.launch)
    assert result.returncode == 0, all_output(result)
    assert KEY not in all_output(result)


@pytest.mark.parametrize("name", ["install_mac.sh", "launch_mac.sh"])
def test_scripts_have_no_xtrace(name: str):
    text = (SCRIPTS / name).read_text()
    assert "set -x" not in text
    assert "xtrace" not in text
    assert "set -u" in text


# ---- 風險：存了空的或格式不對的金鑰 ----


@pytest.mark.parametrize("bad", ["", "   \n", "abc123"])
def test_install_rejects_empty_or_malformed_key(box: Sandbox, bad: str):
    result = box.run(box.install, stdin=bad + "\n")
    assert result.returncode == 1, all_output(result)
    assert not box.called("security")
    assert not box.keychain.exists()
    assert not box.shortcut.exists()


def test_install_rejects_empty_stdin(box: Sandbox):
    result = box.run(box.install, stdin="")
    assert result.returncode == 1
    assert not box.called("security")


def test_install_trims_whitespace_around_key(box: Sandbox):
    result = box.run(box.install, stdin=f"  \t{KEY}  \n")
    assert result.returncode == 0, all_output(result)
    assert box.keychain.read_text() == KEY
    adds = [a for a, _ in box.calls("security") if a.startswith("add-generic-password")]
    assert adds == [f"add-generic-password -a {ACCOUNT} -s jobapply-anthropic -w {KEY} -U"]


def test_install_reads_key_from_file_when_env_set(box: Sandbox):
    key_file = box.root / "keyfile"
    key_file.write_text(f" {KEY2}\n")
    result = box.run(box.install, stdin="", JOBAPPLY_INSTALL_KEY_FILE=str(key_file))
    assert result.returncode == 0, all_output(result)
    assert box.keychain.read_text() == KEY2


# ---- 風險：相依套件沒裝好卻繼續 ----


@pytest.mark.parametrize("failing", ["sync", "playwright"])
def test_install_stops_when_dependencies_fail(box: Sandbox, failing: str):
    result = box.run(box.install, stdin=KEY + "\n", FAKE_UV_FAIL=failing)
    assert result.returncode == 1
    assert not box.called("security")
    assert not box.shortcut.exists()
    assert "請貼上 API 金鑰" not in all_output(result)
    assert "裝好了" not in all_output(result)
    assert not (box.home / "JobApply").exists()


def test_install_runs_both_dependency_steps(box: Sandbox):
    install_ok(box)
    uv_args = [a for a, _ in box.calls("uv")]
    assert uv_args[0] == "sync --no-dev"
    assert uv_args[1] == "run --no-dev playwright install chromium"


def test_every_uv_run_has_no_dev(box: Sandbox):
    install_ok(box)
    runs = [a for a, _ in box.calls("uv") if a.startswith("run")]
    (box.state / "uv.log").unlink()
    box.run(box.launch)
    runs += [a for a, _ in box.calls("uv") if a.startswith("run")]
    assert len(runs) == 3  # playwright、自我檢查、啟動
    for args in runs:
        assert args.split()[:2] == ["run", "--no-dev"], args


# ---- 風險：鑰匙圈寫入失敗卻說裝好了 ----


def test_install_stops_when_keychain_write_fails(box: Sandbox):
    result = box.run(box.install, stdin=KEY + "\n", FAKE_SECURITY_ADD_FAIL="1")
    assert result.returncode == 1
    assert not box.shortcut.exists()
    assert "裝好了" not in all_output(result)
    assert KEY not in all_output(result)


# ---- 風險：重裝留下重複或舊的金鑰 ----


def test_reinstall_replaces_key_and_keeps_single_shortcut(box: Sandbox):
    install_ok(box, KEY)
    marker = box.home / "JobApply" / "mine.txt"
    marker.write_text("我的資料")
    install_ok(box, KEY2)
    assert box.keychain.read_text() == KEY2
    desktop = sorted(p.name for p in (box.home / "Desktop").iterdir())
    assert desktop == ["履歷小幫手.command"]
    assert marker.read_text() == "我的資料"


# ---- 風險：沒有金鑰時偷偷改用別的模型後端 ----


def test_launch_without_key_refuses_and_does_not_start(box: Sandbox):
    result = box.run(box.launch)
    assert result.returncode == 1
    assert not box.called("uv")
    assert not box.called("open")
    assert "重跑安裝" in all_output(result)


def test_launch_without_key_mentions_both_possible_causes(box: Sandbox):
    result = box.run(box.launch)
    out = all_output(result)
    assert "還沒設定金鑰" in out
    assert "鑰匙圈" in out and "允許" in out


# ---- 風險：金鑰漏給不相干的行程 ----


def test_launch_gives_key_only_to_serve_process(box: Sandbox):
    box.keychain.write_text(KEY)
    result = box.run(box.launch)
    assert result.returncode == 0, all_output(result)
    uv = box.calls("uv")
    assert len(uv) == 1
    assert uv[0][1] == KEY
    for name in ("open", "curl"):
        calls = box.calls(name)
        assert calls, name
        assert all(k == "<unset>" for _, k in calls), name


# ---- 風險：啟動參數錯 ----


def test_launch_passes_right_arguments(box: Sandbox):
    box.keychain.write_text(KEY)
    box.run(box.launch)
    args = box.calls("uv")[0][0]
    assert args == f"run --no-dev jobapply serve --data {box.home}/JobApply --llm api --port 8765"
    assert box.calls("open") == [("http://127.0.0.1:8765", "<unset>")]


# ---- 風險：服務已經在跑又開一個 ----


def test_launch_when_already_running_only_opens_browser(box: Sandbox):
    box.keychain.write_text(KEY)
    result = box.run(box.launch, FAKE_CURL_MODE="up")
    assert result.returncode == 0, all_output(result)
    assert not box.called("uv")
    assert len(box.calls("open")) == 1


# ---- 風險：移除時刪掉使用者的資料 ----


def test_uninstall_keeps_data_and_removes_key_and_shortcut(box: Sandbox):
    install_ok(box)
    data = box.home / "JobApply"
    (data / "resume.md").write_text("履歷")
    result = box.run(box.install, "--uninstall")
    assert result.returncode == 0, all_output(result)
    assert (data / "resume.md").read_text() == "履歷"
    assert not box.keychain.exists()
    assert not box.shortcut.exists()
    assert str(data) in all_output(result)
    again = box.run(box.install, "--uninstall")
    assert again.returncode == 0, all_output(again)
    assert (data / "resume.md").exists()
    assert "已移除鑰匙圈裡的金鑰" not in all_output(again)  # 本來就沒有，不能說成刪了


@pytest.mark.parametrize("code", ["1", "45"])
def test_uninstall_reports_keychain_delete_failure(box: Sandbox, code: str):
    install_ok(box)
    data = box.home / "JobApply"
    (data / "resume.md").write_text("履歷")
    result = box.run(box.install, "--uninstall", FAKE_SECURITY_DELETE_FAIL=code)
    out = all_output(result)
    assert result.returncode == 1, out
    assert "鑰匙圈裡的金鑰沒有刪掉" in out
    assert "已移除鑰匙圈裡的金鑰" not in out
    assert not box.shortcut.exists()  # 捷徑照樣刪
    assert (data / "resume.md").read_text() == "履歷"
    assert KEY not in out


def test_uninstall_treats_missing_entry_as_success(box: Sandbox):
    result = box.run(box.install, "--uninstall", FAKE_SECURITY_DELETE_FAIL="44")
    assert result.returncode == 0, all_output(result)
    assert "沒有刪掉" not in all_output(result)


def test_uninstall_deletes_the_right_keychain_entry(box: Sandbox):
    box.run(box.install, "--uninstall")
    assert [a for a, _ in box.calls("security")] == [
        f"delete-generic-password -a {ACCOUNT} -s jobapply-anthropic"
    ]


# ---- 風險：在不是 Mac 的機器上亂裝 ----


def test_install_refuses_on_non_mac(box: Sandbox):
    result = box.run(box.install, stdin=KEY + "\n", FAKE_UNAME="Linux")
    assert result.returncode == 1
    assert not box.called("uv")
    assert not box.called("security")
    assert not box.shortcut.exists()


# ---- 沒有 uv ----


def test_install_without_uv_prints_official_command(box: Sandbox):
    (box.fakes / "uv").unlink()
    if shutil.which("uv", path="/usr/bin:/bin"):
        pytest.skip("系統路徑裡有真的 uv")
    result = box.run(box.install, stdin=KEY + "\n")
    assert result.returncode == 1
    assert "curl -LsSf https://astral.sh/uv/install.sh | sh" in all_output(result)
    assert not box.called("security")
    assert not box.called("curl")


# ---- 風險：路徑有空白就壞 ----


def shortcut_roundtrip(sandbox: Sandbox):
    install_ok(sandbox)
    lines = sandbox.shortcut.read_text().splitlines()
    assert lines[0] == "#!/bin/bash"
    assert lines[1].startswith("exec ")
    assert [ln for ln in lines[2:] if ln.strip()] == []
    assert os.access(sandbox.shortcut, os.X_OK)
    (sandbox.state / "uv.log").unlink()
    # 點兩下：執行捷徑檔本身，不經過我們指定的 bash
    result = sandbox.run_exe(sandbox.shortcut)
    assert result.returncode == 0, all_output(result)
    serve = sandbox.calls("uv")
    assert len(serve) == 1
    assert serve[0][0].endswith("--llm api --port 8765")
    assert serve[0][1] == KEY


def test_paths_with_spaces_work_end_to_end(box: Sandbox):
    assert " " in str(box.repo)
    shortcut_roundtrip(box)


def test_paths_with_chinese_and_spaces_work_end_to_end(box_cn: Sandbox):
    assert " " in str(box_cn.repo) and "履歷" in str(box_cn.repo)
    shortcut_roundtrip(box_cn)


def test_install_self_check_uses_fake_llm_and_cleans_up(box: Sandbox):
    result = install_ok(box)
    serves = [a for a, _ in box.calls("uv") if "jobapply serve" in a]
    assert len(serves) == 1
    assert "--llm fake" in serves[0]
    assert f"--data {box.state / 'tmp'}" in serves[0]
    port = serves[0].rsplit("--port ", 1)[1]
    assert port != "8765"
    assert any(f"http://127.0.0.1:{port}/" in a for a, _ in box.calls("curl"))
    assert list((box.state / "tmp").iterdir()) == []
    out = all_output(result)
    assert "裝好了" in out
    assert "履歷小幫手" in out
    assert "--uninstall" in out
    assert str(box.home / "JobApply") in out
    assert (box.home / "JobApply").is_dir()


def test_install_never_gives_key_to_any_uv_call(box: Sandbox):
    install_ok(box)
    calls = box.calls("uv")
    assert len(calls) == 3  # sync、playwright、自我檢查
    assert all(k == "<unset>" for _, k in calls), calls


# ---- 不回顯：在偽終端機下跑，看畫面上讀得到什麼 ----


def run_in_pty(sandbox: Sandbox, typed: str, timeout: float = 40.0):
    """在偽終端機下跑安裝；看到提示後等不回顯生效，再打 typed。

    回傳 (離開碼, 畫面, 打字時有沒有關回顯)。
    """
    master, slave = pty.openpty()
    proc = subprocess.Popen(
        [BASH, str(sandbox.install)],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        env=sandbox.env,
        cwd=sandbox.root,
        start_new_session=True,
    )
    os.close(slave)
    screen = b""
    typed_done = False
    echo_off = False
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            ready, _, _ = select.select([master], [], [], 0.1)
            if ready:
                try:
                    data = os.read(master, 4096)
                except OSError:  # Linux：另一端關了
                    break
                if not data:
                    break
                screen += data
            elif proc.poll() is not None:
                break
            if not typed_done and "請貼上".encode() in screen:
                end = time.monotonic() + 5
                while time.monotonic() < end and not echo_off:
                    try:
                        echo_off = not termios.tcgetattr(master)[3] & termios.ECHO
                    except termios.error:
                        break
                    time.sleep(0.02)
                os.write(master, (typed + "\n").encode())
                typed_done = True
        else:
            pytest.fail("偽終端機測試逾時")
        proc.wait(timeout=20)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        os.close(master)
    return proc.returncode, screen.decode(errors="replace"), echo_off


def test_install_does_not_echo_key_on_a_terminal(box: Sandbox):
    code, screen, echo_off = run_in_pty(box, KEY)
    assert "請貼上" in screen
    assert echo_off, "輸入金鑰時終端機的回顯沒有關掉"
    assert KEY not in screen
    assert code == 0, screen
    assert box.keychain.read_text() == KEY  # 金鑰確實是從終端機讀進去的


def test_install_self_check_failure_exits_1_and_keeps_install(box: Sandbox):
    result = box.run(box.install, stdin=KEY + "\n", FAKE_CURL_MODE="down")
    assert result.returncode == 1
    assert "裝好了" not in all_output(result)
    assert box.keychain.read_text() == KEY
    assert box.shortcut.exists()
    assert list((box.state / "tmp").iterdir()) == []


# ---- 自我檢查的服務要確實停掉（連子行程） ----


def test_self_check_stops_service_and_its_children(box: Sandbox):
    result = box.run(box.install, stdin=KEY + "\n", FAKE_UV_HANG="1", timeout=40)
    assert result.returncode == 0, all_output(result)
    pids = box.service_pids()
    assert len(pids) == 2
    assert all_dead(pids), [p for p in pids if alive(p)]
    assert list((box.state / "tmp").iterdir()) == []


def test_self_check_does_not_hang_when_service_ignores_term(box: Sandbox):
    result = box.run(
        box.install,
        stdin=KEY + "\n",
        FAKE_UV_HANG="1",
        FAKE_UV_IGNORE_TERM="1",
        timeout=40,
    )
    assert result.returncode == 0, all_output(result)
    pids = box.service_pids()
    assert len(pids) == 2
    assert all_dead(pids), [p for p in pids if alive(p)]


# ---- 自我檢查期間被中斷：服務停掉、暫時資料夾刪掉 ----


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_install_interrupted_during_self_check_cleans_up(box: Sandbox, sig):
    proc = box.popen(box.install, FAKE_UV_HANG="1", FAKE_CURL_MODE="down")
    try:
        proc.stdin.write(KEY + "\n")
        proc.stdin.close()
        assert wait_until(lambda: len(box.service_pids()) == 2), "服務沒有啟動"
        assert list((box.state / "tmp").iterdir()), "暫時資料夾應該還在"
        proc.send_signal(sig)
        out, _ = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
    assert proc.returncode != 0
    assert "裝好了" not in out
    assert all_dead(box.service_pids())
    assert list((box.state / "tmp").iterdir()) == []


# ---- 啟動腳本自己被結束：它啟動的服務要跟著停 ----


def start_launch_serving(box: Sandbox, **env: str) -> subprocess.Popen:
    """啟動腳本跑到「服務好了、瀏覽器打開了、在前景等」的狀態。"""
    box.keychain.write_text(KEY)
    proc = box.popen(box.launch, FAKE_UV_HANG="1", **env)
    assert wait_until(lambda: len(box.service_pids()) == 2 and box.called("open")), "服務沒有起來"
    return proc


def finish_launch(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()
    if proc.stdout:
        proc.stdout.close()


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_launch_killed_stops_service_and_children(box: Sandbox, sig):
    proc = start_launch_serving(box)
    try:
        proc.send_signal(sig)
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            pytest.fail(f"啟動腳本收到 {sig.name} 後沒有結束")
        pids = box.service_pids()
        assert all_dead(pids), f"{sig.name} 之後這些服務行程還活著：{[p for p in pids if alive(p)]}"
    finally:
        finish_launch(proc)


def test_launch_stops_service_that_ignores_term(box: Sandbox):
    proc = start_launch_serving(box, FAKE_UV_IGNORE_TERM="1")
    try:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            pytest.fail("服務不理 TERM 時，啟動腳本卡住沒有結束")
        pids = box.service_pids()
        assert all_dead(pids), [p for p in pids if alive(p)]
    finally:
        finish_launch(proc)


def test_launch_already_running_does_not_kill_anything(box: Sandbox):
    box.keychain.write_text(KEY)
    bystander = subprocess.Popen(["sleep", "300"], start_new_session=True)
    try:
        result = box.run(box.launch, FAKE_CURL_MODE="up")
        assert result.returncode == 0, all_output(result)
        assert not box.called("uv")
        assert alive(bystander.pid), "服務已在跑的那條路不該去殺別人的行程"
    finally:
        bystander.kill()
        bystander.wait()


# ---- 啟動：等到逾時的兩種情況 ----


def test_launch_still_starting_says_so_and_opens_when_ready(box: Sandbox):
    box.keychain.write_text(KEY)
    proc = box.popen(
        box.launch,
        FAKE_UV_HANG="1",
        FAKE_CURL_MODE="after_file",
        JOBAPPLY_LAUNCH_POLLS="2",
    )
    lines: list[str] = []
    reader = threading.Thread(target=lambda: lines.extend(proc.stdout), daemon=True)
    reader.start()
    try:
        assert wait_until(lambda: any("還在啟動" in ln for ln in lines)), "".join(lines)
        assert not box.called("open"), "服務還沒好就不該打開網頁"
        assert not any("沒有啟動成功" in ln for ln in lines)
        (box.state / "up").write_text("")
        assert wait_until(lambda: box.called("open")), "好了之後應該自己打開網址"
        assert box.calls("open") == [("http://127.0.0.1:8765", "<unset>")]
    finally:
        for pid in box.service_pids()[:1]:  # 結束假服務，腳本才會離開
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        reader.join(timeout=5)


@pytest.mark.parametrize("exit_code", ["0", "3"])
def test_launch_reports_failure_when_service_already_exited(box: Sandbox, exit_code: str):
    box.keychain.write_text(KEY)
    result = box.run(
        box.launch,
        FAKE_CURL_MODE="down",
        FAKE_UV_SERVE_EXIT=exit_code,
        JOBAPPLY_LAUNCH_POLLS="4",
    )
    out = all_output(result)
    assert result.returncode == 1, out
    assert "沒有啟動成功" in out
    assert "還在啟動" not in out
    assert not box.called("open")
