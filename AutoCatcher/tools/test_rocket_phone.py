"""Offline checks for the Rocket Battle switch ON THE PHONE (Benny 2026-12-04: "add this feature as a button within the
autocatcher app. with options"). No phone, no game, no Frida, no adb: fakes stand in for all of them.
    python test_rocket_phone.py

  1. rocket_run.py, read: no screen tap anywhere (Benny 12-03: "all these actions need to happen in game") -- the one
     Android key is BACK off an AR screen; the game calls of the in-game script are all inside the tick; the exports the
     Python side calls exist; a slice of the bag is never read during a battle.
  2. rocket_run.py's own rules, run: the options (the app's files over the defaults, nonsense = the default), the switch
     (off is believed only twice), a run's counters (one flip = one run), the count of STOP AFTER, the words of the app's
     line, the status file, the two-crashes rule.
  3. run_rocket.sh, read: run_gym.sh's environment and python pick, the exact command line, never a kill, never the game,
     never the joystick, never a write to the switch.
  4. run_rocket.sh, RUN (bash + a fake rocket_run.py in a temp folder): off at start; not deployed; the game closed, then
     up; ONE runner with the exact command line, which writes the app's line itself; a second copy leaves; Gym Battle on
     = no runner; Catch Rewards = no runner; switch off = the runner's own exit, then "off"; DONE stays until the count
     is set again; STOPPED stays until the switch is set again; three quick failures = STOPPED; --preflight.
"""
import contextlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import types

if importlib.util.find_spec("frida") is None:                # CI / the offline sandbox: nothing here ever attaches
    sys.modules["frida"] = types.ModuleType("frida")
HERE = os.path.dirname(os.path.abspath(__file__))
AC = os.path.dirname(HERE)                                    # AutoCatcher (the phone's ~/pogo)
sys.path.insert(0, HERE)
os.environ.pop("POGO_ON_PHONE", None)                        # (this process is the PC side)
import rocket_run as rr  # noqa: E402

FAILS = []


def check(cond, msg):
    if not cond:
        FAILS.append(msg)
        print("  FAIL: " + msg)
    return bool(cond)


