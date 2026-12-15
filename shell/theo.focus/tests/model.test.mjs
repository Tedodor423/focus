// Unit tests for Model.js (the plugin's pure logic):
//   node --test shell/theo.focus/tests/
import { test } from "node:test"
import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import { dirname, join } from "node:path"
import { fileURLToPath } from "node:url"

const here = dirname(fileURLToPath(import.meta.url))
const NAMES = [
  "WARN_SECONDS", "GLYPH_LOCK", "GLYPH_UNLOCK", "GLYPH_ALERT", "GLYPH_PENALTY", "safeId", "safeAddress",
  "escapeMarkup", "oneLine", "parseStatus", "normalizeStatus", "activeUnlocks", "activePenalties",
  "monitorProblem", "shortLeft", "longLeft", "barView", "newMemo", "diff", "warnNotice", "relockNotice",
  "penaltyEndNotice", "penaltyLines", "compileRegexes", "windowsToClose", "closeDispatch", "terminalArgv",
  "notifyArgv", "TERMINAL_SCRIPT", "TERMINAL_SCRIPT_WAIT", "focusArgs", "healthNotice", "cardScreen", "shownFromText", "shownToText",
  "SCROLL_ID", "GLYPH_TIMER", "normalizeScroll", "scrollEntry", "openUntil", "staysOpenAfter"
]
const M = (() => {
  const src = readFileSync(join(here, "..", "Model.js"), "utf8").replace(/^\.pragma library\s*$/m, "")
  return new Function(src + "\nreturn {" + NAMES.map((n) => `${n}: ${n}`).join(",") + "}")()
})()

const NOW = 1793900000

function raw(over = {}) {
  return Object.assign({
    ok: true, version: "0.1.0", mode: "light", now: NOW, started: NOW - 10000, day_start: NOW - 40000,
    groups: [
      { id: "youtube", label: "YouTube", enabled: true, unlockable: true, locked: true, unlocked_until: null,
        used_today_min: 15, daily_minutes: 40, max_minutes: 20,
        webapp_classes: ["^chrome-(www\\.)?youtube\\.com__"], hosts_count: 0, url_block: ["youtube.com"], url_allow: [] },
      { id: "reddit", label: "Reddit", enabled: true, unlockable: true, locked: true, unlocked_until: null,
        used_today_min: 0, daily_minutes: 40, max_minutes: 20,
        webapp_classes: ["(?i)^chrome-(www\\.)?reddit\\.com__"] },
      { id: "porn", label: "Porn", enabled: true, unlockable: false, locked: true, unlocked_until: null, webapp_classes: [] }
    ],
    unlocks: [], lists: {}, judge_calls_last_hour: 0, penalties: [],
    watch: { mode: "observe", title_interval_seconds: 60, last_seen: NOW - 20,
             last: { t: NOW - 20, verdict: "working", app: "foot", title: "x", source: "title" }, flags_today: 2 }
  }, over)
}
const ok = (o) => M.parseStatus(0, JSON.stringify(o)).status

function unlocked(o, id, until) {
  const g = o.groups.find((x) => x.id === id)
  g.locked = false
  g.unlocked_until = until
  o.unlocks.push({ group: id, label: g.label, since: until - 900, until, minutes: 15, reason: "r" })
  return o
}

const PEN = { id: "p1a2b3c4", since: NOW - 60, until: NOW + 1740, domain: "news.ycombinator.com", app: "Hacker News",
              title: "Hacker News - Vivaldi", description: "news aggregator", source: "title", reason: "streak" }

test("parseStatus: ok, unreachable, errors", () => {
  assert.equal(M.parseStatus(0, JSON.stringify(raw())).kind, "ok")
  assert.equal(M.parseStatus(3, '{"ok":false,"error":"daemon_unreachable"}\n').kind, "unreachable")
  assert.equal(M.parseStatus(3, "").kind, "unreachable")
  assert.equal(M.parseStatus(1, '{"ok":false,"error":"daemon_unreachable"}').kind, "unreachable")
  const e = M.parseStatus(1, '{"ok":false,"error":"forbidden","message":"not allowed"}')
  assert.deepEqual([e.kind, e.message], ["error", "not allowed"])
  assert.equal(M.parseStatus(0, "garbage").kind, "error")
  assert.equal(M.parseStatus(-2, "").kind, "error")
  assert.match(M.parseStatus(-1, "").message, /timed out/)
  assert.equal(M.parseStatus(0, '{"ok":true}').kind, "error")
})

