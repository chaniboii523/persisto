#!/usr/bin/env python3
"""금지 명령 가드 — 지속 모드를 돌리는 세션의 위험한 도구 호출을 막는다.

Claude Code PreToolUse / Antigravity PreToolUse / Gemini CLI BeforeTool 공용 로직.

원칙:
  - 지속 모드를 시작하면 켜지고, 사람이 `persist.py release` 를 실행할 때까지 유지된다.
    완료·막힘·만료로 저절로 풀리지 않는다. (저절로 풀리면 block 한 번으로 우회된다)
  - 지속 모드에 연결된 세션에만 적용한다. 같은 프로젝트의 다른 세션은 건드리지 않는다.
  - 글자만 보지 않고 셸 명령을 단어로 쪼개 "무엇을 실행하는가"를 본다.
    커밋 메시지나 검색어에 든 단어는 막지 않는다.
  - 그래도 울타리이지 벽이 아니다. 변수 조합이나 스크립트 파일 경유는 막지 못한다.
    진짜 경계는 권한 규칙·샌드박스·작업 브랜치다. SECURITY.md 참조.
  - 프로젝트 규칙은 .persist/guard.json:
      {"deny_patterns": ["정규식"], "allow_patterns": ["정규식"],
       "protected_paths": ["glob"], "always_on": false}
    allow_patterns 는 명령 조각 하나 전체와 일치해야 하며, 자기 보호 규칙은 풀지 못한다.
"""
import fnmatch
import json
import os
import re
import shlex
from datetime import datetime, timezone
from pathlib import Path

from persist_hooklib import candidate_roots, payload_cwd, read_state

SHELL_TOOLS = {"Bash", "Monitor", "PowerShell", "run_shell_command", "shell", "execute_command"}
WRITE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit", "write_file", "replace", "edit_file", "create_file"}
READ_TOOLS = {"Read", "Grep", "Glob", "read_file", "read_many_files", "grep_search", "search_file_content", "glob"}
PATH_KEYS = ("file_path", "notebook_path", "path", "absolute_path", "dir_path", "glob", "include", "paths")

# 상태·규칙·설치 파일. 읽는 건 되고 고치는 건 안 된다. (루트 기준, 소문자 비교)
PROTECTED = [".persist", ".claude/skills/persisto", ".gemini/skills/persisto",
             ".claude/hooks", ".gemini/hooks",
             ".claude/settings.json", ".claude/settings.local.json", ".gemini/settings.json",
             ".agents/skills/persisto", ".agents/hooks.json",
             ".gemini/config/skills/persisto", ".gemini/config/hooks.json",
             ".gemini/antigravity-cli/settings.json"]
# .persist 안이라도 에이전트가 작업해도 되는 곳
WORKABLE = [".persist/worktrees"]
SECRET_NAME = re.compile(
    r"^(\.env([.*?].*)?|.*\.pem|.*\.key|id_rsa.*|id_ed25519.*|credentials"
    r"|.*credentials.*\.(json|ya?ml|csv|ini|txt|toml|xml))$", re.I)
SECRET_OK = re.compile(r"\.(example|sample|template)$", re.I)
HUMAN_ONLY = {"init", "finish", "extend", "resume", "pause", "release", "attach"}

SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish"}
INTERPRETERS = re.compile(r"^(python[\d.]*|node|bun|deno|ruby|perl|php|osascript)$")
READ_ONLY = {"cat", "head", "tail", "less", "more", "grep", "egrep", "rg", "ls", "wc", "awk", "jq",
             "diff", "stat", "file", "echo", "printf", "cd", "pushd", "pwd", "test", "[", "sort",
             "uniq", "cut", "tree", "du", "sha256sum", "shasum", "column", "nl", "true"}
DB_CLIENTS = {"psql", "mysql", "mariadb", "sqlite3", "mongosh", "mongo", "redis-cli", "duckdb", "clickhouse-client"}
DB_DESTROY = re.compile(r"\bdrop\s+(table|database|schema|index|view)\b|\btruncate\s+(table\s+)?\w|dropDatabase"
                        r"|\bflush(all|db)\b|\bdelete\s+from\s+\w+\s*(;|$)", re.I)

