"""Rocket Battle runner: the AutoCatcher app's Rocket Battle switch (Benny 2026-12-02: "work like gym mode, fastest and most
effective ways to win"; 12-04: "add this feature as a button within the autocatcher app. with options").

Tick-only, the gym tapper's way: ONE hook (Scheduler.LateUpdate); every game call is il2cpp_runtime_invoke from that tick
with an exception slot. No hook on any Incident / Combat / Encounter class. NO SCREEN TAPS (Benny 12-03: "all these actions
need to happen in game"): every action is the game's own method, called on the game's thread.

  map      live Rocket stops (the game's map directory) -> the next one by the options -> GPS Joystick TELEPORT (when
           jumps are on) -> the grunt FIGURE's own tap; a tap that bounces ("Walk closer") is tapped again, never a new jump
  party    the game tells the grunt's character and its first Pokemon -> rocket_counters ranks the LIVE bag (real seconds
           to win, PvP numbers) -> the two best + the buddy last (or the three best) -> healed to 90 % -> written into
           the party on screen (BattleParty.SwapPokemonIntoSlot), read back, and only then Submit
  battle   fast attacks through the battle's own gesture handler; a charged move only when it is the fastest defeat
           (grunts never shield); shields answered; the minigame's own hit counter; a swap to the better counter
  after    rewards -> the shadow Pokemon's encounter -> Premier Balls; a leader's "Use your Rocket Radar?" -> YES

THE SWITCH (the phone; run_rocket.sh starts this with --switch and --status):
  --switch FILE   run only while FILE holds 1. Off = the battle in progress is finished, then it lets go of the game.
                  The options are read from the app's files, live, between battles:
                    pogo_rocket_target.on  all | leaders | grunts    (leaders = only the grunts a Rocket Radar needs)
                    pogo_rocket_stop.on    N = stop after N wins (leaders: N leaders); 0 = no count
                    pogo_rocket_range.on   metres it may jump (2500); 0 = no jumps: only Rocket stops already in reach
                    pogo_rocket_buddy.on   1 = the buddy fights last (slot 3); 0 = the three best
                    pogo_rocket_quick.on   1 = the charged-move minigame ends as soon as it is Excellent; 0 = it runs out
  --status FILE   one line for the app's tile, rewritten at least every 12 s
  exit code 0 = the switch (or Gym Battle) stopped it, or the game went away; 86 = it STOPPED itself (last line "STOP: why");
  87 = the count is reached (last line "DONE: what"). Giovanni (the Super Rocket Radar) is never fought.

  python tools/rocket_run.py --preflight        READ-ONLY: attach, read the map / the bag / the buddy, rank a team, unload
  python tools/rocket_run.py [--target T] [--stop-after N] [--radius M] [--no-buddy] [--full-minigame] [--max N]
        the PC (adb), no switch: stop it with a file tools/rocket_state/stop.   --hold = report the party screen only.
The same file runs on the PC and on the phone (on_phone.py swaps adb for a root shell there). tools/ROCKET.md has the rest.
"""
import argparse
import json
import math
import os
import re
import statistics
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))
import cutoff_hunt as ch  # noqa: E402  (adb / the phone's root shell, fix, meters, api -- the joystick helpers gym mode uses)
import dump_game_limits as dl  # noqa: E402
import live_graph_js as lg  # noqa: E402
import on_phone as op  # noqa: E402  (this runner ON the phone: a root shell instead of adb, the game's local gadget)
import pogo_il2cpp as pg  # noqa: E402
import rocket_counters as rc  # noqa: E402

if op.ON_PHONE:                                          # Termux: the phone's pogo_il2cpp looks for the game through adb (there is none)
    op.install(pg)

OKTOP = ("MainMenuGuiController", "PgoToastGuiController", "(none)", "ChallengeMilestoneGuiController",
         "QuestUpdateToastGuiController", "RewardItemToastListGuiController")

