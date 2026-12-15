"""The judge's claude program: finding it when its path moves (judge.resolve_command),
the daemon's health line while it is missing, and the `check` self-test op."""

import os
import shutil
import stat
import sys
import tempfile
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "fakes"))
import daemon_harness as H  # noqa: E402
from focus import judge  # noqa: E402

GRANT60 = {"decision": "grant", "minutes": 60, "message": "Go ahead."}
OK = {"structured": {"ok": True}}
REASON = "I need to read a thread about a bug in my code."
GONE = "/nonexistent-focus-test-dir/nonesuch-focus-cli"


def cfg_with(*command):
    return types.SimpleNamespace(judge=types.SimpleNamespace(command=list(command)), user="nobody")


class ResolveCommand(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="focus-cmd-", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def program(self, *parts, mode=0o755):
        path = os.path.join(self.tmp, *parts)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(path, mode)
        return path

    def test_existing_path_is_used_as_it_is(self):
        pinned = self.program("opt", "claude")
        other = self.program("bin", "claude")
        cmd, note = judge.resolve_command(cfg_with(pinned, "--flag"), home=self.tmp,
                                          dirs=(os.path.dirname(other),))
        self.assertEqual((cmd, note), ([pinned, "--flag"], None))

    def test_gone_path_is_found_by_name(self):
        found = self.program("bin", "claude")
        cmd, note = judge.resolve_command(cfg_with("/old/place/claude", "--flag"), home=self.tmp,
                                          dirs=("/nonexistent-focus-test-dir", os.path.dirname(found)))
        self.assertEqual(cmd, [found, "--flag"])
        self.assertEqual(note, f"judge.command: /old/place/claude is gone, using {found}")

    def test_bare_name_is_looked_up_without_a_note(self):
        found = self.program("home", ".local", "bin", "claude")
        cmd, note = judge.resolve_command(cfg_with("claude"), home=os.path.join(self.tmp, "home"),
                                          dirs=("/nonexistent-focus-test-dir", "~/.local/bin"))
        self.assertEqual((cmd, note), ([found], None))

    def test_first_directory_wins(self):
        first, second = self.program("a", "claude"), self.program("b", "claude")
        cmd, _ = judge.resolve_command(cfg_with("claude"), home=self.tmp,
                                       dirs=(os.path.dirname(first), os.path.dirname(second)))
        self.assertEqual(cmd, [first])

    def test_not_a_program_is_skipped(self):
        self.program("a", "claude", mode=0o644)             # not executable
        os.makedirs(os.path.join(self.tmp, "b", "claude"))   # a directory
        good = self.program("c", "claude")
        dirs = tuple(os.path.join(self.tmp, d) for d in "abc")
        self.assertEqual(judge.resolve_command(cfg_with("claude"), home=self.tmp, dirs=dirs)[0],
                         [good])
        self.assertTrue(stat.S_ISDIR(os.stat(os.path.join(self.tmp, "b", "claude")).st_mode))

    def test_home_dirs_are_skipped_without_a_home(self):
        self.program("home", ".local", "bin", "claude")
        with self.assertRaises(judge.JudgeError):
            judge.resolve_command(cfg_with("claude"), home="", dirs=("~/.local/bin",))

    def test_nowhere(self):
        for command, needle in ((["/old/place/claude"], "/old/place/claude is gone and no 'claude'"),
                                (["claude"], "no 'claude' program was found")):
            with self.assertRaises(judge.JudgeError) as cm:
                judge.resolve_command(cfg_with(*command), home=self.tmp,
                                      dirs=(os.path.join(self.tmp, "empty"),))
            self.assertEqual(cm.exception.kind, "cannot_start")
            self.assertTrue(str(cm.exception).startswith("cannot start judge: "))
            self.assertIn(needle, str(cm.exception))

    def test_not_executable_any_more_is_said_so(self):
        pinned = self.program("opt", "claude", mode=0o644)
        found = self.program("bin", "claude")
        _, note = judge.resolve_command(cfg_with(pinned), home=self.tmp,
                                        dirs=(os.path.dirname(found),))
        self.assertEqual(note, f"judge.command: {pinned} is not an executable file, using {found}")
        with self.assertRaises(judge.JudgeError) as cm:
            judge.resolve_command(cfg_with(pinned), home=self.tmp, dirs=())
        self.assertIn(f"{pinned} is not an executable file and no 'claude'", str(cm.exception))

    def test_no_program_name(self):
        with self.assertRaises(judge.JudgeError) as cm:
            judge.resolve_command(cfg_with("/nonexistent-focus-test-dir/"), home=self.tmp)
        self.assertEqual(cm.exception.kind, "cannot_start")
        self.assertIn("names no program", str(cm.exception))

    def test_in_home(self):
        self.assertTrue(judge.in_home("/home/t/.local/bin/claude", "/home/t"))
        self.assertTrue(judge.in_home("/home/t/.local/bin/claude", "/home/t/"))
        for path, home in (("/usr/bin/claude", "/home/t"), ("/home/tom/bin/claude", "/home/t"),
                           ("/home/t/bin/claude", None), ("/home/t/bin/claude", "")):
            self.assertFalse(judge.in_home(path, home), (path, home))

    def test_real_search_dirs_start_with_root_owned_places(self):
        self.assertEqual(judge.SEARCH_DIRS[:3], ("/usr/local/bin", "/usr/bin", "/bin"))
        self.assertTrue(all(d.startswith(("/", "~/")) for d in judge.SEARCH_DIRS))


class Base(unittest.TestCase):
    def daemon(self, *responses, start=True, **kw):
        d = H.Daemon(responses=list(responses) or None, **kw)
        self.addCleanup(d.cleanup)
        return d.start() if start else d

    def health(self, d):
        return d.request({"op": "status"})["health"]

    def unlock(self, d):
        return d.request({"op": "unlock", "group": "reddit", "reason": REASON})


class Check(Base):
    def test_pass(self):
        d = self.daemon(OK)
        r = d.request({"op": "check"})
        self.assertEqual(r["ok"], True)
        c = r["check"]
        self.assertEqual((c["passed"], c["error"], c["command"]), (True, None, sys.executable))
        self.assertNotIn("cached", c)
        self.assertEqual(self.health(d), [])
        call = d.judge_calls()[0]
        self.assertIn("Self-test", call["stdin"])
        self.assertEqual(call["argv"][call["argv"].index("--tools") + 1], "")
        # no rate-limit slot, no session, nothing unlocked
        st = d.request({"op": "status"})
        self.assertEqual((st["judge_calls_last_hour"], st["unlocks"]), (0, []))
        self.assertEqual(d.events("judge_error"), [])

    def test_repeat_within_a_minute_reuses_the_result(self):
        d = self.daemon(OK)
        first = d.request({"op": "check"})["check"]
        again = d.request({"op": "check"})["check"]
        self.assertEqual(again, {**first, "cached": True})
        self.assertEqual(len(d.judge_calls()), 1)

    def test_failure_is_a_health_line_until_the_judge_answers(self):
        d = self.daemon({"exit": 3}, GRANT60)
        c = d.request({"op": "check"})["check"]
        self.assertEqual(c["passed"], False)
        self.assertIn("exited with 3", c["error"])
        health = self.health(d)
        self.assertEqual(len(health), 1)
        self.assertTrue(health[0].startswith("judge: self-test failed: "), health)
        event = d.events("judge_error")[-1]
        self.assertEqual(event["check"], True)
        self.assertIn("exited with 3", event["error"])
        self.assertEqual(self.unlock(d)["decision"], "grant")
        self.assertEqual(self.health(d), [])

    def test_wrong_answer_fails(self):
        d = self.daemon({"structured": {"ok": False}})
        c = d.request({"op": "check"})["check"]
        self.assertEqual(c["passed"], False)
        self.assertIn("unexpected answer", c["error"])

    def test_one_check_at_a_time(self):
        import threading
        d = self.daemon({"sleep": 2, "structured": {"ok": True}})
        got = {}
        t = threading.Thread(target=lambda: got.update(d.request({"op": "check"})))
        t.start()
        d.wait_for(lambda: len(d.judge_calls()) == 1)
        r = d.request({"op": "check"})
        self.assertEqual((r["ok"], r["error"]), (False, "check_running"))
        self.assertEqual(d.request({"op": "status"})["ok"], True)   # the daemon stays responsive
        t.join(15)
        self.assertEqual(got["check"]["passed"], True)
        self.assertEqual(len(d.judge_calls()), 1)

    def test_program_that_is_there_but_will_not_start(self):
        d = self.daemon(OK, start=False)
        broken = os.path.join(d.root, "claude")
        with open(broken, "w") as f:
            f.write("#!/nonexistent-focus-test-dir/interpreter\n")
        os.chmod(broken, 0o755)
        d.write_config(d.config_text().replace(f'command = ["{sys.executable}"',
                                               f'command = ["{broken}"'))
        d.start()
        self.assertEqual(self.health(d), [])               # the file is there: looks fine
        c = d.request({"op": "check"})["check"]
        self.assertEqual((c["passed"], c["command"]), (False, broken))
        self.assertIn("cannot start judge", c["error"])
        health = self.health(d)
        self.assertEqual(len(health), 1)
        self.assertTrue(health[0].startswith("judge: self-test failed: cannot start judge"), health)
        self.assertNotIn("cached", d.request({"op": "check"})["check"])   # nothing was called

    def test_not_logged_in(self):
        d = self.daemon({"raw": '{"type": "result", "is_error": true, '
                                '"result": "Not logged in · Please run /login"}'})
        c = d.request({"op": "check"})["check"]
        self.assertEqual(c["passed"], False)
        self.assertEqual(self.health(d), ["judge: not logged in"])


class MissingProgram(Base):
    def config(self, d, program):
        return d.config_text().replace(f'command = ["{sys.executable}"', f'command = ["{program}"')

    def test_health_line_unlock_error_and_recovery(self):
        d = self.daemon(GRANT60, OK, start=False)
        good = d.config_text()
        bad = self.config(d, GONE)
        self.assertNotEqual(good, bad)
        d.write_config(bad)
        d.start()
        want = (f"judge: {GONE} is gone and no 'nonesuch-focus-cli' program was found in the "
                "usual places (set judge.command in the config)")
        self.assertEqual(self.health(d), [want])          # before anyone asks for an unlock
        r = self.unlock(d)
        self.assertEqual(r["decision"], "error")
        self.assertIn("is gone and no 'nonesuch-focus-cli' program", r["message"])
        self.assertNotIn("Try again later", r["message"])
        c = d.request({"op": "check"})["check"]
        self.assertEqual((c["passed"], c["command"]), (False, GONE))
        self.assertEqual(self.health(d), [want])
        d.write_config(good)                               # fixing the config heals it
        d.wait_for(lambda: self.health(d) == [])
        self.assertEqual(self.unlock(d)["decision"], "grant")
        c = d.request({"op": "check"})["check"]            # a fresh check, not the old failure
        self.assertEqual(c["passed"], True)
        self.assertNotIn("cached", c)

    def test_moved_program_is_found_and_logged_once(self):
        name = "python3"
        found = next((os.path.join(p, name) for p in ("/usr/local/bin", "/usr/bin", "/bin")
                      if os.access(os.path.join(p, name), os.X_OK)), None)
        if not found:
            self.skipTest("no system python3")
        d = self.daemon(GRANT60, start=False)
        moved = f"/nonexistent-focus-test-dir/{name}"
        d.write_config(self.config(d, moved))
        d.start()
        self.assertEqual(self.health(d), [])               # it works, so no warning
        self.assertEqual(self.unlock(d)["decision"], "grant")
        notes = [e["error"] for e in d.events("config_error")]
        self.assertEqual(notes, [f"judge.command: {moved} is gone, using {found}"])
        d.send(__import__("signal").SIGHUP)                # a reload doesn't log it again
        d.wait_event("config_reload")
        self.assertEqual(len(d.events("config_error")), 1)


if __name__ == "__main__":
    unittest.main()
