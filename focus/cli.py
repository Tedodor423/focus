"""`focus` command-line client (ARCHITECTURE.md §9).

Talks to focusd over its Unix socket (§7): one JSON request per connection,
one JSON reply, 150 s client timeout. Stdlib only; imports nothing from the
daemon modules.

Exit codes: 0 ok/grant, 1 deny/refused/error, 2 usage, 3 daemon unreachable,
130 Ctrl-C.
"""

import argparse
import datetime
import json
import math
import os
import re
import shutil
import socket
import sys
import textwrap
import threading
import time

DEFAULT_SOCKET = "/run/focusd/focusd.sock"
REQUEST_TIMEOUT = 150.0          # seconds; judge calls are slow (§7)
MAX_REQUEST = 64 * 1024          # the daemon rejects bigger requests
MAX_RESPONSE = 32 * 1024 * 1024  # sanity cap for log replies
REASON_MIN, REASON_MAX = 3, 2000
MAX_ROUNDS = 20                  # guard against a daemon that never stops asking
LEARNED_IN_PICKER = 5            # the unlock picker lists at most this many learned sites
PENALTY_ID_RE = re.compile(r"^p[0-9a-f]{8}$")
# Same rule as the daemon's config.valid_hostname (cli.py can't import it).
_LABEL = r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?"
_TLD = r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?"
DOMAIN_RE = re.compile(rf"^(?:{_LABEL}\.)+{_TLD}$")
UNREACHABLE_JSON = '{"ok":false,"error":"daemon_unreachable"}'

# Every event type in §8 except "observe"; `focus log` shows these by default
# (observe events are what `focus watch` is for, and there are many of them).
LOG_TYPES = [
    "start", "stop", "unclean_start", "config_reload", "config_error",
    "request", "followup", "verdict", "unlock", "refused", "expire", "lock",
    "restore", "hosts_error", "list_update", "list_error", "judge_error",
    "penalty", "penalty_end", "appeal", "appeal_verdict",
    "learn_review", "learn_add", "learn_remove", "learn_remove_request", "learn_error",
    "scroll", "scroll_end",
]

EXIT_OK, EXIT_FAIL, EXIT_USAGE, EXIT_UNREACHABLE, EXIT_INTERRUPT = 0, 1, 2, 3, 130

USAGE = """\
usage: focus [command] [options]

  focus [status] [--json]               what is blocked right now
  focus unlock [group] [-m MIN] [reason…]
                                        ask the judge to unlock a group
  focus scroll [MIN]                    scroll time: open the scroll groups (no judge)
  focus scroll stop                     end scroll time now and get the rest back
  focus lock [group|all]                lock again now (default: all)
  focus log [-n N] [--today] [--all] [--json]
                                        timeline of recent events
  focus groups                          all groups and their budgets
  focus appeal [penalty-id] [reason…]   appeal a monitor penalty
  focus watch [-n N] [--json]           screen monitor state and recent checks
  focus learned [--json]                sites blocked by adaptive blocking
  focus learned add <domain> [label…] [--json]
                                        block one more site (no judge needed)
  focus learned remove <domain> [reason…]
                                        ask the judge to remove a learned site
  focus learn [--json]                  run a review of watched sites now
  focus check [--json]                  test the judge with one real call (grants nothing)

unlock, scroll, appeal and learned remove also take --pause (wait for Enter
before exiting, for floating terminals).
"""


# --------------------------------------------------------------------------
# errors


class CliExit(Exception):
    """Stop the command with an exit code and an optional message."""

    def __init__(self, code, message=None, to_stderr=True):
        super().__init__(message)
        self.code = code
        self.message = message
        self.to_stderr = to_stderr


class Unreachable(CliExit):
    def __init__(self, detail):
        super().__init__(EXIT_UNREACHABLE, "focus: can't reach focusd (%s)." % detail)
        self.detail = detail


class Cancelled(Exception):
    """End of input at a prompt."""


# --------------------------------------------------------------------------
# socket client


def socket_path():
    override = os.environ.get("FOCUS_SOCKET")
    if override:
        return override
    return os.environ.get("FOCUS_ROOT", "") + DEFAULT_SOCKET


def request_raw(obj, timeout=None):
    """Send one request; return (response dict, raw response line)."""
    if timeout is None:
        timeout = REQUEST_TIMEOUT
    data = (json.dumps(obj) + "\n").encode("utf-8")
    if len(data) > MAX_REQUEST:
        raise CliExit(EXIT_USAGE, "focus: request too large.")
    path = socket_path()
    deadline = time.monotonic() + timeout
    buf = bytearray()
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        sock.connect(path)
        sock.sendall(data)
        while b"\n" not in buf:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError
            sock.settimeout(left)
            chunk = sock.recv(65536)
            if not chunk:
                break
            buf += chunk
            if len(buf) > MAX_RESPONSE:
                raise Unreachable("response too large")
    except FileNotFoundError:
        raise Unreachable("no socket at %s" % path) from None
    except ConnectionRefusedError:
        raise Unreachable("connection refused at %s" % path) from None
    except PermissionError:
        raise Unreachable("permission denied on %s" % path) from None
    except (TimeoutError, socket.timeout):
        raise Unreachable("no answer within %d s" % round(timeout)) from None
    except OSError as e:
        raise Unreachable("%s: %s" % (path, e.strerror or e)) from None
    finally:
        sock.close()
    line = bytes(buf).split(b"\n", 1)[0]
    if not line.strip():
        raise Unreachable("empty response")
    try:
        resp = json.loads(line)
    except ValueError:
        raise Unreachable("invalid response") from None
    if not isinstance(resp, dict) or "ok" not in resp:
        raise Unreachable("invalid response")
    return resp, line.decode("utf-8", "replace")


def request(obj, timeout=None):
    return request_raw(obj, timeout)[0]


def get_status():
    resp = request({"op": "status"})
    if not resp.get("ok"):
        raise CliExit(EXIT_FAIL, error_text(resp))
    return resp


ERROR_TEXT = {
    "forbidden": "focusd refused this user (forbidden).",
    "unknown_session": "This conversation with the judge expired. Start again.",
    "unknown_penalty": "That penalty isn't active any more.",
    "not_enforcing": "The monitor isn't in enforce mode.",
    "not_learning": "Adaptive blocking is off in the config.",
    "busy": "A review is already running. Try again when it has finished.",
    "unknown_op": "focusd doesn't know this request (version mismatch?).",
}


def error_text(resp):
    code = resp.get("error") or "error"
    msg = resp.get("message")
    if code in ERROR_TEXT:
        return ERROR_TEXT[code] + ((" " + msg) if msg and code == "unknown_op" else "")
    if code == "internal":
        return "focusd hit an internal error%s." % ((": " + msg) if msg else "")
    return msg or code.replace("_", " ")


# --------------------------------------------------------------------------
# terminal helpers

_color = False
_readline_loaded = False

STYLES = {"bold": "1", "dim": "2", "red": "31", "green": "32", "yellow": "33", "cyan": "36"}


def _isatty(stream):
    try:
        return bool(stream is not None and stream.isatty())
    except (AttributeError, ValueError, OSError):
        return False


def _color_wanted():
    return (_isatty(sys.stdout) and not os.environ.get("NO_COLOR")
            and os.environ.get("TERM") != "dumb")


def c(text, *styles):
    if not _color or not styles:
        return text
    return "\033[%sm%s\033[0m" % (";".join(STYLES[s] for s in styles), text)


def out(text=""):
    print(text, file=sys.stdout, flush=True)


def err(text):
    print(text, file=sys.stderr, flush=True)


def width():
    return max(40, min(shutil.get_terminal_size((80, 24)).columns, 100))


def one_line(text, limit=100):
    text = " ".join(str(text or "").split())
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def stdin_is_tty():
    return _isatty(sys.stdin)


def _enable_line_editing():
    global _readline_loaded
    if _readline_loaded:
        return
    _readline_loaded = True
    if sys.stdin is sys.__stdin__ and _isatty(sys.stdin) and _isatty(sys.stdout):
        try:
            import readline  # noqa: F401  (gives input() arrow keys and history)
        except Exception:
            pass


def read_line(prompt):
    """input() with clean Ctrl-C/Ctrl-D handling."""
    _enable_line_editing()
    try:
        return input(prompt)
    except EOFError:
        out()
        raise Cancelled() from None
    except KeyboardInterrupt:
        out()
        raise