JS = dl.JS.split("rpc.exports = {")[0] + lg.JS + r"""
var NS = f('il2cpp_class_get_namespace', 'pointer', ['pointer']);
var CFN = f('il2cpp_class_from_name', 'pointer', ['pointer', 'pointer', 'pointer']);
var MFN = f('il2cpp_class_get_method_from_name', 'pointer', ['pointer', 'pointer', 'int']);
var TN = f('il2cpp_type_get_name', 'pointer', ['pointer']);
var RINV = f('il2cpp_runtime_invoke', 'pointer', ['pointer', 'pointer', 'pointer', 'pointer']);
var OGC = f('il2cpp_object_get_class', 'pointer', ['pointer']);
var THA = f('il2cpp_thread_attach', 'pointer', ['pointer']);
var CEC = f('il2cpp_class_get_element_class', 'pointer', ['pointer']);
var CVS = f('il2cpp_class_value_size', 'int', ['pointer', 'pointer']);
var CPAR = f('il2cpp_class_get_parent', 'pointer', ['pointer']);
var MGP = f('il2cpp_method_get_param', 'pointer', ['pointer', 'uint32']);
var CGT = f('il2cpp_class_get_type', 'pointer', ['pointer']), TGO = f('il2cpp_type_get_object', 'pointer', ['pointer']);
var CGMS = f('il2cpp_class_get_methods', 'pointer', ['pointer', 'pointer']), MGNM = f('il2cpp_method_get_name', 'pointer', ['pointer']);
var MPCN = f('il2cpp_method_get_param_count', 'uint32', ['pointer']);
function methodSig(k, name, types) {   /* the overload whose parameter type names are exactly 'types' (no generic look-alikes) */
  var it = Memory.alloc(PS); it.writePointer(NULL); var m;
  while (!(m = CGMS(k, it)).isNull()) {
    if (cs(MGNM(m)) !== name || MPCN(m) !== types.length) continue;
    var ok = true; for (var i = 0; i < types.length && ok; i++) ok = cs(TN(MGP(m, i))) === types[i];
    if (ok) return m;
  }
  return null;
}
var CGF = f('il2cpp_class_get_fields', 'pointer', ['pointer', 'pointer']), FGN = f('il2cpp_field_get_name', 'pointer', ['pointer']);
var SGV = f('il2cpp_field_static_get_value', 'void', ['pointer', 'pointer']);
var FEXC = EX['il2cpp_format_exception'] ? f('il2cpp_format_exception', 'void', ['pointer', 'pointer', 'int']) : null;
function full(k) { var n = cs(NS(k)); return (n ? n + '.' : '') + cs(IL.className(k)); }
function short(k) { return cs(IL.className(k)); }
function byName(ns, name) {
  var sp = Memory.alloc(PS), a = IL.asms(IL.domain(), sp), n = sp.readU32(), nsp = Memory.allocUtf8String(ns), nmp = Memory.allocUtf8String(name);
  for (var i = 0; i < n; i++) { var k = CFN(IL.asmImage(a.add(i * PS).readPointer()), nsp, nmp); if (!k.isNull()) return k; }
  return null;
}
function tname(x) { return cs(TN(x.t)); }
function fieldBy(k, pred) { var r = -1; fieldsOf(k).forEach(function (x) { if (r < 0 && pred(x.name, tname(x))) r = x.off; }); return r; }
function str(p) { try { return p.isNull() ? '' : p.add(20).readUtf16String(p.add(16).readS32()); } catch (e) { return ''; } }
function methodOn(k, name, argc) { var kk = k; while (kk && !kk.isNull()) { var m = MFN(kk, Memory.allocUtf8String(name), argc); if (!m.isNull()) return m; kk = CPAR(kk); } return null; }
function enumLits(k) {
  var it = Memory.alloc(PS), fd, out = {}; it.writePointer(NULL);
  while ((fd = CGF(k, it)) && !fd.isNull()) { var nm = cs(FGN(fd)); if (nm === 'value__') continue; var b = Memory.alloc(8); b.writeS64(0); SGV(fd, b); out[nm] = b.readS32(); }
  return out;
}
var EXC = Memory.alloc(PS), EXC_TXT = Memory.alloc(512), NEXC = 0;
function call(m, obj, what, args) {
  if (!m) { say('nomethod', what); return null; }
  EXC.writePointer(NULL);
  var ap = NULL;
  if (args && args.length) { ap = Memory.alloc(PS * args.length); for (var i = 0; i < args.length; i++) ap.add(PS * i).writePointer(args[i]); }
  var r = RINV(m, obj, ap, EXC), ex = EXC.readPointer();
  if (ex.isNull()) return r;
  var msg = ''; try { if (FEXC) { EXC_TXT.writeU8(0); FEXC(ex, EXC_TXT, 511); msg = EXC_TXT.readUtf8String(); } } catch (e) {}
  if (NEXC++ < 80) say('exc', what + ': ' + msg.split('\n')[0].slice(0, 200));
  return null;
}
function unboxB(r) { return r && !r.isNull() ? !!r.add(16).readU8() : null; }
function unboxI(r) { return r && !r.isNull() ? r.add(16).readS32() : null; }
function unboxL(r) { return r && !r.isNull() ? r.add(16).readS64().toNumber() : null; }
function say(k, t, extra) { var o = {k: k, t: Date.now(), m: t}; if (extra) for (var x in extra) o[x] = extra[x]; send(o); }
function isA(o, k) { try { return !!k && !o.isNull() && o.readPointer().equals(k); } catch (e) { return false; } }
function ptrField(o, k, typeRe) {
  var r = NULL; fieldsOf(k).forEach(function (x) { if (r.isNull() && typeRe.test(tname(x))) { try { r = o.add(x.off).readPointer(); } catch (e) {} } }); return r;
}
/* Only REFERENCE fields are followed (12-02 23:08: an enum read as a pointer went into il2cpp_object_get_class -> SIGSEGV). */
var REFOK = {};
function isRefField(x) {
  if (x.te === 0x12 || x.te === 0x1c || x.te === 0x1d || x.te === 0x14) return true;
  if (x.te !== 0x15) return false;
  var key = x.tn; if (REFOK[key] === undefined) { var c = IL.classFromType(x.t); REFOK[key] = !c.isNull() && !IL.isValueType(c); }
  return REFOK[key];
}
function findAll(o, want, depth, seen, out, cap) {   /* every object of class name 'want' within depth (reference fields, arrays' first 32) */
  if (o.isNull() || depth < 0 || out.length >= cap) return;
  var key = o.toString(); if (seen[key]) return; seen[key] = 1;
  var k; try { k = OGC(o); } catch (e) { return; }
  if (short(k) === want) { out.push(o); return; }
  if (cs(IL.className(k)).slice(-2) === '[]') {
    var ek = CEC(k); if (ek.isNull() || IL.isValueType(ek)) return;
    var n = o.add(24).readU32();
    for (var i = 0; i < n && i < 32; i++) { var e = o.add(32 + i * PS).readPointer(); if (!e.isNull()) findAll(e, want, depth - 1, seen, out, cap); }
    return;
  }
  fieldsOf(k).forEach(function (x) {
    if (out.length >= cap || !isRefField(x)) return;
    try { var p = o.add(x.off).readPointer(); if (!p.isNull()) findAll(p, want, depth - 1, seen, out, cap); } catch (e) {}
  });
}
function findObj(o, want, depth) { var out = []; findAll(o, want, depth, {}, out, 1); return out.length ? out[0] : NULL; }

var K = {}, O = {}, M = {}, ROOT = null, GLS = [], DIR = null;
var CHAIN = '', NODES = [], TOP = '', TOPO = NULL, LAST = 0, BUSY = false, ERRS = 0;
var STOPS = {}, STOPS_AT = 0, OPEN_REQ = null, AUTO = false, HOLD = false, PH = 'other', ROCKET_AT = 0, MAP_SINCE = 0;
var P = {w: NULL}, TEAMQ = null, B = {chargeAt: 0, shieldAt: 0, chalFor: '', chal: NULL, chalTry: 0}, R = {at: 0, n: 0}, E = {throwAt: 0};
var STAT = {charged: 0, shields: 0, throws: 0, opened: 0, heals: 0, submits: 0};
var THROW = Memory.alloc(16), U64B = Memory.alloc(8), I32B = Memory.alloc(4), I32C = Memory.alloc(4), BOOLB = Memory.alloc(4);
var IBAG = null, BUDSVC = null, PP = null, ITEM = {}, ITEM_NAME = {}, BUD = {id: null, at: 0};
var ONEW = f('il2cpp_object_new', 'pointer', ['pointer']), ANEW = f('il2cpp_array_new', 'pointer', ['pointer', 'size_t']);
var GCH = f('il2cpp_gchandle_new', 'uint32', ['pointer', 'int']);
var WB = EX['il2cpp_gc_wbarrier_set_field'] ? f('il2cpp_gc_wbarrier_set_field', 'void', ['pointer', 'pointer', 'pointer']) : null;
var HIT = NULL, HITN = 6, EN = {max: 0, hp: 0, drops: []}, A_AR = 0, ALLY = {e: -1, hp: 0, max: 0};
var MD = {gui: NULL, open: false}, TXO = {}, SIDE_TOLD = false, FASTMG = false, CHM = [null, null], BATTLE_CH = 0;

function walk() {
  var names = [], nodes = [], cur = ROOT, g = 0;
  while (cur && !cur.isNull() && g++ < 30) { names.push(cs(cur.readPointer().add(0x10).readPointer())); nodes.push(cur); cur = cur.add(O.gsChild).readPointer(); }
  NODES = nodes; return names.join(' > ');
}
function node(re) { var names = CHAIN.split(' > '); for (var i = names.length - 1; i >= 0; i--) if (re.test(names[i])) return NODES[i]; return NULL; }
function topGui() { for (var i = 0; i < GLS.length; i++) { var r = call(M.topGui, GLS[i], 'TopGui'); if (r && !r.isNull()) return r; } return NULL; }
function guiOpen(g) { try { return g.add(O.guiState).readS32() === 2; } catch (e) { return false; } }
function dictEntries(D) {
  var out = []; if (D.isNull()) return out;
  if (O.dE === undefined) {
    fieldsOf(OGC(D)).forEach(function (x) { if (x.name === '_entries' || x.name === 'entries') O.dE = x.off; if (x.name === '_count' || x.name === 'count') O.dC = x.off; });
    var ents = D.add(O.dE).readPointer(), ek = CEC(OGC(ents)), al = Memory.alloc(4);
    O.dEsz = CVS(ek, al);
    fieldsOf(ek).forEach(function (x) { if (x.name === 'hashCode') O.dH = x.off - 16; if (x.name === 'value') O.dV = x.off - 16; if (x.name === 'key') O.dK = x.off - 16; });
  }
  var e0 = D.add(O.dE).readPointer(), n = D.add(O.dC).readS32();
  for (var i = 0; i < n && i < 5000; i++) { var e = e0.add(0x20 + O.dEsz * i); if (e.add(O.dH).readS32() < 0) continue; out.push([e.add(O.dK).readPointer(), e.add(O.dV).readPointer()]); }
  return out;
}
function npcOf(ms) {   /* the grunt FIGURE at the stop: stop.<MapPlaceNpcHelper> -> <NpcDecoration> -> NpcPlayerMapPlaceDecoration (tapGesture) */
  try {
    var h = ms.add(O.stopNpcHelper).readPointer(); if (h.isNull()) return NULL;
    var nd = h.add(O.helperDeco).readPointer(); if (nd.isNull()) return NULL;
    var d = isA(nd, K.Deco) ? nd : findObj(nd, 'NpcPlayerMapPlaceDecoration', 4); if (d.isNull()) return NULL;
    var tg = d.add(O.decoTap).readPointer(); if (tg.isNull()) return NULL;
    return tg.add(O.tapInv).readPointer().isNull() ? NULL : d;
  } catch (e) { return NULL; }
}
function tapGrunt(ms) {
  var d = npcOf(ms); if (d.isNull()) return 'no grunt figure at the stop yet';
  var tg = d.add(O.decoTap).readPointer(), dlg = tg.add(O.tapInv).readPointer();
  var inv = methodOn(OGC(dlg), 'Invoke', 2); if (!inv) return 'no Invoke on the tap delegate';
  return call(inv, dlg, 'GruntTap', [tg, NULL]) === null ? 'grunt tap threw' : 'grunt tapped';
}
function readStops() {
  var D0 = DIR.add(O.dirStops).readPointer(), out = {};
  dictEntries(D0).forEach(function (kv) {
    var ms = kv[1]; if (ms.isNull()) return;
    if (!unboxB(call(M.isActive, ms, 'IsIncidentActive'))) return;
    var fd = ms.add(O.msFort).readPointer(); if (fd.isNull()) return;
    var fid = str(kv[0]), inr = unboxB(call(M.inRange, ms, 'InRange'));
    out[fid] = {fid: fid, lat: fd.add(O.fLat).readDouble(), lng: fd.add(O.fLng).readDouble(), type: unboxI(call(M.incType, ms, 'ActiveIncidentType')),
                ch: unboxI(call(M.npc, ms, 'NPCCharacter')), inrange: inr, obj: ms, fig: inr ? !npcOf(ms).isNull() : false};
  });
  STOPS = out; STOPS_AT = Date.now();
}

/* ---- the bag, the buddy, heals: gym mode's own pieces (gym_tapper.py) ---- */
function protoOffs() { if (PP) return PP; PP = {}; fieldsOf(K.Poke).forEach(function (x) { var n = x.name.replace(/_$/, ''); PP[n.charAt(0).toLowerCase() + n.slice(1)] = x.off; }); return PP; }
function pbag() { if (!IBAG || !isA(IBAG, K.ItemBagImpl)) return NULL; var b = IBAG.add(O.ibPokeBag).readPointer(); return isA(b, K.PokemonBagImpl) ? b : NULL; }
function liveProto(id) {
  var b = pbag(); if (b.isNull() || !M.getPokemon) return null;
  U64B.writeU64(new UInt64(String(id)));
  var r = call(M.getPokemon, b, 'GetPokemon', [U64B]);
  return r && !r.isNull() && r.readPointer().equals(K.Poke) ? r : null;
}
function pid(p) { return p.add(protoOffs().id).readU64().toString(); }
function hpOf(p) { var o = protoOffs(); return [p.add(o.stamina).readS32(), p.add(o.maxStamina).readS32()]; }
function usableNoHp(p) {   /* not in a gym, not at a Power Spot, not an egg / bad, not a fused part (gym mode's rule, HP aside) */
  var o = protoOffs();
  return !str(p.add(o.deployedFortId).readPointer()) && (o.deployedStationId === undefined || !str(p.add(o.deployedStationId).readPointer()))
    && !p.add(o.isEgg).readU8() && !(o.isBad !== undefined && p.add(o.isBad).readU8()) && !(o.isComponent !== undefined && p.add(o.isComponent).readU8());
}
function itemCount(it) { if (!isA(IBAG, K.ItemBagImpl)) return 0; I32C.writeS32(it); var r = call(M.itemCount, IBAG, 'GetItemCount', [I32C]); return r && !r.isNull() ? r.add(16).readS32() : 0; }
function chooseItem(hp, mx) {   /* gym mode: fainted -> Max Revive, else Revive; hurt -> the smallest potion that covers it */
  if (hp <= 0) return itemCount(ITEM.MaxRevive) > 0 ? ITEM.MaxRevive : (itemCount(ITEM.Revive) > 0 ? ITEM.Revive : 0);
  var miss = mx - hp, ladder = [[ITEM.Potion, 20], [ITEM.SuperPotion, 50], [ITEM.HyperPotion, 200], [ITEM.MaxPotion, 1e9]];
  for (var i = 0; i < ladder.length; i++) if (miss <= ladder[i][1] && itemCount(ladder[i][0]) > 0) return ladder[i][0];
  for (var j = ladder.length - 1; j >= 0; j--) if (itemCount(ladder[j][0]) > 0) return ladder[j][0];
  return 0;
}
function healOne(id) {
  var p = liveProto(id); if (!p) return 'gone';
  var h = hpOf(p); if (h[1] <= 0 || h[0] >= 0.9 * h[1]) return 'ok';
  var it = chooseItem(h[0], h[1]); if (!it) return 'no potions / revives';
  I32B.writeS32(it); U64B.writeU64(new UInt64(String(id)));
  var ok = call(M.useItem, IBAG, 'UseItemOnPokemon', [I32B, U64B]) !== null;
  STAT.heals++; say('heal', ITEM_NAME[it] + ' on ' + id + ' (' + h[0] + '/' + h[1] + ')' + (ok ? '' : ' -- threw'));
  return 'healing';
}
function buddyId() {
  var now = Date.now(); if (now - BUD.at < 20000) return BUD.id; BUD.at = now;
  try { if (BUDSVC && M.bWho) { var bp = call(M.bWho, BUDSVC, 'BuddyWho');
      if (bp && !bp.isNull()) { if (O.bpId === undefined) O.bpId = fieldBy(OGC(bp), function (n) { return n === 'BuddyPokemonId'; });
        var bid = bp.add(O.bpId).readU64().toString(); BUD.id = bid !== '0' ? bid : null; } } } catch (e) {}
  return BUD.id;
}

/* ---- the party screen ---- */
function teamIds(party) {
  var arr = party.add(O.bpTeam).readPointer(), out = []; if (arr.isNull()) return out;
  var n = arr.add(24).readU32(); for (var i = 0; i < n && i < 6; i++) { var p = arr.add(32 + i * PS).readPointer(); out.push(p.isNull() ? null : pid(p)); }
  return out;
}
function curPanel(w) {   /* the party page ON SCREEN: widget.dynoScrollRect.CurrentPageGui() (the carousel's own getter) */
  var dy = w.add(O.wDyno).readPointer(); if (dy.isNull()) return NULL;
  if (!M.curPage) M.curPage = methodOn(OGC(dy), 'CurrentPageGui', 0);
  var pg = call(M.curPage, dy, 'CurrentPageGui'); if (!pg || pg.isNull()) { sayOnce('page', 'CurrentPageGui returned null'); return NULL; }
  if (isA(pg, K.Panel)) return pg;
  var inner = findObj(pg, 'BattlePrepPartyPanel', 2);
  sayOnce('page', 'CurrentPageGui is ' + full(OGC(pg)) + (inner.isNull() ? ' (no panel inside)' : ' -> panel inside'));
  return inner;
}
var SAID = {};
function guiText(g) {   /* the words on a toast / dialog: its first TextMeshPro / UI Text */
  try { var out = []; ['TextMeshProUGUI', 'Text', 'I18nText'].forEach(function (cn) { if (out.length) return; findAll(g, cn, 4, {}, out, 6); });
    return out.map(function (t) { var o = fieldBy(OGC(t), function (n, ty) { return /^m_[Tt]ext$/.test(n) && ty === 'System.String'; }); return o >= 0 ? str(t.add(o).readPointer()) : ''; })
      .filter(function (x) { return x && x.length > 1; }).join(' | ').slice(0, 200); } catch (e) { return ''; }
}
function mdText(g) {   /* ModalDialog: title + message (UI Text m_Text); the game fills them as it opens */
  try {
    if (O.mdOffs === undefined) { O.mdOffs = []; var mk = OGC(g);
      ['titleText', 'verticalMessage', 'horizontalMessage'].forEach(function (f) { var o = fieldBy(mk, function (n) { return n === f; }); if (o >= 0) O.mdOffs.push(o); }); }
    var out = [];
    O.mdOffs.forEach(function (o) { var t = g.add(o).readPointer(); if (t.isNull()) return; var tk = OGC(t), key = tk.toString();
      if (TXO[key] === undefined) TXO[key] = fieldBy(tk, function (n, ty) { return /^m_[Tt]ext$/.test(n) && ty === 'System.String'; });
      if (TXO[key] >= 0) { var sp = t.add(TXO[key]).readPointer(); var s = sp.isNull() ? '' : str(sp); if (s) out.push(s); } });
    return out.join(' | ').slice(0, 200);
  } catch (e) { return ''; }
}
function sayOnce(k, t) { if (SAID[k] === t) return; SAID[k] = t; say('dbg', t); }
function pickTeam(team) {   /* the best usable ones, hurt or fainted (healed below); "buddy last" = two of them + the buddy in slot 3 */
  var o = protoOffs(), bud = buddyId(), full = [], need = [], budRow = null;
  if (BUDLAST && bud) { var bp = liveProto(bud); if (bp && usableNoHp(bp)) { var bh = hpOf(bp); if (bh[1] > 0) budRow = {id: bud, cp: bp.add(o.cp).readS32(), hp: bh[0], mx: bh[1], buddy: true}; } }
  var want = budRow ? 2 : 3;
  for (var i = 0; i < team.length && full.length < want; i++) {
    var id = team[i]; if (budRow && id === bud) continue;
    var p = liveProto(id); if (!p || !usableNoHp(p)) continue;
    var h = hpOf(p); if (h[1] <= 0) continue;
    if (h[0] <= 0 && itemCount(ITEM.MaxRevive) + itemCount(ITEM.Revive) <= 0) continue;   /* fainted and no revive left: the next one */
    full.push({id: id, cp: p.add(o.cp).readS32(), hp: h[0], mx: h[1]});
  }
  var picks = full.slice(0, want); if (budRow) picks.push(budRow);
  picks.forEach(function (x) { if (x.hp < 0.9 * x.mx) need.push(x.id); });
  return {picks: picks, need: need, buddy: bud, why: BUDLAST && !budRow ? (bud ? 'the buddy cannot fight right now' : 'no buddy is set') : ''};
}
function partyTick(now, psn) {
  var st = findObj(psn, 'CombatPokemonPartyState', 2); if (st.isNull()) return;
  var w = st.add(O.psWidget).readPointer(); if (w.isNull()) return;
  if (!P.w.equals(w)) { P = {w: w, stage: 0, at: now, healN: 0, healAt: 0}; TEAMQ = null; }
  if (P.stage === 0) {
    if (now - P.at < 300) return;
    var o = protoOffs(), info = {ch: st.add(O.psChar).readS32(), etype: unboxI(call(M.enemyType, w, 'EnemyTypeForTip')), buddy: buddyId()};
    var tp = call(M.enemyTip, w, 'EnemyPokemonForTip');
    if (tp && !tp.isNull() && isA(tp, K.Poke)) { info.tipDex = tp.add(o.pokemonId).readS32(); info.tipCp = tp.add(o.cp).readS32();
      var disp = o.pokemonDisplay !== undefined ? tp.add(o.pokemonDisplay).readPointer() : NULL;
      if (!disp.isNull()) { if (O.dispForm === undefined) O.dispForm = fieldBy(OGC(disp), function (n) { return /^form_?$/i.test(n); }); if (O.dispForm >= 0) info.tipForm = disp.add(O.dispForm).readS32(); } }
    var cp = curPanel(w), pans = cp.isNull() ? [] : [cp]; P.panels = pans;
    info.panels = pans.map(function (pn) { var bp = call(M.panelParty, pn, 'get_BattleParty'), num = unboxI(call(M.panelNum, pn, 'CurrentPartyNumber'));
      return {num: num, team: bp && !bp.isNull() ? teamIds(bp) : null}; });
    BATTLE_CH = info.ch || 0;
    send({k: 'partyinfo', info: info}); P.stage = 1; return;
  }
  if (P.stage === 1) { if (!TEAMQ) return; P.team = TEAMQ; TEAMQ = null; P.stage = 2; }
  if (P.stage === 2) {
    var r = pickTeam(P.team);
    if (r.need.length && P.healN < 15) { if (now - P.healAt > 1500) { P.healAt = now; P.healN++; r.need.forEach(function (id) { healOne(id); }); } return; }
    P.picks = r; P.stage = 3; return;
  }
  if (P.stage === 3) {
    P.stage = 4;
    var pk = P.picks.picks;
    if (pk.length < 3) { say('party', 'team not complete (' + pk.length + ' usable) -- NOT submitting', {picks: pk}); return; }
    if (P.picks.why) say('party', 'buddy last is on, but ' + P.picks.why + ': the three best fight');
    var panel = curPanel(P.w), party = panel.isNull() ? NULL : call(M.panelParty, panel, 'get_BattleParty');
    if (!party || party.isNull()) {   /* the carousel's index into the widget's own party list */
      var dy = P.w.add(O.wDyno).readPointer();
      if (!dy.isNull()) { if (!M.curIdx) M.curIdx = methodOn(OGC(dy), 'CurrentDescriptorIndex', 0);
        var idx = unboxI(call(M.curIdx, dy, 'CurrentDescriptorIndex')), L = P.w.add(O.wParties).readPointer();
        if (!L.isNull() && idx !== null) { var items = L.add(16).readPointer(), n = L.add(24).readS32();
          if (idx >= 0 && idx < n) party = items.add(32 + idx * PS).readPointer();
          say('party', 'via the party list: page ' + idx + ' of ' + n); } }
    }
    if (!party || party.isNull() || !isA(party, K.BParty)) { say('party', 'no party on screen -- NOT submitting'); return; }
    if (!party || party.isNull()) { say('party', 'no BattleParty -- NOT submitting'); return; }
    for (var s = 0; s < pk.length; s++) { var p = liveProto(pk[s].id); if (!p) { say('party', 'pick gone ' + pk[s].id); return; }
      I32B.writeS32(s); if (call(M.swapSlot, party, 'SwapPokemonIntoSlot', [p, I32B]) === null) { say('party', 'swap threw -- NOT submitting'); return; } }
    if (!panel.isNull()) { BOOLB.writeU8(1); call(M.refreshPickers, panel, 'RefreshPickers', [BOOLB]); }
    var got = teamIds(party), want = pk.map(function (x) { return x.id; });
    if (JSON.stringify(got.slice(0, 3)) !== JSON.stringify(want)) { say('party', 'read back ' + JSON.stringify(got) + ' != ' + JSON.stringify(want) + ' -- NOT submitting'); return; }
    say('party', 'team set: ' + pk.map(function (x) { return x.id + ' CP ' + x.cp + (x.buddy ? ' (buddy)' : ''); }).join(', '));
    send({k: 'teamset', ids: want});
    if (HOLD) { say('party', 'HOLD: not submitting'); return; }
    STAT.submits++; call(M.submit, P.w, 'SubmitButtonPressed');
  }
}

/* ---- the battle ---- */
function minigameLeft(bs) {
  var key = bs.toString(), now = Date.now();
  if (B.chalFor !== key && now - B.chalTry > 1500) { B.chalTry = now; B.chal = findObj(bs, 'ParticleTapInputChallenge', 4); if (!B.chal.isNull()) B.chalFor = key; }
  if (B.chal.isNull()) return 0;
  var r = unboxL(call(M.msLeft, B.chal, 'MsLeft')); return r || 0;
}
function enemyState(bs) { try { return sideMon(bs, O.vsOpp); } catch (e) { return null; } }
var DCACHE = {}, AMETH = {};
function dictVals(D) {   /* any Dictionary<K, ref>: [[key, value]] -- entry layout per dictionary class, from the game's own metadata */
  var out = []; if (D.isNull()) return out;
  var dk = OGC(D), key = dk.toString(), i = DCACHE[key];
  if (!i) { i = {}; fieldsOf(dk).forEach(function (x) { if (x.name === '_entries' || x.name === 'entries') i.e = x.off; if (x.name === '_count' || x.name === 'count') i.c = x.off; });
    var ents = D.add(i.e).readPointer(); if (ents.isNull()) return out;
    var ek = CEC(OGC(ents)), al = Memory.alloc(4); i.sz = CVS(ek, al);
    fieldsOf(ek).forEach(function (x) { if (x.name === 'hashCode') i.h = x.off - 16; if (x.name === 'value') i.v = x.off - 16; if (x.name === 'key') { i.k = x.off - 16; i.kt = x.te; } });
    DCACHE[key] = i; }
  var e0 = D.add(i.e).readPointer(); if (e0.isNull()) return out;
  var n = D.add(i.c).readS32();
  for (var j = 0; j < n && j < 64; j++) { var e = e0.add(0x20 + i.sz * j); if (e.add(i.h).readS32() < 0) continue; out.push([e.add(i.k).readPointer(), e.add(i.v).readPointer()]); }
  return out;
}
function sideMon(bs, field) {   /* BattleDirector.CurrentState.<ActiveAllies|ActiveOpponents>[*].ActivePokemonState (the game's getter) */
  var dir = ptrField(bs, K.BattleState, /IBattleDirector$/); if (dir.isNull()) return null;
  var st = call(M.dirState, dir, 'CurrentState'); if (!st || st.isNull()) return null;
  var acts = dictVals(st.add(field).readPointer());
  if (!acts.length && field === O.vsAlly && O.vsAll >= 0) {   /* Rocket battles: ActiveAllies is empty, the player is in AllActors */
    var opp = {}; dictVals(st.add(O.vsOpp).readPointer()).forEach(function (kv) { opp[kv[1].toString()] = 1; });
    var all = dictVals(st.add(O.vsAll).readPointer());
    acts = all.filter(function (kv) { return !kv[1].isNull() && !opp[kv[1].toString()]; });
    if (!SIDE_TOLD) { SIDE_TOLD = true; say('dbg', 'our side: ActiveAllies empty; AllActors ' + all.length + ', opponents ' + Object.keys(opp).length + ' -> ours ' + acts.length); }
  }
  if (!acts.length) return null;
  var actor = acts[0][1]; if (actor.isNull()) return null;
  var ak = OGC(actor), kk = ak.toString();   /* the local player's actor may be a subclass: its own getters, per class */
  if (!AMETH[kk]) AMETH[kk] = {act: methodOn(ak, 'get_ActivePokemonState', 0), sh: methodOn(ak, 'get_RemainingCombatShields', 0)};
  if (!AMETH[kk].act) return null;
  var ps = call(AMETH[kk].act, actor, 'ActivePokemonState'); if (!ps || ps.isNull()) return null;
  var sh = AMETH[kk].sh ? unboxI(call(AMETH[kk].sh, actor, 'RemainingCombatShields')) : null;
  var psh = O.bpsShields >= 0 ? ps.add(O.bpsShields).readS32() : null;
  return {hp: ps.add(O.bpsHp).readS32(), max: ps.add(O.bpsMax).readS32(), e: ps.add(O.bpsEnergy).readS32(), obj: ps.toString(), shields: sh, psh: psh, ps: ps};
}
function monInfo(ps) {   /* the PokemonProto behind a BattlePokemonState: id, dex, form, CP (plain reads of the live state) */
  try {
    if (O.bpsPoke === undefined) O.bpsPoke = fieldBy(K.BPS, function (n) { return n === '<Pokemon>k__BackingField'; });
    if (O.bpsPoke < 0) { sayOnce('moninfo', 'BattlePokemonState has no <Pokemon> field'); return null; }
    if (!ps) return null;
    var pp = ps.add(O.bpsPoke).readPointer(); if (pp.isNull()) return null;
    var pk = OGC(pp), key = pk.toString();
    if (!BPP[key]) {   /* BattlePokemonProto (or PokemonProto): species / display / cp / unique id, found by field type, once */
      var sc = {name: full(pk)};
      fieldsOf(pk).forEach(function (x) {
        if (sc.dex === undefined && /HoloPokemonId$/.test(x.tn)) sc.dex = x.off;
        if (sc.disp === undefined && /PokemonDisplayProto$/.test(x.tn)) sc.disp = x.off;
        if (sc.cp === undefined && /^cp_?$/i.test(x.name) && /Int32$/.test(x.tn)) sc.cp = x.off;
        if (sc.id === undefined && /UInt64$/.test(x.tn) && /^(id|pokemonId|uniqueId|pokemonUid|pokemonUniqueId)_?$/i.test(x.name)) sc.id = x.off;
      });
      BPP[key] = sc;
      say('dbg', sc.name + ': dex@' + sc.dex + ' display@' + sc.disp + ' cp@' + sc.cp + ' id@' + sc.id + ' | ' + fieldsOf(pk).map(function (x) { return x.name + ':' + x.tn.split('.').pop(); }).join(' ').slice(0, 700));
    }
    var S = BPP[key];
    var r = {id: S.id !== undefined ? pp.add(S.id).readU64().toString() : null, dex: S.dex !== undefined ? pp.add(S.dex).readS32() : 0,
             cp: S.cp !== undefined ? pp.add(S.cp).readS32() : 0, form: 0};
    var disp = S.disp !== undefined ? pp.add(S.disp).readPointer() : NULL;
    if (!disp.isNull()) { var dk = OGC(disp).toString(); if (DFORM[dk] === undefined) DFORM[dk] = fieldBy(OGC(disp), function (n) { return n === 'Form' || n === 'form_' || n === 'form'; });
      if (DFORM[dk] >= 0) r.form = disp.add(DFORM[dk]).readS32(); }
    return r;
  } catch (e) { return null; }
}
var OPP_OBJ = '', BPP = {}, DFORM = {}, BTXT = {}, BTOLD = '';
var DLG = {at: 0, n: 0}, FA = {at: 0, gap: 0, n: 0, miss: 0, gain: 0, lastInc: 0, period: 0, route: 'pressrel', since: 0, told: '', failed: {},
          ri: 0, fightMs: 0, lastTick: 0, triesOnRoute: 0, holdAt: 0, holding: false, landedRoute: '', flags: ''}, SWAPQ = null, SWAPQ_AT = 0, KD = 1;
var FA_ROUTES = ['pressrel', 'onpressed', 'hold', 'tap'], DIAG = false, DIAG_DONE = false, CALC = null, CH_T = 5000, ITEMS = {frag: -1, radar: -1, sradar: -1, at: 0}, IT_AT = 0;
var BUDLAST = true, DOFF = {form: -1, alignment: -1}, ROST = {want: false, nodes: null, i: 0, rows: [], n: 0}, ROST_MINCP = 1500;
function delegNames(d) {   /* who listens to a gesture's invoker: target class + method name (the delegate's own fields) */
  if (!d || d.isNull()) return 'none';
  try {
    var k = OGC(d), key = k.toString();
    if (!O.dg || O.dg.key !== key) O.dg = {key: key, list: fieldBy(k, function (n) { return n === 'delegates'; }), tgt: fieldBy(k, function (n) { return n === 'm_target'; }),
      mth: fieldBy(k, function (n, t) { return n === 'method' && /IntPtr$/.test(t); })};
    var list = [], arr = O.dg.list >= 0 ? d.add(O.dg.list).readPointer() : NULL;
    if (!arr.isNull()) { var n = arr.add(24).readU32(); for (var i = 0; i < n && i < 8; i++) list.push(arr.add(32 + i * PS).readPointer()); } else list.push(d);
    return list.map(function (x) { if (x.isNull()) return '?';
      var tg = O.dg.tgt >= 0 ? x.add(O.dg.tgt).readPointer() : NULL, mi = O.dg.mth >= 0 ? x.add(O.dg.mth).readPointer() : NULL;
      return (tg.isNull() ? '' : short(OGC(tg)) + '.') + (mi.isNull() ? '?' : cs(MGNM(mi))); }).join(', ');
  } catch (e) { return 'err ' + e; }
}
function invokeDel(d, sender, label) {
  if (!d || d.isNull()) return false; var m = methodOn(OGC(d), 'Invoke', 2); if (!m) return false;
  return call(m, d, label, [sender, NULL]) !== null;
}
function thumbPoint(g) {   /* the gesture's tap point: a thumb spot just above the charged buttons (Unity y from the bottom) */
  if (O.gPos < 0 || g.isNull()) return;
  var x = Math.min(950, Math.max(330, 640 + 130 * gauss())), y = 2856 - Math.min(2390, Math.max(2060, 2230 + 75 * gauss()));
  g.add(O.gPos).writeFloat(x); g.add(O.gPos + 4).writeFloat(y);
}
function ghFlags(gh) {
  var b = function (o) { return o >= 0 ? gh.add(o).readU8() : '?'; };
  return 'fastInput ' + b(O.ghFastOn) + ' hold ' + b(O.ghHold) + ' mode ' + (O.ghMode >= 0 ? gh.add(O.ghMode).readS32() : '?') + ' autoCharge ' + b(O.ghAutoCh);
}
function textOf(t) {   /* a UnityEngine.UI.Text / HoloText's string */
  if (!t || t.isNull()) return ''; var tk = OGC(t), key = tk.toString();
  if (TXO[key] === undefined) TXO[key] = fieldBy(tk, function (n, ty) { return /^m_[Tt]ext$/.test(n) && ty === 'System.String'; });
  if (TXO[key] < 0) return ''; var sp = t.add(TXO[key]).readPointer(); return sp.isNull() ? '' : str(sp);
}
function battleGui(bs) { return ptrField(bs, K.BattleState, /ICombatVNextGuiController$/); }
function gestureOf(bs) {   /* the battle's own touch handler (cached per battle) */
  if (B.gh && !B.gh.isNull()) return B.gh;
  var now = Date.now(); if (now - (B.ghTry || 0) < 1500) return NULL; B.ghTry = now;
  var g = NULL;
  if (M.findOfType && K.GH) {   /* Unity's own lookup: the Rocket/GBL handler first (CombatVNextGestureHandler), else the base class */
    if (!O.cghType && K.CGH) O.cghType = TGO(CGT(K.CGH));
    if (!O.ghType) O.ghType = TGO(CGT(K.GH));
    var r = O.cghType ? call(M.findOfType, NULL, 'FindObjectOfType', [O.cghType]) : null;
    if (!r || r.isNull()) r = call(M.findOfType, NULL, 'FindObjectOfType', [O.ghType]);
    if (r && !r.isNull()) g = r;
  }
  if (g.isNull()) { var gui = battleGui(bs); if (!gui.isNull()) g = findObj(gui, 'BattleGestureHandlerVNext', 3); }
  if (g.isNull()) { sayOnce('gh', 'battle tap handler not found yet'); return NULL; }
  B.gh = g; say('dbg', 'battle handler class: ' + short(OGC(g)));
  var ai = O.ghAuto >= 0 ? g.add(O.ghAuto).readFloat() : -1, ae = O.ghFastOn >= 0 ? g.add(O.ghFastOn).readU8() : -1;
  sayOnce('ghf', 'battle tap handler found (the game\'s own hold-to-attack interval ' + (ai >= 0 ? ai.toFixed(2) + ' s' : '?') + ', fast input enabled ' + ae + ')');
  try {
    var tgs = g.add(O.ghTap).readPointer(), pgs = O.ghPress >= 0 ? g.add(O.ghPress).readPointer() : NULL, rgs = O.ghRel >= 0 ? g.add(O.ghRel).readPointer() : NULL;
    say('dbg', 'gesture listeners: tap -> ' + delegNames(tgs.isNull() ? NULL : tgs.add(O.tapInv).readPointer()) +
        ' | press -> ' + delegNames(pgs.isNull() || O.pressInv < 0 ? NULL : pgs.add(O.pressInv).readPointer()) +
        ' | release -> ' + delegNames(rgs.isNull() || O.relInv < 0 ? NULL : rgs.add(O.relInv).readPointer()) + ' | ' + ghFlags(g));
  } catch (e) { say('dbg', 'gesture listeners: ' + e); }
  return g;
}
function fastAttack(bs, now) {   /* one fast-attack touch through the game's own battle gestures (no screen tap) */
  var gh = gestureOf(bs); if (gh.isNull()) return false;
  var pgs = O.ghPress >= 0 ? gh.add(O.ghPress).readPointer() : NULL, rgs = O.ghRel >= 0 ? gh.add(O.ghRel).readPointer() : NULL;
  var pinv = pgs.isNull() || O.pressInv < 0 ? NULL : pgs.add(O.pressInv).readPointer(), rinv = rgs.isNull() || O.relInv < 0 ? NULL : rgs.add(O.relInv).readPointer();
  if (FA.route === 'pressrel') { thumbPoint(pgs); var a1 = invokeDel(pinv, pgs, 'Press'); thumbPoint(rgs); invokeDel(rinv, rgs, 'Release'); return a1; }
  if (FA.route === 'onpressed') { thumbPoint(pgs); var a2 = M.onPressed ? call(M.onPressed, gh, 'OnPressed', [pgs, NULL]) !== null : false; invokeDel(rinv, rgs, 'Release'); return a2; }
  if (FA.route === 'hold') {   /* the game's own hold-to-attack: pressed, never released; pressed again every 3 s */
    if (FA.holding && now - FA.holdAt < 3000) return true;
    FA.holding = true; FA.holdAt = now; thumbPoint(pgs); return invokeDel(pinv, pgs, 'PressHold');
  }
  if (FA.route === 'event') {
    var ev = O.ghOnFast >= 0 ? gh.add(O.ghOnFast).readPointer() : NULL; if (ev.isNull()) { sayOnce('fa', 'OnFastAttack has no listener'); return false; }
    if (!M.evInv) M.evInv = methodOn(OGC(ev), 'Invoke', 2);
    return call(M.evInv, ev, 'OnFastAttack', [gh, NULL]) !== null;
  }
  var tgs = gh.add(O.ghTap).readPointer(); if (tgs.isNull()) { sayOnce('fa', 'battle tap gesture missing'); return false; }
  var dlg = tgs.add(O.tapInv).readPointer(); if (dlg.isNull()) { sayOnce('fa', 'battle tap gesture has no listener'); return false; }
  if (O.gPos >= 0) {   /* the tap point the game reads: a thumb spot just above the charged buttons (Unity y is from the bottom) */
    var x = Math.min(950, Math.max(330, 640 + 130 * gauss())), y = 2856 - Math.min(2390, Math.max(2060, 2230 + 75 * gauss()));
    tgs.add(O.gPos).writeFloat(x); tgs.add(O.gPos + 4).writeFloat(y);
  }
  if (!M.tapInvM) M.tapInvM = methodOn(OGC(dlg), 'Invoke', 2);
  return call(M.tapInvM, dlg, 'FastAttackTap', [tgs, NULL]) !== null;
}
function gauss() { var u = Math.random() || 1e-9, v = Math.random(); return Math.sqrt(-2 * Math.log(u)) * Math.cos(2 * Math.PI * v); }
function fastTick(bs, now) {
  if (!FA.since) FA.since = now - 1;
  if (FA.gap && now - FA.at < FA.gap) return;
  var gh9 = gestureOf(bs), dir9 = ptrField(bs, K.BattleState, /IBattleDirector$/);   /* input closed (animations, 'Go, X!'): no attempt, no clock */
  if ((!dir9.isNull() && unboxB(call(M.inputBlocked, dir9, 'InputBlocked'))) || (!gh9.isNull() && O.ghFastOn >= 0 && !gh9.add(O.ghFastOn).readU8())) { FA.lastTick = 0; return; }
  if (B.cmAt && B.cmSeen) {   /* tap -> fight input open again: a candidate; kept only if it was a plain hit (see below) */
    var ko = (B.oppAt || 0) > B.cmAt || !(EN.hp > 0) || (B.shieldAt || 0) > B.cmAt;
    if (!ko) B.cmPend = {t: now - B.cmAt, at: now, opp: OPP_OBJ, hp: ALLY.hp, max: ALLY.max};
    B.cmAt = 0; B.cmSeen = false; }
  if (B.cmPend && now - B.cmPend.at > 2000) {   /* 01:37:00: the faint shows only after the input reopens -> judge 2 s later */
    var cp = B.cmPend; B.cmPend = null;
    if (OPP_OBJ === cp.opp && EN.hp > 0 && (B.oppAt || 0) < cp.at - cp.t && cp.t > 1500 && cp.t < 15000) {
      var ctc = cp.t - 0.5 * ((CALC && CALC.period) || 1000);   /* the fast move already running when we tapped still lands its damage */
      CH_T = Math.max(3000, Math.min(11000, Math.round(0.6 * CH_T + 0.4 * ctc))); send({k: 'cht', v: CH_T});
      say('calc', 'a charged move cost ' + (cp.t / 1000).toFixed(1) + ' s tap->fight, same opponent still up (average now ' + (CH_T / 1000).toFixed(1) + ' s)'); } }
  FA.at = now;
  FA.gap = 250 + Math.floor(Math.random() * 70);   /* the game's own hold-to-attack rhythm (0.25 s): no turn ever starts idle (01:38 a 600 ms gap halved Palkia) */
  if (fastAttack(bs, now)) FA.n++; else FA.miss++;
  FA.fightMs += (FA.lastTick && now - FA.lastTick < 500) ? now - FA.lastTick : 0; FA.lastTick = now; FA.triesOnRoute++;
  if (FA.gain > FA.since) { FA.fightMs = 0; FA.since = FA.gain; FA.failed = {};
    if (FA.landedRoute !== FA.route) { FA.landedRoute = FA.route; say('fast', 'fast attacks LAND via ' + FA.route + ' (in-game)'); send({k: 'faroute', r: FA.route}); } }
  if (FA.fightMs > 4500 && FA.triesOnRoute >= 4) {
    FA.failed[FA.route] = 1;
    if (Object.keys(FA.failed).length >= FA_ROUTES.length) {   /* nothing lands: stop now, never fight on without attacks */
      if (!FA.gaveUp) { FA.gaveUp = true; AUTO = false; say('fast', 'NO in-game fast-attack route landed in this battle -- the runner stops (battle left to you)'); send({k: 'halt'}); }
      return;
    }
    var old = FA.route;
    if (old === 'hold' && FA.holding) { var gh0 = gestureOf(bs), rg0 = gh0.isNull() || O.ghRel < 0 ? NULL : gh0.add(O.ghRel).readPointer();
      if (!rg0.isNull() && O.relInv >= 0) invokeDel(rg0.add(O.relInv).readPointer(), rg0, 'Release'); FA.holding = false; }
    FA.ri = (FA.ri + 1) % FA_ROUTES.length; FA.route = FA_ROUTES[FA.ri]; FA.fightMs = 0; FA.triesOnRoute = 0; FA.since = now;
    if (FA.route === 'onpressed' && !M.onPressed) { FA.failed.onpressed = 1; FA.ri = (FA.ri + 1) % FA_ROUTES.length; FA.route = FA_ROUTES[FA.ri]; }
    var ghh = gestureOf(bs);   /* hold only means something when the game's hold-to-attack is on */
    if (FA.route === 'hold' && !ghh.isNull() && O.ghHold >= 0 && !ghh.add(O.ghHold).readU8()) { FA.failed.hold = 1; FA.ri = (FA.ri + 1) % FA_ROUTES.length; FA.route = FA_ROUTES[FA.ri]; }
    var gh1 = gestureOf(bs);
    say('fast', 'route ' + old + ': nothing landed in 4 s of fight -- trying ' + FA.route + (gh1.isNull() ? '' : ' (' + ghFlags(gh1) + ')'));
  }
}
function swapNow(bs, cpWant) {   /* the reserve button whose CP label is cpWant: its own Swap() */
  var out = [], gui = battleGui(bs);
  if (!gui.isNull()) findAll(gui, 'SwapButtonVNext', 5, {}, out, 8);
  if (!out.length) findAll(bs, 'SwapButtonVNext', 6, {}, out, 8);
  var seen = [];
  for (var i = 0; i < out.length; i++) {
    var t1 = O.sbCp >= 0 ? textOf(out[i].add(O.sbCp).readPointer()) : '', t2 = O.sbCpC >= 0 ? textOf(out[i].add(O.sbCpC).readPointer()) : '';
    seen.push(t1 + '/' + t2);
    var c1 = parseInt(String(t1).replace(/[^0-9]/g, ''), 10), c2 = parseInt(String(t2).replace(/[^0-9]/g, ''), 10);
    if (c1 === cpWant || c2 === cpWant) {
      var ok = call(M.swapBtn, out[i], 'Swap') !== null;
      say('swap', 'in-game Swap() on the CP ' + cpWant + ' reserve: ' + (ok ? 'called' : 'threw')); return ok;
    }
  }
  say('swap', 'no reserve button with CP ' + cpWant + ' (buttons: ' + JSON.stringify(seen) + ')'); return false;
}
function paramType(m, i) { try { return cs(TN(MGP(m, i))); } catch (e) { return '?'; } }
function normName(t) { return String(t || '').toLowerCase().replace(/<[^>]*>/g, '').replace(/[^a-z]/g, ''); }
function btnTexts(d) {   /* the words on a charged-move button: every Text field it has (move name, effectiveness, ...) */
  var k = OGC(d), key = k.toString();
  if (!BTXT[key]) {
    BTXT[key] = fieldsOf(k).filter(function (x) { return /(\.Text|TextMeshProUGUI|I18nText|TMP_Text)$/.test(x.tn); }).map(function (x) { return {n: x.name, off: x.off}; });
    say('dbg', 'charge button text fields: ' + BTXT[key].map(function (x) { return x.n; }).join(' '));
  }
  var out = {};
  BTXT[key].forEach(function (f) { try { var t = d.add(f.off).readPointer(); if (t.isNull()) return; var tk = OGC(t), tkey = tk.toString();
    if (TXO[tkey] === undefined) TXO[tkey] = fieldBy(tk, function (n, ty) { return /^m_[Tt]ext$/.test(n) && ty === 'System.String'; });
    if (TXO[tkey] >= 0) { var sp = t.add(TXO[tkey]).readPointer(); out[f.n] = sp.isNull() ? '' : str(sp); } } catch (e) {} });
  return out;
}
function moveOf(texts, idx) {   /* the CHM entry whose name is written on the button; else the slot order */
  var words = Object.keys(texts).map(function (k) { return normName(texts[k]); });
  for (var j = 0; j < CHM.length; j++) { var m = CHM[j]; if (!m) continue; var nm = normName(m.name);
    if (nm && words.indexOf(nm) >= 0) return {m: m, by: 'name'}; }
  return {m: CHM[idx] || {}, by: 'slot'};
}
function allyState(bs) { try { return sideMon(bs, O.vsAlly); } catch (e) { return null; } }
function trackAlly(now, a) {
  if (!a) return;
  if (a.obj !== ALLY.obj) { ALLY = {obj: a.obj, e: a.e, hp: a.hp, max: a.max}; FA.lastInc = 0; FA.period = 0; FA.since = now; var am = monInfo(a.ps); send({k: 'ally', hp: a.hp, max: a.max, id: am ? am.id : null, dex: am ? am.dex : null}); return; }
  if (a.hp <= 0 && ALLY.hp > 0) { send({k: 'faint', max: a.max}); B.pick = {at: now, obj: ALLY.obj, cps: null, n: 0, last: 0}; }
  if (a.e > ALLY.e) { send({k: 'energy', e: a.e}); FA.gain = now;
    if (FA.lastInc && now - FA.lastInc > 400 && now - FA.lastInc < 3000) { var dd = now - FA.lastInc; FA.period = FA.period ? 0.6 * FA.period + 0.4 * dd : dd; }
    FA.lastInc = now; }
  ALLY.e = a.e; ALLY.hp = a.hp; ALLY.max = a.max;
}
function trackEnemy(now, e) {   /* a new opponent resets; HP drops away from our charged attacks = our fast attack's damage */
  if (!e || e.max <= 0) return;
  if (e.obj !== OPP_OBJ) { OPP_OBJ = e.obj; B.oppAt = now; B.oppN = (B.oppN || 0) + 1; B.calcSaid = ''; var om = monInfo(e.ps); if (om) send({k: 'opp', dex: om.dex, form: om.form, cp: om.cp, max: e.max, sh: e.psh, sha: e.shields}); }
  if (e.max !== EN.max || e.hp > EN.hp) { EN = {max: e.max, hp: e.hp, drops: []}; return; }
  if (e.hp < EN.hp) { var dr = EN.hp - e.hp; if (now - B.chargeAt > 8000 && dr > 1) { EN.drops.push(dr); if (EN.drops.length > 6) EN.drops.shift(); FA.gain = now; } EN.hp = e.hp; }   /* a shielded charged hit = 1 HP (01:40:46) */
}
function fastDmg() { if (!EN.drops.length) return 0; var s = EN.drops.slice().sort(function (a, b) { return a - b; }); return s[Math.floor(s.length / 2)]; }
function effText(d) {   /* the button's own effectiveness label ("SUPER EFFECTIVE" / "NOT VERY EFFECTIVE" / "") */
  try { var t = d.add(O.cdEff).readPointer(); if (t.isNull()) return '';
    if (O.txt === undefined) O.txt = fieldBy(OGC(t), function (n, ty) { return /^m_[Tt]ext$/.test(n) && ty === 'System.String'; });
    return O.txt >= 0 ? str(t.add(O.txt).readPointer()).toUpperCase() : ''; } catch (e) { return ''; }
}
function pickTick(bs, now) {   /* Benny 12-04: "when my pokemon is defeated, you need to select the next pokemon faster" -- the game's own prompt was left to count down (13 s per faint, 3 of 3); now the wanted reserve's own button gets its Swap() */
  var q = B.pick; if (!q) return;
  if (!M.swapBtn) { B.pick = null; return; }
  if (ALLY.obj !== q.obj && ALLY.hp > 0) { say('pick', 'the next Pokemon is out ' + ((now - q.at) / 1000).toFixed(1) + ' s after the faint (' + (q.n ? q.n + ' in-game pick' + (q.n > 1 ? 's' : '') : 'the game sent it') + ')'); B.pick = null; return; }
  if (now - q.at > 12000) { say('pick', 'no pick took in 12 s -- the game sends one in by itself'); B.pick = null; return; }
  if (now - q.at < 500 || now - q.last < 700) return;   /* the faint plays first; one try per 700 ms */
  if (!q.cps && now - q.at < 1500) return;              /* the host's order (the best counter first) is on its way */
  if (q.cps && !q.cps.length) { say('pick', 'no reserve is alive -- nothing to send in'); B.pick = null; return; }
  var gui = battleGui(bs), btns = [], src = 'prompt';
  if ((!B.pw || B.pw.isNull()) && now - (B.pwTry || 0) > 700) {   /* the game's own 'choose the next one' prompt: looked up once per battle */
    B.pwTry = now; var pwl = []; if (!gui.isNull()) findAll(gui, 'CombatVNextSwapPromptWidget', 4, {}, pwl, 1); B.pw = pwl.length ? pwl[0] : NULL; }
  if (B.pw && !B.pw.isNull()) {
    if (O.spOpen === undefined) O.spOpen = fieldBy(OGC(B.pw), function (n, t) { return n === '<IsOpen>k__BackingField' && /Boolean$/.test(t); });
    if (O.spOpen >= 0 && !B.pw.add(O.spOpen).readU8() && now - q.at < 3500) return;   /* the prompt is not open yet (after 3.5 s it is tried anyway) */
    findAll(B.pw, 'SwapButtonVNext', 3, {}, btns, 6);
  }
  if (!btns.length) { src = 'any'; if (!gui.isNull()) findAll(gui, 'SwapButtonVNext', 5, {}, btns, 8); if (!btns.length) findAll(bs, 'SwapButtonVNext', 6, {}, btns, 8); }
  q.last = now;
  var byCp = {}, seen = [];
  btns.forEach(function (b) {
    var t1 = O.sbCp >= 0 ? textOf(b.add(O.sbCp).readPointer()) : '', t2 = O.sbCpC >= 0 ? textOf(b.add(O.sbCpC).readPointer()) : '';
    var c = parseInt(String(t1).replace(/[^0-9]/g, ''), 10) || parseInt(String(t2).replace(/[^0-9]/g, ''), 10) || 0;
    seen.push(c); if (c > 0 && !byCp[c]) byCp[c] = b; });
  var want = (q.cps && q.cps.length) ? q.cps.filter(function (c) { return byCp[c]; }) : [];
  if (!want.length) want = Object.keys(byCp).map(Number);
  if (!want.length) { sayOnce('pick0', 'pick: no reserve button with a CP yet (' + src + ': ' + JSON.stringify(seen) + ')'); return; }
  var cp = want[Math.floor(q.n / 2) % want.length]; q.n++;   /* two tries per reserve, the wanted one first */
  var ok = call(M.swapBtn, byCp[cp], 'Swap') !== null;
  say('pick', 'in-game Swap() on the CP ' + cp + ' reserve (' + src + ' button, try ' + q.n + ', ' + (now - q.at) + ' ms after the faint): ' + (ok ? 'called' : 'threw'));
}
function chargedTick(now, bs) {
  var e = enemyState(bs); trackEnemy(now, e); trackAlly(now, allyState(bs));
  if (!e || !(e.max > 0) || !(e.hp > 0)) return;   /* no opponent standing (fainted / switching): a charged tap now is lost (01:34:37) */
  if (now - (B.oppAt || 0) < 1500) return;   /* the next opponent is still coming in: a charged tap now is lost (01:24:08) */
  if (B.cmAt && B.cmSeen && now - B.cmAt < 16000) return;   /* 12-04: our charged move is still playing (its minigame was seen, the fight input has not reopened): a tap now is lost */
  if (B.chargeLock && now - B.chargeAt < Math.max(1500, ((CALC && CALC.period) || FA.period || 2500) + 700)) return;   /* one tap per charge; if no minigame came, again after one fast move */
  B.chargeLock = false;
  try { var dir0 = ptrField(bs, K.BattleState, /IBattleDirector$/); if (!dir0.isNull() && unboxB(call(M.inputBlocked, dir0, 'InputBlocked'))) return; } catch (e0) {}   /* "Go, X!" / swaps: a tap now is lost */
  var gui = ptrField(bs, K.BattleState, /ICombatVNextGuiController$/); if (gui.isNull()) return;
  var grp = gui.add(O.guiCharge).readPointer(); if (grp.isNull()) return;
  var ready = [];
  [M.cd1, M.cd2].forEach(function (gm, i) { var d = call(gm, grp, 'ChargeDisplay' + (i + 1)); if (d && !d.isNull() && d.add(O.cdCharged).readU8()) ready.push({d: d, i: i + 1, eff: effText(d)}); });
  B.rs = B.rs || {}; [1, 2].forEach(function (i) { if (!ready.some(function (r) { return r.i === i; })) delete B.rs[i]; else if (!B.rs[i]) B.rs[i] = now; });
  if (!ready.length) return;
  if (e && e.max > 0) {   /* Benny 12-02: never a charged attack on an opponent about to faint -- the fast attacks finish it, the energy waits */
    var fd = fastDmg(), low = Math.max(fd * 2, e.max * 0.08);   /* Benny: 'a fast attack or two' finishes it -> hold */   /* 12-03: 15% held a charge for 6 s while a 2-damage fast move chipped 11 HP */
    if (e.hp <= low) { sayOnce('hold', 'charged held: opponent at ' + e.hp + '/' + e.max + ' HP, fast attack ~' + fd); return; }
  }
  var leader = BATTLE_CH >= 41 && BATTLE_CH <= 44;   /* Benny 12-03: grunts never shield; leaders do */
  var oppSh = !leader ? 0 : (e && typeof e.shields === 'number' ? e.shields : 2);   /* leaders: the trainer's count (12-03 Arlo shielded at 'pokemon 0') */
  ready.forEach(function (r) { var tx = btnTexts(r.d), mo = moveOf(tx, r.i - 1), m = mo.m; r.by = mo.by;
    var sig = ALLY.obj + ':' + r.i; if (BTOLD.indexOf(sig) < 0) { BTOLD += '|' + sig; say('dbg', 'button ' + r.i + ' says ' + JSON.stringify(tx) + ' -> ' + (m.name || '?') + ' (cost ' + (m.cost || '?') + ', by ' + mo.by + ')'); }
    r.cost = m.cost || 0; r.name = m.name || ('move ' + r.i);
    r.mult = /SUPER/.test(r.eff) ? 1.6 : (/NOT VERY/.test(r.eff) ? 0.625 : 1.0); r.dmg = (m.power || 60) * r.mult; });
  var why = '';
  if (oppSh === 0 && CALC && CALC.ch && e && e.hp > 0) {   /* Benny's grand calculus: the fastest defeat in real seconds */
    var fdM = fastDmg(), fdOk = fdM && CALC.fd && fdM > 0.4 * CALC.fd && fdM < 2.5 * CALC.fd, per = CALC.period || FA.period || 1000, fe = CALC.fe || 5;   /* measured unless it is off; the move's own duration */
    if (fdOk) KD = fdM / CALC.fd;   /* 12-04: grunts' Pokemon took ~25% less than the game-master numbers say (boosted defense): what our fast move really does scales the charged moves too, and the next opponent starts from it */
    var fdN = fdOk ? fdM : (fdM && !CALC.fd ? fdM : (CALC.fd ? Math.max(1, CALC.fd * KD) : 0));
    if (fdN > 0) {
      var fastKO = Math.ceil(e.hp / fdN) * per, best = {k: 'fast', t: fastKO, w: 0};
      Object.keys(CALC.ch).forEach(function (k) {
        var cc = CALC.ch[k], cd = (cc.dmg || 0) * KD, need = Math.max(0, (cc.cost || 0) - ALLY.e), w = Math.ceil(need / fe), hp2 = e.hp - w * fdN;
        if (hp2 <= 0) return;   /* the fast attacks finish it while waiting for this one */
        var t = w * per + CH_T + Math.ceil(Math.max(0, hp2 - cd) / fdN) * per;
        if (t < best.t) best = {k: k, t: t, w: w};
      });
      var pick = null; ready.forEach(function (r) { if (normName(r.name) === best.k) pick = r; });
      var lastOpp = (B.oppN || 0) >= 3, capped = ALLY.e >= 100 - fe;
      if (!pick && !(capped && !lastOpp)) {
        var msg = best.k === 'fast' ? 'fast attacks alone finish it in ' + (fastKO / 1000).toFixed(1) + ' s'
                                    : 'waiting ' + best.w + ' fast hit(s) for ' + best.k + ' is faster (' + (best.t / 1000).toFixed(1) + ' s)';
        if (B.calcSaid !== msg) { B.calcSaid = msg; say('calc', 'charged held: ' + msg + ' -- a charged move costs ' + (CH_T / 1000).toFixed(1) + ' s'); }
        return;
      }
      if (pick) { ready = [pick].concat(ready.filter(function (r) { return r !== pick; }));
        why = ' [fastest: ' + (best.t / 1000).toFixed(1) + ' s vs fast only ' + (fastKO / 1000).toFixed(1) + ' s, ~' + Math.round(CALC.ch[best.k].dmg * KD) + ' HP' + (KD !== 1 ? ' (x' + KD.toFixed(2) + ' of the book)' : '') + ']'; }
      else why = ' [energy full, not the last opponent]';
    }
  }
  if (!why && ready.length > 1) {
    if (oppSh > 0) ready.sort(function (a, b) { return (a.cost || 99) - (b.cost || 99) || b.dmg - a.dmg; });   /* shield up: the cheap one draws it */
    else ready.sort(function (a, b) { return b.dmg - a.dmg; });                                                  /* no shield left: the hardest hit */
  }
  var c = ready[0];
  call(M.chargeTap, c.d, 'ChargeAttackButtonTapped'); B.chargeAt = now; B.chargeLock = true; STAT.charged++; B.cmAt = now; B.cmSeen = false;
  say('charged', c.name + (c.eff ? ' (' + c.eff + ')' : '') + ' -- energy ' + ALLY.e + (c.cost ? '/' + c.cost : '') + ', button lit ' + (now - (B.rs[c.i] || now)) + ' ms, opponent shields ' + oppSh + ' (actor ' + (e ? e.shields : '?') + ', pokemon ' + (e ? e.psh : '?') + ')' +
      (ready.length > 1 ? ', picked over ' + ready.slice(1).map(function (r) { return r.name; }).join(',') : '') + (e ? ' -- opponent ' + e.hp + '/' + e.max : '') + why);
}
function hitReport() {   /* the minigame's own bubble-hit counter (ParticleTapCounter.Notify): what a real tap on the icons reports */
  var mg = B.chal.add(O.chalMg).readPointer(); if (mg.isNull()) return false;
  var cnt = mg.add(O.mgCounter).readPointer(); if (cnt.isNull()) return false;
  HIT.add(O.hiCount).writeS32(HITN);
  return call(M.cntNotify, cnt, 'HitNotify', [HIT]) !== null;
}
function autoTick(now, tg, tn) {
  if (!/(^| > )CombatPokemonPartyState(Shim)?( > |$)/.test(CHAIN) && !P.w.isNull()) { P = {w: NULL}; TEAMQ = null; }   /* the game reuses its party widget (12-02 23:46: Cliff got no team) */
  if (/(^| > )CombatVNextBattleState(Shim)?( > |$)/.test(CHAIN)) B.live = true;
  else if (B.live) { B = {chargeAt: 0, shieldAt: 0, chalFor: '', chal: NULL, chalTry: 0}; FA.since = 0; FA.gain = 0; FA.told = ''; FA.fightMs = 0; FA.lastTick = 0; FA.triesOnRoute = 0; FA.holding = false; FA.failed = {}; }   /* nothing of the last battle is read in the next */
  var rocket = /(^| > )(IncidentInvasionState|InvasionCombatState|IncidentCombatResolveState)(Shim)?( > |$)/.test(CHAIN);
  if (rocket) ROCKET_AT = now;
  if (/MapExploreState$/.test(CHAIN)) { if (!MAP_SINCE) MAP_SINCE = now; if (now - MAP_SINCE > 3000) ROCKET_AT = 0; } else MAP_SINCE = 0;
  if (!rocket && !(ROCKET_AT && now - ROCKET_AT < 120000 && /(^| > )Encounter[A-Za-z]*State(Shim)?( > |$)/.test(CHAIN))) return 'other';
  var psn = node(/^CombatPokemonPartyState(Shim)?$/);
  if (!psn.isNull()) { partyTick(now, psn); return 'party'; }
  var bn = node(/^CombatVNextBattleState(Shim)?$/);
  if (!bn.isNull()) {
    if (tn === 'ShieldModalGuiController') {
      if (now - B.shieldAt > 4000) { B.shieldAt = now;
        var low = ALLY.max > 0 && ALLY.hp < 0.3 * ALLY.max && !B.lastMon;
        if (low) { call(M.noShield, tg, 'ShieldDismissUiClicked'); say('shield', 'no shield: ' + ALLY.hp + '/' + ALLY.max + ' HP left, it faints anyway -- shield kept for the next'); }
        else { call(M.shield, tg, 'ShieldUiClicked'); STAT.shields++; say('shield', 'shield used (' + ALLY.hp + '/' + ALLY.max + ' HP)'); } }
      return 'shield'; }
    var bs = findObj(bn, 'CombatVNextBattleState', 2); if (bs.isNull()) return 'other';
    var left = minigameLeft(bs);
    if (left > 0) {
      if (!B.mgStart) { B.mgStart = now; B.mgHits = 0; B.mgTold = false; B.mgCut = false; B.chargeLock = false; B.chargeAt = now; }
      if (B.cmAt) B.cmSeen = true;
      var sc = O.chalObs >= 0 ? B.chal.add(O.chalObs).readFloat() : 0;
      if (!B.hitBroken && !HIT.isNull() && sc < 0.999 && B.mgHits < 40 && now - (B.hitAt || 0) > 120) {
        B.hitAt = now; if (hitReport()) B.mgHits++; else { B.hitBroken = true; say('minigame', 'hit report failed -- screen taps instead'); } }
      if (!B.mgTold && (sc >= 0.999 || B.mgHits >= 40)) { B.mgTold = true; say('minigame', 'score ' + sc.toFixed(2) + ' after ' + B.mgHits + ' hit reports, ' + left + ' ms left'); }
      if (FASTMG && sc >= 0.999 && !B.mgCut && O.chalDur >= 0 && left > 300) {   /* his switch: the game's own timer runs out now */
        B.mgCut = true; var dur = B.chal.add(O.chalDur).readS64(); B.chal.add(O.chalDur).writeS64(dur.sub(left - 120));
        say('minigame', 'cut: ' + (left - 120) + ' ms of waiting skipped'); }
      return B.hitBroken || HIT.isNull() ? 'minigame-tap' : 'minigame';
    }
    if (B.mgStart && !B.mgTold) say('minigame', 'ended, score ' + (O.chalObs >= 0 ? B.chal.add(O.chalObs).readFloat().toFixed(2) : '?') + ' after ' + B.mgHits + ' hit reports');
    B.mgStart = 0;
    chargedTick(now, bs);
    try { pickTick(bs, now); } catch (eP) { sayOnce('pickerr', 'pick: ' + eP); B.pick = null; }   /* anything wrong: the game's own countdown picks, as before */
    if (SWAPQ) {   /* 12-04 10:24: two Swap() calls during the opening countdown were lost -- it waits for the fight's input to open */
      var blkS = false; try { var dirS = ptrField(bs, K.BattleState, /IBattleDirector$/), ghS = gestureOf(bs);
        blkS = (!dirS.isNull() && unboxB(call(M.inputBlocked, dirS, 'InputBlocked'))) || (!ghS.isNull() && O.ghFastOn >= 0 && !ghS.add(O.ghFastOn).readU8()); } catch (eS) {}
      if (!blkS) { var q = SWAPQ; SWAPQ = null; swapNow(bs, q); }
      else if (now - SWAPQ_AT > 9000) { SWAPQ = null; say('swap', 'the fight input stayed closed for 9 s -- swap dropped'); }
    }
    fastTick(bs, now);
    return 'fight';
  }
  if (tn === 'IncidentCombatResolveGuiController' && guiOpen(tg) && now - R.at > 3000) {
    R.at = now; R.n++;
    if (R.n <= 2) { call(M.startEnc, tg, 'StartEncounterButtonClicked'); say('resolve', 'Encounter pressed'); }
    else { call(M.resolveDone, tg, 'DoneButtonClicked'); say('resolve', 'no encounter (lost?) -- Done pressed'); }
    return 'resolve';
  }
  if (tn !== 'IncidentCombatResolveGuiController') R.n = 0;
  if (tn === 'IncidentInvasionDialogGui' || tn === 'NpcTrainerInterstitialGui') {   /* in-game: the talk's own continue / the BATTLE button */
    if (guiOpen(tg) && now - DLG.at > 650) { DLG.at = now; DLG.n++;
      if (tn === 'IncidentInvasionDialogGui') call(M.dlgContinue, tg, 'ClickedToContinue');
      else call(M.pressChallenge, tg, 'PressChallenge');
      if (DLG.n === 1) say('dialog', tn === 'IncidentInvasionDialogGui' ? "grunt's talk: ClickedToContinue (in-game)" : 'battle prompt: PressChallenge (in-game)'); }
    return 'dialog'; }
  DLG.n = 0;
  var encN = /IncidentInvasionState(Shim)? > Encounter/.test(CHAIN) && /EncounterInteractionState(Shim)?$/.test(CHAIN) ? NODES[NODES.length - 1] : NULL;   /* the SHADOW catch only (12:02:29 a wild encounter got a premier ball) */
  if (encN.isNull() || (tn !== 'EncounterGuiController' && tn !== 'PgoToastGuiController')) { E.readyAt = 0; }
  else if (!E.readyAt) E.readyAt = now;
  if (!encN.isNull() && E.readyAt && now - E.readyAt > 900 && now - E.throwAt > 2500) {
    var enc = findObj(encN, 'EncounterInteractionState', 2);
    if (!enc.isNull()) { E.throwAt = now;
      THROW.writeS32(5); THROW.add(4).writeFloat(0.02 + Math.random() * 0.08); THROW.add(8).writeU8(1); THROW.add(9).writeU8(1); THROW.add(10).writeU8(0);
      var tr = call(M.capture, enc, 'AttemptCapture', [THROW]); STAT.throws++; say('throw', 'premier ball' + (tr === null ? ' (refused)' : '')); }
    return 'encounter';
  }
  return 'other';
}
var AROFF = {done: false, svc: []};
function arOff() {   /* Benny 12-02: block anything AR -- the game's own AR+ / AR switches (Settings > AR+), off, on the game thread */
  AROFF.done = true;
  AROFF.svc.forEach(function (x) {
    try { var en = unboxB(call(x.get, x.o, 'AR Enabled')); if (en) { BOOLB.writeU8(0); call(x.set, x.o, 'AR Enable(false)', [BOOLB]); }
      say('ar', x.name + ': AR was ' + (en ? 'ON -> turned OFF' : 'already off') + ' (now ' + unboxB(call(x.get, x.o, 'AR Enabled')) + ')'); } catch (e) { say('ar', x.name + ': ' + e); } });
}
/* ---- the roster: every Pokemon of the LIVE bag that could fight. The bag's own getter is called on the game thread; its
   linked list (the layout the cull's walk uses: pogo_il2cpp._bag_walk_core) is read there too, 800 Pokemon a frame, each
   one checked to still be a PokemonProto before it is read. Plain reads after the one getter call. ---- */
function scanOne(p) {
  if (p.isNull() || !p.readPointer().equals(K.Poke)) return null;
  var o = protoOffs(), cp = p.add(o.cp).readS32(), id = p.add(o.id).readU64().toString();
  if (cp < ROST_MINCP && id !== BUD.id) return null;
  var d = o.pokemonDisplay !== undefined ? p.add(o.pokemonDisplay).readPointer() : NULL;
  return [id, p.add(o.pokemonId).readS32(), !d.isNull() && DOFF.form >= 0 ? d.add(DOFF.form).readS32() : 0, cp,
    p.add(o.individualAttack).readS32(), p.add(o.individualDefense).readS32(), p.add(o.individualStamina).readS32(),
    p.add(o.cpMultiplier).readFloat(), o.additionalCpMultiplier !== undefined ? p.add(o.additionalCpMultiplier).readFloat() : 0,
    !d.isNull() && DOFF.alignment >= 0 ? d.add(DOFF.alignment).readS32() : 0,
    p.add(o.move1).readS32(), p.add(o.move2).readS32(), p.add(o.move3).readS32(), usableNoHp(p) ? 1 : 0,
    p.add(o.stamina).readS32(), p.add(o.maxStamina).readS32()];
}
function rosterTick() {
  try {
    if (!ROST.nodes) {
      var b = pbag(); if (b.isNull()) throw new Error('the live bag is not there');
      buddyId();
      var values = call(M.allPokemon, b, 'get_AllPokemon'); if (!values || values.isNull()) throw new Error('get_AllPokemon gave nothing');
      var lhm = values.add(0x10).readPointer(), list = lhm.add(0x18).readPointer(), head = list.add(0x10).readPointer(), cnt = list.add(0x18).readS32();
      var node = head, out = [], it = 0;
      while (node && !node.isNull() && it < cnt + 200) { out.push(node.add(0x30).readPointer()); var nx = node.add(0x18).readPointer(); if (nx.isNull() || nx.equals(head)) break; node = nx; it++; }
      if (cnt < 1 || out.length < cnt) throw new Error('walked ' + out.length + ' of ' + cnt + ' Pokemon');
      ROST.nodes = out; ROST.i = 0; ROST.rows = []; ROST.n = cnt; return;
    }
    var end = Math.min(ROST.nodes.length, ROST.i + 800);
    for (; ROST.i < end; ROST.i++) { var r = null; try { r = scanOne(ROST.nodes[ROST.i]); } catch (e) {} if (r) ROST.rows.push(r); }
    if (ROST.i >= ROST.nodes.length) { send({k: 'roster', rows: ROST.rows, n: ROST.n}); ROST = {want: false, nodes: null, i: 0, rows: [], n: 0}; }
  } catch (e) { send({k: 'roster', err: String(e)}); ROST = {want: false, nodes: null, i: 0, rows: [], n: 0}; }
}
function tick() {
  if (BUSY) return; var now = Date.now(); if (now - LAST < 100) return; LAST = now; BUSY = true;
  try {
    AROFF.done = true;
    var ch = walk(); if (ch !== CHAIN) { CHAIN = ch; say('chain', ch); }
    var tg = topGui(), tn = tg.isNull() ? '(none)' : short(OGC(tg)); TOPO = tg;
    if (tn !== TOP) { TOP = tn; say('top', tn); if (tn === 'PgoToastGuiController' || tn === 'ModalDialog') { var tx = guiText(tg); if (tx) say('toast', tx); } }
    if (tn !== 'ModalDialog') MD.open = false;
    else if (!tg.isNull()) {
      if (!MD.open || !MD.gui.equals(tg)) MD = {gui: tg, open: true, at: now, text: '', n: 0, sent: 0};
      if (!MD.text && now - MD.at > 400 && now - MD.at < 8000) { MD.text = mdText(tg); if (MD.text) say('toast', 'dialog: ' + MD.text); }
      if (AUTO && /Rocket Radar/i.test(MD.text) && MD.n < 3 && now - MD.sent > 2500) { MD.n++; MD.sent = now;   /* YES = the first button, pressed in-game */
        if (/ModalEvent$/.test(O.mdParam)) { I32C.writeS32(1); var okb = call(M.mdButton, tg, 'ButtonPressed', [I32C]) !== null;   /* ModalEvent.OK = YES */
          say('radar', "'Use your Rocket Radar?' -> YES in-game (ButtonPressed(OK) " + (okb ? 'called' : 'threw') + ', try ' + MD.n + ')'); }
        else say('radar', "'Use your Rocket Radar?' -- ButtonPressed takes " + O.mdParam + ', not an index: YES not pressed (no screen taps)'); }
    }
    if (now - STOPS_AT > 2000 && /MapExploreState$/.test(CHAIN)) readStops();
    if (now - IT_AT > 3000 && /MapExploreState$/.test(CHAIN) && IBAG) { IT_AT = now;   /* the radar path: components / radars, from the bag */
      try { ITEMS = {frag: itemCount(1501), radar: itemCount(1502), sradar: itemCount(1503), at: now}; } catch (e) {} }
    if (OPEN_REQ) { var s = STOPS[OPEN_REQ]; say('open', (s && s.obj ? tapGrunt(s.obj) : 'stop not on the map') + ' ' + OPEN_REQ); if (s && s.obj) STAT.opened++; OPEN_REQ = null; }
    if (/^(ArPlusSafetyPromptGuiController|EncounterArPlusIntroGuiController|ArPlusTutorialGuiController|ArPlusSettingsPromptGuiController)$/.test(tn)) {
      if (!A_AR) { A_AR = now; say('ar', 'AR screen came up (' + tn + ') -- never pressed OK; Android BACK'); send({k: 'arback'}); }
      else if (now - A_AR > 3000) { A_AR = now; send({k: 'arback'}); } }
    else A_AR = 0;
    if (DIAG && !DIAG_DONE && /(^| > )CombatVNextBattleState(Shim)?( > |$)/.test(CHAIN)) {   /* read-only: who listens to the battle's gestures */
      var dbn = node(/^CombatVNextBattleState(Shim)?$/), dbs = dbn.isNull() ? NULL : findObj(dbn, 'CombatVNextBattleState', 2);
      if (!dbs.isNull()) { B.gh = NULL; B.ghTry = 0; SAID.ghf = ''; if (!gestureOf(dbs).isNull()) DIAG_DONE = true; } }
    if (ROST.want && !/(^| > )CombatVNextBattleState(Shim)?( > |$)/.test(CHAIN)) rosterTick();   /* never a slice during a battle */
    var ph = AUTO ? autoTick(now, tg, tn) : 'other';
    if (ph !== PH) { PH = ph; send({k: 'phase', v: ph, t: now}); }
  } catch (e) { if (ERRS++ < 30) say('err', String(e)); }
  BUSY = false;
}
rpc.exports = {
  fastmg: function (on) { FASTMG = !!on; return FASTMG; },
  diag: function () { DIAG = true; DIAG_DONE = false; return true; },
  cht: function (v) { if (v >= 3000 && v <= 11000) CH_T = v; return CH_T; },
  calc: function (c) { var ch = {}; Object.keys((c && c.ch) || {}).forEach(function (k) { ch[normName(k)] = c.ch[k]; }); c.ch = ch; CALC = c; return true; },
  faroute: function (r) { var i = FA_ROUTES.indexOf(r); if (i >= 0) { FA.ri = i; FA.route = r; } return FA.route; },
  diagDone: function () { return DIAG_DONE; },
  swap: function (cp) { SWAPQ = cp; SWAPQ_AT = Date.now(); return true; },
  pick: function (cps) { if (B.pick) B.pick.cps = (cps || []).map(Number); return true; },   /* after a faint: the reserves to send in, the wanted one first (their CP labels) */
  fa: function () { return {n: FA.n, miss: FA.miss, route: FA.route, period: Math.round(FA.period)}; },
  moves: function (arr) { CHM = [(arr || [])[0] || null, (arr || [])[1] || null]; return true; },
  install: function () {
    THA(IL.domain());
    var want = {GameState: ['Niantic.Zeppelin.GameStates', 'GameState'], Sched: ['Niantic.Zeppelin.Scheduler', 'Scheduler'],
      GLS: ['Niantic.Holoholo.NUI', 'GuiLayerService'], Gui: ['Niantic.Holoholo.NUI', 'GuiController'], Root: ['Niantic.Holoholo', 'RootState'],
      Dir: ['Niantic.Holoholo.Map', 'MapPlaceDirectoryService'], Stop: ['Niantic.Holoholo.Pokestop', 'MapPokestop'],
      Fort: ['Holoholo.Rpc', 'PokemonFortProto'], PartyState: ['Niantic.Holoholo.Combat.PokemonPartyState', 'CombatPokemonPartyState'],
      Widget: ['Niantic.Holoholo.Combat.PokemonPartyState', 'CombatPokemonPartyWidget'], Panel: ['Niantic.Holoholo.Gym', 'BattlePrepPartyPanel'],
      BParty: ['Niantic.Holoholo.Battle', 'BattleParty'], Poke: ['Holoholo.Rpc', 'PokemonProto'],
      BattleState: ['Niantic.Holoholo.Combat', 'CombatVNextBattleState'], BGui: ['Niantic.Holoholo.Combat.UI', 'CombatVNextGuiController'],
      Group: ['Niantic.Holoholo.VNext', 'ChargeAttackGroupVNext'], Disp: ['Niantic.Holoholo.VNext', 'ChargeAttackDisplayVNext'],
      Shield: ['Niantic.Holoholo.Combat.InputChallenge', 'ShieldModalGuiController'], Chal: ['Niantic.Holoholo.Combat.InputChallenge', 'ParticleTapInputChallenge'],
      Resolve: ['Niantic.Holoholo.Incident', 'IncidentCombatResolveGuiController'], Enc: ['Niantic.Holoholo.Encounter', 'EncounterInteractionState'],
      Helper: ['Niantic.Holoholo.Map', 'MapPlaceNpcHelper'], Deco: ['Niantic.Holoholo.MapPlaceDecoration', 'NpcPlayerMapPlaceDecoration'],
      Tap: ['TouchScript.Gestures', 'TapGesture'], ItemBagImpl: ['Niantic.Holoholo.Internal', 'ItemBagImpl'],
      PokemonBagImpl: ['Niantic.Holoholo.Internal', 'PokemonBagImpl'], BuddySvc: ['Niantic.Holoholo.Buddy', 'BuddyPokemonService'], Item: ['Holoholo.Rpc', 'Item']};
    var miss = [];
    for (var nm in want) { K[nm] = byName(want[nm][0], want[nm][1]); if (!K[nm]) miss.push(want[nm].join('.')); }
    if (miss.length) return {ok: false, missing: miss};
    O.gsChild = fieldBy(K.GameState, function (n) { return n === '<ChildState>k__BackingField'; });
    O.gsActive = fieldBy(K.GameState, function (n) { return n === '<IsActiveState>k__BackingField'; });
    O.guiState = fieldBy(K.Gui, function (n) { return n === 'currentState'; });
    O.dirStops = fieldBy(K.Dir, function (n, t) { return /Dictionary(`2)?<System\.String, ?Niantic\.Holoholo\.Pokestop\.IMapPokestop>/.test(t); });
    O.msFort = fieldBy(K.Stop, function (n, t) { return t === 'Holoholo.Rpc.PokemonFortProto'; });
    O.fLat = fieldBy(K.Fort, function (n) { return n === 'Latitude'; }); O.fLng = fieldBy(K.Fort, function (n) { return n === 'Longitude'; });
    O.bpTeam = fieldBy(K.BParty, function (n) { return n === 'TeamProtos'; });
    O.guiCharge = fieldBy(K.BGui, function (n, t) { return /IChargeAttackGroupVNext$/.test(t); });
    O.cdCharged = fieldBy(K.Disp, function (n) { return n === '<IsCharged>k__BackingField'; });
    O.mgScore = fieldBy(K.Chal, function (n) { return n === 'FinalScore'; });
    O.stopNpcHelper = fieldBy(K.Stop, function (n) { return n === '<MapPlaceNpcHelper>k__BackingField'; });
    O.helperDeco = fieldBy(K.Helper, function (n) { return n === '<NpcDecoration>k__BackingField'; });
    O.decoTap = fieldBy(K.Deco, function (n) { return n === 'tapGesture'; });
    O.tapInv = fieldBy(K.Tap, function (n) { return n === 'tappedInvoker'; });
    O.psWidget = fieldBy(K.PartyState, function (n, t) { return /ICombatPokemonPartyWidget$/.test(t); });
    O.wDyno = fieldBy(K.Widget, function (n) { return n === 'dynoScrollRect'; });
    K.HitInfo = byName('Niantic.Holoholo.Combat.InputChallenge', 'ParticleHitInfo'); K.MiniGame = byName('Niantic.Holoholo.Combat.InputChallenge', 'ParticleMiniGame');
    K.Counter = byName('Niantic.Holoholo.Combat.InputChallenge', 'ParticleTapCounter'); K.BPS = byName('Niantic.Holoholo.VNext', 'BattlePokemonState');
    K.VState = byName('Niantic.Holoholo.VNext', 'BattleState'); K.Director = byName('Niantic.Holoholo.VNext', 'BattleDirector');
    if (!K.HitInfo || !K.MiniGame || !K.Counter || !K.BPS || !K.VState || !K.Director) return {ok: false, missing: ['minigame / battle-state classes']};
    O.chalMg = fieldBy(K.Chal, function (n, t) { return t === 'Niantic.Holoholo.Combat.InputChallenge.ParticleMiniGame'; });
    O.mgCounter = fieldBy(K.MiniGame, function (n) { return n === 'tapCounter'; });
    O.hiCount = fieldBy(K.HitInfo, function (n) { return n === '<HitCount>k__BackingField'; });
    O.hiPos = fieldBy(K.HitInfo, function (n) { return n === '<HitPositionArray>k__BackingField'; });
    O.chalObs = fieldBy(K.Chal, function (n) { return n === 'observed'; });
    O.vsOpp = fieldBy(K.VState, function (n) { return n === 'ActiveOpponents'; }); O.vsAll = fieldBy(K.VState, function (n) { return n === 'AllActors'; });
    O.bpsHp = fieldBy(K.BPS, function (n) { return n === 'CurrentHealth'; }); O.bpsMax = fieldBy(K.BPS, function (n) { return n === 'MaxHealth'; });
    O.cdEff = fieldBy(K.Disp, function (n) { return n === 'effectivenessText'; });
    M.cntNotify = methodOn(K.Counter, 'Notify', 1); M.dirState = methodOn(K.Director, 'get_CurrentState', 0);
    K.Actor = byName('Niantic.Holoholo.VNext', 'BattleActorState'); if (!K.Actor) return {ok: false, missing: ['BattleActorState']};
    M.actorActive = methodOn(K.Actor, 'get_ActivePokemonState', 0); M.actorShields = methodOn(K.Actor, 'get_RemainingCombatShields', 0);
    M.inputBlocked = methodOn(K.Director, 'get_InputBlocked', 0);
    O.vsAlly = fieldBy(K.VState, function (n) { return n === 'ActiveAllies'; }); O.bpsEnergy = fieldBy(K.BPS, function (n) { return n === 'CurrentEnergy'; });
    O.bpsShields = fieldBy(K.BPS, function (n) { return n === 'CurrentShields'; });
    M.noShield = methodOn(K.Shield, 'ShieldDismissUiClicked', 0);
    [['Niantic.Holoholo.AR', 'ArPlusDeviceService'], ['Niantic.Holoholo.AR', 'ArStandardDeviceService']].forEach(function (c) {
      var k = byName(c[0], c[1]); if (!k) return;
      var g = methodOn(k, 'get_Enabled', 0), en = methodOn(k, 'Enable', 1); if (!g || !en) return;
      instances(k, 4).forEach(function (o) { AROFF.svc.push({o: o, get: g, set: en, name: c[1]}); }); });
    O.wParties = fieldBy(K.Widget, function (n, t) { return /List`?1?<Niantic\.Holoholo\.Battle\.BattleParty>/.test(t); });
    O.psChar = fieldBy(K.PartyState, function (n, t) { return /InvasionCharacter$/.test(t); });
    O.ibPokeBag = fieldBy(K.ItemBagImpl, function (n, t) { return t === 'Niantic.Holoholo.IPokemonBag'; });
    M.topGui = methodOn(K.GLS, 'TopGui', 0);
    M.isActive = methodOn(K.Stop, 'get_IsIncidentActive', 0); M.incType = methodOn(K.Stop, 'get_ActiveIncidentType', 0);
    M.inRange = methodOn(K.Stop, 'get_IsIncidentActiveAndInRange', 0); M.npc = methodOn(K.Stop, 'get_NPCCharacter', 0);
    M.submit = methodOn(K.Widget, 'SubmitButtonPressed', 0); M.enemyTip = methodOn(K.Widget, 'get_EnemyPokemonForTip', 0); M.enemyType = methodOn(K.Widget, 'get_EnemyTypeForTip', 0);
    M.panelParty = methodOn(K.Panel, 'get_BattleParty', 0); M.panelNum = methodOn(K.Panel, 'get_CurrentPartyNumber', 0); M.refreshPickers = methodOn(K.Panel, 'RefreshPickers', 1);
    M.swapSlot = methodOn(K.BParty, 'SwapPokemonIntoSlot', 2);
    M.cd1 = methodOn(K.Group, 'get_ChargeAttack1Display', 0); M.cd2 = methodOn(K.Group, 'get_ChargeAttack2Display', 0);
    M.chargeTap = methodOn(K.Disp, 'ChargeAttackButtonTapped', 0); M.shield = methodOn(K.Shield, 'ShieldUiClicked', 0);
    M.msLeft = methodOn(K.Chal, 'get_MsLeft', 0);
    K.GH = byName('Niantic.Holoholo.VNext', 'BattleGestureHandlerVNext'); K.CGH = byName('Niantic.Holoholo.VNext', 'CombatVNextGestureHandler');
    O.ghTap = K.GH ? fieldBy(K.GH, function (n) { return n === 'tapGesture'; }) : -1;
    O.ghOnFast = K.GH ? fieldBy(K.GH, function (n) { return n === 'OnFastAttack'; }) : -1;
    O.ghAuto = K.GH ? fieldBy(K.GH, function (n, t) { return n === 'autoTapInterval' && /Single$/.test(t); }) : -1;
    O.ghFastOn = K.GH ? fieldBy(K.GH, function (n, t) { return n === 'FastAttackInputEnabled' && /Boolean$/.test(t); }) : -1;
    O.gPos = fieldBy(K.Tap, function (n, t) { return n === 'cachedScreenPosition' && /Vector2$/.test(t); });
    O.ghPress = K.GH ? fieldBy(K.GH, function (n) { return n === 'pressGesture'; }) : -1; O.ghRel = K.GH ? fieldBy(K.GH, function (n) { return n === 'releaseGesture'; }) : -1;
    O.ghHold = K.GH ? fieldBy(K.GH, function (n, t) { return n === 'HoldToAttackEnabled' && /Boolean$/.test(t); }) : -1;
    O.ghAutoCh = K.GH ? fieldBy(K.GH, function (n, t) { return n === 'enableAutoChargeButton' && /Boolean$/.test(t); }) : -1;
    O.ghMode = K.GH ? fieldBy(K.GH, function (n, t) { return /FastMoveInputMode$/.test(t); }) : -1;
    K.PressG = byName('TouchScript.Gestures', 'PressGesture'); O.pressInv = K.PressG ? fieldBy(K.PressG, function (n) { return n === 'pressedInvoker'; }) : -1;
    K.RelG = byName('TouchScript.Gestures', 'ReleaseGesture'); O.relInv = K.RelG ? fieldBy(K.RelG, function (n) { return n === 'releasedInvoker'; }) : -1;
    M.onPressed = K.GH ? methodOn(K.GH, 'OnPressed', 2) : null;
    say('dbg', 'press/release gestures: press@' + O.ghPress + ' inv@' + O.pressInv + ' release@' + O.ghRel + ' inv@' + O.relInv + ' OnPressed ' + !!M.onPressed + ' mode@' + O.ghMode);
    K.SwapBtn = byName('Niantic.Holoholo.VNext', 'SwapButtonVNext'); M.swapBtn = K.SwapBtn ? methodOn(K.SwapBtn, 'Swap', 0) : null;
    O.sbCp = K.SwapBtn ? fieldBy(K.SwapBtn, function (n) { return n === 'cpAmount'; }) : -1;
    O.sbCpC = K.SwapBtn ? fieldBy(K.SwapBtn, function (n) { return n === 'cpAmountCompact'; }) : -1;
    K.InvDlg = byName('Niantic.Holoholo.Incident', 'IncidentInvasionDialogGui'); M.dlgContinue = K.InvDlg ? methodOn(K.InvDlg, 'ClickedToContinue', 0) : null;
    K.Inter = byName('Niantic.Holoholo.Combat.NpcTrainers', 'NpcTrainerInterstitialGui'); M.pressChallenge = K.Inter ? methodOn(K.Inter, 'PressChallenge', 0) : null;
    K.BaseMD = byName('Niantic.Holoholo.UI', 'BaseModalDialog'); M.mdButton = K.BaseMD ? methodOn(K.BaseMD, 'ButtonPressed', 1) : null;
    O.mdParam = M.mdButton ? paramType(M.mdButton, 0) : '?';
    K.UObj = byName('UnityEngine', 'Object');
    M.findOfType = K.UObj ? (methodSig(K.UObj, 'FindObjectOfType', ['System.Type']) || methodSig(K.UObj, 'FindAnyObjectByType', ['System.Type']) ||
                             methodSig(K.UObj, 'FindFirstObjectByType', ['System.Type'])) : null;
    say('dbg', 'Unity object lookup: ' + (M.findOfType ? cs(MGNM(M.findOfType)) + '(System.Type)' : 'NOT FOUND'));
    say('dbg', 'in-game actions: tapGesture@' + O.ghTap + ' OnFastAttack@' + O.ghOnFast + ' tapPoint@' + O.gPos + ' Swap ' + !!M.swapBtn + ' cp@' + O.sbCp + '/' + O.sbCpC +
        ' ClickedToContinue ' + !!M.dlgContinue + ' PressChallenge ' + !!M.pressChallenge + ' ButtonPressed(' + O.mdParam + ')');
    O.chalDur = fieldBy(K.Chal, function (n, t) { return n === 'durationMs' && /Int64$/.test(t); });
    try {   /* metadata only (no object read): what the minigame class offers -- to cut the ~4.2 s it stays open after Excellent */
      var CGM = f('il2cpp_class_get_methods', 'pointer', ['pointer', 'pointer']), MGN = f('il2cpp_method_get_name', 'pointer', ['pointer']),
          MPC = f('il2cpp_method_get_param_count', 'uint32', ['pointer']);
      var mlist = function (k) { var it = Memory.alloc(PS); it.writePointer(NULL); var out = [], m; while (!(m = CGM(k, it)).isNull()) out.push(cs(MGN(m)) + '/' + MPC(m)); return out.join(' '); };
      say('dbg', 'minigame class: ' + mlist(K.Chal) + ' | fields ' + fieldsOf(K.Chal).map(function (x) { return x.name + '@' + x.off + ':' + x.tn.split('.').pop(); }).join(' '));
    } catch (e) { say('dbg', 'minigame class listing failed: ' + e); }
    try { say('dbg', 'BattlePokemonState fields: ' + fieldsOf(K.BPS).map(function (x) { return x.name + '@' + x.off + ':' + x.tn.split('.').pop(); }).join(' ')); } catch (e) {}
    M.startEnc = methodOn(K.Resolve, 'StartEncounterButtonClicked', 0); M.resolveDone = methodOn(K.Resolve, 'DoneButtonClicked', 0);
    M.capture = methodOn(K.Enc, 'AttemptCapture', 1);
    M.getPokemon = methodOn(K.PokemonBagImpl, 'GetPokemon', 1); M.itemCount = methodOn(K.ItemBagImpl, 'GetItemCount', 1);
    M.allPokemon = methodOn(K.PokemonBagImpl, 'get_AllPokemon', 0);
    M.useItem = methodOn(K.ItemBagImpl, 'UseItemOnPokemon', 2); M.bWho = methodOn(K.BuddySvc, 'get_BuddyPokemon', 0);
    var bad = [];
    for (var o in O) if (O[o] === undefined || O[o] < 0) bad.push('field ' + o);
    for (var m in M) if (!M[m]) bad.push('method ' + m);
    if (bad.length) return {ok: false, missing: bad};
    ITEM = enumLits(K.Item);
    ['Potion', 'SuperPotion', 'HyperPotion', 'MaxPotion', 'Revive', 'MaxRevive'].forEach(function (n) { if (ITEM[n] !== undefined) ITEM_NAME[ITEM[n]] = n; else bad.push('Item.' + n); });
    fieldsOf(K.Poke).forEach(function (x) { if (/^pokemonDisplay_?$/i.test(x.name)) { try { fieldsOf(IL.classFromType(x.t)).forEach(function (y) {
      if (/^form_?$/i.test(y.name)) DOFF.form = y.off; else if (/^alignment_?$/i.test(y.name)) DOFF.alignment = y.off; }); } catch (e) {} } });
    ['stamina', 'maxStamina', 'cp', 'id', 'pokemonId', 'deployedFortId', 'isEgg', 'move1', 'move2', 'move3', 'individualAttack', 'individualDefense',
     'individualStamina', 'cpMultiplier'].forEach(function (x) { if (protoOffs()[x] === undefined) bad.push('PokemonProto.' + x); });
    if (bad.length) return {ok: false, missing: bad};
    /* instance lookups (C walk) BEFORE the hook, never after */
    instances(K.Root, 8).forEach(function (o) { try { if (!ROOT && o.add(O.gsActive).readU8()) ROOT = o; } catch (e) {} });
    GLS = instances(K.GLS, 8);
    var best = -1;
    instances(K.Dir, 8).forEach(function (d) { try { var D0 = d.add(O.dirStops).readPointer(); if (D0.isNull()) return; var c = D0.add(32).readS32(); if (c > best) { best = c; DIR = d; } } catch (e) {} });
    var ibs = []; instances(K.ItemBagImpl, 8).forEach(function (b) { try { var pb = b.add(O.ibPokeBag).readPointer(); if (!pb.isNull() && pb.readPointer().equals(K.PokemonBagImpl)) ibs.push(b); } catch (e) {} });
    IBAG = pickGraph(ibs);
    BUDSVC = graphPick(instances(K.BuddySvc, 8), 'BuddyPokemonService');
    try {   /* one reusable hit report: an array of hit positions + the report, both held by GC handles for the session */
      var pf = fieldsOf(K.HitInfo).filter(function (x) { return x.name === '<HitPositionArray>k__BackingField'; })[0];
      var ak = IL.classFromType(pf.t), ek = cs(IL.className(ak)).slice(-2) === '[]' ? CEC(ak) : NULL, arr = NULL;
      if (!ek.isNull()) { arr = ANEW(ek, 16); GCH(arr, 0); }
      var h = ONEW(K.HitInfo); GCH(h, 0);
      if (!arr.isNull()) { if (WB) WB(h, h.add(O.hiPos), arr); else h.add(O.hiPos).writePointer(arr); }
      h.add(O.hiCount).writeS32(HITN); HIT = h;
    } catch (e) { HIT = NULL; }
    if (!ROOT || !DIR || !IBAG || !BUDSVC) return {ok: false, missing: ['instances: root ' + !!ROOT + ' dir ' + !!DIR + ' bag ' + !!IBAG + ' buddy ' + !!BUDSVC], notes: GRAPH_NOTES};
    Interceptor.attach(methodOn(K.Sched, 'LateUpdate', 0).readPointer(), function () { tick(); });
    var items = {}; ['Potion', 'SuperPotion', 'HyperPotion', 'MaxPotion', 'Revive', 'MaxRevive'].forEach(function (n) { items[n] = 0; });
    var vtypes = {}; fieldsOf(K.VState).forEach(function (x) { if (/Active|PokemonList|AllyTeam|AllActors/.test(x.name)) vtypes[x.name] = x.tn; });
    fieldsOf(K.BPS).forEach(function (x) { if (x.name === 'Actor') vtypes['BPS.Actor'] = x.tn; });
    return {ok: true, disp: DOFF, vtypes: vtypes, chain: walk(), stopsDict: best, graphs: GRAPH ? GRAPH.graphs : 0, hit: !HIT.isNull(), hitPos: fieldsOf(K.HitInfo).map(function (x) { return x.name + ':' + x.tn; })};
  },
  roster: function () { ROST.want = true; return true; },   /* a flag only: the tick reads the bag on the game thread */
  opts: function (o) { if (o && o.buddy !== undefined) BUDLAST = !!o.buddy; return {buddy: BUDLAST}; },
  radar: function () { return ITEMS; },
  stops: function () { var out = []; for (var fid in STOPS) { var s = STOPS[fid]; out.push({fid: fid, lat: s.lat, lng: s.lng, type: s.type, ch: s.ch, inrange: s.inrange, fig: s.fig}); } return {at: STOPS_AT, rows: out, chain: CHAIN, top: TOP}; },
  open: function (fid) { OPEN_REQ = fid; return true; },
  auto: function (on, hold) { AUTO = !!on; HOLD = !!hold; return AUTO; },
  team: function (ids) { TEAMQ = ids.map(String); return TEAMQ.length; },
  state: function () { return {chain: CHAIN, top: TOP, phase: PH, stat: STAT, buddy: BUD.id}; },
  items: function () { var c = {}; for (var n in ITEM_NAME) c[ITEM_NAME[n]] = 0; return c; }
};
"""


