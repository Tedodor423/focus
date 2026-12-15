"""focusd scroll time (§15): a judge-free daily allowance shared by a few
groups, spent in chunks, with refunds for ending early."""

import os
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "fakes"))
import daemon_harness as H  # noqa: E402

sys.path.insert(0, H.REPO)
from focus.state import day_start, scroll_used  # noqa: E402

SCROLL = '''
[scroll]
label = "Scroll time"
daily_minutes = 45
groups = ["reddit", "youtube", "games", "nope", "off", "reddit"]
'''
GRANT = {"decision": "grant", "minutes": 5, "message": "Fine."}
REASON = "I need to read a thread about a bug in my code."


class Base(unittest.TestCase):
    def daemon(self, *responses, start=True, scroll=SCROLL, **kw):
        d = H.Daemon(responses=list(responses) or None, learn=scroll, **kw)
        self.addCleanup(d.cleanup)
        return d.start() if start else d

    def status(self, d):
        return d.request({"op": "status"})

    def group(self, d, gid):
        return next(g for g in self.status(d)["groups"] if g["id"] == gid)

    def scroll(self, d, minutes):
        return d.request({"op": "scroll", "minutes": minutes})


class ConfigAndStatus(Base):
    def test_status_and_config_errors(self):
        d = self.daemon()
        sc = self.status(d)["scroll"]
        self.assertEqual(sc, {"enabled": True, "label": "Scroll time", "daily_minutes": 45,
                              "used_today_min": 0, "left_today_min": 45,
                              "groups": [{"id": "reddit", "label": "Reddit"},
                                         {"id": "youtube", "label": "YouTube"}],
                              "active": None})
        errors = " ".join(e["error"] for e in d.events("config_error"))
        self.assertIn("'games' is not unlockable", errors)
        self.assertIn("unknown group 'nope'", errors)
        self.assertNotIn("'off'", errors)        # disabled is fine: it's open anyway

    def test_not_set_up(self):
        d = self.daemon(scroll="")
        self.assertEqual(self.status(d)["scroll"]["enabled"], False)
        self.assertEqual(self.status(d)["scroll"]["groups"], [])
        r = self.scroll(d, 10)
        self.assertEqual((r["ok"], r["error"]), (False, "not_enabled"))
        self.assertIn(b"0.0.0.0 reddit.com", d.hosts())

    def test_zero_minutes_is_off(self):
        d = self.daemon(scroll='[scroll]\ndaily_minutes = 0\ngroups = ["reddit"]\n')
        self.assertEqual(self.scroll(d, 10)["error"], "not_enabled")

    def test_bad_requests(self):
        d = self.daemon()
        for bad in (0, -1, 1441, "5", True, 2.5, None):
            r = self.scroll(d, bad)
            self.assertEqual((r["ok"], r["error"]), (False, "bad_request"), bad)
        self.assertEqual(d.events("scroll"), [])


