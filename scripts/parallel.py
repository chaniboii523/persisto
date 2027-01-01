#!/usr/bin/env python3
"""parallel.py — 병렬 시도.

워크트리 여러 개에서 서로 다른 접근을 동시에 돌리고, 게이트와 점수로 순위를 매긴다.
한도를 그만큼 빨리 태우므로 한도 예산과 함께 설계해야 한다.

사용:
  python3 parallel.py --project . --agent claude --count 3 --setup-command "npm ci"
  python3 parallel.py --project . --command "내 명령 {prompt}" --count 2

동작:
  - 지금 작업 트리(커밋 안 한 변경과 새 파일 포함)를 출발점으로 워크트리를 만든다.
    무시된 파일(node_modules 등)과 비밀 파일은 따라가지 않는다. --setup-command 나 --link 로 준비한다.
  - 각 워크트리에 가드 훅과 새 상태 파일을 넣어 같은 규칙을 적용한다.
  - 끝나면 게이트를 돌리고, 시도마다 패치(커밋한 것까지 포함)를 남긴다.
  - 순위는 .persist/parallel/<실행 id>/REPORT.md, 1위 패치는 winner.patch.
  - 병합은 하지 않는다. 적용은 사람이나 메인 에이전트가 판단한다.
"""
import argparse
import contextlib
import json
import os
import shutil
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import persist  # noqa: E402
from agents import AGENTS, PERSIST, build_command, fill_prompt, new_session_id  # noqa: E402

DEFAULT_ANGLES = [
    "가장 단순하고 직접적인 방법으로 접근하라. 최소 변경을 노려라.",
    "기존 구조를 의심하라. 다른 설계로 우회하는 길을 찾아라.",
    "문제를 더 작은 조각으로 쪼개고, 조각마다 검증하면서 접근하라.",
    "과거 시도와 정반대 가정을 세우고 접근하라.",
]
TOOLING = ["skills/persisto", "hooks", "settings.json", "settings.local.json", "hooks.json"]
_live, _live_lock = set(), threading.Lock()


def must(r, what):
    if r.returncode != 0:
        raise RuntimeError(f"{what}: {r.stderr.decode(errors='replace').strip()}")
    return r.stdout.decode("utf-8", "surrogateescape").strip()


def base_snapshot(root):
    """지금 작업 트리를 담은 커밋. 어떤 브랜치에도 붙이지 않는다."""
    tree = persist.snapshot_tree(root, private=False)
    env = dict(os.environ, GIT_AUTHOR_NAME="persist", GIT_AUTHOR_EMAIL="persist@localhost",
               GIT_COMMITTER_NAME="persist", GIT_COMMITTER_EMAIL="persist@localhost")
    return must(persist.git(root, "commit-tree", tree, "-p", "HEAD", "-m", "persist: 병렬 시도 출발점",
                            env=env), "출발점 커밋 실패")