def log(s):
    print("%s %s" % (time.strftime("%H:%M:%S"), s), flush=True)


def meters(a, b):
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 6371000 * 2 * math.asin(math.sqrt(h))


# ---- the switch, its options, this run's counters -------------------------------------------------------------------------
S = os.path.join(HERE, "rocket_state")           # everything this runner keeps (the Termux user's own folder on the phone)
STOPFILE = os.path.join(S, "stop")               # the PC's stop: the battle in progress is finished, then it lets go
RUNF = os.path.join(S, "run.json")               # this run's counters
CYCLES = os.path.join(S, "cycles.jsonl")         # one line per battle: where its seconds went
CHT, FAROUTE = os.path.join(S, "cht.txt"), os.path.join(S, "fa_route.txt")
COOLDOWN = os.path.join(S, "cooldown_obs.jsonl")
CRASHF = os.path.join(S, "attach_crash.json")
T = "/data/local/tmp/"
SWITCH = T + "pogo_rocket.on"
OPTF = {"target": T + "pogo_rocket_target.on", "stop": T + "pogo_rocket_stop.on", "range": T + "pogo_rocket_range.on",
        "buddy": T + "pogo_rocket_buddy.on", "quick": T + "pogo_rocket_quick.on"}
GYMFLAG = T + "pogo_gym.on"
PKG = "com.nianticlabs.pokemongo"
LEADER_CH, GIOVANNI = (41, 42, 43), 44
LEADER_NAMES = ("Cliff", "Arlo", "Sierra")
EXIT_FAIL, EXIT_STOP, EXIT_DONE = 1, 86, 87
# Median battle seconds per lineup, measured 2026-12-03 (99 battles): what "the quickest grunt" means in leaders mode until
# this phone has its own battles on file (rocket_state/cycles.jsonl).
LT_DEFAULT = {"Bug-type Male Grunt": 48, "Cliff": 90, "Dark-type Female Grunt": 47, "Dragon-type Female Grunt": 39,
              "Electric-type Female Grunt": 50, "Fairy-type Female Grunt": 50, "Fighting-type Female Grunt": 66,
              "Fire-type Female Grunt": 49, "Flying-type Female Grunt": 50, "Ghost-type Male Grunt": 53, "Grass-type Male Grunt": 52,
              "Ground-type Male Grunt": 36, "Ice-type Female Grunt": 49, "Male Grunt": 76, "Normal-type Male Grunt": 49,
              "Psychic-type Male Grunt": 62, "Rock-type Male Grunt": 49, "Sierra": 102, "Water-type Female Grunt": 60,
              "Water-type Male Grunt": 42}


