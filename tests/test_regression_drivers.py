"""회귀 테스트 — 워치독·병렬·검토."""
import json
import os
import signal
import subprocess
import sys
import time
import unittest

from helpers import ENV, PARALLEL, PERSIST, REVIEW, WATCHDOG, Project, run

import agents


def alive(pattern):
    return run(["pgrep", "-f", pattern], "/").stdout.split()


class WatchdogCase(Project):
    def wd(self, command, *extra):
        return [sys.executable, str(WATCHDOG), "--project", str(self.root), "--command", command,
                "--poll-seconds", "0.2", "--backoff-seconds", "0", *extra]

    def script(self, body):
        p = self.root.parent / "agent.sh"
        p.write_text(f'#!/bin/bash\nP="{sys.executable} {PERSIST}"\n{body}\n')
        return f"bash '{p}'"

    def test_agent_gets_time_to_report_after_done(self):
        self.init("test -f ok")
        r = run(self.wd(self.script("touch ok; $P gate >/dev/null; sleep 1.5; echo 보고 > report.txt")), self.root)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertTrue((self.root / "report.txt").exists())

    def test_custom_command_receives_the_prompt(self):
        self.init("test -f ok")
        r = run(self.wd(self.script('printf %s "$1" > prompt.txt; touch ok; $P gate >/dev/null') + " {prompt}"), self.root)
        self.assertEqual(r.returncode, 0, r.stdout)
        got = (self.root / "prompt.txt").read_text()
        self.assertIn("persisto", got)
        self.assertNotIn("{prompt}", got)

    def test_agent_is_stopped_after_grace(self):
        self.init("test -f ok")
        t = time.time()
        r = run(self.wd(self.script("touch ok; $P gate >/dev/null; sleep 62.5"), "--grace-seconds", "1"), self.root)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertLess(time.time() - t, 20)
        self.assertEqual(alive("^sleep 62.5"), [])

    def test_success_on_last_launch_is_success(self):
        self.init("test -f ok")
        r = run(self.wd(self.script("touch ok; $P gate"), "--max-relaunches", "0"), self.root)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertNotIn("상한", r.stdout)

    def test_signals_take_the_agent_down_too(self):
        self.init()
        for sig, secs in ((signal.SIGINT, "63.5"), (signal.SIGTERM, "64.5")):
            with self.subTest(sig):
                p = subprocess.Popen(self.wd(self.script(f"sleep {secs} & sleep {secs}")), env=ENV,
                                     stdout=subprocess.PIPE, text=True)
                p.stdout.readline()
                for _ in range(50):
                    if len(alive(f"^sleep {secs}")) == 2:
                        break
                    time.sleep(0.1)
                p.send_signal(sig)
                p.communicate(timeout=30)
                self.assertEqual(alive(f"^sleep {secs}"), [])
                self.assertEqual(self.state()["status"], "active")

    def test_orphan_of_killed_watchdog_is_cleaned_next_time(self):
        self.init()
        p = subprocess.Popen(self.wd("sleep 65.5"), env=ENV, stdout=subprocess.PIPE, text=True)
        p.stdout.readline()
        for _ in range(50):
            if "agent_pid" in (self.root / ".persist/watchdog.lock").read_text():
                break
            time.sleep(0.1)
        p.kill()
        p.communicate()
        self.assertEqual(len(alive("^sleep 65.5")), 1)
        r = run(self.wd("true", "--max-relaunches", "0"), self.root)
        self.assertIn("이전 워치독이 남긴", r.stdout)
        self.assertEqual(alive("^sleep 65.5"), [])

    def test_idle_relaunches_stop_early(self):
        self.init()
        r = run(self.wd("true", "--max-idle-relaunches", "2"), self.root)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stdout.count("에이전트 실행"), 2)

    def test_sleep_extends_deadline(self):
        """맥이 1시간 잠든 상황: 전체 시계만 3600초 앞서 간다."""
        import watchdog
        self.init()
        before = self.state()["deadline"]
        total, awake = [0.0], [0.0]
        w = watchdog.Watchdog(watchdog.parse_args(["--command", "true"]), self.root, None)
        w.meter = agents.SleepMeter(120, (lambda: total[0], lambda: awake[0]))
        total[0], awake[0] = 30.0, 30.0
        w.compensate_sleep()
        self.assertEqual(self.state()["deadline"], before)
        total[0], awake[0] = 3660.0, 60.0
        w.compensate_sleep()
        from datetime import datetime
        gap = datetime.fromisoformat(self.state()["deadline"]) - datetime.fromisoformat(before)
        self.assertEqual(gap.total_seconds(), 3600)

    @unittest.skipUnless(sys.platform == "darwin", "맥 전용")
    def test_mac_uses_a_clock_that_counts_sleep(self):
        total, awake = agents._clocks()
        self.assertAlmostEqual(total(), time.clock_gettime(time.CLOCK_MONOTONIC), delta=1)
        # monotonic은 잠든 동안 멈추는 시계다. 둘의 차이가 곧 잠든 시간이다
        self.assertIs(awake, time.monotonic)
        self.assertEqual(time.get_clock_info("monotonic").implementation, "mach_absolute_time()")

    def test_headless_usage_reaches_quota_cap(self):
        """헤드리스 출력의 한도 사용률이 상한 판정까지 이어진다."""
        import watchdog
        self.init("false", "--quota-cap-percent", "60", "--quota-start-percent", "10")
        self.patch_state(quota=dict(self.state()["quota"], updated_at="2020-01-01T00:00:00+00:00"))
        event = json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "unifiedWindows": {
            "five_hour": {"utilization": 0.61, "resetsAt": 1798656000}}}})
        w = watchdog.Watchdog(watchdog.parse_args(["--agent", "claude"]), self.root, None)
        log = self.root / ".persist/agent-output.log"
        log.write_text("시작\n" + event)  # 줄이 아직 끝나지 않았다
        w.record_usage()
        self.assertEqual(self.decide()["decision"], "continue")
        with log.open("a") as f:
            f.write("\n")
        w.record_usage()
        self.assertIn("한도 예산", self.decide()["reason"])

    def test_short_sleeps_add_up(self):
        total, awake = [0.0], [0.0]
        m = agents.SleepMeter(100, (lambda: total[0], lambda: awake[0]))
        got = []
        for _ in range(4):
            total[0] += 40
            awake[0] += 10
            got.append(m.take())
        self.assertEqual(got, [0, 0, 0, 120])


