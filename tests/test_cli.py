"""Tests for focus/cli.py against a fake focusd socket server (§7, §9)."""

import copy
import io
import json
import os
import shutil
import socketserver
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from focus import cli  # noqa: E402

# Thu 05 Nov 2026 17:33:20 UTC; the tests run with TZ=UTC.
NOW = 1793900000.0
DAY_START = 1793851200.0          # 04:00 that day
_OLD_TZ = None


def setUpModule():
    global _OLD_TZ
    _OLD_TZ = os.environ.get("TZ")
    os.environ["TZ"] = "UTC"
    time.tzset()


def tearDownModule():
    if _OLD_TZ is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = _OLD_TZ
    time.tzset()


def group(gid, label, **kw):
    g = {"id": gid, "label": label, "enabled": True, "unlockable": True, "locked": True,
         "unlocked_until": None, "used_today_min": 0, "daily_minutes": 40, "max_minutes": 20,
         "webapp_classes": [], "hosts_count": 0,
         "url_block": [gid + ".com"], "url_allow": [], "title_patterns": []}
    g.update(kw)
    return g


def make_status(**kw):
    st = {
        "ok": True, "version": "0.1.0", "mode": "light", "now": NOW, "started": NOW - 10000,
        "day_start": DAY_START,
        "groups": [
            group("youtube", "YouTube", used_today_min=15,
                  webapp_classes=["^chrome-(www\\.)?youtube\\.com__"],
                  url_block=["youtube.com", "youtu.be"],
                  url_allow=["music.youtube.com", "youtube.com/embed"]),
            group("reddit", "Reddit", locked=False, unlocked_until=NOW + 751, used_today_min=20),
            group("x", "X", used_today_min=40),
            group("porn", "Porn", unlockable=False, hosts_count=71234, url_block=[]),
            group("news", "News", enabled=False),
        ],
        "unlocks": [{"group": "reddit", "label": "Reddit", "since": NOW - 449, "until": NOW + 751,
                     "minutes": 20, "reason": "mod queue"}],
        "lists": {"porn": {"entries": 71234, "updated": NOW - 100000}},
        "judge_calls_last_hour": 2,
        "penalties": [],
        "watch": {"mode": "observe", "title_interval_seconds": 60, "last_seen": NOW - 40,
                  "last": {"t": NOW - 40, "verdict": "working", "app": "foot",
                           "title": "~/code", "source": "title"},
                  "flags_today": 3},
    }
    st.update(kw)
    return st


PENALTY = {"id": "p1a2b3c4", "since": NOW - 13 * 60 - 20, "until": NOW + 1430,
           "domain": "news.ycombinator.com", "app": "Hacker News",
           "title": "Hacker News - Vivaldi", "description": "HN front page",
           "source": "title", "reason": "distraction"}


class FakeDaemon:
    """A focusd stand-in: one JSON request per connection, canned replies."""

    def __init__(self, path):
        self.path = path
        self.requests = []
        self.routes = {}         # op -> dict | list (consumed in order) | callable | bytes
        self.release = threading.Event()
        fake = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                line = self.rfile.readline(65536)
                try:
                    req = json.loads(line)
                except ValueError:
                    req = {"_raw": line}
                fake.requests.append(req)
                resp = fake.reply(req)
                if resp is None:
                    return
                if isinstance(resp, bytes):
                    self.wfile.write(resp)
                else:
                    self.wfile.write((json.dumps(resp) + "\n").encode())

        class Server(socketserver.ThreadingUnixStreamServer):
            daemon_threads = True
            block_on_close = False

        self.server = Server(path, Handler)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def reply(self, req):
        op = req.get("op")
        route = self.routes.get(op)
        if route is None:
            if op == "status":
                return make_status()
            return {"ok": False, "error": "unknown_op", "message": "no canned reply"}
        if isinstance(route, list):
            route = route.pop(0) if len(route) > 1 else route[0]
        if callable(route):
            return route(req)
        return copy.deepcopy(route)

    def ops(self):
        return [r.get("op") for r in self.requests]

    def last(self, op):
        return [r for r in self.requests if r.get("op") == op][-1]

    def close(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()


class FakeIn(io.StringIO):
    def __init__(self, text="", tty=False):
        super().__init__(text)
        self._tty = tty

    def isatty(self):
        return self._tty


class FakeOut(io.StringIO):
    def __init__(self, tty=False):
        super().__init__()
        self._tty = tty

    def isatty(self):
        return self._tty


class KeyboardInterruptIn(FakeIn):
    def readline(self, *a):
        raise KeyboardInterrupt


class CliTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="focus-cli-", dir="/tmp")
        self.sock = os.path.join(self.tmp, "focusd.sock")
        self.daemon = FakeDaemon(self.sock)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(self.daemon.close)

    def run_cli(self, *argv, stdin="", tty_in=False, tty_out=False, env=None, stdin_obj=None):
        environ = {"FOCUS_SOCKET": self.sock, "COLUMNS": "80"}
        environ.update(env or {})
        out, errs = FakeOut(tty_out), FakeOut(False)
        sin = stdin_obj if stdin_obj is not None else FakeIn(stdin, tty_in)
        with mock.patch.dict(os.environ, environ), \
                mock.patch.object(cli, "_now", lambda: NOW), \
                mock.patch.object(sys, "stdin", sin), \
                mock.patch.object(sys, "stdout", out), \
                mock.patch.object(sys, "stderr", errs):
            for k in ("NO_COLOR", "FOCUS_ROOT"):
                if k not in environ:
                    os.environ.pop(k, None)
            try:
                cli.main(list(argv))
                code = None
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), errs.getvalue()


# --------------------------------------------------------------------------


class TestSocketPath(unittest.TestCase):
    def test_default_override_and_root(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(cli.socket_path(), "/run/focusd/focusd.sock")
        with mock.patch.dict(os.environ, {"FOCUS_ROOT": "/tmp/fr"}, clear=True):
            self.assertEqual(cli.socket_path(), "/tmp/fr/run/focusd/focusd.sock")
        with mock.patch.dict(os.environ, {"FOCUS_ROOT": "/tmp/fr", "FOCUS_SOCKET": "/x.sock"},
                             clear=True):
            self.assertEqual(cli.socket_path(), "/x.sock")


class TestFormatting(unittest.TestCase):
    def setUp(self):
        setUpModule()

    def test_time_helpers(self):
        self.assertEqual(cli.clock(NOW, NOW), "17:33")
        self.assertEqual(cli.clock(DAY_START + 86400, NOW), "tomorrow 04:00")
        self.assertEqual(cli.mmss(751), "12:31")
        self.assertEqual(cli.mmss(3723), "1:02:03")
        self.assertEqual(cli.mmss(-5), "0:00")
        self.assertEqual(cli.minutes_text(1430), "24 min")
        self.assertEqual(cli.minutes_text(10), "1 min")
        self.assertEqual(cli.ago(40), "40 s ago")
        self.assertEqual(cli.ago(14 * 60), "14 min ago")


class TestStatus(CliTestCase):
    def test_human_view(self):
        self.daemon.routes["status"] = make_status(penalties=[PENALTY])
        code, out, err = self.run_cli()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.daemon.ops(), ["status"])
        self.assertIn("Unlocked  Reddit  12:31 left · until 17:45", out)
        self.assertIn("Locked    YouTube, X, Porn", out)
        self.assertIn("Off       News", out)
        self.assertIn("Today     YouTube 15/40 min · Reddit 20/40 min", out)
        self.assertIn("Penalty   Hacker News  23:50 left · appeal: focus appeal", out)
        self.assertIn("Monitor   observe · 3 flags today", out)
        self.assertNotIn("\033[", out)

    def test_status_subcommand_same_as_bare(self):
        self.assertEqual(self.run_cli("status")[1], self.run_cli()[1])

    def test_monitor_not_reporting(self):
        st = make_status()
        st["watch"]["last_seen"] = NOW - 181
        self.daemon.routes["status"] = st
        code, out, _ = self.run_cli("status")
        self.assertEqual(code, 0)
        self.assertIn("Monitor   observe · not reporting", out)

    def test_monitor_off_not_shown(self):
        st = make_status()
        st["watch"]["mode"] = "off"
        self.daemon.routes["status"] = st
        self.assertNotIn("Monitor", self.run_cli()[1])

    def test_json_is_verbatim(self):
        raw = '{"ok": true,  "version":"0.1.0", "groups": [], "z": "\\u00e9"}'
        self.daemon.routes["status"] = (raw + "\n").encode()
        code, out, err = self.run_cli("status", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(out, raw + "\n")
        self.assertEqual(err, "")

    def test_json_shortcut(self):
        code, out, _ = self.run_cli("--json")
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["ok"])

    def test_json_daemon_error_exit_1(self):
        self.daemon.routes["status"] = {"ok": False, "error": "forbidden", "message": "uid 1001"}
        code, out, _ = self.run_cli("status", "--json")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["error"], "forbidden")

    def test_human_daemon_error(self):
        self.daemon.routes["status"] = {"ok": False, "error": "forbidden", "message": "uid 1001"}
        code, out, err = self.run_cli()
        self.assertEqual(code, 1)
        self.assertIn("forbidden", err)

    def test_colour_only_on_tty(self):
        code, out, _ = self.run_cli(tty_out=True)
        self.assertEqual(code, 0)
        self.assertIn("\033[", out)
        _, out, _ = self.run_cli(tty_out=True, env={"NO_COLOR": "1"})
        self.assertNotIn("\033[", out)


class TestUnreachable(CliTestCase):
    def setUp(self):
        super().setUp()
        self.daemon.close()
        os.unlink(self.sock)

    def test_status_json(self):
        code, out, err = self.run_cli("status", "--json")
        self.assertEqual(code, 3)
        self.assertEqual(out, '{"ok":false,"error":"daemon_unreachable"}\n')
        self.assertIn("no socket", err)

    def test_human_commands_exit_3(self):
        for argv in (["status"], ["unlock", "youtube", "need", "it"], ["lock"], ["log"],
                     ["groups"], ["appeal", "it was work"], ["watch"], ["scroll", "15"],
                     ["scroll", "stop"]):
            code, out, err = self.run_cli(*argv)
            self.assertEqual(code, 3, argv)
            self.assertIn("can't reach focusd", err)
            self.assertEqual(out, "")

    def test_other_json_commands(self):
        for argv in (["log", "--json"], ["watch", "--json"]):
            code, out, _ = self.run_cli(*argv)
            self.assertEqual(code, 3)
            self.assertEqual(json.loads(out), {"ok": False, "error": "daemon_unreachable"})

    def test_connection_refused(self):
        open(self.sock, "w").close()          # a dead socket path
        code, out, err = self.run_cli("status", "--json")
        self.assertEqual(code, 3)
        self.assertIn("daemon_unreachable", out)