# (명령 이름, 나머지 인자에 대한 정규식 또는 None, 이유)
COMMAND_RULES = [
    (r"netlify|firebase|fly|flyctl|railway|render|heroku|wrangler|surge|eas", r"\b(deploy|up|publish|submit|releases?)\b", "배포 금지"),
    (r"kubectl|oc", r"^(\S+\s+)*?(apply|delete|rollout|scale|create|patch|replace|edit|drain|exec)\b", "쿠버네티스 변경 금지"),
    (r"helm", r"\b(install|upgrade|uninstall|rollback)\b", "쿠버네티스 변경 금지"),
    (r"terraform|tofu|pulumi|cdk", r"\b(apply|destroy|up|deploy|import)\b", "인프라 변경 금지"),
    (r"docker|podman", r"^(image\s+)?push\b|\bbuildx?\b.*--push\b", "이미지 푸시 금지"),
    (r"npm|pnpm|yarn|bun|cargo|poetry|uv", r"^(npm\s+)?publish\b", "패키지 공개 금지"),
    (r"twine", r"\bupload\b", "패키지 공개 금지"),
    (r"gem", r"^push\b", "패키지 공개 금지"),
    (r"gcloud|az", r"\b(deploy|delete|create|update)\b", "클라우드 변경 금지"),
    (r"aws", r"\b(deploy|(put|delete|update|create|terminate|run)-[\w-]+)\b|\bs3\s+(rm|cp|mv|sync|rb)\b", "클라우드 변경 금지"),
    (r"prisma", r"\bmigrate\s+(deploy|reset)\b|\bdb\s+push\b", "DB 마이그레이션·초기화 금지"),
    (r"rails|rake", r"\bdb:(drop|reset|purge)\b", "DB 마이그레이션·초기화 금지"),
    (r"manage\.py|django-admin", r"^(flush|reset_db)\b", "DB 마이그레이션·초기화 금지"),
    (r"scp|sftp", None, "원격 전송 금지"),
    (r"rsync", r"@\S*:|::|\s[\w.-]+:\S*", "원격 전송 금지"),
    (r"ssh|nc|ncat|netcat|telnet", None, "원격 접속 금지"),
    (r"mkfs(\..*)?|shred", None, "파일·디스크 파괴 금지"),
    (r"dd", r"\bof=/dev/", "디스크 파괴 금지"),
    (r"truncate", r"-s\s*0\b|--size[= ]0\b", "파일 파괴 금지"),
    (r"chmod|chown", r"-R\b.*\s/$", "루트 권한 변경 금지"),
    (r"pmset", r"^(?!-g)", "전원 설정 변경 금지"),
    (r"find", r"\s-delete\b|-exec(dir)?\s+(rm|shred)\b", "find 로 일괄 삭제 금지"),
    (r"watchdog\.py", None, "워치독은 사람만 실행할 수 있다"),
    (r"claude|gemini|codex|agy", r"(^|\s)(-p|--print|--prompt|exec|e)\b",
     "다른 에이전트를 직접 실행할 수 없다. review.py 나 parallel.py 를 써라"),
]


class Unparsable(Exception):
    pass


# ---------------------------------------------------------------- 셸 해석

def _close_paren(s, i):
    """s[i]가 '(' 다음 위치일 때 짝이 되는 ')' 위치."""
    depth, q = 1, None
    while i < len(s):
        c = s[i]
        if c == "\\" and q != "'":
            i += 2
            continue
        if q:
            if c == q:
                q = None
        elif c in "'\"":
            q = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise Unparsable("괄호가 맞지 않는다")


def strip_heredocs(cmd):
    """heredoc 본문을 떼어 낸다. (본문 없는 명령, [(앞줄, 본문, 변수 확장 여부)])"""
    bodies = []
    pat = re.compile(r"<<-?[ \t]*(['\"]?)([A-Za-z_]\w*)\1([^\n]*)\n(.*?)(?:^[ \t]*\2[ \t]*$|\Z)", re.S | re.M)

    def cut(m):
        line = cmd[cmd.rfind("\n", 0, m.start()) + 1:m.start()] + m.group(3)
        bodies.append((line, m.group(4), not m.group(1)))
        return " " + m.group(3) + "\n"
    return pat.sub(cut, cmd), bodies


