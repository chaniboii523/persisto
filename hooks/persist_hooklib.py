"""훅 공용 도구 — 프로젝트 루트 찾기, 상태 읽기, persist.py 호출."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def read_payload():
    try:
        data = json.loads(sys.stdin.read() or "{}")
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


WRITE_NAME = re.compile(r"write|edit|replace|create|delete|remove|move|rename|patch", re.I)
PATH_ARG = re.compile(r"path|file|dir|uri|folder", re.I)


def agy_payload(raw):
    """Antigravity 훅 입력을 Claude 훅과 같은 모양으로 바꾼다.

    하위 에이전트도 같은 가드를 받도록 세션 ID로는 뿌리 대화 ID를 쓴다.
    도구 이름과 인자는 버전마다 달라서 (view_file/read_file, TargetFile/Path) 이름의 뜻으로 가른다.
    """
    call = raw.get("toolCall") if isinstance(raw.get("toolCall"), dict) else {}
    args = call.get("args") if isinstance(call.get("args"), dict) else {}
    name = str(call.get("name") or "")
    out = {"cwd": raw.get("cwd"), "session_id": raw.get("rootConversationId") or raw.get("conversationId"),
           "workspaces": [w for w in raw.get("workspacePaths") or [] if isinstance(w, str)],
           "tool_name": "", "tool_input": {}}
    if args.get("CommandLine") or name == "run_command":
        out.update(tool_name="Bash", tool_input={"command": str(args.get("CommandLine") or "")},
                   bypass_sandbox=bool(args.get("BypassSandbox")))
        if isinstance(args.get("Cwd"), str) and args["Cwd"]:
            out["cwd"] = str(Path(raw.get("cwd") or ".") / args["Cwd"])
    elif isinstance(args.get("Input"), str):  # 실행 중인 셸에 글자를 넣는 것도 명령이다
        out.update(tool_name="Bash", tool_input={"command": args["Input"]})
    else:
        paths = [re.sub(r"^file://", "", i)
                 for k, v in args.items() if PATH_ARG.search(k)
                 for i in (v if isinstance(v, list) else [v]) if isinstance(i, str)]
        out.update(tool_name="Write" if WRITE_NAME.search(name) else "Read", tool_input={"paths": paths})
    return out


def payload_cwd(payload):
    return Path(payload.get("cwd") or os.getcwd()).resolve()


def candidate_roots(payload):
    """상태 파일이 있는 폴더들. 가까운 것부터: cwd의 상위 폴더, 그다음 세션이 시작된 폴더의 상위.

    에이전트가 하위 폴더로 cd 해도 훅이 꺼지지 않게 한다.
    """
    starts = [payload_cwd(payload)]
    for key in ("CLAUDE_PROJECT_DIR", "GEMINI_PROJECT_DIR"):
        if os.environ.get(key):
            starts.append(Path(os.environ[key]).resolve())
    starts += [Path(w).resolve() for w in payload.get("workspaces") or []]  # Antigravity
    roots = []
    for start in starts:
        for d in (start, *start.parents):
            if d not in roots and (d / ".persist/state.json").exists():
                roots.append(d)
    return roots


def read_state(root):
    """(상태, 읽기 성공 여부)"""
    try:
        st = json.loads((Path(root) / ".persist/state.json").read_text(encoding="utf-8"))
        return (st, True) if isinstance(st, dict) else ({}, False)
    except (OSError, ValueError):
        return {}, False


def find_persist(root=None):
    env = os.environ.get("PERSIST_PY")
    candidates = [Path(env)] if env else []
    candidates += [
        HERE.parent / "skills/persisto/scripts/persist.py",     # .claude/hooks → .claude/skills
        HERE.parent / "scripts/persist.py",                     # 스킬 폴더 안에서 실행
    ]
    if root:
        candidates += [Path(root) / d / "skills/persisto/scripts/persist.py" for d in (".claude", ".gemini", ".agents")]
    return next((c for c in candidates if c.exists()), None)


def call_persist(root, *args, timeout=60):
    persist = find_persist(root)
    if persist is None:
        return None
    try:
        return subprocess.run([sys.executable, str(persist), "--root", str(root), *args],
                              capture_output=True, text=True, errors="replace", timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None


def stop_verdict(payload):
    """(막을지, 이유). 도구가 없거나 고장 나면 막지 않는다. 세션을 인질로 잡지 않는다."""
    roots = candidate_roots(payload)
    if not roots:
        return False, ""
    st, ok = read_state(roots[0])
    if not ok or st.get("status") != "active":
        return False, ""
    proc = call_persist(roots[0], "stop-check", "--session-id", str(payload.get("session_id") or ""),
                        timeout=1750)
    try:
        out = json.loads(proc.stdout) if proc else {}
    except ValueError:
        out = {}
    return bool(out.get("block")), out.get("reason", "")


def claim_unbound(payload):
    """사람이 터미널에서 시작했거나 워치독이 띄운 지속 모드를 처음 일하는 대화에 묶는다.

    묶지 않으면 같은 프로젝트의 모든 대화에 가드가 걸린다.
    """
    roots, sid = candidate_roots(payload), payload.get("session_id")
    if roots and sid:
        st, ok = read_state(roots[0])
        if ok and st.get("status") == "active" and not st.get("session_id"):
            call_persist(roots[0], "attach", "--session-id", str(sid))


def session_context(payload):
    """새 세션·압축 뒤에 넣어 줄 문장. 진행 중인 지속 모드가 없으면 빈 문자열."""
    roots = candidate_roots(payload)
    if not roots:
        return ""
    proc = call_persist(roots[0], "status")
    st, ok = read_state(roots[0])  # status 가 만료를 반영한 뒤에 읽는다
    if not ok or proc is None or proc.returncode != 0 or st.get("status") != "active":
        return ""
    cmd = f'python3 "{find_persist(roots[0])}"'
    sid = payload.get("session_id")
    if st.get("session_id") and sid and sid != st["session_id"]:
        return (f"[지속 모드 안내] 이 프로젝트에서 다른 세션의 지속 모드가 진행 중이다 (작업: {st.get('task')}). "
                f"이 세션과는 무관하다. 사용자가 이어받으라고 할 때만 `{cmd} attach` 를 실행하라.")
    return ("[지속 모드 진행 중]\n" + proc.stdout.strip() + "\n"
            f"persist.py 실행: {cmd} <명령>\n"
            "규칙: 매 시도 전 status 확인, 시도마다 log 기록, "
            "완료는 게이트 통과 후에만, 게이트·상한·한도 상한 변경 금지, "
            f"이미 간 길은 {roots[0]}/.persist/ledger.md 확인, 막히면 block 후 멈춤.")