test("normalizeStatus drops bad ids and bounds strings", () => {
  const o = raw({ penalties: [PEN, { ...PEN, id: "p; rm -rf /" }, { ...PEN, id: "p2", title: "x".repeat(5000) }] })
  o.groups.push({ id: "../evil", label: "x" })
  const s = ok(o)
  assert.equal(s.groups.length, 3)
  assert.deepEqual(s.penalties.map((p) => p.id), ["p1a2b3c4", "p2"])
  assert.equal(s.penalties[1].title.length, 300)
  assert.equal(s.watch.title_interval_seconds, 60)
})

test("bar: quiet lock when everything is locked", () => {
  const v = M.barView("ok", ok(raw()), "", NOW)
  assert.equal(v.text, M.GLYPH_LOCK)
  assert.equal(v.dimmed, true)
  assert.equal(v.warning, false)
  assert.match(v.tooltip, /everything locked/)
  assert.match(v.tooltip, /Monitor: observe/)
})

test("bar: soonest unlock first, +n for more, penalties counted", () => {
  const o = unlocked(unlocked(raw(), "reddit", NOW + 1500), "youtube", NOW + 700)
  o.penalties = [PEN]
  const v = M.barView("ok", ok(o), "", NOW)
  assert.equal(v.text, M.GLYPH_UNLOCK + " YouTube 12m +1 " + M.GLYPH_PENALTY + " 1")
  assert.equal(v.dimmed, false)
  assert.match(v.tooltip, /YouTube unlocked · 12 min left/)
  assert.match(v.tooltip, /Penalty: Hacker News · 29 min left \(p1a2b3c4\)/)
  assert.match(v.tooltip, /Middle-click: appeal/)
  assert.equal(M.barView("ok", ok(unlocked(raw(), "youtube", NOW + 45)), "", NOW).text, M.GLYPH_UNLOCK + " YouTube 45s")
})

test("bar: warning when unreachable or erroring", () => {
  const u = M.barView("unreachable", null, "focusd is not reachable", NOW)
  assert.equal(u.warning, true)
  assert.equal(u.text, M.GLYPH_ALERT)
  assert.match(u.tooltip, /daemon is not reachable/)
  const e = M.barView("error", ok(raw()), "the focus command could not be started", NOW)
  assert.equal(e.warning, true)
  assert.match(e.tooltip, /could not be started/)
  assert.equal(M.barView("init", null, "", NOW).dimmed, true)
})

test("monitor warning: stale, null after grace, off", () => {
  const stale = raw(); stale.watch.last_seen = NOW - 181
  assert.match(M.monitorProblem(ok(stale), NOW), /not reporting \(last check 3 min ago\)/)
  const v = M.barView("ok", ok(stale), "", NOW)
  assert.equal(v.warning, true)
  assert.equal(v.text, M.GLYPH_ALERT)
  assert.match(v.tooltip, /screen monitor is not reporting/)
  const fresh = raw(); fresh.watch.last_seen = NOW - 179
  assert.equal(M.monitorProblem(ok(fresh), NOW), "")
  const nul = raw(); nul.watch.last_seen = null; nul.watch.last = null
  assert.match(M.monitorProblem(ok(nul), NOW), /no check since focusd started/)
  nul.started = NOW - 100   // grace: daemon just (re)started
  assert.equal(M.monitorProblem(ok(nul), NOW), "")
  const off = raw(); off.watch.mode = "off"; off.watch.last_seen = null
  assert.equal(M.monitorProblem(ok(off), NOW), "")
  // a warning with an unlock still shows the unlock
  const both = unlocked(raw(), "youtube", NOW + 600); both.watch.last_seen = NOW - 999
  assert.equal(M.barView("ok", ok(both), "", NOW).text, M.GLYPH_ALERT + " YouTube 10m")
})

test("diff: re-lock detected only for unlocked -> locked", () => {
  const memo = M.newMemo()
  const a = ok(unlocked(raw(), "youtube", NOW + 600))
  assert.equal(M.diff(null, a, NOW, memo).relocked.length, 0)       // first poll: nothing
  const b = ok(raw())
  const d = M.diff(a, b, NOW + 10, memo)
  assert.deepEqual(d.relocked.map((g) => g.id), ["youtube"])
  // disabled -> enabled is not a re-lock
  const c = raw(); c.groups[1].enabled = false; c.groups[1].locked = false
  assert.equal(M.diff(ok(c), ok(raw()), NOW, memo).relocked.length, 0)
})

