#!/usr/bin/env python3
"""persisto 설치기 — Claude Code / Antigravity / Gemini CLI 에 심는다.

사용:
  python3 install.py --project /path/to/repo --claude
  python3 install.py --user --claude              # 전역 설치 (~/.claude 또는 $CLAUDE_CONFIG_DIR). SOUL은 기본 건너뜀
  python3 install.py --user --claude --with-soul  # 전역 설치 + CLAUDE.md 에 SOUL 추가
  python3 install.py --user --claude --no-soul    # 이미 넣은 SOUL 블록 제거
  python3 install.py --user --antigravity         # 전역 설치 (~/.gemini/config). SOUL은 넣지 않는다
  python3 install.py --uninstall --user --claude  # 제거 (기존 설정·훅·사용자 문구는 보존)

하는 일 (전부 멱등 — 다시 돌리면 중복 없이 새 버전으로 갱신된다):
  1. 스킬 복사:  skills/persisto/
  2. 훅 복사:    hooks/
  3. settings.json 에 훅 등록 (기존 설정은 보존하고 병합, 바꾸기 전 .persist-backup 으로 백업)
  4. SOUL 조각을 CLAUDE.md / GEMINI.md 에 추가 (프로젝트 설치 기본, 전역 설치는 --with-soul 일 때만)
  5. .gitignore 에 .persist/ 추가 (프로젝트 설치만)
"""
import argparse
import copy
import json
import os
import re
import shutil
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent
SKILL_NAME = "persisto"
SOUL_BLOCK = re.compile(r"<!-- persisto:soul:start -->.*?<!-- persisto:soul:end -->", re.S)

# (이벤트, 스크립트, 제한 시간(초), matcher)
CLAUDE_HOOKS = [
    ("Stop", "claude-stop-hook.py", 1800, None),
    ("SessionStart", "claude-session-start-hook.py", 60, None),
    ("PreToolUse", "claude-guard-hook.py", 30,
     "Bash|Monitor|PowerShell|Edit|Write|MultiEdit|NotebookEdit|Read|Grep|Glob"),
]
GEMINI_HOOKS = [
    ("AfterAgent", "gemini-after-agent-hook.py", 1800, None),
    ("SessionStart", "gemini-session-start-hook.py", 60, None),
    ("BeforeTool", "gemini-guard-hook.py", 30,
     "run_shell_command|write_file|replace|read_file|read_many_files|glob|grep_search|search_file_content"),
]


AGY_HOOKS = [("PreInvocation", "agy-context-hook.py", 60), ("Stop", "agy-stop-hook.py", 1800),
             ("PreToolUse", "agy-guard-hook.py", 30)]


def write_atomic(path, text):
    tmp = path.with_name(path.name + ".persist-tmp")
    tmp.write_text(text, encoding="utf-8")
    if path.exists():
        shutil.copymode(path, tmp)
    os.replace(tmp, path)


def copy_skill(home, skill_dir_text=None):
    dest = home / "skills" / SKILL_NAME
    for sub, pattern in (("scripts", "*.py"), ("hooks", "*.py"), ("templates", "*")):
        (dest / sub).mkdir(parents=True, exist_ok=True)
        for f in (SRC / sub).glob(pattern):
            if f.is_file():
                shutil.copy2(f, dest / sub / f.name)
    skill = (SRC / "SKILL.md").read_text(encoding="utf-8")
    if skill_dir_text:  # ${CLAUDE_SKILL_DIR} 치환은 Claude Code만 해 준다
        skill = skill.replace("${CLAUDE_SKILL_DIR}", skill_dir_text)
    (dest / "SKILL.md").write_text(skill, encoding="utf-8")
    shutil.copy2(SRC / "SOUL.md", dest / "SOUL.md")
    print(f"  스킬: {dest}")


def copy_hooks(home, prefix):
    dest = home / "hooks"
    dest.mkdir(parents=True, exist_ok=True)
    for f in (SRC / "hooks").glob("*.py"):
        if f.name.startswith(prefix) or f.name in ("guard.py", "persist_hooklib.py"):
            if f.name != "claude-statusline.py":
                shutil.copy2(f, dest / f.name)