def _read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return None


def switch_on(a):
    """The switch holds 1 (no --switch: always on). One read can land between the writer's truncate and its write, so
    "not 1" is believed only twice."""
    if not a.switch:
        return True
    if _read(a.switch) == "1":
        return True
    time.sleep(0.3)
    return _read(a.switch) == "1"


def stop_wanted(a):
    return os.path.exists(STOPFILE) or not switch_on(a)


def read_opts(a):
    """The options: the command line's, and with --switch the app's files over them (read live, between battles). A file
    that is missing or holds nonsense leaves the default."""
    o = {"target": a.target, "stop": max(0, a.stop_after), "range": max(0, a.radius), "buddy": 0 if a.no_buddy else 1,
         "quick": 0 if a.full_minigame else 1}
    if a.switch:
        t = (_read(OPTF["target"]) or "").lower()
        if t in ("all", "leaders", "grunts"):
            o["target"] = t
        for k, hi in (("stop", 9999), ("range", 20000), ("buddy", 1), ("quick", 1)):
            v = _read(OPTF[k])
            if v and v.isdigit() and len(v) <= 6:
                o[k] = min(hi, int(v))
    return o


def dist_words(m):
    return "%d m" % m if m < 1000 else ("%.1f km" % (m / 1000.0)).replace(".0 km", " km")


