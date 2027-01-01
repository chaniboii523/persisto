"""테스트 공용 도구. 알림(osascript)은 가짜로 바꿔 화면에 뜨지 않게 한다."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
PERSIST = BASE / "scripts/persist.py"
WATCHDOG = BASE / "scripts/watchdog.py"
PARALLEL = BASE / "scripts/parallel.py"
REVIEW = BASE / "scripts/review.py"
INSTALL = BASE / "install.py"
sys.path[:0] = [str(BASE / "scripts"), str(BASE / "hooks")]

_stub = tempfile.TemporaryDirectory()
(Path(_stub.name) / "osascript").write_text("#!/bin/sh\nexit 0\n")
(Path(_stub.name) / "osascript").chmod(0o755)
ENV = {k: v for k, v in os.environ.items()
       if not k.startswith(("CLAUDE", "GEMINI", "PERSIST", "GIT_", "ANTIGRAVITY"))}
ENV.update(PATH=_stub.name + os.pathsep + ENV["PATH"], GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
           GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t", PYTHONDONTWRITEBYTECODE="1")


def run(cmd, cwd, stdin="", env=None, timeout=60):
    return subprocess.run([str(c) for c in cmd], cwd=str(cwd), input=stdin, capture_output=True,
                          text=True, timeout=timeout, env={**ENV, **(env or {})})


class Project(unittest.TestCase):
    """커밋 하나가 있는 임시 git 저장소."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve() / "repo"
        self.root.mkdir()
        self.git("init", "-q", "-b", "main")
        self.write("a.txt", "base\n")
        self.write(".gitignore", "\n# 지속 모드 상태\n.persist/\n")  # 설치기가 남기는 것과 같다
        self.commit("init")

    def git(self, *args):
        r = run(["git", *args], self.root)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def write(self, name, text):
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        return p

    def commit(self, msg="c"):
        self.git("add", "-A")
        self.git("commit", "-qm", msg)

    def persist(self, *args, cwd=None, env=None):
        return run([sys.executable, PERSIST, *args], cwd or self.root, env=env)

    def init(self, gate="false", *extra, **kw):
        r = self.persist("init", "--task", "작업", "--gate", gate, *extra, **kw)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)

    def state(self):
        return json.loads((self.root / ".persist/state.json").read_text())

    def patch_state(self, **kw):
        """시간이 흐른 상황을 흉내 낸다. 해시도 맞춘다."""
        import persist
        st = dict(self.state(), **kw)
        st["integrity"] = persist.integrity_hash(st)
        persist.save(self.root, st)

    def decide(self):
        return json.loads(self.persist("decide", "--json").stdout)

    def hook(self, name, payload=None, env=None):
        payload = {"cwd": str(self.root), **(payload or {})}
        return run([sys.executable, BASE / "hooks" / name], self.root, stdin=json.dumps(payload), env=env)

    def stop(self, env=None, **payload):
        out = self.hook("claude-stop-hook.py", payload, env).stdout.strip()
        return json.loads(out) if out else None

    def denied(self, command, env=None, **payload):
        r = self.hook("claude-guard-hook.py",
                      {"tool_name": "Bash", "tool_input": {"command": command}, **payload}, env)
        self.assertEqual(r.returncode, 0, r.stderr)
        return "deny" in r.stdout