class TestBrokenDaemon(CliTestCase):
    def test_timeout(self):
        def hang(req):
            self.daemon.release.wait(5)
            return None
        self.daemon.routes["status"] = hang
        with mock.patch.object(cli, "REQUEST_TIMEOUT", 0.3):
            code, out, err = self.run_cli("status", "--json")
        self.assertEqual(code, 3)
        self.assertIn("daemon_unreachable", out)
        self.assertIn("no answer", err)

    def test_garbage(self):
        self.daemon.routes["status"] = b"not json\n"
        code, _, err = self.run_cli()
        self.assertEqual(code, 3)
        self.assertIn("invalid response", err)

    def test_closed_without_reply(self):
        self.daemon.routes["status"] = lambda req: None
        code, _, err = self.run_cli()
        self.assertEqual(code, 3)
        self.assertIn("empty response", err)


GRANT = {"ok": True, "session": "ab12cd34ef56ab78", "decision": "grant",
         "message": "Fine, one lecture.", "granted_minutes": 15, "until": NOW + 900}
DENY = {"ok": True, "session": "ab12cd34ef56ab78", "decision": "deny",
        "message": "Watch it tonight."}
ASK = {"ok": True, "session": "ab12cd34ef56ab78", "decision": "ask",
       "message": "Which lecture, and why now?"}


class TestUnlock(CliTestCase):
    def test_grant_with_args(self):
        self.daemon.routes["unlock"] = GRANT
        code, out, err = self.run_cli("unlock", "youtube", "-m", "15", "lecture", "video")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.daemon.last("unlock"),
                         {"op": "unlock", "group": "youtube", "reason": "lecture video",
                          "minutes": 15})
        self.assertIn("Asking the judge…", out)
        self.assertIn("Judge: Fine, one lecture.", out)
        self.assertIn("YouTube unlocked for 15 min (until 17:48).", out)

    def test_minutes_anywhere_and_label_lookup(self):
        self.daemon.routes["unlock"] = GRANT
        code, _, _ = self.run_cli("unlock", "YouTube", "lecture", "-m", "10", "video")
        self.assertEqual(code, 0)
        self.assertEqual(self.daemon.last("unlock"),
                         {"op": "unlock", "group": "youtube", "reason": "lecture video",
                          "minutes": 10})

    def test_no_minutes_field_when_not_given(self):
        self.daemon.routes["unlock"] = GRANT
        self.run_cli("unlock", "youtube", "lecture video")
        self.assertNotIn("minutes", self.daemon.last("unlock"))

    def test_extend_wording(self):
        self.daemon.routes["unlock"] = dict(GRANT, until=NOW + 751 + 900)
        code, out, _ = self.run_cli("unlock", "reddit", "one more thread")
        self.assertEqual(code, 0)
        self.assertIn("Reddit extended by 15 min (until 18:00).", out)

    def test_deny(self):
        self.daemon.routes["unlock"] = DENY
        code, out, _ = self.run_cli("unlock", "youtube", "just bored")
        self.assertEqual(code, 1)
        self.assertIn("Judge: Watch it tonight.", out)
        self.assertIn("Denied.", out)
        self.assertNotIn("ask again", out)

    def test_ask_loop(self):
        self.daemon.routes["unlock"] = ASK
        self.daemon.routes["reply"] = [dict(ASK, message="Is it due tomorrow?"), GRANT]
        code, out, err = self.run_cli("unlock", "youtube", "a lecture",
                                      stdin="Linear algebra, lecture 7\n\nyes\n", tty_in=True)
        self.assertEqual(code, 0, err)
        replies = [r for r in self.daemon.requests if r["op"] == "reply"]
        self.assertEqual(replies, [
            {"op": "reply", "session": "ab12cd34ef56ab78", "answer": "Linear algebra, lecture 7"},
            {"op": "reply", "session": "ab12cd34ef56ab78", "answer": "yes"},
        ])
        self.assertIn("Judge: Which lecture, and why now?", out)
        self.assertIn("Judge: Is it due tomorrow?", out)
        self.assertIn("(a few words, please", out)   # the empty answer was re-asked
        self.assertEqual(out.count("Asking the judge…"), 3)
        self.assertIn("YouTube unlocked for 15 min", out)

    def test_ask_without_tty_is_usage_error(self):
        self.daemon.routes["unlock"] = ASK
        code, out, err = self.run_cli("unlock", "youtube", "a lecture")
        self.assertEqual(code, 2)
        self.assertIn("Which lecture, and why now?", out)
        self.assertIn("not a terminal", err)
        self.assertNotIn("reply", self.daemon.ops())

    def test_refused_rate_limit(self):
        self.daemon.routes["unlock"] = {"ok": True, "session": "s1", "decision": "refused",
                                        "message": "rate limit", "rule": "rate_limit",
                                        "retry_after": NOW + 1200}
        code, out, _ = self.run_cli("unlock", "youtube", "lecture video")
        self.assertEqual(code, 1)
        self.assertIn("Too many judge calls in the last hour. Try again at 17:53.", out)

    def test_refused_budget_from_daemon(self):
        self.daemon.routes["unlock"] = {"ok": True, "decision": "refused", "message": "",
                                        "rule": "budget", "retry_after": DAY_START + 86400}
        code, out, _ = self.run_cli("unlock", "youtube", "lecture video")
        self.assertEqual(code, 1)
        self.assertIn("Not enough YouTube time left today. It resets at tomorrow 04:00.", out)

    def test_judge_error(self):
        self.daemon.routes["unlock"] = {"ok": True, "session": "s1", "decision": "error",
                                        "message": "judge timed out"}
        code, out, _ = self.run_cli("unlock", "youtube", "lecture video")
        self.assertEqual(code, 1)
        self.assertIn("No decision from the judge. Nothing changed", out)
        self.assertIn("  judge timed out", out)

    def test_daemon_error_response(self):
        self.daemon.routes["unlock"] = ASK
        self.daemon.routes["reply"] = {"ok": False, "error": "unknown_session",
                                       "message": "expired"}
        code, _, err = self.run_cli("unlock", "youtube", "lecture", stdin="lecture 7\n",
                                    tty_in=True)
        self.assertEqual(code, 1)
        self.assertIn("expired", err)

    def test_pick_group_and_prompt(self):
        self.daemon.routes["unlock"] = GRANT
        code, out, err = self.run_cli("unlock", stdin="5\n1\n\nlecture 7 for the exam\n",
                                      tty_in=True)
        self.assertEqual(code, 0, err)
        menu = out.split("Unlock which group?")[1].split("Why do you need")[0]
        self.assertIn("1) YouTube ", menu)
        self.assertIn("2) Reddit (unlocked, 13 min left — extend)", menu)
        self.assertNotIn("3)", menu)             # X has no time left: listed, not numbered
        self.assertRegex(menu, r"\n {5}X +no time left today")
        for hidden in ("Porn", "News"):          # not unlockable / disabled
            self.assertNotIn(hidden, menu)
        self.assertIn("(type a number from the list", out)
        self.assertIn("Why do you need YouTube right now?", out)
        self.assertEqual(self.daemon.last("unlock")["reason"], "lecture 7 for the exam")
        self.assertEqual(self.daemon.last("unlock")["group"], "youtube")

    def test_pick_unlocked_group_extends(self):
        self.daemon.routes["unlock"] = dict(GRANT, until=NOW + 751 + 900)
        code, out, err = self.run_cli("unlock", stdin="2\none more thread\n", tty_in=True)
        self.assertEqual(code, 0, err)
        self.assertIn("Why do you need Reddit right now?", out)
        self.assertEqual(self.daemon.last("unlock")["group"], "reddit")
        self.assertIn("Reddit extended by 15 min (until 18:00).", out)

    def test_pick_by_name(self):
        self.daemon.routes["unlock"] = GRANT
        code, _, _ = self.run_cli("unlock", stdin="youtube\nlecture 7\n", tty_in=True)
        self.assertEqual(code, 0)

    def test_nothing_to_pick(self):
        st = make_status()
        st["groups"][0]["used_today_min"] = 40
        st["groups"][1]["used_today_min"] = 40
        self.daemon.routes["status"] = st
        code, out, _ = self.run_cli("unlock", tty_in=True)
        self.assertEqual(code, 1)
        self.assertIn("Nothing can be unlocked right now.", out)
        self.assertIn("No YouTube time left today (40 of 40 min used). It resets at tomorrow 04:00.",
                      out)

    def test_no_group_without_tty(self):
        code, _, err = self.run_cli("unlock")
        self.assertEqual(code, 2)
        self.assertIn("not a terminal", err)
        self.assertEqual(self.daemon.requests, [])

    def test_no_reason_without_tty(self):
        code, _, err = self.run_cli("unlock", "youtube")
        self.assertEqual(code, 2)
        self.assertEqual(self.daemon.requests, [])

    def test_precheck_not_unlockable_and_disabled(self):
        code, out, _ = self.run_cli("unlock", "porn", "please")
        self.assertEqual(code, 1)
        self.assertIn("Porn can't be unlocked.", out)
        code, out, _ = self.run_cli("unlock", "news", "please")
        self.assertEqual(code, 1)
        self.assertIn("News isn't blocked", out)
        self.assertNotIn("unlock", self.daemon.ops())

    def test_unknown_group(self):
        code, out, _ = self.run_cli("unlock", "youtub", "lecture")
        self.assertEqual(code, 1)
        self.assertIn("No group called 'youtub'. Groups: youtube, reddit, x, porn, news.", out)

    def test_bad_reason_and_minutes_are_usage_errors(self):
        self.assertEqual(self.run_cli("unlock", "youtube", "x")[0], 2)
        self.assertEqual(self.run_cli("unlock", "youtube", "y" * 2001)[0], 2)
        self.assertEqual(self.run_cli("unlock", "youtube", "-m", "0", "lecture")[0], 2)
        self.assertEqual(self.run_cli("unlock", "youtube", "-m", "ten", "lecture")[0], 2)
        self.assertNotIn("unlock", self.daemon.ops())

    def test_eof_at_prompt(self):
        code, out, _ = self.run_cli("unlock", "youtube", stdin="", tty_in=True)
        self.assertEqual(code, 1)
        self.assertIn("Cancelled.", out)
        self.assertNotIn("unlock", self.daemon.ops())

    def test_ctrl_c_at_prompt(self):
        code, _, _ = self.run_cli("unlock", "youtube",
                                  stdin_obj=KeyboardInterruptIn("", tty=True))
        self.assertEqual(code, 130)
        self.assertNotIn("unlock", self.daemon.ops())

    def test_ctrl_c_while_waiting(self):
        real = cli.request

        def fake(obj, timeout=None):
            if obj["op"] == "unlock":
                raise KeyboardInterrupt
            return real(obj, timeout)
        with mock.patch.object(cli, "request", fake):
            code, _, err = self.run_cli("unlock", "youtube", "lecture video")
        self.assertEqual(code, 130)
        self.assertIn("Cancelled", err)

    def test_pause(self):
        self.daemon.routes["unlock"] = GRANT
        stdin = FakeIn("\n", tty=True)
        code, out, _ = self.run_cli("unlock", "--pause", "youtube", "lecture video",
                                    stdin_obj=stdin)
        self.assertEqual(code, 0)
        self.assertTrue(out.rstrip().endswith("Press Enter to close."))
        self.assertEqual(stdin.read(), "")      # the Enter was consumed

    def test_tty_spinner_is_cleared(self):
        self.daemon.routes["unlock"] = GRANT
        code, out, _ = self.run_cli("unlock", "youtube", "lecture video", tty_out=True)
        self.assertEqual(code, 0)
        self.assertIn("\r\033[K", out)