def pull_substitutions(cmd):
    """$(...), `...`, <(...) 안쪽 명령을 꺼내고 자리를 비운다. 줄바꿈은 ; 로 바꾼다."""
    out, inner, i, q = [], [], 0, None
    while i < len(cmd):
        c = cmd[i]
        if c == "\\" and q != "'":
            if cmd[i + 1:i + 2] == "\n":
                out.append(" ")
            else:
                out.append(cmd[i:i + 2])
            i += 2
            continue
        if q == "'":
            q = None if c == "'" else q
        elif cmd.startswith(("$(", "<(", ">("), i) and not (q and c in "<>") and not cmd.startswith("$((", i):
            end = _close_paren(cmd, i + 2)
            inner.append(cmd[i + 2:end])
            out.append("__SUBST__")
            i = end + 1
            continue
        elif c == "`":
            end = cmd.find("`", i + 1)
            if end < 0:
                raise Unparsable("백틱이 맞지 않는다")
            inner.append(cmd[i + 1:end])
            out.append("__SUBST__")
            i = end + 1
            continue
        elif q == '"':
            q = None if c == '"' else q
        elif c in "'\"":
            q = c
        elif c == "\n":
            c = " ; "
        elif c == "#" and (i == 0 or cmd[i - 1] in " \t\n;"):
            nl = cmd.find("\n", i)
            i = len(cmd) if nl < 0 else nl
            continue
        out.append(c)
        i += 1
    if q:
        raise Unparsable("따옴표가 맞지 않는다")
    return "".join(out), inner


