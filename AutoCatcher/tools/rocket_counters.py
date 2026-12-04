"""Rocket counters: which of your Pokemon fight a Team GO Rocket grunt or leader, for the Rocket Battle runner
(rocket_run.py; the AutoCatcher app's Rocket Battle switch). Benny 2026-12-02/03:
  "most effective and highest cp for first 2", "best fast moves, that takes priority over charged moves", the buddy last;
  "you really picked a Slaking?" (no Slaking / Regigigas, ever); "the grand calculus ... for the fastest defeat".

Rocket battles run on PvP (combat) moves: power per TURN, not the raid numbers. A fighter's worth = real damage per second
(fast move damage x STAB x type per hit, hits take turns x 0.5 s; a charged move every cost / energy-per-hit hits, plus the
seconds its minigame and animation cost) times its attack, weighed by how long it stands against what the lineup throws
at it. Lineups per grunt type and leader: rocket_lineups.json (Leek Duck; refresh it when the Rocket rotation changes).

WHERE THE NUMBERS COME FROM
  the game master    pogo_extract/gamemaster_pokeminers.json (the PC: <repo>/pogo_extract, the phone: ~/pogo/pogo_extract --
                     on_phone.data_dir). Parsed once (20 MB) and kept as a small extract in rocket_state/gm_cache.json;
                     a game master file that changed is parsed again.
  your Pokemon       the LIVE bag, read by the runner in the game (set_roster): never a database copy, so a Pokemon caught
                     or powered up a minute ago is in, and one that sits in a gym or was traded away is out.
The same file runs on the PC and on the phone.   Offline check: python rocket_counters.py --selftest
"""
import json
import math
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import on_phone as op  # noqa: E402  (where the data folders are: the PC keeps pogo_extract beside AutoCatcher, the phone inside ~/pogo)

GM_DIR = op.data_dir(HERE, "pogo_extract")
GM_PATH = os.path.join(GM_DIR, "gamemaster_pokeminers.json")
FORM_PATH = os.path.join(GM_DIR, "form_enum.json")
LINEUPS_PATH = os.path.join(HERE, "rocket_lineups.json")
STATE = os.path.join(HERE, "rocket_state")
CACHE = os.path.join(STATE, "gm_cache.json")
CACHE_V = 2

TYPES18 = ["NORMAL", "FIGHTING", "FLYING", "POISON", "GROUND", "ROCK", "BUG", "GHOST", "STEEL", "FIRE", "WATER", "GRASS",
           "ELECTRIC", "PSYCHIC", "ICE", "DRAGON", "DARK", "FAIRY"]
TIDX = {t: i for i, t in enumerate(TYPES18)}
HOLO_TYPE = {i + 1: t for i, t in enumerate(TYPES18)}      # HoloPokemonType enum: 1 NORMAL ... 18 FAIRY (0 = none)
G = {"ok": False}

BAN = {"slaking", "slakoth", "vigoroth", "regigigas"}          # Yawn / Slow Start: never in a Rocket team
MIN_CP = 2500
LEADERS = {41: "Cliff", 42: "Arlo", 43: "Sierra", 44: "Giovanni"}
GRUNT_TYPE = {6: "Bug", 8: "Dark", 10: "Dark", 12: "Dragon", 14: "Fairy", 16: "Fighting", 18: "Fire", 20: "Flying", 22: "Grass",
              24: "Ground", 26: "Ice", 28: "Steel", 30: "Normal", 32: "Poison", 34: "Psychic", 36: "Rock", 38: "Water"}
REGION = {"alolan": "alola", "galarian": "galarian", "hisuian": "hisuian", "paldean": "paldea"}

ANIM_S = 7.0          # real seconds one charged attack costs (minigame + animation), measured 12-03
TURN_S = 0.5          # one PvP turn
SHIELD_F = 0.55       # leaders block their first 2 charged attacks: about half the charged damage never lands
PVP_BONUS = 1.3       # combat fast / charged attack bonus multiplier (game master combatSettings)