def opts_words(o):
    return "; ".join((
        {"all": "every grunt and leader", "leaders": "leaders only (just the grunts a Rocket Radar needs)",
         "grunts": "grunts only (no leader, no Rocket Radar used)"}[o["target"]],
        ("stop after %d %s" % (o["stop"], "leaders" if o["target"] == "leaders" else "wins")) if o["stop"] else "no stop count",
        ("jumps up to %s" % dist_words(o["range"])) if o["range"] else "no jumps (only Rocket stops in reach)",
        "buddy last" if o["buddy"] else "the three best (no buddy slot)",
        "quick minigame" if o["quick"] else "full minigame"))


def run_new(since):
    return {"since": since, "won": 0, "lost": 0, "leaders": 0, "grunts": 0, "t0": int(time.time()), "log": []}


def run_save(st):
    try:
        tmp = RUNF + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f)
        os.replace(tmp, RUNF)
    except OSError:
        pass


def run_load(a):
    """This run's counters. A run = one flip of the switch (the switch file's time; catcher_ctl.sh rocket-on writes the file
    only when it was off): a deploy, a game restart or the supervisor starting the runner again keep counting, off and
    on again starts from 0. No switch (the PC): every start is a new run."""
    since = 0
    if a.switch:
        try:
            since = int(os.path.getmtime(a.switch))
        except OSError:
            since = 0
        try:
            with open(RUNF, encoding="utf-8") as f:
                st = json.load(f)
            if since and isinstance(st, dict) and st.get("since") == since:
                for k, v in run_new(since).items():
                    st.setdefault(k, v)
                return st
        except (OSError, ValueError):
            pass
    st = run_new(since)
    run_save(st)
    return st