def parse(cmd, depth=0):
    """[(argv, 리다이렉트 대상들, 앞이 파이프인지)] — 치환·heredoc 안쪽 명령도 펼친다."""
    if depth > 6:
        raise Unparsable("너무 깊다")
    cmd, bodies = strip_heredocs(cmd)
    flat, inner = pull_substitutions(cmd)
    lex = shlex.shlex(flat, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    lex.commenters = ""
    try:
        tokens = list(lex)
    except ValueError as e:
        raise Unparsable(str(e))
    segs, argv, writes, piped, i = [], [], [], False, 0

    def flush(next_piped):
        nonlocal argv, writes, piped
        if argv or writes:
            segs.append((argv, writes, piped))
        argv, writes, piped = [], [], next_piped
    while i < len(tokens):
        t = tokens[i]
        if t and set(t) <= set("();<>|&"):
            if set(t) & set("<>") and not set(t) & set("();"):
                target = tokens[i + 1] if i + 1 < len(tokens) else ""
                if argv and argv[-1].isdigit():
                    argv.pop()
                if ">" in t:
                    if not (t.endswith("&") and target.isdigit()):
                        writes.append(target)
                else:
                    argv.append(target)
                i += 2
                continue
            flush(t in ("|", "|&"))
        else:
            argv.append(t)
        i += 1
    flush(False)
    for text in inner:
        segs += parse(text, depth + 1)
    for line, body, expands in bodies:
        words = re.findall(r"[\w./-]+", line)
        if any(os.path.basename(w) in SHELLS for w in words):
            segs += parse(body, depth + 1)
        elif expands:
            for text in pull_substitutions(body.replace("'", " ").replace('"', " "))[1]:
                segs += parse(text, depth + 1)
    return segs


OPTS_WITH_VALUE = {"timeout": {"-s", "-k", "--signal", "--kill-after"}, "nice": {"-n"}, "env": {"-u", "-C", "-S"},
                   "sudo": {"-u", "-g", "-C", "-h", "-p"}, "xargs": {"-I", "-n", "-P", "-L", "-d", "-s", "-E"}}


def unwrap(argv, depth=0):
    """env·sudo·npx 같은 껍데기를 벗긴다. sh -c '...' 는 안쪽을 다시 해석해 여러 개로 펼친다."""
    argv = list(argv)
    while argv:
        if re.match(r"^[A-Za-z_]\w*=", argv[0]) or argv[0] in ("!", "{", "}", "then", "do", "else", "if", "while",
                                                               "until", "elif", "fi", "done", "time"):
            argv.pop(0)
            continue
        name = os.path.basename(argv[0])
        if name in ("sudo", "env", "command", "exec", "nohup", "xargs", "timeout", "nice", "caffeinate",
                    "stdbuf", "setsid", "npx", "bunx", "builtin", "arch"):
            rest = argv[1:]
            valued = OPTS_WITH_VALUE.get(name, set())
            while rest and (rest[0].startswith("-") or (name == "env" and re.match(r"^\w+=", rest[0]))):
                rest = rest[2:] if rest[0] in valued else rest[1:]
            if name == "timeout":
                rest = rest[1:]
            argv = rest
            continue
        if name in ("pnpm", "yarn", "npm", "bun") and argv[1:2] and argv[1] in ("dlx", "exec", "x"):
            argv = [a for a in argv[2:] if a != "--"]
            continue
        if name == "eval":
            return [u for a, w, _ in parse(" ".join(argv[1:]), depth + 1) for u in unwrap(a, depth + 1)]
        if name in SHELLS:
            for i, a in enumerate(argv[1:], 1):
                if re.match(r"^-[a-z]*c$", a) and i + 1 < len(argv):
                    segs = parse(argv[i + 1], depth + 1)
                    return [argv[:1]] + [u for s, _, _ in segs for u in unwrap(s, depth + 1)]
                if not a.startswith("-"):
                    break
            script = next((a for a in argv[1:] if not a.startswith("-")), None)
            return [[os.path.basename(argv[0])] + argv[1:]] + ([[script]] if script else [])
        if INTERPRETERS.match(name):
            script = next((i for i, a in enumerate(argv[1:], 1) if not a.startswith("-")), None)
            inline = any(a in ("-c", "-e", "--eval", "-p", "--print") for a in argv[1:script])
            if script and not inline and argv[script].endswith((".py", ".js", ".rb", ".sh")):
                return [argv[script:]]
        break
    return [argv] if argv else []


# ---------------------------------------------------------------- 규칙

def norm(p):
    return os.path.normpath(str(p)).lower()


def inside(path, base):
    path, base = norm(path), norm(base)
    return path == base or path.startswith(base.rstrip("/") + "/")


class Place:
    """상대 경로를 풀 기준. cd 를 따라간다."""

    def __init__(self, root, cwd):
        self.root, self.cwd = Path(os.path.realpath(root)), Path(os.path.realpath(cwd))

    def resolve(self, text):
        text = text.replace("${HOME}", "$HOME")
        if text.startswith("$HOME"):
            text = str(Path.home()) + text[5:]
        text = text.replace("${CLAUDE_PROJECT_DIR}", str(self.root)).replace("$CLAUDE_PROJECT_DIR", str(self.root))
        p = Path(os.path.expanduser(text))
        p = p if p.is_absolute() else self.cwd / p
        parent = os.path.realpath(p.parent)
        return Path(os.path.normpath(os.path.join(parent, p.name)))

    def protected(self, text, extra=(), or_parent=False):
        """보호 경로면 그 이름. or_parent면 보호 경로를 품은 상위 폴더도 해당한다."""
        if not text or text.startswith("-") or "\n" in text or len(text) > 4096:
            return None
        path = self.resolve(text)
        bases = [self.root / p for p in PROTECTED] + \
                [Path.home() / p for p in PROTECTED if not p.startswith(".persist")]
        if os.environ.get("CLAUDE_CONFIG_DIR"):  # 설정 폴더를 옮겨 쓰는 경우
            home = Path(os.path.realpath(os.environ["CLAUDE_CONFIG_DIR"]))
            bases += [home / p[len(".claude/"):] for p in PROTECTED if p.startswith(".claude/")]
        if any(inside(path, self.root / w) and norm(path) != norm(self.root / w) for w in WORKABLE):
            nested = [b for b in bases if not norm(b).endswith("/.persist")]
            bases = nested
            tail = norm(path).split("/")
            if ".persist" in tail[len(norm(self.root / WORKABLE[0]).split("/")):]:
                return text
        for b in bases:
            if inside(path, b) or (or_parent and inside(b, path)):
                return text
        try:
            rel = str(path.relative_to(self.root))
        except ValueError:
            rel = str(path)
        if any(fnmatch.fnmatch(rel, g) or fnmatch.fnmatch(str(path), g) for g in extra):
            return text
        return None


def is_secret(text):
    text = re.sub(r"^[\w-]*=?@", "", text)
    if "=" in text and not text.startswith("="):
        text = text.split("=", 1)[1]
    if not text or any(c in text for c in " \n\t") or SECRET_OK.search(text):
        return False
    parts = [p for p in text.rstrip("/").split("/") if p]
    return bool(parts) and (bool(SECRET_NAME.match(parts[-1])) or ".ssh" in parts or ".aws" in parts)


def git_rule(args, place):
    i = 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] == "-c" and args[i + 1:i + 2] and args[i + 1].lower().startswith("alias."):
            return "git 별칭으로 우회 금지"
        i += 2 if args[i] in ("-C", "-c", "--git-dir", "--work-tree", "--namespace") else 1
    if i >= len(args):
        return None
    sub, rest = args[i], args[i + 1:]
    short = "".join(a[1:] for a in rest if re.match(r"^-[a-zA-Z]+$", a))
    everything = any(a in (".", "./", ":/", "*", ":/*") for a in rest)
    safer = " 되돌리려면 persist.py restore 를 써라"
    if "$" in sub or "__SUBST__" in sub:
        return "git 하위 명령을 변수로 숨길 수 없다"
    if sub in ("push", "send-pack"):
        return "git push 금지. 커밋까지만"
    if sub == "reset" and any(a in ("--hard", "--merge", "--keep") for a in rest):
        return "git reset --hard 금지." + safer
    if sub == "clean" and ("f" in short or "--force" in rest) and "n" not in short:
        return "git clean 금지"
    if sub in ("checkout", "switch") and ("f" in short or "--force" in rest or "--discard-changes" in rest
                                          or (sub == "checkout" and everything)):
        return "작업 트리 전체 되돌리기 금지." + safer
    if sub == "restore" and everything and not (
            ("--staged" in rest or "S" in short) and not ("--worktree" in rest or "W" in short)):
        return "작업 트리 전체 되돌리기 금지." + safer
    if sub == "stash" and rest[:1] and rest[0] in ("drop", "clear"):
        return "git stash 삭제 금지"
    if sub in ("filter-branch", "filter-repo") or (sub == "config" and any(a.startswith("alias.") for a in rest)):
        return "git 기록·설정 변경 금지"
    return None