test("diff: 2-minute warning fires once, only if seen above 2 min", () => {
  const memo = M.newMemo()
  const until = NOW + 125
  const s = ok(unlocked(raw(), "youtube", until))
  assert.equal(M.diff(null, s, NOW, memo).warn.length, 0)           // 125 s left: armed
  const w = M.diff(s, s, NOW + 6, memo).warn                         // 119 s left
  assert.equal(w.length, 1)
  assert.equal(M.warnNotice(w[0], NOW + 6).headline, "YouTube locks in 2 min")
  assert.equal(M.diff(s, s, NOW + 16, memo).warn.length, 0)         // once only
  // extended: new until -> armed again
  const ext = ok(unlocked(raw(), "youtube", until + 600))
  assert.equal(M.diff(s, ext, NOW + 20, memo).warn.length, 0)
  assert.equal(M.diff(ext, ext, NOW + 610, memo).warn.length, 1)
  // a 90-second grant never warns
  const memo2 = M.newMemo()
  const short = ok(unlocked(raw(), "reddit", NOW + 90))
  assert.equal(M.diff(null, short, NOW, memo2).warn.length, 0)
  assert.equal(M.diff(short, short, NOW + 10, memo2).warn.length, 0)
})

test("diff: new penalties shown once, ended ones reported as over or lifted", () => {
  const memo = M.newMemo()
  const p2 = { ...PEN, id: "p2", since: NOW - 10, until: NOW + 5 }
  const s = ok(raw({ penalties: [PEN, p2] }))
  const d1 = M.diff(null, s, NOW, memo)
  assert.deepEqual(d1.fresh.map((p) => p.id), ["p1a2b3c4", "p2"])   // oldest first
  assert.equal(M.diff(s, s, NOW + 1, memo).fresh.length, 0)
  const later = ok(raw({ penalties: [] }))
  const d2 = M.diff(s, later, NOW + 10, memo)
  const byId = Object.fromEntries(d2.ended.map((p) => [p.id, p.lifted]))
  assert.deepEqual(byId, { p1a2b3c4: true, p2: false })
  assert.equal(M.penaltyEndNotice(d2.ended.find((p) => p.id === "p2")).headline, "Hacker News penalty over")
  assert.equal(M.penaltyEndNotice(d2.ended.find((p) => p.id === "p1a2b3c4")).headline, "Hacker News penalty lifted")
  assert.deepEqual(Object.keys(memo.shown), [])
})

test("windowsToClose: class regexes, (?i), music stays, odd addresses skipped", () => {
  const clients = JSON.stringify([
    { address: "0x55aa01", class: "chrome-www.youtube.com__-Default", title: "Video - YouTube" },
    { address: "0x55aa02", class: "chrome-youtube.com__-Default", title: "YouTube" },
    { address: "0x55aa03", class: "chrome-music.youtube.com__-Default", title: "YouTube Music" },
    { address: "0x55aa04", class: "CHROME-WWW.REDDIT.COM__-Default", title: "reddit" },
    { address: "0x55aa05; rm", class: "chrome-www.youtube.com__-Default", title: "evil" },
    { address: "0x55aa06", class: "foot", title: "foot" },
    "junk"
  ])
  const s = ok(raw())
  const r = M.windowsToClose(clients, s.groups.slice(0, 2))
  assert.deepEqual(r.windows.map((w) => w.address), ["0x55aa01", "0x55aa02", "0x55aa04"])
  assert.equal(M.windowsToClose("nope", s.groups).error !== "", true)
  assert.equal(M.windowsToClose(clients, [s.groups[2]]).windows.length, 0)
  assert.deepEqual(M.compileRegexes(["(unclosed"]).bad, ["(unclosed"])
  assert.equal(M.closeDispatch("0x55aa01"), 'hl.dsp.window.close({ window = "address:0x55aa01" })')
  assert.equal(M.closeDispatch('0x1" }) hl.exec_cmd("x'), "")
})

test("terminal and notify argv: --pause, no interpolation into the script", () => {
  const a = M.terminalArgv("/usr/local/bin/focus", ["appeal", "p1a2b3c4"], "")
  assert.deepEqual(a.slice(0, 8), ["setsid", "uwsm-app", "--", "xdg-terminal-exec", "--app-id=org.omarchy.terminal", "--title=Focus", "-e", "bash"])
  assert.equal(a[9], M.TERMINAL_SCRIPT)
  assert.deepEqual(a.slice(10), ["focus-terminal", "/usr/local/bin/focus", "appeal", "--pause", "p1a2b3c4"])
  assert.ok(!M.TERMINAL_SCRIPT.includes("read"))          // the CLI's --pause waits instead
  assert.deepEqual(M.terminalArgv("/f", ["unlock"], "").slice(10), ["focus-terminal", "/f", "unlock", "--pause"])
  const w = M.terminalArgv("/f", ["watch"], "")
  assert.equal(w[9], M.TERMINAL_SCRIPT_WAIT)                // no --pause there: the script waits
  assert.deepEqual(w.slice(10), ["focus-terminal", "/f", "watch"])
  assert.deepEqual(M.terminalArgv("/f", ["unlock"], "/tmp/term"), ["/tmp/term", "/f", "unlock", "--pause"])
  assert.deepEqual(M.focusArgs(["appeal"]), ["appeal", "--pause"])
  const n = M.notifyArgv("/n", M.relockNotice([{ label: "YouTube" }], 2))
  assert.deepEqual(n, ["/n", "-g", M.GLYPH_LOCK, "-u", "normal", "YouTube is locked again", "Closed 2 windows."])
  assert.equal(M.relockNotice([{ label: "A" }, { label: "B" }], 0).headline, "A, B are locked again")
  assert.equal(M.escapeMarkup("<img src=x> & co"), "&lt;img src=x&gt; &amp; co")
  assert.equal(M.safeId("p1a2b3c4"), true)
  assert.equal(M.safeId("-x; y"), false)
})

