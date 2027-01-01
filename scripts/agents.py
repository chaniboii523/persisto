"""에이전트 실행 공용 도구 — 명령 만들기, 세션 이어 가기, 한도 감지, 잠자기 감지."""
import json
import re
import shlex
import sys
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
PERSIST = HERE / "persist.py"
AGENTS = ["claude", "gemini", "codex", "antigravity"]

# 헤드리스 실행에만 얹는 권한 거부 규칙. 가드 훅과 별개로 Claude Code가 직접 지킨다.
DENY_RULES = [
    "Bash(git push *)", "Bash(git push)", "Bash(ssh *)", "Bash(scp *)", "Bash(sudo *)",
    "Bash(npm publish *)", "Bash(gh pr merge *)", "Bash(gh release *)",
    "Bash(terraform apply *)", "Bash(kubectl delete *)", "Bash(kubectl apply *)",
    "Read(**/.env)", "Read(**/.env.local)", "Read(**/.env.production)", "Read(**/*.pem)",
    "Read(~/.ssh/**)", "Read(~/.aws/**)",
    "Edit(.persist/state.json)", "Edit(.persist/baseline.json)", "Edit(.persist/guard.json)",
    "Edit(.claude/hooks/**)", "Edit(.claude/settings*.json)", "Edit(.claude/skills/persisto/**)",
]


def claude_settings(sandbox=False):
    deny = DENY_RULES
    if sandbox:  # 샌드박스는 Edit 거부를 OS 쓰기 금지로 바꾼다. 그러면 persist.py 도 상태를 못 쓴다
        deny = [r for r in deny if ".persist/" not in r]
    s = {"permissions": {"deny": deny}}
    if sandbox:
        s["sandbox"] = {"enabled": True, "allowUnsandboxedCommands": False}
    return json.dumps(s)


def build_command(agent, prompt, session_id=None, resume=False, extra=(), sandbox=False, skill=False):
    """헤드리스 실행 명령. session_id는 claude 전용."""
    if agent == "claude":
        if skill:  # 스킬 본문이 확실히 들어가게 슬래시 명령으로 시작한다
            prompt = "/persisto " + prompt
        cmd = ["claude", "-p", prompt, "--permission-mode", "auto",
               "--settings", claude_settings(sandbox), "--output-format", "stream-json", "--verbose"]
        if session_id:
            cmd += ["--resume" if resume else "--session-id", session_id]
    elif agent == "gemini":
        # 헤드리스에서는 yolo가 아니면 셸 도구가 제공되지 않는다. 가드 훅이 전제다.
        cmd = ["gemini", "-p", prompt, "--approval-mode", "yolo"]
    elif agent == "codex":
        # 가드 훅이 없다. 샌드박스(작업 폴더 쓰기, 네트워크 차단)가 경계다.
        cmd = ["codex", "exec", "--sandbox", "workspace-write", prompt]
    elif agent == "antigravity":
        # install.py --antigravity 로 단 가드 훅이 전제다. 샌드박스는 작업 폴더 밖 쓰기만 막는다.
        cmd = ["agy", "--sandbox", "--dangerously-skip-permissions", *extra, "-p", prompt]
        extra = ()
    else:
        raise SystemExit("--agent claude|gemini|codex|antigravity 또는 --command 중 하나가 필요하다")
    return cmd + list(extra)


def fill_prompt(template, prompt):
    """--command 의 {prompt} 자리에 안전하게 인용한 프롬프트를 넣는다. 이미 따옴표로 감쌌어도 된다."""
    quoted = shlex.quote(prompt)
    for form in ("'{prompt}'", '"{prompt}"', "{prompt}"):
        template = template.replace(form, "\0")
    return template.replace("\0", quoted)


def new_session_id():
    return str(uuid.uuid4())


# ---------------------------------------------------------------- 출력 읽기

RATE_LIMIT_TEXT = re.compile(
    r"rate limit(ed)?\b|usage limit|(session|weekly|5-hour) limit|limit reached|too many requests"
    r"|(error|status|code|http)\W{0,3}429\b", re.I)


def read_events(text):
    for line in text.splitlines():
        if line.startswith("{"):
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if isinstance(e, dict):
                yield e


def rate_limited(agent, output, exit_code):
    """(한도에 걸렸는가, 리셋 시각 epoch 또는 None)

    claude는 구조화된 이벤트로 판단한다. 다른 에이전트는 '실패로 끝났을 때만' 문구를 본다.
    작업 내용에 429나 한도라는 말이 나와도 쉬지 않게 하려는 것이다.
    """
    if agent == "claude":
        hit, resets = False, None
        for e in read_events(output):
            if e.get("type") == "rate_limit_event":
                info = e.get("rate_limit_info") or {}
                hit = info.get("status") == "rejected"
                resets = info.get("resetsAt") if hit else None
            elif e.get("type") == "result":
                if not e.get("is_error"):
                    hit, resets = False, None
                elif e.get("api_error_status") == 429:
                    hit = True
        return hit, resets
    if exit_code in (0, None):
        return False, None
    return bool(RATE_LIMIT_TEXT.search(output[-4000:])), None


def usage_windows(output):
    """claude 스트림에 실린 최신 한도 사용률을 상태줄과 같은 모양으로. 없으면 {}.

    unifiedWindows 는 문서에 없는 필드라 없어도 돌아가야 한다. 사용률은 0~1이다.
    """
    latest = {}
    for e in read_events(output):
        if e.get("type") != "rate_limit_event":
            continue
        windows = (e.get("rate_limit_info") or {}).get("unifiedWindows")
        for name, w in (windows.items() if isinstance(windows, dict) else ()):
            used = w.get("utilization") if isinstance(w, dict) else None
            if isinstance(used, (int, float)) and 0 <= used <= 2:
                latest[name] = {"used_percentage": round(used * 100, 1), "resets_at": w.get("resetsAt")}
    return latest


def final_report(output):
    """claude 스트림에서 마지막 보고 문장."""
    text = ""
    for e in read_events(output):
        if e.get("type") == "result" and isinstance(e.get("result"), str):
            text = e["result"]
    return text


# ---------------------------------------------------------------- 잠자기 감지

def _clocks():
    """(잠든 시간도 세는 시계, 깨어 있는 시간만 세는 시계)

    맥의 time.monotonic()은 잠든 동안 멈춘다. 그래서 하나만으로는 잠을 알 수 없고
    두 시계의 차이를 봐야 한다. 벽시계는 시각 보정에 흔들려 마지막 수단으로만 쓴다.
    """
    if sys.platform == "darwin" and hasattr(time, "CLOCK_MONOTONIC"):
        return (lambda: time.clock_gettime(time.CLOCK_MONOTONIC)), time.monotonic
    if hasattr(time, "CLOCK_BOOTTIME"):
        return (lambda: time.clock_gettime(time.CLOCK_BOOTTIME)), time.monotonic
    return time.time, time.monotonic


class SleepMeter:
    """마지막으로 물어본 뒤 컴퓨터가 잠든 시간(초). 짧은 잠도 모아서 threshold를 넘으면 돌려준다."""

    def __init__(self, threshold=120, clocks=None):
        self.total_clock, self.awake_clock = clocks or _clocks()
        self.threshold, self.pending = threshold, 0.0
        self.last = (self.total_clock(), self.awake_clock())

    def take(self):
        cur = (self.total_clock(), self.awake_clock())
        self.pending += max(0.0, (cur[0] - self.last[0]) - (cur[1] - self.last[1]))
        self.last = cur
        if self.pending < self.threshold:
            return 0
        slept, self.pending = int(self.pending), 0.0
        return slept