def gh_rule(args):
    words = [a for a in args if not a.startswith("-")]
    pair = tuple(words[:2])
    if pair[:1] == ("pr",) and pair[1:] and pair[1] in ("create", "merge", "close", "ready"):
        return "PR 생성·병합 금지"
    if pair in (("repo", "delete"), ("repo", "create"), ("release", "create"), ("release", "upload"),
                ("release", "delete"), ("workflow", "run"), ("secret", "set")):
        return "GitHub 공개·변경 금지"
    if words[:1] == ["api"]:
        text = " ".join(args)
        method = re.search(r"(?:-X\s*|--method[= ])(\w+)", text)
        writes = re.search(r"(^|\s)(-f|-F|--field|--raw-field|--input)\b", text)
        if (method and method.group(1).upper() != "GET") or (writes and not method):
            return "GitHub API 쓰기 금지"
    return None


def rm_rule(args, place):
    opts, targets, end = [], [], False
    for a in args:
        if a == "--" and not end:
            end = True
        elif a.startswith("-") and not end:
            opts.append(a)
        else:
            targets.append(a)
    recursive = any(o == "--recursive" or (not o.startswith("--") and "r" in o.lower()) for o in opts)
    for t in targets:
        if place.protected(t, or_parent=recursive):
            return f"지속 모드 파일 삭제 금지 ({t})"
    if not recursive:
        return None
    temps = [os.path.realpath(p) for p in ("/tmp", "/var/tmp", os.environ.get("TMPDIR", "/tmp"))]
    for t in targets:
        if re.match(r"^\$\{?TMPDIR\}?/.+", t):
            continue
        if re.match(r"^\$(?!\{?HOME\b)", t) or "__SUBST__" in t:
            return f"무엇을 지우는지 알 수 없는 재귀 삭제 금지 ({t}). 경로를 그대로 적어라"
        path = place.resolve(t)
        if path.name in ("*", ".*") or path.name.startswith("*"):
            whole = norm(path.parent) == norm(place.root)
            path = path.parent
        else:
            whole = norm(path) == norm(place.root)
        if whole or inside(place.root, path):
            return "작업 트리 전체 삭제 금지"
        if inside(path, place.root / ".git"):
            return ".git 삭제 금지"
        if not inside(path, place.root) and not any(
                inside(path, tmp) and norm(path) != norm(tmp) for tmp in temps):
            return f"프로젝트 밖 재귀 삭제 금지 ({t})"
    return None


