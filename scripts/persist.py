#!/usr/bin/env python3
"""persist.py — 지속 모드의 '시계'와 '장부'.

모델은 시간을 느끼지 못한다. 이 스크립트가 clock 도구 역할을 한다:
마감을 기록하고, 남은 시간을 알려 주고, 시도 기록을 남기고,
검증 게이트를 실행하고, 계속할지 멈출지를 결정한다.

상태는 프로젝트 루트의 .persist/ 에 산다.
  .persist/state.json     기계가 읽는 상태 (잠금 + 원자적 교체로만 쓴다)
  .persist/baseline.json  시작 시점의 테스트 파일 해시
  .persist/ledger.md      사람이 읽는 시도 기록
  .persist/HANDOFF.md     인수인계 메모
  .persist/checkpoints/   되돌릴 지점 (패치 + 트리 id)
  .persist/objects/       체크포인트용 git 객체 (.git 을 건드리지 않는다)

표준 라이브러리만 쓴다. Python 3.9+.
"""
import argparse
import contextlib
import fnmatch
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows: 잠금 없이 원자적 교체만 쓴다
    fcntl = None

STATE_DIR = ".persist"
VERSION = 2
GATE_TIMEOUT = 1500        # 훅 제한 시간(1800초)보다 짧아야 훅이 먼저 죽지 않는다
GATE_CACHE_SECONDS = 600   # 멈춤 훅만 쓰는 실패 캐시의 수명
MAX_UNLOGGED_BLOCKS = 5
# credentials_form.ts 같은 소스 코드까지 비밀로 보지 않도록 확장자를 좁힌다
SECRET_GLOBS = [".env", ".env.*", "*.pem", "*.key", "id_rsa*", "id_ed25519*", "credentials",
                *(f"*credentials*.{e}" for e in ("json", "yml", "yaml", "csv", "ini", "txt", "toml", "xml"))]
SECRET_OK = re.compile(r"\.(example|sample|template)$", re.I)
TEST_PATH = re.compile(
    r"(^|/)(tests?|specs?|__tests__|__snapshots__)/|(^|/)test_[^/]+\.\w+$"
    r"|\.(test|spec)\.\w+$|_(test|spec)\.\w+$|(^|/)conftest\.py$", re.I)


class StateError(Exception):
    """상태 파일이 있는데 읽을 수 없다."""


# ---------------------------------------------------------------- 시간·경로