def _norm(s):
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def _parse_gm(gm):
    """The parts of the game master a Rocket battle needs (plain JSON types, so it can be cached as a file)."""
    out = {"cm": {}, "ps_form": {}, "ps_base": {}, "ps_dex": {}, "chart": {}, "stab": 1.2, "sh_atk": 1.2, "sh_def": 0.8333}
    for t in gm:
        tid, d = t.get("templateId", ""), t.get("data") or {}
        m = re.match(r"COMBAT_V(\d+)_MOVE_", tid)
        if m and "combatMove" in d:
            cm = d["combatMove"]
            out["cm"][str(int(m.group(1)))] = [float(cm.get("power") or 0), int(cm.get("energyDelta") or 0),
                                               int(cm.get("durationTurns") or 0) + 1,
                                               str(cm.get("type", "")).replace("POKEMON_TYPE_", ""), str(cm.get("uniqueId", tid))]
            continue
        m = re.match(r"V(\d+)_POKEMON_", tid)
        if m and "pokemonSettings" in d:
            ps = d["pokemonSettings"]
            st = ps.get("stats") or {}
            if not st.get("baseAttack"):
                continue
            v = [st["baseAttack"], st.get("baseDefense") or 1, st.get("baseStamina") or 1,
                 [x.replace("POKEMON_TYPE_", "") for x in (ps.get("type"), ps.get("type2")) if x],
                 str(ps.get("pokemonId", "?")).replace("_", " ").title()]
            dex = str(int(m.group(1)))
            if ps.get("form"):
                out["ps_form"][_norm(ps["form"])] = v
                out["ps_dex"].setdefault(dex, v)
            else:
                out["ps_base"][_norm(ps.get("pokemonId"))] = v
                out["ps_dex"][dex] = v
            continue
        if tid.startswith("POKEMON_TYPE_") and "typeEffective" in d:
            te = d["typeEffective"]
            out["chart"][str(te.get("attackType", "")).replace("POKEMON_TYPE_", "")] = list(te.get("attackScalar") or [])
        elif tid == "BATTLE_SETTINGS":
            b = d.get("battleSettings") or {}
            out["stab"] = float(b.get("sameTypeAttackBonusMultiplier", 1.2))
            out["sh_atk"] = float(b.get("shadowPokemonAttackBonusMultiplier", 1.2))
            out["sh_def"] = float(b.get("shadowPokemonDefenseBonusMultiplier", 0.8333))
    return out


def _extract():
    """The game master extract: from the cache when the game master file is the one it was made from, else parsed anew."""
    st = os.stat(GM_PATH)
    key = [CACHE_V, st.st_size, int(st.st_mtime)]
    try:
        with open(CACHE, encoding="utf-8") as f:
            c = json.load(f)
        if c.get("key") == key:
            return c["x"]
    except (OSError, ValueError, KeyError):
        pass
    with open(GM_PATH, encoding="utf-8") as f:
        x = _parse_gm(json.load(f))
    try:                                                   # a cache that cannot be written only costs the next start 2 s
        os.makedirs(STATE, exist_ok=True)
        tmp = CACHE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"key": key, "x": x}, f)
        os.replace(tmp, CACHE)
    except OSError:
        pass
    return x