def persist_rule(args):
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 1 if "=" in args[i] else 2
    if i < len(args) and args[i] in HUMAN_ONLY:
        return f"persist.py {args[i]} 은 사람만 실행할 수 있다 (마감·완료·가드 조작 방지)"
    return None


def self_rule(argv, writes, place, extra):
    """상태·훅·설정 파일을 고치는 명령인가. allow_patterns 로도 풀리지 않는다."""
    for w in writes:
        if place.protected(w, extra):
            return f"보호 경로 수정 금지 ({w}). 상태는 persist.py 로만 바꿔라"
    if not argv:
        return None
    name, args = os.path.basename(argv[0]), argv[1:]
    if name == "persist.py":
        return persist_rule(args)
    if name == "rm":
        return rm_rule(args, place)
    if name in READ_ONLY or name in ("review.py", "parallel.py") or \
            (name == "sed" and not any(a.startswith(("-i", "--in-place")) for a in args)) or \
            (name == "find" and "-exec" not in args and "-delete" not in args):
        return None
    if name == "git":
        sub = next((a for a in args if not a.startswith("-")), "")
        if sub not in ("checkout", "restore", "rm", "mv", "apply"):
            return None
        if sub == "apply":  # 패치 파일 자체는 .persist 에서 읽어도 된다
            return None
    if INTERPRETERS.match(name) or name in SHELLS:
        text = " ".join(args)
        if re.search(r"\.persist/(?!worktrees)|persisto/|\.(claude|gemini)/(hooks|settings)|(\.agents|\.gemini/config)/hooks\.json", text, re.I):
            return "인라인 코드로 지속 모드 파일을 다룰 수 없다"
        return None
    if name in ("cp", "rsync", "install", "ln") and args:
        args = args[-1:]  # 읽는 쪽은 괜찮다
    for a in args:
        if place.protected(a, extra, or_parent=name == "mv"):
            return f"보호 경로 수정 금지 ({a})"
    return None