def now():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_iso(s):
    """시간대가 없으면 이 컴퓨터의 현지 시각으로 본다."""
    dt = datetime.fromisoformat(s.strip().replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.astimezone()


def find_root(start):
    """start에서 위로 올라가며 상태 파일이 있는 가장 가까운 폴더를 찾는다."""
    start = Path(start).resolve()
    for d in (start, *start.parents):
        if (d / STATE_DIR / "state.json").exists():
            return d
    return None


def root_of(args):
    r = getattr(args, "root", None) or os.environ.get("PERSIST_ROOT")
    if r:
        return Path(r).resolve()
    return find_root(os.getcwd()) or Path(os.getcwd()).resolve()


def state_path(root):
    return Path(root) / STATE_DIR / "state.json"


def ledger_path(root):
    return Path(root) / STATE_DIR / "ledger.md"


def ensure_dir(root):
    d = Path(root) / STATE_DIR
    d.mkdir(parents=True, exist_ok=True)
    gi = d / ".gitignore"
    if not gi.exists():  # 전역 설치여도 상태가 커밋되지 않게 폴더 스스로 무시한다
        gi.write_text("*\n", encoding="utf-8")
    return d


# ---------------------------------------------------------------- 저장

@contextlib.contextmanager
def locked(root):
    """읽기-수정-쓰기를 한 덩어리로 만든다."""
    d = ensure_dir(root)
    with (d / "state.lock").open("a") as f:
        if fcntl:
            fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl:
                fcntl.flock(f, fcntl.LOCK_UN)


def atomic_write(path, text):
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def load(root):
    p = state_path(root)
    if not p.exists():
        return None
    try:
        st = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(st, dict) or "status" not in st:
            raise ValueError("형식이 다르다")
        return st
    except (ValueError, OSError) as e:
        raise StateError(f"상태 파일을 읽을 수 없다: {p} ({e})")


def save(root, st):
    ensure_dir(root)
    atomic_write(state_path(root), json.dumps(st, ensure_ascii=False, indent=2))


def ledger(root, line):
    ensure_dir(root)
    with ledger_path(root).open("a", encoding="utf-8") as f:
        f.write(line.rstrip() + "\n")


def fmt_dur(seconds):
    seconds = int(abs(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}시간 {m}분"
    if m:
        return f"{m}분 {s}초"
    return f"{s}초"


# ---------------------------------------------------------------- 판정

IMMUTABLE_FIELDS = ("version", "task", "done_when", "gate_command", "gate_on_stop",
                    "gate_timeout", "started_at", "deadline", "max_iterations", "stall_limit",
                    "lock_tests", "base_commit", "baseline_digest", "baseline_gate")


def integrity_hash(st):
    payload = {k: st.get(k) for k in IMMUTABLE_FIELDS}
    q = st.get("quota") or {}
    payload["quota_cap_percent"] = q.get("cap_percent")
    payload["quota_window"] = q.get("window")
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def integrity_ok(st):
    return st.get("integrity") == integrity_hash(st)


def score_trend(st):
    """최근 점수 3개의 추세. 점수가 없으면 None."""
    scores = [a["score"] for a in st.get("attempts", []) if a.get("score") is not None]
    if len(scores) < 3:
        return None
    recent = scores[-3:]
    delta = recent[-1] - recent[0]
    if st.get("lower_is_better"):
        delta = -delta
    scale = max(abs(recent[0]), 1e-9)
    if delta > scale * 0.01:
        return "improving"
    if delta < -scale * 0.01:
        return "worsening"
    return "flat"


ADVICE = {
    "expired": "마감이 지났다. 새 시도를 시작하지 말고 현재 상태와 남은 일을 정리해 보고하라.",
    "explore": "탐색 국면. 가설을 세우고 가장 값싼 검증부터 시도하라. 막다른 길이면 빨리 버려라.",
    "converge": "수렴 국면. 새 접근을 늘리지 말고, 가장 유망한 길 하나로 좁혀 완성도를 올려라.",
    "verify": "검증 국면. 새 기능을 시작하지 마라. 게이트를 돌리고, 실패를 고치고, 회귀를 확인하라.",
    "wrap-up": "마무리 국면. 새 시도 금지. persist.py handoff 로 인수인계를 쓰고 보고한 뒤 멈춰라.",
}
TREND_ADVICE = {
    ("explore", "improving"): "점수가 오르는 중이다. 지금 접근을 유지하라.",
    ("explore", "flat"): "점수가 평평하다. 접근을 바꾸거나 병렬 시도를 고려하라.",
    ("explore", "worsening"): "점수가 나빠지고 있다. persist.py restore 로 되돌리거나 접근을 버려라.",
    ("converge", "improving"): "점수가 오르는 중이다. 지금 접근을 유지하라.",
    ("converge", "flat"): "점수가 평평하다. 지금까지 가장 좋았던 길 하나만 남기고 나머지는 버려라.",
    ("converge", "worsening"): "점수가 나빠지고 있다. 가장 좋았던 체크포인트로 restore 하라.",
}


def pacing(st, at=None):
    """남은 비율로 국면을 정한다. 소울의 시간 배분 규칙과 짝이다.

    점수 추세는 탐색/수렴 경계만 옮긴다. 검증·마무리 시점은 추세가 미루지 못한다.
    """
    at = at or now()
    start, deadline = parse_iso(st["started_at"]), parse_iso(st["deadline"])
    total = max((deadline - start).total_seconds(), 1)
    remaining = (deadline - at).total_seconds()
    frac = remaining / total
    quota_frac = quota_fraction_remaining(st)
    if quota_frac is not None:
        frac = min(frac, quota_frac)
    trend = score_trend(st)
    explore_above = {"improving": 0.40, "flat": 0.65, "worsening": 0.65}.get(trend, 0.50)
    if remaining <= 0:
        phase = "expired"
    elif frac <= 0.05:
        phase = "wrap-up"
    elif frac <= 0.20:
        phase = "verify"
    elif frac <= explore_above:
        phase = "converge"
    else:
        phase = "explore"
    advice = " ".join(x for x in (ADVICE[phase], TREND_ADVICE.get((phase, trend), "")) if x)
    return {
        "phase": phase,
        "advice": advice,
        "score_trend": trend,
        "remaining_seconds": int(remaining),
        "remaining": fmt_dur(remaining) + (" 남음" if remaining > 0 else " 초과"),
        "elapsed": fmt_dur((at - start).total_seconds()),
        "fraction_remaining": round(frac, 3),
    }


def avg_attempt_seconds(st):
    times = [a["duration_seconds"] for a in st.get("attempts", []) if a.get("duration_seconds")]
    return sum(times) / len(times) if times else None


def quota_fraction_remaining(st):
    """한도 예산 중 남은 비율. 예산이 없거나 사용량을 모르면 None."""
    q = st.get("quota") or {}
    cap, used = q.get("cap_percent"), q.get("used_percent")
    if cap is None or used is None:
        return None
    allowed = cap - (q.get("start_percent") or 0)
    if allowed <= 0:
        return 0.0
    return max(0.0, min(1.0, (cap - used) / allowed))


def gate_counts_as_done(st):
    """게이트가 시작부터 통과였거나 확인 안 했다면, 기록된 시도가 있어야 완료로 친다."""
    return st.get("baseline_gate") == "fail" or st.get("iteration", 0) >= 1


def decide(st, at=None):
    """계속 / 완료 / 중단 판정. 훅과 모델이 같은 판정을 본다. 상태를 바꾸지 않는다."""
    at = at or now()
    if st is None:
        return {"decision": "stop", "reason": "지속 모드 상태가 없다 (.persist/state.json 없음)."}
    if st.get("version") != VERSION:
        return {"decision": "stop", "reason": "이전 버전의 상태 파일이다. 사람이 init 으로 새로 시작해야 한다."}
    if not integrity_ok(st):
        return {"decision": "stop",
                "reason": ("상태 파일의 불변 항목(작업·완료 조건·게이트·마감·상한·한도 상한)이 "
                           "기록과 다르다. 게이트나 상한을 몰래 바꾸는 건 금지다. "
                           "사람이 확인해야 한다.")}
    if st["status"] == "done":
        extra = " 단, 기존 테스트 파일이 바뀌었으니 사람이 확인해야 한다." if st.get("tests_changed") else ""
        return {"decision": "done", "reason": f"완료로 표시됐다: {st.get('status_reason', '')}.{extra}"}
    if st["status"] != "active":
        return {"decision": "stop", "reason": f"상태가 {st['status']}이다: {st.get('status_reason', '')}"}
    p = pacing(st, at)
    if p["phase"] == "expired":
        return {"decision": "stop", "reason": "마감이 지났다. 인수인계 메모를 쓰고 보고하라."}
    if st["iteration"] >= st["max_iterations"]:
        return {"decision": "stop",
                "reason": f"최대 시도 횟수({st['max_iterations']})에 닿았다. 인수인계 메모를 쓰고 보고하라."}
    q = st.get("quota") or {}
    if q.get("cap_percent") is not None and q.get("used_percent") is not None \
            and q["used_percent"] >= q["cap_percent"]:
        return {"decision": "stop",
                "reason": (f"한도 예산에 닿았다 ({q.get('window', '한도')} {q['used_percent']}% "
                           f">= 상한 {q['cap_percent']}%). 인수인계 메모를 쓰고 보고하라. "
                           "한도를 더 쓰는 건 사람 결정이다.")}
    if p["phase"] == "wrap-up":
        if st.get("handoff_iteration") == st["iteration"]:
            return {"decision": "stop", "reason": "마무리 국면이고 인수인계도 썼다. 보고하고 멈춰라."}
        return {"decision": "continue", "phase": "wrap-up",
                "reason": f"{p['remaining']}, 국면=wrap-up. {p['advice']}"}
    head = f"아직 완료 조건을 충족하지 못했다. {p['remaining']}, 국면={p['phase']}. "
    if st.get("stalls", 0) >= st.get("stall_limit", 3):
        turn = ("가정을 의심하고, 접근을 바꾸거나, 문제를 더 작게 쪼개라. " if p["phase"] == "explore"
                else "가장 좋았던 상태로 되돌려 그 길만 다듬어라. ")
        return {"decision": "continue", "phase": p["phase"],
                "reason": (f"{head}진전 없는 시도가 {st['stalls']}번 이어졌다. 같은 접근을 반복하지 마라. "
                           f"{turn}정말 막혔으면 persist.py block 으로 이유를 남기고 멈춰라.")}
    avg = avg_attempt_seconds(st)
    extra = ""
    if avg and p["remaining_seconds"] < avg * 2 and p["phase"] != "verify":
        extra = " 남은 시간이 평균 시도 시간의 2배 미만이다. 새 시도를 시작하지 말고 수렴·검증으로 넘어가라."
    return {"decision": "continue", "phase": p["phase"],
            "reason": f"{head}{p['advice']}{extra} 시도를 마치면 게이트를 돌리고 persist.py log 로 기록하라."}


def settle(root, st):
    """시간이 흘러 바뀐 것(마감 만료, 라이브 한도)을 상태에 반영한다. 잠금 안에서 부른다."""
    changed = refresh_live_quota(root, st)
    if (st["status"] == "active" and st.get("version") == VERSION and integrity_ok(st)
            and now() >= parse_iso(st["deadline"])):
        st["status"], st["status_reason"] = "expired", f"마감 {st['deadline']} 경과"
        ledger(root, f"\n- 상태 변경: expired — 마감 경과 ({iso(now())})\n")
        changed = True
    if changed:
        save(root, st)
    return st


def set_quota_used(root, st, used, resets_at=None, source="수동"):
    q = st["quota"]
    prev = q.get("used_percent")
    reset = (resets_at and q.get("resets_at") and resets_at > q["resets_at"] + 60) or \
            (prev is not None and used < prev - 1)
    if reset:  # 사용률은 창이 리셋될 때만 줄어든다
        ledger(root, f"- 한도 리셋 감지({source}): {prev}% → {used}%. 시작점을 0으로 조정")
        q["start_percent"] = 0
    q["used_percent"] = used
    q["updated_at"] = iso(now())
    if resets_at:
        q["resets_at"] = resets_at


def read_live_quota(root, window):
    f = Path(root) / STATE_DIR / "quota-live.json"
    try:
        entry = (json.loads(f.read_text(encoding="utf-8")).get(window) or {})
        return entry.get("used_percentage"), entry.get("resets_at"), f.stat().st_mtime
    except (OSError, ValueError, AttributeError):
        return None, None, 0


def refresh_live_quota(root, st):
    """상태줄이 남긴 값이 마지막 기록보다 새로우면 자동으로 반영한다."""
    if not st.get("quota") or st["status"] != "active":
        return False
    used, resets_at, mtime = read_live_quota(root, st["quota"].get("window", "five_hour"))
    if used is None or used == st["quota"].get("used_percent"):
        return False
    last = parse_iso(st["quota"].get("updated_at") or st["started_at"]).timestamp()
    if mtime <= last:
        return False
    set_quota_used(root, st, used, resets_at, "상태줄")
    return True


# ---------------------------------------------------------------- git 스냅샷

def git(root, *args, env=None, input=None, timeout=120):
    return subprocess.run(["git", *args], cwd=str(root), env=env, input=input,
                          capture_output=True, timeout=timeout)


def git_out(root, *args, **kw):
    r = git(root, *args, **kw)
    return r.stdout.decode("utf-8", "surrogateescape").strip() if r.returncode == 0 else None


def head_commit(root):
    try:
        return git_out(root, "rev-parse", "--verify", "-q", "HEAD^{commit}")
    except OSError:
        return None


def excludes():
    """git add 에 줄 제외 규칙. .persist 는 넣지 않는다.

    이미 무시된 경로를 이름으로 제외하면 git add 가 오류로 끝난다. .persist 는 자기 .gitignore 로 빠진다.
    """
    return [f":(exclude,top,glob)**/{g}" for g in SECRET_GLOBS]


def is_secret_name(path):
    name = os.path.basename(path).lower()
    return not SECRET_OK.search(name) and any(fnmatch.fnmatch(name, g) for g in SECRET_GLOBS)


def object_env(root, private=True):
    """체크포인트 객체를 .persist/objects 에 쌓게 하는 환경. .git 을 부풀리지 않는다."""
    env = dict(os.environ)
    for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        env.pop(k, None)
    if private:
        real = git_out(root, "rev-parse", "--git-path", "objects")
        real = (Path(root) / real).resolve()
        mine = ensure_dir(root) / "objects"
        mine.mkdir(exist_ok=True)
        env["GIT_OBJECT_DIRECTORY"] = str(mine)
        env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = str(real)
    return env


def snapshot_tree(root, private=True):
    """작업 트리(새 파일 포함, 무시·비밀 파일 제외)를 트리 객체로 만든다.

    임시 인덱스를 쓰므로 사용자의 스테이징 상태를 건드리지 않는다.
    """
    if not head_commit(root):
        raise RuntimeError("git 저장소가 아니거나 커밋이 하나도 없다. 먼저 커밋을 하나 만들어라.")
    d = ensure_dir(root)
    fd, idx = tempfile.mkstemp(dir=str(d), prefix="index.")
    os.close(fd)
    os.unlink(idx)
    env = object_env(root, private)
    env["GIT_INDEX_FILE"] = idx
    top = git_out(root, "rev-parse", "--show-toplevel")

    def step(*cmd):
        r = git(top, *cmd, env=env, timeout=600)
        if r.returncode != 0:
            raise RuntimeError(f"스냅샷 실패 (git {cmd[0]}): {r.stderr.decode(errors='replace').strip()}")
        return r.stdout
    try:
        step("read-tree", "HEAD")
        step("add", "-A", "--", ":/", *excludes())
        # 위 제외 규칙이 함께 뺀 .env.example 류는 다시 넣는다
        names = step("ls-files", "-m", "-o", "--exclude-standard", "-z", "--", ":(top,glob)**/.env.*")
        fine = sorted({os.fsdecode(n) for n in names.split(b"\0") if n and SECRET_OK.search(os.fsdecode(n))})
        if fine:
            step("add", "-A", "--", *(f":(top,literal){n}" for n in fine))
        return step("write-tree").decode().strip()
    finally:
        for p in (idx, idx + ".lock"):
            with contextlib.suppress(OSError):
                os.unlink(p)


def tree_diff(root, base, tree, *opts, paths=(), private=True):
    r = git(git_out(root, "rev-parse", "--show-toplevel"), "diff", *opts, base, tree, "--", *paths,
            env=object_env(root, private), timeout=600)
    if r.returncode != 0:
        raise RuntimeError(f"diff 실패: {r.stderr.decode(errors='replace').strip()}")
    return r.stdout


def changed_files(root, base, tree, private=True):
    """[(상태 글자, 경로)] — 한글·공백 경로도 그대로."""
    parts = tree_diff(root, base, tree, "--name-status", "--no-renames", "-z",
                      private=private).decode("utf-8", "surrogateescape").split("\0")
    return [(parts[i], parts[i + 1]) for i in range(0, len(parts) - 1, 2)]


def secret_excludes(root, base, tree, private=True):
    """이미 커밋된 비밀 파일도 패치에 실리지 않게 하는 경로 규칙."""
    return [":/", *(f":(exclude,top,literal){p}" for _, p in changed_files(root, base, tree, private)
                    if is_secret_name(p))]


def untracked_files(root):
    r = git(root, "ls-files", "-o", "--exclude-standard", "-z", "--", ".", ":(exclude).persist")
    return [os.fsdecode(p) for p in r.stdout.split(b"\0") if p] if r.returncode == 0 else []


def file_digest(path):
    try:
        stt = os.lstat(path)
        if os.path.islink(path):
            return "link:" + os.readlink(path)
        if not os.path.isfile(path):
            return "other"
        if stt.st_size > 20_000_000:
            return f"big:{stt.st_size}:{stt.st_mtime_ns}"
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return "missing"


def tree_fingerprint(root):
    """커밋 + 추적 파일 변경 + 새 파일의 '내용'까지 넣은 지문. git이 아니면 None."""
    head = head_commit(root)
    if not head:
        return None
    try:
        diff = git(root, "diff", "--binary", "HEAD", "--", ".", ":(exclude).persist")
        if diff.returncode != 0:
            return None
        h = hashlib.sha256(head.encode() + b"\0" + diff.stdout)
        for name in sorted(untracked_files(root)):
            h.update(os.fsencode(name) + b"\0" + file_digest(Path(root) / name).encode() + b"\0")
        return h.hexdigest()
    except (OSError, subprocess.TimeoutExpired):
        return None


def test_file_hashes(root):
    r = git(root, "ls-files", "-z") if head_commit(root) else None
    names = [os.fsdecode(p) for p in r.stdout.split(b"\0") if p] if r and r.returncode == 0 else []
    names += untracked_files(root) if names else []
    return {n: file_digest(Path(root) / n) for n in sorted(set(names))
            if TEST_PATH.search(n) and not n.startswith((".persist/", ".claude/", ".gemini/", ".agents/"))}


def digest_of(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


def changed_tests(root, st):
    """시작할 때 있던 테스트 파일 중 바뀌거나 사라진 것. 새로 추가한 테스트는 문제 삼지 않는다."""
    try:
        base = json.loads((Path(root) / STATE_DIR / "baseline.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ["(.persist/baseline.json 을 읽을 수 없음)"]
    if digest_of(base) != st.get("baseline_digest"):
        return ["(.persist/baseline.json 이 바뀜)"]
    return [n for n, h in base.items() if file_digest(Path(root) / n) != h]


# ---------------------------------------------------------------- 게이트

def kill_group(proc, grace=5):
    """프로세스 그룹 전체를 끝낸다. 손자 프로세스가 남지 않게."""
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 5)):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            break
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=wait)
        if sig == signal.SIGTERM:
            time.sleep(0.1)  # 리더가 먼저 끝나도 남은 손자에게 KILL까지 보낸다
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=5)


def execute(cmd, cwd, timeout, shell=True, env=None):
    """명령을 자기 프로세스 그룹에서 돌린다. (종료코드 또는 None, 출력, 시간초과 여부)"""
    with tempfile.TemporaryFile() as out:
        proc = subprocess.Popen(cmd, shell=shell, cwd=str(cwd), stdin=subprocess.DEVNULL,
                                stdout=out, stderr=subprocess.STDOUT, start_new_session=True, env=env)
        timed_out = False
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            kill_group(proc)
        except BaseException:
            kill_group(proc)
            raise
        size = out.seek(0, os.SEEK_END)
        out.seek(max(0, size - 200_000))
        text = out.read().decode("utf-8", errors="replace")
    return (None if timed_out else proc.returncode), text, timed_out


def measure_gate(root, cmd, timeout):
    fingerprint = tree_fingerprint(root)
    code, out, timed_out = execute(cmd, root, timeout)
    if timed_out:
        out += f"\n게이트가 {timeout}초 안에 끝나지 않았다."
    return {"at": iso(now()), "command": cmd, "exit_code": code, "passed": code == 0,
            "output_tail": out[-4000:], "fingerprint": fingerprint}


def run_gate(root, timeout=None, allow_cache=False):
    """게이트를 돌려 상태에 반영한다. (결과, 상태)

    실행 중에는 잠그지 않는다. 긴 테스트가 log 를 막으면 안 된다.
    """
    st = require_state(root)
    cmd = st.get("gate_command", "")
    if not cmd:
        return None, st
    last = st.get("last_gate") or {}
    if allow_cache and last and not last.get("passed") and last.get("command") == cmd \
            and last.get("fingerprint") \
            and (now() - parse_iso(last["at"])).total_seconds() < GATE_CACHE_SECONDS \
            and last["fingerprint"] == tree_fingerprint(root):
        return last, st
    result = measure_gate(root, cmd, timeout or st.get("gate_timeout") or GATE_TIMEOUT)
    with locked(root):
        st = settle(root, require_state(root))
        st["last_gate"], st["gate_passed"] = result, result["passed"]
        ledger(root, f"- 게이트 `{cmd}` → {'통과' if result['passed'] else '실패'} "
                     f"(exit {result['exit_code']}) {result['at']}")
        if result["passed"] and st["status"] in ("active", "expired") and integrity_ok(st):
            finish_by_gate(root, st)
        elif not result["passed"] and st["status"] == "done" and st.get("done_by") == "gate":
            st["status"], st["status_reason"] = "active", "완료 뒤 게이트가 다시 실패해 완료를 취소했다"
            ledger(root, f"\n- 완료 취소: 게이트가 다시 실패했다 ({iso(now())})\n")
            settle(root, st)
        save(root, st)
    return result, st


def finish_by_gate(root, st):
    st["tests_changed"] = changed_tests(root, st)
    if not gate_counts_as_done(st):
        ledger(root, "- 게이트는 통과지만 시작부터 통과였거나 확인하지 않은 게이트라, 기록된 시도가 있어야 완료로 친다")
        return
    if st["tests_changed"]:
        names = ", ".join(st["tests_changed"][:10])
        if st.get("lock_tests"):
            st["status"] = "blocked"
            st["status_reason"] = f"게이트는 통과했지만 잠근 테스트가 바뀌었다: {names}. 사람이 확인해야 한다"
            ledger(root, f"\n- 상태 변경: blocked — {st['status_reason']}\n")
            return
        ledger(root, f"- 주의: 시작할 때 있던 테스트가 바뀌었다 — {names}")
    st["status"], st["done_by"], st["status_reason"] = "done", "gate", "검증 게이트 통과"


def require_state(root):
    try:
        st = load(root)
    except StateError as e:
        print(str(e), file=sys.stderr)
        raise SystemExit(2)
    if st is None:
        print("지속 모드 상태가 없다. 먼저 persist.py init 을 실행하라.", file=sys.stderr)
        raise SystemExit(2)
    return st


# ---------------------------------------------------------------- 명령

def percent(s):
    v = float(s)
    if not 0 <= v <= 100:
        raise argparse.ArgumentTypeError("0~100 사이여야 한다")
    return v


def positive(kind):
    def conv(s):
        v = kind(s)
        if v <= 0:
            raise argparse.ArgumentTypeError("0보다 커야 한다")
        return v
    return conv


def cmd_init(args):
    root = root_of(args)
    try:
        existing = load(root)
    except StateError as e:
        existing = None
        if not args.force:
            print(f"{e}\n새로 시작하려면 --force 를 붙여라.", file=sys.stderr)
            return 1
    if existing and existing.get("version") == VERSION:
        with locked(root):
            existing = settle(root, require_state(root))
        if existing["status"] in ("active", "paused", "blocked") and not args.force:
            print(f"이미 {existing['status']} 상태인 지속 모드가 있다. 덮어쓰려면 --force 를 붙여라.")
            print(json.dumps(status_dict(existing), ensure_ascii=False, indent=2))
            return 1
    start = now()
    try:
        deadline = parse_iso(args.deadline) if args.deadline else start + timedelta(hours=args.hours)
    except ValueError:
        print(f"마감 형식이 틀렸다: {args.deadline} (예: 2026-12-31T09:00)", file=sys.stderr)
        return 2
    if deadline <= start:
        print(f"마감이 이미 지났다: {iso(deadline)}", file=sys.stderr)
        return 2
    if not args.gate and args.lock_tests:
        print("--lock-tests 는 --gate 와 함께 써야 한다.", file=sys.stderr)
        return 2

    baseline_gate, last_gate = "none", None
    if args.gate:
        baseline_gate = "skipped"
        if not args.skip_baseline:
            ensure_dir(root)
            last_gate = measure_gate(root, args.gate, args.gate_timeout)
            baseline_gate = "pass" if last_gate["passed"] else "fail"
            if last_gate["passed"] and not args.allow_green:
                print("게이트가 시작 전부터 통과한다. 이 게이트로는 작업이 끝났는지 알 수 없다.\n"
                      "완료 조건까지 검사하는 명령으로 바꾸거나(예: 실패하는 재현 테스트 추가, "
                      "`&& ! grep -rn 구API src`), 유지가 목적이면 --allow-green 을 붙여라.", file=sys.stderr)
                return 3

    tests = test_file_hashes(root)
    st = {
        "version": VERSION,
        "task": args.task,
        "done_when": args.done_when or "",
        "gate_command": args.gate or "",
        "gate_on_stop": not args.no_gate_on_stop,
        "gate_timeout": args.gate_timeout,
        "started_at": iso(start),
        "deadline": iso(deadline),
        "max_iterations": args.max_iterations,
        "stall_limit": args.stall_limit,
        "lock_tests": args.lock_tests,
        "base_commit": head_commit(root),
        "baseline_digest": digest_of(tests),
        "baseline_gate": baseline_gate,
        "iteration": 0,
        "stalls": 0,
        "best_score": None,
        "lower_is_better": args.lower_is_better,
        "gate_passed": False,
        "last_gate": last_gate,
        "status": "active",
        "status_reason": "",
        "guard_released": False,
        "session_id": env_session(),
        "attempts": [],
        "last_attempt_at": iso(start),
        "quota": {
            "window": args.quota_window,
            "cap_percent": args.quota_cap_percent,
            "start_percent": args.quota_start_percent,
            "used_percent": args.quota_start_percent,
            "updated_at": iso(start),
        } if args.quota_cap_percent is not None else None,
    }
    st["integrity"] = integrity_hash(st)
    with locked(root):
        atomic_write(Path(root) / STATE_DIR / "baseline.json",
                     json.dumps(tests, ensure_ascii=False, indent=1))
        save(root, st)
        ledger(root, f"\n# 지속 모드 시작 {iso(start)}\n")
        ledger(root, f"- 작업: {args.task}")
        if args.done_when:
            ledger(root, f"- 완료 조건: {args.done_when}")
        ledger(root, f"- 마감: {iso(deadline)} ({fmt_dur((deadline-start).total_seconds())})")
        ledger(root, f"- 게이트: `{args.gate or '(없음 — 완료 판정을 모델이 한다. 약한 설정이다)'}`"
                     f" (시작 시점: {baseline_gate})")
        ledger(root, f"- 상한: 최대 {args.max_iterations}회 시도, 진전 없는 시도 {args.stall_limit}회면 접근 전환 요구")
        if args.quota_cap_percent is not None:
            ledger(root, f"- 한도 예산: {args.quota_window} {args.quota_start_percent}%에서 시작, "
                         f"{args.quota_cap_percent}%까지만 사용")
        ledger(root, "")
    print(json.dumps(status_dict(st), ensure_ascii=False, indent=2))
    return 0


def status_dict(st):
    p, d, avg = pacing(st), decide(st), avg_attempt_seconds(st)
    return {
        "task": st["task"],
        "done_when": st.get("done_when", ""),
        "status": st["status"],
        "deadline": st["deadline"],
        "elapsed": p["elapsed"],
        "remaining": p["remaining"],
        "phase": p["phase"],
        "advice": p["advice"],
        "iteration": st["iteration"],
        "max_iterations": st["max_iterations"],
        "stalls": st.get("stalls", 0),
        "avg_attempt": fmt_dur(avg) if avg else None,
        "gate_command": st.get("gate_command", ""),
        "gate_passed": st.get("gate_passed", False),
        "tests_changed": st.get("tests_changed") or [],
        "decision": d["decision"],
        "decision_reason": d["reason"],
        "quota": st.get("quota"),
        "quota_fraction_remaining": quota_fraction_remaining(st),
    }


def cmd_status(args):
    root = root_of(args)
    require_state(root)
    with locked(root):
        st = settle(root, require_state(root))
    s = status_dict(st)
    if args.json:
        print(json.dumps(s, ensure_ascii=False, indent=2))
        return 0
    print(f"작업: {s['task']}")
    if s["done_when"]:
        print(f"완료 조건: {s['done_when']}")
    print(f"상태 {s['status']} / 경과 {s['elapsed']} / {s['remaining']} / 국면 {s['phase']}")
    print(f"시도 {s['iteration']}/{s['max_iterations']}회, 정체 {s['stalls']}회"
          + (f", 평균 시도 {s['avg_attempt']}" if s["avg_attempt"] else ""))
    if s.get("quota"):
        q = s["quota"]
        print(f"한도 예산: {q['window']} 사용 {q['used_percent']}% / 상한 {q['cap_percent']}%"
              f" (시작 {q['start_percent'] or 0}%, 확인 {q.get('updated_at')})")
    print(f"판정: {s['decision']} — {s['decision_reason']}")
    return 0


def cmd_log(args):
    root = root_of(args)
    require_state(root)
    with locked(root):
        st = settle(root, require_state(root))
        at = now()
        last = parse_iso(st.get("last_attempt_at") or st["started_at"])
        st["iteration"] += 1
        st["last_attempt_at"] = iso(at)
        if args.lower_is_better:
            st["lower_is_better"] = True
        improved = False
        if args.score is not None:
            best = st.get("best_score")
            improved = best is None or (args.score < best if st.get("lower_is_better") else args.score > best)
            if improved:
                st["best_score"] = args.score
        if args.result in ("progress", "pass") or improved:
            st["stalls"] = 0
        else:
            st["stalls"] = st.get("stalls", 0) + 1
        if args.quota_used_percent is not None and st.get("quota"):
            set_quota_used(root, st, args.quota_used_percent)
        st["attempts"].append({
            "n": st["iteration"], "at": iso(at), "attempt": args.attempt, "result": args.result,
            "learned": args.learned or "", "next": args.next or "", "score": args.score,
            "duration_seconds": max(int((at - last).total_seconds()), 0),
        })
        p = pacing(st, at)
        ledger(root, f"## 시도 {st['iteration']} · {iso(at)} · {p['remaining']} · 국면 {p['phase']}")
        ledger(root, f"- 시도: {args.attempt}")
        ledger(root, f"- 결과: {args.result}" + (f" (점수 {args.score})" if args.score is not None else ""))
        if args.learned:
            ledger(root, f"- 배운 것: {args.learned}")
        if args.next:
            ledger(root, f"- 다음: {args.next}")
        ledger(root, "")
        # 기록 전에 게이트를 먼저 통과한 경우: 트리가 그대로면 이 기록으로 완료 조건이 채워진다
        g = st.get("last_gate") or {}
        if st["status"] == "active" and g.get("passed") and integrity_ok(st) \
                and g.get("fingerprint") and g["fingerprint"] == tree_fingerprint(root):
            finish_by_gate(root, st)
        save(root, st)
    print(json.dumps(status_dict(st), ensure_ascii=False, indent=2))
    if args.result == "blocked":
        print("막혔으면 persist.py block --reason \"...\" 으로 멈춤을 표시하라.")
    return 0


def cmd_gate(args):
    root = root_of(args)
    if not require_state(root).get("gate_command"):
        print("게이트 명령이 없다. init 때 --gate 를 지정하라.", file=sys.stderr)
        return 2
    result, st = run_gate(root, timeout=args.timeout, allow_cache=args.cached)
    print(result["output_tail"])
    print(f"\n게이트 {'통과' if result['passed'] else '실패'} (exit {result['exit_code']})")
    if result["passed"] and st["status"] != "done":
        print(f"아직 완료가 아니다. 상태 {st['status']}: "
              + (st.get("status_reason") or "시도를 persist.py log 로 기록해야 완료로 친다."))
    return 0 if result["passed"] else 1


def cmd_decide(args):
    root = root_of(args)
    try:
        st = load(root)
        if st is not None:
            with locked(root):
                st = settle(root, load(root))
        d = decide(st)
    except StateError as e:
        d = {"decision": "stop", "reason": str(e)}
    print(json.dumps(d, ensure_ascii=False) if args.json else f"{d['decision']}: {d['reason']}")
    return 0


def cmd_stop_check(args):
    """멈춤 훅의 본체. {"block": bool, "reason": str} 하나를 낸다."""
    root = root_of(args)

    def answer(block, reason=""):
        print(json.dumps({"block": block, "reason": reason}, ensure_ascii=False))
        return 0

    require_state(root)
    with locked(root):
        st = settle(root, require_state(root))
        if st["status"] == "active" and args.session_id and not st.get("session_id"):
            st["session_id"] = args.session_id
            save(root, st)
    if st.get("session_id") and args.session_id and st["session_id"] != args.session_id:
        return answer(False, "다른 세션의 지속 모드다")
    if st["status"] == "active" and st.get("gate_on_stop") and st.get("gate_command") and integrity_ok(st):
        _, st = run_gate(root, allow_cache=True)
    d = decide(st)
    if d["decision"] != "continue":
        if d["decision"] == "stop" and st.get("handoff_iteration") != st["iteration"]:
            write_handoff(root)
        return answer(False, d["reason"])
    with locked(root):
        st = require_state(root)
        if st.get("hook_last_iteration") == st["iteration"]:
            st["hook_blocks_without_log"] = st.get("hook_blocks_without_log", 0) + 1
        else:
            st["hook_last_iteration"], st["hook_blocks_without_log"] = st["iteration"], 1
        n = st["hook_blocks_without_log"]
        if n == MAX_UNLOGGED_BLOCKS + 1:
            ledger(root, f"- 기록 없이 {MAX_UNLOGGED_BLOCKS}번 멈추려 해서 훅이 멈춤을 허용했다 ({iso(now())})")
        save(root, st)
    if n > MAX_UNLOGGED_BLOCKS:
        return answer(False, "기록 없는 멈춤 시도가 반복돼 풀어 준다")
    me = f'python3 "{Path(__file__).resolve()}"'
    reason = f"[지속 모드] {d['reason']}"
    if d.get("phase") != "wrap-up":
        reason += (f" 이미 간 길은 {ledger_path(root)} 에서 확인하라."
                   " 사람만 풀 수 있는 문제면 block 으로 이유를 남기고 멈춰라.")
        g = st.get("last_gate") or {}
        if g and not g.get("passed"):
            reason += "\n\n마지막 게이트 실패 출력(끝부분):\n" + g.get("output_tail", "")[-1500:]
    return answer(True, f"{reason}\n\npersist.py 실행: {me} <명령>")


def cmd_quota(args):
    """현재 한도 사용률을 기록한다."""
    root = root_of(args)
    if not require_state(root).get("quota"):
        print("한도 예산이 설정돼 있지 않다. init 때 --quota-cap-percent 를 지정하라.", file=sys.stderr)
        return 2
    with locked(root):
        st = require_state(root)
        used, resets_at = args.used_percent, None
        if args.from_live:
            window = st["quota"].get("window", "five_hour")
            used, resets_at, _ = read_live_quota(root, window)
            if used is None:
                print(f"라이브 한도 값이 없다 (.persist/quota-live.json 의 {window}). 상태줄 설정을 확인하라.",
                      file=sys.stderr)
                return 2
        set_quota_used(root, st, used, resets_at, "상태줄" if args.from_live else "수동")
        ledger(root, f"- 한도 확인: {st['quota']['window']} {used}% / 상한 {st['quota']['cap_percent']}% ({iso(now())})")
        save(root, st)
    print(json.dumps(status_dict(st), ensure_ascii=False, indent=2))
    return 0


def cmd_wait(args):
    """외부 작업을 기다릴 때의 Resting. 바쁜 폴링 대신 잔다. 마감을 넘겨 자지 않는다."""
    root = root_of(args)
    seconds = min(max(args.seconds, 1), 3600)
    st = load(root)
    if st and st["status"] == "active":
        seconds = max(1, min(seconds, int((parse_iso(st["deadline"]) - now()).total_seconds())))
    print(f"{fmt_dur(seconds)} 쉰다. 이유: {args.reason or '(없음)'}", flush=True)
    time.sleep(seconds)
    if st:
        print(json.dumps(status_dict(require_state(root)), ensure_ascii=False, indent=2))
    return 0


def set_status(root, status, reason, **extra):
    require_state(root)
    with locked(root):
        st = settle(root, require_state(root))
        st["status"], st["status_reason"] = status, reason or ""
        st.update(extra)
        save(root, st)
        ledger(root, f"\n- 상태 변경: {status} — {reason or ''} ({iso(now())})\n")
    print(json.dumps(status_dict(st), ensure_ascii=False, indent=2))
    return 0


def cmd_finish(args):
    st = require_state(root_of(args))
    if st.get("gate_command") and not st.get("gate_passed") and not args.force:
        print("게이트가 통과하지 않았다. 그래도 완료로 표시하려면 사람이 --force 를 붙여라.", file=sys.stderr)
        return 1
    return set_status(root_of(args), "done", args.summary, done_by="human")


def cmd_block(args):
    return set_status(root_of(args), "blocked", args.reason)


def cmd_pause(args):
    return set_status(root_of(args), "paused", args.reason)


def cmd_resume(args):
    root = root_of(args)
    require_state(root)
    with locked(root):
        st = require_state(root)
        if st.get("version") != VERSION or not integrity_ok(st):
            print(decide(st)["reason"], file=sys.stderr)
            return 1
        base = max(parse_iso(st["deadline"]), now()) if args.extend_hours else parse_iso(st["deadline"])
        deadline = base + timedelta(hours=args.extend_hours)
        max_iter = args.max_iterations or st["max_iterations"]
        if deadline <= now():
            print("마감이 지났다. --extend-hours 로 시간을 더 줘라.", file=sys.stderr)
            return 1
        if max_iter <= st["iteration"]:
            print(f"시도 상한({max_iter})을 다 썼다. --max-iterations 로 늘려라.", file=sys.stderr)
            return 1
        st.update(status="active", status_reason="", deadline=iso(deadline), max_iterations=max_iter,
                  gate_passed=False, last_gate=None, last_attempt_at=iso(now()), stalls=0,
                  guard_released=False, hook_blocks_without_log=0, handoff_iteration=None)
        st["integrity"] = integrity_hash(st)
        save(root, st)
        ledger(root, f"\n- 재개 {iso(now())}, 마감 {st['deadline']}, 시도 상한 {max_iter}\n")
    print(json.dumps(status_dict(st), ensure_ascii=False, indent=2))
    return 0


def cmd_release(args):
    """사람이 가드를 푼다. 진행 중이면 먼저 멈춘 것으로 표시한다."""
    root = root_of(args)
    require_state(root)
    with locked(root):
        st = settle(root, require_state(root))
        if st["status"] == "active":
            st["status"], st["status_reason"] = "paused", "사람이 가드를 해제했다"
        st["guard_released"] = True
        save(root, st)
        ledger(root, f"\n- 가드 해제 (상태 {st['status']}) {iso(now())}\n")
    print(f"가드를 해제했다. 상태: {st['status']}")
    return 0


def env_session():
    """지금 이 명령을 실행한 에이전트 대화의 ID. 사람이 터미널에서 실행했으면 None."""
    return os.environ.get("ANTIGRAVITY_ROOT_CONVERSATION_ID") or os.environ.get("ANTIGRAVITY_CONVERSATION_ID") \
        or os.environ.get("CLAUDE_CODE_SESSION_ID") or None


def bind_session(root, session_id):
    with locked(root):
        st = require_state(root)
        st["session_id"] = session_id
        st["hook_blocks_without_log"] = 0
        save(root, st)
        ledger(root, f"- 세션 연결: {session_id or '(다음에 멈추는 세션)'} ({iso(now())})")


def cmd_attach(args):
    """다른 세션이 하던 지속 모드를 이 세션이 이어받는다."""
    root = root_of(args)
    require_state(root)
    sid = args.session_id or env_session()
    bind_session(root, sid)
    print(f"이 세션에 연결했다: {sid or '(다음에 멈추는 세션)'}")
    return 0


def write_handoff(root):
    with locked(root):
        st = settle(root, require_state(root))
        s = status_dict(st)
        lines = [
            "# 인수인계", "",
            f"- 작업: {st['task']}",
            f"- 완료 조건: {st.get('done_when') or '(미지정)'}",
            f"- 상태: {st['status']} / 판정 {s['decision']} — {s['decision_reason']}",
            f"- 마감: {st['deadline']} ({s['remaining']}, 국면 {s['phase']})",
            f"- 시도: {st['iteration']}/{st['max_iterations']}회, 정체 {st.get('stalls', 0)}회",
            f"- 게이트: `{st.get('gate_command') or '(없음)'}` → {'통과' if st.get('gate_passed') else '미통과'}",
            f"- 시작 커밋: {st.get('base_commit') or '(없음)'}",
        ]
        if st.get("tests_changed"):
            lines.append(f"- **확인 필요**: 기존 테스트가 바뀌었다 — {', '.join(st['tests_changed'][:20])}")
        lines += ["", "## 최근 시도", ""]
        for a in st.get("attempts", [])[-10:]:
            lines.append(f"- #{a['n']} [{a['result']}] {a['attempt']}"
                         + (f" / 배운 것: {a['learned']}" if a.get("learned") else "")
                         + (f" / 다음: {a['next']}" if a.get("next") else ""))
        if st.get("last_gate") and not st["last_gate"]["passed"]:
            lines += ["", "## 마지막 게이트 실패 출력 (끝부분)", "", "```",
                      st["last_gate"]["output_tail"][-2000:], "```"]
        lines += ["", "## 이어서 할 일", "",
                  "1. `persist.py status` 로 남은 시간과 국면을 확인하라.",
                  "2. `.persist/ledger.md` 에서 이미 시도한 길을 확인하고 반복하지 마라.",
                  "3. 게이트를 돌려 현재 상태를 직접 확인하라. 이 메모를 믿지 마라.",
                  "4. 가드를 풀려면 사람이 `persist.py release` 를 실행하라.", ""]
        out = Path(root) / STATE_DIR / "HANDOFF.md"
        atomic_write(out, "\n".join(lines))
        st["handoff_iteration"] = st["iteration"]
        save(root, st)
    return out, lines


def cmd_handoff(args):
    root = root_of(args)
    require_state(root)
    out, lines = write_handoff(root)
    print(str(out))
    print("\n".join(lines))
    return 0


def cmd_extend(args):
    """마감을 연장한다. 워치독이 잠자기 구간만큼 되돌려 줄 때 쓴다."""
    root = root_of(args)
    require_state(root)
    with locked(root):
        st = require_state(root)
        if not integrity_ok(st):
            print(decide(st)["reason"], file=sys.stderr)
            return 1
        st["deadline"] = iso(parse_iso(st["deadline"]) + timedelta(seconds=args.seconds))
        if st["status"] == "expired" and parse_iso(st["deadline"]) > now():
            st["status"], st["status_reason"] = "active", ""
        st["integrity"] = integrity_hash(st)
        save(root, st)
        ledger(root, f"- 마감 {args.seconds}초 연장 → {st['deadline']} ({args.reason or ''})")
    print(json.dumps(status_dict(st), ensure_ascii=False, indent=2))
    return 0


def make_checkpoint(root, message):
    """(번호, 패치 경로). 패치는 시작 커밋 기준이라 중간에 커밋해도 비지 않는다."""
    st = require_state(root)
    tree = snapshot_tree(root)
    base = st.get("base_commit") or head_commit(root)
    patch = tree_diff(root, base, tree, "--binary", "--full-index", paths=secret_excludes(root, base, tree))
    with locked(root):
        d = Path(root) / STATE_DIR / "checkpoints"
        d.mkdir(parents=True, exist_ok=True)
        n = max((int(p.stem) for p in d.glob("*.json") if p.stem.isdigit()), default=0) + 1
        path = d / f"{n:03d}.patch"
        path.write_bytes(patch)
        atomic_write(d / f"{n:03d}.json", json.dumps({
            "n": n, "at": iso(now()), "message": message, "tree": tree, "base_commit": base,
            "head": head_commit(root), "iteration": st["iteration"],
            "gate_passed": st.get("gate_passed")}, ensure_ascii=False, indent=2))
        ledger(root, f"- 체크포인트 {n:03d}: {message} ({iso(now())})")
    return n, path


def cmd_checkpoint(args):
    """현재 작업 트리를 저장한다. 스테이징 상태는 건드리지 않는다."""
    root = root_of(args)
    try:
        n, path = make_checkpoint(root, args.message)
    except (RuntimeError, OSError) as e:
        print(f"체크포인트를 만들 수 없다: {e}", file=sys.stderr)
        return 2
    print(str(path))
    print(f"되돌리기: persist.py restore --checkpoint {n}")
    return 0


def cmd_restore(args):
    """작업 트리를 체크포인트 시점으로 되돌린다. 되돌리기 직전 상태도 먼저 저장한다.

    커밋 기록·스테이징·무시된 파일·비밀 파일은 건드리지 않는다.
    """
    root = root_of(args)
    require_state(root)
    meta_file = Path(root) / STATE_DIR / "checkpoints" / f"{args.checkpoint:03d}.json"
    if not meta_file.exists():
        print(f"체크포인트 {args.checkpoint:03d} 이 없다.", file=sys.stderr)
        return 2
    target = json.loads(meta_file.read_text(encoding="utf-8"))["tree"]
    try:
        saved, _ = make_checkpoint(root, f"복원 직전 자동 저장 (→ {args.checkpoint:03d})")
        current = snapshot_tree(root)
        changes = [c for c in changed_files(root, current, target) if not is_secret_name(c[1])]
        top = Path(git_out(root, "rev-parse", "--show-toplevel"))
        env = object_env(root)
        with tempfile.TemporaryDirectory(dir=str(Path(root) / STATE_DIR)) as td:
            env["GIT_INDEX_FILE"] = str(Path(td) / "index")
            write = [p for s, p in changes if s != "D"]
            r = git(top, "read-tree", target, env=env)
            for s, p in changes:
                if s == "D":
                    with contextlib.suppress(FileNotFoundError):
                        (top / p).unlink()
                    for parent in (top / p).parents:
                        if parent == top or any(parent.iterdir()):
                            break
                        parent.rmdir()
            if r.returncode == 0 and write:
                r = git(top, "checkout-index", "-f", "-z", "--stdin", env=env,
                        input=b"\0".join(os.fsencode(p) for p in write) + b"\0")
            if r.returncode != 0:
                raise RuntimeError(r.stderr.decode(errors="replace").strip())
    except (RuntimeError, OSError) as e:
        print(f"복원 실패: {e}", file=sys.stderr)
        return 2
    ledger(root, f"- 체크포인트 {args.checkpoint:03d} 로 복원, 파일 {len(changes)}개 (직전 상태는 {saved:03d})")
    print(f"체크포인트 {args.checkpoint:03d} 로 되돌렸다. 바뀐 파일 {len(changes)}개. "
          f"취소하려면 restore --checkpoint {saved}")
    return 0


def cmd_notify(args):
    """종료·막힘 알림. macOS면 알림 센터로, 아니면 출력만."""
    title = args.title or "지속 모드"
    if sys.platform == "darwin":
        script = ("on run argv\n"
                  "display notification (item 1 of argv) with title (item 2 of argv)\n"
                  "end run")
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            subprocess.run(["osascript", "-e", script, args.message, title],
                           capture_output=True, timeout=30)
    print(f"[{title}] {args.message}")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="지속 모드 시계·장부·판정", allow_abbrev=False)
    ap.add_argument("--root", help="프로젝트 루트 (기본: 상태가 있는 가장 가까운 상위 폴더 또는 $PERSIST_ROOT)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(name, fn, help):
        p = sub.add_parser(name, help=help, allow_abbrev=False)
        p.set_defaults(fn=fn)
        return p

    p = add("init", cmd_init, "지속 모드 시작 (게이트를 한 번 돌려 실패하는지 확인한다)")
    p.add_argument("--task", required=True)
    p.add_argument("--done-when", default="")
    p.add_argument("--gate", default="", help='검증 명령. 예: "npm test"')
    p.add_argument("--gate-timeout", type=positive(int), default=GATE_TIMEOUT)
    p.add_argument("--allow-green", action="store_true", help="이미 통과하는 게이트를 허용 (시도 기록이 있어야 완료)")
    p.add_argument("--skip-baseline", action="store_true", help="시작 전 게이트 확인을 건너뛴다")
    p.add_argument("--lock-tests", action="store_true", help="기존 테스트가 바뀌면 완료 대신 사람 확인으로 넘긴다")
    p.add_argument("--hours", type=positive(float), default=4)
    p.add_argument("--deadline", default="", help="ISO 시각. 시간대가 없으면 현지 시각")
    p.add_argument("--max-iterations", type=positive(int), default=30)
    p.add_argument("--stall-limit", type=positive(int), default=3)
    p.add_argument("--lower-is-better", action="store_true", help="점수가 낮을수록 좋다")
    p.add_argument("--quota-cap-percent", type=percent, default=None, help="한도를 이 퍼센트까지만 쓴다. 예: 60")
    p.add_argument("--quota-start-percent", type=percent, default=0, help="시작 시점의 한도 사용률")
    p.add_argument("--quota-window", default="five_hour", choices=["five_hour", "seven_day"])
    p.add_argument("--no-gate-on-stop", action="store_true", help="훅이 멈출 때 게이트를 돌리지 않는다")
    p.add_argument("--force", action="store_true")

    p = add("status", cmd_status, "남은 시간·국면·판정")
    p.add_argument("--json", action="store_true")

    p = add("log", cmd_log, "시도 기록")
    p.add_argument("--attempt", required=True)
    p.add_argument("--result", choices=["progress", "pass", "fail", "no-progress", "blocked"], required=True)
    p.add_argument("--learned", default="")
    p.add_argument("--next", default="")
    p.add_argument("--score", type=float, default=None, help="숫자 지표가 있으면. 정체 판정에 쓴다")
    p.add_argument("--lower-is-better", action="store_true")
    p.add_argument("--quota-used-percent", type=percent, default=None)

    p = add("gate", cmd_gate, "검증 게이트 실행 (항상 새로 돌린다)")
    p.add_argument("--timeout", type=positive(int), default=None)
    p.add_argument("--cached", action="store_true", help="트리가 그대로면 최근 실패 결과를 다시 쓴다")
    p.add_argument("--force", action="store_true", help=argparse.SUPPRESS)

    p = add("decide", cmd_decide, "계속/완료/중단 판정")
    p.add_argument("--json", action="store_true")

    p = add("stop-check", cmd_stop_check, "멈춤 훅용 판정")
    p.add_argument("--session-id", default="")

    p = add("quota", cmd_quota, "한도 사용률 기록")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--used-percent", type=percent, default=None)
    g.add_argument("--from-live", action="store_true", help=".persist/quota-live.json (상태줄이 남긴 값)에서 읽는다")

    p = add("wait", cmd_wait, "외부 작업 대기 (Resting)")
    p.add_argument("--seconds", type=int, required=True)
    p.add_argument("--reason", default="")

    p = add("finish", cmd_finish, "[사람] 완료 표시")
    p.add_argument("--summary", required=True)
    p.add_argument("--force", action="store_true", help="게이트 미통과여도 완료로 표시")

    p = add("block", cmd_block, "막힘 표시 — 훅이 멈춤을 허용한다 (가드는 유지)")
    p.add_argument("--reason", required=True)

    p = add("pause", cmd_pause, "[사람] 일시정지")
    p.add_argument("--reason", default="")

    p = add("resume", cmd_resume, "[사람] 재개")
    p.add_argument("--extend-hours", type=float, default=0)
    p.add_argument("--max-iterations", type=positive(int), default=None)

    add("release", cmd_release, "[사람] 가드 해제")

    p = add("attach", cmd_attach, "이 세션이 지속 모드를 이어받는다")
    p.add_argument("--session-id", default="")

    p = add("extend", cmd_extend, "[사람·워치독] 마감 연장")
    p.add_argument("--seconds", type=positive(int), required=True)
    p.add_argument("--reason", default="")

    p = add("checkpoint", cmd_checkpoint, "작업 트리 저장")
    p.add_argument("--message", default="")

    p = add("restore", cmd_restore, "체크포인트로 되돌리기")
    p.add_argument("--checkpoint", type=positive(int), required=True)

    p = add("notify", cmd_notify, "종료·막힘 알림")
    p.add_argument("--message", required=True)
    p.add_argument("--title", default="")

    add("handoff", cmd_handoff, "인수인계 메모 작성")

    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