test("penaltyLines", () => {
  const l = M.penaltyLines(PEN, NOW)
  assert.equal(l.headline, "Caught: Hacker News")
  assert.equal(l.title, "Hacker News - Vivaldi")
  assert.equal(l.blocked, "Blocked for 29 min.")
  assert.match(l.detail, /^news\.ycombinator\.com is blocked · Caught by the window title · at \d\d:\d\d$/)
  const v = M.penaltyLines({ ...PEN, source: "vision", domain: null, title: "Hacker News", app: "Hacker News", description: "orange site\nlist" }, NOW)
  assert.equal(v.title, "")
  assert.match(v.detail, /^Screenshot: orange site list/)
})

test("health: warning state, tooltip, notify only on a new non-empty set", () => {
  const h = raw({ health: ["hosts: refusing to write (two BEGIN markers)", "judge: not logged in", 7] })
  const v = M.barView("ok", ok(h), "", NOW)
  assert.equal(v.warning, true)
  assert.equal(v.text, M.GLYPH_ALERT)
  assert.match(v.tooltip, /Focus problem: hosts: refusing to write \(two BEGIN markers\)/)
  assert.match(v.tooltip, /Focus problem: judge: not logged in/)
  assert.equal(ok(raw()).health.length, 0)                       // missing field = empty
  assert.equal(M.barView("ok", ok(raw({ health: [] })), "", NOW).warning, false)
  const memo = M.newMemo()
  const a = ok(h), b = ok(raw({ health: ["judge: not logged in", "hosts: refusing to write (two BEGIN markers)"] }))
  assert.equal(M.diff(null, a, NOW, memo).health.length, 2)      // new set: notify
  assert.equal(M.diff(a, a, NOW + 10, memo).health.length, 0)    // same set: quiet
  assert.equal(M.diff(a, b, NOW + 20, memo).health.length, 0)    // same set, other order: quiet
  const c = ok(raw({ health: ["judge: not logged in"] }))
  assert.deepEqual(M.diff(b, c, NOW + 30, memo).health, ["judge: not logged in"])   // changed set: notify
  const clean = ok(raw())
  assert.equal(M.diff(c, clean, NOW + 40, memo).health.length, 0)   // cleared: no notification
  assert.equal(M.diff(clean, c, NOW + 50, memo).health.length, 1)   // back again: notify
  const n = M.healthNotice(["policy: <x> & y"])
  assert.equal(n.headline, "Focus has a problem")
  assert.equal(n.body, "policy: &lt;x&gt; &amp; y")
})

test("overlay card screen falls back when the focused output disappears", () => {
  assert.equal(M.cardScreen(["eDP-1", "DP-3"], "DP-3"), "DP-3")
  assert.equal(M.cardScreen(["eDP-1"], "DP-3"), "eDP-1")          // undocked
  assert.equal(M.cardScreen(["eDP-1"], ""), "eDP-1")
  assert.equal(M.cardScreen([], "DP-3"), "")
})

test("shown penalty ids round-trip through the runtime file, validated", () => {
  const shown = M.shownFromText('{"ids":["p1a2b3c4","bad id; rm",7,"p2"]}')
  assert.deepEqual(Object.keys(shown).sort(), ["p1a2b3c4", "p2"])
  assert.equal(M.shownToText(shown), '{"ids":["p1a2b3c4","p2"]}\n')
  assert.deepEqual(M.shownFromText(""), {})
  assert.deepEqual(M.shownFromText("garbage"), {})
  // a seeded memo suppresses the overlay for an already shown penalty
  const memo = M.newMemo(); memo.shown = M.shownFromText('{"ids":["p1a2b3c4"]}')
  assert.equal(M.diff(null, ok(raw({ penalties: [PEN] })), NOW, memo).fresh.length, 0)
})