def prepare_worktree(root, run_id, idx, base, st, args):
    """이름에 실행 id가 들어가 이전 실행의 브랜치·워크트리를 덮어쓰지 않는다."""
    wt = root / ".persist/worktrees" / run_id / f"attempt-{idx}"
    branch = f"persist/{run_id}/attempt-{idx}"
    must(persist.git(root, "worktree", "add", "-q", "-b", branch, str(wt), base), "워크트리 생성 실패")
    for home in (".claude", ".gemini", ".agents"):
        for item in TOOLING:
            src, dst = root / home / item, wt / home / item
            if src.is_dir():
                shutil.copytree(src, dst, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
            elif src.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
    for item in args.link:
        src, dst = root / item, wt / item
        if src.exists() and not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.symlink_to(src.resolve())
    persist.ensure_dir(wt)
    if (root / ".persist/guard.json").exists():
        shutil.copy2(root / ".persist/guard.json", wt / ".persist/guard.json")
    tests = persist.test_file_hashes(wt)
    persist.atomic_write(wt / ".persist/baseline.json", json.dumps(tests, ensure_ascii=False, indent=1))
    start = persist.now()
    limit = start + timedelta(seconds=args.timeout_seconds)
    child = dict(st, started_at=persist.iso(start),
                 deadline=persist.iso(min(limit, persist.parse_iso(st["deadline"]))),
                 base_commit=base, baseline_digest=persist.digest_of(tests), status="active", status_reason="",
                 iteration=0, stalls=0, attempts=[], best_score=None, gate_passed=False, last_gate=None,
                 last_attempt_at=persist.iso(start), session_id=None, guard_released=False,
                 handoff_iteration=None, hook_last_iteration=None, hook_blocks_without_log=0, tests_changed=[])
    child["integrity"] = persist.integrity_hash(child)
    persist.save(wt, child)
    persist.ledger(wt, f"# 병렬 시도 {idx} ({run_id})\n\n- 작업: {st['task']}\n")
    return wt, branch


def run_tracked(cmd, cwd, timeout, shell):
    """시간이 다 되거나 중단되면 손자 프로세스까지 끝낸다."""
    import subprocess
    import tempfile
    with tempfile.TemporaryFile() as out:
        proc = subprocess.Popen(cmd, shell=shell, cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=out,
                                stderr=subprocess.STDOUT, start_new_session=True)
        with _live_lock:
            _live.add(proc)
        try:
            proc.wait(timeout=timeout)
            code = proc.returncode
        except subprocess.TimeoutExpired:
            code = None
        finally:
            persist.kill_group(proc)
            with _live_lock:
                _live.discard(proc)
        out.seek(0)
        return code, out.read().decode("utf-8", errors="replace")


def run_attempt(args, root, run_id, idx, angle, st, base, wt):
    out_dir = root / ".persist/parallel" / run_id
    result = {"idx": idx, "angle": angle, "worktree": str(wt), "branch": f"persist/{run_id}/attempt-{idx}",
              "exit_code": None, "elapsed_seconds": 0, "gate_passed": False, "score": None,
              "changed_files": [], "tests_changed": [], "patch": None, "error": ""}
    log = ""
    try:
        if args.setup_command:
            code, log = run_tracked(args.setup_command, wt, args.gate_timeout, True)
            if code != 0:
                raise RuntimeError(f"준비 명령 실패 (exit {code})")
        prompt = (
            f"[병렬 시도 {idx}] 목표: {st.get('task','')}\n완료 조건: {st.get('done_when','')}\n"
            f"게이트: {st.get('gate_command','')} 가 통과해야 완료다.\n접근 각도: {angle}\n"
            f"작업 폴더는 {wt} 이다. 이 폴더 밖의 파일은 고치지 마라.\n"
            f"persisto 스킬 규칙을 따르라. 상태 도구: python3 \"{PERSIST}\" --root \"{wt}\" <명령>\n"
            "init 은 이미 됐다. 시도마다 log 로 기록하고, gate 를 직접 돌려 확인하라. "
            "금지 명령 가드를 우회하지 마라.")
        if args.command:
            cmd, shell = fill_prompt(args.command, prompt), True
        else:
            sid = new_session_id() if args.agent == "claude" else None
            persist.bind_session(wt, sid)
            cmd, shell = build_command(args.agent, prompt, sid, skill=True), False
        started = time.monotonic()
        code, output = run_tracked(cmd, wt, args.timeout_seconds, shell)
        log += output + ("\n[시간 초과]" if code is None else "")
        result.update(exit_code=code, elapsed_seconds=int(time.monotonic() - started))
        code, gate_out, _ = persist.execute(st["gate_command"], wt, args.gate_timeout)
        result["gate_passed"] = code == 0
        log += f"\n\n[게이트 exit {code}]\n{gate_out[-4000:]}"
        if args.score_command:
            _, text, _ = persist.execute(args.score_command, wt, args.gate_timeout)
            with contextlib.suppress(ValueError, IndexError):
                result["score"] = float(text.strip().splitlines()[-1])
        result["tests_changed"] = persist.changed_tests(wt, persist.load(wt))
        # 커밋했든 안 했든 출발점과의 차이 전체를 패치로 남긴다
        tree = persist.snapshot_tree(wt, private=False)
        paths = [*persist.secret_excludes(wt, base, tree, private=False), ":(exclude,top).claude", ":(exclude,top).gemini",
                 ":(exclude,top).agents/skills/persisto", ":(exclude,top).agents/hooks.json", ":(exclude,top).persist",
                 *(f":(exclude,top){p}" for p in args.link)]
        names = persist.tree_diff(wt, base, tree, "--name-only", "--no-renames", "-z", paths=paths, private=False)
        result["changed_files"] = [os.fsdecode(n) for n in names.split(b"\0") if n]
        patch = out_dir / f"attempt-{idx}.patch"
        patch.write_bytes(persist.tree_diff(wt, base, tree, "--binary", "--full-index", paths=paths, private=False))
        result["patch"] = str(patch)
    except Exception as e:  # 하나가 실패해도 나머지 결과는 살린다
        result["error"] = f"{type(e).__name__}: {e}"
    (out_dir / f"attempt-{idx}.log").write_text(log[-50000:], encoding="utf-8")
    return result


def rank(results, lower_is_better):
    def key(r):
        score = r["score"]
        if score is None:
            score_key = float("inf")
        else:
            score_key = score if lower_is_better else -score
        return (0 if r["gate_passed"] else 1, 0 if r["changed_files"] else 1,
                1 if r["tests_changed"] else 0, score_key, len(r["changed_files"]))
    return sorted(results, key=key)


def report(ranked, run_id):
    lines = ["# 병렬 시도 결과", "", f"실행: {run_id}", ""]
    for pos, r in enumerate(ranked, 1):
        lines.append(f"## {pos}위 — 시도 {r['idx']} (게이트 {'통과' if r['gate_passed'] else '실패'}"
                     + (f", 점수 {r['score']}" if r["score"] is not None else "")
                     + f", {r['elapsed_seconds']}초)")
        lines += [f"- 각도: {r['angle']}", f"- 워크트리: {r['worktree']}", f"- 패치: {r['patch'] or '(없음)'}",
                  f"- 변경 파일 {len(r['changed_files'])}개: {', '.join(r['changed_files'][:20])}"]
        if r["tests_changed"]:
            lines.append(f"- 주의: 기존 테스트가 바뀌었다 — {', '.join(r['tests_changed'][:10])}")
        if r["error"]:
            lines.append(f"- 오류: {r['error']}")
        lines.append("")
    lines.append(f"병합은 하지 않았다. 적용하려면 프로젝트 루트에서: git apply .persist/parallel/{run_id}/winner.patch")
    return lines


def main():
    ap = argparse.ArgumentParser(description="병렬 시도")
    ap.add_argument("--project", default=".")
    ap.add_argument("--agent", choices=AGENTS, default=None)
    ap.add_argument("--command", default="", help="{prompt} 를 포함하는 실행 명령 (셸)")
    ap.add_argument("--count", type=persist.positive(int), default=3)
    ap.add_argument("--approaches", default="", help="접근 각도를 한 줄씩 적은 파일")
    ap.add_argument("--score-command", default="", help="점수를 숫자로 출력하는 명령")
    ap.add_argument("--lower-is-better", action="store_true")
    ap.add_argument("--setup-command", default="", help='워크트리마다 먼저 돌릴 명령. 예: "npm ci"')
    ap.add_argument("--link", action="append", default=[], metavar="PATH",
                    help="원본을 심볼릭 링크로 공유할 경로. 예: node_modules (여러 번 가능)")
    ap.add_argument("--timeout-seconds", type=int, default=3600)
    ap.add_argument("--gate-timeout", type=int, default=persist.GATE_TIMEOUT)
    ap.add_argument("--cleanup", action="store_true", help="패치를 남긴 워크트리와 브랜치를 지운다")
    args = ap.parse_args()
    if not args.agent and not args.command:
        ap.error("--agent 또는 --command 가 필요하다")

    root = Path(args.project).resolve()
    st = persist.require_state(root)
    d = persist.decide(st)
    if d["decision"] != "continue":
        print(f"판정이 continue가 아니다 ({d['decision']}). 병렬 시도를 시작하지 않는다.", file=sys.stderr)
        return 1
    if not st.get("gate_command"):
        print("게이트가 없어 어느 시도가 성공인지 가릴 수 없다. --gate 를 넣어 init 하라.", file=sys.stderr)
        return 2
    print(f"병렬 시도 {args.count}개를 시작한다. 한도 소모도 약 {args.count}배다.", flush=True)

    angles = list(DEFAULT_ANGLES)
    if args.approaches:
        lines = [ln.strip() for ln in Path(args.approaches).read_text(encoding="utf-8").splitlines()]
        angles = [ln for ln in lines if ln] or angles
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S") + f"-{os.getpid()}"
    out_dir = root / ".persist/parallel" / run_id
    out_dir.mkdir(parents=True)
    try:
        base = base_snapshot(root)
        # git은 워크트리 동시 생성에서 잠금이 부딪힐 수 있어 차례로 만든다
        trees = [prepare_worktree(root, run_id, i + 1, base, st, args)[0] for i in range(args.count)]
    except RuntimeError as e:
        print(str(e), file=sys.stderr)
        return 2

    pool = ThreadPoolExecutor(max_workers=args.count)
    try:
        futures = [pool.submit(run_attempt, args, root, run_id, i + 1, angles[i % len(angles)], st, base, wt)
                   for i, wt in enumerate(trees)]
        results = [f.result() for f in futures]
    except BaseException:
        pool.shutdown(wait=False, cancel_futures=True)
        with _live_lock:
            procs = list(_live)
        for proc in procs:
            persist.kill_group(proc)
        raise
    pool.shutdown()

    ranked = rank(results, args.lower_is_better)
    lines = report(ranked, run_id)
    persist.atomic_write(out_dir / "REPORT.md", "\n".join(lines) + "\n")
    persist.atomic_write(out_dir / "results.json", json.dumps(ranked, ensure_ascii=False, indent=2))
    winner = ranked[0]
    if winner["patch"]:
        shutil.copy2(winner["patch"], out_dir / "winner.patch")
    persist.atomic_write(out_dir.parent / "latest", run_id + "\n")
    persist.ledger(root, f"- 병렬 시도 {run_id}: 1위 시도 {winner['idx']} "
                         f"(게이트 {'통과' if winner['gate_passed'] else '실패'}) — {out_dir}/REPORT.md")
    print("\n".join(lines))
    print(f"\n보고서: {out_dir / 'REPORT.md'}")

    if args.cleanup:
        for r in results:
            if not r["patch"]:
                print(f"시도 {r['idx']} 은 패치를 남기지 못해 워크트리를 그대로 둔다: {r['worktree']}")
                continue
            persist.git(root, "worktree", "remove", "--force", r["worktree"])
            persist.git(root, "branch", "-D", r["branch"])
    return 0 if winner["gate_passed"] and winner["changed_files"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