def merge_settings(path, hooks):
    """hooks: [(이벤트, 명령, 제한 시간, matcher)]. 이미 등록된 명령은 제한 시간·matcher를 갱신한다."""
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    try:
        data = json.loads(text or "{}")
        if not isinstance(data, dict) or not isinstance(data.get("hooks") or {}, dict):
            raise ValueError
    except ValueError:
        print(f"  ! {path} 를 해석할 수 없다. 건드리지 않는다. 아래 훅을 직접 추가하라:", file=sys.stderr)
        for event, command, timeout, matcher in hooks:
            print(f"    hooks.{event}: command={command} timeout={timeout} matcher={matcher}", file=sys.stderr)
        return False
    table = data["hooks"] = data.get("hooks") or {}
    for event, command, timeout, matcher in hooks:
        entries = table[event] = table.get(event) or []
        wanted = {"type": "command", "command": command, "timeout": timeout}
        for entry in entries:
            mine = [h for h in entry.get("hooks", []) if h.get("command") == command]
            if mine:
                mine[0].update(wanted)
                if matcher and len(entry["hooks"]) == 1:
                    entry["matcher"] = matcher
                break
        else:
            entries.append({**({"matcher": matcher} if matcher else {}), "hooks": [wanted]})
    new = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if new == text:
        print(f"  훅 그대로: {path}")
        return True
    if text:
        backup = path.with_name(path.name + ".persist-backup")
        if not backup.exists():  # 맨 처음 원본을 지킨다
            shutil.copy2(path, backup)
            print(f"  백업: {backup}")
    path.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(path, new)
    print(f"  훅 등록: {path}")
    return True


def put_soul(path):
    soul = SOUL_BLOCK.search((SRC / "SOUL.md").read_text(encoding="utf-8")).group(0)
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    if SOUL_BLOCK.search(text):
        new = SOUL_BLOCK.sub(lambda _: soul, text, count=1)
    else:
        new = text + ("\n" if text else "") + soul + "\n"
    if new != text:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(path, new)
    print(f"  SOUL: {path}")


def strip_soul_text(text):
    while (m := SOUL_BLOCK.search(text)):
        before, after = text[:m.start()], text[m.end():]
        if not before.strip():
            text = after.lstrip("\r\n")
        elif not after.strip():
            text = before.rstrip("\r\n") + "\n"
        else:
            if after.startswith("\r\n"):
                after = after[2:]
            elif after.startswith("\n"):
                after = after[1:]
            if before.endswith("\n\n") and after.startswith("\n"):
                before = before[:-1]
            text = before + after
    return text


def remove_soul(path):
    if not path.exists():
        return
    text = path.read_text(encoding="utf-8")
    new = strip_soul_text(text)
    if new == text:
        return
    if not new.strip():
        path.unlink()
        print(f"  SOUL 제거 (빈 파일 삭제): {path}")
    else:
        write_atomic(path, new)
        print(f"  SOUL 제거: {path}")