def load(extract=None, forms=None, lineups=None):
    """Fill G (once). The three arguments are for the offline check only."""
    if G["ok"]:
        return G
    x = extract if extract is not None else _extract()
    sp = lambda v: (v[0], v[1], v[2], tuple(v[3]), v[4])
    G["cm"] = {int(k): tuple(v) for k, v in x["cm"].items()}
    G["ps_form"] = {k: sp(v) for k, v in x["ps_form"].items()}
    G["ps_base"] = {k: sp(v) for k, v in x["ps_base"].items()}
    G["ps_dex"] = {int(k): sp(v) for k, v in x["ps_dex"].items()}
    G["chart"], G["stab"], G["sh_atk"], G["sh_def"] = x["chart"], x["stab"], x["sh_atk"], x["sh_def"]
    if forms is None:
        with open(FORM_PATH, encoding="utf-8") as f:
            forms = json.load(f)
    G["forms"] = forms
    if lineups is None:
        with open(LINEUPS_PATH, encoding="utf-8") as f:
            lineups = json.load(f)["lineups"]
    G["lineups"] = lineups
    G["ok"] = bool(G["cm"] and len(G["chart"]) >= 18)
    if not G["ok"]:
        raise RuntimeError("the game master has no combat moves or no type chart (%s)" % GM_PATH)
    return G


load_v3 = load      # (the scratch runner's name for it)


def eff(mtype, dtypes):
    row = G["chart"].get(mtype)
    e = 1.0
    if row:
        for t in dtypes:
            if t in TIDX:
                e *= row[TIDX[t]]
    return e


def species(dex, form):
    """(base atk, def, sta, types, name) for a dex number + form enum value (form_enum.json), as gym mode does."""
    fn = str(G["forms"].get(str(form), ""))
    ps = G["ps_form"].get(_norm(fn)) if fn not in ("", "Unset", "0") else None
    return ps or G["ps_dex"].get(int(dex))


def lineup_name(ch):
    """The lineup's name for an InvasionCharacter value: 4 / 5 plain grunts, 6..39 typed (even = female), 41 Cliff, 42 Arlo,
    43 Sierra, 44 Giovanni, 45 / 46 decoy, 47 / 48 ghost, 49 / 50 electric. None = a character this file does not know."""
    ch = int(ch or 0)
    if ch in LEADERS:
        return LEADERS[ch]
    if ch == 4:
        return "Male Grunt"
    if ch == 5:
        return "Female Grunt"
    if ch in (45, 46):
        return "Decoy Female Grunt"
    if ch in (47, 48):
        t, female = "Ghost", ch == 47
    elif ch in (49, 50):
        t, female = "Electric", ch == 49
    else:
        t, female = GRUNT_TYPE.get(ch if ch % 2 == 0 else ch - 1), ch % 2 == 0
    if not t:
        return None
    for g in (("Female", "Male") if female else ("Male", "Female")):
        n = "%s-type %s Grunt" % (t, g)
        if n in G["lineups"]:
            return n
    return None


def name_types(nm):
    w = nm.split(" ", 1)
    v = None
    if len(w) == 2 and w[0].lower() in REGION:
        v = G["ps_form"].get(_norm(w[1] + REGION[w[0].lower()]))
    if not v:
        v = G["ps_base"].get(_norm(nm)) or G["ps_form"].get(_norm(nm + "normal"))
    if not v:
        k = _norm(nm)
        v = next((G["ps_form"][x] for x in sorted(G["ps_form"]) if x.startswith(k)), None)
    return v[3] if v else None


# ---- your Pokemon: the live bag ---------------------------------------------------------------------------------------
ROSTER = {"rows": None, "n": 0}


def set_roster(rows, n=0):
    """rows = the runner's in-game scan of the live bag, one per Pokemon worth a look:
    [id, dex, form, cp, iv atk, iv def, iv sta, cp multiplier, additional cp multiplier, alignment (1 = shadow), fast move,
     charged move 1, charged move 2, usable (1 = not in a gym / at a Power Spot, no egg, no fused part), hp, max hp].
    n = how many Pokemon the bag holds in all."""
    ROSTER["rows"], ROSTER["n"] = list(rows), int(n or len(rows))


def have_roster():
    return ROSTER["rows"] is not None


