#!/usr/bin/env python3
"""watchdog.py — 지속 모드 외부 드라이버. 사람만 실행한다.

세션이 죽어도 작업을 이어 붙인다:
  - 에이전트를 헤드리스로 실행하고, 끝나면 판정(decide)을 본다.
  - 아직 continue면 백오프 후 같은 세션을 이어서 재실행한다.
  - 마감·한도 상한·완료·막힘이면 보고할 시간을 준 뒤 멈추고 알린다.
  - 맥이 잠들었다 깨면, 잠든 시간만큼 마감을 연장한다 (--no-extend-on-sleep 로 끔).
  - Ctrl+C·종료 신호를 받으면 에이전트도 함께 끝낸다.
  - 중복 실행은 파일 잠금으로 막는다. 워치독이 강제로 죽었다면 다음 실행이 남은 에이전트를 정리한다.

사용:
  python3 watchdog.py --project /path/to/repo --agent claude
  python3 watchdog.py --project /path/to/repo --command "내 에이전트 실행 명령"
"""
import argparse
import contextlib
import json
import os
import shlex
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import persist  # noqa: E402
from agents import (AGENTS, PERSIST, SleepMeter, build_command, fill_prompt, final_report,  # noqa: E402
                    new_session_id, rate_limited, read_events, usage_windows)

CONTINUATION_PROMPT = f"""지속 모드 작업을 이어서 하십시오. 스킬 persisto의 규칙을 따르십시오.
init 은 사람이 이미 했습니다. 다시 하지 마십시오. 상태 도구는 이렇게 부릅니다: python3 "{PERSIST}" <명령>
1. 먼저 status 로 남은 시간·국면·한도 예산을 확인하십시오.
2. .persist/ledger.md 에서 이미 시도한 길을 확인하고 반복하지 마십시오.
3. gate 를 돌려 현재 상태를 직접 확인하십시오. 장부를 믿지 마십시오.
4. 시도마다 log 로 기록하고, 진전이 있으면 checkpoint 를 남기십시오.
5. 게이트 통과 전에는 완료라고 말하지 마십시오. 막히면 block 으로 이유를 남기고 멈추십시오.
6. 금지 명령 가드가 막으면 우회하지 말고 사람에게 넘기십시오.
7. 끝나면 무엇을 바꿨고 게이트 결과가 무엇인지 짧게 보고하십시오."""


class Interrupted(BaseException):
    pass


def on_signal(signum, _frame):
    raise Interrupted(signal.Signals(signum).name)


def log_line(root, msg):
    line = f"[{datetime.now(timezone.utc).isoformat(timespec='seconds')}] {msg}"
    print(line, flush=True)
    with contextlib.suppress(OSError):
        with (root / ".persist/watchdog.log").open("a", encoding="utf-8") as f:
            f.write(line + "\n")


def persist_cmd(root, *args):
    return subprocess.run([sys.executable, str(PERSIST), "--root", str(root), *args],
                          capture_output=True, text=True, errors="replace", timeout=120)


def decide(root):
    try:
        return json.loads(persist_cmd(root, "decide", "--json").stdout or "{}")
    except (ValueError, subprocess.TimeoutExpired):
        return {"decision": "stop", "reason": "판정을 읽을 수 없다."}


def notify(root, message):
    persist_cmd(root, "notify", "--message", message, "--title", "지속 모드 워치독")


def goal_prompt(root, base):
    """상태 파일의 완료 조건·게이트를 프롬프트 맨 앞에 박는다."""
    st = persist.load(root) or {}
    return (f"[목표] {st.get('task','')}\n[완료 조건] {st.get('done_when','')}\n"
            f"[게이트] {st.get('gate_command','')} 가 통과해야 완료다.\n\n{base}")


# ---------------------------------------------------------------- 잠금·프로세스

def started_at(pid):
    """프로세스 시작 시각 문자열. PID가 재사용됐는지 가리는 데 쓴다."""
    r = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True)
    return r.stdout.strip()


class Lock:
    def __init__(self, root):
        self.path, self.f = root / ".persist/watchdog.lock", None

    def acquire(self):
        self.f = self.path.open("a+")
        if persist.fcntl:
            try:
                persist.fcntl.flock(self.f, persist.fcntl.LOCK_EX | persist.fcntl.LOCK_NB)
            except OSError:
                self.f.close()
                return False
        return True

    def read(self):
        self.f.seek(0)
        try:
            data = json.loads(self.f.read() or "{}")
            return data if isinstance(data, dict) else {}
        except ValueError:
            return {}

    def write(self, **data):
        self.f.seek(0)
        self.f.truncate()
        self.f.write(json.dumps({"pid": os.getpid(), **data}))
        self.f.flush()

    def release(self):
        self.write()
        self.f.close()


