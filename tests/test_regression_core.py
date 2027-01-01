"""회귀 테스트 — 판정·상태·훅·체크포인트."""
import json
import subprocess
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone

from helpers import BASE, ENV, PERSIST, Project, run


class GateCase(Project):
    def test_fix_then_commit_is_not_reported_as_old_failure(self):
        self.init("grep -q fixed a.txt")
        self.assertEqual(self.persist("gate").returncode, 1)
        self.write("a.txt", "fixed\n")
        self.commit("fix")
        self.assertIsNone(self.stop())  # 멈춤 훅은 캐시를 쓰는 경로다
        self.assertEqual(self.state()["status"], "done")

    def test_edit_inside_untracked_file_is_seen(self):
        self.init("grep -q ok new.py")
        self.write("new.py", "bad\n")
        self.assertEqual(self.stop()["decision"], "block")
        self.write("new.py", "ok\n")
        self.assertIsNone(self.stop())

    def test_stop_hook_keeps_gate_result_and_reuses_it(self):
        counter = self.root.parent / "count"
        self.init(f"echo x >> '{counter}'; false")
        counter.write_text("")
        for _ in range(3):
            self.assertEqual(self.stop()["decision"], "block")
        self.assertIsNotNone(self.state()["last_gate"])
        self.assertLessEqual(counter.read_text().count("x"), 1)

    def test_explicit_gate_always_runs(self):
        flag = self.root.parent / "outside"  # 작업 트리 밖의 변화
        self.init(f"test -f '{flag}'")
        self.persist("gate")
        flag.touch()
        self.assertEqual(self.persist("gate").returncode, 0)

    def test_green_gate_is_refused_at_start(self):
        r = self.persist("init", "--task", "t", "--gate", "true")
        self.assertEqual(r.returncode, 3)
        self.assertFalse((self.root / ".persist/state.json").exists())

    def test_allowed_green_gate_needs_a_logged_attempt(self):
        for flag in ("--allow-green", "--skip-baseline"):
            with self.subTest(flag):
                self.init("true", flag, "--force")
                self.assertEqual(self.stop()["decision"], "block")
                self.persist("log", "--attempt", "x", "--result", "progress")
                self.assertIsNone(self.stop())
                self.assertEqual(self.state()["status"], "done")

    def test_done_is_revoked_when_gate_fails_again(self):
        self.init("test -f ok")
        ok = self.write("ok", "")
        self.persist("gate")
        self.assertEqual(self.decide()["decision"], "done")
        ok.unlink()
        self.assertEqual(self.persist("gate").returncode, 1)
        self.assertEqual(self.decide()["decision"], "continue")

    def test_changed_test_file_is_flagged_and_can_be_locked(self):
        self.write("tests/test_x.py", "assert False\n")
        self.commit()
        for flags, status in (((), "done"), (("--lock-tests",), "blocked")):
            with self.subTest(status):
                self.write("tests/test_x.py", "assert False\n")
                self.init("python3 tests/test_x.py", "--force", *flags)
                self.write("tests/test_x.py", "assert True\n")
                self.write("tests/test_new.py", "")  # 새 테스트 추가는 문제 삼지 않는다
                self.persist("gate")
                self.assertEqual(self.state()["status"], status)
                self.assertEqual(self.state()["tests_changed"], ["tests/test_x.py"])

    def test_non_utf8_output(self):
        self.init("printf '\\377'; test -f ok")
        self.write("ok", "")
        self.assertEqual(self.persist("gate").returncode, 0)

    def test_timeout_leaves_no_grandchild(self):
        self.init("sleep 61.5; true", "--skip-baseline")
        self.assertEqual(self.persist("gate", "--timeout", "1").returncode, 1)
        self.assertEqual(run(["pgrep", "-f", "^sleep 61.5"], self.root).stdout, "")