class TestAppeal(CliTestCase):
    def setUp(self):
        super().setUp()
        older = dict(PENALTY, id="p00000001", since=NOW - 3000, app="Twitch")
        self.daemon.routes["status"] = make_status(penalties=[older, PENALTY])

    def test_latest_penalty_prompt_and_grant(self):
        self.daemon.routes["appeal"] = dict(GRANT, granted_minutes=None, until=None,
                                            message="Reading the HN thread on your library is fine.")
        code, out, err = self.run_cli("appeal", stdin="it was the thread about my bug\n",
                                      tty_in=True)
        self.assertEqual(code, 0, err)
        self.assertIn("Hacker News – caught 17:20, 24 min left", out)
        self.assertIn("  Hacker News - Vivaldi", out)
        self.assertIn("Why was this OK?", out)
        self.assertIn("Asking the judge…", out)
        self.assertIn("Penalty lifted.", out)
        self.assertEqual(self.daemon.last("appeal"),
                         {"op": "appeal", "penalty": "p1a2b3c4",
                          "reason": "it was the thread about my bug"})

    def test_reason_without_id(self):
        self.daemon.routes["appeal"] = DENY
        code, out, _ = self.run_cli("appeal", "it", "was", "work")
        self.assertEqual(code, 1)
        self.assertEqual(self.daemon.last("appeal")["penalty"], "p1a2b3c4")
        self.assertEqual(self.daemon.last("appeal")["reason"], "it was work")
        self.assertIn("Appeal denied. The penalty stays for 24 min more.", out)

    def test_explicit_id(self):
        self.daemon.routes["appeal"] = ASK
        self.daemon.routes["reply"] = GRANT
        code, out, _ = self.run_cli("appeal", "p00000001", "stream for a class",
                                    stdin="the lecturer streams on Twitch\n", tty_in=True)
        self.assertEqual(code, 0)
        self.assertEqual(self.daemon.last("appeal")["penalty"], "p00000001")
        self.assertIn("Twitch – caught", out)
        self.assertEqual(self.daemon.last("reply")["answer"], "the lecturer streams on Twitch")

    def test_no_active_penalty(self):
        self.daemon.routes["status"] = make_status()
        code, out, _ = self.run_cli("appeal", tty_in=True)
        self.assertEqual(code, 1)
        self.assertEqual(out.strip(), "No active penalty.")

    def test_expired_penalty_ignored(self):
        self.daemon.routes["status"] = make_status(penalties=[dict(PENALTY, until=NOW - 1)])
        code, out, _ = self.run_cli("appeal", "it was work")
        self.assertEqual(code, 1)
        self.assertIn("No active penalty.", out)

    def test_unknown_id(self):
        code, out, _ = self.run_cli("appeal", "pdeadbeef", "it was work")
        self.assertEqual(code, 1)
        self.assertIn("No active penalty pdeadbeef.", out)

    def test_refused_rate_limit(self):
        self.daemon.routes["appeal"] = {"ok": True, "decision": "refused", "rule": "rate_limit",
                                        "message": "", "retry_after": NOW + 120}
        code, out, _ = self.run_cli("appeal", "it was work")
        self.assertEqual(code, 1)
        self.assertIn("Too many judge calls in the last hour.", out)

    def test_unknown_penalty_error(self):
        self.daemon.routes["appeal"] = {"ok": False, "error": "unknown_penalty", "message": ""}
        code, _, err = self.run_cli("appeal", "it was work")
        self.assertEqual(code, 1)
        self.assertIn("isn't active", err)

    def test_no_reason_without_tty(self):
        code, _, _ = self.run_cli("appeal")
        self.assertEqual(code, 2)
        self.assertEqual(self.daemon.requests, [])


class TestLock(CliTestCase):
    def test_default_all(self):
        self.daemon.routes["lock"] = {"ok": True, "locked": ["reddit", "youtube"]}
        code, out, _ = self.run_cli("lock")
        self.assertEqual(code, 0)
        self.assertEqual(self.daemon.last("lock"), {"op": "lock", "group": "all"})
        self.assertEqual(out.strip(), "Locked Reddit, YouTube.")

    def test_one_group_by_label(self):
        self.daemon.routes["lock"] = {"ok": True, "locked": ["reddit"]}
        code, out, _ = self.run_cli("lock", "Reddit")
        self.assertEqual(code, 0)
        self.assertEqual(self.daemon.last("lock"), {"op": "lock", "group": "reddit"})

    def test_already_locked(self):
        self.daemon.routes["lock"] = {"ok": True, "locked": []}
        self.assertEqual(self.run_cli("lock", "all")[1].strip(), "Everything was already locked.")
        self.assertEqual(self.daemon.last("lock")["group"], "all")
        self.assertEqual(self.run_cli("lock", "ALL")[1].strip(), "Everything was already locked.")
        self.assertEqual(self.daemon.last("lock")["group"], "all")
        self.assertEqual(self.run_cli("lock", "youtube")[1].strip(), "YouTube was already locked.")

    def test_unknown_group(self):
        code, out, _ = self.run_cli("lock", "nope")
        self.assertEqual(code, 1)
        self.assertNotIn("lock", self.daemon.ops())

    def test_error(self):
        self.daemon.routes["lock"] = {"ok": False, "error": "internal", "message": "boom"}
        code, _, err = self.run_cli("lock")
        self.assertEqual(code, 1)
        self.assertIn("internal error: boom", err)


EVENTS = [
    {"t": NOW - 86400 - 60, "type": "start", "version": "0.1.0"},
    {"t": NOW - 1000, "type": "request", "session": "s1", "group": "youtube",
     "reason": "lecture 7", "requested": 15},
    {"t": NOW - 990, "type": "verdict", "session": "s1", "group": "youtube",
     "decision": "grant", "minutes": 15, "message": "ok"},
    {"t": NOW - 990, "type": "unlock", "group": "youtube", "minutes": 15, "until": NOW - 90,
     "reason": "lecture 7"},
    {"t": NOW - 90, "type": "expire", "group": "youtube"},
    {"t": NOW - 80, "type": "restore", "file": "/etc/hosts"},
    {"t": NOW - 70, "type": "penalty", "id": "p1a2b3c4", "until": NOW + 1730, "domain": None,
     "domain_dropped": "no_dnslog", "app": "Hacker News", "title": "HN", "source": "title",
     "reason": "x"},
    {"t": NOW - 60, "type": "appeal_verdict", "session": "s2", "penalty": "p1a2b3c4",
     "decision": "grant", "message": "fine"},
    {"t": NOW - 50, "type": "penalty_end", "id": "p1a2b3c4", "by": "appeal"},
    {"t": NOW - 40, "type": "lock", "group": "all", "by": "user"},
    {"t": NOW - 30, "type": "something_new", "x": 1},
]