// ------------------------------------------------------------ scroll time (§15)

const XG = { id: "x", label: "X", enabled: true, unlockable: true, locked: true, unlocked_until: null,
             webapp_classes: ["^chrome-(www\\.|mobile\\.)?(x|twitter)\\.com__"] }
const LI = { id: "linkedin", label: "LinkedIn", enabled: true, unlockable: true, locked: true, unlocked_until: null,
             webapp_classes: ["^chrome-([a-z]+\\.)?linkedin\\.com__"] }
const SCROLL_IDS = ["reddit", "x", "linkedin"]

// raw() plus the X and LinkedIn groups and an idle, enabled scroll block.
function scrollRaw(over = {}) {
  const o = raw()
  o.groups.push({ ...XG }, { ...LI })
  o.scroll = { enabled: true, label: "Scroll time", daily_minutes: 45, used_today_min: 15, left_today_min: 30,
               groups: [{ id: "reddit", label: "Reddit" }, { id: "x", label: "X" }, { id: "linkedin", label: "LinkedIn" }],
               active: null, ...over }
  return o
}

// A scroll session opening `ids` until `until`, as the daemon reports it
// (group records: locked false, scroll true, unlocked_until = the later end).
function scrolling(o, until, ids = SCROLL_IDS, minutes = 15) {
  o.scroll.active = { since: until - minutes * 60, until, minutes, groups: ids }
  for (const id of ids) {
    const g = o.groups.find((x) => x.id === id)
    g.locked = false
    g.scroll = true
    g.unlocked_until = Math.max(g.unlocked_until ?? 0, until)
  }
  return o
}

// A judge unlock on top, keeping unlocked_until the later of the two.
function judged(o, id, until) {
  const g = o.groups.find((x) => x.id === id)
  const prev = g.unlocked_until
  unlocked(o, id, until)
  g.unlocked_until = Math.max(prev ?? 0, until)
  return o
}

const tipLines = (v) => v.tooltip.split("\n")

test("scroll: missing or junk = off; fields bounded and validated", () => {
  const off = { enabled: false, label: "Scroll time", daily_minutes: 0, used_today_min: 0, left_today_min: 0, groups: [], active: null }
  assert.deepEqual(ok(raw()).scroll, off)                       // older daemon: no scroll field
  assert.deepEqual(ok(raw({ scroll: "yes" })).scroll, off)
  assert.deepEqual(ok(raw({ scroll: [1, 2] })).scroll, off)
  assert.deepEqual(ok(raw({ scroll: null })).scroll, off)

  const j = ok(raw({ scroll: {
    enabled: "true", label: 7, daily_minutes: "45", used_today_min: -3,
    groups: [{ id: "../x" }, { id: "reddit", label: "Reddit\nnow" }, { id: "reddit", label: "dup" }, "junk",
             { id: "x" }, { id: "@scroll", label: "pseudo" }],
    active: { until: "soon", groups: ["reddit"] }
  } })).scroll
  assert.equal(j.enabled, false)                                 // only literal true
  assert.equal(j.label, "Scroll time")
  assert.deepEqual([j.daily_minutes, j.used_today_min, j.left_today_min], [0, 0, 0])
  assert.deepEqual(j.groups, [{ id: "reddit", label: "Reddit now" }, { id: "x", label: "x" }])
  assert.equal(j.active, null)                                   // no numeric until

  const a = ok(raw({ scroll: {
    enabled: true, label: "S".repeat(500), daily_minutes: 45, used_today_min: 15,
    groups: [], active: { since: NOW - 60, until: NOW + 600, minutes: 10.4,
                          groups: ["reddit", "@scroll", "x; rm -rf /", "x", "reddit", 7, null] }
  } })).scroll
  assert.equal(a.left_today_min, 30)                             // missing left: daily - used
  assert.ok(a.label.length <= 80)
  assert.deepEqual(a.active, { since: NOW - 60, until: NOW + 600, minutes: 10, groups: ["reddit", "x"] })
  assert.equal(ok(raw({ scroll: { enabled: true, daily_minutes: 45, used_today_min: 50 } })).scroll.left_today_min, 0)

  // the pseudo id can never be a group, an unlock or a scroll group
  const o = raw()
  o.groups.push({ id: "@scroll", label: "x", enabled: true, locked: false, unlocked_until: NOW + 600, webapp_classes: [".*"] })
  o.unlocks.push({ group: "@scroll", label: "x", until: NOW + 600 })
  const s = ok(o)
  assert.equal(M.SCROLL_ID, "@scroll")
  assert.equal(M.safeId(M.SCROLL_ID), false)
  assert.deepEqual(s.groups.map((g) => g.id), ["youtube", "reddit", "porn"])
  assert.equal(s.unlocks.length, 0)
  assert.equal(M.activeUnlocks(s, NOW).length, 0)
})