class Grants(Base):
    def test_opens_all_groups_without_judge(self):
        d = self.daemon()
        t0 = time.time()
        r = self.scroll(d, 15)
        self.assertEqual((r["ok"], r["granted_minutes"], r["requested_minutes"], r["extended"],
                          r["groups"], r["used_today_min"], r["left_today_min"]),
                         (True, 15, 15, False, ["reddit", "youtube"], 15, 30))
        self.assertAlmostEqual(r["until"], t0 + 900, delta=3)
        self.assertNotIn(b"reddit", d.hosts())
        pol = d.policy()
        self.assertNotIn("reddit.com", pol["URLBlocklist"])
        self.assertNotIn("youtube.com", pol["URLBlocklist"])
        self.assertIn("poki.com", d.hosts().decode())     # other groups stay locked
        st = self.status(d)
        self.assertEqual(st["unlocks"], [])                # judge unlocks only
        for gid in ("reddit", "youtube"):
            g = self.group(d, gid)
            self.assertEqual((g["locked"], g["unlocked_until"], g.get("scroll"), g["used_today_min"]),
                             (False, r["until"], True, 0))
        self.assertTrue(self.group(d, "games")["locked"])
        self.assertNotIn("scroll", self.group(d, "games"))
        self.assertEqual(st["scroll"]["active"]["groups"], ["reddit", "youtube"])
        self.assertEqual(st["scroll"]["active"]["minutes"], 15)
        self.assertEqual(st["judge_calls_last_hour"], 0)
        self.assertEqual(d.judge_calls(), [])
        ev = d.events("scroll")[0]
        self.assertEqual((ev["minutes"], ev["requested"], ev["groups"], ev["extended"]),
                         (15, 15, ["reddit", "youtube"], False))
        self.assertEqual(d.state()["scroll"]["minutes"], 15)

    def test_extend(self):
        d = self.daemon()
        r1 = self.scroll(d, 5)
        r2 = self.scroll(d, 7)
        self.assertEqual((r2["extended"], r2["granted_minutes"], r2["left_today_min"]), (True, 7, 33))
        self.assertAlmostEqual(r2["until"], r1["until"] + 420, delta=0.01)
        self.assertEqual(self.status(d)["scroll"]["active"]["minutes"], 12)
        self.assertEqual([e["extended"] for e in d.events("scroll")], [False, True])

    def test_clamped_to_what_is_left_then_budget(self):
        d = self.daemon(start=False)
        now = time.time()
        d.write_events([{"t": now - 120, "type": "scroll", "minutes": 40, "until": now - 60}])
        d.start()
        r = self.scroll(d, 30)
        self.assertEqual((r["granted_minutes"], r["requested_minutes"], r["left_today_min"]), (5, 30, 0))
        r = self.scroll(d, 1)
        self.assertEqual((r["ok"], r["error"]), (False, "budget"))
        self.assertIn("45 of 45 min used", r["message"])
        self.assertGreater(r["retry_after"], time.time())
        self.assertEqual((r["used_today_min"], r["daily_minutes"]), (45, 45))

    def test_yesterday_does_not_count(self):
        d = self.daemon(start=False)
        now = time.time()
        start = day_start(now, (4, 0))
        d.write_events([
            {"t": start - 300, "type": "scroll", "minutes": 45, "until": start - 100},
            # a session from before the day start, ended early after it: its refund isn't today's
            {"t": start - 200, "type": "scroll", "minutes": 20, "until": start + 1000},
            {"t": start + 1, "type": "scroll_end", "by": "user", "since": start - 200,
             "minutes": 20, "refund": 16},
        ])
        d.start()
        self.assertEqual(self.status(d)["scroll"]["used_today_min"], 0)

    def test_extension_after_day_start_is_refunded(self):
        start = 100000.0
        evs = [{"t": start - 600, "type": "scroll", "minutes": 20, "since": start - 600},
               {"t": start + 300, "type": "scroll", "minutes": 30, "since": start - 600,
                "extended": True},
               {"t": start + 360, "type": "scroll_end", "since": start - 600, "refund": 34}]
        self.assertEqual(scroll_used(evs, start), 0)        # 30 charged today, all unused
        evs[2]["refund"] = 25
        self.assertEqual(scroll_used(evs, start), 5)
        evs[2]["refund"] = 10                              # yesterday's minutes aren't today's
        self.assertEqual(scroll_used(evs, start), 20)

    def test_scroll_used_helper(self):
        evs = [{"t": 10, "type": "scroll", "minutes": 5},
               {"t": 20, "type": "scroll_end", "since": 10, "refund": 9},
               {"t": 5, "type": "scroll", "minutes": 30},
               {"t": 30, "type": "scroll", "minutes": "x"}]
        self.assertEqual(scroll_used(evs, 10), 0)          # never below zero
        self.assertEqual(scroll_used(evs[:1], 10), 5)