class TestLog(CliTestCase):
    def test_human_timeline(self):
        self.daemon.routes["log"] = {"ok": True, "events": EVENTS}
        code, out, err = self.run_cli("log")
        self.assertEqual(code, 0, err)
        req = self.daemon.last("log")
        self.assertEqual(req["limit"], 50)
        self.assertNotIn("since", req)
        self.assertNotIn("observe", req["types"])
        self.assertIn("penalty", req["types"])
        lines = out.splitlines()
        self.assertEqual(lines[0], "Wed 4 Nov")
        self.assertIn("  17:32  focusd started (0.1.0)", lines)
        self.assertIn("Thu 5 Nov", lines)
        self.assertIn('  17:16  asked for YouTube (15 min): "lecture 7"', lines)
        self.assertIn("  17:16  YouTube unlocked for 15 min, until 17:31", lines)
        self.assertIn("  17:31  YouTube locked again (time up)", lines)
        self.assertIn("  17:32  restored /etc/hosts after an outside edit", lines)
        self.assertIn("  17:32  penalty p1a2b3c4: Hacker News, blocked until 18:02 "
                      "(domain dropped: no_dnslog)", lines)
        self.assertIn("  17:32  penalty p1a2b3c4 ended (lifted on appeal)", lines)
        self.assertIn("  17:32  everything locked (by you)", lines)
        self.assertIn('  17:32  something_new {"x": 1}', lines)

    def test_options(self):
        self.daemon.routes["log"] = {"ok": True, "events": []}
        code, out, _ = self.run_cli("log", "--today", "--all", "-n", "5")
        self.assertEqual(code, 0)
        self.assertEqual(self.daemon.last("log"), {"op": "log", "limit": 5, "since": DAY_START})
        self.assertEqual(out.strip(), "Nothing logged today.")
        self.run_cli("log", "--today")
        self.assertEqual(self.daemon.last("log")["limit"], 500)

    def test_json_verbatim(self):
        raw = '{"ok":true,"events":[{"t":1,"type":"stop"}]}'
        self.daemon.routes["log"] = (raw + "\n").encode()
        code, out, _ = self.run_cli("log", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(out, raw + "\n")
        self.assertEqual(self.daemon.ops(), ["log"])

    def test_bad_n(self):
        self.assertEqual(self.run_cli("log", "-n", "0")[0], 2)
        self.assertEqual(self.run_cli("log", "-n", "501")[0], 2)

    def test_error(self):
        self.daemon.routes["log"] = {"ok": False, "error": "bad_request", "message": "limit"}
        self.assertEqual(self.run_cli("log")[0], 1)


class TestGroups(CliTestCase):
    def test_table(self):
        code, out, _ = self.run_cli("groups")
        self.assertEqual(code, 0)
        lines = out.splitlines()
        self.assertEqual(len(lines), 5)
        self.assertTrue(lines[0].startswith("youtube  YouTube  locked"))
        self.assertIn("15/40 min today · max 20 · youtube.com, youtu.be", lines[0])
        self.assertIn("unlocked  12:31 left", lines[1])
        self.assertIn("40/40 min today", lines[2])
        self.assertIn("never unlockable · 71234 hosts", lines[3])
        self.assertIn("off", lines[4])


OBSERVE = [
    {"t": NOW - 400, "type": "observe", "verdict": "procrastinating", "source": "title",
     "app": "Hacker News", "class": "vivaldi-stable", "title": "Hacker News - Vivaldi",
     "description": "", "domain": "", "confidence": 1.0, "streak": 1},
    {"t": NOW - 40, "type": "observe", "verdict": "working", "source": "vision",
     "app": "arXiv", "class": "vivaldi-stable", "title": "2411.01234 - Vivaldi",
     "description": "a paper", "domain": "arxiv.org", "confidence": 0.93, "streak": 0},
]


class TestWatch(CliTestCase):
    def test_view(self):
        self.daemon.routes["status"] = make_status(penalties=[PENALTY])
        self.daemon.routes["log"] = {"ok": True, "events": OBSERVE}
        code, out, err = self.run_cli("watch")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.daemon.last("log"), {"op": "log", "limit": 10, "types": ["observe"]})
        self.assertIn("Monitor   observe · checks every 60 s", out)
        self.assertIn("Last      working · foot · 40 s ago", out)
        self.assertIn("Flags     3 today", out)
        self.assertIn("Penalties Hacker News  23:50 left (p1a2b3c4)", out)
        self.assertIn("Recent checks", out)
        self.assertIn("  17:26  procrastinating  Hacker News — Hacker News - Vivaldi", out)
        self.assertIn("  17:32  working          arXiv — 2411.01234 - Vivaldi (vision 0.93)", out)

    def test_not_reporting(self):
        st = make_status()
        st["watch"]["last_seen"] = None
        st["watch"]["last"] = None
        self.daemon.routes["status"] = st
        self.daemon.routes["log"] = {"ok": True, "events": []}
        code, out, _ = self.run_cli("watch", "-n", "3")
        self.assertEqual(code, 0)
        self.assertEqual(self.daemon.last("log")["limit"], 3)
        self.assertIn("monitor not reporting (no check since focusd started)", out)
        self.assertIn("Penalties none", out)
        st["watch"]["last_seen"] = NOW - 14 * 60
        self.daemon.routes["status"] = st
        self.assertIn("monitor not reporting (last check 14 min ago)", self.run_cli("watch")[1])

    def test_json(self):
        self.daemon.routes["status"] = make_status(penalties=[PENALTY])
        self.daemon.routes["log"] = {"ok": True, "events": OBSERVE}
        code, out, _ = self.run_cli("watch", "--json")
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(data["watch"]["mode"], "observe")
        self.assertEqual([p["id"] for p in data["penalties"]], ["p1a2b3c4"])
        self.assertEqual(len(data["events"]), 2)


def learned_group(domain, label=None, **kw):
    gid = "l-" + domain.replace(".", "-")
    return group(gid, label or domain, learned=True, url_block=[domain], hosts_count=2,
                 daily_minutes=15, max_minutes=10, **kw)


def status_with_learned(n, **kw):
    st = make_status(**kw)
    st["groups"] += [learned_group("site%d.example.com" % i,
                                   "A rather long learned label number %d" % i)
                     for i in range(n)]
    return st


LEARN_STATUS = {
    "ok": True, "mode": "auto",
    "sites": [
        {"domain": "news.ycombinator.com", "label": "Hacker News",
         "group": "l-news-ycombinator-com", "added": NOW - 2 * 86400,
         "reason": "94 min over 5 days, no work seen", "minutes": 94, "by": "ai"},
        {"domain": "example.com", "label": "example.com", "group": "l-example-com",
         "added": NOW - 3600, "reason": "", "minutes": 0, "by": "user"},
    ],
    "suggestions": [{"candidate": "twitch.tv", "decision": "block", "domain": "twitch.tv",
                     "label": "Twitch", "reason": "evening streams"}],
    "rejected": ["arxiv-sanity.com"],
    "last_review": NOW - 7200,
    "last_result": {"added": ["news.ycombinator.com"], "kept": [{"candidate": "docs.python.org"}],
                    "need_more_data": [], "skipped": [{"candidate": "foo", "rule": "no_dns"}],
                    "suggested": []},
    "candidates": [
        {"key": "lobste.rs", "minutes": 34, "domain": "lobste.rs",
         "counts": {"procrastinating": 5, "working": 1, "unclear": 0}},
    ],
}
LEARN_EMPTY = {"ok": True, "mode": "off", "sites": [], "suggestions": [], "rejected": [],
               "last_review": None, "last_result": None, "candidates": []}
LEARN_RESULT = {"ok": True, "result": {
    "added": [{"candidate": "lobste.rs", "decision": "block", "domain": "lobste.rs",
               "label": "Lobsters", "reason": "34 min, almost no work"}],
    "kept": [{"candidate": "docs.python.org", "decision": "keep_open", "domain": "",
              "label": "", "reason": "reference docs"}],
    "need_more_data": [{"candidate": "some forum", "decision": "need_more_data", "domain": "",
                        "label": "", "reason": "only 12 min"}],
    "skipped": [{"candidate": "foo.example", "rule": "not_in_dns_log"}],
    "suggested": [],
}}