class StateCase(Project):
    def test_parallel_logs_are_all_kept(self):
        self.init()
        procs = [subprocess.Popen([sys.executable, str(PERSIST), "log", "--attempt", str(i), "--result", "fail"],
                                  cwd=self.root, env=ENV, stdout=subprocess.DEVNULL) for i in range(20)]
        self.assertEqual([p.wait() for p in procs], [0] * 20)
        self.assertEqual(self.state()["iteration"], 20)
        self.assertEqual({a["attempt"] for a in self.state()["attempts"]}, {str(i) for i in range(20)})

    def test_reader_never_sees_half_written_state(self):
        self.init()
        w = subprocess.Popen([sys.executable, "-c",
                              "import sys;sys.path.insert(0,sys.argv[1]);import persist\n"
                              "st=persist.load('.')\nst['pad']='x'*200000\n"
                              "for i in range(150): persist.save('.',st)", str(BASE / "scripts")],
                             cwd=self.root, env=ENV)
        while w.poll() is None:
            self.state()  # 깨진 JSON이면 여기서 예외
        self.assertEqual(w.returncode, 0)

    def test_corrupt_state_stops_and_keeps_guard(self):
        self.init()
        (self.root / ".persist/state.json").write_text("{")
        self.assertEqual(self.decide()["decision"], "stop")
        self.assertTrue(self.denied("git push"))

    def test_naive_deadline_is_local_time(self):
        when = (datetime.now() + timedelta(hours=2)).replace(microsecond=0)
        self.init("false", "--deadline", when.isoformat())
        got = datetime.fromisoformat(self.state()["deadline"])
        self.assertAlmostEqual((got - datetime.now(timezone.utc)).total_seconds(), 7200, delta=30)

    def test_past_or_bad_deadline_is_refused(self):
        for d in ("2020-01-01T00:00", "내일"):
            self.assertEqual(self.persist("init", "--task", "t", "--gate", "false", "--deadline", d).returncode, 2)

    def test_tampered_deadline_stops(self):
        self.init()
        st = self.state()
        st["deadline"] = "2099-01-01T00:00:00+00:00"
        (self.root / ".persist/state.json").write_text(json.dumps(st))
        self.assertIn("불변 항목", self.decide()["reason"])

    def test_expired_is_recorded_and_resumable(self):
        self.init()
        self.patch_state(started_at="2020-01-01T00:00:00+00:00", deadline="2020-01-01T01:00:00+00:00")
        self.assertEqual(self.decide()["decision"], "stop")
        self.assertEqual(self.state()["status"], "expired")
        self.assertEqual(self.persist("resume").returncode, 1)
        self.assertEqual(self.persist("resume", "--extend-hours", "1").returncode, 0)
        self.assertEqual(self.decide()["decision"], "continue")

    def test_resume_can_raise_iteration_cap(self):
        self.init("false", "--max-iterations", "1")
        self.persist("log", "--attempt", "x", "--result", "fail")
        self.assertEqual(self.decide()["decision"], "stop")
        self.assertEqual(self.persist("resume").returncode, 1)
        self.assertEqual(self.persist("resume", "--max-iterations", "3").returncode, 0)
        self.assertEqual(self.decide()["decision"], "continue")

    def test_state_dir_ignores_itself(self):
        (self.root / ".gitignore").unlink()
        self.commit()
        self.init()
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.persist("checkpoint").returncode, 0)

    def test_commands_find_root_from_subdirectory(self):
        self.init()
        sub = self.root / "src/deep"
        sub.mkdir(parents=True)
        self.assertEqual(self.persist("log", "--attempt", "x", "--result", "fail", cwd=sub).returncode, 0)
        self.assertEqual(self.state()["iteration"], 1)

    def test_finish_needs_gate(self):
        self.init()
        self.assertEqual(self.persist("finish", "--summary", "x").returncode, 1)
        self.assertEqual(self.state()["status"], "active")