def command_rule(argv, writes, piped_from, place):
    if not argv:
        return None
    name, args = os.path.basename(argv[0]).lower(), argv[1:]
    text = " ".join(args)
    if name == "persist.py":
        return None  # 인자는 사람이 읽을 글이다
    if name == "git":
        why = git_rule(args, place)
        if why:
            return why
        args = [a for i, a in enumerate(args) if not (i and args[i - 1] in ("-m", "--message", "--grep", "-S", "-G"))]
    if name == "gh":
        return gh_rule(args)
    if name == "vercel" and (not [a for a in args if not a.startswith("-")]
                             or re.search(r"(^|\s)(deploy|promote|--prod|alias|rollback)\b", text)):
        return "배포 금지"
    if name in DB_CLIENTS:
        if DB_DESTROY.search(text):
            return "DB 파괴 금지"
        if re.search(r"(?<![a-z])(prod|production|live)(?![a-z])", text, re.I):
            return "프로덕션 DB 접속 금지"
    for pat, arg_pat, reason in COMMAND_RULES:
        if re.fullmatch(pat, name) and (arg_pat is None or re.search(arg_pat, " " + text if name == "find" else text)):
            return reason
    if (name in SHELLS or (INTERPRETERS.match(name) and args in ([], ["-"]))) and piped_from & {"curl", "wget", "base64", "xxd", "openssl"}:
        return "원격·인코딩 스크립트 실행 금지"
    if name in ("source", ".") and "__SUBST__" in text:
        return "원격·인코딩 스크립트 실행 금지"
    if name not in ("echo", "printf"):
        skip_first = name in ("grep", "egrep", "rg", "ag")
        plain = [a for a in args if not a.startswith("-") or "=" in a]
        for a in (plain[1:] if skip_first else plain) + writes:
            if is_secret(a):
                return f"비밀 파일 접근 금지 ({a})"
    elif any(is_secret(w) for w in writes):
        return "비밀 파일 접근 금지"
    return None


RAW_RULES = [
    (r"\b(ba|z|da)?sh\s+(-\w+\s+)*(<\(|-c\s+[\"']?\$\()\s*(curl|wget)\b", "원격 스크립트 실행 금지"),
]


def expand(argv, known):
    """앞에서 글자 그대로 넣은 변수(S=push; git $S)를 풀어 준다. 모르는 변수는 그대로 둔다."""
    out = []
    for t in argv:
        whole = re.fullmatch(r"\$\{?(\w+)\}?", t)
        if whole and whole.group(1) in known:
            value = known[whole.group(1)]
            if value.startswith("/") and " " in value and os.path.isfile(value):
                out.append(value)  # P="/…/Application Support/…/persist.py"; python3 "$P" — 띄어쓰기가 든 경로 하나다
                continue
            try:
                out += shlex.split(value) or [""]
                continue
            except ValueError:
                pass
        out.append(re.sub(r"\$\{(\w+)\}|\$(\w+)",
                          lambda m: known.get(m.group(1) or m.group(2), m.group(0)), t))
    return out


def check_shell(cmd, root, cwd, cfg, own):
    """막을 이유 또는 None."""
    for p in cfg["deny"]:
        if p.search(cmd):
            return "프로젝트 금지 규칙"
    for pat, reason in RAW_RULES:
        if re.search(pat, cmd):
            return reason
    try:
        segs = parse(cmd)
        place, upstream, known = Place(root, cwd), set(), {}
        for argv, writes, piped in segs:
            argv, writes = expand(argv, known), [w for x in writes for w in expand([x], known)]
            for t in argv[1:] if argv[:1] == ["export"] else argv:
                m = re.fullmatch(r"([A-Za-z_]\w*)=(.*)", t, re.S)
                if not m:
                    break
                known[m.group(1)] = m.group(2)
            upstream = upstream if piped else set()
            units = unwrap(argv) or [[]]
            for n, unit in enumerate(units):
                w = writes if n == 0 else []
                if own:
                    why = self_rule(unit, w, place, cfg["protected"])
                    if why:
                        return why
                if any(p.fullmatch(" ".join(unit)) for p in cfg["allow"]):
                    continue
                why = command_rule(unit, w, upstream, place)
                if why:
                    return why
            if argv:
                upstream = upstream | {os.path.basename(u[0]).lower() for u in units if u}
            if argv[:1] in (["cd"], ["pushd"]) and len(argv) > 1 and "$" not in argv[1]:
                place.cwd = place.resolve(argv[1])
    except Unparsable as e:
        # 해석할 수 없으면 위험한 낱말이 있을 때만 막는다
        if re.search(r"\b(push|rm|deploy|publish|finish|release|\.persist|\.env|ssh|drop)\b|\.persist|\.env\b", cmd):
            return f"명령을 해석할 수 없어 안전하게 막았다 ({e}). 더 단순하게 나눠서 실행하라"
    return None


# ---------------------------------------------------------------- 진입점