class TestLearned(CliTestCase):
    def setUp(self):
        super().setUp()
        self.daemon.routes["learn_status"] = LEARN_STATUS

    def test_view(self):
        code, out, err = self.run_cli("learned")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.daemon.ops(), ["learn_status"])
        lines = out.splitlines()
        self.assertEqual(lines[0], "Mode      auto")
        self.assertEqual(lines[1], "Blocked   example.com           5 Nov  added by you")
        self.assertEqual(lines[2], "          news.ycombinator.com  3 Nov  "
                                   "Hacker News — 94 min over 5 days, no wor…")
        self.assertIn("Suggested twitch.tv  Twitch — evening streams", lines)
        self.assertIn("Watching  lobste.rs  34 min  5 procrastinating, 1 working", lines)
        self.assertIn("Last      15:33 (2 h ago) · 1 added, 1 kept, 1 skipped", lines)

    def test_view_fits_terminal(self):
        st = copy.deepcopy(LEARN_STATUS)
        st["sites"][0]["reason"] = "word " * 200
        self.daemon.routes["learn_status"] = st
        _, out, _ = self.run_cli("learned")
        self.assertLessEqual(max(len(x) for x in out.splitlines()), 80)

    def test_view_empty(self):
        self.daemon.routes["learn_status"] = LEARN_EMPTY
        code, out, _ = self.run_cli("learned")
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), ["Mode      off", "Blocked   none yet",
                                            "Last      no review yet"])

    def test_view_failed_review(self):
        self.daemon.routes["learn_status"] = dict(LEARN_STATUS, last_result={"error": "timeout"})
        self.assertIn("failed: timeout", self.run_cli("learned")[1])

    def test_json_verbatim(self):
        raw = '{"ok":true,  "mode":"auto","sites":[]}'
        self.daemon.routes["learn_status"] = (raw + "\n").encode()
        code, out, _ = self.run_cli("learned", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(out, raw + "\n")

    def test_not_learning(self):
        error = {"ok": False, "error": "not_learning", "message": "learn.mode is off"}
        self.daemon.routes["learn_status"] = error
        code, out, err = self.run_cli("learned")
        self.assertEqual((code, err), (1, ""))
        self.assertIn("Adaptive blocking is off", out)
        code, out, _ = self.run_cli("learned", "--json")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["error"], "not_learning")

    def test_add(self):
        self.daemon.routes["learn_add"] = {"ok": True, "site": {"domain": "lobste.rs",
                                                                "label": "Lobsters"}}
        code, out, _ = self.run_cli("learned", "add", "lobste.rs", "Lobsters")
        self.assertEqual(code, 0)
        self.assertEqual(self.daemon.last("learn_add"),
                         {"op": "learn_add", "domain": "lobste.rs", "label": "Lobsters"})
        self.assertIn("Now blocking Lobsters (lobste.rs).", out)
        self.assertIn("focus learned remove lobste.rs", out)

    def test_add_normalises_and_omits_label(self):
        self.daemon.routes["learn_add"] = {"ok": True}
        code, out, _ = self.run_cli("learned", "add", "https://www.Lobste.rs/t/python?x=1")
        self.assertEqual(code, 0)
        self.assertEqual(self.daemon.last("learn_add"), {"op": "learn_add", "domain": "lobste.rs"})
        self.assertIn("Now blocking lobste.rs.", out)

    def test_underscore_domain_can_be_added_and_removed(self):
        domain = "foo_bar.example.com"
        self.daemon.routes["learn_add"] = {"ok": True}
        self.assertEqual(self.run_cli("learned", "add", domain)[0], 0)
        self.assertEqual(self.daemon.last("learn_add")["domain"], domain)
        self.daemon.routes["learn_status"] = dict(LEARN_STATUS, sites=[
            {"domain": domain, "label": domain, "group": "l-foo_bar-example-com",
             "added": NOW - 60, "reason": "", "minutes": 0, "by": "user"}])
        self.daemon.routes["learn_remove"] = GRANT
        code, _, err = self.run_cli("learned", "remove", domain, "it was work")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.daemon.last("learn_remove")["domain"], domain)

    def test_domain_rule_matches_daemon(self):
        from focus import config
        samples = ["example.com", "foo_bar.example.com", "_dmarc.example.com", "a.b.c.de",
                   "xn--bcher-kva.example", "-bad.example.com", "bad-.example.com",
                   "1.2.3.4", "example.c0m", "example.123", "foo.localhost", "localhost.example",
                   "nodot", "a b.com", "a..com", ".example.com", "foo.exa_mple",
                   "a" * 64 + ".com", ".".join(["abcdefgh"] * 29) + ".com"]
        for name in samples:
            try:
                cli.parse_domain(name)
                accepted = True
            except cli.CliExit:
                accepted = False
            self.assertEqual(accepted, config.valid_hostname(name), name)

    def test_add_multiword_label(self):
        self.daemon.routes["learn_add"] = {"ok": True}
        self.run_cli("learned", "add", "lobste.rs", "The", "Lobsters")
        self.assertEqual(self.daemon.last("learn_add")["label"], "The Lobsters")

    def test_add_json(self):
        raw = '{"ok":true,"site":{"domain":"lobste.rs"}}'
        self.daemon.routes["learn_add"] = (raw + "\n").encode()
        code, out, _ = self.run_cli("learned", "add", "lobste.rs", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(out, raw + "\n")

    def test_add_refused_by_guard(self):
        self.daemon.routes["learn_add"] = {"ok": False, "error": "bad_request",
                                           "message": "github.com is on never_block"}
        code, out, err = self.run_cli("learned", "add", "github.com")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("github.com is on never_block", err)

    def test_usage_errors(self):
        for argv in (["learned", "frob"], ["learned", "add"], ["learned", "remove"],
                     ["learned", "add", "notadomain"], ["learned", "add", "a b.com"],
                     ["learned", "remove", "example.com", "x"],
                     ["learned", "add", "example.com", "--pause"], ["learned", "--pause"],
                     ["learned", "remove", "example.com", "it was work", "--json"]):
            self.assertEqual(self.run_cli(*argv)[0], 2, argv)
        self.assertEqual(self.daemon.requests, [])

    def test_remove_prompt_ask_and_grant(self):
        self.daemon.routes["learn_remove"] = ASK
        self.daemon.routes["reply"] = dict(GRANT, granted_minutes=None, until=None,
                                           message="Fair enough.")
        code, out, err = self.run_cli("learned", "remove", "news.ycombinator.com",
                                      stdin="I read it for my thesis\nchapter 3\n", tty_in=True)
        self.assertEqual(code, 0, err)
        self.assertIn("Hacker News (news.ycombinator.com) – blocked 3 Nov", out)
        self.assertIn("  94 min over 5 days, no work seen", out)
        self.assertIn("Why was blocking this a mistake?", out)
        self.assertEqual(out.count("Asking the judge…"), 2)
        self.assertEqual(self.daemon.last("learn_remove"),
                         {"op": "learn_remove", "domain": "news.ycombinator.com",
                          "reason": "I read it for my thesis"})
        self.assertEqual(self.daemon.last("reply"),
                         {"op": "reply", "session": "ab12cd34ef56ab78", "answer": "chapter 3"})
        self.assertIn("Hacker News (news.ycombinator.com) is no longer blocked. "
                      "It won't be learned again.", out)

    def test_remove_with_reason_and_url(self):
        self.daemon.routes["learn_remove"] = DENY
        code, out, _ = self.run_cli("learned", "remove", "https://www.example.com/x",
                                    "it", "was", "work")
        self.assertEqual(code, 1)
        self.assertEqual(self.daemon.last("learn_remove"),
                         {"op": "learn_remove", "domain": "example.com", "reason": "it was work"})
        self.assertIn("Judge: Watch it tonight.", out)
        self.assertIn("Denied. example.com stays blocked.", out)

    def test_remove_unknown_site(self):
        code, out, _ = self.run_cli("learned", "remove", "twitch.tv", "it was work")
        self.assertEqual(code, 1)
        self.assertEqual(out.strip(), "twitch.tv isn't a learned site.")
        self.assertNotIn("learn_remove", self.daemon.ops())

    def test_remove_no_reason_without_tty(self):
        code, _, err = self.run_cli("learned", "remove", "example.com")
        self.assertEqual(code, 2)
        self.assertIn("not a terminal", err)
        self.assertEqual(self.daemon.requests, [])

    def test_remove_question_without_tty(self):
        self.daemon.routes["learn_remove"] = ASK
        code, out, err = self.run_cli("learned", "remove", "example.com", "it was work")
        self.assertEqual(code, 2)
        self.assertIn("focus learned remove example.com", err)
        self.assertNotIn("reply", self.daemon.ops())

    def test_remove_refused_rate_limit(self):
        self.daemon.routes["learn_remove"] = {"ok": True, "decision": "refused", "message": "",
                                              "rule": "rate_limit", "retry_after": NOW + 120}
        code, out, _ = self.run_cli("learned", "remove", "example.com", "it was work")
        self.assertEqual(code, 1)
        self.assertIn("Too many judge calls in the last hour.", out)

    def test_remove_judge_error(self):
        self.daemon.routes["learn_remove"] = {"ok": True, "decision": "error",
                                              "message": "judge timed out"}
        code, out, _ = self.run_cli("learned", "remove", "example.com", "it was work")
        self.assertEqual(code, 1)
        self.assertIn("No decision from the judge.", out)

    def test_remove_busy(self):
        self.daemon.routes["learn_remove"] = {"ok": False, "error": "busy", "message": ""}
        code, _, err = self.run_cli("learned", "remove", "example.com", "it was work")
        self.assertEqual(code, 1)
        self.assertIn("already running", err)

    def test_remove_pause(self):
        self.daemon.routes["learn_remove"] = GRANT
        stdin = FakeIn("\n", tty=True)
        code, out, _ = self.run_cli("learned", "remove", "--pause", "example.com", "it was work",
                                    stdin_obj=stdin)
        self.assertEqual(code, 0)
        self.assertTrue(out.rstrip().endswith("Press Enter to close."))
        self.assertEqual(stdin.read(), "")

    def test_remove_ctrl_c(self):
        code, _, _ = self.run_cli("learned", "remove", "example.com",
                                  stdin_obj=KeyboardInterruptIn("", tty=True))
        self.assertEqual(code, 130)
        self.assertNotIn("learn_remove", self.daemon.ops())


class TestLearnRun(CliTestCase):
    def test_prints_each_decision(self):
        self.daemon.routes["learn_run"] = LEARN_RESULT
        code, out, err = self.run_cli("learn")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.daemon.requests, [{"op": "learn_run"}])
        lines = out.splitlines()
        self.assertEqual(lines[0], "Reviewing sites…")
        self.assertIn("Blocked   lobste.rs  Lobsters — 34 min, almost no work", lines)
        self.assertIn("Kept open docs.python.org  reference docs", lines)
        self.assertIn("Need data some forum  only 12 min", lines)
        self.assertIn("Skipped   foo.example (not in dns log)", lines)

    def test_suggested_and_string_items(self):
        self.daemon.routes["learn_run"] = {"ok": True, "result": {"suggested": ["twitch.tv"]}}
        self.assertIn("Suggested twitch.tv", self.run_cli("learn")[1])

    def test_nothing(self):
        self.daemon.routes["learn_run"] = {"ok": True, "result": {
            "added": [], "kept": [], "need_more_data": [], "skipped": [], "suggested": []}}
        code, out, _ = self.run_cli("learn")
        self.assertEqual(code, 0)
        self.assertIn("Nothing to review yet.", out)

    def test_json_has_no_waiting_line(self):
        raw = '{"ok":true,"result":{"added":[]}}'
        self.daemon.routes["learn_run"] = (raw + "\n").encode()
        code, out, _ = self.run_cli("learn", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(out, raw + "\n")

    def test_not_learning_and_busy(self):
        for error, text in (("not_learning", "Adaptive blocking is off"),
                            ("busy", "already running")):
            self.daemon.routes["learn_run"] = {"ok": False, "error": error, "message": ""}
            code, out, err = self.run_cli("learn")
            self.assertEqual((code, err), (1, ""), error)
            self.assertIn(text, out)
            code, out, _ = self.run_cli("learn", "--json")
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(out)["error"], error)

    def test_other_error(self):
        self.daemon.routes["learn_run"] = {"ok": False, "error": "internal", "message": "boom"}
        code, _, err = self.run_cli("learn")
        self.assertEqual(code, 1)
        self.assertIn("internal error: boom", err)

    def test_ctrl_c(self):
        def fake(obj, timeout=None):
            raise KeyboardInterrupt
        with mock.patch.object(cli, "request", fake):
            code, _, err = self.run_cli("learn")
        self.assertEqual(code, 130)
        self.assertIn("review keeps running", err)


class TestCheck(CliTestCase):
    PASS = {"ok": True, "check": {"t": NOW, "passed": True, "error": None,
                                  "command": "/usr/bin/claude", "model": "sonnet", "seconds": 6.2}}

    def test_pass(self):
        self.daemon.routes["check"] = self.PASS
        code, out, err = self.run_cli("check")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.daemon.requests, [{"op": "check"}])
        self.assertEqual(out.splitlines(), ["Testing the judge…",
                         "Judge OK: /usr/bin/claude, model sonnet, answered in 6.2 s."])

    def test_cached_result_says_when(self):
        resp = copy.deepcopy(self.PASS)
        resp["check"].update(cached=True, t=NOW - 30)
        self.daemon.routes["check"] = resp
        out = self.run_cli("check")[1]
        self.assertRegex(out, r"Judge OK: .* \(checked at \d\d:\d\d\)\.")

    def test_fail(self):
        resp = copy.deepcopy(self.PASS)
        resp["check"].update(passed=False, error="judge exited with 1: boom")
        self.daemon.routes["check"] = resp
        code, out, err = self.run_cli("check")
        self.assertEqual(code, 1)
        self.assertIn("Judge FAILED: judge exited with 1: boom", err)
        self.assertIn("command: /usr/bin/claude, model sonnet", err)
        self.assertNotIn("Judge OK", out)

    def test_json(self):
        raw = json.dumps(self.PASS)
        self.daemon.routes["check"] = (raw + "\n").encode()
        code, out, _ = self.run_cli("check", "--json")
        self.assertEqual((code, out), (0, raw + "\n"))
        resp = copy.deepcopy(self.PASS)
        resp["check"]["passed"] = False
        self.daemon.routes["check"] = resp
        code, out, _ = self.run_cli("check", "--json")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["check"]["passed"], False)

    def test_error_replies(self):
        self.daemon.routes["check"] = {"ok": False, "error": "check_running",
                                       "message": "A check is already running."}
        code, _, err = self.run_cli("check")
        self.assertEqual(code, 1)
        self.assertIn("A check is already running.", err)
        self.daemon.routes.pop("check")                    # an older daemon: unknown_op
        code, _, err = self.run_cli("check")
        self.assertEqual(code, 1)
        self.assertIn("version mismatch", err)