def ask_text(question, min_len=REASON_MIN, max_len=REASON_MAX):
    """Prompt until we get text of an acceptable length."""
    if question:
        out(c(question, "bold"))
    while True:
        text = read_line(c("> ", "cyan")).strip()
        if len(text) < min_len:
            out(c("(a few words, please; Ctrl-C to cancel)", "dim"))
            continue
        if len(text) > max_len:
            out(c("(too long: at most %d characters)" % max_len, "dim"))
            continue
        return text


def require_tty(what):
    if not stdin_is_tty():
        raise CliExit(EXIT_USAGE, "focus: %s, and stdin is not a terminal to ask." % what)


class Waiting:
    """Shows "Asking the judge…" while a slow request runs."""

    def __init__(self, text):
        self.text = text
        self.tty = _isatty(sys.stdout)
        self.stop = threading.Event()
        self.thread = None

    def _spin(self):
        start = time.monotonic()
        while not self.stop.wait(1.0):
            secs = int(time.monotonic() - start)
            try:
                sys.stdout.write("\r%s %s" % (c(self.text, "dim"), c("%ds" % secs, "dim")))
                sys.stdout.flush()
            except (OSError, ValueError):
                return

    def __enter__(self):
        if self.tty:
            sys.stdout.write(c(self.text, "dim"))
            sys.stdout.flush()
            self.thread = threading.Thread(target=self._spin, daemon=True)
            self.thread.start()
        else:
            out(self.text)
        return self

    def __exit__(self, *exc):
        if self.thread:
            self.stop.set()
            self.thread.join()
            sys.stdout.write("\r\033[K")
            sys.stdout.flush()
        return False


# --------------------------------------------------------------------------
# time formatting


def _now():
    return time.time()