test("scroll: an active session is ONE bar entry, sorted with judge unlocks", () => {
  const s = ok(scrolling(scrollRaw(), NOW + 720))
  const list = M.activeUnlocks(s, NOW)
  assert.equal(list.length, 1)
  assert.deepEqual([list[0].group, list[0].scroll, list[0].label], ["@scroll", true, "Scroll time"])
  assert.deepEqual(list[0].groups, SCROLL_IDS)
  assert.deepEqual(list[0].labels, ["Reddit", "X", "LinkedIn"])
  const v = M.barView("ok", s, "", NOW)
  assert.equal(v.text, M.GLYPH_UNLOCK + " Scroll time 12m")
  assert.deepEqual(v.lines, [M.GLYPH_UNLOCK, "12m"])
  assert.equal(v.dimmed, false)
  const lines = tipLines(v)
  assert.ok(lines.includes("Focus · Scroll time on"), v.tooltip)
  assert.ok(lines.some((l) => /^Scroll time · 12 min left \(until \d\d:\d\d\) · Reddit, X, LinkedIn$/.test(l)), v.tooltip)
  assert.ok(!/Reddit unlocked/.test(v.tooltip))                  // not listed one by one
  assert.ok(!/min left today/.test(v.tooltip))                   // the idle line only shows when off
  assert.match(v.tooltip, /Click: unlock \/ scroll time · Right-click: lock all now/)

  // a judge unlock ending sooner comes first
  const both = ok(judged(scrolling(scrollRaw(), NOW + 720), "youtube", NOW + 300))
  const vb = M.barView("ok", both, "", NOW)
  assert.equal(vb.text, M.GLYPH_UNLOCK + " YouTube 5m +1")
  assert.deepEqual(M.activeUnlocks(both, NOW).map((u) => u.group), ["youtube", "@scroll"])
  assert.ok(tipLines(vb).includes("Focus · 1 unlocked · Scroll time on"), vb.tooltip)
  const ti = tipLines(vb)
  assert.ok(ti.findIndex((l) => l.startsWith("YouTube unlocked")) < ti.findIndex((l) => l.startsWith("Scroll time ·")))
  // ... and one ending later comes after
  const later = ok(judged(scrolling(scrollRaw(), NOW + 720), "youtube", NOW + 1500))
  assert.equal(M.barView("ok", later, "", NOW).text, M.GLYPH_UNLOCK + " Scroll time 12m +1")

  // a custom label is used as given; an expired session shows nothing
  assert.equal(M.barView("ok", ok(scrolling(scrollRaw({ label: "Social" }), NOW + 45)), "", NOW).text, M.GLYPH_UNLOCK + " Social 45s")
  assert.equal(M.activeUnlocks(ok(scrolling(scrollRaw(), NOW - 1)), NOW).length, 0)
})

test("scroll: the fallback doesn't add scroll groups one by one, but never hides an open group", () => {
  // scroll-only groups: covered by the scroll entry
  const s = ok(scrolling(scrollRaw(), NOW + 600))
  assert.deepEqual(M.activeUnlocks(s, NOW).map((u) => u.group), ["@scroll"])
  // a scroll group whose record says it stays open longer (judge unlock
  // missing from `unlocks`) is still listed on its own
  const o = scrolling(scrollRaw(), NOW + 600)
  o.groups.find((g) => g.id === "reddit").unlocked_until = NOW + 1500
  assert.deepEqual(M.activeUnlocks(ok(o), NOW).map((u) => u.group), ["@scroll", "reddit"])
  // groups say "open through scroll" but there is no session: list them
  const lost = scrolling(scrollRaw(), NOW + 600)
  lost.scroll.active = null
  assert.deepEqual(M.activeUnlocks(ok(lost), NOW).map((u) => u.group), SCROLL_IDS)
  // a group outside the session is unaffected
  const yt = scrolling(scrollRaw(), NOW + 600, ["x"])
  const g = yt.groups.find((x) => x.id === "youtube"); g.locked = false; g.unlocked_until = NOW + 300
  assert.deepEqual(M.activeUnlocks(ok(yt), NOW).map((u) => u.group), ["youtube", "@scroll"])
})