def read(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read()


# ---- 1. the runner, read ------------------------------------------------------------------------------------------------
def read_checks():
    src = read(os.path.join(HERE, "rocket_run.py"))
    py = src.split('\n"""\n\n\ndef log(s):', 1)[1]
    js = rr.JS
    check("input tap" not in src and "input swipe" not in src and "sendevent" not in src, "no screen tap, swipe or raw touch event anywhere in rocket_run.py")
    keys = re.findall(r"input keyevent (\d+)", src)
    check(keys == ["4"], "the only Android key the runner ever sends is BACK (off an AR screen), once in the code: %r" % keys)
    check("screencap" not in src, "no screenshot is taken")
    check("subprocess" not in py and "adb -s" not in py, "the device is reached through cutoff_hunt.adb only (adb on the PC, the root shell on the phone)")
    for word in ("force-stop", "am start -n com.nianticlabs", "monkey", "pm clear", "kill -9"):
        check(word not in src, "never '%s' (the game is never started, stopped or restarted)" % word)
    check(len(re.findall(r"Interceptor\.attach\(", js.split("/* ---- end of the live-graph helpers ---- */")[-1])) == 1 and "methodOn(K.Sched, 'LateUpdate', 0)" in js,
          "ONE hook, the scheduler's LateUpdate: every game call rides on the game's own thread")
    ex = js.split("rpc.exports = {", 1)[1]
    body = lambda name: re.search(r"\n  %s: function \([^)]*\) \{(.*?)\},\n" % name, ex, re.S)
    for name in ("roster", "opts", "swap", "pick", "open", "team", "auto", "fastmg", "moves", "calc", "cht", "faroute"):
        m = body(name)
        check(m is not None and "call(" not in m.group(1) and "RINV" not in m.group(1), "export %s only sets a flag or a number (no game call from Frida's own thread)" % name)
    for name in ("install", "stops", "state", "radar", "fa", "diag", "diagDone"):
        check(re.search(r"\n  %s: function" % name, ex) is not None, "export %s is there" % name)
    used = set(re.findall(r"\bex\.([a-z_]+)\(", py)) | set(re.findall(r'box\["ex"\]\.([a-z_]+)\(', py))
    have = {re.sub(r"([A-Z])", lambda m: "_" + m.group(1).lower(), n) for n in re.findall(r"\n  ([A-Za-z]+): function", ex)}
    check(used <= have, "every export the Python side calls exists in the script: missing %s" % sorted(used - have))
    check("if (ROST.want && !/(^| > )CombatVNextBattleState(Shim)?( > |$)/.test(CHAIN)) rosterTick();" in js, "the bag is never read during a battle")
    # the first live run from the phone (12-04): what it showed, and what Benny asked for while it ran
    check("B.pick = {at: now, obj: ALLY.obj, cps: null, n: 0, last: 0};" in js and "    chargedTick(now, bs);\n    try { pickTick(bs, now); } catch (eP) {" in js and "B.pick = null; }   /* anything wrong" in js,
          "a faint opens a pick, and the fight tick serves it (the game's 10 s countdown is not waited for)")
    pk = js.split("function pickTick(bs, now) {", 1)[1].split("\nfunction chargedTick", 1)[0]
    check("call(M.swapBtn, x.b, 'Swap')" in pk and "input" not in pk.replace("the fight input", ""), "the pick is the reserve button's own Swap(), in the game (no screen tap)")
    check("want[Math.floor(q.n / 4) % want.length]" in pk, "the wanted reserve gets four tries (2.8 s) before the other one: a pick that is walking in is not swapped out again")
    check("if (now - q.at > 12000)" in pk and "now - q.last < 700" in pk, "the pick is tried at most every 0.7 s, for at most 12 s")
    check("if (B.cmAt && B.cmSeen && (B.oppAt || 0) < B.cmAt && now - B.cmAt < 16000) return;" in js, "no charged tap while our own charged move is still playing on the same opponent")
    check("    if (SWAPQ) { var q = SWAPQ; SWAPQ = null; swapNow(bs, q); }\n" in js, "a swap request is served at once or not at all (never a stale one)")
    check('return out_stop("the stop file cannot be removed' in py and py.index('return out_stop("the stop file cannot be removed') < py.index("pg.get_session()"),
          "a stop file that cannot be removed stops the runner BEFORE any attach")
    check("var cc = CALC.ch[k], cd = (cc.dmg || 0) * KD," in js and "if (fdOk) KD = fdM / CALC.fd;" in js, "charged damage is scaled by what the fast move really does")
    check("I32C.writeS32(1); var okb = call(M.mdButton, tg, 'ButtonPressed', [I32C])" in js, "'Use your Rocket Radar?' is answered in-game with ModalEvent.OK (1)")
    check("GIOVANNI" in py and '(r["ch"] or 0) != GIOVANNI' in py, "Giovanni (the Super Rocket Radar) is never a target")
    check('706' not in py and '708' not in py, "no Golden Razz / Silver Pinap id in the Python side")
    check("THROW.writeS32(5)" in js and re.search(r"IncidentInvasionState\(Shim\)\? > Encounter", js) is not None, "the only throw is a Premier Ball (5) at the shadow Pokemon's own encounter")


# ---- 2. the runner's own rules ------------------------------------------------------------------------------------------
class Args:
    switch = None
    status = None
    target = "all"
    stop_after = 0
    radius = 2500
    no_buddy = False
    full_minigame = False


def rule_checks():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        was = dict(rr.OPTF), rr.S, rr.RUNF, rr.CRASHF, rr.STOPFILE
        try:
            rr.OPTF = {k: os.path.join(td, "opt_%s" % k) for k in rr.OPTF}
            rr.S, rr.RUNF, rr.CRASHF, rr.STOPFILE = td, os.path.join(td, "run.json"), os.path.join(td, "crash.json"), os.path.join(td, "stop")

            def put(name, text):
                with open(rr.OPTF[name], "w", newline="\n") as f:
                    f.write(text)

            a = Args()
            dflt = {"target": "all", "stop": 0, "range": 2500, "buddy": 1, "quick": 1}
            check(rr.read_opts(a) == dflt, "no switch: the command line's defaults %r" % rr.read_opts(a))
            a.switch = os.path.join(td, "flag")
            check(rr.read_opts(a) == dflt, "the switch, no option file yet: the same defaults")
            put("target", "leaders\n"); put("stop", "4\n"); put("range", "0\n"); put("buddy", "0\n"); put("quick", "0\n")
            check(rr.read_opts(a) == {"target": "leaders", "stop": 4, "range": 0, "buddy": 0, "quick": 0}, "the app's files are read: %r" % rr.read_opts(a))
            put("target", "everything"); put("stop", "-3"); put("range", "far"); put("buddy", ""); put("quick", "9999999")
            check(rr.read_opts(a) == dflt, "nonsense in a file leaves the default: %r" % rr.read_opts(a))
            put("range", "999999"); put("buddy", "7")
            o = rr.read_opts(a)
            check(o["range"] == 20000 and o["buddy"] == 1, "a number over the top is capped (range 20 km, a switch 1): %r" % o)
            b = Args()
            b.target, b.stop_after, b.radius, b.no_buddy, b.full_minigame = "grunts", 10, 500, True, True
            check(rr.read_opts(b) == {"target": "grunts", "stop": 10, "range": 500, "buddy": 0, "quick": 0}, "the PC's command line options")

            # the switch
            check(rr.switch_on(Args()), "no --switch: always on")
            with open(a.switch, "w") as f:
                f.write("1\n")
            check(rr.switch_on(a) and not rr.stop_wanted(a), "the switch file holds 1: on")
            with open(a.switch, "w") as f:
                f.write("0\n")
            t0 = time.time()
            check(not rr.switch_on(a) and time.time() - t0 >= 0.25, "off is believed only at the second read (0.3 s later)")
            check(rr.stop_wanted(a), "switch off = stop wanted")
            with open(a.switch, "w") as f:
                f.write("1\n")
            open(rr.STOPFILE, "w").close()
            check(rr.stop_wanted(a), "the stop file = stop wanted, switch or not")
            os.remove(rr.STOPFILE)

            # a run's counters: one flip = one run
            os.utime(a.switch, (1000000, 1000000))
            st = rr.run_load(a)
            check(st["since"] == 1000000 and st["won"] == 0 and os.path.exists(rr.RUNF), "a first start of this flip: counters from 0, saved")
            st["won"], st["leaders"] = 7, 2
            rr.run_save(st)
            st2 = rr.run_load(a)
            check(st2["won"] == 7 and st2["leaders"] == 2, "the runner started again under the same flip: the counters go on")
            os.utime(a.switch, (1000500, 1000500))
            st3 = rr.run_load(a)
            check(st3["won"] == 0 and st3["since"] == 1000500, "the switch flipped again: a new run from 0")
            with open(rr.RUNF, "w") as f:
                f.write("{broken")
            check(rr.run_load(a)["won"] == 0, "a broken counters file: a new run, no crash")
            check(rr.run_load(Args())["since"] == 0, "no switch (the PC): every start is a new run")

            # the count
            o = {"target": "all", "stop": 0, "range": 2500, "buddy": 1, "quick": 1}
            st = rr.run_new(1)
            st["won"], st["leaders"] = 12, 1
            check(rr.goal(st, o) == (False, "12 won"), "no count: never reached -- %r" % (rr.goal(st, o),))
            check(rr.goal(st, dict(o, stop=10)) == (True, "12 of 10 won"), "10 wins asked, 12 won: reached")
            check(rr.goal(st, dict(o, stop=40)) == (False, "12 of 40 won"), "40 asked: not yet")
            check(rr.goal(st, dict(o, target="leaders", stop=4)) == (False, "1 of 4 leaders beaten"), "leaders mode counts leaders only")
            st["leaders"] = 4
            check(rr.goal(st, dict(o, target="leaders", stop=4)) == (True, "4 of 4 leaders beaten"), "4 leaders of 4: reached")
            check(rr.goal(st, dict(o, target="grunts", stop=12))[0], "grunts mode counts wins")

            # words
            check(rr.dist_words(320) == "320 m" and rr.dist_words(1000) == "1 km" and rr.dist_words(2500) == "2.5 km", "distances in words")
            w = rr.opts_words({"target": "leaders", "stop": 4, "range": 0, "buddy": 0, "quick": 0})
            check(w == "leaders only (just the grunts a Rocket Radar needs); stop after 4 leaders; no jumps (only Rocket stops in reach); "
                       "the three best (no buddy slot); full minigame", "the options in words: %s" % w)
            w = rr.opts_words(dflt)
            check(w == "every grunt and leader; no stop count; jumps up to 2.5 km; buddy last; quick minigame", "the defaults in words: %s" % w)

            # the app's line
            sf = os.path.join(td, "status.txt")
            open(sf, "w").close()
            s = rr.Status(sf)
            s.set("battling Cliff | 1 of 4 leaders beaten")
            line = read(sf)
            check(re.fullmatch(r"\d\d:\d\d:\d\d battling Cliff \| 1 of 4 leaders beaten\n", line) is not None, "the status line: clock time, then the text -- %r" % line)
            rr.Status(None).set("nothing is written without a path")
            rr.Status(os.path.join(td, "no", "such", "file")).set("a file that cannot be written is no crash")

            # twice in 10 minutes the game went away right after the attach
            check(not rr.crash_hold(), "no crash note: no hold")
            rr.crash_note()
            check(not rr.crash_hold(), "one: no hold")
            rr.crash_note()
            check(rr.crash_hold(), "two within 10 minutes: no more attaching")
            check(not rr.crash_hold(now=time.time() + 601), "... and it lifts by itself 10 minutes later")

            # what counts as "the game went away": never our own detach, and only with the game's process gone
            class Sess:
                def on(self, name, cb):
                    self.name, self.cb = name, cb

            se = Sess()
            g = rr.gone_watch(se)
            se.cb("application-requested", None)
            check(se.name == "detached" and not g["v"], "our own detach is not the game going away")
            se.cb("connection-terminated", None)
            check(g["v"], "a lost connection is")
            g2 = rr.gone_watch(se)
            se.cb("process-terminated", None)
            check(g2["v"], "a game process that ended is")
            was_pid = rr.game_pid
            try:
                rr.game_pid = lambda: 4242
                check(not rr.went_away({"v": True}, 4242, time.time()), "session lost, the same game process still there: no crash note")
                check(not rr.went_away({"v": True}, "4242", time.time()), "... the same when the pid came as text")
                check(rr.went_away({"v": True}, 4242, time.time() - 5) is False, "... (5 s after the attach too)")
                rr.game_pid = lambda: 0
                check(rr.went_away({"v": True}, 4242, time.time() - 5), "session lost + the game's process gone, 5 s after the attach: noted")
                check(not rr.went_away({"v": True}, 4242, time.time() - 31), "... 31 s after the attach: not this runner's attach any more")
                t0 = time.time()
                check(not rr.went_away({"v": False}, 4242, time.time() - 5) and time.time() - t0 >= 0.4, "our own stop (session not lost): never noted")
                rr.game_pid = lambda: 5151
                check(rr.went_away({"v": True}, 4242, time.time() - 5), "the game restarted (another pid) right after the attach: noted")
            finally:
                rr.game_pid = was_pid

            # after a faint: who goes in (the best one for the opponent on the field; the buddy only when clearly better)
            po = rr.pick_order
            check(po(["a", "b", "c"], {"a": False}, "a", None, {"b": 10.0, "c": 9.0}.get) == ["c", "b"], "no buddy slot: the quickest reserve first")
            check(po(["a", "b", "c"], {"a": False}, "a", "c", {"b": 10.0, "c": 9.0}.get) == ["b", "c"], "the buddy a little better: the other reserve still goes first (BUDDY LAST)")
            check(po(["a", "b", "c"], {"a": False}, "a", "c", {"b": 10.0, "c": 6.9}.get) == ["c", "b"], "the buddy clearly better (30 %): the buddy goes in")
            check(po(["a", "b", "c"], {"a": False, "b": False}, "a", "c", {}.get) == ["c"], "a fainted reserve is never picked")
            check(po(["a", "b", "c"], {}, "a", "c", {}.get) == ["b", "c"], "nothing known about the opponent: team order, the buddy last")
            check(po(["a", "b", "c"], {"b": False, "c": False}, "a", None, {}.get) == [], "no reserve alive: nobody")

            # the first bag read: he may be in another app (the app itself, right after the flip) or in a battle -- both are
            # waited for; only 'on screen, no battle, and still no answer' is a failure
            import threading
            said = []
            fr = lambda ev, scr, bat, leave=lambda: False: rr.first_roster(ev, scr, bat, leave, said.append, slice_s=0.05, need_s=0.5, off_s=1.5)
            ev = threading.Event()
            ev.set()
            check(fr(ev, lambda: True, lambda: False) == "got", "the bag answers: got")
            check(fr(threading.Event(), lambda: True, lambda: False) == "none", "on screen, no battle, no answer for the whole wait: that is the failure")
            del said[:]
            check(fr(threading.Event(), lambda: False, lambda: False) == "off" and said and "not on screen" in said[0],
                  "off screen the whole time: no failure -- it lets go of the game, and the app's line says why")
            ev, t0 = threading.Event(), time.time()
            threading.Timer(0.95, ev.set).start()                     # off screen longer than the wait (0.8 s > 0.5 s), then back: the bag comes
            check(fr(ev, lambda: time.time() - t0 > 0.8, lambda: False) == "got", "he looked at the app first (longer than the wait), then came back: got, never a stop")
            ev, t0 = threading.Event(), time.time()
            threading.Timer(0.95, ev.set).start()
            del said[:]
            check(fr(ev, lambda: True, lambda: time.time() - t0 < 0.8) == "got" and any("battle on screen is yours" in x for x in said),
                  "started during his battle (longer than the wait): it waits for the battle, then got")
            check(fr(threading.Event(), lambda: True, lambda: False, leave=lambda: True) == "leave", "the switch went off while it waited: it leaves")
        finally:
            rr.OPTF, (rr.S, rr.RUNF, rr.CRASHF, rr.STOPFILE) = was[0], was[1:]


# ---- 3. the supervisor, read --------------------------------------------------------------------------------------------
def code_lines(sh):
    return "\n".join(ln for ln in sh.splitlines() if not ln.lstrip().startswith("#"))


def script_checks():
    sh, gym = read(os.path.join(AC, "run_rocket.sh")), read(os.path.join(AC, "run_gym.sh"))
    code = code_lines(sh)
    check(sh.startswith("#!/data/data/com.termux/files/usr/bin/bash\n"), "Termux's own bash")
    for ln in ("export PREFIX=/data/data/com.termux/files/usr", "export HOME=/data/data/com.termux/files/home",
               "export LD_LIBRARY_PATH=$HOME/applibs:$PREFIX/lib", "export PATH=$PREFIX/bin:/system/bin", "export POGO_ON_PHONE=1 PYTHONIOENCODING=utf-8"):
        check(ln in sh and ln in gym, "the gym supervisor's environment line: %s" % ln)
    pick = 'for p in "$PREFIX"/bin/python3.[0-9] "$PREFIX"/bin/python3.[0-9][0-9]; do [ -f "$p" ] && PY=$p; done'
    check(pick in sh and pick in gym, "the newest python3.N is picked, never hard-coded")
    check('exec "$PY" -u tools/rocket_run.py --switch "$FLAG" --status "$STATUS" $(extra) >> "$LOG" 2>&1' in code, "the exact command line of the runner")
    check("FLAG=$T/pogo_rocket.on" in code and "STATUS=$T/pogo_rocket_status.txt" in code and "T=/data/local/tmp" in code, "the switch and the status file the app reads")
    for bad in ("kill -9", "kill -TERM", "kill -KILL", "pkill", "killall", "force-stop", "am start", "monkey", "gpsjoystick", "input "):
        check(bad not in code, "never '%s' in run_rocket.sh" % bad)
    check(re.search(r'>\s*"?\$FLAG', code) is None and "GYMFLAG=$T/pogo_gym.on" in code and re.search(r'>\s*"?\$GYMFLAG', code) is None,
          "it never writes the switch (its own or Gym Battle's)")
    check("kill -0" in code, "(the one `kill` is the question whether a pid is alive)")
    texts = re.findall(r'status "([^"]*)"', code) + re.findall(r'latched="([^"]*)"', code)
    check(len(texts) >= 10 and all("'" not in x for x in texts), "no status text holds a quote (root writes it through a quoted shell word)")
    ctl = read(os.path.join(AC, "catcher_ctl.sh"))
    check('rocket-on)  flag_on "$ROCKETFLAG" || setflag "$ROCKETFLAG" 1 "rocket-on";' in ctl, "catcher_ctl.sh: rocket-on writes the flag only when it was off")
    check('rocket-off) setflag "$ROCKETFLAG" 0 "rocket-off" ;;' in ctl, "catcher_ctl.sh: rocket-off writes the flag and nothing else")
    check("rocket_alive" in gym and 'status "waiting: Rocket Battle is finishing its battle"' in gym, "run_gym.sh starts no gym runner beside a Rocket runner")
    py = read(os.path.join(HERE, "rocket_run.py"))
    for k, f in (("target", "pogo_rocket_target.on"), ("stop", "pogo_rocket_stop.on"), ("range", "pogo_rocket_range.on"),
                 ("buddy", "pogo_rocket_buddy.on"), ("quick", "pogo_rocket_quick.on")):
        check(('"%s": T + "%s"' % (k, f)) in py and ("/data/local/tmp/" + f) in ctl, "option %s: the same file in the runner and in catcher_ctl.sh" % k)


# ---- 4. the supervisor, run ---------------------------------------------------------------------------------------------
FAKE = r'''import json, os, sys, time
td = os.environ["ROCKET_FAKE_DIR"]
with open(os.path.join(td, "started.log"), "a") as f:
    f.write(json.dumps({"pid": os.getpid(), "argv": sys.argv[1:], "cwd": os.getcwd().replace("\\", "/")}) + "\n")
def mode():
    try:
        return open(os.path.join(td, "mode")).read().strip()
    except OSError:
        return "run"
def say(s):
    print(time.strftime("%H:%M:%S ") + s, flush=True)
if "--preflight" in sys.argv:
    say("PASS  where this runs: a fake")
    say("PREFLIGHT PASS")
    sys.exit(0)
flag, status = sys.argv[sys.argv.index("--switch") + 1], sys.argv[sys.argv.index("--status") + 1]
m = mode()
if m == "done":
    say("DONE: 4 of 4 leaders beaten -- for more: raise STOP AFTER, or flip the switch off and on")
    sys.exit(87)
if m == "stop":
    say("STOP: lost 2 battles in a row (the last one against Sierra) -- ask Claude")
    say("detached")
    sys.exit(86)
if m == "crash":
    say("FAIL: the runner's own code failed (RuntimeError: a fake crash)")
    sys.exit(1)
if m == "gym":
    say("COMMAND stop (Gym Battle is on: two battle helpers never run in one game)")
    sys.exit(0)
say("attached pid 1")
while not os.path.exists(os.path.join(td, "die")):
    try:
        on = open(flag).read().strip() == "1"
    except OSError:
        on = False
    if not on:
        say("COMMAND stop (the switch went off)")
        sys.exit(0)
    if mode() != "silent":
        with open(status, "w") as f:
            f.write(time.strftime("%H:%M:%S ") + "battling Fire-type Female Grunt | 3 won\n")
    time.sleep(0.1)
'''


class Phone:
    """A temp folder that stands in for the phone: ~/pogo with a fake rocket_run.py, the switch, the status file, 'the game'."""
    def __init__(self, td, bash, deployed=True):
        ux = lambda p: p.replace("\\", "/")
        self.td, self.bash, self.procs = td, bash, []
        self.pogo, self.tmp = os.path.join(td, "pogo"), os.path.join(td, "tmp")
        self.flag, self.status_f, self.gymflag = os.path.join(self.tmp, "pogo_rocket.on"), os.path.join(self.tmp, "pogo_rocket_status.txt"), os.path.join(self.tmp, "pogo_gym.on")
        self.state = os.path.join(self.pogo, "tools", "rocket_state")
        os.makedirs(os.path.join(self.pogo, "tools"))
        os.makedirs(os.path.join(self.pogo, "pogo_extract"))
        os.makedirs(self.tmp)
        if deployed:
            with open(os.path.join(self.pogo, "tools", "rocket_run.py"), "w", encoding="utf-8") as f:
                f.write(FAKE)
            shutil.copy(os.path.join(AC, "catcher_ctl.sh"), os.path.join(self.pogo, "catcher_ctl.sh"))
            for n in ("run_rocket.sh", "pogo_il2cpp.py", "tools/rocket_counters.py", "tools/rocket_lineups.json", "tools/live_graph_js.py",
                      "tools/dump_game_limits.py", "tools/cutoff_hunt.py", "tools/on_phone.py", "pogo_extract/gamemaster_pokeminers.json",
                      "pogo_extract/form_enum.json"):                 # (only their presence is looked at, by --preflight)
                open(os.path.join(self.pogo, n), "w").close()
        self.mode("run")
        self.switch("0")
        self.gym("0")
        open(self.status_f, "w").close()                     # (on the phone root made it; Termux only writes into it)
        self.env = os.path.join(td, "env.sh")
        with open(self.env, "w", encoding="utf-8", newline="\n") as f:
            f.write('export PATH="$ROCKET_TEST_PATH"\nexport ROCKET_FAKE_DIR="%s"\nP="%s"; T="%s"; FLAG="%s"; STATUS="%s"; GYMFLAG="%s"; PY="%s"\n'
                    'POLL=0.2; EVERY=2; GAP=0; GAME_EVERY=0; LOCK_WAIT=2; SILENT=3\n'
                    'game_up() { [ -e "%s/game_up" ]; }\nmkstatus() { return 1; }\nroot_id() { echo 0; }\n'
                    'rewards_alive() { [ -e "%s/rewards" ]; }\ngym_busy() { [ -e "%s/gym_busy" ]; }\n'
                    % (ux(td), ux(self.pogo), ux(self.tmp), ux(self.flag), ux(self.status_f), ux(self.gymflag), ux(sys.executable), ux(td), ux(td), ux(td)))
            # Only THIS fake phone's runners. The real `ps` also lists whatever else on the machine has the runner's file name
            # in its command line: a shell that ran this test with that name beside it made every wait below fail (12-04).
            f.write("""runners() { ps -ef 2>/dev/null | grep '[r]ocket_run[.]py' | grep -F -- "$FLAG" | awk '{print $2}'; }""" + chr(10))

    def mode(self, m):
        with open(os.path.join(self.td, "mode.new"), "w") as f:
            f.write(m)
        os.replace(os.path.join(self.td, "mode.new"), os.path.join(self.td, "mode"))

    def switch(self, v):
        with open(self.flag, "w", newline="\n") as f:
            f.write(v + "\n")

    def gym(self, v):
        with open(self.gymflag, "w", newline="\n") as f:
            f.write(v + "\n")

    def mark(self, name, up):
        p = os.path.join(self.td, name)                      # game_up / rewards / gym_busy
        if up:
            open(p, "w").close()
        elif os.path.exists(p):
            os.remove(p)

    def run(self, *args):
        script = os.path.join(AC, "run_rocket.sh").replace("\\", "/")
        return [self.bash, "-c", 'export ROCKET_TEST_PATH="$PATH"; exec bash "$0" "$@"', script] + list(args)

    def preflight(self):
        r = subprocess.run(self.run("--preflight"), capture_output=True, text=True, timeout=120,
                           env=dict(os.environ, ROCKET_TEST_ENV=self.env.replace("\\", "/")), stdin=subprocess.DEVNULL)
        return r.returncode, r.stdout.replace("\r\n", "\n")

    def supervisor(self):
        out = open(os.path.join(self.td, "supervisor_%d.out" % len(self.procs)), "wb")
        p = subprocess.Popen(self.run(), env=dict(os.environ, ROCKET_TEST_ENV=self.env.replace("\\", "/")), stdin=subprocess.DEVNULL,
                             stdout=out, stderr=subprocess.STDOUT)
        out.close()
        self.procs.append(p)
        return p

    def status(self):
        try:
            return read(self.status_f).rstrip("\r\n")
        except OSError:
            return ""

    def text(self):
        return self.status()[9:]

    def started(self):
        try:
            return [json.loads(x) for x in read(os.path.join(self.td, "started.log")).splitlines() if x.strip()]
        except OSError:
            return []

    def log(self):
        try:
            return read(os.path.join(self.state, "run_rocket.log"))
        except OSError:
            return ""

    def wait(self, cond, what, timeout=60.0):
        end = time.time() + timeout
        while time.time() < end:
            if cond():
                return True
            time.sleep(0.05)
        out = ""
        for i in range(len(self.procs)):
            try:
                out += read(os.path.join(self.td, "supervisor_%d.out" % i))
            except OSError:
                pass
        return check(False, "%s -- not within %.0f s (status %r; runners started %d; supervisor log: %s; it printed: %s)"
                     % (what, timeout, self.status(), len(self.started()), self.log()[-700:].replace("\n", " | "), out[-300:].replace("\n", " | ")))

    def close(self):
        open(os.path.join(self.td, "die"), "w").close()      # the fakes leave by themselves (the supervisor is never asked to kill one)
        self.switch("0")
        end = time.time() + 8
        while time.time() < end and any(p.poll() is None for p in self.procs):
            time.sleep(0.1)
        for p in self.procs:
            if p.poll() is None:
                p.terminate()                                # (a test's own bash, stuck: never a runner)
        time.sleep(0.3)


@contextlib.contextmanager
def phone_dir(bash, **k):
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        ph = Phone(td, bash, **k)
        try:
            yield ph
        finally:
            ph.close()


def supervisor_checks():
    bash = shutil.which("bash")
    if not bash:
        print("  (no bash on this machine: run_rocket.sh was not run)")
        return
    # off at start: one "off" line and out
    with phone_dir(bash) as ph:
        p = ph.supervisor()
        ph.wait(lambda: p.poll() is not None, "switch off at start: the supervisor leaves")
        check(ph.text() == "off" and ph.started() == [], "switch off at start: 'off', no runner (%r)" % ph.status())
    # not deployed
    with phone_dir(bash, deployed=False) as ph:
        ph.switch("1")
        p = ph.supervisor()
        ph.wait(lambda: ph.text().startswith("STOPPED: tools/rocket_run.py is not on the phone"), "a deploy that is not finished is said plainly")
        ph.switch("0")
        ph.wait(lambda: p.poll() is not None and ph.text() == "off", "... and off ends it")
    # the switch's whole life
    with phone_dir(bash) as ph:
        ph.switch("1")
        p = ph.supervisor()
        ph.wait(lambda: ph.text() == "the game is closed -- the runner attaches when you open it", "the game closed: it waits and says so")
        check(ph.started() == [], "no runner while the game is closed")
        ph.gym("1")
        ph.mark("game_up", True)
        ph.wait(lambda: ph.text() == "waiting: Gym Battle is on -- switch it off first", "Gym Battle on: no Rocket runner, and it says why")
        time.sleep(1.0)
        check(ph.started() == [], "... none started while Gym Battle is on")
        ph.mark("gym_busy", True)                            # (each next obstacle is up before the last one goes: never a gap)
        ph.gym("0")
        ph.wait(lambda: ph.text() == "waiting: Gym Battle is still letting go of the game", "a gym process still alive: it waits")
        ph.mark("rewards", True)
        ph.mark("gym_busy", False)
        ph.wait(lambda: ph.text() == "waiting: Catch Rewards is running", "Catch Rewards running: it waits")
        check(ph.started() == [], "... no runner beside Catch Rewards")
        ph.mark("rewards", False)
        if not ph.wait(lambda: len(ph.started()) == 1, "the game up, nothing in the way: ONE runner is started"):
            return
        st = ph.started()[0]
        ux = lambda x: x.replace("\\", "/")
        check(st["argv"] == ["--switch", ux(ph.flag), "--status", ux(ph.status_f)], "the runner's exact arguments: %r" % st["argv"])
        check(ux(st["cwd"]).lower().endswith("/pogo"), "it runs from ~/pogo (%s)" % st["cwd"])
        ph.wait(lambda: ph.text() == "battling Fire-type Female Grunt | 3 won", "the app's line is the runner's own")
        p2 = ph.supervisor()
        ph.wait(lambda: p2.poll() is not None, "a second copy finds the lock and leaves")
        time.sleep(1.0)
        check(len(ph.started()) == 1 and p.poll() is None, "... and the first one goes on with its one runner")
        ph.mode("silent")
        ph.wait(lambda: ph.text().startswith("the Rocket runner is not answering"), "a runner that writes no line any more is said to be not answering")
        ph.mode("run")
        ph.wait(lambda: ph.text() == "battling Fire-type Female Grunt | 3 won", "... and its line is back when it writes again")
        ph.switch("0")
        ph.wait(lambda: p.poll() is not None, "switch off: the runner leaves by itself, then the supervisor")
        check(ph.text() == "off" and p.poll() == 0, "... the last line is 'off' (%r, exit %s)" % (ph.status(), p.poll()))
        lg = ph.log()
        check("switch OFF" in lg and "exit code 0" in lg and "kill" not in lg.lower(), "the log tells it; nothing was killed (%s)" % " | ".join(lg[-300:].splitlines()))
    # DONE: the count is reached -> it stays, no restart storm; the count written again -> the runner is asked afresh
    with phone_dir(bash) as ph:
        ph.mode("done")
        ph.mark("game_up", True)
        ph.switch("1")
        p = ph.supervisor()
        ph.wait(lambda: ph.text().startswith("DONE: 4 of 4 leaders beaten"), "exit code 87: DONE on the app's line")
        time.sleep(1.5)
        check(len(ph.started()) == 1, "DONE: the runner is not started again and again (%d starts)" % len(ph.started()))
        time.sleep(1.1)                                      # (the files' time has whole seconds)
        with open(os.path.join(ph.tmp, "pogo_rocket_stop.on"), "w") as f:
            f.write("10\n")
        ph.wait(lambda: len(ph.started()) == 2, "STOP AFTER written again: the runner is asked afresh")
        ph.wait(lambda: ph.text().startswith("DONE:"), "... and DONE again while the count is still reached")
        ph.switch("0")
        ph.wait(lambda: p.poll() is not None and ph.text() == "off", "off ends a DONE")
    # STOPPED by the runner's own rule: it stays until the switch is set again
    with phone_dir(bash) as ph:
        ph.mode("stop")
        ph.mark("game_up", True)
        ph.switch("1")
        p = ph.supervisor()
        ph.wait(lambda: ph.text() == "STOPPED: lost 2 battles in a row (the last one against Sierra) -- ask Claude", "exit code 86: STOPPED with the runner's own reason")
        time.sleep(1.5)
        check(len(ph.started()) == 1, "STOPPED: no second start (%d)" % len(ph.started()))
        ph.mode("run")
        time.sleep(1.1)
        ph.switch("1")                                       # set again (off and on in the app): a new try
        ph.wait(lambda: len(ph.started()) == 2 and ph.text() == "battling Fire-type Female Grunt | 3 won", "the switch set again: a new try")
        ph.switch("0")
        ph.wait(lambda: p.poll() is not None, "off")
    # three quick failures in a row = STOPPED; a runner that left for Gym Battle is no failure
    with phone_dir(bash) as ph:
        ph.mode("crash")
        ph.mark("game_up", True)
        ph.switch("1")
        p = ph.supervisor()
        ph.wait(lambda: ph.text().startswith("STOPPED: the Rocket runner quit 3 times in a row (the runner's own code failed"), "three quick failures: STOPPED, with the reason")
        time.sleep(1.2)
        check(len(ph.started()) == 3, "... exactly three starts (%d)" % len(ph.started()))
        ph.switch("0")
        ph.wait(lambda: p.poll() is not None, "off")
    with phone_dir(bash) as ph:
        ph.mode("gym")
        ph.mark("game_up", True)
        ph.switch("1")
        p = ph.supervisor()
        ph.wait(lambda: len(ph.started()) >= 4, "a runner that leaves with exit code 0 is simply started again", 120.0)
        check("STOPPED" not in ph.text(), "... exit code 0 is never a failure (%r)" % ph.text())
        ph.switch("0")
        ph.wait(lambda: p.poll() is not None, "off")
    # --preflight
    with phone_dir(bash) as ph:
        rc, out = ph.preflight()
        check(rc == 1 and "FAIL  game: not running" in out and "SKIP  the attach checks" in out and ph.started() == [], "--preflight with the game closed: FAIL, nothing attached")
        ph.mark("game_up", True)
        rc, out = ph.preflight()
        check(rc == 0 and out.rstrip().endswith("PREFLIGHT PASS") and "PASS  where this runs: a fake" in out, "--preflight with the game up: the runner's own lines, PASS (%s)" % out[-300:])
        check(len(ph.started()) == 1 and ph.started()[0]["argv"] == ["--preflight"], "... the runner was asked to look only")
        check(ph.status() == "" and read(ph.flag).strip() == "0", "--preflight wrote neither the status line nor the switch")
        check(os.path.exists(os.path.join(ph.state, "preflight.log")), "... and kept its lines in rocket_state/preflight.log")
        ph.mark("rewards", True)
        rc, out = ph.preflight()
        check(rc == 1 and "Catch Rewards is running" in out and len(ph.started()) == 1, "--preflight beside Catch Rewards: refused")


def main():
    for name, fn in (("rocket_run.py, read (no screen taps, one hook, flag-only exports)", read_checks),
                     ("rocket_run.py's rules (options, the switch, a run's counters, the count, the app's line)", rule_checks),
                     ("run_rocket.sh, read (environment, command line, never a kill / the game / the joystick / the switch)", script_checks),
                     ("run_rocket.sh, run against a fake runner (the switch's whole life)", supervisor_checks)):
        n = len(FAILS)
        fn()
        print(("ok: " if len(FAILS) == n else "FAILED: ") + name)
    if FAILS:
        print("%d ROCKET PHONE CHECK(S) FAILED" % len(FAILS))
        return 1
    print("ALL ROCKET PHONE CHECKS PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