def fighters(exclude=(), include=()):
    """Everything that can fight a Rocket battle: usable, CP MIN_CP or more (ids in `include` whatever their CP: the buddy),
    a fast move the game master knows, not banned. Raises when the runner has not read the bag yet."""
    load()
    if ROSTER["rows"] is None:
        raise RuntimeError("the live bag has not been read yet")
    out = []
    for (i, dex, form, cp, iva, ivd, ivs, cpm, acpm, align, m1, m2, m3, usable, hp, mx) in ROSTER["rows"]:
        i = str(i)
        if not usable or i in exclude or (int(cp or 0) < MIN_CP and i not in include):
            continue
        ps = species(dex or 0, form or 0)
        fast = G["cm"].get(int(m1 or 0))
        if not ps or not fast or fast[0] <= 0 or _norm(ps[4]) in BAN:
            continue
        m = float(cpm or 0) + float(acpm or 0)
        if m <= 0:
            continue
        sh = int(align or 0) == 1
        chs = [G["cm"].get(int(x)) for x in (m2, m3) if x]
        out.append({"id": i, "name": ps[4], "cp": int(cp or 0), "types": ps[3], "fast": fast, "ch": [x for x in chs if x and x[1] < 0],
                    "dex": int(dex or 0),
                    "atk": (ps[0] + int(iva or 0)) * m * (G["sh_atk"] if sh else 1.0),
                    "def": (ps[1] + int(ivd or 0)) * m * (G["sh_def"] if sh else 1.0),
                    "hp": math.floor((ps[2] + int(ivs or 0)) * m), "shadow": sh})
    return out


def score(a, ws, shield_f=1.0):
    """ws: [(enemy types, weight)] -> (fast-move effectiveness, damage-taken multiplier, score).
    Benny 12-03 ("the grand calculus ... for the fastest defeat"): real-time damage per second --
      fast move: damage x STAB x type per hit, hits take turns x 0.5 s, each hit gives energy;
      charged move: fired every (cost / energy per hit) hits, its damage x STAB x type, plus ~7 s of minigame + animation;
      the best of fast-only or fast + each charged move; times the attack stat.
    score = DPS^1.5 x sqrt(survival) -- the fastest defeat that is still standing at the end."""
    W = sum(w for _, w in ws) or 1.0
    f = a["fast"]
    off = sum(eff(f[3], t) * w for t, w in ws) / W
    dfn = sum(max([eff(et, a["types"]) for et in t] or [1.0]) * w for t, w in ws) / W
    fd = f[0] * (G["stab"] if f[3] in a["types"] else 1.0) * off
    ft = f[2] * TURN_S
    best = fd / ft
    for c in a["ch"]:
        cost = -c[1]
        if cost <= 0 or f[1] <= 0:
            continue
        n = cost / float(f[1])
        ce = sum(eff(c[3], t) * w for t, w in ws) / W
        cd = c[0] * (G["stab"] if c[3] in a["types"] else 1.0) * ce * shield_f
        best = max(best, (n * fd + cd) / (n * ft + ANIM_S))
    dps = best * a["atk"]
    surv = a["def"] * a["hp"] / max(dfn, 0.2)
    return off, dfn, (dps ** 1.5) * (surv ** 0.5)