test("scroll: tooltip and hint when off, used up, disabled or missing", () => {
  const idle = M.barView("ok", ok(scrollRaw()), "", NOW)
  assert.equal(idle.text, M.GLYPH_LOCK)
  assert.equal(idle.dimmed, true)
  assert.ok(tipLines(idle).includes("Focus · everything locked"))
  assert.ok(tipLines(idle).includes("Scroll time: 30 of 45 min left today"), idle.tooltip)
  assert.match(idle.tooltip, /Click: unlock \/ scroll time/)
  const used = M.barView("ok", ok(scrollRaw({ used_today_min: 45, left_today_min: 0 })), "", NOW)
  assert.ok(tipLines(used).includes("Scroll time: 0 of 45 min left today"), used.tooltip)
  for (const sc of [{ enabled: false, daily_minutes: 0, groups: [], active: null }, undefined]) {
    const o = raw(); if (sc) o.scroll = sc
    const v = M.barView("ok", ok(o), "", NOW)
    assert.ok(!/Scroll time/i.test(v.tooltip), v.tooltip)
    assert.match(v.tooltip, /Click: unlock · Right-click: lock all now/)
  }
  // error phase with a last good status keeps the hint
  assert.match(M.barView("error", ok(scrollRaw()), "x", NOW).tooltip, /unlock \/ scroll time/)
})

test("scroll: one warning 2 min before it ends, re-armed by an extension", () => {
  const memo = M.newMemo()
  const until = NOW + 125
  const s = ok(scrolling(scrollRaw(), until))
  assert.equal(M.diff(null, s, NOW, memo).warn.length, 0)          // 125 s left: armed
  const w = M.diff(s, s, NOW + 6, memo).warn                        // 119 s left
  assert.equal(w.length, 1)
  assert.equal(w[0].scroll, true)
  const n = M.warnNotice(w[0], NOW + 6)
  assert.equal(n.headline, "Scroll time ends in 2 min")
  assert.equal(n.body, "Reddit, X, LinkedIn lock again. Their web app windows close.")
  const argv = M.notifyArgv("/n", n)
  assert.deepEqual(argv, ["/n", "-g", M.GLYPH_TIMER, "-u", "normal", "Scroll time ends in 2 min",
                          "Reddit, X, LinkedIn lock again. Their web app windows close."])
  assert.ok(!argv.join(" ").includes("@scroll"))
  assert.equal(M.diff(s, s, NOW + 16, memo).warn.length, 0)        // once per end time
  // extended: new until -> armed again, warns again before the new end
  const ext = ok(scrolling(scrollRaw(), until + 600, SCROLL_IDS, 25))
  assert.equal(M.diff(s, ext, NOW + 20, memo).warn.length, 0)
  assert.equal(M.diff(ext, ext, NOW + 610, memo).warn.length, 1)
  // a session that starts with under 2 min left never warns
  const memo2 = M.newMemo()
  const short = ok(scrolling(scrollRaw(), NOW + 90))
  assert.equal(M.diff(null, short, NOW, memo2).warn.length, 0)
  assert.equal(M.diff(short, short, NOW + 10, memo2).warn.length, 0)
  // one group, markup in a label
  const one = scrolling(scrollRaw({ groups: [{ id: "x", label: "<X>" }] }), NOW + 125, ["x"])
  const e = M.scrollEntry(ok(one), NOW)
  assert.equal(M.warnNotice(e, NOW + 6).body, "&lt;X&gt; locks again. Its web app windows close.")
})

test("scroll: ending re-locks its groups once and closes their web apps", () => {
  const memo = M.newMemo()
  const a = ok(scrolling(scrollRaw(), NOW + 600))
  M.diff(null, a, NOW, memo)
  const b = ok(scrollRaw({ used_today_min: 45, left_today_min: 0 }))
  const d = M.diff(a, b, NOW + 601, memo)
  assert.deepEqual(d.relocked.map((g) => g.id), SCROLL_IDS)
  assert.ok(d.relocked.every((g) => M.safeId(g.id)))
  assert.equal(M.relockNotice(d.relocked, 3).headline, "Reddit, X, LinkedIn are locked again")
  const clients = JSON.stringify([
    { address: "0x55aa04", class: "chrome-www.reddit.com__-Default", title: "reddit" },
    { address: "0x55aa06", class: "chrome-x.com__-Default", title: "Home / X" },
    { address: "0x55aa07", class: "chrome-www.linkedin.com__-Default", title: "Feed | LinkedIn" },
    { address: "0x55aa01", class: "chrome-www.youtube.com__-Default", title: "YouTube" }
  ])
  assert.deepEqual(M.windowsToClose(clients, d.relocked).windows.map((w) => w.address), ["0x55aa04", "0x55aa06", "0x55aa07"])
  // nothing to relock from a running session to the next poll of it
  assert.equal(M.diff(a, a, NOW + 10, M.newMemo()).relocked.length, 0)
})