class AgentCase(unittest.TestCase):
    def test_rate_limit_is_not_guessed_from_ordinary_text(self):
        for text in ("한도 예산: 정상, 테스트 14290개", "quota 모듈 수정", "handles HTTP 429 well"):
            self.assertEqual(agents.rate_limited(None, text, 0), (False, None))
        self.assertFalse(agents.rate_limited(None, "테스트 14290개 실패, 한도 예산", 1)[0])
        self.assertTrue(agents.rate_limited("codex", "Error: usage limit reached", 1)[0])

    def test_claude_rate_limit_event(self):
        def line(**e):
            return json.dumps(e)
        rejected = line(type="rate_limit_event", rate_limit_info={"status": "rejected", "resetsAt": 123})
        fine = line(type="rate_limit_event", rate_limit_info={"status": "allowed", "resetsAt": 123})
        self.assertEqual(agents.rate_limited("claude", rejected, 1), (True, 123))
        self.assertEqual(agents.rate_limited("claude", fine + "\nusage limit reached", 0), (False, None))
        self.assertEqual(agents.rate_limited("claude", rejected + "\n" + line(type="result", is_error=False), 0),
                         (False, None))

    def test_commands(self):
        first = agents.build_command("claude", "이어서", "id1", skill=True)
        self.assertTrue(first[2].startswith("/persisto "))
        self.assertIn("--session-id", first)
        again = agents.build_command("claude", "이어서", "id1", resume=True)
        self.assertEqual(again[again.index("--resume") + 1], "id1")
        self.assertNotIn("--continue", again)
        self.assertNotIn("--full-auto", agents.build_command("codex", "x"))
        self.assertIn("Bash(git push *)", first[first.index("--settings") + 1])

    def test_antigravity_command(self):
        cmd = agents.build_command("antigravity", "이어서", extra=["--model", "m"])
        self.assertEqual(cmd[-2:], ["-p", "이어서"])
        self.assertIn("--sandbox", cmd)
        self.assertEqual(cmd[cmd.index("--model") + 1], "m")

    def test_prompt_is_quoted(self):
        import shlex
        for form in ("{prompt}", "'{prompt}'", '"{prompt}"'):
            self.assertEqual(shlex.split(agents.fill_prompt(f"run {form} end", "it's; $(rm x)")),
                             ["run", "it's; $(rm x)", "end"])