def team_for(ch, etype=None, n=40, exclude=()):
    """(lineup name, its slots as type tuples, the ordered picks): [best vs slot 1 (+2), best vs slots 2-3, next of each,
    ...] -- the game side takes the first usable ones. exclude = ids that must not be picked here (the buddy: it goes last)."""
    load()
    name = lineup_name(ch)
    slots = None
    if name in G["lineups"]:
        slots = [[x for x in (name_types(m) for m in sl) if x] for sl in G["lineups"][name]]
        if not all(slots):
            slots = None
    if not slots:
        slots = [[(etype,)] if etype else [()]] * 3
        name = (name or "?") + (" (type %s only)" % etype if etype else " (unknown lineup: neutral)")
    w1 = [(t, 2.0 / len(slots[0])) for t in slots[0]] + [(t, 1.0 / len(slots[1])) for t in slots[1]]
    w2 = [(t, 1.0 / len(slots[1])) for t in slots[1]] + [(t, 2.0 / len(slots[2])) for t in slots[2]]
    pool = fighters(exclude)

    def ranked(ws):
        rows = []
        for a in pool:
            off, dfn, s = score(a, ws, SHIELD_F if name in LEADERS.values() else 1.0)   # grunts never shield
            rows.append((0, s, off, dfn, a))
        rows.sort(key=lambda r: -r[1])                    # the calculus decides (fast + charged, real seconds, survival)
        return rows

    r1, r2 = ranked(w1), ranked(w2)
    out, seen = [], set()
    for k in range(max(len(r1), len(r2))):
        for rr in (r1, r2):
            if k < len(rr) and rr[k][4]["id"] not in seen and len(out) < n:
                b, s, off, dfn, a = rr[k]
                seen.add(a["id"])
                out.append({"id": a["id"], "name": a["name"], "cp": a["cp"], "fast": a["fast"][4].replace("_FAST", ""), "eff": round(off, 2),
                            "dfn": round(dfn, 2), "fdps": round(s / 1e4, 1), "vs": "lead" if rr is r1 else "back"})
    return name, slots, out


# ---- seconds to defeat THIS opponent (Benny 12-03: "don't you have the game master data for move damage and rate") ----
def pvp_dmg(power, atk, dfn_stat, stab, effm):
    return math.floor(0.5 * power * atk / max(dfn_stat, 1.0) * stab * effm * PVP_BONUS) + 1


def ttd(a, otypes, obase, ohp, oshields=2):
    """Seconds our fighter `a` needs to take `ohp` HP off an opponent of types `otypes` / base stats `obase` (atk, def, sta),
    playing the runner's own way: fast moves, a charged move whenever one is ready (the cheapest while shields are up,
    the hardest after), no charge on an opponent 3 fast hits from fainting. The opponent's defense from its own HP
    (HP = (sta + 15) x cpm -> cpm -> def). Returns (seconds, fast damage per hit)."""
    cpm = ohp / float(obase[2] + 15) if obase and obase[2] else 0.6
    odef = (obase[1] + 15) * cpm if obase else 150.0
    f = a["fast"]
    dmg_f = pvp_dmg(f[0], a["atk"], odef, G["stab"] if f[3] in a["types"] else 1.0, eff(f[3], otypes))
    chs = [(c, pvp_dmg(c[0], a["atk"], odef, G["stab"] if c[3] in a["types"] else 1.0, eff(c[3], otypes))) for c in a["ch"] if c[1] < 0]
    t, hp, en, sh = 0.0, ohp, 0, oshields
    while hp > 0 and t < 900:
        ready = [x for x in chs if en >= -x[0][1]]
        if ready and hp > 3 * dmg_f:
            c = min(ready, key=lambda x: -x[0][1]) if sh > 0 else max(ready, key=lambda x: x[1])
            en += c[0][1]
            hp -= 1 if sh > 0 else c[1]
            sh = max(0, sh - 1)
            t += ANIM_S
        else:
            hp -= dmg_f
            en = min(100, en + f[1])
            t += f[2] * TURN_S
    return t, dmg_f