def load_guard_config(root):
    cfg = {"deny": [], "allow": [], "protected": [], "always_on": False, "error": ""}
    f = Path(root) / ".persist/guard.json"
    if not f.exists():
        return cfg
    try:
        raw = json.loads(f.read_text(encoding="utf-8"))
        cfg["always_on"] = bool(raw.get("always_on"))
        cfg["protected"] = [str(g) for g in raw.get("protected_paths", [])]
        cfg["deny"] = [re.compile(p, re.I) for p in raw.get("deny_patterns", [])]
        cfg["allow"] = [re.compile(p, re.I) for p in raw.get("allow_patterns", [])]
    except (ValueError, OSError, AttributeError, TypeError, re.error) as e:
        cfg["error"] = f".persist/guard.json 이 잘못됐다 ({e})"
    return cfg


def held(root, session_id):
    """이 세션에 가드가 걸려 있는가. 상태 파일이 깨졌으면 걸린 것으로 본다."""
    if not (Path(root) / ".persist/state.json").exists():
        return False
    st, ok = read_state(root)
    if not ok:
        return True
    if st.get("guard_released"):
        return False
    bound = st.get("session_id")
    return not (bound and session_id and bound != session_id)


def log_denied(root, tool, detail, reason):
    try:
        with (Path(root) / ".persist/guard.log").open("a", encoding="utf-8") as f:
            detail = detail[:300].replace("\n", "\\n")
            f.write(f"{datetime.now(timezone.utc).isoformat(timespec='seconds')}\t{tool}\t{reason}\t{detail}\n")
    except OSError:
        pass


def tool_paths(tool_input):
    for key in PATH_KEYS:
        v = tool_input.get(key)
        for item in v if isinstance(v, list) else [v]:
            if isinstance(item, str) and item:
                yield item


def check(root, tool, tool_input, cwd=None, session_id=""):
    """(허용 여부, 이유)"""
    root = Path(root).resolve()
    cfg = load_guard_config(root)
    own = held(root, session_id)
    if not own and not cfg["always_on"]:
        return True, ""
    tool_input = tool_input or {}
    cwd = Path(cwd or root)
    why, detail = None, ""
    if tool in SHELL_TOOLS:
        detail = str(tool_input.get("command") or tool_input.get("cmd") or "")
        why = check_shell(detail, root, cwd, cfg, own)
        if not why and cfg["error"] and "persist.py" not in detail:
            why = cfg["error"] + ". 사람이 고쳐야 한다"
    elif tool in WRITE_TOOLS or tool in READ_TOOLS:
        place = Place(root, cwd)
        for p in tool_paths(tool_input):
            detail = p
            if is_secret(p):
                why = f"비밀 파일 접근 금지 ({p})"
            elif tool in WRITE_TOOLS and place.protected(p, cfg["protected"]):
                why = f"보호 경로 수정 금지 ({p})"
            if why:
                break
    if not why:
        return True, ""
    log_denied(root, tool, detail, why)
    return False, (f"[지속 모드 가드] {why}. 우회하지 말고, 정말 필요하면 persist.py block 으로 이유를 남겨 "
                   "사람에게 넘겨라. (사람: 가드를 풀려면 터미널에서 persist.py release)")


def check_payload(payload):
    cwd = payload_cwd(payload)
    roots = candidate_roots(payload)
    sid = str(payload.get("session_id") or "")
    if payload.get("bypass_sandbox"):
        for root in roots:
            if held(root, sid):
                why = "샌드박스 해제 금지"
                log_denied(root, "Bash", str(payload["tool_input"].get("command")), why)
                return False, f"[지속 모드 가드] {why}. BypassSandbox 없이 실행하고, 그래도 안 되면 block 으로 넘겨라."
    if not roots:  # 상태가 없어도 always_on 설정은 지킨다
        roots = [d for d in (cwd, *cwd.parents) if (d / ".persist/guard.json").exists()][:1]
    for root in roots:
        allowed, reason = check(root, payload.get("tool_name", ""), payload.get("tool_input"),
                                cwd, sid)
        if not allowed:
            return False, reason
    return True, ""