def stop_group(pid, grace=15):
    """프로세스 그룹에 TERM, 안 끝나면 KILL. 직접 띄운 자식이 아니어도 된다."""
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 5)):
        try:
            os.killpg(pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        end = time.monotonic() + wait
        while time.monotonic() < end:
            with contextlib.suppress(ChildProcessError):
                os.waitpid(pid, os.WNOHANG)
            try:
                os.killpg(pid, 0)
            except (ProcessLookupError, PermissionError):
                return
            time.sleep(0.1)


def clean_orphan(root, lock):
    old = lock.read()
    pid = old.get("agent_pid")
    if pid and old.get("agent_started") and started_at(pid) == old["agent_started"]:
        log_line(root, f"이전 워치독이 남긴 에이전트를 끝낸다 (pid {pid})")
        stop_group(pid)


# ---------------------------------------------------------------- 실행

class Watchdog:
    def __init__(self, args, root, lock):
        self.args, self.root, self.lock = args, root, lock
        self.meter = SleepMeter(args.sleep_gap_threshold)
        self.extra = shlex.split(args.agent_args) if args.agent_args else []
        self.session_id, self.session_used = None, False
        self.read_from = 0

    def compensate_sleep(self):
        slept = self.meter.take()
        if slept:
            log_line(self.root, f"잠자기 구간 감지: 약 {slept}초")
            if not self.args.no_extend_on_sleep:
                persist_cmd(self.root, "extend", "--seconds", str(slept), "--reason", "맥 잠자기 보정")

    def record_usage(self):
        """헤드리스에서는 상태줄이 돌지 않으니 출력 스트림의 한도 사용률을 대신 적어 준다."""
        if self.args.agent != "claude":
            return
        with (self.root / ".persist/agent-output.log").open("rb") as f:
            f.seek(self.read_from)
            data = f.read()
        whole = data.rfind(b"\n") + 1  # 쓰는 중인 마지막 줄은 다음에 읽는다
        self.read_from += whole
        windows = usage_windows(data[:whole].decode("utf-8", errors="replace"))
        if windows:
            persist.atomic_write(self.root / ".persist/quota-live.json", json.dumps(windows))

    def command(self):
        prompt = goal_prompt(self.root, self.args.prompt)
        if self.args.command:
            persist.bind_session(self.root, None)
            return fill_prompt(self.args.command, prompt), True
        resume = False
        if self.args.agent == "claude":
            resume = self.session_used and not self.args.no_resume
            if not resume:
                self.session_id = new_session_id()
        persist.bind_session(self.root, self.session_id)
        return build_command(self.args.agent, prompt, self.session_id, resume, self.extra,
                             self.args.sandbox, skill=not resume), False

    def run_once(self):
        """에이전트 1회 실행. (종료코드, 이번 출력)"""
        cmd, shell = self.command()
        log_line(self.root, f"에이전트 실행: {self.args.command if shell else self.args.agent + ' (세션 ' + str(self.session_id) + ')'}")
        out_path = self.root / ".persist/agent-output.log"
        proc = None
        with out_path.open("ab") as out:
            offset = self.read_from = out.tell()
            try:
                proc = subprocess.Popen(cmd, shell=shell, cwd=str(self.root), stdin=subprocess.DEVNULL,
                                        stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
                self.lock.write(agent_pid=proc.pid, agent_started=started_at(proc.pid))
                self.watch(proc)
                self.record_usage()
            finally:
                if proc:
                    stop_group(proc.pid)  # 정상 종료여도 남은 손자까지 정리한다
                    proc.poll()
                self.lock.write()
        with out_path.open("rb") as f:
            f.seek(offset)
            output = f.read().decode("utf-8", errors="replace")
        return proc.returncode, output

    def watch(self, proc):
        stop_after = None
        while True:
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=self.args.poll_seconds)
                return
            self.compensate_sleep()
            self.record_usage()
            verdict = decide(self.root)
            if verdict.get("decision") == "continue":
                stop_after = None  # 완료가 취소됐거나 마감이 늘었다
            elif stop_after is None:
                stop_after = time.monotonic() + self.args.grace_seconds
                log_line(self.root, f"판정 {verdict.get('decision')}: {verdict.get('reason','')} "
                                    f"— 보고하도록 최대 {self.args.grace_seconds}초 기다린다")
            elif time.monotonic() >= stop_after:
                log_line(self.root, "유예 시간이 지나 에이전트를 멈춘다")
                return

    def rest(self, seconds):
        """쉬는 동안에도 잠자기와 판정(마감·사람의 block)을 본다."""
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            time.sleep(min(left, max(self.args.poll_seconds, 0.05)))
            self.compensate_sleep()
            if decide(self.root).get("decision") != "continue":
                return

    def progress_mark(self):
        st = persist.load(self.root) or {}
        return st.get("iteration"), persist.tree_fingerprint(self.root)

    def finish(self, verdict):
        log_line(self.root, f"종료: {verdict.get('decision')} — {verdict.get('reason','')}")
        persist_cmd(self.root, "handoff")
        notify(self.root, f"{verdict.get('decision')}: {verdict.get('reason','')}")
        return 0

    def loop(self):
        backoff, idle, launches = self.args.backoff_seconds, 0, 0
        while True:
            verdict = decide(self.root)
            if verdict.get("decision") != "continue":
                return self.finish(verdict)
            if launches > self.args.max_relaunches:
                message = "재실행 상한에 닿았다. 멈춘다."
                break
            if idle >= self.args.max_idle_relaunches:
                message = f"기록도 변경도 없는 재실행이 {idle}번 이어졌다. 멈춘다."
                break
            before = self.progress_mark()
            launches += 1
            code, output = self.run_once()
            log_line(self.root, f"에이전트 종료 (exit {code})")
            report = final_report(output)
            if report:
                persist.atomic_write(self.root / ".persist/last-report.md", report + "\n")
            limited, resets_at = rate_limited(self.args.agent, output, code)
            # 이번에 모델이 한마디라도 했으면 이어 갈 대화가 있다. 아니면 다음에는 새 세션으로 시작한다
            self.session_used = any(e.get("type") == "assistant" for e in read_events(output))
            if decide(self.root).get("decision") != "continue":
                continue
            if limited:
                wait = self.args.rate_limit_wait_seconds
                if resets_at:
                    wait = max(1, int(resets_at - time.time()) + 30)
                log_line(self.root, f"사용 한도에 걸렸다. {wait}초 쉰다.")
            else:
                idle = idle + 1 if self.progress_mark() == before else 0
                if idle == 0:
                    backoff = self.args.backoff_seconds
                wait = backoff
                backoff = min(backoff * 2, self.args.backoff_cap_seconds)
                log_line(self.root, f"아직 continue. {wait}초 뒤 재실행 ({launches}/{self.args.max_relaunches})")
            self.rest(wait)
        log_line(self.root, message)
        persist_cmd(self.root, "handoff")
        notify(self.root, message + " 인수인계 메모를 확인하십시오.")
        return 1


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="지속 모드 워치독")
    ap.add_argument("--project", default=".")
    ap.add_argument("--agent", choices=AGENTS, default=None)
    ap.add_argument("--no-resume", action="store_true", help="재실행 때 새 세션으로 시작")
    ap.add_argument("--command", default="", help="직접 지정하는 에이전트 실행 명령 (셸)")
    ap.add_argument("--agent-args", default="", help="에이전트에 추가로 붙일 인자")
    ap.add_argument("--sandbox", action="store_true", help="claude의 셸 명령을 OS 샌드박스 안에서만 실행")
    ap.add_argument("--prompt", default=CONTINUATION_PROMPT)
    ap.add_argument("--max-relaunches", type=int, default=20)
    ap.add_argument("--max-idle-relaunches", type=int, default=5,
                    help="기록도 파일 변경도 없는 재실행이 이만큼 이어지면 멈춘다")
    ap.add_argument("--backoff-seconds", type=float, default=60, help="재실행 간격 시작값. 두 배씩 는다")
    ap.add_argument("--backoff-cap-seconds", type=float, default=900)
    ap.add_argument("--rate-limit-wait-seconds", type=float, default=1800, help="리셋 시각을 모를 때 쉬는 시간")
    ap.add_argument("--grace-seconds", type=float, default=300, help="완료·중단 판정 뒤 보고할 시간")
    ap.add_argument("--poll-seconds", type=float, default=30)
    ap.add_argument("--sleep-gap-threshold", type=float, default=120)
    ap.add_argument("--no-extend-on-sleep", action="store_true")
    ap.add_argument("--caffeinate", action="store_true", help="macOS에서 유휴 잠자기를 막는다")
    args = ap.parse_args(argv)
    if not args.agent and not args.command:
        ap.error("--agent 또는 --command 가 필요하다")
    return args


def main():
    args = parse_args()
    root = Path(args.project).resolve()
    if not (root / ".persist/state.json").exists():
        print("지속 모드 상태가 없다. 먼저 persist.py init 을 실행하라.", file=sys.stderr)
        return 2
    if args.caffeinate and sys.platform == "darwin" and not os.environ.get("PERSIST_CAFFEINATED"):
        os.execvpe("caffeinate", ["caffeinate", "-is", sys.executable, str(Path(__file__).resolve()),
                                  *(a for a in sys.argv[1:] if a != "--caffeinate")],
                   dict(os.environ, PERSIST_CAFFEINATED="1"))
    lock = Lock(root)
    if not lock.acquire():
        print("이미 워치독이 돌고 있다.", file=sys.stderr)
        return 1
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, on_signal)
    try:
        clean_orphan(root, lock)
        return Watchdog(args, root, lock).loop()
    except Interrupted as e:
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, signal.SIG_IGN)
        log_line(root, f"{e} 신호를 받아 에이전트와 함께 멈췄다. 상태는 그대로다 (다시 실행하면 이어 간다).")
        persist_cmd(root, "handoff")
        return 130
    finally:
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