class QuotaPacingCase(Project):
    def cap(self):
        self.init("false", "--quota-cap-percent", "60", "--quota-start-percent", "10")

    def test_empty_quota_command_does_not_disable_cap(self):
        self.cap()
        self.persist("quota", "--used-percent", "95")
        self.assertEqual(self.persist("quota").returncode, 2)
        self.assertEqual(self.decide()["decision"], "stop")

    def test_live_value_is_used_automatically(self):
        self.cap()
        self.patch_state(quota=dict(self.state()["quota"], updated_at="2020-01-01T00:00:00+00:00"))
        payload = {"cwd": str(self.root / "sub"), "rate_limits": {"five_hour": {"used_percentage": 61}}}
        (self.root / "sub").mkdir()
        self.hook("claude-statusline.py", payload)
        self.assertEqual(self.decide()["decision"], "stop")

    def test_small_reset_is_detected(self):
        self.cap()
        self.persist("quota", "--used-percent", "15")
        self.persist("quota", "--used-percent", "2")
        self.assertEqual(self.state()["quota"]["start_percent"], 0)

    def test_wrap_up_does_not_ask_for_another_attempt(self):
        self.cap()
        self.persist("quota", "--used-percent", "59")
        reason = self.stop()["reason"]
        self.assertIn("handoff", reason)
        self.assertNotIn("시도를 마치면", reason)
        self.persist("handoff")
        self.assertIsNone(self.stop())

    def test_improving_score_cannot_postpone_verify(self):
        import persist
        at = datetime(2026, 1, 1, tzinfo=timezone.utc)
        st = {"started_at": persist.iso(at), "deadline": persist.iso(at + timedelta(hours=10)),
              "attempts": [{"score": s} for s in (1, 2, 3)]}
        for hours, phase in ((5.5, "explore"), (8.1, "verify"), (9.6, "wrap-up")):
            self.assertEqual(persist.pacing(st, at + timedelta(hours=hours))["phase"], phase)

    def test_lower_is_better_sticks(self):
        self.init("false", "--lower-is-better")
        for s in ("10", "8"):
            self.persist("log", "--attempt", "x", "--result", "fail", "--score", s)
        self.assertEqual((self.state()["best_score"], self.state()["stalls"]), (8, 0))

    def test_wait_does_not_pass_deadline(self):
        self.init()
        self.patch_state(deadline=(datetime.now(timezone.utc) + timedelta(seconds=2)).isoformat())
        t = time.time()
        self.persist("wait", "--seconds", "50")
        self.assertLess(time.time() - t, 10)


class HookCase(Project):
    def test_stop_hook_works_from_subdirectory_and_outside(self):
        self.init()
        (self.root / "sub").mkdir()
        self.assertEqual(self.stop(cwd=str(self.root / "sub"))["decision"], "block")
        self.assertEqual(self.stop(cwd="/", env={"CLAUDE_PROJECT_DIR": str(self.root)})["decision"], "block")

    def test_other_session_is_left_alone(self):
        self.init(env={"CLAUDE_CODE_SESSION_ID": "mine"})
        self.assertIsNone(self.stop(session_id="other"))
        self.assertFalse(self.denied("git push", session_id="other"))
        self.assertEqual(self.stop(session_id="mine")["decision"], "block")
        self.persist("attach", env={"CLAUDE_CODE_SESSION_ID": "other"})
        self.assertEqual(self.stop(session_id="other")["decision"], "block")

    def test_unlogged_stops_are_released_after_five(self):
        self.init()
        got = [bool(self.stop()) for _ in range(7)]
        self.assertEqual(got, [True] * 5 + [False] * 2)

    def test_session_start_is_silent_unless_active(self):
        self.init("test -f ok")
        self.assertIn("진행 중", self.hook("claude-session-start-hook.py").stdout)
        self.write("ok", "")
        self.persist("gate")
        self.assertEqual(self.hook("claude-session-start-hook.py").stdout, "")
        self.assertEqual(self.hook("gemini-session-start-hook.py").stdout.strip(), "{}")

    def test_stop_writes_handoff(self):
        self.init("false", "--max-iterations", "1")
        self.persist("log", "--attempt", "x", "--result", "fail")
        self.assertIsNone(self.stop())
        self.assertTrue((self.root / ".persist/HANDOFF.md").exists())