def goal(st, o):
    """(reached, words): what STOP AFTER counts -- leaders beaten in leaders mode, wins otherwise. 0 = no count."""
    cnt, what = (st["leaders"], "leaders beaten") if o["target"] == "leaders" else (st["won"], "won")
    if o["stop"] > 0:
        return cnt >= o["stop"], "%d of %d %s" % (cnt, o["stop"], what)
    return False, "%d %s" % (cnt, what)


def crash_note():
    """The game went away within 30 s of our attach: written down (see crash_hold)."""
    try:
        with open(CRASHF, encoding="utf-8") as f:
            ts = [t for t in json.load(f) if isinstance(t, (int, float))]
    except (OSError, ValueError):
        ts = []
    try:
        with open(CRASHF, "w", encoding="utf-8") as f:
            json.dump((ts + [int(time.time())])[-6:], f)
    except OSError:
        pass


def crash_hold(now=None):
    """Twice in 10 minutes the game went away right after this runner attached: no third attach (the catcher's own
    crash-loop rule). It lifts by itself 10 minutes after the second one."""
    try:
        with open(CRASHF, encoding="utf-8") as f:
            ts = [t for t in json.load(f) if isinstance(t, (int, float))]
    except (OSError, ValueError):
        return False
    now = time.time() if now is None else now
    return len([t for t in ts if 0 <= now - t < 600]) >= 2


class Status(threading.Thread):
    """The app's one line: 'HH:MM:SS text' in the status file, rewritten when the text changes and at least every 12 s (the
    app calls a line older than 60 s dead). The file must exist already: root makes it (run_rocket.sh), Termux cannot
    create a file in /data/local/tmp. No path = nothing is written (the PC)."""

    def __init__(self, path):
        super().__init__(daemon=True)
        self.path, self.text, self.at, self.stop = path, "", 0.0, False

    def set(self, text):
        if text != self.text:
            self.text = text
            self.write()

    def write(self):
        if not self.path or not self.text:
            return
        try:
            with open(self.path, "w", encoding="utf-8") as f:
                f.write("%s %s\n" % (time.strftime("%H:%M:%S"), self.text))
            self.at = time.time()
        except OSError:
            pass

    def run(self):
        while not self.stop:
            time.sleep(3)
            if time.time() - self.at >= 12:
                self.write()


def on_screen():
    """Pokemon GO is the app on screen and the screen is on (the catcher's rule too: nothing acts while he is in another
    app). A read that fails counts as not on screen. The phone asks /proc first: a game in the background costs no
    dumpsys call. (No `exit` in a command for the phone's root shell: it would end the shell itself.)"""
    look = ("dumpsys activity activities 2>/dev/null | grep -m1 -E 'topResumedActivity|ResumedActivity'; "
            "dumpsys power 2>/dev/null | grep -m1 mWakefulness=")
    try:
        if op.ON_PHONE:
            out = ch.adb("a=$(cat /proc/$(pidof -s %s)/oom_score_adj 2>/dev/null); echo adj=$a; "
                         "if [ \"$a\" = 0 ]; then %s; fi" % (PKG, look))
            if not re.search(r"^adj=0\s*$", out, re.M):
                return False
        else:
            out = ch.adb(look)
        return (PKG + "/") in out and ("mWakefulness=" not in out or "mWakefulness=Awake" in out)
    except Exception:
        return False


def game_pid():
    """The game's process id now (0: none, or the read failed)."""
    try:
        return int((ch.adb("pidof -s %s" % PKG).split() or ["0"])[0])
    except Exception:
        return 0


def gone_watch(sess):
    """{"v": True} once the session is lost for any reason but our own detach. frida reports that one too
    ("application-requested"): counted, every quick normal stop looked like the game closing under us."""
    gone = {"v": False}

    def on_detached(reason=None, *x):
        if reason != "application-requested":
            gone["v"] = True

    sess.on("detached", on_detached)
    return gone


def went_away(gone, pid, t_attach):
    """The game closed under this runner within 30 s of its attach: the session was lost (not by our own detach) and the
    process it attached to is not there any more."""
    if time.time() - t_attach >= 30:
        return False
    if not gone["v"]:
        time.sleep(0.5)                            # the session's "detached" can land a moment after the call that failed
    try:
        same = int(pid) == game_pid()
    except (TypeError, ValueError):
        same = False
    return bool(gone["v"]) and not same


def first_roster(ev, on_scr, in_battle, leave, say, slice_s=3.0, need_s=25.0, off_s=60.0):
    """Wait for the first bag read (ev = its answer is here). Nothing answers while the game's thread stands still (he is
    in another app -- the app itself, right after the flip), and the bag is never read during a battle: both are waited
    for, neither is a failure. "got" = an answer is here; "leave" = the switch went off / the game went away; "off" = off
    screen for off_s (let go of the game); "none" = need_s on screen with no battle, and still no answer."""
    clean, t_last, off_since = 0.0, time.time(), None
    while not ev.wait(slice_s):
        now = time.time()
        dt, t_last = now - t_last, now
        if leave():
            return "leave"
        if not on_scr():
            clean, off_since = 0.0, off_since or now
            if now - off_since > off_s:
                return "off"
            say("Pokemon GO is not on screen -- waiting")
            continue
        off_since = None
        if in_battle():
            clean = 0.0
            say("waiting: the battle on screen is yours -- Rocket Battle starts when it is over")
            continue
        clean += dt
        if clean >= need_s:
            return "none"
    return "got"


def pick_order(team, alive, act, buddy, cost):
    """After a faint: the living reserves, the one to send in first. cost(i) = seconds to beat the opponent on the field,
    weighed by what it does to us (None = not known). The buddy goes in before another reserve only when it is clearly
    better (30 %: the swap's own rule) -- BUDDY LAST otherwise holds here too. buddy = None: no buddy slot."""
    def key(i):
        c = cost(i)
        c = 9e9 if c is None else float(c)
        return c / 0.7 if (buddy is not None and i == buddy) else c

    return sorted([i for i in team if i != act and alive.get(i, True)], key=key)


def teleport(lat, lng):
    return ch.adb("am start-foreground-service -n com.theappninjas.fakegpsjoystick/.service.OverlayService "
                  "-a theappninjas.gpsjoystick.TELEPORT --ef lat %.7f --ef lng %.7f" % (lat, lng)).strip()[-120:]


def where():
    q = ch.fix()
    return (q[0], q[1]) if q else None


def joystick_ok():
    """The GPS joystick is spoofing: its overlay runs and Android has a mock fix. No jump is ever sent without it (the
    game must never see a real position from a jump that did not happen)."""
    try:
        return bool(ch.adb("pidof com.theappninjas.fakegpsjoystick:overlay").strip()) and ch.fix() is not None
    except Exception:
        return False


class Orbiter(threading.Thread):
    """Gym mode's never-stand-still (gym_run.Mover.orbit): a joystick WALK circling the grunt's stop at r m and 10.4 km/h
    (egg + buddy walking credit), re-sent when the stop changes, when the walk should have finished, or when the avatar
    has not moved 1.5 m in 8 s. center = None: no walk (the next teleport is coming, or jumps are off)."""

    def __init__(self, speed=10.4, r=15.0):
        super().__init__(daemon=True)
        self.speed, self.r, self.center, self.stop = speed, r, None, False
        self.key, self.sent, self.expect, self.samples = None, 0.0, 0.0, []

    def tick(self):
        c = self.center
        if not c:
            return
        q = ch.fix()
        here = (q[0], q[1]) if q else c
        now = time.monotonic()
        self.samples = [x for x in self.samples if now - x[2] <= 12] + [(here[0], here[1], now)]
        old = [x for x in self.samples if now - x[2] >= 8]
        stalled = bool(old) and ch.meters(old[-1][:2], here) < 1.5
        key = (round(c[0], 5), round(c[1], 5), self.r)
        if key == self.key and not stalled and now - self.sent <= self.expect:
            return
        n, cl = 12, math.cos(math.radians(c[0]))
        ring = [(c[0] + self.r * math.cos(2 * math.pi * i / n) / 111320.0, c[1] + self.r * math.sin(2 * math.pi * i / n) / (111320.0 * cl))
                for i in range(n)]
        i0 = min(range(n), key=lambda i: ch.meters(here, ring[i]))
        pts = [ring[(i0 + i) % n] for i in range(n * 30 + 1)]
        ch.api("WALK", '--es waypoints "%s" --ef speed %s' % (";".join("%.6f,%.6f" % pt for pt in pts), self.speed))
        route = ch.meters(here, pts[0]) + sum(ch.meters(a, b) for a, b in zip(pts, pts[1:]))
        self.key, self.sent, self.expect, self.samples = key, now, route / (self.speed / 3.6) + 10, []
        log("walk     circling %.6f,%.6f at %.0f m, %.1f km/h%s" % (c[0], c[1], self.r, self.speed, " (it had stalled)" if stalled else ""))

    def run(self):
        while not self.stop:
            try:
                self.tick()
            except Exception as e:
                log("walk: %s" % e)
            time.sleep(3)


