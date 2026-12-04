"""PoGo auto-catcher + auto-spinner, rebuilt 2026-09-24 (the old 1,776-line file is catch_loop_fast.py.bak.v1).

Runs on the phone (Termux) via catch_phone.py -> run_catch.sh -> catcher_ctl.sh, attached to PoGo's loopback
Frida gadget. Toggles are the flag files the AutoCatcher app writes; they are polled live.

Why it is built this way (each rule is a crash we had):
  1. Every managed call into the game runs on UnityMain, inside the CameraFollowingGround.LateUpdate pump. A few lines
     of C (CModule) gate that hook: it fires every frame, but only enters JS every 6th frame (~9x/s) -- Frida's JS lock
     is shared by every script in the gadget, so a per-frame JS hook stalled the game whenever a cull held the lock.
     The object lookup (Unity's liveness walk) also runs in C, world stopped, no JS inside -- see C_SRC.
  2. NativeFunctions use exceptions:'propagate'. Frida's default ('steal') swallowed faults ART raises on purpose
     (CMC GC compaction pages, implicit suspend checks) -- the old log shows "access violation accessing
     0x22e7000", an ART heap page -- and the next MarkCompact stack walk SIGSEGV'd (7 tombstones).
  3. No raw game pointer outlives the tick that read it: Pokemon are tracked by encounter id, and every action
     uses the pointer from a walk of the live list made in that same tick.
"""
import atexit
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections import deque

sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, os.pardir, os.pardir, os.pardir))
sys.path.insert(0, ROOT)
import pogo_il2cpp as pg  # noqa: E402  (get_session only; catch_phone.py points it at the local gadget)

AN = os.path.join(ROOT, "system", "analysis", "pokemod")
LOG = os.path.join(AN, "catch_loop.log")
LEDGER = os.path.join(AN, "spawn_ledger.jsonl")   # one line per spawn (k=spawn) and per avatar fix (k=pos): tools/yield_report.py
STATE_FILE = "/data/local/tmp/pogo_state.txt"      # read by the AutoCatcher app
# The app's counters (caught, fled, spins, XP, items, stardust) are SESSION totals since 2026-11-18. They were the numbers
# of one attach, so every update of the catcher and every game restart put them back to 0 (Benny 11-18, after two
# updates in ten minutes: "how to restart/reset the stardust counter etc"). Now they run until HE resets them.
SESSION_FILE = os.path.join(AN, "session_counters.json")   # the totals, kept across re-attaches and restarts of this program
COUNTERS_REQ = "/data/local/tmp/pogo_counters.req"         # Reset counters in the app: catcher_ctl.sh counters-reset writes the tap's time
TOT_KEYS = ("caught", "fled", "spins", "xp", "items", "dust")   # the order of drain()'s tot; the game's frame count follows them
TOT_GAP_S = 15    # two looks at the game further apart than this: the time between them is not counted as catching time
TOT_SAVE_S = 10   # the totals go to their file at most this often (at once on a reset and on a new attach, and when the program ends)
FLAGS = {k: f"/data/local/tmp/pogo_{k}.on" for k in ("catch", "spin", "tap", "perfect", "apples", "berries")}
# berries: what pogo_berries.on holds says what is fed in encounters (berry_mode): "1" = Pinap and Razz as configured,
# "pinap" = Pinap only, "razz" = Razz only, anything else or no file = none. Benny 2026-11-16 22:14: "i also want you to
# stop auto feeding berries for now" -- off since; 11-18: "start catching with only pinap berries fed" -> "pinap". No
# switch in the app: adb su -c 'echo pinap > /data/local/tmp/pogo_berries.on' (read every second, no restart).
# BALL-SAVER plan (AutoCatcher/tools/ballsave_go.py builds + pushes it; delete it = catch everything again): see ballsave_skip()
BALLSAVE_FILE = "/data/local/tmp/pogo_ballsave.json"
# STARDUST ONLY (Benny 2026-11-18: "i also want a catch mode that only catches high stardust pokemon (+ shinies) that can be
# toggled on"; "make sure you're inclusive of EVERY higher than avg stardust pokemon for that mode"; "yes include weather
# boosted too"). pogo_dust.on holds a whole number: 0 / no file / anything else = off; 1 = catch only what pays more than a
# normal catch; N = of those, only what pays N or more (the app offers 500 / 700 / 1000). What a catch pays = its species'
# stardust (catch_dust.json next to this file), x1.25 when the spawn is weather-boosted. Every shiny, every Mighty and the
# priority species are caught whatever it says; the "legendary" list below stays his, as always. catch_dust_table.py keeps
# the table current by itself (re-read here when it changes); the app's picker reads the counts from
# pogo_dust_levels.txt, written at every table load. See dust_skip().
DUST_FILE = "/data/local/tmp/pogo_dust.on"
DUST_TABLE = os.path.join(HERE, "catch_dust.json")
DUST_LEVELS = "/data/local/tmp/pogo_dust_levels.txt"
# THE TABLE KEEPS ITSELF CURRENT (Benny 11-18: "make sure that table is always updated"): dust_update() starts
# catch_dust_table.py --auto as a child process at an attach and every 6 hours; its record and its one-line answer:
DUST_STATE = os.path.splitext(DUST_TABLE)[0] + ".state.json"
DUST_OUT = os.path.join(AN, "dust_update.out")
DUST_EVERY_S, DUST_ATTACH_S = 6 * 3600, 15 * 60   # every 6 h; at an attach when the last check is 15 min old or more
WX_PROOF = os.path.join(AN, "dust_wx_proof.json")   # the weather-boost read's track record, per game version (wx_seen)
COLD_AGE_S = 12      # attach once PoGo is this old; install() then retries every 3 s until the map has loaded.
                     # (30 s was for the old catcher's heavy RPC-thread setup; this one does metadata + one lookup.)
# PAUSE HANDSHAKE: another tool that needs the game to itself (a cull, the reward catcher) writes an epoch-seconds
# deadline here; we detach within ~1 s and stay off until it writes 0 or the deadline passes (dead-man switch).
# Root-created, mode 666 -- Termux cannot create files in /data/local/tmp. Two Frida clients at once killed PoGo.
PAUSE_FILE = "/data/local/tmp/pogo_pause"
# Apple-revealed Pokemon ids (hidden on the map until caught). Kept 30 min in a file: a restart used to forget them and
# they sat on the map uncaught ("Wild 44/0 hidden=41", 2026-09-29 20:11).
REVEALED_FILE = os.path.join(AN, "apple_revealed.json")
# CRASH-LOOP BREAKER: PoGo dying within QUICK_S of our attach, twice in a row, means attaching is what kills it.
# Stop attaching for HOLD_S instead of repeating it (21:06 / 21:07 on 2026-09-24). Toggling catching off/on restarts
# this process and clears the hold.
QUICK_S, HOLD_S = 20, 1800
# ONLY WHILE THE GAME IS ON SCREEN (docs/requests/2026-11-15-catcher-attach-loop-crashes.md, ask 6). The game died at 02:52
# and 10:54 on 2026-11-19 with the gadget's own abort (gdbus, libsoup "could not get remote address: Transport endpoint is not
# connected") while it sat behind other apps, frozen by Android: our calls hung there, the supervisor took the silence for a
# hang, killed us and started another catcher, whose connect waited unanswered -- the gadget aborts when it accepts a
# connection whose client has gone. The cull attaches only on screen since #158. So a watcher thread looks every LOOK_S
# seconds (one su call: the gadget's LISTEN entry, the game's pid, its game code, what is on screen); OFF_LOOKS looks in a
# row with the game not on screen detach us while the game still answers, and we attach again only once it is back.
GAME_PKG = "com.nianticlabs.pokemongo"
LOOK_S, OFF_LOOKS = 3, 2
REATTACH_GAP_S = 8   # from our detach to our next attach: a quick re-attach is a crash roll for the gadget (2026-10-23)
ATTACH_TRIES = 3     # failed attaches to one game process before we stop connecting to it until the game starts again (ask 3)

CFG = {
    "openMs": 300,          # min ms between encounter opens (200/min). 667 was the old cap, set when faster opens
                            # seemed to crash PoGo -- that was the stolen-ART-fault bug, fixed by exceptions:'propagate'
    "maxOpen": 12,          # encounters awaiting a server answer at once
    "thresh": 0.28,         # first ball in ballOrder whose BASE catch prob >= this (throws are Excellent+curve, ~3.4x)
    "ballOrder": [2, 1, 3], # Great, then Poke, then Ultra (Benny 2026-10-25). Was cheapest first: 1, 2, 3. A hard catch
                            # (Great under thresh) still gets the Ultra; Poke Balls go out when Great Balls hit their floor.
    "floors": {"1": 5, "2": 5, "3": 5},   # keep a few Poke/Great/Ultra
    "pinap": True, "pinapFloor": 0,       # ON (Benny 2026-11-08: "pinap on and only when it has it"): every throw that gets
                                          # no Razz, while the bag has one (floor 0). Off 09-30 -> 11-08 ("pause autocatcher use
                                          # for it now": Pokemod's Pinap Master fed them too, stock 0-6; on 11-08 nothing else did)
    "razz": True, "razzFloor": 5, "razzThresh": 0.45,   # Razz (701) only when the throw is hard
    # MIGHTY POKEMON (Benny 2026-11-15, Wild Area: "you need to catch all pokemon ... youre not catching the mighty pokemon";
    # on Safari Balls: "dont waste em"). A Mighty breaks out of almost every ball and runs after 1-2 throws (11-15 14:39-14:50,
    # 26 of them: Ultra Ball 12 of 17 caught, Poke Ball 1 of 9 once the Ultra Balls were down to the reserve). So a Mighty gets
    # the best odds the bag holds: the GO Safari Ball (item 7, event-only, gone when the event ends) when the server lists it
    # for that encounter, then Ultra, Great, Poke -- and the ball / Razz reserve ("floors") does not hold for it. Nothing else
    # is ever thrown a Safari Ball. Mighty = the game's own flag in the encounter reply (PokemonDisplayProto.IsStrongPokemon),
    # or a Poke Ball's odds under mightyP (the server sends 0.005 for a Mighty; an ordinary spawn's lowest is ~0.02).
    "mightyP": 0.02,
    # THE MIGHTY RESERVE: on 11-15 the Ultra Balls went 274 -> 5 on ordinary spawns (45 Ultra throws in 16 min against 17 at
    # Mighty), so the Mighty got Poke Balls. While Mighty Pokemon are around (one seen in the last mightyMin minutes), ordinary
    # spawns leave the last mightyKeep Great Balls, Ultra Balls and Razz Berries for them (an ordinary spawn rarely runs:
    # Poke-Ball odds 0.10-0.28 were caught 19 of 19). Priority species (Galarian birds, Gimmighoul) keep their best-ball rule.
    # No Mighty for mightyMin minutes = the event is over = the old ball order, by itself.
    "mightyKeep": 30, "mightyMin": 30,
    # 706 Golden Razz / 708 Silver Pinap: never touched (standing instruction) -- not even in the item list.
    # SKIP LIST (walk() runs finish(enc, 'legendary') BEFORE priority and before any catch): every species the client game master
    # classes LEGENDARY / MYTHIC / ULTRA_BEAST; a missing one is auto-thrown at, up to 12 balls. 2026-09-30 (Benny: "fix it"): added
    # the six Paradox legendaries the list had missed -- 1009 Walking Wake, 1010 Iron Leaves, 1020 Gouging Fire, 1021 Raging Bolt,
    # 1022 Iron Boulder, 1023 Iron Crown. 144 / 145 / 146 stay OUT on purpose: the Galarian birds are in "priority" (opened first,
    # best ball) and this skip runs before it. pogo_extract/audit_gamemaster.py parses this list from the source text on every
    # cull gate and BLOCKS when the game master classes a dex that is missing here (its allowlist: 144 / 145 / 146). Ships at the next deploy.
    "legendary": [150, 151, 243, 244, 245, 249, 250, 251, 377, 378, 379, 380, 381, 382, 383, 384, 385, 386,
                  480, 481, 482, 483, 484, 485, 486, 487, 488, 489, 490, 491, 492, 493, 494, 638, 639, 640,
                  641, 642, 643, 644, 645, 646, 647, 648, 649, 716, 717, 718, 719, 720, 721, 772, 773, 785,
                  786, 787, 788, 789, 790, 791, 792, 793, 794, 795, 796, 797, 798, 799, 800, 801, 802, 803,
                  804, 805, 806, 807, 808, 809, 888, 889, 890, 891, 892, 893, 894, 895, 896, 897, 898, 905,
                  1001, 1002, 1003, 1004, 1007, 1008, 1009, 1010, 1014, 1015, 1016, 1017, 1020, 1021, 1022, 1023,
                  1024, 1025],   # you catch these
    "priority": [999, 1000, 144, 145, 146],   # Gimmighoul/Gholdengo, Galarian birds: open first, best ball
    # Harvest Festival 2026 apple encounters (Applin, flower-crown Cottonee, Skiddo, Lechonk, Smoliv): a HIDDEN Pokemon of
    # these species near you is an apple reveal waiting to be caught. Event ends 2026-10-05 20:00.
    "appleSpecies": [840, 546, 672, 915, 928],
    # YIELD A/B (Benny 2026-11-07): ONE setting alternates by the clock in 5-minute blocks -- even block = abArms[0], odd =
    # abArms[1]; every spawn record carries the settings it was handled under (tools/yield_report.py). abBlockS 0 = no A/B.
    # Done 02:45-03:00: "order" fifo vs despawn-first = 91.2% vs 91.1% yield -- the server gives a wild spawn's real despawn
    # time only in its last ~60 s (3 of 242 had one), so there is nothing to sort by. fifo kept.
    # Done 03:01-03:20: "openMs" 300 vs 150 = 84.9% vs 88.9% yield (the gap is flees, which open spacing cannot cause);
    # the real spacing only went 553 -> 460 ms (the pump enters JS every 6th frame: one open per tick), queue wait p90
    # 2.4 -> 1.7 s, server replies unchanged, 0 refused, no spawn lost waiting in either arm. Not proven: 300 kept.
    # Done 03:20-03:36: "nearWait" 0 vs 3000 = 89.0% vs 86.6% yield (429 / 216 spawns); spawns first seen beyond 55 m
    # fled 7.9% vs 16.9%; 23 held throws, 4 fled. No help: off (0) kept.
    # Done 11-07 03:36 -> 11-08 22:20: "readyMs" 150 vs 1000 = 93.2% vs 92.7% yield (1,025 / 914 spawns; the 16:45 start-up
    # block left out), fled 5.1% vs 6.7%. Waiting longer before the first throw gains nothing: 150 kept, A/B off (abKey "").
    # So a Pinap's 0.8 s wait (BERRY_MS) costs about no catches.
    "abBlockS": 300, "abKey": "", "abArms": [150, 1000], "order": "fifo",
    "nearWait": 0, "nearM": 55,   # NEAR-WAIT (JS closingIn): hold a first throw while still > nearM m away and closing in, <= nearWait ms
    "readyMs": 150,               # encounter reply -> first throw (was the JS constant READY_MS)
    # ONE THROW AT A TIME (Benny 2026-12-04, on a Catch + Spin grind: "watch everything, learning more about everything, and
    # make improvements"). Four weeks of the ledger, 56,175 first throws (Snorlax left out: the one species that really
    # breaks out): a throw sent ALONE fled 4.4% (52,356); the SECOND of two sent in the same tick fled 58.7% (1,980) and the
    # first of such a pair 14.8% (1,839) -- on every one of 22 days, for wild and lure spawns, for easy targets, 10+ minutes
    # away from any jump. By the gap to the throw before: 0-60 ms 65.9%, 60-150 ms 34.2%, 150-300 ms 11.6%, 300-600 ms 4%,
    # 2 s+ 2.1%. The logged odds do not move it (6.3-7.1% fled in every band): these are the server's rejects
    # (pogo_extract/system/analysis/catch_flee_reference.md), not break-outs. The same-tick groups alone cost 1,266 of the
    # 3,737 flees (34%). The loop threw at EVERY ready encounter in one pass. Now a throw goes out only when the throw
    # before it is this many ms old AND has its answer (or is THROW_AIR_MS old). 0 = the old behaviour. Every spawn record
    # carries it (tg), so tools/flee_report.py holds the before against the after. It costs no catches: 200 throws a minute
    # still fit, the best minute ever was 66.
    "throwGapMs": 300,
}