class ParallelCase(Project):
    def go(self, body, *extra):
        p = self.root.parent / "fake.sh"
        p.write_text("#!/bin/bash\n" + body + "\n")
        r = run([sys.executable, PARALLEL, "--project", self.root, "--command", f"bash '{p}' {{prompt}}",
                 *extra], self.root)
        latest = self.root / ".persist/parallel/latest"
        out = latest.parent / latest.read_text().strip() if latest.exists() else None
        return r, out, json.loads((out / "results.json").read_text()) if out else None

    def test_committed_work_is_in_the_patch_even_after_cleanup(self):
        self.init("test -f done.txt")
        r, out, res = self.go("echo 한글 > done.txt; git add -A; git commit -qm work; echo more > extra.txt",
                              "--count", "2", "--cleanup")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(sorted(res[0]["changed_files"]), ["done.txt", "extra.txt"])
        self.git("apply", str(out / "winner.patch"))
        self.assertEqual((self.root / "done.txt").read_text(), "한글\n")
        self.assertEqual(self.git("branch", "--format=%(refname:short)").split(), ["main"])

    def test_starts_from_uncommitted_work(self):
        self.init("test -f wip.txt && test -f done.txt")
        self.write("wip.txt", "wip")
        r, out, res = self.go("touch done.txt; echo x > done.txt", "--count", "1")
        self.assertTrue(res[0]["gate_passed"], r.stdout + r.stderr)
        self.assertEqual(res[0]["changed_files"], ["done.txt"])
        self.assertIn("wip.txt", self.git("status", "--porcelain"))

    def test_second_run_keeps_the_first(self):
        self.init("test -f done.txt")
        first = self.go("echo 1 > done.txt; git add -A; git commit -qm w", "--count", "1")[2]
        self.go("echo 2 > done.txt", "--count", "1")
        self.assertEqual(self.git("show", first[0]["branch"] + ":done.txt"), "1\n")

    def test_no_gate_is_refused(self):
        self.persist("init", "--task", "t")
        r, _, _ = self.go("true", "--count", "1")
        self.assertEqual(r.returncode, 2)

    def test_link_setup_and_failure_isolation(self):
        self.write(".gitignore", ".persist/\nnode_modules\n")
        self.commit()
        self.write("node_modules/dep", "x")
        self.init("test -f node_modules/dep && test -f done.txt")
        r, _, res = self.go("touch done.txt; echo x > done.txt", "--count", "2", "--link", "node_modules",
                            "--setup-command", 'case "$PWD" in *attempt-1) exit 1;; esac')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([x["idx"] for x in res], [2, 1])
        self.assertIn("준비 명령 실패", res[1]["error"])


class ReviewCase(Project):
    def review(self):
        run([sys.executable, REVIEW, "--project", self.root], self.root)
        return (self.root / ".persist/REVIEW.md").read_text()

    def test_sees_new_and_committed_files(self):
        self.init("test -f new.py")
        self.write("new.py", 'API_KEY = "abcdefgh12345678"\n')
        self.write("한글.txt", "x")
        for committed in (False, True):
            with self.subTest(committed=committed):
                if committed:
                    self.commit()
                text = self.review()
                self.assertIn("변경 파일 2개", text)
                self.assertIn("한글.txt", text)
                self.assertRegex(text, "하드코딩된 비밀.*new.py")

    def test_secret_shapes(self):
        self.init("test -f k.txt")
        self.write("k.txt", "sk-ant-api03-" + "A" * 30 + "\nsk-proj-" + "b" * 30 + "\n")
        self.write("cfg/.env", "X=1")
        text = self.review()
        self.assertIn("API 키로 보이는", text)
        self.assertIn("cfg/.env", text)

    def test_changed_tests_are_reported_after_commit(self):
        self.write("tests/test_a.py", "assert False\n")
        self.commit()
        self.init("python3 tests/test_a.py")
        self.write("tests/test_a.py", "\n")
        self.commit()
        self.assertIn("tests/test_a.py", self.review())


if __name__ == "__main__":
    unittest.main()