test("scroll + a judge unlock on the same group: no re-lock while either runs", () => {
  // Reddit: judge unlock until +1500, scroll (Reddit, X, LinkedIn) until +600
  const memo = M.newMemo()
  const a = ok(scrolling(judged(scrollRaw(), "reddit", NOW + 1500), NOW + 600))
  assert.equal(a.groups.find((g) => g.id === "reddit").unlocked_until, NOW + 1500)
  assert.deepEqual(M.activeUnlocks(a, NOW).map((u) => u.group), ["@scroll", "reddit"])
  assert.equal(M.openUntil(a, "reddit"), NOW + 1500)
  assert.equal(M.staysOpenAfter(a, "reddit", NOW + 600), true)
  assert.equal(M.staysOpenAfter(a, "x", NOW + 600), false)
  const e = M.scrollEntry(a, NOW)
  assert.deepEqual(e.labels, ["Reddit", "X", "LinkedIn"])
  assert.deepEqual(e.closing, ["X", "LinkedIn"])
  M.diff(null, a, NOW, memo)
  const w = M.diff(a, a, NOW + 481, memo).warn                       // 119 s before scroll ends
  assert.equal(w.length, 1)
  assert.equal(M.warnNotice(w[0], NOW + 481).body, "X, LinkedIn lock again. Their web app windows close.")
  // scroll ends: X and LinkedIn lock, Reddit stays open on its judge unlock
  const b = judged(scrollRaw({ used_today_min: 30, left_today_min: 15 }), "reddit", NOW + 1500)
  const d = M.diff(a, ok(b), NOW + 601, memo)
  assert.deepEqual(d.relocked.map((g) => g.id), ["x", "linkedin"])
  assert.equal(M.relockNotice(d.relocked, 0).headline, "X, LinkedIn are locked again")

  // the other way round: the judge unlock ends first, scroll keeps Reddit open
  const memo2 = M.newMemo()
  const c = ok(scrolling(judged(scrollRaw(), "reddit", NOW + 125), NOW + 1500))
  M.diff(null, c, NOW, memo2)
  assert.equal(M.diff(c, c, NOW + 6, memo2).warn.length, 0)       // no "Reddit locks in 2 min": it doesn't
  const after = ok(scrolling(scrollRaw(), NOW + 1500))             // judge unlock gone, scroll still on
  assert.equal(M.diff(c, after, NOW + 130, memo2).relocked.length, 0)
  assert.deepEqual(M.activeUnlocks(after, NOW + 130).map((u) => u.group), ["@scroll"])
  // a judge unlock without scroll still warns as before
  const memo3 = M.newMemo()
  const plain = ok(judged(scrollRaw(), "reddit", NOW + 125))
  M.diff(null, plain, NOW, memo3)
  assert.equal(M.warnNotice(M.diff(plain, plain, NOW + 6, memo3).warn[0], NOW + 6).headline, "Reddit locks in 2 min")
  // scroll ends while the judge unlock covers every group: warns, no body
  const all = ok(scrolling(judged(scrollRaw(), "x", NOW + 1500), NOW + 600, ["x"]))
  assert.deepEqual(M.scrollEntry(all, NOW).closing, [])
  assert.equal(M.warnNotice(M.scrollEntry(all, NOW), NOW + 481).body, "")
})

test("scroll: terminal argv (--pause last), never the pseudo id", () => {
  const a = M.terminalArgv("/f", ["scroll"], "")
  assert.equal(a[9], M.TERMINAL_SCRIPT)                            // the CLI's --pause waits
  assert.deepEqual(a.slice(10), ["focus-terminal", "/f", "scroll", "--pause"])
  assert.deepEqual(M.terminalArgv("/f", ["scroll", "stop"], "").slice(10), ["focus-terminal", "/f", "scroll", "stop", "--pause"])
  assert.deepEqual(M.terminalArgv("/f", ["scroll"], "/tmp/term"), ["/tmp/term", "/f", "scroll", "--pause"])
  assert.deepEqual(M.focusArgs(["scroll", "15"]), ["scroll", "15", "--pause"])
  assert.deepEqual(M.focusArgs(["unlock"]), ["unlock", "--pause"])  // unchanged
  // windowsToClose only ever gets group records; a pseudo entry would match nothing
  const e = M.scrollEntry(ok(scrolling(scrollRaw(), NOW + 600)), NOW)
  assert.equal(e.webapp_classes, undefined)
  assert.deepEqual(M.windowsToClose('[{"address":"0x1","class":"chrome-x.com__-Default"}]', [e]).windows, [])
})