class Ending(Base):
    def test_stop_refunds_unused_minutes(self):
        d = self.daemon()
        self.scroll(d, 20)
        r = d.request({"op": "scroll_stop"})
        self.assertEqual((r["ok"], r["stopped"], r["refunded_min"], r["locked"], r["left_today_min"]),
                         (True, True, 19, ["reddit", "youtube"], 44))
        self.assertIn(b"0.0.0.0 reddit.com", d.hosts())
        self.assertIn("youtube.com", d.policy()["URLBlocklist"])
        ev = d.events("scroll_end")[0]
        self.assertEqual((ev["by"], ev["minutes"], ev["refund"]), ("user", 20, 19))
        st = self.status(d)
        self.assertEqual((st["scroll"]["active"], st["scroll"]["used_today_min"]), (None, 1))
        self.assertNotIn("scroll", d.state())
        r = d.request({"op": "scroll_stop"})
        self.assertEqual((r["stopped"], r["refunded_min"], r["locked"]), (False, 0, []))

    def test_expiry_relocks(self):
        d = self.daemon(start=False)
        now = time.time()
        d.write_state({"scroll": {"since": now - 60, "until": now + 1.5, "minutes": 1,
                                  "groups": ["reddit", "youtube"]}})
        d.start()
        self.assertFalse(self.group(d, "reddit")["locked"])
        self.assertNotIn(b"reddit", d.hosts())
        ev = d.wait_event("scroll_end", timeout=5)[0]
        self.assertEqual((ev["by"], ev["refund"]), ("expire", 0))
        d.wait_for(lambda: b"0.0.0.0 reddit.com" in d.hosts())
        self.assertTrue(self.group(d, "reddit")["locked"])

    def test_lock_all_stops_and_refunds(self):
        d = self.daemon()
        self.scroll(d, 10)
        r = d.request({"op": "lock", "group": "all"})
        self.assertEqual((r["locked"], r["scroll_stopped"], r["refunded_min"]),
                         (["reddit", "youtube"], True, 9))
        self.assertIn(b"0.0.0.0 reddit.com", d.hosts())
        r = d.request({"op": "lock", "group": "all"})
        self.assertEqual((r["locked"], r["scroll_stopped"], r["refunded_min"]), ([], False, 0))

    def test_lock_one_group_then_the_last(self):
        d = self.daemon()
        self.scroll(d, 10)
        r = d.request({"op": "lock", "group": "reddit"})
        self.assertEqual((r["locked"], r["scroll_stopped"]), (["reddit"], False))
        self.assertIn(b"0.0.0.0 reddit.com", d.hosts())
        self.assertNotIn("youtube.com", d.policy()["URLBlocklist"])
        self.assertEqual(self.status(d)["scroll"]["active"]["groups"], ["youtube"])
        self.assertEqual(d.events("lock")[-1], {**d.events("lock")[-1], "group": "reddit",
                                                 "by": "user", "scroll": True})
        r = d.request({"op": "lock", "group": "games"})      # not open: nothing changes
        self.assertEqual((r["locked"], r["scroll_stopped"]), ([], False))
        r = d.request({"op": "lock", "group": "youtube"})
        self.assertEqual((r["locked"], r["scroll_stopped"], r["refunded_min"]), (["youtube"], True, 9))
        self.assertIsNone(self.status(d)["scroll"]["active"])
        # Asking again re-opens every scroll group.
        r = self.scroll(d, 2)
        self.assertEqual((r["extended"], r["groups"]), (False, ["reddit", "youtube"]))

    def test_extension_reopens_a_group_locked_by_hand(self):
        d = self.daemon()
        self.scroll(d, 10)
        d.request({"op": "lock", "group": "reddit"})
        r = self.scroll(d, 1)
        self.assertEqual((r["extended"], r["groups"]), (True, ["reddit", "youtube"]))
        self.assertFalse(self.group(d, "reddit")["locked"])

    def test_shutdown_refunds_and_fails_closed(self):
        d = self.daemon()
        self.scroll(d, 10)
        self.assertEqual(d.stop(), 0)
        ev = d.events("scroll_end")[0]
        self.assertEqual((ev["by"], ev["refund"]), ("shutdown", 9))
        self.assertIn(b"0.0.0.0 reddit.com", d.hosts())
        self.assertNotIn("scroll", d.state())

    def test_unclean_restart_keeps_the_session(self):
        d = self.daemon(start=False)
        now = time.time()
        d.write_events([{"t": now - 100, "type": "start", "version": "0.1.0"},
                        {"t": now - 60, "type": "scroll", "minutes": 10, "until": now + 540,
                         "groups": ["reddit", "youtube"]}])
        d.write_state({"scroll": {"since": now - 60, "until": now + 540, "minutes": 10,
                                  "groups": ["reddit", "youtube", 7]}})
        d.start()
        sc = self.status(d)["scroll"]
        self.assertEqual((sc["active"]["groups"], sc["used_today_min"]), (["reddit", "youtube"], 10))
        self.assertNotIn(b"reddit", d.hosts())

    def test_stop_of_a_session_from_before_the_day_start(self):
        d = self.daemon(start=False)
        now = time.time()
        since = day_start(now, (4, 0)) - 60
        d.write_events([{"t": since, "type": "scroll", "minutes": 25, "since": since,
                         "until": now + 600}])
        d.write_state({"scroll": {"since": since, "until": now + 600, "minutes": 25,
                                  "groups": ["reddit", "youtube"]}})
        d.start()
        r = self.scroll(d, 10)                    # charged today
        self.assertEqual((r["extended"], r["used_today_min"]), (True, 10))
        r = d.request({"op": "scroll_stop"})
        self.assertEqual((r["refunded_min"], r["left_today_min"]), (10, 45))
        self.assertEqual(d.events("scroll_end")[0]["refund"], 19)   # unused, as the judge sees it

    def test_non_finite_state_is_ignored(self):
        d = self.daemon(start=False)
        now = time.time()
        with open(d.path("/var/lib/focus/state.json"), "w") as f:
            f.write('{"scroll": {"since": %f, "until": NaN, "minutes": 5, "groups": ["reddit"]},'
                    ' "unlocks": {"youtube": {"since": %f, "until": Infinity}}}' % (now, now))
        d.start()
        st = self.status(d)
        self.assertEqual((st["scroll"]["active"], st["unlocks"]), (None, []))
        self.assertIn(b"0.0.0.0 reddit.com", d.hosts())
        self.assertIn("youtube.com", d.policy()["URLBlocklist"])
        d.stop()               # (a clean stop rewrites state.json, so write it after)
        with open(d.path("/var/lib/focus/state.json"), "w") as f:
            f.write('{"scroll": {"since": %f, "until": %f, "minutes": Infinity,'
                    ' "groups": ["reddit"]}}' % (now, now + 600))
        d.start()
        self.assertEqual(self.status(d)["scroll"]["active"]["minutes"], 0)

    def test_stop_or_lock_of_an_expired_session(self):
        d = self.daemon(start=False, reconcile=3600)
        now = time.time()
        d.write_state({"scroll": {"since": now - 60, "until": now + 1.2, "minutes": 1,
                                  "groups": ["reddit", "youtube"]}})
        d.start()
        time.sleep(1.4)        # expired; the main loop may or may not have caught it yet
        r = d.request({"op": "lock", "group": "reddit"})
        self.assertEqual(r["scroll_stopped"], False)
        self.assertEqual([e for e in d.events("lock") if e.get("scroll")], [])
        self.assertEqual([e["by"] for e in d.events("scroll_end")], ["expire"])
        r = d.request({"op": "scroll_stop"})
        self.assertEqual((r["stopped"], r["locked"]), (False, []))

    def test_config_reload_drops_groups_then_ends(self):
        d = self.daemon()
        self.scroll(d, 10)
        d.write_config(learn='\n[scroll]\ndaily_minutes = 45\ngroups = ["youtube"]\n')
        d.wait_for(lambda: self.status(d)["scroll"]["active"]["groups"] == ["youtube"])
        d.wait_for(lambda: b"0.0.0.0 reddit.com" in d.hosts())
        d.write_config(learn="")
        ev = d.wait_event("scroll_end", timeout=5)[0]
        self.assertEqual((ev["by"], ev["refund"]), ("config", 9))
        self.assertIn("youtube.com", d.policy()["URLBlocklist"])