def main():
    ap = argparse.ArgumentParser(description="Rocket Battle runner (the AutoCatcher app's Rocket Battle switch). The file's own text has the details.")
    ap.add_argument("--switch", help="run only while this file holds 1; the options come from the app's files (the phone's supervisor)")
    ap.add_argument("--status", help="write the app's one status line into this file")
    ap.add_argument("--preflight", action="store_true", help="READ-ONLY: attach, read, say PASS / FAIL, unload")
    ap.add_argument("--target", choices=("all", "leaders", "grunts"), default="all")
    ap.add_argument("--stop-after", type=int, default=0, help="stop after this many wins (leaders mode: leaders); 0 = no count")
    ap.add_argument("--radius", type=int, default=2500, help="metres it may jump; 0 = no jumps")
    ap.add_argument("--no-buddy", action="store_true", help="the three best fight (no buddy in slot 3)")
    ap.add_argument("--full-minigame", action="store_true", help="the charged-move minigame runs out by itself")
    ap.add_argument("--max", type=int, default=0, help="stop after this many battles STARTED (0 = no limit)")
    ap.add_argument("--hold", action="store_true", help="stop at the party screen and only report what it sees")
    ap.add_argument("--dry", action="store_true", help="list the Rocket stops on the map and leave")
    ap.add_argument("--diag", action="store_true", help="read-only: who listens to the battle's gestures")
    a = ap.parse_args()
    os.makedirs(S, exist_ok=True)
    status = Status(a.status)
    status.start()
    said = {"t": ""}
    look_only = a.preflight or a.dry or a.diag

    def tell(text):
        """The app's line; the log gets it when it changes."""
        if text != said["t"]:
            said["t"] = text
            log("status   " + text)
        status.set(text)

    def out_stop(why):                             # it stops ITSELF: the supervisor holds this line, the app shows it in red
        tell("STOPPED: " + why)
        log("STOP: " + why)
        return EXIT_STOP

    def out_done(words):                           # the count of STOP AFTER is reached
        text = "%s -- for more: raise STOP AFTER, or flip the switch off and on" % words
        tell("DONE: " + text)
        log("DONE: " + text)
        return EXIT_DONE

    if os.path.exists(STOPFILE):
        os.remove(STOPFILE)
    try:
        rc.load()
    except Exception as e:
        if a.preflight:
            log("FAIL  game data: %s: %s" % (type(e).__name__, str(e)[:200]))
            log("PREFLIGHT FAIL (1)")
            return EXIT_FAIL
        return out_stop("the Rocket data could not be read (%s: %s) -- ask Claude" % (type(e).__name__, str(e)[:120]))
    o = read_opts(a)
    run = run_load(a)
    log("options  " + opts_words(o))
    reached, gtxt = goal(run, o)
    if reached and not look_only:
        return out_done(gtxt)
    if crash_hold() and not look_only:
        return out_stop("Pokemon GO closed twice right after the Rocket runner attached -- stopped for 10 minutes; ask Claude")
    if a.preflight and not on_screen():
        log("FAIL  the game is not on screen (open Pokemon GO, wait a minute, run this again)")
        log("PREFLIGHT FAIL (1)")
        return EXIT_FAIL
    while not on_screen():                         # attach only while Pokemon GO is the app on screen
        if stop_wanted(a):
            log("COMMAND stop (before the game was on screen)")
            return 0
        tell("Pokemon GO is not on screen -- it starts when the game is back")
        time.sleep(5)
    if a.switch and _read(GYMFLAG) == "1" and not look_only:
        tell("waiting: Gym Battle is on -- switch it off first")
        log("COMMAND stop (Gym Battle is on: two battle helpers never run in one game)")
        return 0
    tell("starting: attaching to the game")
    try:
        pg.wait_ready_to_attach(timeout_s=180, min_age_s=45)
        sess, pid = pg.get_session()
    except Exception as e:
        log("%s could not attach to the game (%s: %s)" % ("FAIL " if a.preflight else "FAIL:", type(e).__name__, str(e)[:160]))
        if a.preflight:
            log("PREFLIGHT FAIL (1)")
        return EXIT_FAIL
    t_attach = time.time()
    gone = gone_watch(sess)
    sc = sess.create_script(JS)
    orb = Orbiter()
    box = {"ex": None, "party": None, "phase": "other", "o": o, "gtxt": gtxt, "cur": None}
    roster_ev = threading.Event()
    cyc = {}
    LT = dict(LT_DEFAULT)                          # median battle seconds per lineup: the 12-03 numbers, then this phone's own
    try:
        by = {}
        with open(CYCLES, encoding="utf-8") as cf:
            for ln in cf:
                try:
                    r0 = json.loads(ln)
                except ValueError:
                    continue
                if r0.get("won") and r0.get("battle"):
                    by.setdefault(r0.get("lineup") or "?", []).append(r0["battle"])
        LT.update({k: statistics.median(v[-12:]) for k, v in by.items()})
    except OSError:
        pass

    def phase_tell(v):
        who = box.get("cur") or "Team GO Rocket"
        w = {"dialog": "talking to %s" % who, "party": "picking the team for %s" % who, "fight": "battling %s" % who,
             "resolve": "battle over -- collecting the rewards", "encounter": "catching the shadow Pokemon"}.get(v)
        if w:
            tell("%s%s | %s" % ("stopping after this battle -- " if box.get("stopping") else "", w, box.get("gtxt") or ""))

    def on_party(info):
        """The party screen's facts -> the counters -> the team (ids, best first) back into the game."""
        if not rc.have_roster():
            roster_ev.wait(15)
        etype = rc.HOLO_TYPE.get(info.get("etype") or 0)
        enemies = []
        if info.get("tipDex"):
            ps = rc.species(info["tipDex"], info.get("tipForm") or 0)
            if ps:
                enemies.append(ps[3])
        if etype and not any(etype in e for e in enemies):
            enemies.append((etype,))
        if not enemies:
            enemies = [()]                      # a leader / plain grunt with nothing shown: neutral, strongest fast moves
        bud = info.get("buddy")
        last = bool(box["o"]["buddy"]) and bool(bud)
        try:
            lname, slots, top = rc.team_for(info.get("ch"), etype, 40, exclude={bud} if last else ())
            box["pool"] = {f["id"]: f for f in rc.fighters((), include={bud} if bud else ())}
        except Exception as e:
            log("  team: %s: %s" % (type(e).__name__, e))
            box["party_fail"] = "your Pokemon could not be ranked: %s" % str(e)[:80]
            return
        box["party"] = {"info": info, "enemies": enemies, "top": top[:5], "lineup": lname}
        box["cur"] = lname
        tipname = (rc.species(info["tipDex"], info.get("tipForm") or 0) or [0, 0, 0, (), "?"])[4] if info.get("tipDex") else "?"
        log("PARTY grunt character %s, type %s, first Pokemon %s CP %s -> enemies %s; buddy %s (%s); panels %s" % (
            info.get("ch"), etype, tipname, info.get("tipCp"), enemies, bud, "last" if last else "no buddy slot", json.dumps(info.get("panels"))))
        log("  lineup %s: %s" % (lname, " / ".join(",".join("".join(t[:1]) for t in sl) for sl in slots)))
        log("  team (PvP fast move x type x bulk): " + "; ".join("%s CP %d [%s x%.2f, takes x%.2f, %s]" % (
            r["name"], r["cp"], r["fast"], r["eff"], r["dfn"], r["vs"]) for r in top[:4]))
        if a.hold:
            log("  --hold: no team sent")
            return
        try:
            box["ex"].team([r["id"] for r in top])
        except Exception as e:
            log("  team not sent: %s" % e)

    def cycle_done(won):
        t, end = dict(cyc), time.time()
        if "next" not in t:
            cyc.clear()                            # a battle he opened by hand: its phases never count for the next one
            return
        fe = t.get("resolve") or t.get("encounter")
        seg = {"jump_tap": t["acc"] - t["next"] if "acc" in t else None, "party": t["fight"] - t["party"] if "fight" in t and "party" in t else None,
               "battle": fe - t["fight"] if fe and "fight" in t else None, "win_map": end - fe if fe else None, "total": end - t["next"],
               "won": won, "lineup": (box.get("party") or {}).get("lineup") if "party" in t else box.get("cur")}
        f = lambda v: "-" if v is None else "%.0f s" % v
        try:
            fa = box["ex"].fa()
        except Exception:
            fa = {"n": t.get("taps0", 0), "route": "?", "period": 0}
        seg["hits"], seg["taps"], seg["fa_route"], seg["fa_period"] = t.get("hits", 0), fa["n"] - t.get("taps0", fa["n"]), fa.get("route"), fa.get("period")
        log("cycle    %s total %s = jump+tap %s, party %s, battle %s, win->map %s; %d fast attacks landed from %d in-game taps (%s, move every %s ms)" % (
            "WON" if won else "no win", f(seg["total"]), f(seg["jump_tap"]), f(seg["party"]), f(seg["battle"]), f(seg["win_map"]),
            seg["hits"], seg["taps"], seg["fa_route"], seg["fa_period"]))
        try:
            with open(CYCLES, "a", encoding="utf-8") as cf:
                cf.write(json.dumps(dict(seg, t=time.strftime("%m-%d %H:%M:%S"))) + "\n")
        except OSError:
            pass
        if won and seg["battle"] and seg["lineup"]:
            LT[seg["lineup"]] = 0.7 * LT.get(seg["lineup"], seg["battle"]) + 0.3 * seg["battle"]
        cyc.clear()

    def send_calc():
        """The grand calculus' numbers for the JS: our fast move's damage / energy / period and each charged move's real HP
        damage and cost, vs the opponent on the field (game-master numbers, the opponent's defense from its own HP)."""
        try:
            p, act, pool = box.get("opp"), box.get("active"), box.get("pool") or {}
            if not p or act not in pool or not box.get("ex"):
                return
            ps = rc.species(p.get("dex") or 0, p.get("form") or 0)
            if not ps:
                return
            me, ohp, obase, otypes = pool[act], int(p.get("max") or 150), ps[:3], ps[3]
            cpm = ohp / float(obase[2] + 15) if obase and obase[2] else 0.6
            odef = (obase[1] + 15) * cpm if obase else 150.0
            f = me["fast"]
            fd = rc.pvp_dmg(f[0], me["atk"], odef, rc.G["stab"] if f[3] in me["types"] else 1.0, rc.eff(f[3], otypes))
            chg = {}
            for c in me["ch"]:
                if c[1] < 0:
                    chg[c[4].replace("_FAST", "").replace("_", " ").title()] = {
                        "dmg": rc.pvp_dmg(c[0], me["atk"], odef, rc.G["stab"] if c[3] in me["types"] else 1.0, rc.eff(c[3], otypes)), "cost": -c[1]}
            box["ex"].calc({"fd": fd, "fe": f[1], "period": int(f[2] * 500), "ch": chg, "opp": ps[4], "ally": me["name"]})
            log("calc     %s vs %s %s: fast %d HP every %d ms (+%d energy); charged %s" % (
                me["name"], ps[4], "/".join(otypes), fd, f[2] * 500, f[1], ", ".join("%s %d HP for %d" % (k, v["dmg"], v["cost"]) for k, v in chg.items())))
        except Exception as e:
            log("calc: %s" % e)

    def maybe_swap(p):
        """A new opponent is out: if a living reserve beats it clearly faster than the one on the field, its own Swap()."""
        box["opp"] = p
        send_calc()
        try:
            ps = rc.species(p.get("dex") or 0, p.get("form") or 0)
            team, pool = box.get("team") or [], box.get("pool") or {}
            name = ps[4] if ps else "dex %s" % p.get("dex")
            if not ps or len(team) < 2:
                log("opp      %s CP %s (no swap math: %s)" % (name, p.get("cp"), "no species" if not ps else "no team"))
                return
            time.sleep(1.6)                                   # "Go, X!": the swap buttons take input after the entry
            act = box.get("active")
            ws = [(ps[3], 1.0)]
            lname = (box.get("party") or {}).get("lineup") or ""
            leader = lname in rc.LEADERS.values()
            scr = {i: rc.score(pool[i], ws, 0.55 if leader else 1.0) for i in team if i in pool}
            alive = box.get("alive") or {}
            res = [i for i in team if i != act and alive.get(i, True)]
            if not act or act not in scr or not res:
                log("opp      %s %s CP %s -- on the field %s" % (name, "/".join(ps[3]), p.get("cp"), (pool.get(act) or {}).get("name", "?")))
                return
            ohp = int(p.get("max") or 150)
            osh = (p.get("sha") if isinstance(p.get("sha"), int) and 0 <= p.get("sha") <= 3 else 2) if leader else 0
            tt = {i: rc.ttd(pool[i], ps[3], ps[:3], ohp, osh) for i in team if i in pool}
            cost = lambda i: tt[i][0] * (scr[i][1] ** 0.5)          # seconds to win it, weighed by what it does to us
            best = min(res, key=lambda i: cost(i) if i in tt else 9e9)
            cur, bb = scr[act], scr.get(best, (0, 9, 0))
            log("opp      %s (form %s) %s CP %s HP %d shields %s -- %s: %d/hit, %.0f s, takes x%.2f | %s: %d/hit, %.0f s, takes x%.2f" % (
                name, p.get("form"), "/".join(ps[3]), p.get("cp"), ohp, osh, pool[act]["name"], tt[act][1], tt[act][0], cur[1],
                (pool.get(best) or {}).get("name", "?"), tt.get(best, (0, 0))[1], tt.get(best, (0, 0))[0], bb[1]))
            if best in tt and cost(best) <= 0.7 * cost(act) and time.time() - box.get("swap_at", 0.0) > 60 and box.get("phase") == "fight":
                for k in range(2):                              # the JS serves it when the fight's input opens (up to 9 s)
                    box["ex"].swap(int(pool[best]["cp"]))           # the reserve button's own Swap(), in-game (no screen tap)
                    box["swap_at"] = time.time()
                    t_s = time.time()
                    while (time.time() - t_s < (9.5 if k == 0 else 2.5) and box.get("active") != best and box.get("opp") is p
                           and box.get("phase") == "fight"):
                        time.sleep(0.3)
                    if box.get("active") == best or box.get("opp") is not p or box.get("phase") != "fight":
                        break
                log("swap     -> %s CP %s: %s" % (pool[best]["name"], pool[best]["cp"],
                                               "done" if box.get("active") == best else ("a new opponent came first" if box.get("opp") is not p else "not taken (swap timer?)")))
        except Exception as e:
            log("swap: %s" % e)

    def pick_next():
        """Our Pokemon fainted: the living reserves, the best one for the opponent on the field first -> the JS calls that
        reserve's own button in the game's prompt (Benny 12-04: "select the next pokemon faster"; the countdown was run
        out before: 13 s per faint)."""
        try:
            team, pool, alive = box.get("team") or [], box.get("pool") or {}, box.get("alive") or {}
            p, costs = box.get("opp") or {}, {}
            ps = rc.species(p.get("dex") or 0, p.get("form") or 0) if p else None
            if ps:
                leader = ((box.get("party") or {}).get("lineup") or "") in rc.LEADERS.values()
                ohp = int(p.get("max") or 150)
                osh = (p.get("sha") if isinstance(p.get("sha"), int) and 0 <= p.get("sha") <= 3 else 2) if leader else 0
                for i in team:
                    if i in pool:
                        try:
                            costs[i] = rc.ttd(pool[i], ps[3], ps[:3], ohp, osh)[0] * (rc.score(pool[i], [(ps[3], 1.0)], 0.55 if leader else 1.0)[1] ** 0.5)
                        except Exception:
                            pass
            bud = ((box.get("party") or {}).get("info") or {}).get("buddy") if box["o"]["buddy"] else None
            order = [i for i in pick_order(team, alive, box.get("active"), bud, costs.get) if i in pool]
            box["ex"].pick([int(pool[i]["cp"]) for i in order] if (order or (team and pool)) else [0])   # [] = no reserve is alive; [0] = not known: any button
            log("pick     next: %s" % (", ".join("%s CP %d%s" % (pool[i]["name"], pool[i]["cp"], " (%.0f s)" % costs[i] if i in costs else "")
                                                 for i in order) or "no living reserve known -- any button"))
        except Exception as e:
            log("pick: %s" % e)
            try:
                box["ex"].pick([0])
            except Exception:
                pass

    def on_msg(m, d):
        if m.get("type") != "send":
            log("JS %s" % json.dumps(m)[:400])
            return
        p = m["payload"]
        k = p.get("k")
        if k == "phase":
            v = p.get("v")
            box["phase"] = v
            if v in ("party", "fight", "resolve", "encounter") and v not in cyc:
                cyc[v] = time.time()
            if v not in ("other", "fight", "minigame", "shield"):
                log("phase    %s" % v)
            phase_tell(v)
            return
        if k == "roster":
            if p.get("err"):
                box["roster_err"] = str(p.get("err"))[:160]
                log("roster   not read: %s" % box["roster_err"])
            else:
                rc.set_roster(p.get("rows") or [], p.get("n") or 0)
                box.pop("roster_err", None)
                try:
                    nf = len(rc.fighters())
                except Exception as e:
                    nf = -1
                    box["roster_err"] = "%s: %s" % (type(e).__name__, str(e)[:120])
                log("roster   %s Pokemon in the bag, read live: %d can fight (CP %d+, usable)" % (p.get("n"), nf, rc.MIN_CP))
            roster_ev.set()
            return
        if k == "arback":                          # the ONE action that is not an in-game call: Android's BACK off an AR screen
            threading.Thread(target=lambda: ch.adb("input keyevent 4") if on_screen() else None, daemon=True).start()
            log("ar       Android BACK sent (AR screen)")
            return
        if k == "radar_yes":                       # answered in-game by the JS (ButtonPressed); never a screen tap
            return
        if k == "cht":
            try:
                with open(CHT, "w", encoding="utf-8") as hf:
                    hf.write(str(int(p.get("v"))))
            except (OSError, TypeError, ValueError):
                pass
            return
        if k == "faroute":
            try:
                with open(FAROUTE, "w", encoding="utf-8") as rf:
                    rf.write(str(p.get("r")))
            except OSError:
                pass
            log("fast     route %s lands -- remembered" % p.get("r"))
            return
        if k == "halt":                            # no fast attack lands: never fight on without attacks (Benny 12-03)
            box["halt"] = "no fast attack landed in the battle -- the battle on screen is yours; ask Claude"
            log("HALT     no in-game fast attack landed")
            return
        if k == "party" and "NOT submitting" in str(p.get("m")):
            box["party_fail"] = str(p.get("m")).split(" -- ")[0][:90]
        if k == "faint" and box.get("active"):
            box.setdefault("alive", {})[box["active"]] = False
        if k == "faint":
            log("faint    our Pokemon fainted (%s HP max) -- next pick" % p.get("max"))
            threading.Thread(target=pick_next, daemon=True).start()
            return
        if k == "energy":
            cyc["hits"] = cyc.get("hits", 0) + 1
            return
        if k == "ally":
            pool = box.get("pool") or {}
            if p.get("id") and p.get("id") in pool:
                box["active"] = p.get("id")
            elif p.get("dex"):
                same = [i for i in (box.get("team") or []) if (pool.get(i) or {}).get("dex") == p.get("dex") and (box.get("alive") or {}).get(i, True)]
                if same:
                    box["active"] = same[0]
                    p["id"] = same[0]
            nm = (pool.get(p.get("id")) or {}).get("name", "?")
            fm = pool.get(p.get("id"))
            if fm and box.get("ex"):
                mv = [{"cost": -c[1], "power": c[0], "type": c[3], "name": c[4].replace("_FAST", "").replace("_", " ").title()} for c in fm["ch"]]
                threading.Thread(target=lambda: box["ex"].moves(mv), daemon=True).start()
            log("ally     on the field: %s %s/%s HP" % (nm, p.get("hp"), p.get("max")))
            threading.Thread(target=send_calc, daemon=True).start()
            return
        if k == "teamset":
            box["team"], box["alive"], box["swap_at"], box["active"], box["opp"] = list(p.get("ids") or []), {}, 0.0, None, None
            return
        if k == "opp":
            threading.Thread(target=maybe_swap, args=(p,), daemon=True).start()
            return
        if k == "partyinfo":
            threading.Thread(target=on_party, args=(p["info"],), daemon=True).start()
            return
        extra = {kk: v for kk, v in p.items() if kk not in ("k", "t", "m")}
        log("%-8s %s%s" % (k, p.get("m"), (" " + json.dumps(extra)) if extra else ""))

    sc.on("message", on_msg)
    try:
        sc.load()
        res = sc.exports_sync.install()
    except Exception:
        if not look_only and went_away(gone, pid, t_attach):
            crash_note()
            log("the game went away %.0f s after the attach -- noted (two of these in 10 minutes = no more attaching)" % (time.time() - t_attach))
        raise
    log("attached pid %s: %s" % (pid, json.dumps(res)[:600]))
    ex = sc.exports_sync
    box["ex"] = ex

    def get_roster(timeout):
        """Ask the game thread for the live bag (a slice per frame) and wait for it."""
        roster_ev.clear()
        box.pop("roster_err", None)
        ex.roster()
        return roster_ev.wait(timeout) and rc.have_roster() and not box.get("roster_err")

    def preflight():
        """READ-ONLY: what the runner would work with. Nothing is tapped, set, submitted or thrown; the joystick gets nothing."""
        bad = [0]

        def ok(s):
            log("PASS  " + s)

        def no(s):
            bad[0] += 1
            log("FAIL  " + s)

        ok("where this runs: %s" % ("the phone itself (Termux: a root shell, the game's own gadget)" if op.ON_PHONE else "the PC (adb)"))
        ok("game data: %d combat moves, %d species, %d Rocket lineups" % (len(rc.G["cm"]), len(rc.G["ps_dex"]), len(rc.G["lineups"])))
        if not res.get("ok"):
            no("this game version is missing: %s" % ", ".join(str(x) for x in (res.get("missing") or []))[:300])
            log("PREFLIGHT FAIL (%d)" % bad[0])
            return EXIT_FAIL
        ok("attached to pid %s: every class, field and method the runner uses is there" % pid)
        time.sleep(4)                              # a few frames: the state chain, the stops, the buddy
        s = ex.state()
        if s["chain"]:
            ok("game state: %s | on top: %s" % (s["chain"][-70:], s["top"]))
        else:
            no("the game thread did not answer in 4 s (is the game on screen?)")
        st = ex.stops()
        if st["at"]:
            rows = [r for r in st["rows"] if (r["ch"] or 0) > 0]
            kinds = {}
            for r in rows:
                nm = rc.lineup_name(r["ch"]) or "character %s" % r["ch"]
                kinds[nm] = kinds.get(nm, 0) + 1
            ok("map: %d Rocket stops known%s" % (len(rows), (": " + ", ".join("%s x%d" % kv for kv in sorted(kinds.items()))) if kinds else ""))
        else:
            log("NOTE  map: not read yet (the game is not on its plain map right now)")
        it = ex.radar()
        if (it.get("frag") if it.get("frag") is not None else -1) >= 0:
            ok("bag: Mysterious Components %s/6, Rocket Radar %s, Super Rocket Radar %s (never used)" % (it.get("frag"), it.get("radar"), it.get("sradar")))
        else:
            log("NOTE  bag items: not read yet (only read on the plain map)")
        bud = None
        if get_roster(25):
            bud = ex.state().get("buddy")
            fl = rc.fighters()
            ok("your Pokemon: %d in the bag, read live; %d can fight (CP %d+, not in a gym)" % (rc.ROSTER["n"], len(fl), rc.MIN_CP))
            log("NOTE  buddy: %s" % ("id %s -- it fights last when BUDDY LAST is on" % bud if bud else "none set: the three best fight"))
            rows = [r for r in st["rows"] if (r["ch"] or 0) > 0]
            chs = sorted({r["ch"] for r in rows})[:3] or [18, 41]
            for c0 in chs:
                try:
                    lname, slots, top = rc.team_for(c0, None, 40, exclude={bud} if bud else ())
                    ok("team vs %s: %s%s" % (lname, ", ".join("%s CP %d (%s)" % (r["name"], r["cp"], r["fast"].replace("_", " ").title()) for r in top[:2]),
                                               " + the buddy" if bud else ""))
                except Exception as e:
                    no("team vs character %s: %s: %s" % (c0, type(e).__name__, e))
        else:
            no("your Pokemon could not be read from the game: %s" % (box.get("roster_err") or "no answer in 25 s"))
        if joystick_ok():
            q = ch.fix()
            ok("joystick: spoofing at %.5f,%.5f (jumps can be sent)" % (q[0], q[1]))
        else:
            log("NOTE  joystick: not spoofing -- the runner would only take Rocket stops already in reach")
        log("NOTE  options now: " + opts_words(read_opts(a)))
        log("PREFLIGHT PASS" if not bad[0] else "PREFLIGHT FAIL (%d)" % bad[0])
        return 0 if not bad[0] else EXIT_FAIL

    code = 0
    try:
        if a.preflight:
            return preflight()
        if not res.get("ok"):
            return out_stop("this game version is missing what the runner needs (%s) -- ask Claude" % (
                ", ".join(str(x) for x in (res.get("missing") or [])[:4])[:160]))
        try:
            with open(FAROUTE, encoding="utf-8") as rf:
                log("fast     starting with route %s (it landed last time)" % ex.faroute(rf.read().strip()))
        except OSError:
            pass
        try:
            with open(CHT, encoding="utf-8") as hf:
                log("calc     a charged move costs %.1f s (measured before)" % (ex.cht(int(hf.read().strip())) / 1000.0))
        except (OSError, ValueError):
            pass
        if a.diag:                                     # read-only: the battle's gesture listeners, then out
            ex.diag()
            t_d = time.time()
            while time.time() - t_d < 25 and not ex.diag_done():
                time.sleep(0.5)
            log("diag done: %s" % ex.diag_done())
            return 0
        ex.opts({"buddy": bool(o["buddy"])})
        ex.fastmg(bool(o["quick"]))
        time.sleep(3)                                  # a few frames: the state chain, the stops, the buddy
        st = ex.stops()
        log("rocket stops on the map: %d" % len(st["rows"]))
        log("radar    %s" % json.dumps(ex.radar()))
        if a.dry:
            for r in sorted(st["rows"], key=lambda r: r["ch"] or 0)[:40]:
                log("  %s %.6f,%.6f type=%s ch=%s (%s) inrange=%s fig=%s" % (r["fid"][:12], r["lat"], r["lng"], r["type"], r["ch"],
                                                                        rc.lineup_name(r["ch"]), r["inrange"], r["fig"]))
            return 0
        roster_ev.clear()
        box.pop("roster_err", None)
        ex.roster()
        got = first_roster(roster_ev, on_screen, lambda: "CombatVNextBattleState" in (ex.state().get("chain") or ""),
                           lambda: gone["v"] or stop_wanted(a), lambda w: tell("%s | %s" % (w, gtxt)))
        if got == "leave":
            log("COMMAND stop (before the first battle)")
            return 0
        if got == "off":
            log("Pokemon GO off screen for 60 s -- letting go of the game (it attaches again when the game is back)")
            return 0
        if got == "none" or box.get("roster_err") or not rc.have_roster():
            return out_stop("your Pokemon could not be read from the game (%s) -- ask Claude" % (box.get("roster_err") or "no answer in 25 s"))
        roster_at = time.time()
        here = where()
        log("you are at %s" % (here,))
        orb.start()
        ex.auto(True, a.hold)
        done, n, last_end, dist, lost_row, off_since, jnote = {}, 0, 0.0, 0.0, 0, None, None

        def wait_map(fresh=True):
            """Until the game shows its plain map (fresh: and has read the stops since then). False: stop / the game gone /
            he left the game (the loop's top deals with each)."""
            told_w, t_map, t_look = False, None, time.time()
            while not gone["v"] and not stop_wanted(a):
                s0 = ex.state()
                if s0["chain"].endswith("MapExploreState") and s0["top"] in OKTOP:
                    t_map = t_map or time.time()
                    if not fresh or (time.time() - t_map > 0.6 and ex.stops()["at"] / 1000.0 > t_map):
                        return True
                else:
                    t_map = None
                    if not told_w:
                        log("waiting for the map: %s | %s" % (s0["chain"][-70:], s0["top"]))
                        told_w = True
                    tell("waiting: you are on another screen (it goes on when the map is back) | " + box["gtxt"])
                    if time.time() - t_look > 6:
                        t_look = time.time()
                        if not on_screen():
                            return False
                time.sleep(0.5)
            return False

        while True:
            if gone["v"]:
                log("the game went away (detached) -- nothing more to do here")
                break
            if stop_wanted(a):
                log("COMMAND stop (%s)" % ("the stop file" if os.path.exists(STOPFILE) else "the switch went off"))
                tell("stopping: letting go of the game")
                break
            if box.get("halt"):
                code = out_stop(box["halt"])
                break
            if box.get("party_fail"):
                code = out_stop("the team could not be set (%s) -- the party screen is yours; ask Claude" % box["party_fail"])
                break
            if lost_row >= 2:
                code = out_stop("lost 2 battles in a row (the last one against %s) -- ask Claude" % (box.get("cur") or "Team GO Rocket"))
                break
            if a.max and n >= a.max:
                log("--max: %d battles started -- done" % n)
                break
            o2 = read_opts(a)
            if o2 != o:
                log("options  " + opts_words(o2))
                if o2["buddy"] != o["buddy"]:
                    ex.opts({"buddy": bool(o2["buddy"])})
                if o2["quick"] != o["quick"]:
                    ex.fastmg(bool(o2["quick"]))
                o = o2
                box["o"] = o
            reached, gtxt = goal(run, o)
            box["gtxt"] = gtxt
            if reached:
                code = out_done(gtxt)
                break
            if a.switch and _read(GYMFLAG) == "1":
                tell("waiting: Gym Battle is on -- switch it off first")
                log("COMMAND stop (Gym Battle is on: two battle helpers never run in one game)")
                break
            if not on_screen():                      # he is in another app: no jumps, no game calls, no walking
                orb.center = None
                off_since = off_since or time.time()
                if time.time() - off_since > 60:
                    log("Pokemon GO off screen for 60 s -- letting go of the game (it attaches again when the game is back)")
                    break
                tell("Pokemon GO is not on screen -- waiting | " + gtxt)
                time.sleep(3)
                continue
            off_since = None
            if time.time() - roster_at > 900:        # the bag again every 15 minutes, between battles; nobody waits for it
                roster_at = time.time()
                ex.roster()
            # a party / battle already open (a grunt tapped by hand or a run stopped mid-way): finish it first
            s = ex.state()
            if any(x in s["chain"] for x in ("IncidentInvasionState", "InvasionCombatState", "IncidentCombatResolveState")):
                log("a Rocket battle is already open -- finishing it")
                tgt = None
                box["cur"] = None
                tell("finishing the Rocket battle that is open | " + gtxt)
            else:
                if not wait_map():
                    continue
                cyc.clear()                          # the plain map: no battle is open, so no phase of one is on file
                allrows = [r for r in ex.stops()["rows"] if (r["ch"] or 0) > 0 and (r["ch"] or 0) != GIOVANNI]
                for fid in [f0 for f0 in done if f0 not in {r["fid"] for r in allrows}]:
                    del done[fid]                    # its grunt is gone: a new one at that stop starts fresh
                can_jump = o["range"] > 0 and joystick_ok()
                if o["range"] > 0 and not can_jump and jnote != "off":
                    jnote = "off"
                    log("the GPS joystick is not spoofing -- no jumps until it is (only Rocket stops in reach)")
                elif can_jump and jnote == "off":
                    jnote = None
                    log("the GPS joystick is spoofing again -- jumps are back")
                here = where() or here
                rows = [r for r in allrows if done.get(r["fid"], 0) < 2]
                if can_jump and here is not None:
                    rows = [r for r in rows if meters(here, (r["lat"], r["lng"])) <= o["range"]]
                    reach = "within " + dist_words(o["range"])
                else:
                    rows = [r for r in rows if r["inrange"]]
                    orb.center = None                # it moves him nowhere
                    reach = "in reach (%s)" % ("jumps are off" if o["range"] <= 0 else "the GPS joystick is not spoofing")
                rows.sort(key=lambda r: (done.get(r["fid"], 0), meters(here, (r["lat"], r["lng"])) if here else 0))
                note = ""
                if o["target"] == "grunts":
                    rows = [r for r in rows if r["ch"] not in LEADER_CH]
                elif o["target"] == "leaders":       # Benny 12-03: leaders only, "no extra battles in between"
                    it = ex.radar()
                    lrows = [r for r in rows if r["ch"] in LEADER_CH]
                    if lrows:
                        rows = lrows
                    elif it.get("frag") is None or it.get("frag") < 0:
                        tell("reading the bag (Rocket Radar parts) | " + gtxt)
                        time.sleep(3)
                        continue
                    elif (it.get("radar") or 0) > 0:
                        tell("a Rocket Radar is ready but no leader is %s -- waiting | %s" % (reach, gtxt))
                        time.sleep(10)
                        continue
                    else:
                        exp_t = lambda r: LT.get(rc.lineup_name(r["ch"]), 60.0) + (meters(here, (r["lat"], r["lng"])) / 40.0 if here else 0.0)
                        rows = sorted((r for r in rows if r["ch"] not in LEADER_CH), key=lambda r: (done.get(r["fid"], 0), exp_t(r)))
                        note = " (Mysterious Component %s of 6 for the next Rocket Radar)" % min(6, (it.get("frag") or 0) + 1)
                if not rows:
                    tell("no Team GO Rocket %s -- waiting | %s" % (reach, gtxt))
                    time.sleep(5)
                    continue
                tgt = rows[0]
                dist = meters(here, (tgt["lat"], tgt["lng"])) if here else 0
                who = rc.lineup_name(tgt["ch"]) or "a grunt"
                box["cur"] = who
                cyc.clear()
                cyc["next"], cyc["taps0"] = time.time(), ex.fa()["n"]
                log("NEXT %s at %.6f,%.6f (%.0f m away, character %s: %s)%s%s" % (tgt["fid"][:12], tgt["lat"], tgt["lng"], dist, tgt["ch"], who, note,
                                                                               " -- again (lost last time)" if done.get(tgt["fid"]) else ""))
                if can_jump:
                    orb.center = None
                    if dist > 3:
                        tell("jumping %s to %s%s | %s" % (dist_words(dist), who, note, gtxt))
                        log("teleport: %s" % teleport(tgt["lat"] + 0.00004, tgt["lng"]))
                    here = (tgt["lat"], tgt["lng"])
                    orb.key, orb.center = None, here                  # circle this grunt from now until the next jump
                else:
                    tell("opening %s%s | %s" % (who, note, gtxt))
                done[tgt["fid"]] = done.get(tgt["fid"], 0) + 1
                n += 1
                t0, ok, r2 = time.time(), False, []
                while time.time() - t0 < 25 and not gone["v"]:
                    time.sleep(0.4)
                    r2 = [r for r in ex.stops()["rows"] if r["fid"] == tgt["fid"]]
                    if r2 and r2[0]["inrange"] and r2[0]["fig"]:
                        ok = True
                        break
                if not ok:
                    log("not in range / no grunt figure after 25 s -- skipping (%s)" % (r2[0] if r2 else "gone"))
                    continue
                time.sleep(1.2)                   # the avatar is still landing: a tap now gets 'Walk closer' (12-02 23:48)
                if not wait_map(fresh=False):     # he is on another screen (12-03 00:42 power-up): the grunt waits for the map
                    continue
                ex.open(tgt["fid"])
            t1, started = time.time(), tgt is None
            throws0 = ex.state()["stat"].get("throws", 0)
            retap_at, taps, told_stop = time.time() + 1.5, 1, False
            while time.time() - t1 < 420 and not gone["v"]:
                time.sleep(0.5)
                if box.get("halt") or box.get("party_fail"):
                    break
                if stop_wanted(a):
                    if not started:               # nothing is open yet: stop here
                        break
                    if not told_stop:             # a battle in progress is finished first (never left without attacks)
                        told_stop = True
                        box["stopping"] = True
                        log("stop asked -- the battle in progress is finished first")
                        tell("stopping after this battle | " + gtxt)
                s = ex.state()
                c = s["chain"]
                if any(x in c for x in ("Incident", "InvasionCombat", "CombatVNext", "Encounter")):
                    if not started and tgt is not None:
                        acc = time.time() - t1
                        cyc["acc"] = time.time()
                        log("accepted %.1f s after the first tap (%d taps; jump %.0f m; %.0f s since the last battle ended)" % (
                            acc, taps, dist, time.time() - last_end if last_end else -1))
                        try:
                            with open(COOLDOWN, "a", encoding="utf-8") as cf:
                                cf.write(json.dumps({"t": time.strftime("%m-%d %H:%M:%S"), "jump_m": round(dist), "taps": taps, "accepted_s": round(acc, 1),
                                                     "since_end_s": round(time.time() - last_end, 1) if last_end else None}) + "\n")
                        except OSError:
                            pass
                    started = True
                if (started and tgt is not None and c.endswith("MapExploreState") and s["top"] in OKTOP
                        and not any(k in cyc for k in ("party", "fight", "encounter")) and time.time() - cyc.get("acc", time.time()) < 5 and taps < 8):
                    started = False                 # 12:10:38 'Walk closer': the tap bounced off -- the SAME stop again, no new jump
                    time.sleep(1.5)
                    ex.open(tgt["fid"])
                    taps += 1
                    retap_at = time.time() + 1.5
                    log("re-tap #%d of the same stop after 'Walk closer' (no new jump)" % taps)
                    continue
                if started and c.endswith("MapExploreState") and s["top"] in OKTOP:
                    last_end = time.time()
                    won = s["stat"].get("throws", 0) > throws0 or "encounter" in cyc
                    fought = "fight" in cyc
                    lname = ((box.get("party") or {}).get("lineup") if "party" in cyc else None) or box.get("cur") or "Team GO Rocket"
                    box["cur"] = lname
                    log("back on the map: %s" % json.dumps(s["stat"]))
                    cycle_done(won)
                    if won:
                        run["won"] += 1
                        run["leaders" if lname in LEADER_NAMES else "grunts"] += 1
                        lost_row = 0
                    elif fought:
                        run["lost"] += 1
                        lost_row += 1
                    if won or fought:
                        run["log"] = (run.get("log") or [])[-59:] + [{"t": time.strftime("%H:%M:%S"), "lineup": lname, "won": bool(won)}]
                        run_save(run)
                    reached, gtxt = goal(run, o)
                    box["gtxt"] = gtxt
                    log("RESULT   %s against %s -- %s%s" % ("WON" if won else ("LOST" if fought else "no battle"), lname, gtxt,
                                                         ", %d lost" % run["lost"] if run["lost"] else ""))
                    break
                if not started and tgt is not None and c.endswith("MapExploreState") and s["top"] in OKTOP and time.time() >= retap_at:
                    if time.time() - t1 > 150:
                        log("refused for 150 s -- next grunt")
                        break
                    ex.open(tgt["fid"])          # the server said no (cooldown): the SAME grunt again, no new jump
                    taps += 1
                    retap_at = time.time() + 1.5
                    log("re-tap #%d, %.0f s after the first (top %s)" % (taps, time.time() - t1, s["top"]))
                    if taps == 6:
                        tell("the game is not letting the grunt be opened yet (cooldown after the jump) -- trying | " + gtxt)
                if a.hold and "PokemonPartyState" in c and time.time() - t1 > 25:
                    log("--hold: party screen reported -- stopping here")
                    raise KeyboardInterrupt
            if tgt is not None:
                still = [r for r in ex.stops()["rows"] if r["fid"] == tgt["fid"]]
                if not still:
                    done[tgt["fid"]] = 9      # beaten (the incident is gone for us)
    except KeyboardInterrupt:
        pass
    finally:
        orb.stop = True
        try:
            ex.auto(False, False)
            log("stats %s" % json.dumps(ex.state()["stat"]))
            sc.unload()
            sess.detach()
            log("detached")
        except Exception as e:
            log("detach: %s" % e)
        if not look_only and went_away(gone, pid, t_attach):
            crash_note()
            log("the game went away %.0f s after the attach -- noted (two of these in 10 minutes = no more attaching)" % (time.time() - t_attach))
    return code


if __name__ == "__main__":
    rcode = EXIT_FAIL
    try:
        rcode = main() or 0
    except SystemExit as e:                       # argparse (--help, a wrong option)
        rcode = e.code if isinstance(e.code, int) else EXIT_FAIL
    except Exception as e:
        import traceback
        traceback.print_exc()
        log("FAIL: the runner's own code failed (%s: %s)" % (type(e).__name__, str(e)[:160]))
    sys.stdout.flush()
    os._exit(rcode)                               # frida's own threads must not keep a dead runner alive