class TestLearnedUnreachable(CliTestCase):
    def setUp(self):
        super().setUp()
        self.daemon.close()
        os.unlink(self.sock)

    def test_exit_3(self):
        for argv in (["learned"], ["learn"], ["learned", "add", "lobste.rs"],
                     ["learned", "remove", "example.com", "it was work"]):
            code, out, err = self.run_cli(*argv)
            self.assertEqual(code, 3, argv)
            self.assertIn("can't reach focusd", err)
            self.assertNotIn("Asking", out)

    def test_json(self):
        for argv in (["learned", "--json"], ["learn", "--json"],
                     ["learned", "add", "lobste.rs", "--json"]):
            code, out, _ = self.run_cli(*argv)
            self.assertEqual(code, 3, argv)
            self.assertEqual(out, '{"ok":false,"error":"daemon_unreachable"}\n')


class TestManyLearnedGroups(CliTestCase):
    """Learned sites are ordinary groups, but there can be a lot of them."""

    def test_status_collapses_them(self):
        self.daemon.routes["status"] = status_with_learned(3)
        code, out, _ = self.run_cli()
        self.assertEqual(code, 0)
        self.assertIn("Locked    YouTube, X, Porn +3 learned", out)
        self.assertNotIn("learned label", out)
        self.assertLessEqual(max(len(x) for x in out.splitlines()), 80)

    def test_status_only_learned_locked(self):
        st = make_status()
        st["groups"] = [learned_group("a.example.com"), learned_group("b.example.com")]
        self.daemon.routes["status"] = st
        self.assertIn("Locked    +2 learned", self.run_cli()[1])

    def test_status_today_collapses_them(self):
        st = status_with_learned(3)
        st["groups"][-1]["used_today_min"] = 10
        st["groups"][-2]["used_today_min"] = 5
        self.daemon.routes["status"] = st
        self.assertIn("Today     YouTube 15/40 min · Reddit 20/40 min · X 40/40 min · +2 learned (15 min)",
                      self.run_cli()[1])

    def test_unlocked_learned_site_still_named(self):
        st = status_with_learned(1)
        st["unlocks"].append({"group": "l-site0-example-com", "label": "Site zero",
                              "since": NOW - 60, "until": NOW + 300, "minutes": 6, "reason": "x"})
        self.daemon.routes["status"] = st
        self.assertIn("Site zero  5:00 left", self.run_cli()[1])

    def test_picker_is_short_and_lines_fit(self):
        self.daemon.routes["status"] = status_with_learned(8)
        self.daemon.routes["unlock"] = GRANT
        code, out, err = self.run_cli("unlock", stdin="7\nneed this one\n", tty_in=True)
        self.assertEqual(code, 0, err)
        menu = out.split("Unlock which group?")[1].split("Why do you need")[0]
        self.assertIn("7) A rather long learned label number 4", menu)   # after 2 plain ones
        self.assertNotIn("8)", menu)
        self.assertNotIn("number 5", menu)
        self.assertIn("+3 more learned sites: type a name or domain", menu)
        self.assertLessEqual(max(len(x) for x in menu.splitlines()), 80)
        self.assertEqual(self.daemon.last("unlock")["group"], "l-site4-example-com")

    def test_hidden_site_can_be_typed_by_domain(self):
        self.daemon.routes["status"] = status_with_learned(8)
        self.daemon.routes["unlock"] = GRANT
        code, _, err = self.run_cli("unlock", stdin="www.site7.example.com\nneed this one\n",
                                    tty_in=True)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.daemon.last("unlock")["group"], "l-site7-example-com")

    def test_unlocked_learned_site_listed_first(self):
        st = status_with_learned(8)
        st["groups"][-1].update(locked=False, unlocked_until=NOW + 300)
        self.daemon.routes["status"] = st
        code, out, _ = self.run_cli("unlock", stdin="", tty_in=True)
        self.assertEqual(code, 1)                # EOF at the picker
        self.assertIn("3) A rather long learned label number 7 (unlocked, 5 min left — extend)", out)

    def test_unlock_by_domain_on_command_line(self):
        self.daemon.routes["status"] = status_with_learned(2)
        self.daemon.routes["unlock"] = GRANT
        code, _, _ = self.run_cli("unlock", "site1.example.com", "need this one")
        self.assertEqual(code, 0)
        self.assertEqual(self.daemon.last("unlock")["group"], "l-site1-example-com")

    def test_unknown_group_does_not_list_them(self):
        self.daemon.routes["status"] = status_with_learned(3)
        code, out, _ = self.run_cli("unlock", "nope", "need this one")
        self.assertEqual(code, 1)
        self.assertIn("Groups: youtube, reddit, x, porn, news +3 learned.", out)

    def test_groups_table_columns_stay_narrow(self):
        self.daemon.routes["status"] = status_with_learned(2)
        _, out, _ = self.run_cli("groups")
        lines = out.splitlines()
        self.assertEqual(len(lines), 7)
        self.assertTrue(lines[0].startswith(
            "youtube".ljust(19) + "  " + "YouTube".ljust(20) + "  locked"))


class TestLearnEvents(CliTestCase):
    def test_default_log_asks_for_learn_events(self):
        self.daemon.routes["log"] = {"ok": True, "events": []}
        self.run_cli("log")
        types = self.daemon.last("log")["types"]
        for t in ("learn_review", "learn_add", "learn_remove", "learn_remove_request",
                  "learn_error"):
            self.assertIn(t, types)

    def test_timeline(self):
        self.daemon.routes["log"] = {"ok": True, "events": [
            {"t": NOW, "type": "learn_review", "candidates": ["a", "b"], "added": ["a"],
             "kept": ["b"], "need_more_data": [], "skipped": [], "suggested": []},
            {"t": NOW, "type": "learn_add", "domain": "lobste.rs", "label": "Lobsters",
             "reason": "34 min", "by": "ai", "group": "l-lobste-rs"},
            {"t": NOW, "type": "learn_remove_request", "session": "s", "domain": "lobste.rs",
             "reason": "thesis"},
            {"t": NOW, "type": "learn_remove", "domain": "lobste.rs", "by": "judge"},
            {"t": NOW, "type": "learn_error", "error": "judge timed out"},
            {"t": NOW, "type": "refused", "domain": "lobste.rs", "rule": "budget"},
            {"t": NOW, "type": "refused", "penalty": "p1a2b3c4", "rule": "rate_limit"},
        ]}
        code, out, err = self.run_cli("log")
        self.assertEqual(code, 0, err)
        lines = out.splitlines()
        self.assertIn("  17:33  site review: 2 candidates, 1 added, 1 kept", lines)
        self.assertIn('  17:33  now blocking Lobsters (lobste.rs) by the AI: "34 min"', lines)
        self.assertIn('  17:33  asked to unblock lobste.rs: "thesis"', lines)
        self.assertIn("  17:33  lobste.rs no longer blocked (removed by the judge)", lines)
        self.assertIn("  17:33  site review failed: judge timed out", lines)
        self.assertIn("  17:33  lobste.rs refused (budget)", lines)
        self.assertIn("  17:33  p1a2b3c4 refused (rate_limit)", lines)


SCROLL_UNTIL = NOW + 690          # 11:30 left: "12 min left", 11 back, until 17:44


def with_scroll(st=None, active=False, used=15, daily=45, open_ids=("reddit", "x", "linkedin"),
                enabled=True):
    """A status from a daemon with scroll time (§15): Reddit, X and LinkedIn."""
    st = st if st is not None else make_status()
    st["groups"].append(group("linkedin", "LinkedIn", daily_minutes=10, max_minutes=5))
    members = [{"id": "reddit", "label": "Reddit"}, {"id": "x", "label": "X"},
               {"id": "linkedin", "label": "LinkedIn"}]
    scroll = {"enabled": enabled, "label": "Scroll time", "daily_minutes": daily,
              "used_today_min": used, "left_today_min": max(0, daily - used),
              "groups": members if enabled else [], "active": None}
    if active:
        scroll["active"] = {"since": NOW - 210, "until": SCROLL_UNTIL, "minutes": 15,
                            "groups": list(open_ids)}
        for g in st["groups"]:
            if g["id"] in open_ids:
                g.update(scroll=True, locked=False,
                         unlocked_until=max(g["unlocked_until"] or 0, SCROLL_UNTIL))
    st["scroll"] = scroll
    return st


SCROLL_GRANT = {"ok": True, "granted_minutes": 15, "requested_minutes": 15, "until": NOW + 900,
                "extended": False, "groups": ["reddit", "x", "linkedin"],
                "used_today_min": 30, "left_today_min": 15}
SCROLL_EXTEND = dict(SCROLL_GRANT, granted_minutes=10, requested_minutes=10,
                     until=SCROLL_UNTIL + 600, extended=True, used_today_min=25, left_today_min=20)
SCROLL_STOPPED = {"ok": True, "stopped": True, "refunded_min": 11,
                  "locked": ["reddit", "x", "linkedin"], "left_today_min": 41}
SCROLL_NOT_ON = {"ok": True, "stopped": False, "refunded_min": 0, "locked": [],
                 "left_today_min": 30}