class WithJudgeAndMonitor(Base):
    def test_judge_unlock_and_scroll_are_independent(self):
        d = self.daemon(GRANT)
        u = d.request({"op": "unlock", "group": "reddit", "reason": REASON, "minutes": 5})
        self.assertEqual(u["decision"], "grant")
        s = self.scroll(d, 10)
        g = self.group(d, "reddit")
        self.assertEqual((g["unlocked_until"], g["used_today_min"], g["scroll"]), (s["until"], 5, True))
        r = d.request({"op": "scroll_stop"})
        self.assertEqual(r["locked"], ["youtube"])      # reddit keeps its judge unlock
        g = self.group(d, "reddit")
        self.assertEqual((g["locked"], g["unlocked_until"]), (False, u["until"]))
        self.assertNotIn("scroll", g)
        self.assertNotIn(b"reddit", d.hosts())
        self.assertEqual(self.status(d)["scroll"]["used_today_min"], 1)

    def test_judge_prompt_mentions_scroll_time(self):
        d = self.daemon(GRANT)
        self.scroll(d, 10)
        d.request({"op": "unlock", "group": "reddit", "reason": REASON})
        stdin = d.judge_calls()[0]["stdin"]
        self.assertIn("Scroll time: Theo also has 45 min a day of judge-free scroll time for "
                      "Reddit, YouTube together. Used today: 10 min, left: 35 min.", stdin)
        self.assertIn("Scroll time is running right now", stdin)
        self.assertIn("so Reddit is already open", stdin)
        self.assertIn("took scroll time for 10 min (no judge; Reddit, YouTube).", stdin)
        d.request({"op": "scroll_stop"})
        d.set_responses(GRANT)
        d.request({"op": "unlock", "group": "games", "reason": REASON})   # refused: not unlockable
        d.request({"op": "unlock", "group": "reddit", "reason": REASON})
        stdin = d.judge_calls()[0]["stdin"]
        self.assertIn("ended scroll time early, 9 min unused.", stdin)
        self.assertNotIn("running right now", stdin)

    def test_judge_knows_a_group_locked_out_of_scroll(self):
        d = self.daemon(GRANT)
        self.scroll(d, 10)
        d.request({"op": "lock", "group": "reddit"})
        d.request({"op": "unlock", "group": "reddit", "reason": REASON})
        self.assertNotIn("running right now", d.judge_calls()[0]["stdin"])
        d.set_responses(GRANT)
        d.request({"op": "unlock", "group": "youtube", "reason": REASON})
        self.assertIn("running right now", d.judge_calls()[0]["stdin"])
        self.assertIn("so YouTube is already open", d.judge_calls()[0]["stdin"])

    def test_scroll_session_from_yesterday_is_reported(self):
        d = self.daemon(GRANT, start=False)
        now = time.time()
        d.write_state({"scroll": {"since": day_start(now, (4, 0)) - 60, "until": now + 600,
                                  "minutes": 20, "groups": ["reddit", "youtube"]}})
        d.start()
        d.request({"op": "unlock", "group": "reddit", "reason": REASON})
        self.assertIn("running right now", d.judge_calls()[0]["stdin"])

    def test_no_scroll_line_for_other_groups(self):
        d = self.daemon(GRANT, scroll='[scroll]\ndaily_minutes = 45\ngroups = ["youtube"]\n')
        d.request({"op": "unlock", "group": "reddit", "reason": REASON})
        self.assertNotIn("judge-free scroll time", d.judge_calls()[0]["stdin"])

    def test_penalty_never_blocks_a_scroll_group(self):
        d = self.daemon()
        self.scroll(d, 10)
        H.fake_dnslog(d.root, [(time.time() - 5, "www.reddit.com")])
        r = d.request({"op": "penalize", "app": "Reddit", "title": "r/all", "description": "feed",
                       "source": "vision", "domain": "reddit.com", "reason": "streak"})
        self.assertEqual((r["ok"], r["penalty"]["domain"], r["domain_dropped"]),
                         (True, None, "unlocked_group"))


if __name__ == "__main__":
    unittest.main()