class CheckpointCase(Project):
    def patch(self, n):
        return (self.root / f".persist/checkpoints/{n:03d}.patch").read_text()

    def test_staging_area_is_untouched(self):
        self.init()
        self.write("a.txt", "staged\n")
        self.git("add", "a.txt")
        self.write("a.txt", "unstaged\n")
        self.write("새 파일.txt", "n")
        before = self.git("status", "--porcelain")
        self.assertEqual(self.persist("checkpoint").returncode, 0)
        self.assertEqual(self.git("status", "--porcelain"), before)

    def test_patch_survives_commits(self):
        self.init()
        self.write("a.txt", "two\n")
        self.commit()
        self.persist("checkpoint")
        self.assertIn("+two", self.patch(1))

    def test_secrets_are_left_out_at_any_depth(self):
        self.init()
        self.write("apps/web/.env", "SECRET_X=1")
        self.write(".env", "SECRET_X=1")
        self.write("k/server.pem", "SECRET_X=1")
        self.write("ok.txt", "fine")
        self.persist("checkpoint")
        self.assertNotIn("SECRET_X", self.patch(1))
        self.assertIn("fine", self.patch(1))

    def test_works_with_ignored_secrets_and_folders(self):
        self.write(".gitignore", ".persist/\n.env\n.env.*\n*.pem\nnode_modules/\ncredentials\n")
        self.commit()
        self.init()
        for name in (".env", "web/.env.local", "a.pem", "node_modules/x.js", "credentials"):
            self.write(name, "IGNORED_X")
        self.write("ok.txt", "fine")
        r = self.persist("checkpoint")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("fine", self.patch(1))
        self.assertNotIn("IGNORED_X", self.patch(1))

    def test_committed_secret_stays_out_of_patch(self):
        self.init()
        self.write(".env", "SECRET_X=1")
        self.commit("실수로 비밀 커밋")
        self.write("a.txt", "two\n")
        self.persist("checkpoint")
        self.assertNotIn("SECRET_X", self.patch(1))
        self.assertIn("+two", self.patch(1))

    def test_secret_like_source_files_are_kept(self):
        self.init()
        self.write("src/credentials_form.ts", "form_code\n")
        self.write("web/.env.example", "EXAMPLE=1\n")
        self.persist("checkpoint")
        self.assertIn("form_code", self.patch(1))
        self.assertIn("EXAMPLE=1", self.patch(1))

    def test_restore_round_trip(self):
        self.write("bin", "")
        (self.root / "bin").write_bytes(b"\0\1")
        self.commit()
        self.init()
        self.write(".env", "keep")
        self.write("a.txt", "good\n")
        self.write("dir/새 파일.txt", "new\n")
        (self.root / "bin").write_bytes(b"\0\2\3")
        self.persist("checkpoint", "--message", "좋음")
        self.write("a.txt", "bad\n")
        self.commit("bad")
        (self.root / "dir/새 파일.txt").unlink()
        (self.root / "bin").unlink()
        self.write("junk/x.txt", "junk")
        head = self.git("rev-parse", "HEAD")
        r = self.persist("restore", "--checkpoint", "1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.root / "a.txt").read_text(), "good\n")
        self.assertEqual((self.root / "dir/새 파일.txt").read_text(), "new\n")
        self.assertEqual((self.root / "bin").read_bytes(), b"\0\2\3")
        self.assertFalse((self.root / "junk").exists())
        self.assertEqual((self.root / ".env").read_text(), "keep")
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.persist("restore", "--checkpoint", "2")  # 복원 직전 자동 저장으로 되돌아가기
        self.assertEqual((self.root / "a.txt").read_text(), "bad\n")
        self.assertTrue((self.root / "junk/x.txt").exists())


if __name__ == "__main__":
    unittest.main()