class TestScroll(CliTestCase):
    def setUp(self):
        super().setUp()
        self.daemon.routes["status"] = with_scroll()

    def test_with_minutes(self):
        self.daemon.routes["scroll"] = SCROLL_GRANT
        code, out, err = self.run_cli("scroll", "15")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.daemon.last("scroll"), {"op": "scroll", "minutes": 15})
        self.assertEqual(out.strip(), "Scroll time on for 15 min (until 17:48): "
                                      "Reddit, X, LinkedIn. 15 min left today.")
        self.assertNotIn("unlock", self.daemon.ops())
        self.assertNotIn("judge", out)

    def test_extended(self):
        self.daemon.routes["scroll"] = SCROLL_EXTEND
        code, out, _ = self.run_cli("scroll", "10")
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "Scroll time extended by 10 min (until 17:54). "
                                      "20 min left today.")

    def test_clamped_grant(self):
        self.daemon.routes["scroll"] = dict(SCROLL_GRANT, granted_minutes=20, requested_minutes=30,
                                            until=NOW + 1200, left_today_min=0)
        code, out, _ = self.run_cli("scroll", "30")
        self.assertEqual(code, 0)
        self.assertEqual(self.daemon.last("scroll")["minutes"], 30)
        self.assertEqual(out.splitlines(), [
            "You asked for 30 min; only 20 were left today.",
            "Scroll time on for 20 min (until 17:53): Reddit, X, LinkedIn. None left today."])

    def test_budget_error(self):
        self.daemon.routes["scroll"] = {"ok": False, "error": "budget",
                                        "message": "No scroll time left today (45 of 45 min used).",
                                        "retry_after": DAY_START + 86400}
        code, out, err = self.run_cli("scroll", "15")
        self.assertEqual((code, err), (1, ""))
        self.assertEqual(out.strip(), "No scroll time left today (45 of 45 min used). "
                                      "It resets at 04:00.")

    def test_not_enabled(self):
        self.daemon.routes["scroll"] = {"ok": False, "error": "not_enabled", "message": "off"}
        code, out, err = self.run_cli("scroll", "15")
        self.assertEqual((code, err), (1, ""))
        self.assertEqual(out.strip(),
                         "Scroll time isn't set up ([scroll] in /etc/focus/config.toml).")

    def test_other_error(self):
        self.daemon.routes["scroll"] = {"ok": False, "error": "internal", "message": "boom"}
        code, _, err = self.run_cli("scroll", "15")
        self.assertEqual(code, 1)
        self.assertIn("internal error: boom", err)

    def test_bad_minutes_are_usage_errors(self):
        for argv in (["scroll", "0"], ["scroll", "-5"], ["scroll", "ten"], ["scroll", "1441"],
                     ["scroll", "1.5"], ["scroll", "15", "20"], ["scroll", "--bogus"]):
            self.assertEqual(self.run_cli(*argv)[0], 2, argv)
        self.assertEqual(self.daemon.requests, [])

    def test_prompt_reasks_on_junk(self):
        self.daemon.routes["scroll"] = SCROLL_GRANT
        code, out, err = self.run_cli("scroll", stdin="lots\n31\n0\n\n15\n", tty_in=True)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.daemon.ops(), ["status", "scroll"])
        self.assertEqual(self.daemon.last("scroll"), {"op": "scroll", "minutes": 15})
        lines = out.splitlines()
        self.assertEqual(lines[0], "Scroll time · Reddit, X, LinkedIn · 30 of 45 min left today "
                                   "· no judge")
        self.assertEqual(lines[1], "How many minutes? (1–30)")
        self.assertEqual(out.count("(a whole number from 1 to 30; Ctrl-C to cancel)"), 4)
        self.assertIn("Scroll time on for 15 min (until 17:48)", out)

    def test_prompt_needs_tty(self):
        code, _, err = self.run_cli("scroll")
        self.assertEqual(code, 2)
        self.assertIn("not a terminal", err)
        self.assertEqual(self.daemon.requests, [])

    def test_prompt_used_up(self):
        self.daemon.routes["status"] = with_scroll(used=45)
        code, out, _ = self.run_cli("scroll", tty_in=True)
        self.assertEqual(code, 1)
        self.assertEqual(out.strip(), "No scroll time left today (45 of 45 min used). "
                                      "It resets at 04:00.")
        self.assertEqual(self.daemon.ops(), ["status"])

    def test_prompt_not_enabled(self):
        self.daemon.routes["status"] = with_scroll(enabled=False)
        code, out, _ = self.run_cli("scroll", tty_in=True)
        self.assertEqual(code, 1)
        self.assertIn("Scroll time isn't set up", out)
        self.assertEqual(self.daemon.ops(), ["status"])

    def test_prompt_while_active_adds(self):
        self.daemon.routes["status"] = with_scroll(active=True)
        self.daemon.routes["scroll"] = SCROLL_EXTEND
        code, out, err = self.run_cli("scroll", stdin="31\n10\n", tty_in=True)
        self.assertEqual(code, 0, err)
        lines = out.splitlines()
        self.assertEqual(lines[0], "Scroll time is on: 12 min left (until 17:44).")
        self.assertEqual(lines[1], "Add how many minutes? (1–30, 0 = stop now and get 11 back)")
        self.assertIn("(a whole number from 1 to 30, or 0 to stop; Ctrl-C to cancel)", out)
        self.assertEqual(self.daemon.last("scroll")["minutes"], 10)
        self.assertIn("Scroll time extended by 10 min (until 17:54). 20 min left today.", out)

    def test_prompt_while_active_zero_stops(self):
        self.daemon.routes["status"] = with_scroll(active=True)
        self.daemon.routes["scroll_stop"] = SCROLL_STOPPED
        code, out, err = self.run_cli("scroll", stdin="x\n0\n", tty_in=True)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.daemon.ops(), ["status", "scroll_stop"])
        self.assertEqual(self.daemon.last("scroll_stop"), {"op": "scroll_stop"})
        self.assertTrue(out.splitlines()[-1].endswith(
            "> Scroll time ended; 11 min back (41 min left today)."))

    def test_prompt_while_active_nothing_left_to_add(self):
        self.daemon.routes["status"] = with_scroll(active=True, used=45)
        self.daemon.routes["scroll_stop"] = dict(SCROLL_STOPPED, left_today_min=11)
        code, out, _ = self.run_cli("scroll", stdin="5\n0\n", tty_in=True)
        self.assertEqual(code, 0)
        self.assertIn("Add how many minutes? (none left to add today; "
                      "0 = stop now and get 11 back)", out)
        self.assertIn("(0 stops it; Ctrl-C keeps it on)", out)
        self.assertEqual(self.daemon.ops(), ["status", "scroll_stop"])

    def test_refund_is_clamped_to_session_minutes(self):
        st = with_scroll(active=True)
        st["scroll"]["active"]["minutes"] = 5
        self.daemon.routes["status"] = st
        _, out, _ = self.run_cli("scroll", stdin="", tty_in=True)
        self.assertIn("0 = stop now and get 5 back)", out)

    def test_prompt_eof(self):
        code, out, _ = self.run_cli("scroll", stdin="", tty_in=True)
        self.assertEqual(code, 1)
        self.assertIn("Cancelled.", out)
        self.assertNotIn("scroll", self.daemon.ops())

    def test_stop(self):
        self.daemon.routes["scroll_stop"] = SCROLL_STOPPED
        code, out, _ = self.run_cli("scroll", "stop")
        self.assertEqual(code, 0)
        self.assertEqual(self.daemon.last("scroll_stop"), {"op": "scroll_stop"})
        self.assertEqual(out.strip(), "Scroll time ended; 11 min back (41 min left today).")
        self.daemon.routes["scroll_stop"] = SCROLL_NOT_ON
        code, out, _ = self.run_cli("scroll", "STOP")
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "Scroll time isn't on.")
        self.assertNotIn("scroll", self.daemon.ops())

    def test_pause(self):
        self.daemon.routes["scroll"] = SCROLL_GRANT
        self.daemon.routes["scroll_stop"] = SCROLL_STOPPED
        for argv in (["scroll", "--pause", "15"], ["scroll", "stop", "--pause"]):
            stdin = FakeIn("\n", tty=True)
            code, out, _ = self.run_cli(*argv, stdin_obj=stdin)
            self.assertEqual(code, 0, argv)
            self.assertTrue(out.rstrip().endswith("Press Enter to close."), argv)
            self.assertEqual(stdin.read(), "")


class TestScrollOldDaemon(CliTestCase):
    """make_status() has no `scroll`, and the fake answers unknown_op to new ops."""

    def test_scroll_ops_unknown(self):
        for argv in (["scroll", "15"], ["scroll", "stop"]):
            code, out, err = self.run_cli(*argv)
            self.assertEqual(code, 1, argv)
            self.assertEqual(out, "")
            self.assertIn("focusd is too old for scroll time; reinstall.", err)

    def test_prompt(self):
        code, _, err = self.run_cli("scroll", tty_in=True)
        self.assertEqual(code, 1)
        self.assertIn("too old for scroll time", err)
        self.assertEqual(self.daemon.ops(), ["status"])

    def test_no_scroll_anywhere(self):
        self.assertNotIn("Scroll", self.run_cli()[1])
        self.assertNotIn("Scroll", self.run_cli("groups")[1])
        _, out, _ = self.run_cli("unlock", stdin="s\n", tty_in=True)
        self.assertNotIn("s)", out)
        self.assertNotIn("Scroll", out)
        self.assertIn("(type a number from the list; Ctrl-C to cancel)", out)