# ---- offline check ----------------------------------------------------------------------------------------------------
def _selftest():
    """No phone, no game master file: a hand-made game master with four species and five moves."""
    chart = {t: [1.0] * 18 for t in TYPES18}
    chart["WATER"][TIDX["FIRE"]] = 1.6
    chart["WATER"][TIDX["GRASS"]] = 0.625
    chart["FIRE"][TIDX["WATER"]] = 0.625
    chart["FIRE"][TIDX["GRASS"]] = 1.6
    chart["GRASS"][TIDX["WATER"]] = 1.6
    gm = [{"templateId": "COMBAT_V0230_MOVE_WATERFALL_FAST", "data": {"combatMove": {"power": 12, "energyDelta": 8, "durationTurns": 2, "type": "POKEMON_TYPE_WATER", "uniqueId": "WATERFALL_FAST"}}},
          {"templateId": "COMBAT_V0269_MOVE_FIRE_SPIN_FAST", "data": {"combatMove": {"power": 11, "energyDelta": 10, "durationTurns": 2, "type": "POKEMON_TYPE_FIRE", "uniqueId": "FIRE_SPIN_FAST"}}},
          {"templateId": "COMBAT_V0214_MOVE_VINE_WHIP_FAST", "data": {"combatMove": {"power": 5, "energyDelta": 8, "durationTurns": 1, "type": "POKEMON_TYPE_GRASS", "uniqueId": "VINE_WHIP_FAST"}}},
          {"templateId": "COMBAT_V0107_MOVE_HYDRO_PUMP", "data": {"combatMove": {"power": 130, "energyDelta": -75, "type": "POKEMON_TYPE_WATER", "uniqueId": "HYDRO_PUMP"}}},
          {"templateId": "COMBAT_V0133_MOVE_YAWN_FAST", "data": {"combatMove": {"power": 0, "energyDelta": 12, "durationTurns": 3, "type": "POKEMON_TYPE_NORMAL", "uniqueId": "YAWN_FAST"}}},
          {"templateId": "V0130_POKEMON_GYARADOS", "data": {"pokemonSettings": {"pokemonId": "GYARADOS", "type": "POKEMON_TYPE_WATER", "type2": "POKEMON_TYPE_FLYING", "stats": {"baseAttack": 237, "baseDefense": 186, "baseStamina": 216}}}},
          {"templateId": "V0006_POKEMON_CHARIZARD", "data": {"pokemonSettings": {"pokemonId": "CHARIZARD", "type": "POKEMON_TYPE_FIRE", "type2": "POKEMON_TYPE_FLYING", "stats": {"baseAttack": 223, "baseDefense": 173, "baseStamina": 186}}}},
          {"templateId": "V0003_POKEMON_VENUSAUR", "data": {"pokemonSettings": {"pokemonId": "VENUSAUR", "type": "POKEMON_TYPE_GRASS", "type2": "POKEMON_TYPE_POISON", "stats": {"baseAttack": 198, "baseDefense": 189, "baseStamina": 190}}}},
          {"templateId": "V0289_POKEMON_SLAKING", "data": {"pokemonSettings": {"pokemonId": "SLAKING", "type": "POKEMON_TYPE_NORMAL", "stats": {"baseAttack": 290, "baseDefense": 166, "baseStamina": 284}}}},
          {"templateId": "V0038_POKEMON_NINETALES_ALOLA", "data": {"pokemonSettings": {"pokemonId": "NINETALES", "form": "NINETALES_ALOLA", "type": "POKEMON_TYPE_ICE", "type2": "POKEMON_TYPE_FAIRY", "stats": {"baseAttack": 170, "baseDefense": 193, "baseStamina": 177}}}},
          {"templateId": "BATTLE_SETTINGS", "data": {"battleSettings": {"sameTypeAttackBonusMultiplier": 1.2, "shadowPokemonAttackBonusMultiplier": 1.2, "shadowPokemonDefenseBonusMultiplier": 0.8333}}}]
    gm += [{"templateId": "POKEMON_TYPE_" + t, "data": {"typeEffective": {"attackType": "POKEMON_TYPE_" + t, "attackScalar": chart[t]}}} for t in TYPES18]
    bad = []

    def check(label, got, want):
        if got != want:
            bad.append("%s: got %r, wanted %r" % (label, got, want))

    x = json.loads(json.dumps(_parse_gm(gm)))             # through JSON, as the cache file does
    G.clear()
    G["ok"] = False
    load(x, forms={"0": "Unset", "55": "NINETALES_ALOLA"},
         lineups={"Fire-type Female Grunt": [["Charizard"], ["Charizard"], ["Charizard"]], "Cliff": [["Venusaur"], ["Gyarados"], ["Charizard"]]})
    check("combat move", G["cm"][230], (12.0, 8, 3, "WATER", "WATERFALL_FAST"))
    check("species by dex", species(130, 0)[3:], (("WATER", "FLYING"), "Gyarados"))
    check("species by form", species(38, 55)[3], ("ICE", "FAIRY"))
    check("lineup of character 18", lineup_name(18), "Fire-type Female Grunt")
    check("lineup of character 19 (male, no male list: the female one)", lineup_name(19), "Fire-type Female Grunt")
    check("leader", lineup_name(41), "Cliff")
    check("unknown character", lineup_name(99), None)
    try:
        fighters()
        bad.append("fighters() before the bag was read did not raise")
    except RuntimeError:
        pass
    #        id   dex form cp   ivs       cpm   acpm al m1   m2   m3 ok hp   max
    rows = [["1", 130, 0, 3800, 15, 15, 15, 0.79, 0.0, 0, 230, 107, 0, 1, 180, 180],     # Gyarados, Waterfall + Hydro Pump
            ["2", 6, 0, 3000, 15, 15, 15, 0.79, 0.0, 0, 269, 0, 0, 1, 150, 150],        # Charizard, Fire Spin
            ["3", 3, 0, 2900, 15, 15, 15, 0.79, 0.0, 0, 214, 0, 0, 1, 150, 150],        # Venusaur, Vine Whip
            ["4", 289, 0, 5000, 15, 15, 15, 0.79, 0.0, 0, 133, 0, 0, 1, 230, 230],      # Slaking: banned (and Yawn does 0)
            ["5", 130, 0, 3900, 15, 15, 15, 0.79, 0.0, 0, 230, 107, 0, 0, 180, 180],    # a Gyarados in a gym: not usable
            ["6", 130, 0, 1200, 10, 10, 10, 0.40, 0.0, 0, 230, 107, 0, 1, 90, 90],      # a small Gyarados (the buddy)
            ["7", 130, 0, 3700, 15, 15, 15, 0.79, 0.0, 1, 230, 107, 0, 1, 180, 180]]    # a shadow Gyarados
    set_roster(rows, 5600)
    f = {a["id"]: a for a in fighters()}
    check("who can fight", sorted(f), ["1", "2", "3", "7"])
    check("the buddy rides in whatever its CP", sorted(a["id"] for a in fighters(include={"6"})), ["1", "2", "3", "6", "7"])
    check("exclude", sorted(a["id"] for a in fighters(exclude={"1"})), ["2", "3", "7"])
    check("shadow attack bonus", round(f["7"]["atk"] / f["1"]["atk"], 3), 1.2)
    name, slots, top = team_for(18, "FIRE", 40)
    check("team vs the Fire grunt: lineup", name, "Fire-type Female Grunt")
    check("team vs the Fire grunt: a Water attacker leads", top[0]["id"] in ("1", "7"), True)
    check("team vs the Fire grunt: the Grass one is last", top[-1]["id"], "3")
    name, slots, top = team_for(18, "FIRE", 40, exclude={"1", "7"})
    check("team without the two Gyarados", [r["id"] for r in top], ["2", "3"])
    name, slots, top = team_for(99, "GRASS", 40)
    check("unknown lineup falls back to the type shown", name, "? (type GRASS only)")
    check("... and Fire leads against Grass", top[0]["id"], "2")
    t, d = ttd(f["1"], ("FIRE", "FLYING"), species(6, 0)[:3], 200, 0)
    check("seconds to defeat: finite and positive", 0 < t < 120 and d > 1, True)
    check("pvp damage formula", pvp_dmg(12, 200, 100, 1.2, 1.6), math.floor(0.5 * 12 * 200 / 100 * 1.2 * 1.6 * 1.3) + 1)
    if bad:
        print("rocket_counters selftest FAILED:")
        for b in bad:
            print("  " + b)
        return 1
    print("rocket_counters selftest: ALL OK")
    return 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(_selftest())
    print(__doc__)