def _save_or_remove_config(path, data, orig_data):
    if data == orig_data:
        print(f"  훅 없음: {path}")
        return True
    backup = path.with_name(path.name + ".persist-backup")
    if not data and not backup.exists():
        path.unlink()
        print(f"  설정 제거 (빈 파일): {path}")
        return True
    write_atomic(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    print(f"  훅 제거: {path}")
    if backup.exists():
        try:
            same = json.loads(backup.read_text(encoding="utf-8")) == data
        except (OSError, ValueError):
            same = False
        if same:
            backup.unlink()
        else:
            print(f"  ! 백업과 현재 설정이 달라 백업을 남긴다: {backup}")
    return True


def unmerge_settings(path, script_names):
    if not path.exists():
        return True
    text = path.read_text(encoding="utf-8")
    try:
        data = json.loads(text or "{}")
        if not isinstance(data, dict) or not isinstance(data.get("hooks") or {}, dict):
            raise ValueError
    except ValueError:
        print(f"  ! {path} 를 해석할 수 없다. 아무것도 삭제하지 않았다. 파일을 고친 뒤 다시 실행하라.", file=sys.stderr)
        return False
    sl = data.get("statusLine")
    if isinstance(sl, dict) and "claude-statusline.py" in str(sl.get("command", "")):
        print(f"  ! {path} 에 statusLine(claude-statusline.py)이 설정돼 있다. 직접 확인하라.")
    orig_data = copy.deepcopy(data)
    pat = re.compile(r'(?:^|[/\\"\'])(' + "|".join(re.escape(s) for s in script_names) + r')(?:["\'\s]|$)')
    table = data.get("hooks")
    if isinstance(table, dict):
        for event in list(table):
            entries = table[event]
            if not isinstance(entries, list):
                continue
            kept_entries = []
            for entry in entries:
                if isinstance(entry, dict) and isinstance(entry.get("hooks"), list):
                    kept_hooks = [
                        h for h in entry["hooks"]
                        if not (isinstance(h, dict) and pat.search(str(h.get("command", ""))))
                    ]
                    if kept_hooks:
                        new_entry = dict(entry)
                        new_entry["hooks"] = kept_hooks
                        kept_entries.append(new_entry)
                else:
                    kept_entries.append(entry)
            if kept_entries:
                table[event] = kept_entries
            else:
                del table[event]
        if not table:
            data.pop("hooks", None)
    return _save_or_remove_config(path, data, orig_data)


def remove_skill(home):
    dest = home / "skills" / SKILL_NAME
    if dest.exists():
        shutil.rmtree(dest)
        print(f"  스킬 제거: {dest}")
    prune_empty_dir(home / "skills")


def remove_hooks(home, hooks):
    hooks_dir = home / "hooks"
    if not hooks_dir.exists():
        return
    names = [s for _, s, _, _ in hooks] + ["guard.py", "persist_hooklib.py"]
    stems = {Path(n).stem for n in names}
    for name in names:
        f = hooks_dir / name
        if f.exists() or f.is_symlink():
            f.unlink()
    pycache = hooks_dir / "__pycache__"
    if pycache.is_dir():
        for pyc in pycache.glob("*.pyc"):
            if pyc.name.split(".", 1)[0] in stems:
                pyc.unlink()
        prune_empty_dir(pycache)
    prune_empty_dir(hooks_dir)


def prune_empty_dir(path):
    if path.is_dir() and not any(path.iterdir()):
        path.rmdir()


def ensure_gitignore(project):
    gi = project / ".gitignore"
    text = gi.read_text(encoding="utf-8") if gi.exists() else ""
    if ".persist/" in text.split():
        return
    with gi.open("a", encoding="utf-8") as f:
        f.write(("" if not text or text.endswith("\n") else "\n") + "\n# 지속 모드 상태\n.persist/\n")
    print("  .gitignore: .persist/ 추가")


def remove_gitignore(project):
    if (project / ".persist").exists():
        print("  .gitignore: .persist/ 폴더가 남아 있어 항목을 유지한다")
        return
    gi = project / ".gitignore"
    if not gi.exists():
        return
    text = gi.read_text(encoding="utf-8")
    m = re.search(r"\n?# 지속 모드 상태\n\.persist/\n?", text)
    if not m:
        return
    before, after = text[:m.start()], text[m.end():]
    if before and not before.endswith("\n"):
        before += "\n"
    new = before + after
    if not new.strip():
        gi.unlink()
        print("  .gitignore 제거 (빈 파일 삭제)")
    else:
        write_atomic(gi, new)
        print("  .gitignore: .persist/ 제거")


def install(name, home, soul, hooks, user, project_prefix, skill_text, ms, soul_mode):
    print(f"{name}:")
    copy_skill(home, skill_text)
    copy_hooks(home, "claude-" if name == "Claude Code" else "gemini-")
    commands = []
    for event, script, timeout, matcher in hooks:
        where = f'"{home / "hooks" / script}"' if user else f'"{project_prefix}/hooks/{script}"'
        commands.append((event, f"python3 {where}", timeout * (1000 if ms else 1), matcher))
    ok = merge_settings(home / "settings.json", commands)
    if soul_mode == "add":
        put_soul(soul)
    elif soul_mode == "remove":
        remove_soul(soul)
    else:
        if soul.exists() and SOUL_BLOCK.search(soul.read_text(encoding="utf-8")):
            print(f"  SOUL: 기존 블록 유지 (빼려면 --no-soul): {soul}")
        else:
            print("  SOUL: 건너뜀 (전역 설치 기본값 — 원하면 --with-soul)")
    return ok


def uninstall(name, home, soul, hooks, user):
    print(f"{name} 제거:")
    if not unmerge_settings(home / "settings.json", [s for _, s, _, _ in hooks]):
        return False
    remove_skill(home)
    remove_hooks(home, hooks)
    remove_soul(soul)
    if not user:
        prune_empty_dir(home)
    return True


def install_antigravity(home, user):
    """훅 파일은 스킬 폴더 안의 것을 쓴다. hooks.json 에서는 persisto 항목만 만지고 나머지는 그대로 둔다."""
    print("Antigravity:")
    skill = home / "skills" / SKILL_NAME
    path = home / "hooks.json"
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    try:
        data = json.loads(text or "{}")
        if not isinstance(data, dict):
            raise ValueError
    except ValueError:
        print(f"  ! {path} 를 해석할 수 없다. 아무것도 설치하지 않았다. 파일을 고친 뒤 다시 실행하라.", file=sys.stderr)
        return False
    copy_skill(home, str(skill) if user else f".agents/skills/{SKILL_NAME}")
    entry = {}
    for event, script, timeout in AGY_HOOKS:  # 상대 경로는 hooks.json 이 있는 폴더 기준이다
        where = skill / "hooks" / script if user else f"skills/{SKILL_NAME}/hooks/{script}"
        hook = {"type": "command", "command": f'python3 "{where}"', "timeout": timeout}
        entry[event] = [{"matcher": "*", "hooks": [hook]}] if event == "PreToolUse" else [hook]
    data[SKILL_NAME] = entry
    new = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if data == json.loads(text or "{}"):
        print(f"  훅 그대로: {path}")
        return True
    backup = path.with_name(path.name + ".persist-backup")
    if text and not backup.exists():
        shutil.copy2(path, backup)
        print(f"  백업: {backup}")
    write_atomic(path, new)
    print(f"  훅 등록: {path}")
    return True


def uninstall_antigravity(home, user):
    print("Antigravity 제거:")
    path = home / "hooks.json"
    if path.exists():
        text = path.read_text(encoding="utf-8")
        try:
            data = json.loads(text or "{}")
            if not isinstance(data, dict):
                raise ValueError
        except ValueError:
            print(f"  ! {path} 를 해석할 수 없다. 아무것도 삭제하지 않았다. 파일을 고친 뒤 다시 실행하라.", file=sys.stderr)
            return False
        orig_data = copy.deepcopy(data)
        data.pop(SKILL_NAME, None)
        _save_or_remove_config(path, data, orig_data)
    remove_skill(home)
    if not user:
        prune_empty_dir(home)
    return True


def main():
    ap = argparse.ArgumentParser(description="persisto 설치·제거")
    ap.add_argument("--project", default=".", help="프로젝트 루트")
    ap.add_argument("--user", action="store_true", help="전역 설치·제거")
    ap.add_argument("--uninstall", action="store_true", help="설치한 스킬·훅·설정을 제거한다")
    soul_group = ap.add_mutually_exclusive_group()
    soul_group.add_argument("--with-soul", action="store_true",
                            help="CLAUDE.md / GEMINI.md 에 SOUL 블록을 추가한다 (전역 설치는 기본 건너뜀)")
    soul_group.add_argument("--no-soul", action="store_true",
                            help="SOUL 블록을 넣지 않고, 이미 있으면 제거한다")
    ap.add_argument("--claude", action="store_true")
    ap.add_argument("--gemini", action="store_true")
    ap.add_argument("--both", action="store_true", help="Claude와 Gemini CLI")
    ap.add_argument("--antigravity", action="store_true")
    args = ap.parse_args()
    if not (args.claude or args.gemini or args.both or args.antigravity):
        ap.error("--claude, --antigravity, --gemini, --both 중 하나를 골라라")
    if args.uninstall and (args.with_soul or args.no_soul):
        ap.error("--uninstall 은 --with-soul / --no-soul 과 함께 쓸 수 없다")
    base = Path.home() if args.user else Path(args.project).resolve()
    if not base.exists():
        print(f"경로가 없다: {base}", file=sys.stderr)
        return 1
    soul_mode = "add" if args.with_soul else ("remove" if args.no_soul else ("skip" if args.user else "add"))
    ok = True
    if args.claude or args.both:
        home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or base / ".claude") if args.user else base / ".claude"
        soul = (home if args.user else base) / "CLAUDE.md"
        if args.uninstall:
            ok &= uninstall("Claude Code", home, soul, CLAUDE_HOOKS, args.user)
        else:
            ok &= install("Claude Code", home, soul, CLAUDE_HOOKS,
                          args.user, "$CLAUDE_PROJECT_DIR/.claude", None, ms=False, soul_mode=soul_mode)
    if args.gemini or args.both:
        home = base / ".gemini"
        soul = (home if args.user else base) / "GEMINI.md"
        if args.uninstall:
            ok &= uninstall("Gemini CLI", home, soul, GEMINI_HOOKS, args.user)
        else:
            # Gemini의 훅 제한 시간은 밀리초다
            ok &= install("Gemini CLI", home, soul, GEMINI_HOOKS,
                          args.user, "$GEMINI_PROJECT_DIR/.gemini",
                          str(home / "skills" / SKILL_NAME) if args.user else f".gemini/skills/{SKILL_NAME}",
                          ms=True, soul_mode=soul_mode)
    if args.antigravity:
        home = base / ".gemini/config" if args.user else base / ".agents"
        if args.uninstall:
            ok &= uninstall_antigravity(home, args.user)
        else:
            ok &= install_antigravity(home, args.user)
    if args.uninstall:
        if not args.user:
            remove_gitignore(base)
        print("\n제거 완료." if ok else "\n일부를 제거하지 못했다. 위 안내를 보라.")
        return 0 if ok else 1
    if not args.user:
        ensure_gitignore(base)
    print("\n설치 완료. 시작하는 법은 README.md 참조." if ok else "\n일부는 직접 등록해야 한다. 위 안내를 보라.")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