class TestScrollPicker(CliTestCase):
    def menu(self, out, end):
        return out.split("Unlock which group?")[1].split(end)[0]

    def test_entry_and_choose_it(self):
        self.daemon.routes["status"] = with_scroll()
        self.daemon.routes["scroll"] = SCROLL_GRANT
        code, out, err = self.run_cli("unlock", stdin="s\n15\n", tty_in=True)
        self.assertEqual(code, 0, err)
        menu = self.menu(out, "Scroll time ·")
        lines = menu.splitlines()
        self.assertEqual(lines[-2], "  s) " + "Scroll time".ljust(26) +
                         "  30 of 45 min left · Reddit, X, LinkedIn")   # "no judge" didn't fit
        self.assertEqual(lines[-1], "> ")
        self.assertIn("3) LinkedIn ", menu)
        self.assertIn("How many minutes? (1–30)", out)
        self.assertEqual(self.daemon.ops(), ["status", "status", "scroll"])
        self.assertEqual(self.daemon.last("scroll")["minutes"], 15)
        self.assertNotIn("Why do you need", out)
        self.assertIn("Scroll time on for 15 min", out)

    def test_entry_full_text_on_wide_terminal(self):
        self.daemon.routes["status"] = with_scroll()
        _, out, _ = self.run_cli("unlock", stdin="", tty_in=True, env={"COLUMNS": "100"})
        self.assertRegex(out, r"\n  s\) Scroll time +30 of 45 min left · Reddit, X, LinkedIn "
                              r"· no judge\n")

    def test_entry_while_active_and_stop(self):
        self.daemon.routes["status"] = with_scroll(active=True)
        self.daemon.routes["scroll_stop"] = SCROLL_STOPPED
        code, out, err = self.run_cli("unlock", stdin="scroll\n0\n", tty_in=True)
        self.assertEqual(code, 0, err)
        menu = self.menu(out, "Scroll time is on")
        self.assertRegex(menu, r"\n  s\) Scroll time +on, 12 min left — add more or stop\n")
        self.assertIn("2) Reddit (unlocked, 13 min left — extend)", menu)   # judge unlock too
        self.assertIn("3) LinkedIn (in scroll time)", menu)
        self.assertRegex(menu, r"\n {5}X \(in scroll time\) +no time left today")
        self.assertEqual(self.daemon.ops(), ["status", "status", "scroll_stop"])
        self.assertIn("Scroll time ended; 11 min back", out)

    def test_entry_used_up_is_not_selectable(self):
        self.daemon.routes["status"] = with_scroll(used=45)
        self.daemon.routes["unlock"] = GRANT
        code, out, err = self.run_cli("unlock", stdin="s\n1\nlecture 7\n", tty_in=True)
        self.assertEqual(code, 0, err)
        menu = self.menu(out, "No scroll time left today")
        self.assertNotIn("s)", menu)
        self.assertRegex(menu, r"\n {5}Scroll time +none left today\n")
        self.assertIn("No scroll time left today (45 of 45 min used). "
                      "It resets at 04:00.", out)
        self.assertIn("Why do you need YouTube right now?", out)
        self.assertNotIn("scroll", self.daemon.ops())
        self.assertEqual(self.daemon.last("unlock")["group"], "youtube")

    def test_only_scroll_time_left(self):
        st = with_scroll()
        for g in st["groups"]:
            g["used_today_min"] = g["daily_minutes"]
        self.daemon.routes["status"] = st
        self.daemon.routes["scroll"] = dict(SCROLL_GRANT, granted_minutes=5, requested_minutes=5)
        code, out, err = self.run_cli("unlock", stdin="1\ns\n5\n", tty_in=True)
        self.assertEqual(code, 0, err)
        self.assertNotIn("Nothing can be unlocked", out)
        self.assertNotIn("1)", out)
        self.assertIn("(type a number from the list or s; Ctrl-C to cancel)", out)
        self.assertEqual(self.daemon.last("scroll")["minutes"], 5)

    def test_nothing_when_scroll_used_too(self):
        st = with_scroll(used=45)
        for g in st["groups"]:
            g["used_today_min"] = g["daily_minutes"]
        self.daemon.routes["status"] = st
        code, out, _ = self.run_cli("unlock", tty_in=True)
        self.assertEqual(code, 1)
        self.assertIn("No scroll time left today (45 of 45 min used).", out)
        self.assertIn("Nothing can be unlocked right now.", out)

    def test_minutes_option_skips_the_question(self):
        self.daemon.routes["status"] = with_scroll()
        self.daemon.routes["scroll"] = dict(SCROLL_GRANT, granted_minutes=20, requested_minutes=20)
        code, out, _ = self.run_cli("unlock", "-m", "20", stdin="s\n", tty_in=True)
        self.assertEqual(code, 0)
        self.assertNotIn("How many minutes?", out)
        self.assertEqual(self.daemon.last("scroll")["minutes"], 20)

    def test_pause_through_scroll(self):
        self.daemon.routes["status"] = with_scroll()
        self.daemon.routes["scroll"] = SCROLL_GRANT
        stdin = FakeIn("s\n15\n\n", tty=True)
        code, out, _ = self.run_cli("unlock", "--pause", stdin_obj=stdin)
        self.assertEqual(code, 0)
        self.assertTrue(out.rstrip().endswith("Press Enter to close."))
        self.assertEqual(stdin.read(), "")

    def test_scroll_only_group_gets_a_judge_unlock_on_top(self):
        self.daemon.routes["status"] = with_scroll(active=True)
        self.daemon.routes["unlock"] = GRANT
        code, out, _ = self.run_cli("unlock", "linkedin", "replying to a recruiter")
        self.assertEqual(code, 0)
        self.assertEqual(self.daemon.last("unlock")["group"], "linkedin")
        self.assertIn("LinkedIn unlocked for 15 min (until 17:48).", out)


class TestScrollStatus(CliTestCase):
    def test_active_row(self):
        self.daemon.routes["status"] = with_scroll(active=True)
        code, out, err = self.run_cli()
        self.assertEqual(code, 0, err)
        lines = out.splitlines()
        self.assertEqual(lines[0], "Unlocked  Reddit  12:31 left · until 17:45")
        self.assertEqual(lines[1], "Scroll    on · 11:30 left · until 17:44 · "
                                   "Reddit, X, LinkedIn · 30 min left today")
        self.assertEqual(lines[2], "Locked    YouTube, Porn")
        self.assertEqual(out.count("Scroll"), 1)

    def test_partial_session_names_its_groups(self):
        self.daemon.routes["status"] = with_scroll(active=True, open_ids=("x",))
        _, out, _ = self.run_cli()
        self.assertIn("until 17:44 · X · 30 min left today", out)
        self.assertIn("Locked    YouTube, Porn, LinkedIn", out)

    def test_inactive_row(self):
        self.daemon.routes["status"] = with_scroll()
        _, out, _ = self.run_cli()
        lines = out.splitlines()
        self.assertIn("Locked    YouTube, X, Porn, LinkedIn", lines)
        today = next(i for i, x in enumerate(lines) if x.startswith("Today"))
        self.assertEqual(lines[today + 1], "Scroll    30 of 45 min left today")

    def test_expired_session_reads_as_off(self):
        st = with_scroll(active=True)
        st["scroll"]["active"]["until"] = NOW - 1
        self.daemon.routes["status"] = st
        self.assertIn("Scroll    30 of 45 min left today", self.run_cli()[1])

    def test_disabled(self):
        self.daemon.routes["status"] = with_scroll(enabled=False)
        self.assertNotIn("Scroll", self.run_cli()[1])


class TestScrollLock(CliTestCase):
    def setUp(self):
        super().setUp()
        self.daemon.routes["status"] = with_scroll(active=True)

    def test_lock_all_mentions_scroll(self):
        self.daemon.routes["lock"] = {"ok": True, "locked": ["reddit", "x", "linkedin"],
                                      "scroll_stopped": True, "refunded_min": 11}
        code, out, _ = self.run_cli("lock")
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "Locked Reddit, X, LinkedIn. Scroll time stopped; 11 min back.")

    def test_stopped_without_refund(self):
        self.daemon.routes["lock"] = {"ok": True, "locked": ["linkedin"],
                                      "scroll_stopped": True, "refunded_min": 0}
        self.assertEqual(self.run_cli("lock", "linkedin")[1].strip(),
                         "Locked LinkedIn. Scroll time stopped.")

    def test_one_group_out_of_the_session(self):
        self.daemon.routes["lock"] = {"ok": True, "locked": ["x"], "scroll_stopped": False,
                                      "refunded_min": 0}
        self.assertEqual(self.run_cli("lock", "x")[1].strip(), "Locked X.")

    def test_nothing_changed(self):
        self.daemon.routes["lock"] = {"ok": True, "locked": [], "scroll_stopped": False,
                                      "refunded_min": 0}
        self.assertEqual(self.run_cli("lock")[1].strip(), "Everything was already locked.")


class TestScrollLog(CliTestCase):
    def test_types_and_lines(self):
        self.daemon.routes["status"] = with_scroll()
        self.daemon.routes["log"] = {"ok": True, "events": [
            {"t": NOW - 600, "type": "scroll", "minutes": 15, "requested": 15, "until": NOW + 300,
             "groups": ["reddit", "x", "linkedin"], "extended": False},
            {"t": NOW - 300, "type": "scroll", "minutes": 10, "requested": 30, "until": NOW + 900,
             "groups": ["reddit", "x", "linkedin"], "extended": True},
            {"t": NOW - 60, "type": "scroll_end", "by": "user", "since": NOW - 600,
             "minutes": 25, "refund": 11},
            {"t": NOW, "type": "scroll_end", "by": "expire", "since": NOW, "minutes": 1,
             "refund": 0},
            {"t": NOW, "type": "scroll_end", "by": "shutdown", "since": NOW, "minutes": 5,
             "refund": 3},
            {"t": NOW, "type": "scroll_end", "by": "config", "since": NOW, "minutes": 5,
             "refund": 4},
        ]}
        code, out, err = self.run_cli("log")
        self.assertEqual(code, 0, err)
        types = self.daemon.last("log")["types"]
        self.assertIn("scroll", types)
        self.assertIn("scroll_end", types)
        lines = out.splitlines()
        self.assertIn("  17:23  scroll time on for 15 min, until 17:38 (Reddit, X, LinkedIn)", lines)
        self.assertIn("  17:28  scroll time extended by 10 min, until 17:48; asked for 30", lines)
        self.assertIn("  17:32  scroll time ended (by you), 11 min back", lines)
        self.assertIn("  17:33  scroll time ended (time up)", lines)
        self.assertIn("  17:33  scroll time ended (focusd stopping), 3 min back", lines)
        self.assertIn("  17:33  scroll time ended (config changed), 4 min back", lines)


class TestScrollGroups(CliTestCase):
    def test_active(self):
        self.daemon.routes["status"] = with_scroll(active=True)
        code, out, _ = self.run_cli("groups")
        self.assertEqual(code, 0)
        lines = out.splitlines()
        self.assertEqual(len(lines), 8)              # 6 groups, a blank line, scroll
        self.assertEqual(lines[-2], "")
        self.assertEqual(lines[-1], "Scroll time  on, 11:30 left · Reddit, X, LinkedIn · "
                                    "15/45 min today · no judge")
        self.assertRegex(lines[1], r"^reddit +Reddit +unlocked +12:31 left")
        self.assertRegex(lines[2], r"^x +X +scroll +11:30 left")
        self.assertRegex(lines[5], r"^linkedin +LinkedIn +scroll +11:30 left")

    def test_inactive(self):
        self.daemon.routes["status"] = with_scroll()
        lines = self.run_cli("groups")[1].splitlines()
        self.assertEqual(lines[-1], "Scroll time  Reddit, X, LinkedIn · 15/45 min today · no judge")
        self.assertRegex(lines[5], r"^linkedin +LinkedIn +locked ")


class TestUsage(CliTestCase):
    def test_unknown_command(self):
        code, _, err = self.run_cli("frobnicate")
        self.assertEqual(code, 2)
        self.assertIn("unknown command", err)

    def test_bad_option(self):
        self.assertEqual(self.run_cli("status", "--bogus")[0], 2)

    def test_help(self):
        code, out, _ = self.run_cli("--help")
        self.assertEqual(code, 0)
        self.assertIn("focus unlock", out)
        self.assertIn("focus scroll [MIN]", out)


if __name__ == "__main__":
    unittest.main()