JS = r"""
var PS = Process.pointerSize, PROP = {exceptions: 'propagate'};   /* NULL is Frida's own global (ptr 0) */
/* C, compiled in-process by Frida (TinyCC). NO static variables: in this gadget they land on a read-only page (writing
   one SIGSEGV'd PoGo, 23:02) -- all state lives in JS-allocated buffers passed in as `gate` / `hits`. */
var C_SRC = [
  '#include <gum/guminterceptor.h>',
  'typedef struct { void **out; int max; int n; } Hits;',
  'extern long gate[];                 /* [0] frames  [1] enter JS every N frames  [2] last `this`  [3] every frame (tap) */',
  'extern void js_tick(void);',
  'extern void *il2cpp_unity_liveness_allocate_struct(void *filter, int max, void *cb, void *ud, void *re);',
  'extern void il2cpp_unity_liveness_calculation_from_statics(void *st);',
  'extern void il2cpp_unity_liveness_finalize(void *st);',
  'extern void il2cpp_unity_liveness_free_struct(void *st);',
  'extern void il2cpp_stop_gc_world(void);',
  'extern void il2cpp_start_gc_world(void);',
  'extern void *il2cpp_alloc(unsigned long n);',
  'extern void il2cpp_free(void *p);',
  'void onEnter(GumInvocationContext *ic) {',
  '  long f = ++gate[0];',
  '  gate[2] = (long) gum_invocation_context_get_nth_argument(ic, 0);',
  '  if (gate[3] || f % gate[1] == 0) js_tick();',
  '}',
  'static void on_objs(void **objs, int count, void *ud) { Hits *h = (Hits *)ud; int i; for (i = 0; i < count && h->n < h->max; i++) h->out[h->n++] = objs[i]; }',
  'static void *on_re(void *p, unsigned long size, void *ud) { if (p != 0 && size == 0) { il2cpp_free(p); return 0; } return il2cpp_alloc(size); }',
  '/* Unity marks visited objects via the low bit of obj->klass, so the world MUST be stopped -- and nothing in here',
  '   may need Frida\'s JS lock, which a suspended thread can hold. Hence C. */',
  'int find_instances(void *klass, void *hits) {',
  '  void *st; ((Hits *)hits)->n = 0;',
  '  il2cpp_stop_gc_world();',
  '  st = il2cpp_unity_liveness_allocate_struct(klass, 0, (void *)on_objs, hits, (void *)on_re);',
  '  if (st != 0) { il2cpp_unity_liveness_calculation_from_statics(st); il2cpp_unity_liveness_finalize(st); }',
  '  il2cpp_start_gc_world();',
  '  if (st != 0) il2cpp_unity_liveness_free_struct(st);',
  '  return ((Hits *)hits)->n;',
  '}'].join('\n');
var CM = null, GATE = null, TICK = null, FIND = null;
function cInit() {
  var ex = {}, syms = {};
  Process.findModuleByName('libil2cpp.so').enumerateExports().forEach(function (x) { ex[x.name] = x.address; });
  ['il2cpp_unity_liveness_allocate_struct', 'il2cpp_unity_liveness_calculation_from_statics', 'il2cpp_unity_liveness_finalize',
   'il2cpp_unity_liveness_free_struct', 'il2cpp_stop_gc_world', 'il2cpp_start_gc_world', 'il2cpp_alloc', 'il2cpp_free'].forEach(function (n) {
    if (!ex[n]) throw new Error('missing ' + n); syms[n] = ex[n]; });
  GATE = Memory.alloc(32); GATE.add(8).writeS64(6);
  TICK = new NativeCallback(function () { try { pump(GATE.add(16).readPointer()); } catch (e) { ST.errs++; } }, 'void', []);
  syms.gate = GATE; syms.js_tick = TICK;
  CM = new CModule(C_SRC, syms);
  FIND = new NativeFunction(CM.find_instances, 'int', ['pointer', 'pointer'], PROP);
}
var IL = null;
function il() {
  if (IL) return IL;
  var mod = Process.findModuleByName('libil2cpp.so'); if (!mod) return null;
  var ex = {}; mod.enumerateExports().forEach(function (x) { if (x.name.indexOf('il2cpp_') === 0) ex[x.name] = x.address; });
  function f(n, r, a) { return ex[n] ? new NativeFunction(ex[n], r, a, PROP) : null; }
  IL = {
    domain: f('il2cpp_domain_get', 'pointer', []), asms: f('il2cpp_domain_get_assemblies', 'pointer', ['pointer', 'pointer']),
    asmImage: f('il2cpp_assembly_get_image', 'pointer', ['pointer']), imageName: f('il2cpp_image_get_name', 'pointer', ['pointer']),
    classCount: f('il2cpp_image_get_class_count', 'uint32', ['pointer']), classAt: f('il2cpp_image_get_class', 'pointer', ['pointer', 'uint32']),
    className: f('il2cpp_class_get_name', 'pointer', ['pointer']), objClass: f('il2cpp_object_get_class', 'pointer', ['pointer']),
    methodByName: f('il2cpp_class_get_method_from_name', 'pointer', ['pointer', 'pointer', 'int']),
    methods: f('il2cpp_class_get_methods', 'pointer', ['pointer', 'pointer']), methodName: f('il2cpp_method_get_name', 'pointer', ['pointer']),
    paramCount: f('il2cpp_method_get_param_count', 'uint32', ['pointer']), retType: f('il2cpp_method_get_return_type', 'pointer', ['pointer']),
    typeName: f('il2cpp_type_get_name', 'pointer', ['pointer']),
    fields: f('il2cpp_class_get_fields', 'pointer', ['pointer', 'pointer']), fieldName: f('il2cpp_field_get_name', 'pointer', ['pointer']),
    fieldOffset: f('il2cpp_field_get_offset', 'uint32', ['pointer']), isValueType: f('il2cpp_class_is_valuetype', 'int', ['pointer']),
    invoke: f('il2cpp_runtime_invoke', 'pointer', ['pointer', 'pointer', 'pointer', 'pointer']),
    newObject: f('il2cpp_object_new', 'pointer', ['pointer']),
    classFromName: f('il2cpp_class_from_name', 'pointer', ['pointer', 'pointer', 'pointer']), fieldType: f('il2cpp_field_get_type', 'pointer', ['pointer']),
    fieldFlags: f('il2cpp_field_get_flags', 'int', ['pointer']), param: f('il2cpp_method_get_param', 'pointer', ['pointer', 'uint32']),
    fieldFromName: f('il2cpp_class_get_field_from_name', 'pointer', ['pointer', 'pointer']), staticGet: f('il2cpp_field_static_get_value', 'void', ['pointer', 'pointer']),
    parent: f('il2cpp_class_get_parent', 'pointer', ['pointer']),
    classFromType: f('il2cpp_class_from_type', 'pointer', ['pointer'])
  };
  return IL;
}
function cstr(p) { try { return (!p || p.isNull()) ? '' : p.readCString(); } catch (e) { return ''; } }
function images() {
  var h = il(); if (!h) throw new Error('libil2cpp.so not loaded in the attached process (pid ' + Process.id + ')');
  var sp = Memory.alloc(4), a = h.asms(h.domain(), sp), n = sp.readS32(), out = {};
  for (var i = 0; i < n; i++) { var im = h.asmImage(a.add(i * PS).readPointer()); out[cstr(h.imageName(im))] = im; }
  return out;
}
/* one pass per image for every wanted name (metadata reads only -- safe from the RPC thread) */
function findClasses(imageNames, names, out) {
  var h = il(), imgs = images(), want = {}, left = 0;
  names.forEach(function (n) { if (!out[n]) { want[n] = 1; left++; } });
  (imageNames || Object.keys(imgs)).forEach(function (iname) {
    var im = imgs[iname]; if (!im || !left) return;
    var c = h.classCount(im);
    for (var j = 0; j < c && left; j++) {
      var k = h.classAt(im, j); if (k.isNull()) continue;
      var nm = cstr(h.className(k)); if (want[nm] && !out[nm]) { out[nm] = k; left--; }
    }
  });
  return out;
}
var MC = {};
function methodOf(klass, name, argc) {
  if (!klass || klass.isNull()) return null;
  var key = klass + '|' + name + '|' + argc, m = MC[key];
  if (m === undefined) { m = il().methodByName(klass, Memory.allocUtf8String(name), argc); if (m.isNull()) m = null; MC[key] = m; }
  return m;
}
function method(obj, name, argc) { return methodOf(il().objClass(obj), name, argc); }
function fieldOff(klass, name) {
  var h = il(), it = Memory.alloc(PS); it.writePointer(NULL); var f;
  while ((f = h.fields(klass, it)) && !f.isNull()) { if (cstr(h.fieldName(f)) === name) return h.fieldOffset(f); }
  return -1;
}
/* il2cpp_runtime_invoke. UnityMain only. Managed exceptions come back through exc (-> null), never as a signal. */
function call(m, obj, args) {
  if (!m) return null;
  var a = NULL;
  if (args && args.length) { a = Memory.alloc(PS * args.length); for (var i = 0; i < args.length; i++) a.add(i * PS).writePointer(args[i]); }
  var exc = Memory.alloc(PS); exc.writePointer(NULL);
  var r = il().invoke(m, obj, a, exc);
  LASTOK = exc.readPointer().isNull();
  return LASTOK ? r : null;
}
var LASTOK = true;   /* did the last call() return without a managed exception */
function u8(r) { return r ? r.add(0x10).readU8() : -1; }
function s32(r) { return r ? r.add(0x10).readS32() : -1; }
function i32arg(v) { var p = Memory.alloc(4); p.writeS32(v); return p; }
function each(coll, fn) {   /* IEnumerable walk: GetEnumerator / MoveNext / get_Current */
  if (!coll || coll.isNull()) return;
  var en = call(method(coll, 'GetEnumerator', 0), coll, []); if (!en || en.isNull()) return;
  var k = il().objClass(en), self = il().isValueType(k) ? en.add(0x10) : en;
  var mn = methodOf(k, 'MoveNext', 0), cur = methodOf(k, 'get_Current', 0); if (!mn || !cur) return;
  for (var g = 0; g < 4000; g++) {
    var r = call(mn, self, []); if (!r || r.add(0x10).readU8() === 0) break;
    var o = call(cur, self, []); if (o && !o.isNull() && fn(o) === false) break;
  }
}
function encOf(o) { var r = call(method(o, 'get_EncounterId', 0), o, []); return r ? r.add(0x10).readU64().toString() : null; }

/* ---------------- state ---------------- */
var K = {}, M = {}, OFF = {}, PBT_VT = false;
var CFG = {catch: false, spin: false, tap: false, perfect: false, apples: false, appleSpecies: {}, openMs: 667, maxOpen: 6, nearWait: 0, nearM: 55, readyMs: 150, throwGapMs: 300, thresh: 0.28,
           ballOrder: [2, 1, 3], floors: {1: 5, 2: 5, 3: 5}, pinap: true, pinapFloor: 20, razz: true, razzFloor: 5, razzThresh: 0.45, mightyP: 0.02, mightyKeep: 30, mightyMin: 30,
           legendary: {}, priority: {}, order: 'fifo', skipSp: {}, peek: false, reserve: 0, mightyBalls: 30, skipWx: null};
var S = {ready: false, stale: 'first attach', nextLookup: 0, tries: 0, msvc: NULL, ib: NULL, avatar: NULL, ps: NULL};
/* STALE MAP (2026-09-24 22:27-22:46: 20 min of vis=0 while attached, 3 Pokemon the second it re-attached). The game
   can rebuild its map -- a new MapPlaceDirectoryService, a new map camera -- and the objects found at attach then read
   an empty, dead map forever. Two signals: a CameraFollowingGround instance we did not see right after READY, and
   python's quiet-time backstop (LASTVIS). Either one makes python re-attach, which re-runs the lookup (~1-2 s). */
var CAM = {seen: {}, until: 0}, LASTVIS = 0, QUIET = 45000;
var CAND = {msvc: [], ib: [], avatar: [], ps: []};   /* raw lookup hits: checked once on UnityMain, then discarded */
var E = {}, NE = 0, DONE = {}, DONEQ = [], PEND = [], NWQ = [], RESP = {}, REQQ = [], RES = {};
var ITEMC = {}, LASTWORK = 0, LASTWALK = 0, LASTOPEN = 0, LASTPOLL = 0, VIS = 0;
var HOLD = 0, HOLDWHY = '', FLEESTREAK = 0, LASTCATCHMS = 0, LASTTHROW = 0;
var ST = {caught: 0, fled: 0, esc: 0, miss: 0, err: 0, manual: 0, opened: 0, thrown: 0, dust: 0, candy: 0, xp: 0,
          fedPinap: 0, fedRazz: 0, holds: 0, skip: {}, errs: 0, mSeen: 0, mCaught: 0, mFled: 0, safari: 0, shiny: 0, peeked: 0, rep1: 0};
var SPIN = {next: 0, total: 0, inRange: 0, cooling: 0, spins: 0, ok: 0, xp: 0, items: 0, fail: {}}, SPUN = {}, SPINF = {}, SPINM = {};
var OUT = {log: [], done: [], tap: [], revealed: [], led: [], pos: []};
var WALK_MS = 400, BERRY_MS = 800, RETHROW_MS = 900, THROW_AIR_MS = 1500;   /* reply -> first throw = CFG.readyMs; a throw with no answer stops holding the next one after THROW_AIR_MS */
var WILD = 'WildMapPokemon', DISK = 'TroyDiskMapPlacePokemon', INCENSE = 'IncenseMapPokemon';
var POLL_IDS = [1, 2, 3, 7, 701, 705];   /* 7 = GO Safari Ball (ITEM_WILD_BALL): event-only, thrown at Mighty Pokemon only */
function log(s) { OUT.log.push(s); if (OUT.log.length > 200) OUT.log.shift(); }
function bump(o, k) { o[k] = (o[k] || 0) + 1; }

/* ---------------- game objects: found by the C lookup, on UnityMain, whenever needed ----------------
   First tick after attach, again if the map is rebuilt (a new map camera) or after a long quiet spell. Retried every
   2 s until the map is up. A lookup stops the world for ~0.2-0.5 s, so it is never run on a timer. */
function liveInstances(klass) {
  if (!klass || !FIND) return [];
  var MAX = 32, hits = Memory.alloc(16 + PS * MAX);
  hits.writePointer(hits.add(16)); hits.add(8).writeS32(MAX); hits.add(12).writeS32(0);
  var n = FIND(klass, hits), out = [];
  for (var i = 0; i < n; i++) out.push(hits.add(16 + PS * i).readPointer());
  return out;
}
function avatarPos(o) {
  var r = call(M.avatarLoc, o, []); if (!r) return null;
  var lat = r.add(0x10).readDouble(), lng = r.add(0x18).readDouble();
  return (isFinite(lat) && isFinite(lng) && Math.abs(lat) <= 90 && Math.abs(lng) <= 180 && (lat !== 0 || lng !== 0)) ? {lat: lat, lng: lng} : null;
}
/* UnityMain, first pump tick: keep the instance that behaves. Several MapAvatars exist; the live one stands somewhere
   real (after a crash-restart the first hit sat at 0,0). Anything left over is discarded -- raw hits are never reused. */
function mapCount(o) { var c = call(M.allPokemon, o, []); if (!c || c.isNull()) return -1; var n = 0; each(c, function () { n++; return n < 50; }); return n; }
function bagBalls(o) { var t = 0, ok = false; for (var b = 1; b <= 3; b++) { var v = s32(call(M.itemCount, o, [i32arg(b)])); if (v >= 0) { ok = true; t += v; } } return ok ? t : -1; }
function lookup(now, why) {
  S.nextLookup = now + 2000;
  var t = Date.now();
  CAND.msvc = liveInstances(K.MapPlaceDirectoryService);
  CAND.ib = liveInstances(K.ItemBag);
  CAND.avatar = (K.MapAvatar && M.avatarLoc) ? liveInstances(K.MapAvatar) : [];
  CAND.ps = K.PlayerService ? liveInstances(K.PlayerService) : [];
  var ms = Date.now() - t;
  S.msvc = NULL; S.ib = NULL; S.avatar = NULL;
  resolveSingletons();
  if (S.ready) { S.stale = ''; CAM.seen = {}; CAM.until = Date.now() + 3000; LASTVIS = Date.now(); log('READY (' + why + '; lookup ' + ms + ' ms, found ' + [CAND0.m, CAND0.b, CAND0.a] + ')'); }
  else if (S.tries++ % 10 === 0) log('map not up yet (' + why + '; found ' + [CAND0.m, CAND0.b, CAND0.a] + '), retrying every 2 s');
}
var CAND0 = {m: 0, b: 0, a: 0};
function resolveSingletons() {
  var t = Date.now(), i, v, bestN = -1;
  CAND0 = {m: CAND.msvc.length, b: CAND.ib.length, a: CAND.avatar.length};
  /* a stale copy would still answer, so rank: the map service that holds Pokemon, the bag that holds balls */
  for (i = 0; i < CAND.msvc.length; i++) { v = mapCount(CAND.msvc[i]); if (v > bestN) { bestN = v; S.msvc = CAND.msvc[i]; } }
  /* STALE GRAPH (Pokemon Inventory session, 2026-09-29 ~05:00): the game can rebuild its services in-process; the OLD
     ItemBag keeps its pre-rebuild counts (more balls once any are thrown) and used to win 'most balls'. The live copy is
     the one whose InventoryCache.latestTimestamp is newest. Undecided (tie / unreadable) -> the old ranking, LOGGED. */
  var pl = pickLive(CAND.ib);
  if (!pl.pick.isNull()) { S.ib = pl.pick; if (CAND.ib.length > 1) log('GRAPH ItemBag: ' + pl.why); }
  else { bestN = -1; for (i = 0; i < CAND.ib.length; i++) { v = bagBalls(CAND.ib[i]); if (v > bestN) { bestN = v; S.ib = CAND.ib[i]; } }
         if (CAND.ib.length > 1) log('GRAPH ItemBag ' + pl.why + ' -- fallback: the bag with the most balls'); }
  var pp = pickLive(CAND.ps || []); S.ps = pp.pick; if ((CAND.ps || []).length > 1) log('GRAPH PlayerService: ' + pp.why);
  if (M.avatarLoc) for (i = 0; i < CAND.avatar.length && S.avatar.isNull(); i++) if (avatarPos(CAND.avatar[i])) S.avatar = CAND.avatar[i];
  CAND = {msvc: [], ib: [], avatar: [], ps: []};
  S.ready = !S.msvc.isNull() && !S.ib.isNull();
}

/* ---------------- live service graph (after an in-process rebuild the old objects answer with frozen data) ---------------- */
var GRAPHOFF = {};
function fieldOffWhere(klass, key, test) {   /* first instance field (class, then parents) passing test(name, typeName) */
  var ck = klass.toString() + '|' + key; if (GRAPHOFF[ck] !== undefined) return GRAPHOFF[ck];
  var h = il(), k = klass, d = 0, found = -1;
  while (found < 0 && k && !k.isNull() && d++ < 6) {
    var it = Memory.alloc(PS); it.writePointer(NULL); var f;
    while ((f = h.fields(k, it)) && !f.isNull()) {
      if (h.fieldFlags(f) & 0x10) continue;
      if (test(cstr(h.fieldName(f)), cstr(h.typeName(h.fieldType(f))))) { found = h.fieldOffset(f); break; }
    }
    k = h.parent(k);
  }
  GRAPHOFF[ck] = found; return found;
}
function invTsOf(o) {   /* newest server inventory update this object's graph has seen (ms), or -1 */
  try {
    var h = il(), io = fieldOffWhere(h.objClass(o), 'inv', function (n, t) { return /(^|\.)I?InventoryCache$/.test(t); });
    if (io < 0) return -1;
    var inv = o.add(io).readPointer(); if (inv.isNull()) return -1;
    var to = fieldOffWhere(h.objClass(inv), 'ts', function (n) { return n === 'latestTimestamp'; });
    return to < 0 ? -1 : inv.add(to).readS64().toNumber();
  } catch (e) { return -1; }
}
function pickLive(cands) {
  if (cands.length <= 1) return {pick: cands.length ? cands[0] : NULL, why: 'single'};
  var best = NULL, bt = -1, second = -1;
  for (var i = 0; i < cands.length; i++) { var t = invTsOf(cands[i]); if (t > bt) { second = bt; bt = t; best = cands[i]; } else if (t > second) second = t; }
  if (bt <= 0 || bt === second) return {pick: NULL, why: 'undecided (' + cands.length + ' copies, newest ts ' + bt + ' vs ' + second + ')'};
  return {pick: best, why: cands.length + ' copies, the newest inventory timestamp wins'};
}

/* ---------------- LIMITS: is the account being refused? (user 2026-09-29: "detect in game if I'm rate limited, I can't spin") ----
   Spins: the server's own FortSearch result. OutOfRange (2) at a stop you are standing at is the refusal ("Try again
   later"); 6 in a row with no success = BLOCKED, probed every 30 s. (It was 2, probed every 10 min: on a moving route
   the server's position trails the client's, so a stop at the edge of range is refused once or twice before the server
   catches up -- 2026-11-07 03:46 and 04:02 that blacked out auto-spin with ready stops in range. A refused stop is
   now retried 3 s later instead of being skipped for 330 s.) ExceededDailyLimit (5) = the daily cap. Catches: fled on sure throws
   (FLEESTREAK). Account: GetPlayerOutProto Banned / Warn / WarnExpireMs / WasSuspended, read from every GetPlayer reply;
   the game is asked for one at READY and hourly (2026-09-29 20:39 the server said banned 0, warn 0, suspended 0). */
var SPINSIG = {k: '', t: 0};
var LIM = {oorStreak: 0, oorSince: 0, lastOk: 0, lastSpin: 0, lastRes: -1, daily: 0, acct: null, acctT: 0, nextAcct: 0, sig: '', sigT: 0};
function spinBlocked(now) { return LIM.oorStreak >= 6; }
function limitState(now) {
  var spin = LIM.lastSpin === 0 ? 'unknown' : (LIM.daily && now - LIM.daily < 86400000 && LIM.lastRes === 5) ? 'daily-limit'
           : spinBlocked(now) ? 'BLOCKED' : 'ok';
  return {spin: spin, oorStreak: LIM.oorStreak, oorSince: LIM.oorSince, lastOk: LIM.lastOk, lastRes: LIM.lastRes,
          flee: FLEESTREAK, hold: HOLD > now ? HOLDWHY : '', acct: LIM.acct, acctT: LIM.acctT};
}
var GPOFF = null;
function onGetPlayerOut(s) {   /* any thread: memory reads only */
  if (!GPOFF) return;
  var ok = s.add(GPOFF.Success).readU8(), pl = s.add(GPOFF.Player).readPointer(); if (!ok && pl.isNull()) return;
  LIM.acct = {banned: s.add(GPOFF.Banned).readU8(), warn: s.add(GPOFF.Warn).readU8(), suspended: s.add(GPOFF.WasSuspended).readU8(),
              warnExpireMs: GPOFF.WarnExpireMs >= 0 ? s.add(GPOFF.WarnExpireMs).readS64().toNumber() : 0};
  LIM.acctT = Date.now();
}

/* ---------------- items ---------------- */
/* IN FLIGHT (2026-11-16 20:59): throwAt() takes a ball off ITEMC at once, but the bag the 3 s poll reads still counts a
   ball until the server answers the throw. The poll put it back, and two more throws went out at the floor: the 50-ball
   reserve ended at 48. While a throw of that ball is in the air the poll may lower a count, never raise it. */
function inflight(b) {   /* answered within ~10 s or retired (NORESULT); an older one -- catch switched off mid-throw -- no longer counts */
  var n = 0, now = Date.now();
  for (var k in E) if (E[k].st === 'thrown' && E[k].ball === b && now - (E[k].tThrow || 0) < 12000) n++;
  return n;
}
function pollCounts() {
  var ids = CFG.apples ? POLL_IDS.concat(APPLE_IDS) : POLL_IDS;
  for (var i = 0; i < ids.length; i++) {
    var id = ids[i], v = s32(call(M.itemCount, S.ib, [i32arg(id)])); if (v < 0) continue;
    if ((id <= 3 || id === 7) && ITEMC[id] !== undefined && v > ITEMC[id] && inflight(id) > 0) continue;
    ITEMC[id] = v;
  }
}
function have(item, floor) { var c = ITEMC[item]; return c !== undefined && c > floor; }
var MLAST = 0;   /* when the last Mighty Pokemon answered an encounter (ours or opened by hand) */
function mightyAround() { return MLAST > 0 && Date.now() - MLAST < CFG.mightyMin * 60000; }
function keepFor(floor) { return mightyAround() ? Math.max(floor, CFG.mightyKeep) : floor; }   /* THE MIGHTY RESERVE */
/* KEEP N IN ALL (the ball-saver plan's "keep"; Benny 2026-11-16: "keep going until you have 50 balls left"): CFG.reserve
   balls held on top of the standing floors, spread over the bag AS IT IS NOW -- Poke first, then Great, then Ultra, and a
   standing floor the bag is short of made up -- so no ordinary throw takes the bag under the keep. Python's
   reserve_floors() does the same for its report, but from counts it reads every 10 s; floors pushed from there were wrong
   for a new process's first 10 s and for 10 s after a shiny took a kept Great or Ultra (review 11-16). */
function floorOf(b) {
  if (!CFG.reserve) return CFG.floors[b] || 0;
  var fl = [0, CFG.floors[1] || 0, CFG.floors[2] || 0, CFG.floors[3] || 0], left = CFG.reserve, k, take;
  for (k = 1; k <= 3; k++) { if (ITEMC[k] === undefined) return Infinity; left += Math.max(0, fl[k] - ITEMC[k]); }
  for (k = 1; k <= 3; k++) { take = Math.min(left, Math.max(0, ITEMC[k] - fl[k])); fl[k] += take; left -= take; }
  fl[1] += left;
  return fl[b];
}
function ballOk(b, plain) {   /* plain = no Mighty reserve (priority species); the plan's keep holds for both (a shiny / Mighty skip ballOk) */
  var c = ITEMC[b]; if (c === undefined) return b === 1 && !CFG.reserve;
  var f = floorOf(b); return c > ((plain || b === 1 || !mightyAround()) ? f : Math.max(f, CFG.mightyBalls));   /* Great / Ultra */
}
/* MIGHTY (see CFG "mightyP"): the best odds among Safari / Ultra / Great / Poke that the bag holds (no reserve) and the
   server lists. SAFARI_OFF: a Safari throw the server did not answer or refused -> none for 5 min (a Mighty then gets Ultra). */
var MIGHTY_BALLS = [7, 3, 2, 1], SAFARI_OFF = 0;
function safariRefused(now, what) { SAFARI_OFF = now + 300000; log('SAFARI BALL ' + what + ' -- not throwing them for 5 min'); }
function oddsStr(pr) { if (!pr) return 'none'; var o = []; for (var k in pr) o.push(k + ':' + pr[k].toFixed(3)); return o.join(' '); }
function mightyOf(r, pid) {   /* r = an encounter reply {p, strong, sp}: is this a Mighty Pokemon? */
  if (r.sp > 0 && r.sp !== pid) return 0;   /* a non-wild reply matched to another species: not this one's odds */
  return (r.strong || (r.p && r.p[1] !== undefined && r.p[1] < CFG.mightyP)) ? 1 : 0;
}
/* SHINY (Benny 2026-11-16 20:51: "when in these kinds of star dust modes, you need to catch all shinies regardless"):
   the best odds among Ultra / Great / Poke the bag holds, below every floor and the ball-saver's reserve too. */
function shinyBall(pr) {
  var b, best = 0, bp = -1;
  for (b = 3; b >= 1; b--) {   /* ties and missing odds: the stronger ball */
    if (!(ITEMC[b] > 0)) continue;
    var p = (pr && pr[b] !== undefined) ? pr[b] : -0.5;
    if (p > bp) { bp = p; best = b; }
  }
  return best;
}
function pickBall(pr, prio, mighty, shiny) {
  var b, i, o = CFG.ballOrder;
  if (mighty && pr) {   /* first: it already ignores the floors, and only it may use a Safari Ball (a shiny Mighty too) */
    var mb = 0, mp = -1;
    for (i = 0; i < MIGHTY_BALLS.length; i++) {
      b = MIGHTY_BALLS[i]; if (b === 7 && Date.now() < SAFARI_OFF) continue;
      if (ITEMC[b] > 0 && pr[b] !== undefined && pr[b] > mp) { mp = pr[b]; mb = b; }
    }
    if (mb) return mb;
  }
  if (shiny) { var sb = shinyBall(pr); if (sb) return sb; }
  if (prio) { for (b = 3; b >= 1; b--) if (ballOk(b, true)) return b; return 0; }
  if (pr) {
    for (i = 0; i < o.length; i++) { b = o[i]; if (ballOk(b) && pr[b] !== undefined && pr[b] >= CFG.thresh) return b; }
    var best = 0, bp = -1; for (i = 0; i < o.length; i++) { b = o[i]; if (ballOk(b) && pr[b] !== undefined && pr[b] > bp) { bp = pr[b]; best = b; } }
    if (best) return best;
  }
  for (i = 0; i < o.length; i++) if (ballOk(o[i])) return o[i];
  return 0;
}
function berryFor(e) {
  if (!M.useItem) return 0;
  var b = pickBall(e.probs, e.prio, e.mighty, e.shiny), p = (e.probs && b && e.probs[b] !== undefined) ? e.probs[b] : -1;
  if (!b) return 0;   /* no ball may be thrown: a berry now would only be fed again every 5.8 s (review 11-16: the Pinap loop) */
  if (CFG.razz && p >= 0 && p < CFG.razzThresh && have(701, (e.mighty || e.shiny) ? 0 : keepFor(CFG.razzFloor))) return 701;
  if (CFG.pinap && have(705, CFG.pinapFloor)) return 705;
  return 0;
}

/* ---------------- catching ---------------- */
var COOL = {};   /* enc -> time before which a not-final encounter is left alone */
var FINAL = {caught: 1, fled: 1, legendary: 1, maxthrows: 1, catcherr: 1};
/* BALL-SAVER (Benny 2026-11-16 meteor shower, spins refused): CFG.skipSp = the species the Python side's plan leaves
   alone right now (the least stardust per ball while the balls cannot cover every species until the plan's end).
   STARDUST ONLY (11-18) fills the same list from its stardust table, plan or no plan (Python: dust_skip): nothing here
   may take "a species is left alone" to mean "a plan is running" -- the keep, the floors and the Mighty hold come as
   their own config values.
   Looked at again after 20 s, so a species comes back the moment the plan keeps it. Each spawn is counted once. */
/* SHINY LOOK (Benny 2026-11-16 20:51: "when in these kinds of star dust modes, you need to catch all shinies regardless"):
   the map never says shiny -- only the encounter reply does. So while a plan is on the phone (CFG.peek) a spawn of a
   left-alone species is still OPENED (no ball spent): shiny -> caught with any ball (shinyBall), else left alone and
   remembered in PEEKED, so it is not opened again. PEEKONLY: no ball may be spent at all (the reserve) but some are
   left -> every spawn is opened the same way, and only a shiny gets a ball. */
var SAVED = {}, NSAVED = 0, PEEKED = {}, NPEEKED = 0, PEEKONLY = false, SHINYOFF = false;
function peekOn() { return !!CFG.peek && !SHINYOFF; }   /* a suspended shiny read finds no shiny: stop opening spawns for it */
function ballsave(enc, now, pid, cls) {
  var e = E[enc];
  if (e) { ledgerEnd(e, enc, 'ballsave', now); delete E[enc]; NE--; }
  if (!SAVED[enc]) {
    SAVED[enc] = 1; bump(ST.skip, 'ballsave'); if (++NSAVED > 5000) { SAVED = {}; NSAVED = 0; }
    if (!e && pid !== undefined) ledgerSaved(enc, pid, cls, now);   /* left alone at first sight: its one ledger record */
  }
  COOL[enc] = now + 20000;
}
function peeked(enc, v) { PEEKED[enc] = v || 1; if (++NPEEKED > 5000) { PEEKED = {}; NPEEKED = 0; } ST.peeked = (ST.peeked || 0) + 1; }
/* Looked at already, and does that look still stand? A spawn left although its weather flag said boosted (or did not
   read) is marked 2: it is looked at again once STARDUST ONLY would catch a boosted one of its species -- the level was
   lowered, the mode was switched on over a plan's look, or balls came back after a look with none to spend. */
function lookedAt(enc, pid) { var p = PEEKED[enc]; return !!p && !(p === 2 && !!CFG.skipWx && !CFG.skipWx[pid] && !PEEKONLY); }
function finish(enc, why) {
  if (E[enc]) { ledgerEnd(E[enc], enc, why, Date.now()); delete E[enc]; NE--; }
  if (why && why !== 'caught') bump(ST.skip, why);
  if (!FINAL[why] && why.indexOf('enc') !== 0) { COOL[enc] = Date.now() + 20000; return; }   /* gone / stale / noresp / noresult: retry later */
  if (!DONE[enc]) { DONE[enc] = 1; DONEQ.push(enc); OUT.done.push(enc); if (DONEQ.length > 6000) delete DONE[DONEQ.shift()]; }
}
var LIVE = {};   /* enc -> MapPokemon pointer. Valid ONLY in the tick that built it: every action reads it there. */

/* YIELD LEDGER (Benny 2026-11-07: "measure the catch yield ... every spawn the server sends within 140 m ... every encounter
   and catch request and reply with timestamps, and the avatar track"). One record per spawn per stay on the map, handed to
   python (OUT.led) by finish(): first/last seen, the despawn time the game itself uses (MapPokemon.<DespawnTime>), spawn point
   + position (the server's WildPokemonProto), avatar distance at first and last sight, our open, the server's reply, first
   throw, result, throws, last ball + its odds, the queue order in force, the outcome. Memory reads only, plus one avatar
   position read per 0.5 s; OUT.pos = the avatar track every 5 s. SRV = the server's own catch counter. */
var POS = null, POSAT = 0, POSLOG = 0, SRV = {caught: -1, enc: -1, t: 0};
function myPos(now) {
  try {
    if (now - POSAT >= 500 && !S.avatar.isNull()) {
      POSAT = now; var p = avatarPos(S.avatar);
      if (p) { POS = {lat: p.lat, lng: p.lng, t: now}; if (now - POSLOG >= 5000) { POSLOG = now; OUT.pos.push([now, +p.lat.toFixed(6), +p.lng.toFixed(6)]); } }
    }
  } catch (e) {}
  return POS;
}
function epochMs(v) { return v > 1.5e12 && v < 2.5e12; }
function spawnInfo(o) {   /* {exp, tth, lat, lng, sp} of a map Pokemon, from memory */
  var r = {exp: 0, tth: null, lat: null, lng: null, sp: null}, now = Date.now();
  /* A despawn time counts only inside [now - 60 s, now + 1 h]. Live 2026-11-07 02:50: every wild spawn carried the same
     TimeTillHiddenMs ~1,258,500,000 (14.6 days, counting down in step) -- the server's "not telling" value; it tells the
     real time only near the end. Unknown = 0, the back of a despawn-first queue. */
  var ok = function (v) { return epochMs(v) && v > now - 60000 && v <= now + 3600000; };
  try {   /* Nullable<Int64>: hasValue then value (generic definition order); take whichever word is an epoch-ms time */
    var h = il(), k = h.objClass(o);
    var dOff = fieldOffWhere(k, 'despawn', function (n) { return n === '<DespawnTime>k__BackingField'; });
    if (dOff >= 0) { var a = o.add(dOff).readS64().toNumber(), b = o.add(dOff + 8).readS64().toNumber(); r.exp = ok(b) ? b : ok(a) ? a : 0; }
    var pOff = fieldOffWhere(k, 'wpp', function (n, t) { return /(^|\.)WildPokemonProto$/.test(t); });
    var w = pOff >= 0 ? o.add(pOff).readPointer() : NULL;
    if (!w.isNull()) {
      var wk = h.objClass(w), f = function (name) { return fieldOffWhere(wk, name, function (n) { return n === name; }); };
      var la = f('Latitude'), ln = f('Longitude'), lm = f('LastModifiedMs'), th = f('TimeTillHiddenMs'), sp = f('SpawnPointId');
      if (la >= 0 && ln >= 0) { r.lat = w.add(la).readDouble(); r.lng = w.add(ln).readDouble(); }
      if (th >= 0) r.tth = w.add(th).readS32();
      if (!r.exp && lm >= 0 && r.tth > 0) { var lmv = w.add(lm).readS64().toNumber() + r.tth; if (ok(lmv)) r.exp = lmv; }
      if (sp >= 0) { var s = w.add(sp).readPointer(); if (!s.isNull()) { var n = s.add(0x10).readS32(); if (n > 0 && n < 64) r.sp = s.add(0x14).readUtf16String(n); } }
    }
  } catch (e) {}
  return r;
}
function ledgerEnd(e, enc, why, now) {
  try {
  var p = (e.probs && e.ball && e.probs[e.ball] !== undefined) ? +e.probs[e.ball].toFixed(3) : null, me = POS;
  OUT.led.push({e: enc, id: e.pid, c: e.cls.replace('MapPokemon', '').replace('MapPlacePokemon', ''), sp: e.sp, t0: e.t0, ls: e.seen,
                lat: (e.lat !== null && e.lat !== undefined) ? +e.lat.toFixed(6) : null, lng: (e.lng !== null && e.lng !== undefined) ? +e.lng.toFixed(6) : null,
                exp: e.exp || null, tx: e.tx || null, tth: e.tth, d0: e.d0, dT: e.dT === undefined ? null : e.dT, d1: (me && e.lat !== null) ? Math.round(meters(me.lat, me.lng, e.lat, e.lng)) : null,
                tO: e.tO || null, tR: e.tR || null, rs: e.rs, tT: e.tT || null, tC: e.tC || null, n: e.att, opens: e.opens,
                b: e.ball || null, pr: p, m: e.mighty ? 1 : 0, ord: CFG.order, om: CFG.openMs, nw: CFG.nearWait, nwt: e.nwait || 0, rm: CFG.readyMs, tg: CFG.throwGapMs, r: why, t1: now,
                d: e.dust === undefined ? null : e.dust, sh: e.shiny ? 1 : 0, pk: e.peek ? 1 : 0,
                wx: e.wx >= 0 ? e.wx : null});   /* d = the catch's stardust: the ball-saver plan reads it; wx = the reply's weather flag */
  } catch (x) { ST.errs++; }
}
function ledgerSaved(enc, pid, cls, now) {   /* a spawn the ball-saver left alone without opening it: same keys, nothing measured */
  try {
    OUT.led.push({e: enc, id: pid, c: String(cls || '').replace('MapPokemon', '').replace('MapPlacePokemon', ''), sp: null, t0: now, ls: now, lat: null, lng: null,
                  exp: null, tx: null, tth: null, d0: null, dT: null, d1: null, tO: null, tR: null, rs: null, tT: null, tC: null, n: 0, opens: 0,
                  b: null, pr: null, m: 0, ord: CFG.order, om: CFG.openMs, nw: CFG.nearWait, nwt: 0, rm: CFG.readyMs, tg: CFG.throwGapMs, r: 'ballsave', t1: now, d: null, sh: 0, pk: 0});
  } catch (x) { ST.errs++; }
}
/* DESPAWN-FIRST (an A/B arm, Benny 2026-11-07): open the queue soonest-to-despawn first. Under 1.5 s left (the median
   open-to-result time) or no known despawn time = the back of the queue, in arrival order; priority species stay in front. */
/* NEAR-WAIT (an A/B arm, 2026-11-07): first throws from 60-90 m fled 16.8% vs 5.7% from 30-60 m (02:49-03:16, 547
   throws). While a spawn with a known position is farther than CFG.nearM and the avatar is closing in on it, hold its
   FIRST throw -- at most CFG.nearWait ms after the encounter reply. Moving away, level, or no position: throw now. */
function closingIn(e, now) {
  if (e.lat === null || e.lat === undefined || !POS || now - POS.t > 1500) return false;
  var d = meters(POS.lat, POS.lng, e.lat, e.lng), prev = e.dPrev !== undefined ? e.dPrev : e.d0;
  e.dPrev = d;
  if (d <= CFG.nearM || now - (e.tR || e.tOpen || now) >= CFG.nearWait || prev === null || prev === undefined) return false;
  if (d < prev - 0.3) { e.nwait = (e.nwait || 0) + 1; return true; }
  return false;
}
function despawnFirst(now) {
  var key = function (k) { var x = E[k]; if (!x) return 9e15; if (x.prio) return 0; return (x.exp && x.exp > now + 1500) ? x.exp : 8e15 + (x.t0 || 0); };
  PEND.sort(function (a, b) { return key(a) - key(b); });
}
/* PAYERS FIRST (Benny 2026-11-18: "make further improvements and enhancements"): while spawns of left-alone species are
   opened only for a SHINY LOOK (STARDUST ONLY, a ball-saver plan), a spawn that gets a ball goes in front of them, so a
   burst of thirty commons does not stand between the catcher and a Minior. Inside each group the order stays as it was
   (arrival, or despawn-first). The same array is rewritten in place; with nothing to move it is not touched. */
function payersFirst() {
  var pay = [], look = [], i, k, x, behind = false, move = false;
  for (i = 0; i < PEND.length; i++) {
    k = PEND[i]; x = E[k];
    if (x && x.st === 'new' && !x.apple && !x.prio && CFG.skipSp[x.pid]) { look.push(k); behind = true; }
    else { pay.push(k); if (behind) move = true; }
  }
  if (!move) return;
  for (i = 0; i < pay.length; i++) PEND[i] = pay[i];
  for (i = 0; i < look.length; i++) PEND[pay.length + i] = look[i];
}
function onPlayerStats(s) {   /* any thread: memory reads only. The server's total, from every inventory update */
  var c = s.add(OFF.nCap).readS32(), n = OFF.nEnc >= 0 ? s.add(OFF.nEnc).readS32() : -1;
  /* the running maximum: the lifetime total only grows. (A "within 5000 of the last value" guard latched onto a wrong
     first value after Pokemod relaunched the game at 03:42 and then refused the real ~398k total.) */
  if (c > 0 && c < 100000000 && c >= SRV.caught) { SRV.caught = c; SRV.enc = Math.max(SRV.enc, n); SRV.t = Date.now(); }
}
/* CENSUS: per class, from the last walk -- [on map, tracked, no encounter id, hidden flag, skipped type/legendary,
   already handled (caught/fled, or cooling down before a retry)].
   "Not catching X" becomes one look at the status line instead of a guess. */
var CENSUS = {}, NEVER = {RaidMapPokemon: 1, QuestMapPokemon: 1};   /* raid bosses / quest rewards: not map catches */
function nearMe(o, maxM) {   /* the Pokemon's own position vs the avatar (UnityMain); records the distance it saw */
  if (S.avatar.isNull()) return false;
  var me = avatarPos(S.avatar); if (!me) return false;
  var r = call(method(o, 'get_Location', 0), o, []); if (!r) { HIDNEAR.bad++; return false; }
  var lat = r.add(0x10).readDouble(), lng = r.add(0x18).readDouble();
  if (!isFinite(lat) || !isFinite(lng) || (lat === 0 && lng === 0) || Math.abs(lat) > 90) { HIDNEAR.bad++; return false; }
  var d = meters(me.lat, me.lng, lat, lng); if (d < HIDNEAR.min) HIDNEAR.min = d;
  return d <= maxM;
}
var HIDSP = {}, HIDLAST = {}, HIDNEAR = {min: 1e9, bad: 0}, HIDNEARLAST = null;   /* hidden Pokemon by species, last walk (diagnostic: are they apple Pokemon?) */
function walk(now) {
  LIVE = {}; HIDSP = {}; HIDNEAR = {min: 1e9, bad: 0};
  var coll = call(M.allPokemon, S.msvc, []); if (!coll) return;
  var h = il(), vis = 0, cen = {}, me = myPos(now);
  each(coll, function (o) {
    var cls = cstr(h.className(h.objClass(o))), c = cen[cls] || (cen[cls] = [0, 0, 0, 0, 0, 0]);
    c[0]++;
    if (NEVER[cls]) { c[4]++; return; }
    var enc = encOf(o); if (!enc) { c[2]++; return; }
    var gk = o.toString(); if (GAMEOPEN[gk]) { GOENC[enc] = GAMEOPEN[gk]; delete GAMEOPEN[gk]; }   /* bind the game's open to THIS encounter */
    if (DONE[enc] || (COOL[enc] && now < COOL[enc])) { c[5]++; if (SAVED[enc]) LASTVIS = now; return; }   /* a spawn left alone = the map is alive */
    var e = E[enc]; if (e) { LIVE[enc] = o; e.seen = now;
      if (!e.exp && now - (e.si || 0) >= 1000) { e.si = now; var s2 = spawnInfo(o); if (s2.exp) { e.exp = s2.exp; e.tth = s2.tth; e.tx = now; } }   /* 1/s: the time comes late */
      vis++; c[1]++; return; }
    /* Only a class that HAS the flag can say "not on the map". Incense and lure Pokemon have no get_VisibleOnMap;
       treating "no flag" as hidden skipped every one of them (945 wild, 0 incense, 0 lure caught since 19:30). */
    var vm = method(o, 'get_VisibleOnMap', 0);
    /* FRESH ONLY (2026-09-29 20:42): old reveals stay on the map hidden but are no longer catchable -- 70 of them queued at
       once gave 51 duds, a flee-hold and 0 catches in 50 s. Eligible: revealed < 3 min ago, or its encounter tappable is
       still live on the map (that refreshes the time every look). */
    var appleMon = !!AP.revealed[enc] && now - AP.revealed[enc] < 180000 && !(AP.gaveUp[enc] > now);   /* gaveUp = a cooldown, not forever */
    if (vm && !appleMon && u8(call(vm, o, [])) !== 1) {
      /* HIDDEN APPLE POKEMON: the hidden ones were ALL apple species (Applin x25, Smoliv x8, Skiddo x4, Cottonee x3, Lechonk x1,
         20:13) -- reveals whose ids a restart had forgotten. A hidden Pokemon of an apple species within reach is one. */
      var hp = s32(call(method(o, 'get_PokemonId', 0), o, []));
      if (CFG.appleSpecies[hp]) nearMe(o, 80);   /* distance diagnostic only -- the species rule caught stale reveals */
      c[3]++; HIDSP[hp] = (HIDSP[hp] || 0) + 1; return;
    }
    var pid = s32(call(method(o, 'get_PokemonId', 0), o, []));
    if (CFG.legendary[pid]) { c[4]++; finish(enc, 'legendary'); return; }
    if (CFG.skipSp[pid] && !appleMon && (!peekOn() || lookedAt(enc, pid))) { c[4]++; LASTVIS = now; ballsave(enc, now, pid, cls); return; }   /* apple reveals: the game opens their screen itself */
    if (PEEKONLY && PEEKED[enc] && !appleMon) { c[4]++; LASTVIS = now; ballsave(enc, now, pid, cls); return; }   /* looked at already: not shiny */
    LIVE[enc] = o; vis++; c[1]++;
    e = E[enc] = {pid: pid, cls: cls, prio: !!CFG.priority[pid], st: 'new', seen: now, att: 0, opens: 0, berry: 0, apple: appleMon};
    var si = spawnInfo(o);
    e.t0 = e.si = now; e.exp = si.exp; e.tx = si.exp ? now : 0; e.tth = si.tth; e.sp = si.sp; e.lat = si.lat; e.lng = si.lng;
    e.d0 = (me && si.lat !== null) ? Math.round(meters(me.lat, me.lng, si.lat, si.lng)) : null;
    if (appleMon) { ST.appleMon = (ST.appleMon || 0) + 1; log('APPLEMON tracking hidden #' + pid + ' enc=' + enc); }
    NE++;
    if (e.prio) PEND.unshift(enc); else PEND.push(enc);
  });
  VIS = vis; CENSUS = cen; HIDLAST = HIDSP; HIDNEARLAST = {m: HIDNEAR.min < 1e9 ? Math.round(HIDNEAR.min) : null, bad: HIDNEAR.bad}; if (vis > 0) LASTVIS = now;
  for (var k in E) { var x = E[k]; if (!LIVE[k] && now - x.seen > 6000 && x.st !== 'thrown') finish(k, 'gone'); }
}
function due(now) {   /* anything that needs a fresh pointer this tick? (cheap: JS only) */
  if (now < HOLD) return false;
  if (PEND.length && now - LASTOPEN >= CFG.openMs) return true;
  for (var k in E) { var e = E[k]; if ((e.st === 'ready' || e.st === 'fed') && now >= e.due) return true; }
  return false;
}
/* GAMEOPEN: MapPokemon pointer -> when the GAME itself sent its encounter request (the hook can't call into the game).
   walk() binds it to the encounter id within 0.4 s: GOENC. Keyed by pointer alone, a pooled object handed the next hidden
   apple Pokemon a stale "opened" -- throws at an encounter the game never opened: 64 duds, 8 dropped in 15 min (09-30). */
var OPENING = false, GAMEOPEN = {}, GOENC = {};
function nwOpen(pid) {   /* a non-wild reply (lure, incense) carries no encounter id, only its species: one such open per species
                            at a time, or two of one species could swap replies -- the shiny left alone, the plain one given a kept ball
                            (review 11-16) */
  for (var k in E) if (E[k].st === 'open' && E[k].cls !== WILD && E[k].pid === pid) return true;
  return false;
}
function openOne(enc, e, o, now) {
  OPENING = true;
  try { call(method(o, 'SendEncounterRequest', 0), o, []); } finally { OPENING = false; }
  LASTOPEN = now;
  if (!LASTOK) { log('OPENFAIL ' + e.cls + ' #' + e.pid + ' (retry in 20 s)'); finish(enc, 'openfail'); return; }
  e.st = 'open'; e.tOpen = now; e.opens++; ST.opened++; e.tO = e.tO || now;
  if (e.cls !== WILD) NWQ.push({enc: enc, t: now});
}
function feed(e, o, item) {
  call(M.useItem, S.ib, [i32arg(item), o]);
  e.berry = item; if (ITEMC[item] > 0) ITEMC[item]--;
  if (item === 705) ST.fedPinap++; else ST.fedRazz++;
}
/* ONE THROW AT A TIME (2026-12-04; the numbers are at CFG throwGapMs in the Python above): the second of two throws sent in
   the same tick came back 'fled' 58.7% of the time, a throw sent alone 4.4%. So a throw goes out only when the throw before
   it is CFG.throwGapMs old and nothing younger than THROW_AIR_MS is still in the air. A throw whose answer never comes
   (NORESULT after 10 s) holds the next one for THROW_AIR_MS only. */
function throwClear(now) {
  if (!(CFG.throwGapMs > 0)) return true;
  if (now - LASTTHROW < CFG.throwGapMs) return false;
  for (var k in E) if (E[k].st === 'thrown' && now - (E[k].tThrow || 0) < THROW_AIR_MS) return false;
  return true;
}
function throwAt(e, enc, o, now) {
  var ball = pickBall(e.probs, e.prio, e.mighty, e.shiny);
  if (!ball) { e.st = 'ready'; e.due = now + 5000; bump(ST.skip, 'noballs'); return; }
  if (ball === 7) ST.safari++;
  var pb = il().newObject(K.PokeballThrow);
  pb.add(0x10).writeS32(ball); pb.add(0x14).writeFloat(0.02 + Math.random() * 0.10);   /* reticle: Excellent */
  pb.add(0x18).writeU8(1); pb.add(0x19).writeU8(1); pb.add(0x1a).writeU8(0);           /* curveball, hit */
  call(method(o, 'TryCapture', 2), o, [PBT_VT ? pb.add(0x10) : pb, NULL]);
  if (!LASTOK) { log('THROWFAIL ' + e.cls + ' #' + e.pid + ' ball=' + ball + ' (retry in 20 s)'); finish(enc, 'throwfail'); return; }
  /* results come back in send order; record OUR throw now (the request hook does not see background throws) */
  var last = REQQ[REQQ.length - 1];
  if (!(last && last.enc === enc && now - last.t < 1000)) { REQQ.push({enc: enc, t: now}); if (REQQ.length > 50) REQQ.shift(); }
  e.st = 'thrown'; e.tThrow = now; LASTTHROW = now; e.att++; e.ball = ball; e.fedWith = e.berry; e.berry = 0; ST.thrown++;
  if (!e.tT) { e.tT = now; var mp = myPos(now); e.dT = (mp && e.lat !== null && e.lat !== undefined) ? Math.round(meters(mp.lat, mp.lng, e.lat, e.lng)) : null; }   /* avatar distance at the first throw */
  if (ITEMC[ball] > 0) ITEMC[ball]--;
}
function outcome(e, enc, r, now) {
  e.tC = r.t || now;
  var p =(e.probs && e.probs[e.ball] !== undefined) ? e.probs[e.ball] : -1;
  var line = e.cls.replace('MapPokemon', '').replace('MapPlacePokemon', '') + ' #' + e.pid + ' ball=' + e.ball + ' p=' + (p < 0 ? '?' : p.toFixed(2)) +
             ' att=' + e.att + ' berry=' + (e.fedWith || 0) + ' ' + ((now - e.tOpen) / 1000).toFixed(1) + 's' + (e.apple ? ' [apple]' : '') + (e.mighty ? ' [mighty]' : '') +
             (e.shiny ? ' [shiny]' : '') + (e.wxc === 1 ? ' [boosted]' : (e.wxc ? ' [boost?]' : ''));
  if (e.mighty && r.st === 1) ST.mCaught++; else if (e.mighty && r.st === 3) ST.mFled++;
  if (r.st === 1) {
    ST.caught++; FLEESTREAK = 0; LASTCATCHMS = now - e.tOpen;
    ST.dust += r.dust; ST.candy += r.candy; ST.xp += r.xp; e.dust = r.dust;
    log('CATCH ' + line + ' dust=' + r.dust + ' candy=' + r.candy + (e.wx >= 0 ? ' wx=' + e.wx : ''));   /* wx: the reply's weather flag, read on every catch */
    finish(enc, 'caught');
  } else if (r.st === 3) {
    ST.fled++;
    if (!e.apple && (p >= 0.4 || p < 0)) FLEESTREAK++;   /* a stale apple reveal 'flees' as a server reject: not a soft-ban sign */
    log('FLED ' + line);
    if (FLEESTREAK >= 5) { HOLD = now + 45000; HOLDWHY = 'every throw is fleeing (soft ban?)'; FLEESTREAK = 4; ST.holds++; log('HOLD 45s: ' + HOLDWHY); }
    finish(enc, 'fled');
  } else if (r.st === 2 || r.st === 4) {
    if (r.st === 2) ST.esc++; else ST.miss++;
    if (e.att < ((e.prio || e.shiny) ? 60 : 12)) { e.st = 'ready'; e.due = now + RETHROW_MS; } else finish(enc, 'maxthrows');
  } else {
    ST.err++; log('CATCHERR ' + r.st + ' ' + line);
    /* a refused Safari Ball is not this Pokemon's end: throw again with the next best ball */
    if (e.ball === 7 && e.att < 3) { safariRefused(now, 'refused (status ' + r.st + ')'); e.st = 'ready'; e.due = now + RETHROW_MS; }
    else finish(enc, 'catcherr');
  }
}
function notInRange(e, st) { return (e.cls === WILD && st === 5) || (e.cls === DISK && st === 3); }
function bagFull(e, st) { return (e.cls === WILD && st === 7) || (e.cls === DISK && st === 5) || (e.cls === INCENSE && st === 3); }
function catchTick(now) {
  var fresh = false;
  if (now - LASTWALK >= WALK_MS || due(now)) { LASTWALK = now; walk(now); fresh = true; }
  var holding = now < HOLD || !fresh, enc, e, o, n = 0;
  for (enc in E) if (E[enc].st === 'open') n++;
  /* APPLE EXCLUSIVITY: some throws at an apple Pokemon send no request (a dud); with other throws in flight the FIFO then
     hands the next real result to the dud (FLED p=1.00, NORESULT on others). So an apple throw goes alone, and nothing
     else is thrown while it is in the air -- the next result is then unambiguous. */
  var inflight = 0, appleInflight = false;
  for (enc in E) if (E[enc].st === 'thrown') { inflight++; if (E[enc].apple) appleInflight = true; }
  var anyBall = ballOk(1) || ballOk(2, true) || ballOk(3, true) || ITEMC[7] > 0;   /* any throw at all possible (a Mighty may use what ordinary spawns may not) */
  PEEKONLY = !anyBall && peekOn() && (ITEMC[1] > 0 || ITEMC[2] > 0 || ITEMC[3] > 0);   /* SHINY LOOK with no ball to spend */
  if (!anyBall && !PEEKONLY && fresh && now >= HOLD && PEND.length) { HOLD = now + 30000; HOLDWHY = 'out of balls (at the floors)'; ST.holds++; log('HOLD 30s: ' + HOLDWHY); holding = true; }
  if (CFG.order === 'despawn' && PEND.length > 1 && !holding) despawnFirst(now);
  if (peekOn() && !PEEKONLY && PEND.length > 1 && !holding) payersFirst();   /* with no ball to spend every open is a look */
  for (var tries = PEND.length; tries > 0 && !holding && now - LASTOPEN >= CFG.openMs && n < CFG.maxOpen; tries--) {
    enc = PEND.shift(); e = E[enc]; if (!e || e.st !== 'new') continue;
    var drop = CFG.skipSp[e.pid] && !e.apple;   /* queued before the plan dropped its species */
    if (drop && (!peekOn() || lookedAt(enc, e.pid))) { ballsave(enc, now); continue; }
    if (PEEKONLY && PEEKED[enc] && !e.apple) { ballsave(enc, now); continue; }
    e.peek = (!e.apple && ((drop && peekOn()) || PEEKONLY)) ? 1 : 0;   /* SHINY LOOK: opened only to see whether it is shiny */
    o = LIVE[enc];
    if ((e.retryAt && now < e.retryAt) || !o) { PEND.push(enc); continue; }
    if (!e.apple && e.cls !== WILD && nwOpen(e.pid)) { PEND.push(enc); continue; }   /* its reply would be told apart by species only */
    if (e.apple) {
      /* APPLE POKEMON (2026-09-29): the game opens a revealed Pokemon's encounter by itself ~3 s after the reveal. A throw
         before that is a dud (49 in 7 min). Wait for the game's own SendEncounterRequest on this object, then throw;
         if the game has not opened it within 8 s of our first sighting, open it ourselves (the old path). */
      if (!e.firstSeen) e.firstSeen = now;
      var go = GOENC[enc];
      if (go && go > (AP.goneAt[enc] || 0)) {
        e.gameOpened = 1; ST.appleGameOpen = (ST.appleGameOpen || 0) + 1;
        /* someone else opened an emptied reveal: that open goes over the network, so wait for its reply like our own open.
           Thrown 0.3-0.5 s after it, 3 of 4 fled (10-29 05:39-05:40). */
        if (AP.skipped[enc]) { e.st = 'open'; e.tOpen = go; e.opens++; continue; }
        e.st = 'ready'; e.tOpen = now; e.due = Math.max(now, go + 300); e.probs = AP.probs[enc] || null; continue;
      }
      /* A reveal we emptied (AP.skipped) never gets the game's encounter screen: open it now, in the background like any
         spawn. Any other reveal gets 8 s for the game's own open first. Giving up there and re-tapping its apple (which
         makes the game open its screen) skipped every reveal the game did not open -- 2 or 3 at once (10-29). */
      if (!AP.skipped[enc] && now - e.firstSeen < 8000) { PEND.push(enc); continue; }
    }
    openOne(enc, e, o, now); n++;
  }
  for (enc in E) {
    e = E[enc];
    if (e.st === 'open') {
      var r = RESP[enc];
      if (r && r.t < e.tOpen - 100) { delete RESP[enc]; r = null; }   /* an older answer: your own manual encounter */
      if (r && r.sp > 0 && r.sp !== e.pid) { delete RESP[enc]; r = null; }   /* another species' reply: not this one's odds or shininess */
      if (r) {
        delete RESP[enc]; e.tR = e.tR || r.t; e.rs = r.st;
        if (e.apple) log('APPLEOPEN #' + e.pid + ' enc=' + enc + ' reply status=' + r.st);
        if (r.st === 1) {
          e.probs = r.p; e.st = 'ready'; e.due = now + CFG.readyMs; e.mighty = mightyOf(r, e.pid);
          e.wx = (typeof r.wx === 'number') ? r.wx : -1;
          ST.rep1++;
          /* a wrong field read would call every Pokemon shiny and spend the kept balls: more than 1 in 10 is not real
             (Community Day odds are 1 in 25) -> stop trusting it for this attach */
          if (r.shiny && !SHINYOFF && ST.shiny >= 5 && (ST.shiny + 1) / ST.rep1 > 0.10) {
            SHINYOFF = true; log('SHINY LOOK suspended: ' + (ST.shiny + 1) + ' of ' + ST.rep1 + ' replies said shiny -- the shiny field read must be wrong');
          }
          e.shiny = (r.shiny && !SHINYOFF) ? 1 : 0;
          if (e.shiny && !e.slog) {   /* one line per shiny: what the ball-saver would have done, the odds, the ball it gets */
            e.slog = 1; ST.shiny = (ST.shiny || 0) + 1;
            log('SHINY ' + e.cls.replace('MapPokemon', '').replace('MapPlacePokemon', '') + ' #' + e.pid + ' odds ' + oddsStr(r.p) +
                (e.peek ? ' -- of a species being left alone, caught anyway' : '') + ' | bag P=' + ITEMC[1] + ' G=' + ITEMC[2] + ' U=' + ITEMC[3] +
                ' -> ball ' + pickBall(e.probs, e.prio, e.mighty, 1));
          }
          if (e.peek && !e.shiny) {
            /* looked: not shiny -> left alone. A Mighty one stays: the look found it, and Mighty Pokemon get their own balls */
            if (!e.mighty && (CFG.skipSp[e.pid] || PEEKONLY)) {   /* the list decides, not the look: a look in flight when
               the shiny read is distrusted (SHINYOFF) stays left alone (review 11-16) */
              if (!wxCatch(e)) { peeked(enc, e.wx !== 0 ? 2 : 1); ballsave(enc, now); continue; }
              e.wxc = e.wx > 0 ? 1 : 2;   /* STARDUST ONLY: weather-boosted, so it pays 1.25x -- caught for that alone (2: its flag did not read) */
            }
            e.peek = 0;   /* the plan keeps its species again, balls came back, a Mighty, or weather-boosted: caught as usual */
          }
          if (e.mighty && !e.mlog) {   /* one line per Mighty: the flag, the odds the server gave per ball, what the bag holds */
            e.mlog = 1; ST.mSeen++; MLAST = now;
            log('MIGHTY ' + e.cls.replace('MapPokemon', '').replace('MapPlacePokemon', '') + ' #' + e.pid + ' flag=' + (r.strong ? 1 : 0) + ' odds ' + oddsStr(r.p) +
                ' | bag Safari=' + ITEMC[7] + ' U=' + ITEMC[3] + ' G=' + ITEMC[2] + ' Razz=' + ITEMC[701] + ' -> ball ' + pickBall(e.probs, e.prio, 1));
          }
        }
        else if (notInRange(e, r.st) && e.opens < 3) { e.st = 'new'; e.retryAt = now + 4000; PEND.push(enc); }
        else if (bagFull(e, r.st)) { HOLD = now + 60000; HOLDWHY = 'Pokemon storage is full'; ST.holds++; log('HOLD 60s: ' + HOLDWHY); e.st = 'new'; e.retryAt = now + 60000; PEND.push(enc); }
        else if (notInRange(e, r.st) || r.st === 0) { log('ENCRETRY ' + e.cls + ' #' + e.pid + ' status=' + r.st + ' (retry in 20 s)'); finish(enc, r.st ? 'notinrange' : 'srverror'); }
        else { log('ENCFAIL ' + e.cls + ' #' + e.pid + ' status=' + r.st); finish(enc, 'enc' + r.st); }
      } else if (e.apple && now - e.tOpen >= 1500) {   /* 700 ms was too early: throws went out before the encounter existed */
        /* APPLE POKEMON: the game answers its encounter from the tappable reply it already holds -- SendEncounterRequest
           sends nothing (traced 2026-09-29: bfni -> SendEncounterRequest, no EncounterProto), so no reply will come.
           Throw with the reveal's catch probabilities. (Waiting gave 26 NORESP in 3 min.) */
        log('APPLEOPEN #' + e.pid + ' enc=' + enc + ' no reply in 1.5 s -- throwing');
        e.probs = AP.probs[enc] || null; e.st = 'ready'; e.due = now + CFG.readyMs;
      } else if (now - e.tOpen > 8000) {
        if (e.opens < 2) { e.st = 'new'; PEND.push(enc); } else { log('NORESP ' + e.cls + ' #' + e.pid + ' (retry in 20 s)'); finish(enc, 'noresp'); }
      }
    } else if (e.st === 'thrown') {
      var res = RES[enc];
      if (res) { delete RES[enc]; outcome(e, enc, res, now); }
      else if (e.apple && now - e.tThrow > 3000) {   /* a dud: nothing was sent. Drop its queue entry, try again in 0.8 s */
        for (var qd = REQQ.length - 1; qd >= 0; qd--) if (REQQ[qd].enc === enc) REQQ.splice(qd, 1);
        e.duds = (e.duds || 0) + 1; ST.appleDuds = (ST.appleDuds || 0) + 1; if (ITEMC[e.ball] >= 0) ITEMC[e.ball]++;
        if (e.duds >= 3) { log('APPLEGONE ' + e.cls + ' #' + e.pid + ' enc=' + enc + ' [apple] 3 duds -- retry in 60 s while it is on the map'); AP.gaveUp[enc] = now + 60000; AP.goneAt[enc] = now; finish(enc, 'appledud'); }
        else { e.st = 'ready'; e.due = now + 800; }
      }
      else if (now - e.tThrow > 10000) { log('NORESULT ' + e.cls + ' #' + e.pid + ' ball=' + e.ball + (e.apple ? ' [apple]' : '') + ' (retry in 20 s)');
        if (e.ball === 7) safariRefused(now, 'got no answer');
        for (var qi = REQQ.length - 1; qi >= 0; qi--) if (REQQ[qi].enc === enc) REQQ.splice(qi, 1);
        finish(enc, 'noresult'); }
    } else if (!holding && (e.st === 'ready' || e.st === 'fed') && now >= e.due) {
      if (appleInflight || (e.apple && inflight > 0)) continue;   /* see APPLE EXCLUSIVITY */
      o = LIVE[enc]; if (!o) continue;   /* not in this tick's list: try again next tick (walk() retires it after 6s) */
      if (CFG.nearWait && !e.tT && closingIn(e, now)) continue;   /* NEAR-WAIT (an A/B arm): see closingIn */
      if (e.st === 'ready') { var b = berryFor(e); if (b) { feed(e, o, b); e.st = 'fed'; e.due = now + BERRY_MS; continue; } }
      if (!throwClear(now)) continue;   /* ONE THROW AT A TIME: this one goes on a later tick */
      throwAt(e, enc, o, now);
    }
  }
  for (var k in RESP) if (now - RESP[k].t > 20000) delete RESP[k];
}

/* ---------------- response hooks (other threads: memory reads only, never a game call) ---------------- */
function readProbs(cp) {
  try {
    if (!cp || cp.isNull()) return null;
    var bR = cp.add(0x10).readPointer(), pR = cp.add(0x18).readPointer(); if (bR.isNull() || pR.isNull()) return null;
    var bA = bR.add(0x10).readPointer(), bC = bR.add(0x18).readS32(), pA = pR.add(0x10).readPointer(), pC = pR.add(0x18).readS32();
    if (bC !== pC || bC <= 0 || bC > 8) return null;
    var m = {};
    for (var i = 0; i < bC; i++) { var b = bA.add(0x20 + i * 4).readS32(), p = pA.add(0x20 + i * 4).readFloat(); if (b < 1 || b > 10 || !(p >= 0 && p <= 1)) return null; m[b] = p; }
    return m;
  } catch (e) { return null; }
}
function repInts(rf) {   /* RepeatedField<int>: array @0x10, count @0x18, data @+0x20 */
  try { if (!rf || rf.isNull()) return 0; var a = rf.add(0x10).readPointer(), c = rf.add(0x18).readS32(), t = 0;
        if (a.isNull() || c < 0 || c > 64) return 0; for (var i = 0; i < c; i++) t += a.add(0x20 + i * 4).readS32(); return t; } catch (e) { return 0; }
}
function lootTotal(lp) {
  try { if (!lp || lp.isNull()) return 0; var rf = lp.add(0x10).readPointer(); if (!rf || rf.isNull()) return 0;
        var cnt = rf.add(0x18).readS32(), arr = rf.add(0x10).readPointer(); if (cnt < 0 || cnt > 300 || arr.isNull()) return 0;
        var t = 0; for (var i = 0; i < cnt; i++) { var it = arr.add(0x20 + i * 8).readPointer(); if (!it.isNull()) { var c = it.add(0x10).readS32(); if (c > 0 && c < 10000) t += c; } } return t; } catch (e) { return 0; }
}
var LASTNW = {t: 0, sig: ''}, LASTREQ = {enc: '', t: 0}, LASTRES = {sig: '', t: 0};
function strongOf(pk) {   /* PokemonProto -> PokemonDisplayProto.IsStrongPokemon: the game's Mighty flag (any thread: memory reads) */
  try {
    if (!(OFF.pkDisp >= 0) || !(OFF.dStrong >= 0) || !pk || pk.isNull()) return 0;
    var d = pk.add(OFF.pkDisp).readPointer(); return (!d.isNull() && d.add(OFF.dStrong).readU8()) ? 1 : 0;
  } catch (e) { return 0; }
}
function shinyOf(pk) {   /* PokemonProto -> PokemonDisplayProto.Shiny: the encounter reply tells it, the map never does */
  try {
    if (!(OFF.pkDisp >= 0) || !(OFF.dShiny >= 0) || !pk || pk.isNull()) return 0;
    var d = pk.add(OFF.pkDisp).readPointer(); return (!d.isNull() && d.add(OFF.dShiny).readU8()) ? 1 : 0;
  } catch (e) { return 0; }
}
/* WEATHER BOOST (Benny 2026-11-18, STARDUST ONLY: "yes include weather boosted too"): the same display object carries
   PokemonDisplayProto.WeatherBoostedCondition -- the weather that boosts THIS spawn, 0 = not boosted. The spawn's own
   word, never a weather + type table. -1 = not readable (field not found, no display). The server pays a boosted catch
   +25%; Python holds every catch's flag against its award (wx_seen) before the flag may decide anything. */
function wxOf(pk) {
  try {
    if (!(OFF.pkDisp >= 0) || !(OFF.dWx >= 0) || !pk || pk.isNull()) return -1;
    var d = pk.add(OFF.pkDisp).readPointer(); if (d.isNull()) return -1;
    var v = d.add(OFF.dWx).readS32(); return (v >= 0 && v <= 15) ? v : -1;   /* GameplayWeatherProto.WeatherCondition: 0-7 today */
  } catch (e) { return -1; }
}
/* STARDUST ONLY counts a weather-boosted spawn as paying 1.25x: CFG.skipWx (sent only while that mode is applied; an
   empty list = applied, every boosted spawn is caught) = the species left alone EVEN WHEN boosted. A flag that does not
   read on this reply (-1) counts as boosted: never "skip and hope". With no ball to spend at all (PEEKONLY) a boosted one
   is left too: only a shiny or a Mighty goes under the floors. */
function wxCatch(e) { return !!CFG.skipWx && e.wx !== 0 && !PEEKONLY && !CFG.skipWx[e.pid]; }
/* a Mighty answered an encounter (any thread: no game call). Starts / extends THE MIGHTY RESERVE. A reply to an open
   that is not the catcher's gets its line here (the catcher's own get theirs, with the ball chosen, in catchTick):
   with Auto-Catch off that is how the odds stay visible. Live 11-15 15:09-15:12, 4 Mighty (Incense and Wild): each
   answered such an open ~1 s before the catcher's own -- who sent it is NOT known (a tap, or Pokemod reading the
   spawn's stats), so the line does not say "by hand". No line when the catcher already tracks that species. */
function mightySeen(enc, r, cls, pid) {
  MLAST = r.t;
  if (enc && E[enc]) return;
  for (var k in E) if (E[k].pid === pid) return;
  log('MIGHTY ' + cls + ' #' + pid + ' (not opened by the catcher) flag=' + (r.strong ? 1 : 0) + ' odds ' + oddsStr(r.p) + ' | bag Safari=' + ITEMC[7] + ' U=' + ITEMC[3] + ' G=' + ITEMC[2]);
}
function onEncounterOut(s) {   /* EncounterOutProto: status @0x1c, WildPokemon @0x10 -> encounterId @0x10, probs @0x20 */
  var pk = s.add(0x10).readPointer(); if (pk.isNull()) return;
  var ev = pk.add(0x10).readU64(); if (ev.compare(uint64(0)) === 0) return;
  var est = s.add(0x1c).readS32(); if (est === 0) return;   /* status not set yet: a half-filled object */
  var wp = OFF.wPk >= 0 ? pk.add(OFF.wPk).readPointer() : NULL, r = {st: est, p: readProbs(s.add(0x20).readPointer()), t: Date.now(), strong: strongOf(wp), shiny: shinyOf(wp), wx: wxOf(wp)};
  RESP[ev.toString()] = r;
  if (est === 1 && mightyOf(r, 0)) mightySeen(ev.toString(), r, 'Wild', (OFF.pkId >= 0 && !wp.isNull()) ? wp.add(OFF.pkId).readS32() : 0);
  return true;
  /* (a non-wild class answered through the standard proto: its queued entry is dropped at the next non-wild reply) */
}
/* Non-wild replies (incense, lure, DayNight / PowerUp / NaturalArt POIs, PokeStop incidents, daily, station...) carry no
   encounter id. Match by SPECIES to the oldest pending open, then by age. One unanswered type used to sit at the head
   of a single FIFO and shift every later reply onto the wrong Pokemon. Offsets come from each proto's own field names. */
var NWOFF = {};   /* proto class name -> {res, pk, cp} */
function onOtherEncounterOut(s, pn) {
  var o = NWOFF[pn] || {res: 0x10, pk: -1, cp: 0x20}, now = Date.now();
  var st = s.add(o.res).readS32(), p = readProbs(s.add(o.cp).readPointer()), sp = -1, strong = 0, shiny = 0, wx = -1;
  if (o.pk >= 0 && OFF.pkId >= 0) { try { var pk = s.add(o.pk).readPointer(); if (!pk.isNull()) { sp = pk.add(OFF.pkId).readS32(); strong = strongOf(pk); shiny = shinyOf(pk); wx = wxOf(pk); } } catch (e) {} }
  var sig = pn + '|' + st + '|' + sp + '|' + shiny + '|' + JSON.stringify(p);
  if (sig === LASTNW.sig && now - LASTNW.t < 300) return;   /* same reply through a second MergeFrom overload */
  LASTNW = {sig: sig, t: now};
  var i, best = -1;
  for (i = NWQ.length - 1; i >= 0; i--) { var q = NWQ[i], e = E[q.enc]; if (now - q.t > 10000 || !e || e.st !== 'open' || RESP[q.enc]) NWQ.splice(i, 1); }
  for (i = 0; i < NWQ.length && best < 0; i++) if (sp > 0 && E[NWQ[i].enc].pid === sp) best = i;
  /* species unknown -> the oldest open. A KNOWN species no open of ours matches = someone else's encounter (a tap,
     Pokemod reading stats): handing it to another open gave that one wrong odds -- and with SHINY LOOK a wrong shininess */
  if (best < 0 && NWQ.length && sp <= 0) best = 0;
  var nr = {st: st, p: p, t: now, strong: strong, sp: sp, shiny: shiny, wx: wx};
  if (st === 1 && mightyOf(nr, sp)) mightySeen(best >= 0 ? NWQ[best].enc : '', nr, pn.replace('EncounterOutProto', ''), sp);
  if (best >= 0) { RESP[NWQ[best].enc] = nr; NWQ.splice(best, 1); }
  return true;
}
function onCatchReq(s) {   /* CatchPokemonProto: encounterId @0x10 (ours and manual throws, in send order) */
  var enc = s.add(0x10).readU64().toString(), now = Date.now();
  if (enc === LASTREQ.enc && now - LASTREQ.t < 500) return;   /* WriteTo + _InternalSerialize of the same request */
  LASTREQ = {enc: enc, t: now};
  var mine = E[enc] && (E[enc].st === 'thrown' || E[enc].st === 'fed' || E[enc].st === 'ready');
  if (!mine) { REQQ.push({enc: enc, t: now}); if (REQQ.length > 50) REQQ.shift(); }   /* a manual throw */
  else reqSeen(enc);   /* a probe: counts, changes nothing */
  if (CFG.perfect) {   /* Perfect Throw for MANUAL throws: the server scores the throw from these fields */
    s.add(0x20).writeDouble(1.90 + Math.random() * 0.08);   /* normalized_reticle_size -> Excellent */
    s.add(0x30).writeU8(1);                                  /* hit_pokemon */
    s.add(0x38).writeDouble(1.0);                            /* spin_modifier -> curveball */
    s.add(0x40).writeDouble(1.0);                            /* normalized_hit_position */
  }
}
function onCatchOut(s) {
  var st = s.add(OFF.cStatus).readS32(), cid = s.add(OFF.cCaptured).readU64().toString(), now = Date.now();
  var aw = OFF.cAward >= 0 ? s.add(OFF.cAward).readPointer() : NULL;
  var r = {st: st, dust: 0, candy: 0, xp: 0, t: now};
  if (!aw.isNull()) {
    if (OFF.aDust >= 0) r.dust = repInts(aw.add(OFF.aDust).readPointer());
    if (OFF.aCandy >= 0) r.candy = repInts(aw.add(OFF.aCandy).readPointer());
    if (OFF.aXp >= 0) r.xp = repInts(aw.add(OFF.aXp).readPointer());
  }
  var sig = st + '|' + cid + '|' + r.dust + '|' + r.xp;
  if (st === 0 && cid === '0' && r.xp === 0) return;            /* empty object (second MergeFrom pass) */
  if (sig === LASTRES.sig && now - LASTRES.t < 300) return;
  LASTRES = {sig: sig, t: now};
  while (REQQ.length && now - REQQ[0].t > 15000) REQQ.shift();
  /* skip our own entries that are already finished: a throw that sent no request (an apple Pokemon thrown too early) left
     its entry at the head, stole the NEXT result, and that throw went NORESULT (1 in 77 min -> 8 in 3 min, 2026-09-29) */
  while (REQQ.length && E[REQQ[0].enc] === undefined && DONE[REQQ[0].enc]) REQQ.shift();
  while (REQQ.length && E[REQQ[0].enc] && E[REQQ[0].enc].st !== 'thrown') REQQ.shift();
  var q = REQQ.shift(); if (!q) return;
  if (E[q.enc] && E[q.enc].st === 'thrown') RES[q.enc] = r;
  else { ST.manual++; if (st === 1) { ST.dust += r.dust; ST.candy += r.candy; ST.xp += r.xp; } }
  replyDex(s, st, q.enc, now);
  return true;
}
/* REPLY SPECIES PROBE (2026-11-18) -- it MEASURES and changes nothing. A catch reply is handed to the throw at the head
   of REQQ (send order). In the first live hour at ~22 catches a minute, 32 of 818 normal-level catches carried another
   catch's award, 24 of them inside ten minutes: with two or three throws in the air the replies do not come back in
   that order. Could the reply itself say whose it is? CatchPokemonOutProto.DisplayPokedexId, counted per CAUGHT reply
   of one of our own throws:
     head   it names the species of the throw it was handed to
     other  it names another species, and a throw of THAT species is in the air: a crossing the field would undo
     none   it names a species no throw in the air has (a Ditto, or a field that does not mean what its name says)
     unset  the field is empty
   FIRST ANSWER (19:47, 22 catches): unset 21, head 1 -- the reply does not name its species. So two more counts:
     disp   caught replies that carry a PokemonDisplay object (a form would tell most species apart), of all counted
     req    our own throws whose REQUEST the game wrote while their queue entry existed, in the queue's order (in) or
            ahead of an older one (out: the queue order is then not the send order); none = written before the entry
            existed, that is inside TryCapture itself, where the two orders cannot differ
   One REPLYDEX line a minute after the first counted reply, then one every 5 minutes; the first 5 replies that DO
   name a species say which. A failure in here is counted (err) and never reaches the catch. */
var RDEX = {head: 0, other: 0, none: 0, unset: 0, err: 0, next: 0, nofield: false, disp: 0, nodisp: 0, reqIn: 0, reqOut: 0, reqNone: 0, seq: 0, said: 0};
function reqSeen(enc) {   /* the game is writing the request of one of OUR throws */
  try {
    var i, first = -1, at = -1;
    for (i = 0; i < REQQ.length; i++) { if (REQQ[i].ser) continue; if (first < 0) first = i; if (REQQ[i].enc === enc) { at = i; break; } }
    if (at < 0) { RDEX.reqNone++; return; }
    REQQ[at].ser = ++RDEX.seq;
    if (at === first) RDEX.reqIn++; else RDEX.reqOut++;
  } catch (x) { RDEX.err++; }
}
function replyDex(s, st, enc, now) {
  try {
    var e = E[enc], rd, k, hit = 0;
    if (st !== 1 || !e) return;
    if (!(OFF.cDex >= 0)) {
      if (!RDEX.nofield) { RDEX.nofield = true; log('REPLYDEX off: CatchPokemonOutProto.DisplayPokedexId was not found in this game version'); }
      return;
    }
    rd = s.add(OFF.cDex).readS32();
    if (!(rd > 0 && rd < 100000)) RDEX.unset++;
    else {
      if (e.pid === rd) RDEX.head++;
      else { for (k in E) if (k !== enc && E[k].st === 'thrown' && E[k].pid === rd) hit++; if (hit) RDEX.other++; else RDEX.none++; }
      if (RDEX.said < 5) { RDEX.said++; log('REPLYDEX set: the reply names #' + rd + ', it was handed to a throw at #' + e.pid); }
    }
    if (OFF.cDisp >= 0) { if (s.add(OFF.cDisp).readPointer().isNull()) RDEX.nodisp++; else RDEX.disp++; }
    if (!RDEX.next) RDEX.next = now + 60000;
    if (now >= RDEX.next) {
      RDEX.next = now + 300000;
      log('REPLYDEX head=' + RDEX.head + ' other=' + RDEX.other + ' none=' + RDEX.none + ' unset=' + RDEX.unset
          + ' disp=' + RDEX.disp + '/' + (RDEX.disp + RDEX.nodisp) + ' req in=' + RDEX.reqIn + ' out=' + RDEX.reqOut + ' none=' + RDEX.reqNone + ' err=' + RDEX.err);
    }
  } catch (x) { RDEX.err++; }
}
function onSpinOut(s) {
  var res = s.add(0x10).readS32(), xp = s.add(0x30).readS32(), now = Date.now();
  var sig = res + '|' + s.add(0x70).readPointer();
  if (res !== 1 && !(sig === LIM.sig && now - LIM.sigT < 400)) {   /* a refusal: count it once (two parse passes) */
    LIM.sig = sig; LIM.sigT = now; LIM.lastSpin = now; LIM.lastRes = res;
    if (res === 2) { if (!LIM.oorStreak) LIM.oorSince = now; LIM.oorStreak++; if (LIM.oorStreak === 6) log('LIMIT spins BLOCKED: the server answered OutOfRange 6 times in a row at stops in range'); }
    if (res === 5) { LIM.daily = now; log('LIMIT spins: daily limit reached (ExceededDailyLimit)'); }
  }
  var items = lootTotal(s.add(0x50).readPointer()) + lootTotal(s.add(0x58).readPointer());
  if (res === 2 && SPIN.lastFid && SPUN[SPIN.lastFid]) SPUN[SPIN.lastFid] = now - 327000;   /* refused: try that stop again in 3 s */
  if (res === 1 && xp <= 0 && items <= 0) return;   /* empty second pass */
  if (res === 1) { var sk = s.toString() + '|' + xp + '|' + items; if (sk === SPINSIG.k && now - SPINSIG.t < 400) return; SPINSIG = {k: sk, t: now}; }
  if (res === 1) { SPIN.ok++; if (xp > 0 && xp < 100000) SPIN.xp += xp; SPIN.items += items;
    if (LIM.oorStreak >= 2) log('LIMIT spins OK again after ' + LIM.oorStreak + ' refusals'); LIM.oorStreak = 0; LIM.lastOk = now; LIM.lastSpin = now; LIM.lastRes = 1; }
  else bump(SPIN.fail, 'res' + res);
  return true;
}
/* REPLY HOOKS. The game parses a reply through MergeFrom OR through an obfuscated 1-argument method (Google.Protobuf's
   InternalMergeFrom, renamed), and which one it uses changes between game launches and even mid-session. With MergeFrom
   alone hooked the catcher opened encounters and never heard an answer: NORESP, 0 catches while switched on -- 10
   stretches 2026-10-29..11-10 (one of 126 min); on 11-10 13:37-13:50 the server counted the encounters the catcher never
   saw answered. So every 1-argument method but these is hooked, the same as the apple reply and PlayerStatsProto.
   VIA counts which method delivered each kind of reply (the MINUTE line prints it). cb returns true for a reply it used. */
var VIA = {};
function hookParse(klass, tag, cb) {
  var h = il(), it = Memory.alloc(PS); it.writePointer(NULL); var m, n = 0;
  while ((m = h.methods(klass, it)) && !m.isNull()) {
    if (h.paramCount(m) !== 1) continue;
    var nm = cstr(h.methodName(m));
    if (['WriteTo', 'Equals', '.ctor', 'CalculateSize'].indexOf(nm) >= 0 || nm.indexOf('set_') === 0) continue;
    var code = m.readPointer(); if (code.isNull()) continue;
    (function (name) {
      Interceptor.attach(code, {onEnter: function (a) { this.s = a[0]; },
        onLeave: function () { try { if (this.s && !this.s.isNull() && cb(this.s) === true) bump(VIA, tag + ':' + name); } catch (e) { ST.errs++; } }});
    })(nm);
    n++;
  }
  return n;
}
function hookAll(klass, names, argc, onEnter, onLeave) {
  var h = il(), it = Memory.alloc(PS); it.writePointer(NULL); var m, n = 0;
  while ((m = h.methods(klass, it)) && !m.isNull()) {
    if (names.indexOf(cstr(h.methodName(m))) < 0) continue;
    if (argc >= 0 && h.paramCount(m) !== argc) continue;
    var code = m.readPointer(); if (code.isNull()) continue;
    Interceptor.attach(code, onLeave ? {
      onEnter: function (a) { this.s = a[0]; },
      onLeave: function () { try { if (this.s && !this.s.isNull()) onLeave(this.s); } catch (e) { ST.errs++; } }
    } : {onEnter: function (a) { try { if (!a[0].isNull()) onEnter(a[0]); } catch (e) { ST.errs++; } }});
    n++;
  }
  return n;
}

/* ---------------- spinning ---------------- */
function fortId(ps) {
  var fd = call(method(ps, 'get_FortData', 0), ps, []); if (!fd || fd.isNull()) return null;
  var idp = fd.add(0x10).readPointer(); if (idp.isNull()) return null;
  var len = idp.add(0x10).readS32(); return (len > 0 && len < 200) ? idp.add(0x14).readUtf16String(len) : null;
}
function spinMethodIn(k) {   /* the spin: a 0-argument method returning FortSearchOutProto, with code, on the class or a parent */
  var h = il(), kk = k, d = 0;
  while (kk && !kk.isNull() && d++ < 6) {
    var it = Memory.alloc(PS); it.writePointer(NULL); var m;
    while ((m = h.methods(kk, it)) && !m.isNull()) {
      if (h.paramCount(m) !== 0 || cstr(h.typeName(h.retType(m))).indexOf('FortSearchOutProto') < 0) continue;
      if (!m.readPointer().isNull()) return m;              /* (an abstract one has no code to run) */
    }
    kk = h.parent(kk);
  }
  return null;
}
function spinMethodOf(spinner) {   /* resolved by SIGNATURE: obfuscated names change every app update */
  var h = il(), k = h.objClass(spinner), key = k.toString(); if (SPINM[key] !== undefined) return SPINM[key];
  SPINM[key] = spinMethodIn(k); return SPINM[key];
}
function objOk(v) {   /* v looks like a live managed object: its class pointer and the class's name read fine. JS reads only:
                         a bad pointer throws HERE, never inside the game's code (native calls here propagate a fault) */
  try {
    if (!v || v.isNull()) return false;
    var k = v.readPointer(); if (k.isNull()) return false;
    var n = k.add(16).readPointer(); return !n.isNull() && n.readCString().length > 0;   /* Il2CppClass: image, gc_desc, name */
  } catch (e) { return false; }
}
function refFieldWithSpin(k, base, hdr) {   /* a reference field of class k, read at base + (its offset - hdr), whose value has the spin
                                               method: that offset - hdr, or -1. hdr = 16 for a struct held inline (a value type's
                                               field offsets count the boxed object's 16-byte header) */
  var h = il(), kk = k, d = 0;
  while (kk && !kk.isNull() && d++ < 4) {
    var it = Memory.alloc(PS); it.writePointer(NULL); var f;
    while ((f = h.fields(kk, it)) && !f.isNull()) {
      if (h.fieldFlags(f) & 0x10) continue;                 /* static */
      var fk = h.classFromType ? h.classFromType(h.fieldType(f)) : null;
      if (!fk || fk.isNull() || h.isValueType(fk)) continue;   /* a reference only: its value is an object or null */
      var o = h.fieldOffset(f) - hdr; if (o < 0) continue;
      var v; try { v = base.add(o).readPointer(); } catch (e) { continue; }
      if (objOk(v) && spinMethodIn(h.objClass(v))) return o;
    }
    kk = h.parent(kk);
  }
  return -1;
}
function fieldList(k) {   /* "name:type@offset" of a class's instance fields, for the log */
  var h = il(), o = [], it = Memory.alloc(PS); it.writePointer(NULL); var f;
  while ((f = h.fields(k, it)) && !f.isNull()) { if (h.fieldFlags(f) & 0x10) continue; o.push(cstr(h.fieldName(f)) + ':' + cstr(h.typeName(h.fieldType(f))) + '@' + h.fieldOffset(f)); }
  return o.join(', ') + (h.isValueType(k) ? ' (a struct)' : ' (a class)');
}
function spinnerPath(inter) {   /* how to reach the spinner from the interactive mode, per class: [offset, offset inside the
                                   wrapper or -1], or null. Up to 0.435 a field ItemSpinner held it. Game 0.437.0 (2026-11-19
                                   02:20): the field is itemSpinner, a Niantic.Zeppelin.Properties.InterfaceProperty around it,
                                   and every spin of ours failed (spinfail noField; Benny: "auto spin on and its skipping
                                   stops"). Not found: tried again a minute later (the NO line is logged once per class) */
  var h = il(), k = h.objClass(inter), key = k.toString(), now = Date.now();
  var c = SPINF[key]; if (c && (c.path || now < c.retry)) return c.path;
  var path = null, how = '', kk = k, d = 0, seen = [], wrap = '';
  while (!path && kk && !kk.isNull() && d++ < 6) {
    var it = Memory.alloc(PS); it.writePointer(NULL); var f;
    while ((f = h.fields(kk, it)) && !f.isNull()) {
      if (h.fieldFlags(f) & 0x10) continue;
      var nm = cstr(h.fieldName(f)), ft = h.fieldType(f), tn = cstr(h.typeName(ft)), off = h.fieldOffset(f);
      if (seen.length < 40) seen.push(nm + ':' + tn + '@' + off);
      if (nm.toLowerCase() !== 'itemspinner') continue;
      var fk = h.classFromType ? h.classFromType(ft) : null; if (!fk || fk.isNull()) continue;
      if (!h.isValueType(fk)) {                             /* a reference: the spinner itself, or a wrapper object around it */
        var v; try { v = inter.add(off).readPointer(); } catch (e) { continue; }
        if (!objOk(v)) continue;
        if (spinMethodIn(h.objClass(v))) { path = [off, -1]; how = nm + ' (' + tn + ')'; break; }
        wrap = fieldList(h.objClass(v));
        var w = refFieldWithSpin(h.objClass(v), v, 0);
        if (w >= 0) { path = [off, w]; how = nm + ' (' + tn + ') -> its field @' + w; break; }
      } else {                                              /* a struct held inline */
        wrap = fieldList(fk);
        var s = refFieldWithSpin(fk, inter.add(off), 16);
        if (s >= 0) { path = [off + s, -1]; how = nm + ' (' + tn + ', inline) -> @' + (off + s); break; }
      }
    }
    kk = h.parent(kk);
  }
  SPINF[key] = {path: path, retry: now + 60000};
  if (path || !c) log(path ? 'SPIN: spinner of ' + cstr(h.className(k)) + ' found: ' + how
                           : 'SPIN: NO spinner on ' + cstr(h.className(k)) + ' -- fields: ' + seen.join(', ')
                             + (wrap ? ' | inside itemSpinner: ' + wrap : ''));
  return path;
}
function spinOne(ps) {
  var inter = call(method(ps, 'StartInteractiveMode', 0), ps, []); if (!inter || inter.isNull()) return 'noInter';
  var done = function (r) { call(method(ps, 'CompleteInteractiveMode', 0), ps, []); return r; };
  var p = spinnerPath(inter); if (!p) return done('noField');
  var spinner; try { spinner = inter.add(p[0]).readPointer(); if (p[1] >= 0 && objOk(spinner)) spinner = spinner.add(p[1]).readPointer(); } catch (e) { return done('noSpinner'); }
  if (!objOk(spinner)) return done('noSpinner');
  var sm = spinMethodOf(spinner); if (!sm) return done('noSpinMethod');
  call(sm, spinner, []); SPIN.spins++;
  return done('spun');
}
function spinTick(now) {
  if (spinBlocked(now) && now - LIM.lastSpin < 30000) { SPIN.next = LIM.lastSpin + 30000; return; }   /* blocked: probe every 30 s */
  var coll = call(M.activeStops, S.msvc, []);
  var total = 0, inr = 0, cool = 0, did = false;
  each(coll, function (ps) {
    total++;
    if (u8(call(method(ps, 'get_IsPlayerInRange', 0), ps, [])) !== 1) return;
    inr++;
    if (u8(call(method(ps, 'get_IsCoolingDown', 0), ps, [])) === 1) { cool++; return; }
    if (did || u8(call(method(ps, 'get_IsClosed', 0), ps, [])) === 1) return;
    var fid = fortId(ps); if (fid && SPUN[fid] && now - SPUN[fid] < 330000) return;
    var r = spinOne(ps); if (fid) SPUN[fid] = now; SPIN.lastFid = fid; did = true;
    if (r !== 'spun') bump(SPIN.fail, r);
  });
  SPIN.total = total; SPIN.inRange = inr; SPIN.cooling = cool;
  SPIN.next = now + (inr > cool ? 2500 : 6000);
}

/* ---------------- double-tap to move (GPS Joystick does the move; python sends the intent) ---------------- */
var TAP = {t: 0, x: 0, y: 0, cool: 0}, MBD = null, MPOS = null, CAMMAIN = null;
function screenToLatLng(x, y) {
  if (S.avatar.isNull() || !K.Camera) return null;
  if (!CAMMAIN) CAMMAIN = methodOf(K.Camera, 'get_main', 0);
  var cam = call(CAMMAIN, NULL, []); if (!cam || cam.isNull()) return null;
  var v = Memory.alloc(12); v.writeFloat(x); v.add(4).writeFloat(y); v.add(8).writeFloat(0);
  var ray = call(method(cam, 'ScreenPointToRay', 1), cam, [v]); if (!ray) return null;
  var oy = ray.add(0x14).readFloat(), dy = ray.add(0x20).readFloat();
  if (!isFinite(dy) || Math.abs(dy) < 1e-6) return null;
  var t = -oy / dy; if (!isFinite(t) || t < 0 || t > 100000) return null;
  var w = Memory.alloc(12); w.writeFloat(ray.add(0x10).readFloat() + ray.add(0x1c).readFloat() * t); w.add(4).writeFloat(0); w.add(8).writeFloat(ray.add(0x18).readFloat() + ray.add(0x24).readFloat() * t);
  var rnd = S.avatar.add(0x130).readPointer(); if (rnd.isNull()) return null;
  var r = call(method(rnd, 'GetWorldLocation', 1), rnd, [w]); if (!r) return null;
  var lat = r.add(0x10).readDouble(), lng = r.add(0x18).readDouble();
  return (isFinite(lat) && isFinite(lng) && Math.abs(lat) <= 90 && Math.abs(lng) <= 180) ? {lat: lat, lng: lng} : null;
}
function tapTick() {
  if (!K.Input) return;
  if (!MBD) { MBD = methodOf(K.Input, 'GetMouseButtonDown', 1); MPOS = methodOf(K.Input, 'get_mousePosition', 0); if (!MBD || !MPOS) return; }
  var now = Date.now(); if (now < TAP.cool) return;
  if (u8(call(MBD, NULL, [i32arg(0)])) !== 1) return;
  var mp = call(MPOS, NULL, []); if (!mp) return;
  var x = mp.add(0x10).readFloat(), y = mp.add(0x14).readFloat();
  if (now - TAP.t <= 450 && Math.abs(x - TAP.x) <= 90 && Math.abs(y - TAP.y) <= 90) {
    var ll = screenToLatLng(x, y);
    OUT.tap.push(ll ? 'MOVED ' + ll.lat.toFixed(6) + ' ' + ll.lng.toFixed(6) : 'tap did not convert to a location');
    TAP.cool = now + 800; TAP.t = 0;
  } else { TAP.t = now; TAP.x = x; TAP.y = y; }
}

/* ---------------- apples: event map tappables (TAPPABLE_TYPE_MAPLE around Mossy-lured stops, 2026-09-29) ----------
   Tapped the way a finger does: the controller's own TapGesture handler -- void ?(System.Object, System.EventArgs),
   found by SIGNATURE (its name is obfuscated) -- called on UnityMain with (controller.tapGesture, EventArgs.Empty).
   Tapped() is only a bool query: 5 calls sent 0 requests. The game keeps EXPIRED controllers pooled, so DespawnTimeMs
   is checked on every look. Controllers are learned as the game touches them (Initialize / Refresh / getters), i.e. a
   pointer from ANOTHER tick: each one is re-validated -- klass, despawn, type, distance -- in the tick that taps it.
   A tap gives an apple item or reveals a Pokemon; revealed Pokemon become wild/lure spawns that catchTick() catches.
   Encounter tappables (IsEncounter) are never tapped here. The reply arrives mostly through an obfuscated parse method
   (36 of 38 on 2026-09-29, 'puj'), so every 1-argument parse method is hooked, not just MergeFrom. */
var AP = {ctl: NULL, f: null, gos: [], handler: null, evF: NULL, ev: NULL, int32: NULL, cand: {}, dead: {}, tapped: {}, seen: {},
          /* every type but these: each event brings a new one (Halloween 2026 boxes went untapped under a MAPLE-only list) */
          last: 0, lastTap: 0, skip: {TAPPABLE_TYPE_ROUTE_PIN: 1, TAPPABLE_TYPE_UNSET: 1}, names: {}, inst: null,
          /* SPEED + RANGE (user 2026-09-29: "not picking up the apples as fast as the pokemon"; 697 sightings were skipped as
             >60 m): nearest first, a tap every 0.5 s, and a range LEARNED from the server. Start at 150 m (the game's
             visibleRadiusMeters) and shrink below the first ERROR_NOT_IN_RANGE (status 4), never below the farthest success.
             (09-30: starting at 80 m and growing +10 m per edge success sat at 100 m with no failure ever seen.) */
          maxDist: 150, gap: 500, q: [], retry: {}, okD: 0, failD: 9999,
          goneAt: {}, lastPtr: '', skipped: {},   /* goneAt: enc -> last give-up; skipped: enc -> when we emptied its reveal */
          /* APPLE POKEMON (user: "sometimes an apple is a pokemon you gotta catch"): a reveal leaves the Pokemon on the map as a
             HIDDEN wild (VisibleOnMap 0) that walk() used to skip -- census 'Wild 8/0 hidden=8'. Every revealed encounter id
             (reply to our tap, or an IsEncounter tappable seen on the map) goes here and walk() catches it. */
          revealed: {}, probs: {}, capOff: -1, gaveUp: {},   /* probs: enc -> catch probabilities from the reveal (TappableEncounterProto) */
          rf: {}, loot: -1, liCount: -1, liObj: -1, encPk: -1, pkCp: -1, lastSig: '', lastT: 0,
          st: {taps: 0, replies: 0, items: {}, mons: 0, fails: {}, live: 0, expired: 0}};
var APPLE_IDS = [1151, 1152, 1155];   /* Sweet / Tart / Syrupy Apple (MAPLE_A/B/C); re-read from the live Item enum */
function clsByName(ns, name) {
  var h = il(), imgs = images(), a = Memory.allocUtf8String(ns), b = Memory.allocUtf8String(name);
  for (var k in imgs) { var c = h.classFromName(imgs[k], a, b); if (!c.isNull()) return c; }
  return NULL;
}
function fieldsAll(klass) {   /* own instance fields: name -> {off, tn} */
  var h = il(), it = Memory.alloc(PS), f, out = {}; it.writePointer(NULL);
  while ((f = h.fields(klass, it)) && !f.isNull()) {
    if (h.fieldFlags(f) & 0x10) continue;
    out[cstr(h.fieldName(f))] = {off: h.fieldOffset(f), tn: cstr(h.typeName(h.fieldType(f)))};
  }
  return out;
}
function apNote(p) {   /* hook callback (UnityMain): remember a controller the game just touched */
  var k = p.toString();
  if (AP.dead[k]) { try { if (p.add(AP.f.enc).readU64().toString() === AP.dead[k]) return; } catch (e) { return; } delete AP.dead[k]; }   /* the pool reused it */
  if (!AP.cand[k]) AP.cand[k] = 1;
}
function apRead(o) {   /* same-tick snapshot, or null when it is no longer a DynamicTappableController */
  if (o.readPointer().toString() !== AP.ctl.toString()) return null;
  var tp = o.add(AP.f.type).readPointer(), type = null;
  if (!tp.isNull()) { var n = tp.add(0x10).readS32(); if (n > 0 && n < 64) type = tp.add(0x14).readUtf16String(n); }
  var r = {enc: o.add(AP.f.enc).readU64().toString(), type: type, isEnc: o.add(AP.f.isEnc).readU8() !== 0,
           despawn: o.add(AP.f.despawn).readS64().toNumber(), lat: o.add(AP.f.loc).readDouble(), lng: o.add(AP.f.loc + 8).readDouble(), ready: true};
  for (var i = 0; i < AP.gos.length; i++) if (o.add(AP.gos[i]).readPointer().isNull()) { r.ready = false; break; }
  return r;
}
function meters(a1, o1, a2, o2) {
  var R = 6371008.8, p1 = a1 * Math.PI / 180, p2 = a2 * Math.PI / 180, dl = (o2 - o1) * Math.PI / 180;
  return 2 * R * Math.asin(Math.sqrt(Math.pow(Math.sin((p2 - p1) / 2), 2) + Math.cos(p1) * Math.cos(p2) * Math.pow(Math.sin(dl / 2), 2)));
}
function appleTick(now) {   /* UnityMain, from pump() */
  var me = S.avatar.isNull() ? null : avatarPos(S.avatar), keys = Object.keys(AP.cand), best = null;
  for (var i = 0; i < keys.length; i++) {
    var k = keys[i], o = ptr(k), s = null;
    try { s = apRead(o); } catch (e) { s = null; }
    if (!s) { delete AP.cand[k]; continue; }
    if (s.despawn && s.despawn < now) { delete AP.cand[k]; AP.dead[k] = s.enc; AP.st.expired++; continue; }
    var key = s.enc + ':' + s.isEnc;
    /* A live encounter tappable is a revealed Pokemon still on the map: keep it fresh for walk(). Never tapped -- a tap
       makes the game open its encounter screen (Benny 2026-10-29: "skip the catch sequence"); catchTick opens it instead. */
    if (s.isEnc) { if (!AP.revealed[s.enc]) OUT.revealed.push(s.enc); AP.revealed[s.enc] = now; continue; }
    var want = s.type && !AP.skip[s.type];
    if (want && !AP.seen[key]) { AP.seen[key] = 1; AP.st.live++; }
    if (AP.tapped[key] || s.isEnc || !want || !s.ready || !me) continue;
    if (AP.retry[key] && now < AP.retry[key]) continue;
    var d = meters(me.lat, me.lng, s.lat, s.lng);
    if (!(d <= AP.maxDist)) continue;
    if (!best || d < best.d) best = {o: o, key: key, d: d, enc: s.enc};
  }
  if (best && now - AP.lastTap >= AP.gap) {   /* the nearest apple first */
    if (AP.ev.isNull() && !AP.evF.isNull()) { var box = Memory.alloc(PS); box.writePointer(NULL); il().staticGet(AP.evF, box); AP.ev = box.readPointer(); }
    AP.lastTap = now; delete AP.retry[best.key]; AP.tapped[best.key] = now;
    call(AP.handler, best.o, [best.o.add(AP.f.gesture).readPointer(), AP.ev]);
    AP.st.taps++;
    if (!LASTOK) bump(AP.st.fails, 'tapexc');
    else { AP.q.push({key: best.key, t: now, d: Math.round(best.d), enc: best.enc}); if (AP.q.length > 30) AP.q.shift(); }
  }
  if (Object.keys(AP.tapped).length > 3000) AP.tapped = {};
  if (Object.keys(AP.dead).length > 3000) AP.dead = {};
  if (Object.keys(AP.seen).length > 3000) AP.seen = {};
  if (Object.keys(AP.retry).length > 3000) AP.retry = {};
  for (var gk in GAMEOPEN) if (now - GAMEOPEN[gk] > 3000) delete GAMEOPEN[gk];   /* walk() binds a live one within 0.4 s */
  for (var ge in GOENC) if (now - GOENC[ge] > 60000) delete GOENC[ge];
  for (var rk in AP.revealed) if (now - AP.revealed[rk] > 600000) { delete AP.revealed[rk]; delete AP.probs[rk]; }
  for (var uk in AP.goneAt) if (now - AP.goneAt[uk] > 600000) { delete AP.goneAt[uk]; delete AP.gaveUp[uk]; }
  for (var tk in AP.skipped) if (now - AP.skipped[tk] > 600000) delete AP.skipped[tk];
  if (Object.keys(AP.gaveUp).length > 3000) AP.gaveUp = {};
}
function onTappableOut(s) {   /* ProcessTappableOutProto, any thread: memory reads only */
  var st = s.add(AP.rf.Status).readS32(), now = Date.now(), items = [], sp = -1, cp = -1;
  var rw = s.add(AP.rf.Reward).readPointer();
  if (!rw.isNull() && AP.loot >= 0) {
    var arr = rw.add(0x10).readPointer(), n = rw.add(0x18).readS32();
    for (var i = 0; i < n && i < 10 && !arr.isNull(); i++) {
      var lp = arr.add(0x20 + i * PS).readPointer(); if (lp.isNull()) continue;
      var li = lp.add(AP.loot).readPointer(); if (li.isNull()) continue;
      var la = li.add(0x10).readPointer(), ln = li.add(0x18).readS32();
      for (var j = 0; j < ln && j < 10 && !la.isNull(); j++) {
        var it = la.add(0x20 + j * PS).readPointer(); if (it.isNull()) continue;
        var cnt = AP.liCount >= 0 ? it.add(AP.liCount).readS32() : 1, ob = AP.liObj >= 0 ? it.add(AP.liObj).readPointer() : NULL, id = -1;
        if (!ob.isNull() && !AP.int32.isNull() && ob.readPointer().toString() === AP.int32.toString()) id = ob.add(0x10).readS32();
        items.push([id, cnt]);
      }
    }
  }
  var en = s.add(AP.rf.Encounter).readPointer();
  if (!en.isNull() && AP.encPk >= 0) {
    var pk = en.add(AP.encPk).readPointer();
    if (!pk.isNull()) { if (OFF.pkId >= 0) sp = pk.add(OFF.pkId).readS32(); if (AP.pkCp >= 0) cp = pk.add(AP.pkCp).readS32(); }
    if (AP.capOff >= 0) var probs = readProbs(en.add(AP.capOff).readPointer());
  }
  if (st === 0 && !items.length && sp < 0) return;   /* an empty pass (the same reply goes through two parse methods) */
  if (apReply(s.toString(), st, items, sp, cp, probs, now) && AP.rf.encOk) s.add(AP.rf.Encounter).writePointer(NULL);
}
function apReply(sk, st, items, sp, cp, probs, now) {   /* the reply's effect, plain JS (tools/catcher_apple_sim.js runs it) */
  /* The same reply goes through two parse methods: same object, same content -- count it once (a clone of it would be a new
     object within ms, hence the 50 ms). Two TAPS with the same reward are two objects: the old content-only check over
     400 ms merged them (9 logged vs +17 in the bag, 2026-09-30). */
  var sig = st + '|' + JSON.stringify(items) + '|' + sp + '|' + cp;
  if (sig === AP.lastSig && (sk === AP.lastPtr || now - AP.lastT < 50)) { AP.st.dup = (AP.st.dup || 0) + 1; return; }
  AP.lastSig = sig; AP.lastPtr = sk; AP.lastT = now; AP.st.replies++;
  while (AP.q.length && now - AP.q[0].t > 8000) AP.q.shift();
  var q = AP.q.shift();   /* replies come back in send order */
  if (q && st === 1 && q.d > AP.okD) AP.okD = q.d;
  if (q && st === 4) { AP.failD = Math.min(AP.failD, q.d); AP.maxDist = Math.max(30, AP.okD, Math.min(AP.maxDist, q.d - 5)); delete AP.tapped[q.key]; AP.retry[q.key] = now + 3000; }
  if (st !== 1) { bump(AP.st.fails, 'status' + st); log('APPLEFAIL status=' + st + (st === 4 ? ' (not in range at ' + (q ? q.d : '?') + ' m -> range ' + AP.maxDist + ' m, retry when closer)' : st === 2 ? ' (not found)' : '')); return; }
  items.forEach(function (x) { var nm = AP.names[x[0]] || ('item ' + x[0]); AP.st.items[nm] = (AP.st.items[nm] || 0) + x[1]; log('APPLE +' + x[1] + ' ' + nm); });
  if (sp >= 0) { AP.st.mons++; log('APPLE revealed #' + sp + (cp >= 0 ? ' CP' + cp : '') + (q ? ' enc=' + q.enc : '') + ' -- catching it'); }
  if (!(sp >= 0 && q)) return false;
  AP.revealed[q.enc] = now; OUT.revealed.push(q.enc); if (probs) AP.probs[q.enc] = probs;
  /* NO ENCOUNTER SCREEN (Benny 2026-10-29: "just reveal the pokemon, skip the catch sequence, ... let the autocatcher do
     its job, but do get the items"). true = the caller empties this reply's Encounter, so the game handles it like an
     items-only box: no reveal, no encounter screen; catchTick opens the Pokemon itself. The game's own screen after 2-3
     reveals in a row went with 5 PoGo deaths on 10-29 (UnityMain, uncaught Il2CppExceptionWrapper, 1-3 s after them).
     The reply's next parse pass (or a clone) then reads the same items without the Pokemon: the same reply. */
  AP.skipped[q.enc] = now; AP.st.skipped = (AP.st.skipped || 0) + 1;
  AP.lastSig = st + '|' + JSON.stringify(items) + '|-1|-1';
  return true;
}
function appleInstall() {   /* RPC thread: metadata + hooks only */
  var h = il();
  AP.ctl = clsByName('', 'DynamicTappableController'); if (AP.ctl.isNull()) return 'no DynamicTappableController';
  var F = fieldsAll(AP.ctl), need = {enc: '<EncounterId>k__BackingField', type: '<TypeKey>k__BackingField', isEnc: '<IsEncounter>k__BackingField',
    despawn: '<DespawnTimeMs>k__BackingField', loc: '<Location>k__BackingField', gesture: 'tapGesture'};
  AP.f = {};
  for (var k in need) { if (!F[need[k]]) return 'no field ' + need[k]; AP.f[k] = F[need[k]].off; }
  if (F[need.loc].tn !== 'Niantic.LatLng') return 'Location is ' + F[need.loc].tn;
  AP.gos = Object.keys(F).filter(function (n) { return F[n].tn === 'UnityEngine.GameObject'; }).map(function (n) { return F[n].off; });
  var it = Memory.alloc(PS), m; it.writePointer(NULL);
  while ((m = h.methods(AP.ctl, it)) && !m.isNull()) {
    if (h.paramCount(m) !== 2) continue;
    if (cstr(h.typeName(h.param(m, 0))) === 'System.Object' && cstr(h.typeName(h.param(m, 1))) === 'System.EventArgs' &&
        cstr(h.typeName(h.retType(m))) === 'System.Void') { AP.handler = m; break; }
  }
  if (!AP.handler) return 'no tap handler';
  var ea = clsByName('System', 'EventArgs'); if (!ea.isNull()) AP.evF = h.fieldFromName(ea, Memory.allocUtf8String('Empty'));
  AP.int32 = clsByName('System', 'Int32');
  var ie = clsByName('Holoholo.Rpc', 'Item'), nice = {A: 'Sweet Apple', B: 'Tart Apple', C: 'Syrupy Apple'}, ids = [], fe;
  if (!ie.isNull()) {
    it.writePointer(NULL);
    while ((fe = h.fields(ie, it)) && !fe.isNull()) {
      var mm = /EvolutionStoneMaple([ABC])$/.exec(cstr(h.fieldName(fe))); if (!mm || !(h.fieldFlags(fe) & 0x10)) continue;
      var vb = Memory.alloc(8); vb.writeS64(0); h.staticGet(fe, vb); AP.names[vb.readS32()] = nice[mm[1]]; ids.push(vb.readS32());
    }
  }
  if (ids.length) APPLE_IDS = ids; else AP.names = {1151: 'Sweet Apple', 1152: 'Tart Apple', 1155: 'Syrupy Apple'};
  var reg = hookAll(AP.ctl, ['Initialize', 'Refresh', 'get_Id', 'get_Position', 'get_VisibleOnMap', 'get_TypeKey', 'get_IsEncounter', 'get_DespawnTimeMs'], -1, apNote, null);
  var rsp = clsByName('Holoholo.Rpc', 'ProcessTappableOutProto'), nr = 0;
  if (!rsp.isNull()) {
    var RF = fieldsAll(rsp);
    AP.rf = {Status: RF.Status ? RF.Status.off : 0x10, Reward: RF.Reward ? RF.Reward.off : 0x18, Encounter: RF.Encounter ? RF.Encounter.off : 0x20,
             encOk: !!RF.Encounter && /TappableEncounterProto$/.test(RF.Encounter.tn)};   /* only a field found by name is ever written */
    var lpk = clsByName('Holoholo.Rpc', 'LootProto'); if (!lpk.isNull()) { var LF = fieldsAll(lpk); AP.loot = LF.LootItem ? LF.LootItem.off : 0x10; }
    var lik = clsByName('Holoholo.Rpc', 'LootItemProto');
    if (!lik.isNull()) { var IF = fieldsAll(lik); AP.liCount = IF.Count ? IF.Count.off : -1;
      Object.keys(IF).forEach(function (n) { if (IF[n].tn === 'System.Object') AP.liObj = IF[n].off; }); }
    var tek = clsByName('Holoholo.Rpc', 'TappableEncounterProto');
    if (!tek.isNull()) { var TF = fieldsAll(tek); AP.encPk = TF.Pokemon ? TF.Pokemon.off : -1; AP.capOff = TF.CaptureProbability ? TF.CaptureProbability.off : -1; }
    var pkk = clsByName('Holoholo.Rpc', 'PokemonProto'); if (!pkk.isNull()) { var PF = fieldsAll(pkk); AP.pkCp = PF.cp_ ? PF.cp_.off : (PF.Cp ? PF.Cp.off : -1); }
    /* every 1-argument parse method: the reply mostly comes through an obfuscated one, not MergeFrom */
    it.writePointer(NULL);
    while ((m = h.methods(rsp, it)) && !m.isNull()) {
      if (h.paramCount(m) !== 1) continue;
      var nm = cstr(h.methodName(m)); if (['WriteTo', 'Equals', '.ctor', 'CalculateSize'].indexOf(nm) >= 0) continue;
      var code = m.readPointer(); if (code.isNull()) continue;
      Interceptor.attach(code, {onEnter: function (a) { this.s = a[0]; },
        onLeave: function () { try { if (this.s && !this.s.isNull()) onTappableOut(this.s); } catch (e) { ST.errs++; } }});
      nr++;
    }
  }
  AP.inst = {reg: reg, reply: nr, gos: AP.gos.length, handler: cstr(h.methodName(AP.handler)), items: APPLE_IDS};
  return AP.inst;
}

/* ---------------- the pump: UnityMain, entered from the C gate ~9x/s (every frame while tap-to-move is on) ---- */
function pump(self) {
  try { if (CFG.tap && S.ready) tapTick(); } catch (e) { ST.errs++; }
  var now = Date.now(); if (now - LASTWORK < 100) return; LASTWORK = now;
  try {
    if (S.stale) { if (now >= S.nextLookup) lookup(now, S.stale); if (!S.ready || S.stale) return; }
    if (self && !self.isNull()) {   /* a map camera we did not see right after the lookup = the map was rebuilt */
      var ks = self.toString();
      if (now < CAM.until) CAM.seen[ks] = 1;
      else if (!CAM.seen[ks]) { S.stale = 'the map was rebuilt'; S.nextLookup = 0; log('REFRESH: ' + S.stale); return; }
    }
    if (!CFG.catch || VIS > 0) { QUIET = 45000; if (!CFG.catch) LASTVIS = now; }
    else if (now - LASTVIS >= QUIET) {   /* backstop: nothing seen for a long time -- re-find, then back off */
      S.stale = 'no Pokemon seen for ' + Math.round((now - LASTVIS) / 1000) + ' s'; S.nextLookup = 0;
      QUIET = Math.min(QUIET * 2, 600000); log('REFRESH: ' + S.stale); return;
    }
    if (now - LASTPOLL >= 3000) { LASTPOLL = now; pollCounts(); }
    if (CFG.catch) catchTick(now);
    if (CFG.spin && now >= SPIN.next) spinTick(now);
    if (CFG.apples && AP.handler && now - AP.last >= 200) { AP.last = now; appleTick(now); }
    if (M.reqPlayer && !S.ps.isNull() && now >= LIM.nextAcct) { LIM.nextAcct = now + 3600000; call(M.reqPlayer, S.ps, []); }
  } catch (e) { ST.errs++; log('ERR ' + String(e).slice(0, 120)); }
}

function applyCfg(c) {
  if (!c) return;
  ['catch', 'spin', 'tap', 'perfect', 'apples', 'openMs', 'maxOpen', 'nearWait', 'nearM', 'readyMs', 'throwGapMs', 'thresh', 'ballOrder', 'pinap', 'pinapFloor', 'razz', 'razzFloor', 'razzThresh', 'order', 'mightyP', 'mightyKeep', 'mightyMin', 'peek', 'reserve', 'mightyBalls'].forEach(function (k) { if (c[k] !== undefined) CFG[k] = c[k]; });
  if (c.floors) CFG.floors = {1: c.floors['1'], 2: c.floors['2'], 3: c.floors['3']};
  if (c.legendary) { CFG.legendary = {}; c.legendary.forEach(function (d) { CFG.legendary[d] = 1; }); }
  if (c.priority) { CFG.priority = {}; c.priority.forEach(function (d) { CFG.priority[d] = 1; }); }
  if (c.skipSp) { CFG.skipSp = {}; c.skipSp.forEach(function (d) { CFG.skipSp[d] = 1; }); }
  CFG.skipWx = null;   /* absent = STARDUST ONLY is not applied: weather decides nothing (every config push carries the whole config) */
  if (c.skipWx) { CFG.skipWx = {}; c.skipWx.forEach(function (d) { CFG.skipWx[d] = 1; }); }
  if (c.appleSpecies) { CFG.appleSpecies = {}; c.appleSpecies.forEach(function (d) { CFG.appleSpecies[d] = 1; }); }
  if (GATE) GATE.add(24).writeS64(CFG.tap ? 1 : 0);   /* tap-to-move polls input every frame */
}

rpc.exports = {
  /* RPC thread: metadata lookups + hooks only. No runtime_invoke, no thread attach. */
  install: function (cfg, done, revealed) {
    applyCfg(cfg);
    (done || []).forEach(function (enc) { DONE[enc] = 1; DONEQ.push(enc); });
    (revealed || []).forEach(function (enc) { AP.revealed[enc] = Date.now(); });
    var st = {};
    findClasses(['holo-game.dll'], ['CameraFollowingGround', 'PokeballThrow', 'MapPlaceDirectoryService', 'MapAvatar', 'WildMapPokemon'], K);
    findClasses(['holo-protos.dll', 'holo-game.dll'], ['EncounterOutProto', 'CatchPokemonOutProto', 'CatchPokemonProto', 'FortSearchOutProto',
      'CaptureAwardProto', 'CaptureScoreProto', 'IncenseEncounterOutProto', 'DiskEncounterOutProto', 'DailyEncounterOutProto', 'AttractedPokemonEncounterOutProto',
      'DailyBonusSpawnEncounterOutProto', 'StationPokemonEncounterOutProto'], K);
    findClasses(['UnityEngine.InputLegacyModule.dll', 'UnityEngine.CoreModule.dll'], ['Input', 'Camera'], K);
    /* the item bag: ItemBagImpl by exact name in any assembly (0.435.0: the holo-game.dll scan below found none, while the
       class still answered GetItemCount by name), else the concrete holo-game.dll class with GetItemCount(int) */
    var h = il(), imgs = images(), gi = imgs['holo-game.dll'], ibk = clsByName('Niantic.Holoholo.Internal', 'ItemBagImpl');
    if (!ibk.isNull() && methodOf(ibk, 'GetItemCount', 1)) { K.ItemBag = ibk; st.bag = 'ItemBagImpl'; }
    [/ItemBag/, /Bag|Item|Invent/, /./].forEach(function (re) {   /* by name first; any concrete class if names are obfuscated */
      if (K.ItemBag || !gi) return;
      var cc = h.classCount(gi), gic = Memory.allocUtf8String('GetItemCount'), uie = Memory.allocUtf8String('UseItemForEncounter');
      for (var j = 0; j < cc && !K.ItemBag; j++) {
        var k = h.classAt(gi, j); if (k.isNull()) continue; var nm = cstr(h.className(k));
        if (!re.test(nm) || /^I[A-Z]/.test(nm)) continue;
        if (!h.methodByName(k, gic, 1).isNull() && !h.methodByName(k, uie, 2).isNull()) { K.ItemBag = k; st.bag = nm; }
      }
    });
    var need = ['CameraFollowingGround', 'PokeballThrow', 'MapPlaceDirectoryService', 'ItemBag', 'EncounterOutProto', 'CatchPokemonOutProto', 'CatchPokemonProto'];
    st.missing = need.filter(function (n) { return !K[n]; });
    if (st.missing.length) return st;
    PBT_VT = !!h.isValueType(K.PokeballThrow);
    M.allPokemon = methodOf(K.MapPlaceDirectoryService, 'get_AllPokemon', 0);
    M.activeStops = methodOf(K.MapPlaceDirectoryService, 'get_ActivePokestops', 0);
    M.itemCount = methodOf(K.ItemBag, 'GetItemCount', 1);
    M.useItem = methodOf(K.ItemBag, 'UseItemForEncounter', 2);
    if (!M.useItem) {   /* renamed on an update: the (Item, MapPokemon) method that returns the berry reply */
      var ui = Memory.alloc(PS), um; ui.writePointer(NULL);
      while ((um = h.methods(K.ItemBag, ui)) && !um.isNull())
        if (h.paramCount(um) === 2 && cstr(h.typeName(h.retType(um))).indexOf('UseItemEncounterOutProto') >= 0 &&
            /(^|\.)Item$/.test(cstr(h.typeName(h.param(um, 0)))) && cstr(h.typeName(h.param(um, 1))).indexOf('MapPokemon') >= 0) { M.useItem = um; break; }
    }
    M.avatarLoc = K.MapAvatar ? methodOf(K.MapAvatar, 'get_Location', 0) : null;
    st.missing = ['allPokemon', 'itemCount'].filter(function (n) { return !M[n]; });
    if (st.missing.length) return st;
    st.berries = M.useItem ? cstr(h.methodName(M.useItem)) : 'off (no berry call found)';   /* catching never waits on berries */
    var off1 = function (k, names) { for (var i = 0; i < names.length; i++) { var o = fieldOff(k, names[i]); if (o >= 0) return o; } return -1; };
    OFF.cStatus = off1(K.CatchPokemonOutProto, ['Status', 'status_']); if (OFF.cStatus < 0) OFF.cStatus = 0x10;
    OFF.cCaptured = off1(K.CatchPokemonOutProto, ['CapturedPokemonId', 'capturedPokemonId_']); if (OFF.cCaptured < 0) OFF.cCaptured = 0x20;
    OFF.cAward = off1(K.CatchPokemonOutProto, ['Scores', 'CaptureAward', 'captureAward_']);
    OFF.cDex = off1(K.CatchPokemonOutProto, ['DisplayPokedexId', 'displayPokedexId_']);   /* replyDex(): a probe, read only */
    OFF.cDisp = off1(K.CatchPokemonOutProto, ['PokemonDisplay', 'pokemonDisplay_']);
    var AW = K.CaptureScoreProto || K.CaptureAwardProto;
    OFF.aDust = AW ? off1(AW, ['Stardust', 'stardust_']) : -1;
    OFF.aCandy = AW ? off1(AW, ['Candy', 'candy_']) : -1;
    OFF.aXp = AW ? off1(AW, ['Exp', 'Xp', 'xp_']) : -1;
    var lu = methodOf(K.CameraFollowingGround, 'LateUpdate', 0);
    if (!lu || lu.readPointer().isNull()) { st.missing = ['CameraFollowingGround.LateUpdate']; return st; }
    try { cInit(); } catch (e) { st.missing = ['C module: ' + String(e).slice(0, 120)]; return st; }
    applyCfg(cfg);
    Interceptor.attach(lu.readPointer(), CM);   /* the C gate; it enters pump() ~9x/s */
    st.pump = true;
    st.hooks = {
      enc: hookParse(K.EncounterOutProto, 'enc', onEncounterOut),
      other: 0,
      req: hookAll(K.CatchPokemonProto, ['WriteTo', '_InternalSerialize'], -1, onCatchReq, null),
      res: hookParse(K.CatchPokemonOutProto, 'res', onCatchOut),
      spin: K.FortSearchOutProto ? hookParse(K.FortSearchOutProto, 'spin', onSpinOut) : 0
    };
    /* not map encounters: the wild proto (hooked above), berries, quests, PvP/Rocket rewards, battle flee, debug, queries */
    var skipOut = /^(EncounterOutProto|UseItemEncounterOutProto|QuestEncounterOutProto|LoadedQuestEncounterOutProto|VsSeekerRewardEncounterOutProto|InvasionEncounterOutProto|FleeBattleEncounterOutProto|DebugPokemonEncounterOutProto|Get.*)$/;
    var outs = [], seenOut = {}, allImg = images();
    ['holo-protos.dll', 'holo-game.dll'].forEach(function (iname) {   /* StationPokemonEncounterOutProto lives in holo-game */
      var im = allImg[iname]; if (!im) return; var pc = h.classCount(im);
      for (var q = 0; q < pc; q++) { var kq = h.classAt(im, q); if (kq.isNull()) continue; var nq = cstr(h.className(kq));
        if (/EncounterOutProto$/.test(nq) && !skipOut.test(nq) && !seenOut[nq]) { seenOut[nq] = 1; outs.push([nq, kq]); } }
    });
    var PKP = findClasses(['holo-protos.dll'], ['PokemonProto'], {}).PokemonProto;
    OFF.pkId = PKP ? off1(PKP, ['PokemonId', 'pokemonId_']) : -1;
    /* the Mighty flag: WildPokemonProto.pokemon -> PokemonProto.pokemonDisplay -> PokemonDisplayProto.IsStrongPokemon */
    var MK = findClasses(['holo-protos.dll'], ['PokemonDisplayProto', 'WildPokemonProto'], {});
    var byType = function (k, key, re) { return fieldOffWhere(k, key, function (n, t) { return re.test(t); }); };
    OFF.pkDisp = PKP ? off1(PKP, ['PokemonDisplay', 'pokemonDisplay_']) : -1;
    if (OFF.pkDisp < 0 && PKP) OFF.pkDisp = byType(PKP, 'mdisp', /(^|\.)PokemonDisplayProto$/);
    OFF.dStrong = MK.PokemonDisplayProto ? off1(MK.PokemonDisplayProto, ['IsStrongPokemon', 'isStrongPokemon_']) : -1;
    OFF.dShiny = MK.PokemonDisplayProto ? off1(MK.PokemonDisplayProto, ['Shiny', 'shiny_']) : -1;   /* SHINY LOOK */
    OFF.dWx = MK.PokemonDisplayProto ? off1(MK.PokemonDisplayProto, ['WeatherBoostedCondition', 'weatherBoostedCondition_']) : -1;   /* wxOf */
    OFF.wPk = MK.WildPokemonProto ? off1(MK.WildPokemonProto, ['Pokemon', 'pokemon_']) : -1;
    if (OFF.wPk < 0 && MK.WildPokemonProto) OFF.wPk = byType(MK.WildPokemonProto, 'mwpk', /(^|\.)PokemonProto$/);
    st.mighty = {wildPokemon: OFF.wPk, display: OFF.pkDisp, flag: OFF.dStrong, shiny: OFF.dShiny, wx: OFF.dWx};
    st.otherTypes = [];
    outs.forEach(function (x) {
      var nm = x[0], kl = x[1];
      NWOFF[nm] = {res: off1(kl, ['Result', 'Status', 'result_', 'status_']), pk: off1(kl, ['Pokemon', 'PokemonData', 'pokemon_', 'pokemonData_']),
                   cp: off1(kl, ['CaptureProbability', 'captureProbability_'])};
      if (NWOFF[nm].res < 0) NWOFF[nm].res = 0x10;
      if (NWOFF[nm].cp < 0) NWOFF[nm].cp = 0x20;
      var n = hookParse(kl, 'other', function (sp) { return onOtherEncounterOut(sp, nm); });
      st.hooks.other += n; st.otherTypes.push(nm.replace('EncounterOutProto', '') + (NWOFF[nm].pk < 0 ? '(no pokemon field)' : ''));
    });
    st.award = OFF.cAward >= 0 && OFF.aDust >= 0;
    if (!st.award) {   /* show the real field names so the offsets can be fixed */
      var names = function (k) { var o = [], it = Memory.alloc(PS); it.writePointer(NULL); var f; while ((f = h.fields(k, it)) && !f.isNull()) o.push(cstr(h.fieldName(f)) + '@' + h.fieldOffset(f)); return o.join(','); };
      st.catchOutFields = names(K.CatchPokemonOutProto); st.awardFields = (K.CaptureScoreProto || K.CaptureAwardProto) ? names(K.CaptureScoreProto || K.CaptureAwardProto) : 'no CaptureScoreProto/CaptureAwardProto';
    }
    st.avatar = !!M.avatarLoc; st.tap = !!(K.Input && K.Camera);
    try { st.apples = appleInstall(); } catch (e) { st.apples = 'err ' + String(e).slice(0, 100); }
    try {   /* the GAME opening an encounter itself (apple reveals: ~3 s after the tap reply) */
      var ser = K.WildMapPokemon ? methodOf(K.WildMapPokemon, 'SendEncounterRequest', 0) : null;
      if (ser && !ser.readPointer().isNull()) {
        Interceptor.attach(ser.readPointer(), {onEnter: function (a) { if (!OPENING && !a[0].isNull()) GAMEOPEN[a[0].toString()] = Date.now(); }});
        st.gameOpen = true;
      }
    } catch (e) { st.gameOpen = 'err ' + String(e).slice(0, 60); }
    try {   /* limits: the player service (for GetPlayer) and the server's GetPlayer reply */
      var psk = clsByName('Niantic.Holoholo', 'PlayerService'); K.PlayerService = psk.isNull() ? null : psk;
      M.reqPlayer = K.PlayerService ? methodOf(K.PlayerService, 'RequestPlayerFromServer', 0) : null;
      var gpk = clsByName('Holoholo.Rpc', 'GetPlayerOutProto');
      if (!gpk.isNull()) {
        GPOFF = {}; ['Success', 'Player', 'Banned', 'Warn', 'WasSuspended', 'WarnExpireMs'].forEach(function (n) { GPOFF[n] = fieldOff(gpk, n); });
        var gi2 = Memory.alloc(PS), gm; gi2.writePointer(NULL); st.limits = 0;
        while ((gm = h.methods(gpk, gi2)) && !gm.isNull()) { if (h.paramCount(gm) !== 1) continue; var gn = cstr(h.methodName(gm));
          if (['WriteTo', 'Equals', '.ctor', 'CalculateSize'].indexOf(gn) >= 0) continue; var gc = gm.readPointer(); if (gc.isNull()) continue;
          Interceptor.attach(gc, {onEnter: function (a) { this.s = a[0]; }, onLeave: function () { try { if (this.s && !this.s.isNull()) onGetPlayerOut(this.s); } catch (e) { ST.errs++; } }}); st.limits++; }
      }
    } catch (e) { st.limits = 'err ' + String(e).slice(0, 80); }
    try {   /* the yield check: the server's own catch total (PlayerStatsProto, in every inventory update) */
      var pstk = clsByName('Holoholo.Rpc', 'PlayerStatsProto');
      if (!pstk.isNull()) {
        OFF.nCap = fieldOff(pstk, 'NumPokemonCaptured'); OFF.nEnc = fieldOff(pstk, 'NumPokemonEncountered');
        /* the parse path is an obfuscated 1-arg method (MergeFrom alone never fired, 02:50): every 1-arg method but these,
           the same as GetPlayerOutProto above and tools/cutoff_hunt.py */
        if (OFF.nCap < 0) st.srv = 'no NumPokemonCaptured';
        else { st.srv = 0; var si2 = Memory.alloc(PS); si2.writePointer(NULL); var sm;
          while ((sm = h.methods(pstk, si2)) && !sm.isNull()) { if (h.paramCount(sm) !== 1) continue; var sn = cstr(h.methodName(sm));
            if (['WriteTo', 'Equals', '.ctor', 'CalculateSize'].indexOf(sn) >= 0) continue; var sc2 = sm.readPointer(); if (sc2.isNull()) continue;
            Interceptor.attach(sc2, {onEnter: function (a) { this.s = a[0]; }, onLeave: function () { try { if (this.s && !this.s.isNull()) onPlayerStats(this.s); } catch (e) { ST.errs++; } }}); st.srv++; } }
      }
    } catch (e) { st.srv = 'err ' + String(e).slice(0, 80); }
    return st;
  },
  cfg: function (c) { applyCfg(c); },
  stats: function () {
    return {frame: GATE ? GATE.readS64().toNumber() : 0, ready: S.ready, stale: S.stale, st: ST, census: CENSUS, hidden: HIDLAST, hidNear: HIDNEARLAST, items: ITEMC, vis: VIS, tracked: NE, pend: PEND.length,
            hold: Math.max(0, Math.round((HOLD - Date.now()) / 1000)), holdWhy: HOLDWHY, lastCatchMs: LASTCATCHMS,
            spin: {total: SPIN.total, inRange: SPIN.inRange, cooling: SPIN.cooling, spins: SPIN.spins, ok: SPIN.ok, xp: SPIN.xp, items: SPIN.items, fail: SPIN.fail},
            limit: limitState(Date.now()), srv: SRV, via: VIA, order: CFG.order, openMs: CFG.openMs, mightyOn: mightyAround(),
            apples: AP.inst ? {on: !!CFG.apples, st: AP.st, cand: Object.keys(AP.cand).length, ids: APPLE_IDS, range: AP.maxDist, okD: AP.okD, failD: AP.failD < 9999 ? AP.failD : null} : null};
  },
  drain: function () {
    var o = OUT; OUT = {log: [], done: [], tap: [], revealed: [], led: [], pos: []};
    // The app's session totals follow these every second (tot_note): TOT_KEYS' order, then the frame count (-1 = unread).
    var fr = -1;
    try { fr = GATE ? GATE.readS64().toNumber() : 0; } catch (e) { }
    o.tot = [ST.caught, ST.fled, SPIN.ok, SPIN.xp, SPIN.items, ST.dust, fr];
    return o;
  }
};
"""