def _num(x, default=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def clock(t, now=None):
    """Local HH:MM, with 'tomorrow' or a date when it isn't today."""
    if now is None:
        now = _now()
    dt = datetime.datetime.fromtimestamp(t)
    today = datetime.datetime.fromtimestamp(now).date()
    hm = dt.strftime("%H:%M")
    if dt.date() == today:
        return hm
    if dt.date() == today + datetime.timedelta(days=1):
        return "tomorrow " + hm
    if dt.date() == today - datetime.timedelta(days=1):
        return "yesterday " + hm
    return "%s %d %s %s" % (dt.strftime("%a"), dt.day, dt.strftime("%b"), hm)


def mmss(seconds):
    s = max(0, int(seconds))
    h, rest = divmod(s, 3600)
    m, s = divmod(rest, 60)
    return "%d:%02d:%02d" % (h, m, s) if h else "%d:%02d" % (m, s)


def minutes_text(seconds):
    return "%d min" % max(1, math.ceil(max(0.0, seconds) / 60))


def ago(seconds):
    s = int(seconds)
    if s < 5:
        return "just now"
    if s < 60:
        return "%d s ago" % s
    if s < 3600:
        return "%d min ago" % (s // 60)
    if s < 86400:
        return "%d h ago" % (s // 3600)
    return "%d d ago" % (s // 86400)


def day_header(t):
    dt = datetime.datetime.fromtimestamp(t)
    return "%s %d %s" % (dt.strftime("%a"), dt.day, dt.strftime("%b"))


def fmt_min(x):
    x = _num(x)
    return str(int(x)) if x == int(x) else "%.1f" % x


# --------------------------------------------------------------------------
# groups


def group_label(g):
    return g.get("label") or g.get("id") or "?"


def labels_of(status):
    return {g.get("id"): group_label(g) for g in (status or {}).get("groups") or []}


def find_group(groups, name):
    name = (name or "").strip()
    low = name.lower()
    for g in groups:
        if g.get("id") == name:
            return g
    for g in groups:
        if (g.get("id") or "").lower() == low or group_label(g).lower() == low:
            return g
    host = low[4:] if low.startswith("www.") else low
    for g in groups:
        if g.get("learned") and host in [h.lower() for h in g.get("url_block") or []]:
            return g
    return None


def budget_left(g):
    if g.get("daily_minutes") is None:
        return None
    return _num(g.get("daily_minutes")) - _num(g.get("used_today_min"))


def unlock_problem(g, status, now):
    """Hard rules we can see in status (§6). Returns a sentence or None."""
    label = group_label(g)
    if not g.get("enabled", True):
        return "%s isn't blocked (disabled in the config)." % label
    if not g.get("unlockable", True):
        return "%s can't be unlocked." % label
    left = budget_left(g)
    if left is not None and left < 1:
        msg = "No %s time left today (%s of %s min used)." % (
            label, fmt_min(g.get("used_today_min")), fmt_min(g.get("daily_minutes")))
        ds = status.get("day_start")
        if ds:
            msg += " It resets at %s." % clock(_num(ds) + 86400, now)
        return msg
    return None


def unknown_group_text(name, groups):
    ids = ", ".join(g.get("id") or "?" for g in groups if not g.get("learned"))
    learned = sum(1 for g in groups if g.get("learned"))
    if learned:
        ids = (ids + " " if ids else "") + "+%d learned" % learned
    return "No group called '%s'.%s" % (name, (" Groups: %s." % ids) if ids else "")


# --------------------------------------------------------------------------
# scroll time (§15): a judge-free daily allowance shared by a few groups

SCROLL_PICK = object()        # pick_group's answer when scroll time was chosen
SCROLL_MAX = 1440             # the daemon accepts 1–1440 minutes per request
SCROLL_NOT_SET_UP = "Scroll time isn't set up ([scroll] in /etc/focus/config.toml)."
SCROLL_TOO_OLD = "focusd is too old for scroll time; reinstall."
_DIGITS_RE = re.compile(r"^[0-9]{1,6}$")


def scroll_of(status):
    """status.scroll, or None from a daemon too old to send one."""
    s = (status or {}).get("scroll")
    return s if isinstance(s, dict) else None


def scroll_enabled(status):
    """status.scroll when scroll time is on in the config, else None."""
    s = scroll_of(status)
    return s if s is not None and s.get("enabled") else None


def scroll_label(status):
    return (scroll_of(status) or {}).get("label") or "Scroll time"


def scroll_active(s, now):
    """The running session, or None (also when it has just run out)."""
    a = (s or {}).get("active")
    if isinstance(a, dict) and _num(a.get("until")) > now:
        return a
    return None


def scroll_left(s):
    return max(0, int(_num((s or {}).get("left_today_min"))))


def scroll_names(status, ids=None):
    """'Reddit, X, LinkedIn' for the given ids (default: every scroll group)."""
    labels = labels_of(status)
    members = [sg for sg in (scroll_of(status) or {}).get("groups") or [] if isinstance(sg, dict)]
    for sg in members:
        if sg.get("id"):
            labels[sg["id"]] = sg.get("label") or labels.get(sg["id"]) or sg["id"]
    if ids is None:
        ids = [sg.get("id") for sg in members]
    return ", ".join(labels.get(i) or str(i) for i in ids if i)


def scroll_refund(active, now):
    """Minutes back if the session stopped now: floor((until − now)/60), clamped."""
    back = max(0, int(math.floor((_num(active.get("until")) - now) / 60)))
    if active.get("minutes") is not None:
        back = min(back, max(0, int(_num(active.get("minutes")))))
    return back


def scroll_used_up_text(s, status, now):
    msg = "No scroll time left today (%s of %s min used)." % (
        fmt_min(s.get("used_today_min")), fmt_min(s.get("daily_minutes")))
    ds = (status or {}).get("day_start")
    if ds:   # the day restarts at the same wall-clock time as it started
        msg += " It resets at %s." % time.strftime("%H:%M", time.localtime(_num(ds)))
    return msg


def judge_unlocked_ids(status):
    return {u.get("group") for u in (status or {}).get("unlocks") or [] if isinstance(u, dict)}


def scroll_only(g, status):
    """Open only through scroll time, with no judge unlock of its own."""
    return (bool(g.get("scroll")) and not g.get("locked", True)
            and g.get("id") not in judge_unlocked_ids(status))


def scroll_failure(resp):
    """CliExit for an error reply to scroll or scroll_stop."""
    code = resp.get("error")
    if code == "budget":
        msg = resp.get("message") or "No scroll time left today."
        if resp.get("retry_after"):
            msg += " It resets at %s." % time.strftime("%H:%M", time.localtime(_num(resp.get("retry_after"))))
        return CliExit(EXIT_FAIL, msg, to_stderr=False)
    if code == "not_enabled":
        return CliExit(EXIT_FAIL, SCROLL_NOT_SET_UP, to_stderr=False)
    if code == "unknown_op":
        return CliExit(EXIT_FAIL, "focus: " + SCROLL_TOO_OLD)
    return CliExit(EXIT_FAIL, "focus: " + error_text(resp))


def scroll_minutes_arg(text):
    if not _DIGITS_RE.match(text) or not 1 <= int(text) <= SCROLL_MAX:
        raise CliExit(EXIT_USAGE, "focus: scroll minutes must be a whole number from 1 to %d "
                      "(`focus scroll stop` ends it)." % SCROLL_MAX)
    return int(text)


def range_text(high):
    return "1–%d" % high if high > 1 else "1"


def ask_minutes(question, high, stop_ok):
    """Prompt until we get a whole number in 1..high, or 0 when stop_ok."""
    out(c(question, "bold"))
    if high >= 1:
        hint = "(a whole number from %s%s; Ctrl-C to cancel)" % (
            "1 to %d" % high if high > 1 else "1", ", or 0 to stop" if stop_ok else "")
    else:
        hint = "(0 stops it; Ctrl-C keeps it on)"
    while True:
        text = read_line(c("> ", "cyan")).strip()
        if _DIGITS_RE.match(text):
            n = int(text)
            if (stop_ok and n == 0) or 1 <= n <= high:
                return n
        out(c(hint, "dim"))


def scroll_send(minutes, status):
    resp = request({"op": "scroll", "minutes": minutes})
    if not resp.get("ok"):
        raise scroll_failure(resp)
    label = scroll_label(status)
    granted = int(_num(resp.get("granted_minutes"), minutes))
    requested = int(_num(resp.get("requested_minutes"), minutes))
    if granted < requested:
        out(c("You asked for %d min; only %d were left today." % (requested, granted), "yellow"))
    until = resp.get("until")
    when = " (until %s)" % clock(_num(until)) if until else ""
    if resp.get("extended"):
        text = "%s extended by %d min%s." % (label, granted, when)
    else:
        ids = resp.get("groups") if isinstance(resp.get("groups"), list) else None
        names = scroll_names(status, ids or None)
        text = "%s on for %d min%s%s." % (label, granted, when, ": " + names if names else "")
    left = resp.get("left_today_min")
    if left is not None:
        text += " None left today." if _num(left) < 1 else " %s min left today." % fmt_min(left)
    out(c(text, "green", "bold"))
    return EXIT_OK


def scroll_stop(status):
    resp = request({"op": "scroll_stop"})
    if not resp.get("ok"):
        raise scroll_failure(resp)
    label = scroll_label(status)
    if not resp.get("stopped"):
        out("%s isn't on." % label)
        return EXIT_OK
    text = "%s ended" % label
    back = int(_num(resp.get("refunded_min")))
    if back > 0:
        text += "; %d min back" % back
    if resp.get("left_today_min") is not None:
        text += " (%s min left today)" % fmt_min(resp.get("left_today_min"))
    out(text + ".")
    return EXIT_OK


def scroll_interactive(st, now, preset=None):
    """The `focus scroll` flow without MIN (also reached from the unlock picker)."""
    s = scroll_of(st)
    if s is None:
        raise CliExit(EXIT_FAIL, "focus: " + SCROLL_TOO_OLD)
    if not s.get("enabled"):
        raise CliExit(EXIT_FAIL, SCROLL_NOT_SET_UP, to_stderr=False)
    if preset is not None:
        return scroll_send(min(preset, SCROLL_MAX), st)
    label = scroll_label(st)
    left = scroll_left(s)
    high = min(left, SCROLL_MAX)
    active = scroll_active(s, now)
    if active:
        until = _num(active.get("until"))
        back = scroll_refund(active, now)
        out("%s is on: %s left (until %s)." % (label, minutes_text(until - now), clock(until, now)))
        stop = "0 = stop now and get %d back" % back if back else "0 = stop now"
        if high >= 1:
            question = "Add how many minutes? (%s, %s)" % (range_text(high), stop)
        else:
            question = "Add how many minutes? (none left to add today; %s)" % stop
        n = ask_minutes(question, high, stop_ok=True)
        return scroll_stop(st) if n == 0 else scroll_send(n, st)
    if left < 1:
        raise CliExit(EXIT_FAIL, scroll_used_up_text(s, st, now), to_stderr=False)
    parts = [label, scroll_names(st),
             "%s of %s min left today" % (fmt_min(left), fmt_min(s.get("daily_minutes"))),
             "no judge"]
    out(" · ".join(p for p in parts if p))
    n = ask_minutes("How many minutes? (%s)" % range_text(high), high, stop_ok=False)
    return scroll_send(n, st)


# --------------------------------------------------------------------------
# judge conversation (unlock and appeal)


def show_judge(message):
    message = (message or "").strip()
    if not message:
        return
    prefix = "Judge: "
    if _isatty(sys.stdout):
        body = textwrap.fill(" ".join(message.split()), width=width(),
                             initial_indent=" " * len(prefix),
                             subsequent_indent=" " * len(prefix))[len(prefix):]
    else:
        body = message
    out(c(prefix, "bold", "cyan") + body)


def ask_judge(req):
    try:
        with Waiting("Asking the judge…"):
            return request(req)
    except KeyboardInterrupt:
        err("Cancelled. The judge may still decide; run `focus` to check.")
        raise


def refusal_text(resp, label, now):
    rule = resp.get("rule") or ""
    retry = resp.get("retry_after")
    at = clock(_num(retry), now) if retry else None
    if rule == "budget":
        text = "Not enough %s time left today." % label
        return text + (" It resets at %s." % at if at else "")
    if rule == "rate_limit":
        text = "Too many judge calls in the last hour."
        return text + (" Try again at %s." % at if at else "")
    if rule == "not_unlockable":
        return "%s can't be unlocked." % label
    if rule == "not_enabled":
        return "%s isn't blocked (disabled in the config)." % label
    if rule == "unknown_group":
        return "No such group."
    if rule == "unknown_penalty":
        return ERROR_TEXT["unknown_penalty"]
    text = resp.get("message") or ("Refused (%s)." % rule if rule else "Refused.")
    return text + (" Try again at %s." % at if at else "")


def judge_loop(req, label, on_grant, on_deny, retry_command):
    """Run the request / ask / reply loop. Returns the exit code."""
    rounds = 0
    while True:
        resp = ask_judge(req)
        if not resp.get("ok"):
            err("focus: " + error_text(resp))
            return EXIT_FAIL
        decision = resp.get("decision")
        message = resp.get("message") or ""
        if decision == "ask":
            show_judge(message or "(the judge asked something, but sent no text)")
            session = resp.get("session")
            if not session:
                err("focus: the judge asked a question but focusd sent no session id.")
                return EXIT_FAIL
            if not stdin_is_tty():
                err("focus: the judge has a question, but stdin is not a terminal. "
                    "Run `%s` in a terminal." % retry_command)
                return EXIT_USAGE
            rounds += 1
            if rounds > MAX_ROUNDS:
                err("focus: too many questions; giving up.")
                return EXIT_FAIL
            answer = ask_text(None, min_len=1)
            req = {"op": "reply", "session": session, "answer": answer}
            continue
        if decision == "grant":
            show_judge(message)
            on_grant(resp)
            return EXIT_OK
        if decision == "deny":
            show_judge(message)
            on_deny(resp)
            return EXIT_FAIL
        if decision == "refused":
            out(refusal_text(resp, label, _now()))
            return EXIT_FAIL
        if decision == "error":
            out(c("No decision from the judge. Nothing changed; try again in a moment.",
                  "yellow"))
            if message:
                out(c("  " + one_line(message, 200), "dim"))
            return EXIT_FAIL
        err("focus: unexpected answer from focusd (decision %r)." % decision)
        return EXIT_FAIL


# --------------------------------------------------------------------------
# commands


def cmd_status(args):
    if args.json:
        resp, raw = request_raw({"op": "status"})
        out(raw)
        return EXIT_OK if resp.get("ok") else EXIT_FAIL
    st = get_status()
    now = _num(st.get("now"), _now())
    groups = st.get("groups") or []
    rows = []

    unlocks = sorted((u for u in st.get("unlocks") or [] if _num(u.get("until")) > now),
                     key=lambda u: _num(u.get("until")))
    labels = labels_of(st)
    for i, u in enumerate(unlocks):
        label = u.get("label") or labels.get(u.get("group")) or u.get("group")
        rows.append(("Unlocked" if i == 0 else "",
                     "%s  %s left · until %s" % (c(label, "bold"),
                                                  mmss(_num(u.get("until")) - now),
                                                  clock(_num(u.get("until")), now)),
                     None))

    # Scroll time: a running session sits with the unlocks, otherwise its
    # budget goes after the Today row. Its groups are `locked: false` without
    # a judge unlock, so they show up here rather than under Unlocked/Locked.
    scroll = scroll_enabled(st)
    scroll_on = scroll_active(scroll, now) if scroll else None
    if scroll_on:
        until = _num(scroll_on.get("until"))
        ids = scroll_on.get("groups") if isinstance(scroll_on.get("groups"), list) else None
        parts = ["on", "%s left" % mmss(until - now), "until %s" % clock(until, now),
                 scroll_names(st, ids), "%s min left today" % fmt_min(scroll_left(scroll))]
        rows.append(("Scroll", " · ".join(p for p in parts if p), None))

    locked = [g for g in groups if g.get("enabled", True) and g.get("locked")]
    text = ", ".join(group_label(g) for g in locked if not g.get("learned"))
    learned = sum(1 for g in locked if g.get("learned"))
    if learned:
        text = (text + " " if text else "") + "+%d learned" % learned
    rows.append(("Locked", text or "nothing", None))

    off = [group_label(g) for g in groups if not g.get("enabled", True)]
    if off:
        rows.append(("Off", ", ".join(off), "dim"))

    used = ["%s %s/%s min" % (group_label(g), fmt_min(g.get("used_today_min")),
                              fmt_min(g.get("daily_minutes")))
            for g in groups if _num(g.get("used_today_min")) > 0 and not g.get("learned")]
    used_learned = [_num(g.get("used_today_min")) for g in groups
                    if g.get("learned") and _num(g.get("used_today_min")) > 0]
    if used_learned:
        used.append("+%d learned (%s min)" % (len(used_learned), fmt_min(sum(used_learned))))
    rows.append(("Today", " · ".join(used) if used else "no unlocks yet", None))
    if scroll and not scroll_on:
        rows.append(("Scroll", "%s of %s min left today" % (
            fmt_min(scroll_left(scroll)), fmt_min(scroll.get("daily_minutes"))), None))

    pens = sorted((p for p in st.get("penalties") or [] if _num(p.get("until")) > now),
                  key=lambda p: _num(p.get("since")), reverse=True)
    for i, p in enumerate(pens):
        text = "%s  %s left" % (p.get("app") or p.get("domain") or p.get("id"),
                                mmss(_num(p.get("until")) - now))
        if i == 0:
            text += c(" · appeal: focus appeal", "dim")
        rows.append(("Penalty" if i == 0 else "", text, "red"))

    w = st.get("watch")
    if isinstance(w, dict) and w.get("mode") and w.get("mode") != "off":
        if monitor_silent(w, now):
            rows.append(("Monitor", "%s · not reporting" % w.get("mode"), "red"))
        else:
            flags = int(_num(w.get("flags_today")))
            rows.append(("Monitor", "%s · %d flag%s today" % (
                w.get("mode"), flags, "" if flags == 1 else "s"), None))

    print_rows(rows)
    return EXIT_OK


def print_rows(rows):
    for head, text, style in rows:
        head_s = c("%-10s" % head, "dim") if head else " " * 10
        out(head_s + (c(text, style) if style else text))


def monitor_silent(w, now):
    last = w.get("last_seen")
    interval = _num(w.get("title_interval_seconds"), 60.0) or 60.0
    return last is None or now - _num(last) > 3 * interval


def fit_info(info, room):
    """Shorten a ' · '-separated note to fit by dropping parts from the end
    (all of it if not even the first part fits)."""
    parts = info.split(" · ")
    while parts:
        text = " · ".join(parts)
        if len(text) <= room:
            return text
        parts.pop()
    return ""


def pick_group(groups, status, now):
    """Numbered list of unlockable groups (§9). Already-unlocked ones are
    offered too: the daemon extends them (§6). When scroll time is on (§15)
    an `s)` entry follows; choosing it returns SCROLL_PICK instead of a group."""
    candidates = [g for g in groups if g.get("enabled", True) and g.get("unlockable", True)]
    ready, blocked = [], []
    for g in candidates:
        problem = unlock_problem(g, status, now)
        (blocked if problem else ready).append((g, problem))

    scroll = scroll_enabled(status)
    scroll_on = scroll_active(scroll, now) if scroll else None
    scroll_state = None                  # None (off / old daemon), "on", "ready" or "used"
    if scroll:
        scroll_state = "on" if scroll_on else ("ready" if scroll_left(scroll) >= 1 else "used")
    scroll_usable = scroll_state in ("on", "ready")
    slabel = scroll_label(status)

    if not ready and not scroll_usable:
        for g, problem in blocked:
            out(c(problem, "dim"))
        if scroll_state == "used":
            out(c(scroll_used_up_text(scroll, status, now), "dim"))
        raise CliExit(EXIT_FAIL, "Nothing can be unlocked right now.", to_stderr=False)

    def name(g):
        if g.get("locked", True):
            return group_label(g)
        until = _num(g.get("unlocked_until"))
        if scroll_only(g, status):
            return "%s (in scroll time)" % group_label(g)   # time left is on the s) line
        return "%s (unlocked, %s left — extend)" % (group_label(g), minutes_text(until - now))

    # A long list of learned sites must not push the rest off a small terminal:
    # show a few (unlocked ones first, so they can be extended); the others can
    # be typed by name or domain.
    plain = [g for g, _ in ready if not g.get("learned")]
    learned = sorted((g for g, _ in ready if g.get("learned")),
                     key=lambda g: bool(g.get("locked", True)))
    numbered = plain + learned[:LEARNED_IN_PICKER]
    hidden = len(learned) - len(learned[:LEARNED_IN_PICKER])

    out(c("Unlock which group?", "bold"))
    listed = numbered + [g for g, _ in blocked]
    widths = [len(name(g)) for g in listed] + ([len(slabel)] if scroll_state else [])
    name_w = min(max(widths or [0]), 26)
    for i, g in enumerate(numbered, 1):
        left = budget_left(g)
        info = "%s min left today" % fmt_min(left) if left is not None else ""
        if g.get("max_minutes"):
            info += ("%sup to %s per unlock" % (" · " if info else "", fmt_min(g["max_minutes"])))
        label = name(g).ljust(name_w)
        info = fit_info(info, width() - len("  %d) %s  " % (i, label)))
        out(("  %d) %s  %s" % (i, label, c(info, "dim"))).rstrip())
    for g, problem in blocked:
        out(c("     %s  no time left today" % name(g).ljust(name_w), "dim"))
    if hidden > 0:
        out(c("     +%d more learned site%s: type a name or domain"
              % (hidden, "" if hidden == 1 else "s"), "dim"))
    if scroll_state == "used":
        out(c("     %s  none left today" % slabel.ljust(name_w), "dim"))
    elif scroll_state:
        if scroll_on:
            info = "on, %s left — %s" % (
                minutes_text(_num(scroll_on.get("until")) - now),
                "add more or stop" if scroll_left(scroll) >= 1 else "stop early")
        else:
            info = " · ".join(p for p in (
                "%s of %s min left" % (fmt_min(scroll_left(scroll)),
                                       fmt_min(scroll.get("daily_minutes"))),
                scroll_names(status), "no judge") if p)
        label = slabel.ljust(name_w)
        info = fit_info(info, width() - len("  s) %s  " % label))
        out(("  s) %s  %s" % (label, c(info, "dim"))).rstrip())

    while True:
        choice = read_line(c("> ", "cyan")).strip()
        if not choice:
            continue
        if scroll_state and choice.lower() in ("s", "scroll", slabel.lower()):
            if scroll_usable:
                return SCROLL_PICK
            out(c(scroll_used_up_text(scroll, status, now), "dim"))
            continue
        if _DIGITS_RE.match(choice) and 1 <= int(choice) <= len(numbered):
            return numbered[int(choice) - 1]
        g = find_group(groups, choice)
        if g is not None:
            for rg, _ in ready:
                if rg is g:
                    return g
            out(c(unlock_problem(g, status, now) or
                  "%s isn't locked." % group_label(g), "dim"))
            continue
        out(c("(type a number from the list%s; Ctrl-C to cancel)"
              % (" or s" if scroll_usable else ""), "dim"))


def cmd_unlock(args):
    words = args.words
    group_arg = words[0] if words else None
    reason = " ".join(words[1:]).strip() or None
    if group_arg is None:
        require_tty("no group given")
    elif reason is None:
        require_tty("no reason given")
    if reason is not None and not REASON_MIN <= len(reason) <= REASON_MAX:
        raise CliExit(EXIT_USAGE, "focus: the reason must be %d–%d characters."
                      % (REASON_MIN, REASON_MAX))

    st = get_status()
    now = _now()
    groups = st.get("groups") or []
    if group_arg is None:
        g = pick_group(groups, st, now)
        if g is SCROLL_PICK:
            # The picker may have sat open for a while: decide on fresh numbers.
            return scroll_interactive(get_status(), _now(), preset=args.minutes)
    else:
        g = find_group(groups, group_arg)
        if g is None:
            raise CliExit(EXIT_FAIL, unknown_group_text(group_arg, groups), to_stderr=False)
        problem = unlock_problem(g, st, now)
        if problem:
            raise CliExit(EXIT_FAIL, problem, to_stderr=False)
    label = group_label(g)
    gid = g.get("id")
    # Open only through scroll time = no judge unlock to extend (§15).
    was_unlocked = (g.get("enabled", True) and not g.get("locked", True)
                    and not scroll_only(g, st))

    if reason is None:
        reason = ask_text("Why do you need %s right now?" % label)

    req = {"op": "unlock", "group": gid, "reason": reason}
    if args.minutes is not None:
        req["minutes"] = args.minutes

    def on_grant(resp):
        mins = resp.get("granted_minutes")
        until = resp.get("until")
        when = " (until %s)" % clock(_num(until)) if until else ""
        verb = "extended by" if was_unlocked else "unlocked for"
        out(c("%s %s %s min%s." % (label, verb, fmt_min(mins), when), "green", "bold"))

    def on_deny(resp):
        out(c("Denied.", "yellow"))

    return judge_loop(req, label, on_grant, on_deny, "focus unlock %s" % gid)


def active_penalties(st, now):
    return sorted((p for p in st.get("penalties") or [] if _num(p.get("until")) > now),
                  key=lambda p: _num(p.get("since")), reverse=True)


def cmd_appeal(args):
    words = list(args.words)
    pid = None
    if words and PENALTY_ID_RE.match(words[0]):
        pid = words.pop(0)
    reason = " ".join(words).strip() or None
    if reason is None:
        require_tty("no reason given")
    elif not REASON_MIN <= len(reason) <= REASON_MAX:
        raise CliExit(EXIT_USAGE, "focus: the reason must be %d–%d characters."
                      % (REASON_MIN, REASON_MAX))

    st = get_status()
    now = _now()
    pens = active_penalties(st, now)
    if pid is None:
        if not pens:
            raise CliExit(EXIT_FAIL, "No active penalty.", to_stderr=False)
        p = pens[0]
    else:
        p = next((x for x in pens if x.get("id") == pid), None)
        if p is None:
            raise CliExit(EXIT_FAIL, "No active penalty %s." % pid, to_stderr=False)
    pid = p.get("id")
    what = p.get("app") or p.get("domain") or "Something"

    out(c("%s – caught %s, %s left" % (what, clock(_num(p.get("since")), now),
                                        minutes_text(_num(p.get("until")) - now)), "bold"))
    title = one_line(p.get("title"), width() - 2)
    if title and title != what:
        out(c("  " + title, "dim"))

    if reason is None:
        reason = ask_text("Why was this OK?")

    def on_grant(resp):
        out(c("Penalty lifted.", "green", "bold"))
        out(c("Anything hidden comes back within a minute.", "dim"))

    def on_deny(resp):
        left = _num(p.get("until")) - _now()
        out(c("Appeal denied. The penalty stays for %s more." % minutes_text(left)
              if left > 0 else "Appeal denied.", "yellow"))

    req = {"op": "appeal", "penalty": pid, "reason": reason}
    return judge_loop(req, "This appeal", on_grant, on_deny, "focus appeal %s" % pid)


def cmd_lock(args):
    target = (args.group or "all").strip()
    labels = {}
    gid = "all" if target.lower() == "all" else target
    st = request({"op": "status"})        # labels and name lookup; unreachable → exit 3
    if st.get("ok"):
        labels = labels_of(st)
        if gid != "all":
            g = find_group(st.get("groups") or [], target)
            if g is None:
                raise CliExit(EXIT_FAIL, unknown_group_text(target, st.get("groups") or []),
                              to_stderr=False)
            gid = g.get("id")
    resp = request({"op": "lock", "group": gid})
    if not resp.get("ok"):
        err("focus: " + error_text(resp))
        return EXIT_FAIL
    locked = resp.get("locked") or []
    scroll_note = ""
    if resp.get("scroll_stopped"):
        back = int(_num(resp.get("refunded_min")))
        scroll_note = "%s stopped%s." % (scroll_label(st), "; %d min back" % back if back else "")
    if locked:
        out("Locked %s.%s" % (", ".join(labels.get(x, x) for x in locked),
                              " " + scroll_note if scroll_note else ""))
    elif scroll_note:
        out(scroll_note)
    elif gid == "all":
        out("Everything was already locked.")
    else:
        out("%s was already locked." % labels.get(gid, gid))
    return EXIT_OK


def cmd_groups(args):
    st = get_status()
    now = _num(st.get("now"), _now())
    groups = st.get("groups") or []
    if not groups:
        out("No groups configured.")
        return EXIT_OK
    lw = min(max(len(group_label(g)) for g in groups), 20)
    iw = min(max(len(g.get("id") or "") for g in groups), 20)
    for g in groups:
        bits = []
        if not g.get("enabled", True):
            state, style = "off", "dim"
        elif not g.get("locked"):
            until = _num(g.get("unlocked_until"))
            state, style = ("scroll" if scroll_only(g, st) else "unlocked"), "green"
            if until > now:
                bits.append("%s left" % mmss(until - now))
        else:
            state, style = "locked", None
        if g.get("enabled", True):
            if not g.get("unlockable", True):
                bits.append("never unlockable")
            else:
                if g.get("daily_minutes") is not None:
                    bits.append("%s/%s min today" % (fmt_min(g.get("used_today_min")),
                                                     fmt_min(g.get("daily_minutes"))))
                if g.get("max_minutes"):
                    bits.append("max %s" % fmt_min(g.get("max_minutes")))
        blocks = list(g.get("url_block") or [])
        if _num(g.get("hosts_count")) and not blocks:
            n = int(_num(g.get("hosts_count")))
            blocks = ["%d host%s" % (n, "" if n == 1 else "s")]
        if blocks:
            shown = ", ".join(blocks[:3]) + (" +%d" % (len(blocks) - 3) if len(blocks) > 3 else "")
            bits.append(c(shown, "dim"))
        line = "%s  %s  %s  %s" % ((g.get("id") or "").ljust(iw), group_label(g).ljust(lw),
                                   c(state.ljust(8), style) if style else state.ljust(8),
                                   " · ".join(bits))
        out(line.rstrip())
    scroll = scroll_enabled(st)
    if scroll:
        scroll_on = scroll_active(scroll, now)
        bits = ["on, %s left" % mmss(_num(scroll_on.get("until")) - now)] if scroll_on else []
        bits += [scroll_names(st), "%s/%s min today" % (fmt_min(scroll.get("used_today_min")),
                                                         fmt_min(scroll.get("daily_minutes"))),
                 c("no judge", "dim")]
        out()
        out("%s  %s" % (scroll_label(st), " · ".join(b for b in bits if b)))
    return EXIT_OK


def cmd_scroll(args):
    what = (args.what or "").strip()
    if what.lower() == "stop":
        st = request({"op": "status"})         # only for the label; unreachable → exit 3
        return scroll_stop(st if st.get("ok") else {})
    if what:
        minutes = scroll_minutes_arg(what)
        st = request({"op": "status"})         # group labels for the answer
        return scroll_send(minutes, st if st.get("ok") else {})
    require_tty("no minutes given")
    st = get_status()
    return scroll_interactive(st, _now())


def describe_event(e, labels, now):
    """One human line for an event: (text, style)."""
    t = e.get("type") or "?"

    def lab(gid):
        if gid == "all":
            return "everything"
        return labels.get(gid) or gid or "?"

    def q(text, limit=90):
        return '"%s"' % one_line(text, limit)

    if t == "start":
        return "focusd started%s" % (" (%s)" % e["version"] if e.get("version") else ""), None
    if t == "stop":
        return "focusd stopped", None
    if t == "unclean_start":
        return "focusd started after an unclean stop", "red"
    if t == "config_reload":
        return "config reloaded", None
    if t == "config_error":
        return "config problem: %s" % one_line(e.get("error")), "red"
    if t == "request":
        mins = e.get("requested")
        return "asked for %s%s: %s" % (lab(e.get("group")),
                                       " (%s min)" % fmt_min(mins) if mins else "",
                                       q(e.get("reason"))), None
    if t == "followup":
        return "answered: %s" % q(e.get("answer")), "dim"
    if t == "verdict":
        d = e.get("decision")
        if d == "grant":
            return "judge granted %s min: %s" % (fmt_min(e.get("minutes")), q(e.get("message"))), None
        if d == "deny":
            return "judge denied: %s" % q(e.get("message")), "yellow"
        if d == "ask":
            return "judge asked: %s" % q(e.get("message")), "dim"
        return "judge: %s %s" % (d, q(e.get("message"))), None
    if t == "unlock":
        until = e.get("until")
        return "%s unlocked for %s min%s" % (lab(e.get("group")), fmt_min(e.get("minutes")),
                                             ", until %s" % clock(_num(until), now) if until else ""), "green"
    if t == "refused":
        what = e.get("group") and lab(e.get("group")) or e.get("domain") or e.get("penalty")
        return "%s refused (%s)" % (what or "?", e.get("rule")), "yellow"
    if t == "expire":
        return "%s locked again (time up)" % lab(e.get("group")), None
    if t == "lock":
        by = e.get("by")
        why = {"user": "by you", "shutdown": "focusd stopping"}.get(by, by)
        return "%s locked%s" % (lab(e.get("group")), " (%s)" % why if why else ""), None
    if t == "restore":
        return "restored %s after an outside edit" % e.get("file"), "red"
    if t == "hosts_error":
        return "hosts not written: %s" % one_line(e.get("error")), "red"
    if t == "list_update":
        return "list %s updated: %s entries" % (e.get("name"), "{:,}".format(int(_num(e.get("entries"))))), "dim"
    if t == "list_error":
        return "list %s failed: %s" % (e.get("name"), one_line(e.get("error"))), "yellow"
    if t == "judge_error":
        return "judge failed: %s" % one_line(e.get("error")), "red"
    if t == "observe":
        text = "seen %s: %s" % (e.get("verdict"), observe_text(e))
        return text, "yellow" if e.get("verdict") == "procrastinating" else "dim"
    if t == "penalty":
        extra = e.get("domain") or ("domain dropped: %s" % e["domain_dropped"]
                                    if e.get("domain_dropped") else "")
        until = e.get("until")
        return "penalty %s: %s%s%s" % (e.get("id"), e.get("app") or "?",
                                       ", blocked until %s" % clock(_num(until), now) if until else "",
                                       " (%s)" % extra if extra else ""), "red"
    if t == "penalty_end":
        by = {"expire": "time up", "appeal": "lifted on appeal"}.get(e.get("by"), e.get("by"))
        return "penalty %s ended (%s)" % (e.get("id"), by), "green" if e.get("by") == "appeal" else None
    if t == "appeal":
        return "appealed %s: %s" % (e.get("penalty"), q(e.get("reason"))), None
    if t == "appeal_verdict":
        d = e.get("decision")
        return "appeal %s: %s%s" % (e.get("penalty"), d,
                                    " — %s" % q(e.get("message")) if e.get("message") else ""), \
            "green" if d == "grant" else ("yellow" if d == "deny" else None)
    if t == "learn_review":
        parts = result_parts(e)
        cand = e.get("candidates")
        n = count_of(cand)
        return "site review: %d candidate%s%s" % (n, "" if n == 1 else "s",
                                                   ", " + ", ".join(parts) if parts else ""), None
    if t == "learn_add":
        d, label = e.get("domain") or "?", e.get("label")
        name = "%s (%s)" % (label, d) if label and label != d else d
        by = {"ai": "by the AI", "user": "by you"}.get(e.get("by"), e.get("by"))
        reason = ": " + q(e.get("reason")) if e.get("reason") else ""
        return "now blocking %s%s%s" % (name, " " + by if by else "", reason), "yellow"
    if t == "learn_remove":
        return "%s no longer blocked (removed by the judge)" % e.get("domain"), "green"
    if t == "learn_remove_request":
        return "asked to unblock %s: %s" % (e.get("domain"), q(e.get("reason"))), None
    if t == "learn_error":
        return "site review failed: %s" % one_line(e.get("error")), "red"
    if t == "scroll":
        mins, until = e.get("minutes"), e.get("until")
        text = "scroll time %s %s min" % ("extended by" if e.get("extended") else "on for",
                                          fmt_min(mins))
        if until:
            text += ", until %s" % clock(_num(until), now)
        if not e.get("extended") and isinstance(e.get("groups"), list) and e["groups"]:
            text += " (%s)" % ", ".join(lab(x) for x in e["groups"])
        if e.get("requested") is not None and _num(e.get("requested")) > _num(mins):
            text += "; asked for %s" % fmt_min(e.get("requested"))
        return text, "green"
    if t == "scroll_end":
        by = e.get("by")
        why = {"expire": "time up", "user": "by you", "shutdown": "focusd stopping",
               "config": "config changed"}.get(by, by)
        back = int(_num(e.get("refund")))
        return "scroll time ended%s%s" % (" (%s)" % why if why else "",
                                          ", %d min back" % back if back else ""), None
    rest = {k: v for k, v in e.items() if k not in ("t", "type")}
    return "%s %s" % (t, one_line(json.dumps(rest, ensure_ascii=False), 90) if rest else ""), None


def observe_text(e):
    app = e.get("app") or e.get("class") or "?"
    title = one_line(e.get("title"), 70)
    text = app + (" — " + title if title and title != app else "")
    if e.get("source") == "vision":
        conf = e.get("confidence")
        text += " (vision%s)" % (" %.2f" % _num(conf) if conf is not None else "")
    return text


def print_timeline(events, labels, now, render=None):
    last_day = None
    for e in events:
        t = _num(e.get("t"))
        day = datetime.datetime.fromtimestamp(t).date()
        if day != last_day:
            out(c(day_header(t), "bold"))
            last_day = day
        text, style = (render or describe_event)(e, labels, now)
        out("  %s  %s" % (c(datetime.datetime.fromtimestamp(t).strftime("%H:%M"), "dim"),
                          c(text, style) if style else text))


def cmd_log(args):
    st = None
    if args.today or not args.json:
        st = get_status()
    req = {"op": "log", "limit": args.n if args.n is not None else (500 if args.today else 50)}
    if args.today:
        ds = st.get("day_start")
        if ds is None:
            d = datetime.datetime.fromtimestamp(_now()).replace(hour=0, minute=0, second=0,
                                                                 microsecond=0)
            ds = d.timestamp()
        req["since"] = ds
    if not args.all:
        req["types"] = LOG_TYPES
    resp, raw = request_raw(req)
    if args.json:
        out(raw)
        return EXIT_OK if resp.get("ok") else EXIT_FAIL
    if not resp.get("ok"):
        err("focus: " + error_text(resp))
        return EXIT_FAIL
    events = resp.get("events") or []
    if not events:
        out("Nothing logged%s." % (" today" if args.today else ""))
        return EXIT_OK
    print_timeline(events, labels_of(st), _now())
    return EXIT_OK


def render_observe(e, labels, now):
    v = e.get("verdict") or "?"
    style = {"procrastinating": "yellow", "working": None, "allowed": None}.get(v, "dim")
    return "%-15s  %s" % (v, observe_text(e)), style


def cmd_watch(args):
    st = get_status()
    log = request({"op": "log", "limit": args.n, "types": ["observe"]})
    if not log.get("ok"):
        if args.json:
            out(json.dumps(log))
        else:
            err("focus: " + error_text(log))
        return EXIT_FAIL
    events = log.get("events") or []
    now = _num(st.get("now"), _now())
    w = st.get("watch") if isinstance(st.get("watch"), dict) else {}
    pens = active_penalties(st, now)
    if args.json:
        out(json.dumps({"ok": True, "watch": w or None, "penalties": pens, "events": events},
                       ensure_ascii=False))
        return EXIT_OK

    mode = w.get("mode") or "unknown"
    rows = []
    interval = w.get("title_interval_seconds")
    rows.append(("Monitor", "%s%s" % (mode, " · checks every %s s" % fmt_min(interval)
                                      if interval and mode != "off" else ""), None))
    last = w.get("last") if isinstance(w.get("last"), dict) else None
    last_seen = w.get("last_seen")
    if mode != "off" or last_seen is not None:
        if monitor_silent(w, now):
            if last_seen is None:
                rows.append(("Last", "monitor not reporting (no check since focusd started)", "red"))
            else:
                rows.append(("Last", "monitor not reporting (last check %s)"
                             % ago(now - _num(last_seen)), "red"))
        else:
            v = (last or {}).get("verdict") or "?"
            app = (last or {}).get("app") or "?"
            rows.append(("Last", "%s · %s · %s" % (c(v, "yellow") if v == "procrastinating" else v,
                                                   app, ago(now - _num(last_seen))), None))
    flags = int(_num(w.get("flags_today")))
    rows.append(("Flags", "%d today" % flags, None))
    if pens:
        for i, p in enumerate(pens):
            rows.append(("Penalties" if i == 0 else "",
                         "%s  %s left (%s)" % (p.get("app") or p.get("domain") or "?",
                                               mmss(_num(p.get("until")) - now), p.get("id")), "red"))
    else:
        rows.append(("Penalties", "none", None))
    print_rows(rows)
    out()
    if not events:
        out(c("No checks logged yet.", "dim"))
        return EXIT_OK
    out(c("Recent checks", "bold"))
    print_timeline(events, labels_of(st), now, render=render_observe)
    return EXIT_OK


# --------------------------------------------------------------------------
# adaptive blocking (§13)


def parse_domain(text):
    """Accepts a bare domain or a pasted URL; returns the normalised domain."""
    d = text.strip().lower()
    d = re.sub(r"^[a-z][a-z0-9+.-]*://", "", d)
    d = re.split(r"[/?#]", d, maxsplit=1)[0].rstrip(".")
    if d.startswith("www."):
        d = d[4:]
    if (len(d) > 253 or not DOMAIN_RE.match(d)
            or d.startswith("localhost.") or d.endswith(".localhost")):
        raise CliExit(EXIT_USAGE, "focus: '%s' doesn't look like a domain "
                      "(for example news.ycombinator.com)." % text)
    return d


def learn_failure(resp):
    """CliExit for an error reply; not_learning and busy are ordinary states."""
    if resp.get("error") in ("not_learning", "busy"):
        return CliExit(EXIT_FAIL, error_text(resp), to_stderr=False)
    return CliExit(EXIT_FAIL, "focus: " + error_text(resp))


def short_date(t):
    dt = datetime.datetime.fromtimestamp(t)
    return "%d %s" % (dt.day, dt.strftime("%b"))


def count_of(x):
    if isinstance(x, (list, tuple, dict)):
        return len(x)
    return int(_num(x))


def result_parts(result):
    """'1 added, 2 kept', in a fixed order, leaving out zeros."""
    parts = []
    for key, text in (("added", "added"), ("suggested", "suggested"), ("kept", "kept"),
                      ("need_more_data", "need more data"), ("skipped", "skipped")):
        n = count_of(result.get(key))
        if n:
            parts.append("%d %s" % (n, text))
    return parts


def site_entry(item):
    """(domain or key, label, reason) from a site, decision or bare string."""
    if not isinstance(item, dict):
        return str(item), "", ""
    name = item.get("domain") or item.get("candidate") or item.get("key") or "?"
    label = item.get("label") or ""
    return name, "" if label == name else label, item.get("reason") or ""


def site_note(label, reason, by=None, room=60):
    note = reason or ("added by you" if by == "user" else "")
    text = " — ".join(x for x in (label, one_line(note, 200)) if x)
    return one_line(text, max(20, room))


def learned_view(resp):
    now = _now()
    rows = [("Mode", str(resp.get("mode") or "?"), None)]

    sites = [s for s in resp.get("sites") or [] if isinstance(s, dict)]
    sites.sort(key=lambda s: _num(s.get("added")), reverse=True)
    dw = min(max([len(s.get("domain") or "?") for s in sites] or [0]), 26)
    for i, s in enumerate(sites):
        name, label, reason = site_entry(s)
        when = short_date(_num(s.get("added"))) if s.get("added") else ""
        room = width() - 10 - dw - 2 - len(when) - 2
        note = site_note(label, reason, s.get("by"), room)
        rows.append(("Blocked" if i == 0 else "",
                     ("%s  %s  %s" % (name.ljust(dw), when, note)).rstrip(), None))
    if not sites:
        rows.append(("Blocked", "none yet", None))

    suggestions = resp.get("suggestions") or []
    entries = [site_entry(x) for x in suggestions]
    sw = min(max([len(e[0]) for e in entries] or [0]), 26)
    for i, (name, label, reason) in enumerate(entries):
        note = site_note(label, reason, room=width() - 10 - sw - 2)
        rows.append(("Suggested" if i == 0 else "", ("%s  %s" % (name.ljust(sw), note)).rstrip(),
                     None))

    cands = [x for x in resp.get("candidates") or [] if isinstance(x, dict)]
    kw = min(max([len(one_line(x.get("key"), 40)) for x in cands] or [0]), 26)
    for i, x in enumerate(cands):
        counts = x.get("counts") if isinstance(x.get("counts"), dict) else {}
        detail = ", ".join("%s %s" % (fmt_min(v), k) for k, v in counts.items()
                           if k != "ticks" and _num(v))
        rows.append(("Watching" if i == 0 else "",
                     ("%s  %s min  %s" % (one_line(x.get("key"), 40).ljust(kw),
                                          fmt_min(x.get("minutes")), c(detail, "dim"))).rstrip(),
                     None))

    last = resp.get("last_review")
    result = resp.get("last_result")
    if not last:
        rows.append(("Last", "no review yet", None))
    else:
        text = "%s (%s)" % (clock(_num(last), now), ago(now - _num(last)))
        style = None
        if isinstance(result, dict) and result.get("error"):
            text += " · failed: %s" % one_line(result.get("error"), 80)
            style = "red"
        elif isinstance(result, dict):
            text += " · " + (", ".join(result_parts(result)) or "nothing to decide")
        rows.append(("Last", text, style))
    print_rows(rows)
    return EXIT_OK


def learned_add(args, words):
    if not words:
        raise CliExit(EXIT_USAGE, "focus: usage: focus learned add <domain> [label…]")
    domain = parse_domain(words[0])
    label = " ".join(words[1:]).strip()
    req = {"op": "learn_add", "domain": domain}
    if label:
        req["label"] = label
    resp, raw = request_raw(req)
    if args.json:
        out(raw)
        return EXIT_OK if resp.get("ok") else EXIT_FAIL
    if not resp.get("ok"):
        raise learn_failure(resp)
    site = resp.get("site") if isinstance(resp.get("site"), dict) else {}
    name = site.get("label") or label or domain
    out(c("Now blocking %s." % (domain if name == domain else "%s (%s)" % (name, domain)), "bold"))
    out(c("Removing it later takes the judge: focus learned remove %s" % domain, "dim"))
    return EXIT_OK


def learned_remove(args, words):
    if not words:
        raise CliExit(EXIT_USAGE, "focus: usage: focus learned remove <domain> [reason…]")
    domain = parse_domain(words[0])
    reason = " ".join(words[1:]).strip() or None
    if reason is None:
        require_tty("no reason given")
    elif not REASON_MIN <= len(reason) <= REASON_MAX:
        raise CliExit(EXIT_USAGE, "focus: the reason must be %d–%d characters."
                      % (REASON_MIN, REASON_MAX))

    st = request({"op": "learn_status"})
    if not st.get("ok"):
        raise learn_failure(st)

    def norm(s):
        d = (s.get("domain") or "").lower()
        return d[4:] if d.startswith("www.") else d

    site = next((s for s in st.get("sites") or [] if isinstance(s, dict) and norm(s) == domain),
                None)
    if site is None:
        raise CliExit(EXIT_FAIL, "%s isn't a learned site." % domain, to_stderr=False)
    domain = site.get("domain") or domain
    label = site.get("label") or domain
    name = domain if label == domain else "%s (%s)" % (label, domain)

    when = " – blocked %s" % short_date(_num(site.get("added"))) if site.get("added") else ""
    out(c(name + when, "bold"))
    note = one_line(site.get("reason"), width() - 2)
    if note:
        out(c("  " + note, "dim"))

    if reason is None:
        reason = ask_text("Why was blocking this a mistake?")

    def on_grant(resp):
        out(c("%s is no longer blocked. It won't be learned again." % name, "green", "bold"))

    def on_deny(resp):
        out(c("Denied. %s stays blocked." % name, "yellow"))

    req = {"op": "learn_remove", "domain": domain, "reason": reason}
    return judge_loop(req, "Removing " + domain, on_grant, on_deny,
                      "focus learned remove %s" % domain)


def cmd_learned(args):
    words = list(args.words)
    action = words.pop(0) if words else None
    if action not in (None, "add", "remove"):
        raise CliExit(EXIT_USAGE, "focus: unknown action '%s' (use add or remove)." % action)
    if args.pause and action != "remove":
        raise CliExit(EXIT_USAGE, "focus: --pause only applies to `focus learned remove`.")
    if action == "add":
        return learned_add(args, words)
    if action == "remove":
        if args.json:
            raise CliExit(EXIT_USAGE, "focus: `focus learned remove` is interactive; "
                          "it has no --json.")
        return learned_remove(args, words)
    resp, raw = request_raw({"op": "learn_status"})
    if args.json:
        out(raw)
        return EXIT_OK if resp.get("ok") else EXIT_FAIL
    if not resp.get("ok"):
        raise learn_failure(resp)
    return learned_view(resp)


def cmd_learn(args):
    req = {"op": "learn_run"}
    if args.json:
        resp, raw = request_raw(req)
        out(raw)
        return EXIT_OK if resp.get("ok") else EXIT_FAIL
    try:
        with Waiting("Reviewing sites…"):
            resp = request(req)
    except KeyboardInterrupt:
        err("Cancelled. The review keeps running; see `focus learned` later.")
        raise
    if not resp.get("ok"):
        raise learn_failure(resp)
    result = resp.get("result") if isinstance(resp.get("result"), dict) else {}
    rows = []
    for key, head, style in (("added", "Blocked", "yellow"), ("suggested", "Suggested", None),
                             ("kept", "Kept open", None), ("need_more_data", "Need data", "dim")):
        for i, item in enumerate(result.get(key) or []):
            name, label, reason = site_entry(item)
            note = site_note(label, reason, room=width() - 10 - len(name) - 2)
            rows.append((head if i == 0 else "", ("%s  %s" % (name, note)).rstrip(), style))
    for i, item in enumerate(result.get("skipped") or []):
        if isinstance(item, dict):
            text = "%s (%s)" % (item.get("candidate") or "?",
                                str(item.get("rule") or "?").replace("_", " "))
        else:
            text = str(item)
        rows.append(("Skipped" if i == 0 else "", one_line(text, width() - 10), "dim"))
    if not rows:
        out("Nothing to review yet.")
        return EXIT_OK
    print_rows(rows)
    return EXIT_OK


def cmd_check(args):
    """Self-test of the judge: is claude still where focusd looks, logged in, answering?"""
    req = {"op": "check"}
    if args.json:
        resp, raw = request_raw(req)
        out(raw)
        check = resp.get("check") if isinstance(resp.get("check"), dict) else {}
        return EXIT_OK if resp.get("ok") and check.get("passed") is True else EXIT_FAIL
    with Waiting("Testing the judge…"):
        resp = request(req)
    if not resp.get("ok"):
        raise CliExit(EXIT_FAIL, "focus: " + error_text(resp))
    check = resp.get("check") if isinstance(resp.get("check"), dict) else {}
    how = "%s, model %s" % (check.get("command") or "?", check.get("model") or "?")
    when = ""
    if check.get("cached") and isinstance(check.get("t"), (int, float)):
        when = " (checked at %s)" % clock(check["t"])
    if check.get("passed") is True:
        took = check.get("seconds")
        took = ", answered in %s s" % took if isinstance(took, (int, float)) else ""
        out("Judge OK: %s%s%s." % (how, took, when))
        return EXIT_OK
    err("Judge FAILED%s: %s\n  command: %s"
        % (when, one_line(check.get("error") or "no reason given", 300), how))
    return EXIT_FAIL


# --------------------------------------------------------------------------
# argument parsing


def _positive_int(text):
    try:
        v = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError("not a whole number: %r" % text) from None
    if v < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return v


def _log_limit(text):
    v = _positive_int(text)
    if v > 500:
        raise argparse.ArgumentTypeError("at most 500")
    return v


def build_parser(cmd):
    p = argparse.ArgumentParser(prog="focus " + cmd)
    if cmd == "status":
        p.add_argument("--json", action="store_true", help="print the daemon's status JSON")
    elif cmd == "unlock":
        p.add_argument("-m", "--minutes", type=_positive_int, help="minutes to ask for")
        p.add_argument("--pause", action="store_true", help="wait for Enter before exiting")
        p.add_argument("words", nargs="*", metavar="group [reason…]")
    elif cmd == "appeal":
        p.add_argument("--pause", action="store_true", help="wait for Enter before exiting")
        p.add_argument("words", nargs="*", metavar="[penalty-id] [reason…]")
    elif cmd == "scroll":
        p.add_argument("--pause", action="store_true", help="wait for Enter before exiting")
        p.add_argument("what", nargs="?", metavar="MIN|stop",
                       help="minutes of scroll time, or 'stop' to end it now")
    elif cmd == "lock":
        p.add_argument("group", nargs="?", help="group id or 'all' (default)")
    elif cmd == "log":
        p.add_argument("-n", type=_log_limit, help="number of events (default 50)")
        p.add_argument("--today", action="store_true", help="only events since the day started")
        p.add_argument("--all", action="store_true", help="include monitor checks")
        p.add_argument("--json", action="store_true", help="print the daemon's JSON")
    elif cmd == "watch":
        p.add_argument("-n", type=_log_limit, default=10, help="recent checks (default 10)")
        p.add_argument("--json", action="store_true", help="print JSON")
    elif cmd == "learned":
        p.add_argument("--json", action="store_true", help="print the daemon's JSON")
        p.add_argument("--pause", action="store_true",
                       help="with remove: wait for Enter before exiting")
        p.add_argument("words", nargs="*", metavar="[add|remove] <domain> […]")
    elif cmd in ("learn", "check"):
        p.add_argument("--json", action="store_true", help="print the daemon's JSON")
    return p


COMMANDS = {
    "status": cmd_status,
    "unlock": cmd_unlock,
    "scroll": cmd_scroll,
    "lock": cmd_lock,
    "log": cmd_log,
    "groups": cmd_groups,
    "appeal": cmd_appeal,
    "watch": cmd_watch,
    "learned": cmd_learned,
    "learn": cmd_learn,
    "check": cmd_check,
}


def pause():
    if not stdin_is_tty():
        return
    try:
        input(c("Press Enter to close.", "dim"))
    except (EOFError, KeyboardInterrupt):
        pass


def run(argv=None):
    global _color
    _color = _color_wanted()
    if argv is None:
        argv = sys.argv[1:]
    argv = list(argv)
    if not argv:
        cmd, rest = "status", []
    elif argv[0] in ("-h", "--help", "help"):
        out(USAGE.rstrip())
        return EXIT_OK
    elif argv[0].startswith("-"):
        cmd, rest = "status", argv
    else:
        cmd, rest = argv[0], argv[1:]
    if cmd not in COMMANDS:
        err("focus: unknown command '%s'.\n\n%s" % (cmd, USAGE.rstrip()))
        return EXIT_USAGE
    try:
        args = build_parser(cmd).parse_intermixed_args(rest)
    except SystemExit as e:
        return e.code if isinstance(e.code, int) else EXIT_USAGE
    try:
        code = COMMANDS[cmd](args)
    except Unreachable as e:
        if getattr(args, "json", False):
            out(UNREACHABLE_JSON)
        err(e.message)
        code = e.code
    except CliExit as e:
        if e.message:
            (err if e.to_stderr else out)(e.message)
        code = e.code
    except Cancelled:
        out("Cancelled.")
        code = EXIT_FAIL
    if getattr(args, "pause", False):
        pause()
    return code


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    try:
        code = run(argv)
    except KeyboardInterrupt:
        code = EXIT_INTERRUPT
    except BrokenPipeError:
        # `focus log | head`: stop quietly.
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
        except (OSError, ValueError, AttributeError):
            pass
        code = EXIT_OK
    sys.exit(code)


if __name__ == "__main__":
    main()