def revealed_load():
    try:
        import json
        with open(REVEALED_FILE) as fh:
            m = json.load(fh)
        return [k for k, t in m.items() if time.time() - t < 180]   # older reveals are no longer catchable
    except (OSError, ValueError):
        return []


def revealed_add(ids):
    try:
        import json
        try:
            with open(REVEALED_FILE) as fh:
                m = json.load(fh)
        except (OSError, ValueError):
            m = {}
        now = time.time()
        for k in ids:
            m[k] = now
        m = {k: t for k, t in m.items() if now - t < 1800}
        with open(REVEALED_FILE, "w") as fh:
            json.dump(m, fh)
    except OSError:
        pass


def now_s():
    return time.strftime("%H:%M:%S")


class Log:
    def __init__(self, path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:   # keep the log from growing without bound (it once hit 19 MB)
            if os.path.getsize(path) > 8 * 1024 * 1024:
                os.replace(path, path + ".1")
        except OSError:
            pass
        self.f = open(path, "a", encoding="utf-8")
        self.day = None

    def __call__(self, s):
        # The lines carry a time only. A date line at each start and each new day lets a crash be matched to its day
        # (request 2026-11-15, ask 4); it starts with a time like every other line, so the readers' HH:MM:SS parsing holds.
        day = time.strftime("%Y-%m-%d")
        if day != self.day:
            self.day = day
            self.f.write(f"{now_s()} ===== date {day} =====\n")
        line = f"{now_s()} {s}"
        self.f.write(line + "\n")
        self.f.flush()
        print(line, flush=True)


def flag(name):
    try:
        with open(FLAGS[name]) as fh:
            return fh.read().strip() == "1"
    except OSError:
        return False


def berry_mode():
    """Which berries the berries switch allows: "on" (Pinap and Razz, each as configured), "pinap" or "razz" (only that
    one), "" (none). The file holds 1 / pinap / razz; anything else, or no file, is none."""
    try:
        with open(FLAGS["berries"]) as fh:
            v = fh.read().strip().lower()
    except OSError:
        return ""
    return {"1": "on", "pinap": "pinap", "razz": "razz"}.get(v, "")


def flag_mtime(name):
    """When the app last wrote this switch (any write, same value or not)."""
    try:
        return os.stat(FLAGS[name]).st_mtime_ns
    except OSError:
        return None


def paused_until():
    try:
        with open(PAUSE_FILE) as fh:
            t = int(fh.read().strip() or 0)
        return t if t > time.time() else 0
    except (OSError, ValueError):
        return 0


def wait_while_paused(w):
    t = paused_until()
    if not t:
        return
    w(f"paused for another tool until {time.strftime('%H:%M:%S', time.localtime(t))} -- detached")
    last = time.time()
    while paused_until():
        time.sleep(1)
        if time.time() - last >= 30:   # heartbeat: run_catch.sh restarts a catcher whose log goes silent
            last = time.time()
            w(f"still paused ({int(paused_until() - time.time())}s left)")
    w("pause cleared -- re-attaching")


# The screen watcher's look, run in ONE long-lived root shell (RootShell; request 2026-11-15, ask 5: a su call is a Magisk
# request, logged each time, and once a second they spammed its traces and the toast quota). KNOWN = the pid whose game code
# the last look found loaded (0: none), so its maps are read once, not every 3 s.
#  - The gadget's LISTEN entry on 27047 (0x69A7) in /proc/net/tcp. Read, never connect: a connect-and-hang-up probe hits the
#    gadget's server mid-accept, and it aborts the game ('could not get remote address', gdbus SIGSEGV, 10 crashes 10-27/28).
#  - The game's pid, its oom_score_adj, and whether its game code is loaded (libil2cpp.so in its maps). On 11-14 an attach
#    before that got "libil2cpp.so not loaded" 3 times, and every later attach to that process timed out (ask 1).
#  - Only while the game is the top app (adj 0; behind other apps all night this spares two dumpsys calls a look): the two
#    lines the cull reads (pogo_il2cpp._adb_on_screen), the app Android has resumed on top and the screen's state.
LOOK_CMD = ("grep -m1 ':69A7 00000000:0000 0A' /proc/net/tcp; p=$(pidof -s " + GAME_PKG + ") || exit 0; echo pid=$p; "
            "a=$(cat /proc/$p/oom_score_adj 2>/dev/null); echo adj=$a; "
            "if [ \"$p\" = KNOWN ]; then echo il2cpp=loaded; "
            "else grep -q -m1 libil2cpp.so /proc/$p/maps 2>/dev/null && echo il2cpp=loaded; fi; "
            "[ \"$a\" = 0 ] || exit 0; "
            "dumpsys activity activities 2>/dev/null | grep -m1 -E 'topResumedActivity|ResumedActivity'; "
            "dumpsys power 2>/dev/null | grep -m1 mWakefulness=")


class RootShell:
    """One su for all of the watcher's looks: a root shell kept open, each command run in a subshell of it (so its `exit`
    ends only that subshell) and read up to an end mark. Any failure or a command past its timeout drops the shell (''),
    and the next call starts a new one. Ends with this process: its pipes close, and the shell reads end-of-file."""
    def __init__(self):
        self.p, self.n = None, 0

    def run(self, cmd, timeout=10):
        import select
        try:
            if self.p is None or self.p.poll() is not None:
                self.p = subprocess.Popen(["su"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            self.n += 1
            mark = f"__look_end_{os.getpid()}_{self.n}__".encode()
            self.p.stdin.write(b"( " + cmd.encode() + b" ) </dev/null 2>/dev/null; echo " + mark + b"\n")
            self.p.stdin.flush()
            out, end, fd = b"", time.time() + timeout, self.p.stdout.fileno()
            while mark not in out:
                left = end - time.time()
                if left <= 0 or not select.select([fd], [], [], left)[0]:
                    raise TimeoutError(cmd[:40])
                chunk = os.read(fd, 65536)
                if not chunk:
                    raise EOFError("the root shell ended")
                out += chunk
            return out.split(mark)[0].decode("utf-8", "replace")
        except Exception:
            self.close()
            return ""

    def close(self):
        try:
            self.p.kill()
            self.p.wait(timeout=2)
        except Exception:
            pass
        self.p = None
WATCH = {"look": None, "at": 0.0, "off": 0}   # the last look, when it was made, how many looks in a row had the game off screen


def parse_look(out):
    """{up, pid, code, screen, what} from LOOK_CMD's lines. screen = the game is the app on screen with the screen on; a
    read that failed counts as not on screen (pogo_il2cpp._on_screen's rule). what = what is on screen, for the log."""
    out = out or ""
    pm = re.search(r"^pid=(\d+)", out, re.M)
    am = re.search(r"^adj=(-?\d+)", out, re.M)
    tm = re.search(r"ResumedActivity\S*\s*ActivityRecord\{\S+ \S+ ([\w.]+)/", out)
    if not pm:
        what = "Pokemon GO is not running"
    elif am and am.group(1) != "0":
        what = "Pokemon GO is in the background"
    elif not tm:
        what = "what is on screen could not be read"
    elif tm.group(1) != GAME_PKG:
        what = f"{tm.group(1)} is on screen"
    elif "mWakefulness=Awake" not in out:
        what = "the screen is off"
    else:
        what = "Pokemon GO is on screen"
    return {"up": ":69A7 00000000:0000 0A" in out, "pid": int(pm.group(1)) if pm else None,
            "code": "il2cpp=loaded" in out, "screen": what == "Pokemon GO is on screen", "what": what}


def watch_loop():
    """The screen watcher, a daemon thread: one look every LOOK_S seconds for as long as this process lives. It never writes
    the log: a main thread stuck in a call to the game must stay silent, so that run_catch.sh can still see a hang."""
    sh, known = RootShell(), 0
    while True:
        try:
            lk = parse_look(sh.run(LOOK_CMD.replace("KNOWN", str(known))))
            known = lk["pid"] if lk["code"] and lk["pid"] else 0
            WATCH["off"] = 0 if lk["screen"] else WATCH["off"] + 1
            WATCH["look"], WATCH["at"] = lk, time.time()
        except Exception:
            pass
        time.sleep(LOOK_S)


def look_now():
    """The watcher's last look while it is fresh; None when the watcher is late (its su calls hang or fail)."""
    return WATCH["look"] if time.time() - WATCH["at"] <= 4 * LOOK_S + 10 else None


def attachable(lk):
    return bool(lk) and lk["up"] and lk["code"] and lk["screen"]


def off_screen_why(lk):
    """The app's line while the game is up but not on screen."""
    return (("paused: the screen is off" if lk and lk["what"] == "the screen is off" else "paused: Pokemon GO is not on screen")
            + " -- the catcher attaches again when you are back in the game")


def wait_attachable(w, base):
    """Return True once the game can take an attach: its gadget listens, its game code is loaded, it is ON SCREEN, and our
    last detach is REATTACH_GAP_S old. False = a pause was requested meanwhile (the caller returns, and honours it).
    While it waits: a log line when the reason changes and every 2 min (run_catch.sh restarts a catcher whose log is silent
    240 s while the game is on screen), and the app's line every 30 s (the app calls a line older than 90 s "not reporting")."""
    said, t_log, t_state = None, 0.0, 0.0
    while True:
        lk, now = look_now(), time.time()
        if attachable(lk):
            if now - base.get("detached_at", 0) >= REATTACH_GAP_S:
                if said:
                    w(f"{lk['what']} -- attaching")
                return True
            why = msg = ""   # back on screen: only the re-attach gap is left, a few seconds
        elif not lk:
            why, msg = "starting: checking what is on screen", "waiting: no look at the screen yet (the root call is late)"
        elif not lk["up"]:
            why, msg = "PoGo is not open", "waiting for PoGo..."   # (the log readers know this line: ballsave_go, live_watch)
        elif not lk["code"]:
            why = "starting: Pokemon GO is still loading its game code"
            msg = "waiting: Pokemon GO is still loading its game code (no libil2cpp.so in its memory yet)"
        else:
            why, msg = off_screen_why(lk), f"waiting: {lk['what']} -- attaching once Pokemon GO is on screen"
        if paused_until():
            return False
        if why and why != said:
            w(msg)
            said, t_log, t_state = why, now, now
            state(why)
        elif why and now - t_log >= 120:
            w("still " + msg.replace("...", ""))
            t_log = now
        if why and now - t_state >= 30:
            state(why)
            t_state = now
        time.sleep(1)


def failed_attach(bad, pid):
    """Count one more failed attach to game process pid in bad = {"pid", "n"}; the count for that pid (0: no pid known)."""
    bad["n"] = bad["n"] + 1 if pid and pid == bad["pid"] else 1
    bad["pid"] = pid
    return bad["n"] if pid else 0


def hold_bad_pid(w, pid, n, err):
    """Request 2026-11-15, ask 3: ATTACH_TRIES attaches to one game process failed. One that timed out is a connection the
    gadget may still accept after we hung up -- the abort above -- so stop connecting to this game process until the game
    is started again (a new pid) or closed. Switching Catch in the app tries again at once. Never restarts the game."""
    why = (f"cannot attach to this game start ({n} tries failed) -- the catcher tries again when Pokemon GO is started "
           f"again, or when you switch Catch off and on")
    w(f"!!! {why}; last error: {str(err).splitlines()[0][:100] if str(err) else type(err).__name__} (game pid {pid})")
    state(why)
    t_log = t_state = time.time()
    mt0 = flag_mtime("catch")
    while True:
        time.sleep(1)
        lk = look_now()
        if lk and (not lk["up"] or (lk["pid"] and lk["pid"] != pid)):
            w(f"Pokemon GO was started again (game pid {pid} -> {lk['pid'] or 'none'}) -- attaching again")
            return
        if flag_mtime("catch") != mt0:
            w("Catch was switched in the app -- trying this game start again")
            return
        if time.time() - t_log >= 120:
            w(f"still not attaching to game pid {pid}: it refused {n} attaches")
            t_log = time.time()
        if time.time() - t_state >= 30:
            state(why)
            t_state = time.time()


def su(cmd, timeout=10):
    try:
        return subprocess.run(["su", "-c", cmd], capture_output=True, text=True, timeout=timeout).stdout
    except Exception:
        return ""


def game_pid_age():
    """(pid, seconds since PoGo started) via su -- Termux itself cannot see other apps' /proc."""
    out = su("p=$(pidof -s com.nianticlabs.pokemongo) && echo $p && cut -d' ' -f22 /proc/$p/stat && cut -d' ' -f1 /proc/uptime")
    try:
        pid, start, up = out.split()[:3]
        return int(pid), float(up) - int(start) / os.sysconf("SC_CLK_TCK")
    except ValueError:
        return None, None


def teleport(lat, lng, w):
    """Double-tap-to-move: GPS Joystick owns the mock location, so it does the move (headless service)."""
    before = cur_pos()
    su(f"am start-foreground-service -a theappninjas.gpsjoystick.TELEPORT --ef lat {lat} --ef lng {lng}")
    time.sleep(1.2)
    after = cur_pos()
    w(f"TAP teleported -> {after}" if after and after != before else f"TAP teleport did NOT apply (still {after}, target {lat},{lng})")


def cur_pos():
    m = re.search(r"last location=Location\[gps ([0-9.\-]+),([0-9.\-]+)", su("dumpsys location"))
    return f"{m.group(1)},{m.group(2)}" if m else None


BALLS = {"usable": None, "items": {}}  # Poke + Great + Ultra above their floors, and the bag counts, from the last stats read (10 s)
# the shiny read resolved at attach and not distrusted (else SHINY LOOK opens for nothing); checked = THIS attach's check ran
SHINYFIELD = {"ok": True, "suspended": False, "checked": False}
_BS = {"mtime": None, "plan": None, "note": "off"}
_DUST = {"n": 0, "state": "off", "skip": [], "skipwx": [], "kept": 0, "note": "", "why": "", "said": None, "key": None, "mtime": None, "table": None,
         "twhy": "", "tcheck": 0, "log": []}
# WEATHER BOOST read (wxOf in the JS): found = its field resolved at this attach; b / u / bad = the track record of this game
# version -- boosted catches that paid the +25%, unboosted ones that did not, catches that paid against their flag
WX = {"found": False, "key": "", "b": 0, "u": 0, "hi": 0, "lo": 0, "min": None, "rows": {}, "said": None, "saved": None, "savet": 0, "ver": {}}
WX_NEED = 12   # boosted AND unboosted catches that must agree with the server's pay before the flag may decide anything
DUST_UPD = {"proc": None, "fh": None, "t": 0.0, "st": None, "stt": 0.0}   # the table's updater: its child process, when it was
# last started, and its record (catch_dust.state.json) as last read; later also what it last said (miss, misst, err)
SPIN_WHY = ("spins are being refused", "the daily spin limit")   # why_idle()'s spin parts: logged as NOT SPINNING
SP = {"on": False, "off": False, "since": None, "bare": 0, "last": None}   # last: did the newest catch pay with one
SP_MULTS = (1, 2, 3, 4, 5, 6, 7, 8)   # the event multipliers on catch stardust the pay rule is worked out for (1 = no event)


def sp_bare_odd(values):
    """The awards WITHOUT a Star Piece that are NOT a multiple of 25, for these species stardust values (the table's).
    The server's pay, held against 29,623 real catches (2026-11-18; it explains 29,495 of them, the others carry
    another catch's award or a first-catch bonus), n = species stardust x event multiplier:
      without a Star Piece   n + 25 + a quarter of n when weather-boosted, the quarter cut to a whole number
      with one               each of the three parts x 1.5, EACH cut to a whole number (25 -> 37)
    So 125 / 150 on a plain day, 225 / 275 in a 2x event; with a Star Piece 187 / 224 (not 225) and 337 / 412.
    A quarter that is not whole happens at 750 and 950 with an odd multiplier: 962, 1212, 2837, 3587 ...
    An award that some species also pays WITH a Star Piece is left out (none today: the table may change)."""
    bare, star = set(), set()
    for t in set(values):
        for m in SP_MULTS:
            n = m * t
            bare.add(n + 25 + n // 4)
            star.update((n * 3 // 2 + 37, n * 3 // 2 + 37 + n * 3 // 8))
    return frozenset(a for a in bare - star if a % 25)


def sp_paid(award):
    """Was this catch paid with a Star Piece? Read off its award.
    With one, an award is never a multiple of 25 (337, 412, 3037, 2287; 187 and 224 on a day without an event);
    without one it is a multiple (225, 275, 2025; 125, 150) -- 29,636 catches checked, 7,400 of them on 11-16.
    The exception, found 2026-11-18 when a review of this test was held against those catches (the review's own case,
    "a boosted catch with a Star Piece and no event pays 225", is not real: 568 of them paid 224): a weather-boosted
    catch WITHOUT a Star Piece of a species at 750 or 950 (Combee, Trubbish, Staryu, Meowth, Sableye; Vespiquen,
    Garbodor, Starmie, Persian) on a day without an event pays 962 or 1212. Read as "with one", it switched the app's
    chip to Star Piece ON, and the next ordinary catch rang the app's "The Star Piece ran out" alert: 44 such catches in
    the logs (38 Combee, 4 Trubbish, 2 on another catch's line), all on days before the alert existed.
    Those awards come from the table's own values (sp_bare_odd: no species list to go stale), and the award alone
    decides -- the result queue hands about 1 award in 250 to another catch's line. No table: the plain test."""
    if award % 25 == 0:
        return False
    tab = _DUST["table"]
    return not tab or award not in sp_bare_odd(tab["dust"].values())


def starpiece_seen(line, w):
    """STAR PIECE (2026-11-16: it ran out 18:47-19:09 and nobody saw it -- 227 catches paid a third less, ~64K stardust).
    Whether a catch was paid with one is read off its award (sp_paid). Two bare catches in a row after one with it =
    it ran out; one STARPIECE line per change. Silent until a catch has paid with one (no Star Piece at all is not news)."""
    m = re.search(r"(?:^|\s)CATCH \S+ #\d+ .*?dust=(\d+)", line)   # drain() hands the JS lines over without a time
    if not m or int(m.group(1)) < 100:
        return
    paid = sp_paid(int(m.group(1)))
    SP["last"] = paid   # the app's "Star Piece ON / OFF" chip (state_extra)
    if paid:
        SP["bare"] = 0
        if SP["off"]:
            w("STARPIECE on again: catches pay the Star Piece's 1.5x")
        SP.update(on=True, off=False, since=None)
    elif SP["on"] and not SP["off"]:
        SP["bare"] += 1
        if SP["bare"] >= 2:
            SP.update(off=True, since=time.strftime("%H:%M:%S"))
            w("STARPIECE off: 2 catches in a row paid without a Star Piece (a third less stardust until the next one)")


def usable_balls(items):
    """Poke + Great + Ultra above their floors: what is left to throw at ordinary spawns. None = not read yet."""
    if items.get("1") is None:
        return None
    return sum(max(0, int(items.get(k) or 0) - int(CFG["floors"][k])) for k in ("1", "2", "3"))


def ballsave_skip(plan, balls, now):
    """BALL-SAVER (Benny 2026-11-16, meteor shower: "i need max stardust between now and until the meteor shower is
    over"; the server refuses spins since 17:37, so the balls on hand are all there are). Greedy by stardust per ball:
    plan["species"][dex] = [stardust per ball, balls per minute] from this event's own catches. Best stardust per ball
    first, each species needing balls/min x minutes left x margin; a species is kept while the ones before it leave
    balls over (the last one kept gets what is left: it is caught while the balls last). Re-run every second against
    the current ball count, so a wrong rate corrects itself. Returns (dex list to leave alone, one-line why).
    [] = catch everything: no plan, an unreadable plan, the end time passed, balls not read yet, or balls for all."""
    try:
        if not plan:
            return [], "off"
        if balls is None:
            return [], "waiting for the ball count"
        mins = (float(plan["end"]) - now) / 60.0
        reserve = plan_reserve(plan)   # balls kept back on top of the floors (held by the Poke Ball floor: cfg_now)
        kept = reserve + sum(int(v) for v in CFG["floors"].values())
        if mins <= 0:
            return [], (f"the plan ended: catching everything above the {kept} balls kept in all" if reserve
                        else "off: the plan's end time has passed")
        margin = float(plan.get("margin", 1.0))
        ranked = sorted(((int(d), float(v[0]), float(v[1])) for d, v in plan["species"].items()), key=lambda x: (-x[1], x[0]))
    except (KeyError, TypeError, ValueError, IndexError, AttributeError, OverflowError):
        return [], "off: unreadable plan"
    budget = balls - reserve
    head = f"{max(0, budget)} balls to spend for {mins:.0f} min, {kept} kept in all" if reserve else f"{balls} balls for {mins:.0f} min"
    need, skip, cut = 0.0, [], None
    for dex, dpb, rate in ranked:
        if need >= budget:
            skip.append(dex)
            cut = dpb if cut is None else cut
        need += rate * mins * margin
    if not skip:
        return [], f"{head}: catching everything (every species needs ~{need:.0f})"
    return sorted(skip), f"{head}: leaving {len(skip)} of {len(ranked)} species alone (at most {cut:.0f} stardust per ball)"


def plan_reserve(plan):
    """Balls a plan keeps back ON TOP of the catcher's own floors. "keep": N = N balls in all (Benny 2026-11-16: "you can
    keep just 50 balls" -- the floors' 5 Poke + 5 Great + 5 Ultra count toward it; the older "reserve": 50 left 65);
    "reserve": N = N on top of the floors (plans written before 11-17)."""
    if not isinstance(plan, dict):
        return 0
    try:
        if plan.get("keep") is not None:
            return max(0, int(plan["keep"]) - sum(int(v) for v in CFG["floors"].values()))
        return max(0, int(plan.get("reserve", 0)))
    except (TypeError, ValueError, OverflowError):   # OverflowError: int(inf) from a "keep": 1e999
        return 0


def plan_live(now):
    """A readable plan whose end time has not passed: the window of a stardust mode (SHINY LOOK runs only inside it)."""
    p = _BS["plan"]
    try:
        return isinstance(p, dict) and not p.get("bad") and isinstance(p.get("species"), dict) and float(p["end"]) > now
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def floor_short(items):
    """Balls the standing floors cannot hold because the bag has fewer of that type (3 Great Balls under a floor of 5 = 2)."""
    if items.get("1") is None:
        return 0
    return sum(max(0, int(CFG["floors"][k]) - int(items.get(k) or 0)) for k in ("1", "2", "3"))


def reserve_floors(res, items):
    """The floors that hold `res` balls back on top of the standing ones, spread over the bag as it is: Poke Balls first,
    then Great, then Ultra (review 11-16: on the Poke floor alone, a bag short of Poke Balls let Great and Ultra run down
    to 5 and fewer than "keep" were left). A standing floor the bag is short of is made up the same way, so "keep 50"
    leaves 50. Counts not read yet -> all on the Poke floor."""
    fl = {k: int(CFG["floors"][k]) for k in ("1", "2", "3")}
    out, left = dict(fl), int(res) + floor_short(items)
    for k in ("1", "2", "3"):
        take = min(left, max(0, int(items.get(k) or 0) - fl[k]))
        out[k] += take
        left -= take
    out["1"] += left
    return out


def ballsave_reserve():
    """Poke Balls the plan keeps back on top of the floors (Benny 2026-11-16 19:24: "i want max star dust and all balls
    except 100 used by 9:01pm"; 20:48 "keep going until you have 50 balls left"). Added to the Poke Ball floor while a
    plan file is on the phone -- so no throw dips into them (a shiny's excepted: SHINY LOOK), not before the end time and
    not after it. Delete the plan file to release them."""
    return plan_reserve(_BS["plan"])


def ballsave_now():
    """The plan file, re-read only when it changes (no file or a bad one = no ball-saver), against the last ball count."""
    try:
        m = os.stat(BALLSAVE_FILE).st_mtime
    except OSError:
        m = None
    if m != _BS["mtime"]:
        plan = None
        if m is not None:
            try:
                with open(BALLSAVE_FILE, encoding="utf-8") as fh:
                    plan = json.load(fh)
            except (OSError, ValueError):
                plan = {"bad": 1}
        _BS.update(mtime=m, plan=plan)
    balls = BALLS["usable"]
    if balls is not None and plan_reserve(_BS["plan"]):   # the reserve also makes up a short floor (reserve_floors)
        balls -= floor_short(BALLS.get("items") or {})
    skip, _BS["note"] = ballsave_skip(_BS["plan"], balls, time.time())
    keep = set(CFG.get("priority") or [])          # Gimmighoul / Galarian birds: never left alone
    return [d for d in skip if d not in keep]


def ballsave_log(w, now):
    """One BALLSAVE line when the saver's state changes kind (off / unreadable / end passed / waiting for the ball count /
    catching everything / leaving species alone), and at most one a minute while only the cut moves. Silent on days with
    no plan file. (Review 11-16: a bad plan file and a re-attach were silent; the cut flapped ~3 lines a minute.)"""
    note = _BS["note"]
    kind = ("ended" if note.startswith("the plan ended") else "leaving" if " leaving " in note
            else "all" if "catching everything" in note else note)
    if _BS["mtime"] is None and _BS.get("lkind") in (None, "off"):
        return
    if kind != _BS.get("lkind") or (note != _BS.get("lnote") and now - _BS.get("lt", 0) >= 60):
        _BS.update(lkind=kind, lnote=note, lt=now)
        w(f"BALLSAVE {note}")


def dust_min():
    """What the STARDUST ONLY switch holds (DUST_FILE): a whole number 1 or more = on; 0, no file, or anything that is
    not a whole number = off. Read the way the APP reads it, so what its switch shows and what the catcher does never
    differ over the one file: the app's readFile() joins the file's lines (every line end dropped) and its dustNorm()
    trims both ends, then takes 1 to 7 digits and nothing else. (catcher_ctl.sh, which writes the file, only ever writes
    plain digits; its own dust_mode() also drops white space INSIDE the text, which no writer produces.)"""
    try:
        with open(DUST_FILE, encoding="ascii", errors="replace", newline="") as fh:
            v = fh.read(4096).replace("\r", "").replace("\n", "")
    except (OSError, ValueError):
        return 0
    v = v.strip("".join(map(chr, range(33))))   # Java's String.trim(): every char up to the space, at both ends
    return int(v) if re.fullmatch(r"[0-9]{1,7}", v) else 0


def dust_levels_text(tab):
    """The app's picker (it reads exactly this): line 1 'base=100 species=1024 batch=<id>', then one line per level it
    offers -- 1 (every species above a normal catch), 500, 700, 1000: '<N> <count>' and, while the count is 25 or
    fewer, a space and the names, highest stardust first, joined with ', '."""
    dust, base, names = tab["dust"], tab["base"], tab["names"]
    out = [f"base={base} species={len(dust)} batch={tab['batch']}"]
    for n in (1, 500, 700, 1000):
        kept = sorted((d for d, v in dust.items() if v > base and v >= n), key=lambda d: (-dust[d], d))
        out.append(f"{n} {len(kept)}" + (" " + ", ".join(names.get(d) or f"#{d}" for d in kept) if 0 < len(kept) <= 25 else ""))
    return "\n".join(out) + "\n"


def dust_levels_write(text):
    """Put the levels file where the app reads it. Termux cannot create a file in /data/local/tmp, so root copies it in
    and renames it (a rename in one folder: the app never sees half a file), world-readable. Not rewritten when it
    already says the same."""
    try:
        with open(DUST_LEVELS, encoding="utf-8") as fh:
            if fh.read() == text:
                return
    except (OSError, ValueError):
        pass
    tmp = os.path.join(AN, "dust_levels.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
    except OSError:
        return
    su(f"cp {tmp} {DUST_LEVELS}.new && chmod 644 {DUST_LEVELS}.new && mv -f {DUST_LEVELS}.new {DUST_LEVELS}; rm -f {tmp}")


def dust_table(now):
    """The species table next to this file: {"dust": {dex: stardust}, "names": {dex: name}, "base", "batch"}, or None (no
    file, or not a table -- _DUST["twhy"] says which). Looked at when the catcher starts and then about once a minute,
    re-read when the file changed (deploy.sh or the updater replaced it: no restart). Every load writes the app's levels
    file and queues one DUST TABLE line (dust_log)."""
    if _DUST["tcheck"] and 0 <= now - _DUST["tcheck"] < 60:
        return _DUST["table"]
    _DUST["tcheck"] = now
    try:
        st = os.stat(DUST_TABLE)
        m = (st.st_mtime, st.st_size)
    except OSError:
        m = "none"
    if m == _DUST["mtime"]:
        return _DUST["table"]
    tab, why = None, f"no species table at {DUST_TABLE}"
    if m != "none":
        try:
            with open(DUST_TABLE, encoding="utf-8") as fh:
                doc = json.load(fh)
            dust = {int(r[0]): int(r[2]) for r in doc["dust"]}
            vals = sorted(dust.values())
            if not dust or vals[0] < 1 or min(dust) < 1:
                raise ValueError("no species in it")
            base = doc.get("base")
            if not isinstance(base, int) or base not in dust.values():
                base = max(sorted(set(vals)), key=vals.count)   # a normal catch: the most common value (a tie: the lower)
            tab = {"dust": dust, "names": {int(r[0]): str(r[1]) for r in doc["dust"]}, "base": base, "batch": int(doc.get("batch") or 0)}
        except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, OverflowError) as e:
            why = f"the species table {DUST_TABLE} does not read ({str(e)[:50] or type(e).__name__})"
    old = _DUST["table"]
    _DUST.update(mtime=m, table=tab, key=None, twhy="" if tab else why)
    if not tab:
        _DUST["log"].append(f"DUST TABLE: {why} -- stardust only cannot run without it")
        return None
    d, nm = tab["dust"], tab["names"]
    line = f"DUST TABLE batch {tab['batch']}: {len(d):,} species, {sum(v > tab['base'] for v in d.values()):,} pay more than a normal catch ({tab['base']})"
    if old:   # re-read while running: what changed
        od = old["dust"]
        some = lambda ds: ", ".join(f"{nm.get(x) or '#%d' % x} {od.get(x, 'new')} -> {d[x]}" for x in sorted(ds)[:6]) + (" ..." if len(ds) > 6 else "")
        up = [x for x in d if x not in od or d[x] > od[x]]
        down = [x for x in d if x in od and d[x] < od[x]]
        line += ("; re-read: " + "; ".join(t for t in ((f"{len(up)} raised or new: {some(up)}" if up else ""), (f"{len(down)} lowered: {some(down)}" if down else "")) if t)
                 if up or down else "; re-read: no species changed level")
    _DUST["log"].append(line)
    dust_levels_write(dust_levels_text(tab))
    return tab


def wx_judge(rows):
    """One minute's catches of normal-level species in one Star Piece state, rows = [(award, flag says boosted)] ->
    (boosted ones that agree, unboosted ones that agree, hi, lo). hi and lo are the catches that paid AGAINST their
    flag, kept apart by direction: hi = no flag, paid the boosted amount; lo = flagged, paid the normal amount.
    The server pays a boosted catch +25% on the stardust (150 against 125, 275 against 225, 412 against 337: 1.20-1.22x
    with the flat 25).
    Both kinds in the minute: each is held against its own kind's usual pay. One kind only: nothing can be proven, but
    two pay levels a step apart under ONE flag value means the flag missed some. Awards far off both levels (another
    catch's award swapped in by the result queue, a first-catch bonus) are not judged.
    WHY TWO DIRECTIONS (2026-11-18, the first live hour): two throws in the air at once get each other's awards (the
    result queue matches replies in send order), so a boosted and an unboosted catch that cross show up as ONE hi and
    ONE lo. 32 of 818 judged catches did, 24 of them inside ten minutes, and the verdict fell from "proven" back to
    "proving" for 13 minutes on a flag that was right. A flag that is really wrong fails ONE way (never set: hi only;
    always set: lo only) or on most catches; wx_verdict tells those from crossed awards.
    For a crossed pair to cancel it has to be counted as one hi and one lo in EVERY minute, also one with one or two
    flagged catches whose usual pay the crossing itself moved. So where the two kinds' usual pays do not show a working
    flag (upside down, or the same), nothing agrees, and hi / lo are counted by pay level: an unflagged catch at the
    boosted level, a flagged one at the normal level."""
    u, b = sorted(a for a, f in rows if not f), sorted(a for a, f in rows if f)
    mid = lambda v: v[(len(v) - 1) // 2]
    near = lambda a, m: abs(a / float(m) - 1) <= 0.03
    step = lambda a, m: 1.12 <= a / float(m) <= 1.30
    if u and b:
        mu, mb = mid(u), mid(b)
        if step(mb, mu):
            return sum(near(a, mb) for a in b), sum(near(a, mu) for a in u), sum(step(a, mu) for a in u), sum(near(a, mu) for a in b)
        if step(mu, mb):   # upside down: the unflagged ones' usual pay is the boosted one, the flagged ones' the normal one
            return 0, 0, sum(near(a, mu) for a in u), sum(near(a, mb) for a in b)
        if near(mb, mu):   # flagged and unflagged usually paid the same: the flag says nothing. Which pay is that?
            if any(step(mu, a) for a in u + b):   # some paid a step LESS: it is the boosted pay
                return 0, 0, sum(near(a, mu) for a in u), sum(step(mu, a) for a in b)
            return 0, 0, sum(step(a, mu) for a in u), sum(near(a, mu) for a in b)   # the normal pay (nothing below it)
        return 0, 0, 0, 0
    one = u or b
    if len(one) < 2 or not any(step(a, one[0]) for a in one):
        return 0, 0, 0, 0
    return (0, 0, sum(step(a, one[0]) for a in one), 0) if u else (0, 0, 0, sum(near(a, one[0]) for a in one))


def wx_verdict():
    """nofield (not found at this attach) / proving / proven / wrong -- only 'proven' lets the flag decide anything.
    judged = the catches that agree + the ones against (hi + lo). Crossed awards come in pairs, one hi and one lo, so
    what counts against the flag is the ONE-WAY remainder, abs(hi - lo):
      proven  12 boosted + 12 unboosted agree, the one-way remainder is at most 1 in 20 of the judged catches, and all
              the catches against are at most 1 in 5 (a flag that reads at random is balanced too: this keeps it out)
      wrong   the one-way remainder is 10 or more and over a quarter of the judged catches (a flag that never sets, or
              always), or 10 or more are against and they are the majority (upside down, at random)
      proving anything else."""
    if not WX["found"]:
        return "nofield"
    bad, oneway = WX["hi"] + WX["lo"], abs(WX["hi"] - WX["lo"])
    n = WX["b"] + WX["u"] + bad
    if (oneway >= 10 and 4 * oneway > n) or (bad >= 10 and 2 * bad > n):
        return "wrong"
    return "proven" if WX["b"] >= WX_NEED and WX["u"] >= WX_NEED and 20 * oneway <= n and 5 * bad <= n else "proving"


def wx_load(key, found):
    """This attach's weather read: found or not, and the track record kept for this game version + these offsets (they
    move on a game update: a new key starts from nothing). A record from before 2026-11-18 has no hi / lo, only their
    sum ("bad"): it is read the strict way, all of it one-way."""
    WX.update(found=bool(found), key=key, b=0, u=0, hi=0, lo=0, min=None, rows={})
    try:
        with open(WX_PROOF, encoding="utf-8") as fh:
            rec = json.load(fh)
        if rec.get("key") == key:
            b, u = int(rec["b"]), int(rec["u"])
            hi, lo = (int(rec["hi"]), int(rec["lo"])) if "hi" in rec and "lo" in rec else (int(rec["bad"]), 0)
            if min(b, u, hi, lo) < 0:
                raise ValueError("a count below 0")
            WX.update(b=b, u=u, hi=hi, lo=lo)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    WX["saved"] = (key, WX["b"], WX["u"], WX["hi"], WX["lo"])


WX_CATCH = re.compile(r"(?:^|\s)CATCH \S+ #(\d+) (.*?)dust=(\d+) candy=-?\d+ wx=(\d+)")


def wx_seen(line, now):
    """THE TRACK RECORD (Benny's rule: the game's own records, never an estimate). Every catch the catcher makes anyway
    carries the reply's weather flag (wx=) and the server's award. Catches of normal-level species are collected per
    minute and Star Piece state and judged when the minute ends (wx_judge)."""
    m = WX_CATCH.search(line)
    tab = _DUST["table"]
    if not m or not tab or not WX["found"] or "[mighty]" in m.group(2) or "[apple]" in m.group(2):
        return
    dex, award = int(m.group(1)), int(m.group(3))
    if tab["dust"].get(dex) != tab["base"] or award < 100:
        return
    if WX["min"] != int(now // 60):
        wx_close()
        WX["min"] = int(now // 60)
    WX["rows"].setdefault(bool(award % 25), []).append((award, int(m.group(4)) > 0))


def wx_close():
    for rows in WX["rows"].values():
        b, u, hi, lo = wx_judge(rows)
        WX.update(b=WX["b"] + b, u=WX["u"] + u, hi=WX["hi"] + hi, lo=WX["lo"] + lo)
    WX["rows"] = {}


def wx_tick(now, w):
    """Judge a minute nobody caught in after it, say a change of verdict once, keep the record on disk (about once a
    minute while it moves). The catches against the flag are said as their sum and, when there are any, split once by
    direction; the record keeps hi and lo, and their sum as "bad" (what it held before 2026-11-18)."""
    if WX["min"] is not None and int(now // 60) > WX["min"]:
        wx_close()
        WX["min"] = None
    v, bad = wx_verdict(), WX["hi"] + WX["lo"]
    n = WX["b"] + WX["u"] + bad
    if (WX["key"], v) != WX["said"]:
        WX["said"] = (WX["key"], v)
        split = f"{WX['hi']} paid the boost without the flag, {WX['lo']} had the flag and paid the normal amount"
        short = WX["b"] < WX_NEED or WX["u"] < WX_NEED
        w("WEATHER BOOST read " + {
            "nofield": "off: PokemonDisplayProto.WeatherBoostedCondition was not found in this game version -- a boosted spawn cannot be told",
            "proving": f"being proven on the catches made anyway: {WX['b']} boosted and {WX['u']} unboosted ones agree with the server's pay so far, "
                       f"{bad} do not" + (f" ({split})" if bad else "")
                       + (f" -- it decides nothing before {WX_NEED} of each agree" if short else
                          " -- it decides nothing while more than 1 in 20 are against it one way, or more than 1 in 5 in all"),
            "proven": f"PROVEN for {WX['key']}: {WX['b']} boosted catches paid the +25% and {WX['u']} unboosted ones did not ({bad} of {n} paid against their flag"
                      + (f": {split} -- two throws in the air get each other's awards, so a pair of those cancels" if bad else "") + ")",
            "wrong": f"WRONG for {WX['key']}: {bad} of {n} catches paid against their flag" + (f" ({split})" if bad else "") + " -- it decides nothing",
        }[v])
        WX["savet"] = 0
    snap = (WX["key"], WX["b"], WX["u"], WX["hi"], WX["lo"])
    if snap != WX["saved"] and now - WX["savet"] >= 60:
        WX.update(saved=snap, savet=now)
        try:
            with open(WX_PROOF + ".tmp", "w", encoding="utf-8") as fh:
                json.dump({"key": WX["key"], "b": WX["b"], "u": WX["u"], "bad": bad, "hi": WX["hi"], "lo": WX["lo"], "verdict": v,
                           "at": time.strftime("%Y-%m-%d %H:%M:%S")}, fh)
            os.replace(WX_PROOF + ".tmp", WX_PROOF)
        except OSError:
            pass


def game_version(pid):
    """PoGo's version name (0.435.2), asked once per game process: the weather read's proof is kept per version. A game
    process whose pid is not known is asked every attach (it could be another one)."""
    if pid is None or pid not in WX["ver"]:
        m = re.search(r"versionName=(\S+)", su("dumpsys package com.nianticlabs.pokemongo | grep -m1 versionName"))
        WX["ver"] = {pid: m.group(1) if m else "?"}
    return WX["ver"][pid]


def dust_boost_note(line):
    """A catch made for its weather boost alone says so: the JS tags it [boosted] (what it pays: table stardust x 1.25) or
    [boost?] (the flag did not read on that reply, so it was caught rather than skipped on a guess)."""
    m = re.search(r"(?:^|\s)CATCH \S+ #(\d+) .*\[(boosted|boost\?)\]", line)
    tab = _DUST["table"]
    if not m:
        return line
    if m.group(2) != "boosted":
        return f"{line} -- its weather flag did not read: caught, not skipped on a guess"
    if not tab or int(m.group(1)) not in tab["dust"]:
        return line
    return f"{line} -- weather-boosted, pays {tab['dust'][int(m.group(1))] * 5 // 4}"


def dust_skip(now):
    """STARDUST ONLY: the species to leave alone right now ([] = the mode changes nothing); _DUST says the state.
      off      the switch is 0 / missing / not a whole number
      on       N >= 1: leave alone every species the table has at a normal catch's stardust (its base) or under N. A
               species the table does not know is caught; so are the priority species. The JS still OPENS each left-alone
               spawn to read its shiny bit and its Mighty flag (SHINY LOOK: no ball spent) and catches those.
               WEATHER (Benny 11-18: "yes include weather boosted too"): a boosted spawn pays x1.25, so it is caught when
               table x 1.25 is above the base and at least N -- at 1 that is EVERY boosted spawn, at a level only the
               species the boost lifts over it. _DUST["skipwx"] = the left-alone species that stay left even when boosted.
               The spawn's own flag says "boosted" (the JS's wxOf, read at the same look as the shiny bit); a reply whose
               flag does not read counts as boosted.
      notable  switched on, but there is no readable table: everything is caught, and the app is told why
      nolook   switched on, but the shiny read cannot be trusted (not found at this attach, or suspended for this run): a
               left-alone shiny could not be seen, so NOTHING is left alone until it can ("+ shinies" comes first).
      nowx     switched on, but the weather read is not found / not proven yet / proven wrong, and a boost could lift
               EVERY left-alone species to N (the plain switch: 100 x 1.25 is above a normal catch): a boosted spawn could
               not be told, so nothing is left alone until it can. Never "skip and hope".
               At a level where a boost could lift only SOME species (1,000: the six at 800 to 950) those are simply
               caught, boosted or not, until the read is proven -- the level itself applies at once (review 11-18: at
               1,000+ the whole mode waited for 12 + 12 matching catches while balls went into commons)."""
    n = dust_min()
    tab = dust_table(now)
    look = bool(SHINYFIELD["ok"] and SHINYFIELD.get("checked"))
    wxv = wx_verdict()
    key = (n, _DUST["mtime"], look, bool(SHINYFIELD.get("suspended")), bool(SHINYFIELD.get("checked")), tuple(CFG.get("priority") or ()),
           wxv, (WX["b"], WX["u"], WX["hi"] + WX["lo"]) if wxv == "proving" else None)
    if key == _DUST["key"]:
        return _DUST["skip"]
    name = "stardust only" if n == 1 else f"stardust only {n}+"
    lvl = "" if n == 1 else f"{n}+ "
    skip, skipwx, kept, why = [], [], 0, ""
    if not n:
        st, note = "off", "off: every species is caught again"
    elif not tab:
        st, note = "notable", f"{lvl}NOT applied: {_DUST['twhy']} -- every species is caught"
        why = f"{name} is switched on but NOT applied: the catcher has no species table on the phone, so it catches everything"
    elif not look:
        st = "nolook"
        if SHINYFIELD.get("suspended"):
            long, short = "the shiny read was distrusted in this run (SHINY LOOK suspended)", "its shiny check was switched off for this run"
        elif SHINYFIELD.get("checked"):
            long, short = "this game version's shiny field was not found at attach", "this game version's shiny field is not found"
        else:
            long = short = "this attach's shiny check has not run yet"
        note = f"{lvl}NOT applied: {long} -- a shiny of a left-alone species could not be seen, so every species is caught"
        why = f"{name} is switched on but NOT applied: the catcher cannot see shinies ({short}), so it catches everything"
    else:
        st, dust, base, prio = "on", tab["dust"], tab["base"], set(CFG.get("priority") or [])
        pays = lambda d: dust[d] > base and dust[d] >= n        # more than a normal catch AND at least N
        kept = sum(1 for d in dust if pays(d))
        skip = sorted(d for d in dust if not pays(d) and d not in prio)
        pk = sum(1 for d in prio if d in dust and not pays(d))
        lifted = [d for d in skip if 5 * dust[d] > 4 * base and 5 * dust[d] >= 4 * n]   # x1.25 puts it above the base AND at N
        unsure = len(lifted) if wxv != "proven" else 0
        if unsure:   # the flag would decide for these and cannot be trusted: they are simply CAUGHT, boosted or not
            skip, lifted = [d for d in skip if d not in set(lifted)], []
        if unsure and not skip:   # that was every left-alone species (the plain switch): nothing is left alone, and the app is told why
            st, skip, kept = "nowx", [], 0
            long, short = {"nofield": ("the weather-boost field was not found in this game version", "it cannot read the weather boost in this game version"),
                           "wrong": (f"the weather-boost read was proven WRONG on live catches ({WX['hi'] + WX['lo']} paid against their flag)",
                                     "its weather-boost read did not match what the server paid"),
                           }.get(wxv, (f"the weather-boost read is not proven yet ({WX['b']} boosted and {WX['u']} unboosted catches agree with the server's pay, "
                                       f"{WX_NEED} of each needed)",
                                       f"it is still proving its weather-boost read on live catches: {min(WX['b'], WX_NEED)} of {WX_NEED} boosted, "
                                       f"{min(WX['u'], WX_NEED)} of {WX_NEED} normal"))
            if wxv == "proving" and WX["b"] >= WX_NEED and WX["u"] >= WX_NEED:   # enough agree: what holds it back is the catches against the flag
                against, judged = WX["hi"] + WX["lo"], WX["b"] + WX["u"] + WX["hi"] + WX["lo"]
                long = f"the weather-boost read is not proven: {against} of {judged} catches paid against their flag"
                short = f"its weather-boost read disagrees with the server's pay on {against} of {judged} catches"
            note = (f"{lvl}NOT applied: {long.split(' (')[0] if wxv == 'proving' else long} -- a weather-boosted spawn of a left-alone species could "
                    f"not be told, so every species is caught")
            why = f"{name} is switched on but NOT applied yet: {short} -- until then it catches everything"
        else:
            skipwx = sorted(d for d in skip if d not in lifted)
            if n == 1:
                head = f"(every above-normal species, {kept:,} of {len(dust):,}, and every weather-boosted spawn)"
                wxs = "and every weather-boosted spawn"
            else:
                wxs = (f"{unsure} more caught whatever the weather until the weather read is proven" if unsure
                       else f"{len(lifted)} more when weather-boosted" if lifted else f"no weather boost reaches {n}")
                head = f"{n}+ ({kept:,} of {len(dust):,} species, {wxs})"
            note = (f"{head}: leaving {len(skip):,} alone" + (f" ({pk} priority species stay caught)" if pk else "")
                    + "; a shiny or a Mighty of any of them is still caught")
            why = f"no Pokemon worth a ball in range ({name}: {kept:,} of {len(dust):,} species, {wxs}; a shiny of the others is still caught)"
    _DUST.update(key=key, n=n, state=st, skip=skip, skipwx=skipwx, kept=kept, note=note, why=why)
    return skip


def dust_news(w):
    """The table's own lines (loaded, re-read, not readable), queued by dust_table()."""
    while _DUST["log"]:
        w(_DUST["log"].pop(0))


def dust_log(w):
    """One DUST ONLY line whenever the mode's state changes (on, another level, off, not applied and why). Silent on days
    the switch is never used."""
    dust_news(w)
    said = (_DUST["state"], _DUST["n"], len(_DUST["skip"]), _DUST["note"])
    if said != _DUST["said"] and not (_DUST["state"] == "off" and _DUST["said"] is None):
        _DUST["said"] = said
        w("DUST ONLY " + _DUST["note"])


def dust_state(now):
    """The updater's own record (catch_dust.state.json next to the table: catch_dust_table.py writes it at the end of
    every check), read at most once a minute. {} = none yet."""
    if DUST_UPD["st"] is None or not 0 <= now - DUST_UPD["stt"] < 60:
        DUST_UPD["stt"] = now
        try:
            with open(DUST_STATE, encoding="utf-8") as fh:
                st = json.load(fh)
        except (OSError, ValueError):
            st = None
        DUST_UPD["st"] = st if isinstance(st, dict) else {}
    return DUST_UPD["st"]


def dust_checked(now):
    """dustchk= for the app: whole hours since the table was last known to be upstream's newest -- this phone's last
    successful check (ok_ts in the updater's record), or the moment the table file itself last changed when that is
    later (a deploy pushes it right after the PC's own check; the phone's updater writes it from a fresh batch).
    None = neither is known: no key."""
    ts = dust_state(now).get("ok_ts")
    ts = ts if isinstance(ts, (int, float)) and not isinstance(ts, bool) and 0 < ts <= now + 300 else 0
    m = _DUST["mtime"]
    if isinstance(m, tuple) and 0 < m[0] <= now + 300:
        ts = max(ts, m[0])
    return max(0, int((now - ts) // 3600)) if ts else None


def dust_update_said(w, rc, now):
    """The finished updater's one json line -> the log: ONE "DUST TABLE check" line (what upstream said, and whether the
    last day's catches fit the table), and ONE "DUST TABLE MISS" line when a species paid more than the table says --
    that one at most once a day while it names the same species. Whatever the file holds, this never raises."""
    text = ""
    try:
        with open(DUST_OUT, encoding="utf-8", errors="replace") as fh:
            text = fh.read(65536).strip()
        res = json.loads(text.splitlines()[-1])
        num = lambda v: v if isinstance(v, int) and not isinstance(v, bool) else 0
        above = [a for a in (res.get("above") or []) if isinstance(a, dict)]
        if "catches" in res:
            tail = (f"; the last day's {num(res['catches']):,} catches ({num(res.get('species'))} species): "
                    + (f"{len(above)} species paid more than the table says" if above else "none paid more than the table says"))
        else:
            tail = f"; the last day's catches could not be held against it ({str(res.get('verify_error'))[:120]})"
        lines = [f"DUST TABLE check: {str(res['line'])[:400]}{tail}"]
        key = (num(res.get("batch")), tuple(sorted(num(a.get("dex")) for a in above)))
        if above and (key != DUST_UPD.get("miss") or not 0 <= now - DUST_UPD.get("misst", 0) < 86400):
            DUST_UPD.update(miss=key, misst=now)
            lines.append("DUST TABLE MISS: " + "; ".join(
                f"#{num(a.get('dex'))} {str(a.get('name'))[:24]} is in the table at {num(a.get('table'))}, but {num(a.get('over'))} of its "
                f"{num(a.get('n'))} catches in the last day paid twice that or more (typically {num(a.get('a'))} where a normal catch paid {num(a.get('ref'))})"
                for a in above[:8]) + (f"; and {len(above) - 8} more" if len(above) > 8 else "")
                + " -- the table is too low there: until it is fixed, STARDUST ONLY may leave that species alone")
    except Exception:   # noqa: BLE001  (no output, half a line, not json, a list where a dict belongs)
        # its last line only: its error -- never a traceback's first line (that word in this log means the CATCHER crashed).
        # Exit 2 = python found no such file, or a builder from before --auto printed its usage text.
        hint = " -- catch_dust_table.py on this phone is missing or older than this catcher: deploy it" if rc == 2 else ""
        lines = [f"DUST TABLE check ended without an answer (exit {rc}): {(text.splitlines() or ['no output'])[-1].strip()[:300]}{hint}"]
    for ln in lines:
        w(ln)


def dust_update_step(now, w, attach):
    """One look at the table's updater: catch_dust_table.py --auto as a CHILD PROCESS at the lowest priority -- at an
    attach when the last check is 15 minutes old or more, and every 6 hours -- so a slow network or a 20 MB download
    never holds up a throw. The child asks both upstreams (a few bytes), rebuilds the table only when a batch is newer,
    and holds the last day's catches against the table. This process only starts it and, once it has ended, logs its
    answer; a changed table is picked up by dust_table()'s re-read. Never two at once."""
    p = DUST_UPD["proc"]
    if p is not None:
        if p.poll() is None:
            if now - DUST_UPD["t"] > 1200:   # far past its own time limits (its download has 4 minutes): a dead run
                DUST_UPD["t"] = now
                w("DUST TABLE check still running after 20 minutes: stopped")
                try:
                    p.kill()
                except OSError:
                    pass
            return
        DUST_UPD.update(proc=None, st=None)   # its record is new: read it again
        try:
            DUST_UPD["fh"].close()
        except (OSError, AttributeError):
            pass
        dust_update_said(w, p.returncode, now)
        _DUST["tcheck"] = 0   # and look at the table file now, not within the minute
        return
    # the end of the last run, whoever started it (the record survives a restart), or this process's own last start
    last = max([x for x in (DUST_UPD["t"], dust_state(now).get("checked_ts"))
                if isinstance(x, (int, float)) and not isinstance(x, bool) and x <= now + 300] or [0])
    if now - last < (DUST_ATTACH_S if attach else DUST_EVERY_S):
        return
    DUST_UPD["t"] = now   # also when it cannot be started: the next try is the next round, not the next second
    cmd = [sys.executable, os.path.join(HERE, "catch_dust_table.py"), "--table", DUST_TABLE, "--auto", LOG]
    try:
        open(DUST_OUT, "wb").close()   # emptied, then opened to APPEND: a run orphaned by a catcher restart may still
        fh = open(DUST_OUT, "ab")      # write to it, and two writers at offset 0 would overwrite each other's line
    except OSError as e:
        w(f"DUST TABLE check not started: {e}")
        return
    err = None
    for pre in (["nice", "-n", "19"], []):   # (a system without nice: at this process's own priority)
        try:
            # close_fds: the child must hold none of this process's sockets -- a second holder of the gadget's connection
            # would keep it open after this catcher has gone, and the next attach would time out
            DUST_UPD.update(proc=subprocess.Popen(pre + cmd, stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
                                                  close_fds=True), fh=fh)
            return
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            err = e
    fh.close()
    w(f"DUST TABLE check not started: {err}")


def dust_update(now, w, attach=False):
    """THE TABLE KEEPS ITSELF CURRENT (dust_update_step). Nothing in it may stop a catch or end a session: whatever goes
    wrong is one log line (said once), and the next try is the next round."""
    try:
        dust_update_step(now, w, attach)
    except Exception as e:   # noqa: BLE001
        DUST_UPD.update(proc=None, t=now)
        text = f"DUST TABLE check skipped: {type(e).__name__}: {str(e)[:120]}"
        if text != DUST_UPD.get("err"):
            DUST_UPD["err"] = text
            try:
                w(text)
            except Exception:   # noqa: BLE001
                pass


def dust_only():
    """The app's status key only=N (1 = every above-normal species, 500 / 700 / 1000 = a level): the switch is on AND the
    mode is applied. 0 = no key."""
    return _DUST["n"] if _DUST["state"] == "on" else 0


def dust_why(why, hist, catch_on):
    """STARDUST ONLY in the app's why line.
    Applied, catching on, and no throw and no catch for a minute: that is the mode at work, said like the ball-saver's "no
    Pokemon worth a ball" -- unless something real is wrong, which stays as it is (a Star Piece or a spin note is kept).
    Switched on but NOT applied (no table / the shiny read not trusted): said after whatever else there is -- he flipped
    the switch and everything is still being caught."""
    if _DUST["state"] in ("notable", "nolook", "nowx"):
        return (why + "; " if why else "") + _DUST["why"]
    if _DUST["state"] != "on" or not _DUST["skip"] or not catch_on or len(hist) < 3:
        return why
    now = hist[-1]
    old = next(h for h in hist if now[0] - h[0] <= 60)   # the oldest sample of the last minute
    if now[0] - old[0] < 28 or now[3] != old[3] or now[4] != old[4]:   # too little history, or a throw / a catch in it
        return why
    parts = [x for x in why.split("; ") if x]
    if any(not x.startswith(SPIN_WHY + ("the Star Piece ran out", "no Pokemon in range")) for x in parts):
        return why
    lead = [x for x in parts if x.startswith("the Star Piece ran out")]
    return "; ".join(lead + [_DUST["why"]] + [x for x in parts if x.startswith(SPIN_WHY)])


def shiny_look(now):
    """Is the JS opening left-alone spawns to read their shiny bit (cfg "peek")? While a plan is live and the read is
    trusted, or while STARDUST ONLY is applied (it is only ever applied with a trusted read)."""
    return bool((plan_live(now) and SHINYFIELD["ok"]) or (_DUST["state"] == "on" and _DUST["skip"]))


def cfg_now():
    c = dict(CFG)
    c["skipSp"] = ballsave_now()
    c["reserve"] = ballsave_reserve()   # the JS spreads it over the live bag (floorOf); reserve_floors() is the same sum
    live = plan_live(time.time())
    c["peek"] = live and SHINYFIELD["ok"]   # SHINY LOOK (Benny 11-16: "catch all shinies regardless")
    dust = dust_skip(time.time())   # STARDUST ONLY: [] unless switched on, the table read and the shiny read trusted
    if dust:                        # (switched off = this function gives exactly what it gave before the mode existed)
        c["skipWx"] = sorted(set(c["skipSp"]) | set(_DUST["skipwx"]))   # left alone even when weather-boosted: what a plan
        # leaves (a plan is a ball budget: weather does not change it) + what x1.25 still does not lift to this level
        c["skipSp"] = sorted(set(c["skipSp"]) | set(dust))   # with a plan running too: what either one leaves alone
        c["peek"] = True            # a left-alone spawn is still opened for its shiny bit / Mighty flag, plan or no plan
    # The Mighty hold on Great/Ultra (ballOk): none while a plan spends the bag -- its budget counts them, and a Mighty still
    # gets any ball. The Razz kept for a Mighty (berryFor: mightyKeep) stays as it is (review 11-16).
    c["mightyBalls"] = 0 if live else c["mightyKeep"]
    for k in FLAGS:
        c[k] = flag(k)
    c["berries"] = mode = berry_mode()   # what the switch allows; what it leaves out no Mighty and no shiny gets either
    if mode not in ("on", "pinap"):
        c["pinap"] = False
    if mode not in ("on", "razz"):
        c["razz"] = False
    c["apples"] = True   # Benny 2026-10-29: "i want anything to always be picked up" -- map items no longer wait on a switch
    if c.get("abBlockS") and c.get("abKey"):
        c[c["abKey"]] = c["abArms"][int(time.time() // c["abBlockS"]) % 2]
    return c


def ledger_write(recs, pos, pid):
    """Append the drained spawn records and avatar fixes to spawn_ledger.jsonl. Best-effort: never stops the catcher."""
    try:
        with open(LEDGER, "a", encoding="utf-8") as fh:
            for r in recs:
                r["k"], r["pid"] = "spawn", pid
                fh.write(json.dumps(r, separators=(",", ":")) + "\n")
            for t, lat, lng in pos:
                fh.write(json.dumps({"k": "pos", "t": t, "lat": lat, "lng": lng}, separators=(",", ":")) + "\n")
    except (OSError, TypeError, ValueError):
        pass


SESS = {"s": None}


def release(sess):
    """Detach AND drop the device connection. A detached session alone left the TCP link to the gadget open, so a
    paused catcher still showed 2 lines in `ss -tn | grep -c :27047` and the cull's wait-for-0 timed out (21:33)."""
    try:
        sess.detach()
    except Exception:
        pass
    try:
        import frida
        frida.get_device_manager().remove_remote_device(pg.FRIDA_REMOTE)
    except Exception:
        pass


def graceful(signum, frame):
    """Detach before dying: a kill -9 while attached left a dead socket on the single-client gadget."""
    try:
        if SESS["s"]:
            SESS["s"].detach()
    except Exception:
        pass
    raise SystemExit(0)


def limit_part(stt, base, w):
    """ | LIMIT spins=BLOCKED since HH:MM (xN OutOfRange; last ok HH:MM) acct=clean|WARNED until ... -- the server's own answers."""
    L = stt.get("limit")
    if not L:
        return ""
    hm = lambda ms: time.strftime("%H:%M", time.localtime(ms / 1000)) if ms else "-"
    spin = L["spin"]
    if spin == "BLOCKED":
        spin = f"BLOCKED since {hm(L['oorSince'])} (OutOfRange x{L['oorStreak']}, last ok {hm(L['lastOk'])})"
    a = L.get("acct")
    if not a:
        acct = "unread"
    elif a.get("banned"):
        acct = "BANNED"
    elif a.get("suspended"):
        acct = "SUSPENDED"
    elif a.get("warn"):
        acct = "WARNED until " + time.strftime("%m-%d %H:%M", time.localtime(a["warnExpireMs"] / 1000))
    else:
        acct = "clean"
    txt = f"spins={spin} acct={acct}"
    if L.get("flee", 0) >= 3:
        txt += f" catches=fled {L['flee']} in a row"
    if L.get("hold"):
        txt += f" hold={L['hold']}"
    key = (L["spin"], acct, L.get("flee", 0) >= 3)
    if key != base.get("limitkey"):
        base["limitkey"] = key
        w(f"LIMIT {txt}" + (f" (account read {hm(L['acctT'])})" if L.get("acctT") else ""))
    return f" | LIMIT {txt}"


APPLE_BAG0 = {}   # item id -> the bag count at this process's first reading


def apple_part(stt, it):
    """ | apples taps/got/revealed/fails + the bag's Sweet/Tart/Syrupy counts (read from the game every 3 s)."""
    ap = stt.get("apples")
    if not ap or not ap.get("on"):
        return ""
    a = ap["st"]
    ids = [str(i) for i in ap.get("ids") or []]
    for i in ids:   # the bag at the first reading: "+N this run" is the GAME's own count of apples gained
        if it.get(i, -1) >= 0:
            APPLE_BAG0.setdefault(i, it[i])
    bag = "/".join(str(it.get(i, -1)) for i in ids)
    gain = "/".join(f"+{it[i] - APPLE_BAG0[i]}" if i in APPLE_BAG0 and it.get(i, -1) >= 0 else "?" for i in ids)
    got = ",".join(f"{k.replace(' Apple', '')}+{v}" for k, v in a["items"].items()) or "0"
    duds = (stt.get("st") or {}).get("appleDuds", 0)
    gopen = (stt.get("st") or {}).get("appleGameOpen", 0)
    return (f" | apples taps={a['taps']} got={got} revealed={a['mons']} noscreen={a.get('skipped', 0)} seen={a['live']} duds={duds}"
            f" gameopened={gopen}" + (f" dup={a['dup']}" if a.get("dup") else "")
            + (f" fails={a['fails']}" if a["fails"] else "") + f" range={ap.get('range')}m (ok<={ap.get('okD')} fail>={ap.get('failD')})"
            + f" bag S/T/Sy={bag} ({gain} this run)")


_STATE = {"counters": "caught=0 fled=0 spins=0 xp=0 items=0 ready=0 cooling=0", "why": "",
          "rest": (0, 0, {}, None, 0, None)}   # rest = what the last report saw besides the totals (counters_line's arguments)


def state(why="", counters=None):
    """The AutoCatcher app's live line (re-read every 4 s). The key=value counters come first: walk_tripwires reads
    caught= from them. why= (the rest of the line) says why nothing is being caught; the app shows it under the counters.
    2026-10-30: "i turned it on and its still not catching" was an empty ball bag, and the app could not say so."""
    if counters:
        _STATE["counters"] = counters
    _STATE["why"] = why
    try:   # root pre-creates the file (catcher_ctl.sh): Termux can write in /data/local/tmp but not create files there
        with open(STATE_FILE, "w") as fh:
            fh.write(_STATE["counters"] + (f" why={why}" if why else "") + "\n")
    except OSError:
        pass


def why_idle(hist, stt, catch_on, spin_on):
    """Why nothing is being caught, in plain words, from the last minute of counters ('' = nothing to say). The app shows
    it under the switches. hist = [(time, frame, opened, thrown, caught, replies heard)], oldest first.
    Benny 2026-11-10: "why is the autocatcher not working if its toggled on in the phone? this is a recurring problem" --
    the switch read ON through three different causes (10-30 no balls, 11-07 spins refused, 11-10 replies not heard) and
    the app could name only the first."""
    if len(hist) < 3:
        return ""
    now = hist[-1]
    old = next(h for h in hist if now[0] - h[0] <= 60)   # the oldest sample of the last minute
    span = now[0] - old[0]
    if span < 28:
        return ""
    if now[1] == old[1]:   # the game's frame counter stood still: its map is not running, so neither is the catcher
        return f"paused: Pokemon GO is not showing its map ({int(span)} s) -- it only catches while the map is on screen"
    parts = []
    if catch_on:
        opened, thrown, caught, heard = (now[i] - old[i] for i in (2, 3, 4, 5))
        if opened >= 6 and heard == 0 and thrown == 0 and caught == 0:
            parts.append(f"the game is not answering: {opened} encounters opened, 0 answered in the last minute")
        elif not stt.get("vis") and opened == 0 and caught == 0 and span >= 50:
            parts.append("no Pokemon in range right now")
    lim = stt.get("limit") or {}
    if spin_on and lim.get("spin") == "BLOCKED":
        parts.append(f"spins are being refused by the server ({lim.get('oorStreak')} in a row, retrying every 30 s)")
    elif spin_on and lim.get("spin") == "daily-limit":
        parts.append("the daily spin limit is reached")
    return "; ".join(parts)


def balls_why(it, stt):
    """Why no ball is thrown, from the bag (the app shows it under the switches): the ball-saver's kept balls, the floors,
    the Mighty reserve, or the JS hold. '' = balls are not the reason."""
    fl = CFG["floors"]
    balls = [it.get(k, -1) for k in ("1", "2", "3")]
    res = ballsave_reserve()
    rf = reserve_floors(res, it) if res else None
    if rf and all(0 <= n <= rf[k] for n, k in zip(balls, ("1", "2", "3"))):   # at the plan's floors: nothing left to spend
        kept, have = res + sum(int(v) for v in fl.values()), sum(max(0, n) for n in balls)
        return ((f"keeping the last {kept} balls (the ball-saver's plan)" if have >= kept
                 else f"holding the last {have} balls (the ball-saver's plan keeps {kept})")
                + f": {balls[0]} Poke, {balls[1]} Great, {balls[2]} Ultra left"
                + (" -- a shiny still gets one" if shiny_look(time.time()) and flag("catch") else ""))
    if all(0 <= n <= fl[k] for n, k in zip(balls, ("1", "2", "3"))):   # every ball type at its floor: no throw is allowed
        return (f"out of balls: {balls[0]} Poke, {balls[1]} Great, {balls[2]} Ultra left "
                f"(it saves the last {fl['1']}/{fl['2']}/{fl['3']} for you)"
                # STARDUST ONLY (like a live plan) keeps looking: the JS opens every spawn and a shiny gets one of those balls
                + (" -- a shiny still gets one" if _DUST["state"] == "on" and shiny_look(time.time()) and flag("catch") and any(n > 0 for n in balls) else ""))
    if stt.get("mightyOn") and 0 <= balls[0] <= fl["1"] and not plan_live(time.time()):   # (a live plan holds no Mighty reserve)
        return (f"out of Poke Balls: the {max(balls[1], 0)} Great and {max(balls[2], 0)} Ultra left are kept for Mighty Pokemon "
                f"(the last {CFG['mightyKeep']} of each while they are around)")
    return stt["holdWhy"] if stt["hold"] else ""


def starpiece_why(why, now):
    """A Star Piece that ran out while a plan runs -- or while STARDUST ONLY is switched on -- leads the why (the app shows
    it under the switches); it never hides a catching problem, only a spin one."""
    if SP["off"] and (plan_live(now) or _DUST["n"]) and (not why or why.startswith(SPIN_WHY)):
        return f"the Star Piece ran out at {SP['since']}: catches pay a third less stardust" + (f"; {why}" if why else "")
    return why


def state_extra(c, st, it, up, sp_last, only=0, dustchk=None, since=0):
    """The optional keys of the app's status card (app 1.3; Benny 11-18 asked "status?" and "how long til 1mil" by hand
    all day): catches per minute and the seconds of catching time, the stardust gained, the three ball counts, the
    berries left, whether the newest catch paid with a Star Piece, and only=N while STARDUST ONLY is applied (1 = every
    species above a normal catch, 500 / 700 / 1000 = a level) followed by dustchk=H, the whole hours since its species
    table was last checked against upstream (the app warns past 72). since=E comes last: the time (epoch seconds) the
    counters began at 0, which is the last Reset counters tap. A number the game has not reported yet is left out, never
    guessed -- the app shows a part only when its key is there. They sit after the old counters and before why=."""
    out = []
    if up >= 1:
        out.append(f"rate={c / (up / 60.0):.1f} up={int(up)}")
    if isinstance(st.get("dust"), int) and st["dust"] >= 0:
        out.append(f"dust={st['dust']}")
    balls = [it.get(k) for k in ("1", "2", "3")]
    if all(isinstance(n, int) and n >= 0 for n in balls):
        out.append("balls=%d/%d/%d" % tuple(balls))
    for key, name in (("705", "pinap"), ("701", "razz")):
        if isinstance(it.get(key), int) and it[key] >= 0:
            out.append(f"{name}={it[key]}")
    if sp_last is not None:
        out.append(f"sp={1 if sp_last else 0}")
    if only:
        out.append(f"only={only}")
        if dustchk is not None:
            out.append(f"dustchk={dustchk}")
    if since:
        out.append(f"since={int(since)}")
    return " ".join(out)


# ---- the app's counters: session totals ------------------------------------------------------------------------------
# One attach counts from 0 (the JS's ST / SPIN). The totals = a base (everything the attaches before this one counted
# since the last reset) + what the running attach has counted. They are saved, so a restart of this program carries on.
_TOT = {"loaded": False, "since": 0, "base": {}, "up": 0.0, "att": None, "last": {}, "lastup": 0.0, "req": "",
        "frame": None, "seen": 0.0, "dirty": False, "saved": 0.0}


def tot_zero():
    return {k: 0 for k in TOT_KEYS}


def counters_req():
    """What the Reset counters request file holds ('' = no file, or empty): the time of the newest tap, the way
    catcher_ctl.sh counters-reset wrote it."""
    try:
        with open(COUNTERS_REQ) as fh:
            return fh.read().strip()[:40]
    except OSError:
        return ""


def tot_load(now):
    """The totals as the last run of this program left them, read once. What that run's last attach had counted goes
    into the base: the attach ended with the program. No file (the very first run, or a cleanup took it) = everything
    from 0 as of now, and a Reset request already lying there counts as carried out: there is nothing to reset."""
    if _TOT["loaded"]:
        return
    try:
        with open(SESSION_FILE, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        doc = None
    num = lambda v: v if isinstance(v, (int, float)) and not isinstance(v, bool) else 0
    if not isinstance(doc, dict):
        _TOT.update(loaded=True, since=int(now), base=tot_zero(), up=0.0, att=None, last=tot_zero(), lastup=0.0,
                    req=counters_req(), frame=None, seen=0.0, dirty=True, saved=0.0)
        return
    base, last = (doc.get(k) if isinstance(doc.get(k), dict) else {} for k in ("base", "last"))
    _TOT.update(loaded=True, since=int(num(doc.get("since"))) or int(now),
                base={k: int(num(base.get(k))) + int(num(last.get(k))) for k in TOT_KEYS},
                up=float(num(doc.get("up"))) + float(num(doc.get("lastup"))), att=None, last=tot_zero(), lastup=0.0,
                req=str(doc.get("req") or ""), frame=None, seen=0.0, dirty=True, saved=0.0)


def tot_note(cur, t0, now, frame=None, catching=True, clock=True):
    """The newest counters of THIS attach (t0 = when it began). An attach counts from 0, so when t0 changes, what the
    attach before had counted moves into the base. A counter never runs backwards inside one attach: a lower number is
    a bad read and is ignored. Catching time (up) is the time the game was on the screen (its frame count moved since
    the last look) with Catch switched on, so the app's rate is catches per minute of catching: an hour with the phone
    in a pocket does not thin it out. clock=False (the report's own numbers) leaves that clock alone."""
    tot_load(now)
    T = _TOT
    if T["att"] != t0:
        for k in TOT_KEYS:
            T["base"][k] += T["last"][k]
        T["up"] += T["lastup"]
        T.update(att=t0, last=tot_zero(), lastup=0.0, frame=None, seen=now, dirty=True, saved=0.0)
    if clock:
        dt = now - T["seen"]
        if catching and frame is not None and T["frame"] is not None and frame != T["frame"] and 0 < dt <= TOT_GAP_S:
            T["lastup"] += dt
            T["dirty"] = True
        T["frame"], T["seen"] = frame, now
    new = {k: max(int(cur.get(k) or 0), T["last"][k]) for k in TOT_KEYS}
    if new != T["last"]:
        T["last"] = new
        T["dirty"] = True


def tot_reset(token, now):
    """Reset counters (the app's button). token = the tap's time as catcher_ctl.sh wrote it. Everything counted so far
    is dropped; what the running attach counts from here on stays -- and all of it when that attach began after the
    tap (the request waited while the catcher was not attached to the game)."""
    T = _TOT
    at = int(token) if token.isdigit() and 0 < int(token) <= now + 60 else int(now)
    whole = T["att"] is not None and at < T["att"]
    T.update(base={k: 0 if whole else -T["last"][k] for k in TOT_KEYS}, up=0.0 if whole else -T["lastup"],
             since=at, req=token, dirty=True, saved=0.0)


def tot_view():
    """The totals the app shows: the six counters, up (seconds of catching time) and since (when they began at 0)."""
    T = _TOT
    out = {k: max(0, T["base"].get(k, 0) + T["last"].get(k, 0)) for k in TOT_KEYS}
    out["up"] = max(0.0, T["up"] + T["lastup"])
    out["since"] = T["since"]
    return out


def tot_save(now, force=False):
    """The totals to their file, whole or not at all (a kill in the middle of the write leaves the old file). Only when
    something changed, and at most every TOT_SAVE_S seconds; force = now (the program is ending)."""
    T = _TOT
    if not T["loaded"] or not T["dirty"] or (not force and now - T["saved"] < TOT_SAVE_S):
        return False
    try:
        with open(SESSION_FILE + ".tmp", "w", encoding="utf-8") as fh:
            json.dump({"since": T["since"], "base": T["base"], "up": round(T["up"], 1), "last": T["last"],
                       "lastup": round(T["lastup"], 1), "req": T["req"], "at": int(now)}, fh)
        os.replace(SESSION_FILE + ".tmp", SESSION_FILE)
    except OSError:
        return False
    T.update(dirty=False, saved=now)
    return True


def counters_line(tot, ready, cooling, it, sp_last, only=0, dustchk=None):
    """The counters of the app's line: the session totals (tot_view) plus what the last report saw of the game."""
    return (f"caught={tot['caught']} fled={tot['fled']} spins={tot['spins']} xp={tot['xp']} items={tot['items']} "
            f"ready={ready} cooling={cooling} "
            + state_extra(tot["caught"], {"dust": tot["dust"]}, it, tot["up"], sp_last, only, dustchk, tot["since"])).rstrip()


def counters_tick(tot, t0, now, catching, w):
    """Every second of an attach: the JS's newest counters (drain's tot) into the session totals, and a Reset counters
    request carried out the moment it is seen -- the app's line is rewritten at once, not at the next report."""
    n = len(TOT_KEYS)
    if isinstance(tot, (list, tuple)) and len(tot) > n and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in tot):
        tot_note({k: int(v) for k, v in zip(TOT_KEYS, tot)}, t0, now, int(tot[n]) if tot[n] >= 0 else None, catching)
    tok = counters_req()
    if tok and _TOT["loaded"] and tok != _TOT["req"]:
        tot_reset(tok, now)
        w(f"COUNTERS RESET (request {tok}): the app's counters start again from 0")
        state(_STATE["why"], counters_line(tot_view(), *_STATE["rest"]))
    tot_save(now)


def report(w, stt, t0, base):
    st, it, sp = stt["st"], stt["items"], stt["spin"]
    mins = max((time.time() - t0) / 60.0, 1e-6)
    c = st["caught"]
    w(f"run {int(time.time() - t0)}s | caught={c} esc={st['esc']} flee={st['fled']} manual={st['manual']} "
      f"({c / mins:.1f}/min, last {stt['lastCatchMs'] / 1000:.1f}s) | dust=+{st['dust']} candy=+{st['candy']} xp=+{st['xp']} | "
      f"P={it.get('1', -1)} G={it.get('2', -1)} U={it.get('3', -1)} Safari={it.get('7', -1)} Razz={it.get('701', -1)}(fed {st['fedRazz']}) "
      f"Pinap={it.get('705', -1)}(fed {st['fedPinap']}) | vis={stt['vis']} track={stt['tracked']} pend={stt['pend']} "
      f"| spins={sp['ok']} stops={sp['total']}/{sp['inRange']}/{sp['cooling']} | skip={st['skip']} errs={st['errs']}"
      + (f" | mighty {st.get('mCaught', 0)} caught / {st.get('mFled', 0)} fled of {st.get('mSeen', 0)}, Safari thrown {st.get('safari', 0)}"
         if st.get("mSeen") else "")
      + (f" | shiny {st.get('shiny', 0)} seen, {st.get('peeked', 0)} looked at and left" if st.get("shiny") or st.get("peeked") else "")
      + (f" | HOLD {stt['hold']}s: {stt['holdWhy']}" if stt["hold"] else "")
      + apple_part(stt, it) + limit_part(stt, base, w)
      + (f" | spinfail={sp['fail']}" if sp["fail"] else ""))
    # TYPES: every class on the map as on/tracked (+ why not: noid / hidden / skipped) -- the answer to "why not that one"
    cen = stt.get("census") or {}
    parts = []
    for cls, (n, trk, noid, hid, skp, done) in sorted(cen.items()):
        why = "".join(f" {k}={v}" for k, v in (("noid", noid), ("hidden", hid), ("skipped", skp), ("done", done)) if v)
        if cls != "WildMapPokemon" or noid or hid or skp:
            parts.append(f"{cls.replace('MapPokemon', '').replace('MapPlacePokemon', '(POI)')} {n}/{trk}{why}")
    hid = stt.get("hidden") or {}
    if hid:
        hn = stt.get("hidNear") or {}
        parts.append("hidden species " + ",".join(f"#{k}x{v}" for k, v in sorted(hid.items(), key=lambda kv: -kv[1])[:8])
                     + f" nearest apple one {hn.get('m')} m" + (f" ({hn.get('bad')} unreadable)" if hn.get("bad") else ""))
    if parts and parts != base.get("lasttypes"):
        base["lasttypes"] = parts
        w("TYPES on map/tracked: " + " | ".join(parts))
    # per-minute line for minute-by-minute rates
    minute = time.strftime("%H:%M")
    if base.get("minute") != minute:
        srv = (stt.get("srv") or {}).get("caught", -1)
        sen = (stt.get("srv") or {}).get("enc", -1)   # the server's NumPokemonEncountered: encountered - caught = its flees
        via0 = stt.get("via") or {}
        if base.get("minute"):
            sd = srv - base["ms"] if srv >= 0 and base.get("ms", -1) >= 0 else "?"
            se = sen - base["mse"] if sen >= 0 and base.get("mse", -1) >= 0 else "?"
            w(f"MINUTE {base['minute']} caught={c - base.get('mc', 0)} fled={st['fled'] - base.get('mf', 0)} "
              f"dust=+{st['dust'] - base.get('md', 0)} | server caught=+{sd} encountered=+{se} opens=+{st['opened'] - base.get('mo', 0)} "
              f"throws=+{st['thrown'] - base.get('mt', 0)} order={stt.get('order')} openMs={stt.get('openMs')}"
              f" replies via {stt.get('via') or {}}")
            enc_all = sum(v for k, v in via0.items() if k.startswith("enc:") and not k.endswith(":MergeFrom"))
            enc_mf = via0.get("enc:MergeFrom", 0)
            d_all, d_mf = enc_all - base.get("mva", 0), enc_mf - base.get("mvm", 0)
            if d_all >= 3 and d_mf == 0:
                w(f"REPLY PATH: {d_all} encounter replies came without MergeFrom this minute -- heard through the other "
                  f"parse method (the build before 2026-11-10 13:52 caught nothing in this state)")
            base.update(mva=enc_all, mvm=enc_mf)
        base.update(minute=minute, mc=c, mf=st["fled"], md=st["dust"], mo=st["opened"], mt=st["thrown"], ms=srv, mse=sen)
    why = balls_why(it, stt)
    via = stt.get("via") or {}
    hist = base.setdefault("hist", deque(maxlen=12))
    hist.append((time.time(), stt["frame"], st["opened"], st["thrown"], c,
                 sum(v for k, v in via.items() if k.startswith(("enc:", "other:")))))
    if not why:
        why = why_idle(list(hist), stt, flag("catch"), flag("spin"))
        if why.startswith("no Pokemon") and " leaving " in _BS["note"]:   # the map is full, the saver is passing them by
            why = "no Pokemon worth a ball in range (saving balls: " + _BS["note"].split(": ", 1)[-1] + ")"
        kind = why.split(":")[0].split(" (")[0]   # log each kind once when it starts, not every 10 s
        if kind != base.get("whykind"):
            base["whykind"] = kind
            if why and not why.startswith("no Pokemon"):
                # spins alone are not a catching problem (11-16: "NOT CATCHING: spins are being refused" while it caught 5-7/min)
                w(f"{'NOT SPINNING' if why.startswith(SPIN_WHY) else 'NOT CATCHING'}: {why}")
    else:
        base["whykind"] = ""
    why = dust_why(starpiece_why(why, time.time()), list(hist), flag("catch"))
    # The app's counters are the session totals (the log line above stays this attach's own numbers: its readers count
    # on that). The loop feeds the totals every second; this report's numbers go in too, so the line is never behind it.
    tot_note({"caught": c, "fled": st["fled"], "spins": sp["ok"], "xp": sp["xp"], "items": sp["items"], "dust": st["dust"]},
             t0, time.time(), clock=False)
    _STATE["rest"] = (max(0, sp["inRange"] - sp["cooling"]), sp["cooling"], dict(it), SP.get("last"), dust_only(),
                      dust_checked(time.time()))
    state(why, counters_line(tot_view(), *_STATE["rest"]))


def session_loop(w, done_ids, base):
    """One attach. Returns when the link drops, a pause is requested or the game leaves the screen."""
    wait_while_paused(w)
    # wait here instead of exiting: the supervisor only looked every 30 s, which made every game restart slow
    if not wait_attachable(w, base):
        return
    pid, age = game_pid_age()
    if age is None:
        w("could not read PoGo's age -- waiting 20s to be safe")
        time.sleep(20)
    elif age < COLD_AGE_S:
        w(f"PoGo started {age:.0f}s ago -- waiting {COLD_AGE_S - age:.0f}s before attaching")
        time.sleep(COLD_AGE_S - age)
    if paused_until():   # a pause may have landed during the waits above -- honour it before attaching
        return
    if not attachable(look_now()):   # it left the screen (or closed) during those waits: wait for it again first
        return
    SHINYFIELD["checked"] = False   # STARDUST ONLY leaves nothing alone before THIS attach's shiny check has run (below)
    t_att = time.time()
    sess, _ = pg.get_session()
    SESS["s"] = sess
    dropped = {"why": None}
    sess.on("detached", lambda reason, crash=None: dropped.__setitem__("why", str(reason)))
    sc = sess.create_script(JS)
    sc.on("message", lambda m, data: w(f"JS ERROR {m.get('description', m)} {str(m.get('stack', ''))[:300]}") if m.get("type") == "error" else None)
    sc.load()
    st = sc.exports_sync.install(cfg_now(), list(done_ids), revealed_load())
    if not st.get("pump"):
        # A game update can break the lookup until a fix ships: 0.435.0 (2026-10-29) re-attached every 6 s, 130+ times.
        base["ifails"] = base.get("ifails", 0) + 1
        delay = min(600, 5 * 2 ** (base["ifails"] - 1))
        w(f"install failed: {st} -- retrying in {delay}s")
        state(f"the catcher can't hook this game version (missing {', '.join(st.get('missing') or []) or 'its main hook'}), "
              f"next try in {delay}s")
        release(sess)
        end = time.time() + delay
        while time.time() < end:   # a line every 2 min: run_catch.sh restarts a catcher whose log is silent 240 s
            time.sleep(max(0, min(120, end - time.time())))
            if time.time() < end:
                w(f"install still failing -- next try in {int(end - time.time())}s")
        return
    base["ifails"] = 0
    base["attached_at"] = time.time()
    base.pop("hist", None)
    base.update(mva=0, mvm=0, whykind="")
    w(f"reply types hooked: {', '.join(st.get('otherTypes') or [])}")
    w(f"attached pid={pid} age={age and int(age)}s in {time.time() - t_att:.1f}s | hooks={st.get('hooks')} "
      f"award={st.get('award')} bag={st.get('bag', 'ItemBag')} berries={st.get('berries')} tap={st.get('tap')} apples={st.get('apples')} mighty={st.get('mighty')}")
    if not st.get("award"):
        w(f"award fields: catchOut=[{st.get('catchOutFields')}] award=[{st.get('awardFields')}]")
    mk = st.get("mighty") or {}   # shinyOf() reads WildPokemon -> PokemonProto.display -> PokemonDisplayProto.Shiny
    lost = [k for k in ("wildPokemon", "display", "shiny") if not (isinstance(mk.get(k), int) and mk[k] >= 0)]
    SHINYFIELD["ok"] = not lost and not SHINYFIELD["suspended"]
    SHINYFIELD["checked"] = True
    wx_load(f"{game_version(pid)} offsets {mk.get('wildPokemon')}/{mk.get('display')}/{mk.get('wx')}",
            not [k for k in ("wildPokemon", "display", "wx") if not (isinstance(mk.get(k), int) and mk[k] >= 0)])
    if lost:
        w(f"SHINY LOOK off: {', '.join(lost)} offset not found -- skipped species stay unopened (a shiny of one can be missed)")
    elif SHINYFIELD["suspended"]:
        w("SHINY LOOK stays off: its shiny read was distrusted earlier in this run (SHINY LOOK suspended)")
    t0 = time.time()
    cfg = cfg_now()
    sc.exports_sync.cfg(cfg)   # the install ran before this attach's shiny check: push its outcome either way
    if cfg.get("abKey"):   # the arm in force from the start (a restart mid-block logs no flip)
        w(f"A/B {cfg['abKey']}={cfg[cfg['abKey']]} (block of {cfg.get('abBlockS')} s, at start)")
    dust_update(time.time(), w, attach=True)   # the species table: checked against upstream, in a child process
    last_rep, last_frame, idle = 0, None, 0
    while dropped["why"] is None:
        c = cfg_now()
        if c != cfg:
            ab = c.get("abKey")
            if ab and c.get(ab) != cfg.get(ab):
                w(f"A/B {ab}={c[ab]} (block of {c.get('abBlockS')} s)")
            if any(c[k] != cfg[k] for k in FLAGS):
                w("toggles: " + " ".join(f"{k}={c[k] if isinstance(c[k], str) and c[k] else 'on' if c[k] else 'off'}" for k in FLAGS))
            cfg = c
            sc.exports_sync.cfg(c)
        ballsave_log(w, time.time())
        wx_tick(time.time(), w)
        dust_update(time.time(), w)
        dust_log(w)
        d = sc.exports_sync.drain()
        counters_tick(d.get("tot"), t0, time.time(), cfg.get("catch"), w)
        for line in d["log"]:
            w(dust_boost_note(line))
            starpiece_seen(line, w)
            wx_seen(line, time.time())
            if line.startswith("SHINY LOOK suspended"):   # off for the rest of this run: a re-attach must not trust the read again
                SHINYFIELD.update(ok=False, suspended=True)
        if d.get("led") or d.get("pos"):
            ledger_write(d.get("led") or [], d.get("pos") or [], pid)
        done_ids.extend(d["done"])
        if d.get("revealed"):
            revealed_add(d["revealed"])
        for t in d["tap"]:
            w(f"TAP {t}")
            if t.startswith("MOVED "):
                _, lat, lng = t.split()
                teleport(lat, lng, w)
        if time.time() - last_rep >= 10:
            last_rep = time.time()
            stt = sc.exports_sync.stats()
            u = usable_balls(stt.get("items") or {})
            if u is not None:          # the first read after an attach has no item counts yet: keep the last known count
                BALLS["usable"] = u
                BALLS["items"] = stt.get("items") or {}   # reserve_floors spreads the plan's reserve over what is in the bag
            if stt["ready"]:
                report(w, stt, t0, base)
            else:
                w(f"waiting for the map ({stt['stale']})")
                state("starting: waiting for the game map to load")
            # frame counter frozen = game backgrounded / screen off: poll slower (battery)
            idle = idle + 1 if stt["frame"] == last_frame else 0
            last_frame = stt["frame"]
        for _ in range(5 if idle >= 3 else 1):
            time.sleep(1)
            if paused_until() or WATCH["off"] >= OFF_LOOKS:
                break
        if paused_until():
            w("pause requested -- detaching")
            release(sess)
            base["detached_at"] = time.time()
            return
        if WATCH["off"] >= OFF_LOOKS:   # ask 6: detach while the game still answers; behind other apps Android freezes it
            lk = WATCH["look"]
            w(f"the game left the screen ({lk['what'] if lk else 'what is on screen could not be read'}) -- detaching; "
              f"attaching again when it is back on screen")
            state(off_screen_why(lk))
            release(sess)
            base["detached_at"] = time.time()
            return
    up = time.time() - base.get("attached_at", 0)
    base["detached_at"] = time.time()
    base["quick"] = base.get("quick", 0) + 1 if up < QUICK_S else 0
    w(f"--- link drop after {up:.0f}s attached: {dropped['why']} -- re-attaching ---")
    if base["quick"] >= 2:
        w(f"!!! SAFETY HOLD: PoGo died within {QUICK_S}s of our attach {base['quick']}x in a row -- not attaching "
          f"for {HOLD_S // 60} min (toggle catching off/on to override)")
        # The override is watched HERE: with Apples always on, catch-off no longer ends this process, so the hold sat out its
        # 30 min through three off/on toggles in the app (2026-10-29 05:11-05:15).
        end, mt0, n = time.time() + HOLD_S, flag_mtime("catch"), 0
        state(f"safety pause, PoGo died twice right after attaching ({HOLD_S // 60} min left; switch Catch off and on to resume)")
        while time.time() < end:
            time.sleep(1)
            n += 1
            if flag_mtime("catch") != mt0:
                w("safety hold lifted: catching was switched in the app")
                break
            if n % 60 == 0:
                w(f"safety hold ({int(end - time.time()) // 60} min left)")
                state(f"safety pause, PoGo died twice right after attaching ({int(end - time.time()) // 60} min left; "
                      f"switch Catch off and on to resume)")
        base["quick"] = 0


def main():
    for sg in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sg, graceful)
    w = Log(LOG)
    w(f"===== catcher start (rebuilt) openMs={CFG['openMs']} =====")
    dust_table(time.time())   # the stardust table: loaded now, PoGo open or not, so the app's levels file is there
    dust_news(w)
    tot_load(time.time())     # the app's counters carry on from where the last run of this program left them
    _STATE["counters"] = counters_line(tot_view(), *_STATE["rest"])   # ... from the first line on, not from the first report
    atexit.register(lambda: tot_save(time.time(), force=True))        # and this run's end (a deploy, a stop) loses nothing
    v = tot_view()
    w(f"counters: {v['caught']} caught, +{v['dust']} stardust since {time.strftime('%m-%d %H:%M', time.localtime(v['since']))}"
      f" ({int(v['up'])} s of catching)")
    done_ids = deque(maxlen=4000)   # handled encounters survive a re-attach (and a detach off screen): never re-open one
    base = {}
    fails, bad = 0, {"pid": None, "n": 0}
    threading.Thread(target=watch_loop, name="screen-watch", daemon=True).start()
    for _ in range(50):   # its first look (~0.2 s), so the first wait does not report "no look yet"
        if WATCH["look"]:
            break
        time.sleep(0.1)
    while True:
        t_call = time.time()
        try:
            session_loop(w, done_ids, base)
            fails = 0
        except SystemExit:
            raise
        except Exception as e:
            fails += 1
            # PoGo up but its game library not loaded (still starting, or stuck): attach less often. 2026-09-29 22:58 it stayed
            # unloaded for 5 min while we attached 21 times ("cannot read property 'asms' of null").
            slow = "libil2cpp.so not loaded" in str(e)
            delay = min(60, 4 * fails) if slow else min(15, 2 * fails)
            try:
                if SESS["s"]:
                    SESS["s"].detach()
            except Exception:
                pass
            base["detached_at"] = time.time()
            if base.get("attached_at", 0) >= t_call:   # it failed after this call had attached: not an attach that failed
                bad.update(pid=None, n=0)
            else:
                n = failed_attach(bad, (look_now() or {}).get("pid"))
                if n >= ATTACH_TRIES:
                    w(f"--- error: {str(e)[:120]} ---")
                    hold_bad_pid(w, bad["pid"], n, e)
                    bad.update(pid=None, n=0)
                    fails = 0
                    continue
            w(f"--- error: {str(e)[:120]} -- retry in {delay}s ---")
            state(f"can't reach the game ({str(e).splitlines()[0][:60] if str(e) else type(e).__name__}), retrying in {delay}s")
            time.sleep(delay)


main()
