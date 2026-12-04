"""THE CULL REPORT, written by the cull itself (user 2026-09-24: "Why does it take you so long to make the report? it
shouldnt..." and "Where's my little thing about what got improved and why each thing got culled").

Compares this walk with the walk of the LAST REPORT (system/analysis/last_report.json: its snapshot stamp, pile,
keep reasons and evolve targets), so "just caught / just evolved" means "since you last read a report" even when a
pass in between was cut off. Everything comes from files the pass already wrote: pokemon.db, policy_reasons.json,
tagsets/Transfer.txt, .db_snapshots/*.before_sync.*.gz, evolve_targets -- and, for the closing Power Up block (2026-09-30, report only), the
Power Up tag files, the game master's Power Up tables and this walk's candy.json / inventory.json.

  python cull_report.py            # print the report and remember this walk as the last reported one
  python cull_report.py --dry-run  # print it, remember nothing
"""
import collections, glob, gzip, json, os, re, shutil, sqlite3, sys, tempfile
sys.stdout.reconfigure(encoding='utf-8', errors='replace')
ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT); sys.path.insert(0, os.path.join(ROOT, 'system', 'scripts'))
os.chdir(ROOT)
A = os.path.join(ROOT, 'system', 'analysis')
STATE = os.path.join(A, 'last_report.json')
# THE GAME'S OWN NAMES (2026-09-30, docs/memory/pogo-bag-pulse-sprites.md): DISPLAY ONLY. species_name, form ids and pvids stay the
# walk's own strings; only the words a person reads change ('Nidoran F' -> 'Nidoran♀', 'Mr Mime' -> 'Mr. Mime', 'Ho Oh' -> 'Ho-Oh').
# Every failure (no pogo_display, no names file, an id it cannot vouch for) prints what this report printed before.
try:
    import pogo_display as _pd
    _NM = _pd.Names.load()
except Exception:
    _NM = None


def species_label(r):
    """The species as the game spells it; the walk's own species_name when there is nothing better."""
    return _NM.species(r['pokemon_id'], r['species_name']) if _NM else r['species_name']


def stage_name(sid, dex=None):
    """A pvpoke speciesId for a person: 'mr_mime' -> 'Mr. Mime', 'raichu_alolan' -> 'Alolan Raichu'. Any id the names file cannot
    vouch for (a form, a shadow, a mega, no dex) keeps today's title-cased rendering."""
    return (_NM.stage(sid, dex) if _NM else None) or str(sid).replace('_', ' ').title()


LABEL = {'variant_floor': 'ladder slot', 'shiny': 'shiny slot', 'xxl': 'XXL showcase spot',
         'location_card': 'location-card slot', 'pvp_best_gl': 'Best GL', 'pvp_best_ul': 'Best UL',
         'pvp_best_ml': 'Best ML', 'shadow_best': 'best-shadow slot', 'legacy': 'legacy-move slot',
         'pvp_rank': 'GL/UL rank 1-5', 'rarity': 'legendary slot', 'nundo': 'nundo slot', 'cosmetic': 'costume slot',
         'pvp_combup_gl': 'GL comb-up', 'pvp_combup_ul': 'UL comb-up', 'evolve_1': 'evolve tag', 'evolve_2': 'evolve tag',
         'shiny_ladder': 'Evolve (shiny)'}   # the fold (2026-09-29); evolve tags name where they end since 2026-10-25
# THE GROUP A KEEP REASON IS SHARED WITHIN -- keep_policy's OWN key for each rule (H05-2, 2026-09-29: the report grouped
# XXL / rarity by species and location cards / best-shadow by stage, so "lost its X to Y" named copies the rule never
# compared): legacy per SPECIES (_legcap), XXL / Best GL-UL-ML / best shadow per PvP IDENTITY (size_line.xxl_keepers,
# rule 15d, rule 2), shiny per (species, form), location card per (species, form, CARD), rarity per (species, form,
# shadow, Max, shiny), nundo per look (trophy_pick.look), ladders per STAGE (+ gender where it is a look).
SPECIES_WIDE = {'legacy'}
IDENTITY_WIDE = {'pvp_best_gl', 'pvp_best_ul', 'pvp_best_ml', 'xxl', 'shadow_best'}
# NOT A SLOT: every copy that qualifies is kept (rule 15b keeps EVERY rank-1-5 spread), so no other copy can take it --
# a copy that lost it lost it to a data or rule change, never "to" an arrival.
NOT_A_SLOT = {'pvp_rank'}
# A higher-IV copy can push a copy out ONLY on an IV-ranked ladder (topn: IV, then CP). Best GL/UL/ML and best shadow go
# by PvP rank, XXL by showcase points, location cards / rarity / legacy / nundo by their own groups -- never "the
# just-caught 91%" because it has more IV.
IV_LADDER = {'variant_floor', 'shiny'}
# keep reasons that are not slots at all: losing one is a change of THAT fact, said as such ("no longer a favorite")
NO_LONGER = {'favorite': 'a favorite (starred)', 'protected': 'on the keep-every-copy list',
             'adventure_effect': 'an Adventure Effect keeper', 'mighty': 'kept for being Mighty', 'origin': 'counted as traded by E+F',
             'pvp_spread': 'a kept PvP spread (0-15-15)', 'gl_iv': 'a GL IV keeper', 'ul_iv': 'a UL IV keeper',
             'rank_unknown': 'missing its PvP ranks', 'fused': 'held inside a fused Kyurem',
             # R-B review: keep_policy.mark emits these too -- losing one was dropped without a word
             'dex_only_copy': 'kept as the last copy of its form', 'data_incomplete': 'held for incomplete data',
             'xxs': 'kept as an XXS',
             'species_min': 'kept as one of your last copies of its species and form',
             'pattern_min': 'kept as one of your last copies of its pattern, color, season or letter',
             'regular_min': 'kept as one of your last regular copies of its species and form',
             'align_line': 'kept to evolve into a shadow / purified stage you lack, or as your only copy of one',
             'purify': 'held to be purified'}

def purify_lines(picks, C, desc, stg, price, gate):
    """One line per shadow the engine holds to purify (keep_policy.purify_picks: {uid: [(kind, detail)]}): what it is, what
    purifying costs (price(dex number) -> (stardust, candy), from the game master) and everything it gives. Sorted by name."""
    LG = {'gl': 'Great', 'ul': 'Ultra'}
    out = []
    for u, v in picks.items():
        r = C[u]
        d, c = price(r['pokemon_id'])
        gives = []
        for k, x in v:
            if k == 'hundo':
                gives.append('it becomes a hundo (15/15/15)')
            elif k == 'pvp':
                gives.append('it becomes ' + ' and '.join('%s League #%d as %s' % (LG.get(lg, lg), rk, stg(st)) for lg, st, rk in x))
            elif k == 'dex':
                gives.append('a new purified Pokédex entry')
            elif k == 'evolve':
                g = gate(x[0], u)
                gives.append('then evolve it to %s%s for %s' % (
                    stg(x[0]), ' (needs %s)' % g if g else '',
                    '%d more new purified entries (%s)' % (len(x[1]) + 1, ', '.join(stg(s) for s in x[1] + [x[0]])) if x[1]
                    else 'a new purified Pokédex entry' if len(v) == 1 else 'that entry too'))
        out.append('%s %d/%d/%d -- purify (%s): %s' % (
            desc(r, False), r['iv_atk'] or 0, r['iv_def'] or 0, r['iv_sta'] or 0,
            '%s Stardust + %s Candy' % (format(d, ','), c) if d else 'price not in the game master', '; '.join(gives)))
    return sorted(out)


pct = lambda r: round((r['iv_total'] or 0) * 100 / 45)
norm = lambda u: format(int(u, 16), 'x')
sig = lambda r: (r['iv_atk'], r['iv_def'], r['iv_sta'], r['creation_date'])


def _ww_short(line):
    """A STANDING which-way line, short (2026-09-30): the copy and its target, not the whole instruction again --
    'Smoliv 76% 5/14/15 CP 221 (Evolve Once) -> Dolliv, then STOP ...' -> 'Smoliv 76% 5/14/15 CP 221 -> Dolliv'."""
    who, _, rest = line.partition(' (')
    tgt = re.split(r',| \(|  \[| --', rest.partition(') -> ')[2])[0].strip()
    return '%s -> %s' % (who, tgt) if tgt else who


def _transfer_readback(txt):
    """prune's verify line for Transfer -> (read back, want, deferred uids), or None = not confirmed. `[OK]` with server < want
    means members the game has not tagged yet: a hatchling still flagged isEgg (the "deferred: N hatchling(s)" line after it)
    or a locked buddy / gym / showcase mon (the "deferred (locked ...)" line before it) -- prune defers only a SHORT on the
    pile, never an extra. Every missing member must be named there, else it is not confirmed."""
    m = re.search(r'^(?:\s*deferred \(locked[^)]*\): ([0-9a-f, ]+)\n)?\s*Transfer\s+server=(\d+) want=(\d+)\s+\[OK\]'
                  r'(?:\n\s*deferred: \d+ hatchling\(s\)[^:]*: ([0-9a-f, ]+))?', txt.replace('\r\n', '\n'), re.M)
    if not m:
        return None
    srv, want = int(m.group(2)), int(m.group(3))
    dfr = {u.strip().zfill(16) for g in (m.group(1), m.group(4)) if g for u in g.split(',') if u.strip()}
    return (srv, want, dfr) if srv + len(dfr) == want else None


def _rows(path):
    c = sqlite3.connect(path); c.row_factory = sqlite3.Row
    out = {r['uid_hex']: dict(r) for r in c.execute('SELECT * FROM pokemon WHERE in_bag=1')}
    c.close()
    return out


def _snapshots():
    """{stamp: path}, oldest first."""
    out = {}
    for p in glob.glob(os.path.join(ROOT, '.db_snapshots', 'pokemon.db.*.before_sync.*.gz')):
        m = re.search(r'pokemon\.db\.(\d{4}-\d\d-\d\d_\d{6})\.before_sync', os.path.basename(p))
        if m:
            out[m.group(1)] = p
    return dict(sorted(out.items()))


def _open_snapshot(path):
    tmp = os.path.join(tempfile.gettempdir(), 'cull_report_' + os.path.basename(path)[:-3])
    if not os.path.exists(tmp):
        with gzip.open(path, 'rb') as f, open(tmp, 'wb') as g:
            shutil.copyfileobj(f, g)
    return _rows(tmp)


# last pass's keep reasons, read back from the TAGS the walk saw, for when last_report.json has none (first run)
TAG_REASON = {'My Best GL': 'pvp_best_gl', 'My Best UL': 'pvp_best_ul', 'My Best ML': 'pvp_best_ml',   # the names since 2026-11-18
              'Best GL': 'pvp_best_gl', 'Best UL': 'pvp_best_ul', 'Best ML': 'pvp_best_ml', 'XXL': 'xxl',
              'Legacy Moves': 'legacy', 'Shiny - Only One': 'shiny', 'Nundo': 'nundo',
              'GL #1': 'pvp_rank', 'UL #1': 'pvp_rank',   # 2026-11-28
              'GL Rank 1-5': 'pvp_rank', 'UL Rank 1-5': 'pvp_rank', 'GL 1-5 No Evolve': 'pvp_rank', 'UL 1-5 No Evolve': 'pvp_rank',
              'PvP 1-5 No Evolve': 'pvp_rank'}   # one tag for both leagues since 2026-11-15; the old names read older walks


def _from_tags(r):
    tags = (r or {}).get('auth_tag_names') or ''
    out = {TAG_REASON[t] for t in tags.split(';') if t in TAG_REASON}
    if any(t.startswith('Variant #') for t in tags.split(';')):
        out.add('variant_floor')
    return sorted(out)


def _line_pool_of(r):
    """The every-line pool key (keep_config.line_pool_all) or None."""
    import keep_config, pattern_pools
    if not keep_config.line_pool_all():
        return None
    return pattern_pools.pool_key(r['pokemon_id'], r['species_name'], r.get('form') or 0, r.get('gender'))


def main():
    import evolvable_forms as ef
    import granular_tags
    from pvp_iv_rule import pvid
    import pvp_iv_rule as pv, keep_config
    _gm = json.load(open(os.path.join(ROOT, 'pvpoke_gamemaster.json'), encoding='utf-8'))
    BS = {q['speciesId']: q.get('baseStats', {}) for q in _gm['pokemon']}
    _dex_of = {q['speciesId']: q.get('dex') for q in _gm['pokemon']}
    stg = lambda s: stage_name(s, _dex_of.get(s))            # a pvpoke speciesId as the game spells it (display only)
    snaps = _snapshots()
    if not snaps:
        print('(no walk snapshot yet)'); return 0
    _first = len(snaps) < 2       # a NEW account's first cull (2026-09-26): compare the walk with itself -- nothing
    #                               "improved" yet, but the pile and the evolve advice still need explaining
    cur_stamp = list(snaps)[-1]
    saved = json.load(open(STATE, encoding='utf-8')) if os.path.exists(STATE) else {}
    C = _rows(os.path.join(ROOT, 'pokemon.db'))
    # WHICH WALK IS THIS (H05-10): the rows' own re-read time (last_scanned) against the newest before_sync snapshot. A
    # walk newer than that snapshot never reached a sync -- the audit gate stopped it, or a recrawl ran alone -- so it is
    # NOT the cur_stamp walk: compare it with the last report's walk itself and remember nothing.
    import datetime as _dt
    _walk_t = max((x.get('last_scanned') or '') for x in C.values()) if C else ''
    try:                                             # an unreadable time proves nothing either way: treat as synced
        _dt.datetime.strptime(_walk_t[:19].replace('T', ' '), '%Y-%m-%d %H:%M:%S')
    except ValueError:
        _walk_t = ''
    unsynced = bool(_walk_t) and (_dt.datetime.strptime(_walk_t[:19].replace('T', ' '), '%Y-%m-%d %H:%M:%S')
                                  > _dt.datetime.strptime(cur_stamp, '%Y-%m-%d_%H%M%S') + _dt.timedelta(seconds=60))
    # the SAME walk asked again (he wants it re-printed): compare against what that report compared against, so the
    # re-print is identical instead of "since itself"
    state = saved.get('prev') or {} if saved.get('walk') == cur_stamp and not unsynced else saved
    prev_stamp = (cur_stamp if _first else
                  state.get('walk') if state.get('walk') in snaps and (state.get('walk') != cur_stamp or unsynced)
                  else list(snaps)[-2])
    P = _open_snapshot(snaps[prev_stamp])
    why = json.load(open(os.path.join(A, 'policy_reasons.json'), encoding='utf-8'))
    try:
        prom_now = json.load(open(os.path.join(A, 'promises.json'), encoding='utf-8'))
    except Exception:
        prom_now = {}
    prev_why = state.get('reasons') or {}
    prev_pile = {norm(u) for u in state.get('pile') or []}
    prev_targets = {norm(u): v for u, v in (state.get('targets') or {}).items()}
    prev_onward = {norm(u): v for u, v in (state.get('onward') or {}).items()}   # the last report said: it may go on there after its target
    _by = {norm(u): u for u in C}
    pile = [_by[norm(u)] for u in open(os.path.join(A, 'tagsets', 'Transfer.txt')).read().split() if norm(u) in _by]
    pile_set = set(pile)
    # RULE 15f (user 2026-11-16, "yes" to: stop keeping the copies whose only value is an evolution you already own as good or
    # better): what the copies OUTSIDE the pile hold AS each stage. A pile copy that is top 5 only as stages they hold as well
    # or better is a lawful release: said once, in plain words, never as a CHECK.
    _h15 = (pv.owned_as_stage([x for x in C.values() if x['uid_hex'] not in pile_set
                               and not keep_config.is_fused_component(x)], BS)
            if keep_config.rule_enabled('pvp_later_stage_owned') else None)

    def held_later(m):
        return pv.behind_owned(m, _h15, BS) if _h15 is not None else None

    def held_text(hl):
        return '; '.join('%s (%s #%d), and you already keep a #%d %s' % (stg(st), lg.upper(), rk, h, stg(st))
                         for lg, st, rk, h in hl)

    # THE TOP HALF (LAW 2026-11-16, his "...then cull"; keep_config rules.pvp_top_half): a Great / Ultra League keep counts only
    # for a stage inside the top half of pvpoke's list for that league (a stage it does not list is not competitive). A pile
    # copy that is top 5 only at such stages is a lawful release: said once, in plain words, never as a CHECK.
    _shd = lambda m: 1 if m['fresh_alignment'] == 1 else 0

    def half_out(lg, st, sh=0):
        return lg in ('gl', 'ul') and bool(st) and not pv.competitive(lg, st, sh)

    def half_txt(lg, st):
        _p = pv.meta_pos(lg, st)
        return ("%s is #%d on pvpoke's %s list, outside its top %d" % (stg(st), _p, lg.upper(), len(pv.meta_half(lg)))
                if _p else "pvpoke does not rank %s in %s" % (stg(st), lg.upper()))

    def below_half(m):
        """[(lg, stage, rank)] for each top-5 stage this copy can play (it reaches the cap, its CP fits there) that is
        outside pvpoke's top half -- [] when none, or the rule is off. Never a #1: the top half never touches it (11-16)."""
        return [(lg, st, rk) for lg, cap in (('gl', pv.GL_CAP), ('ul', pv.UL_CAP)) for st, rk in pv.chain_stage_ranks(m, lg)
                if 1 < rk <= pv.READY_RANK and half_out(lg, st, _shd(m)) and pv.maxcp(st, BS) > cap + pv.VIABILITY_MARGIN
                and pv.fits(m, st, cap, BS)]

    def half_text(bh):
        return '; '.join('%s (%s #%d), and %s' % (stg(st), lg.upper(), rk, half_txt(lg, st)) for lg, st, rk in bh)

    # ---- arrivals: caught vs evolved (IVs + creation date survive an evolution; the uid does not) ----
    gone = {sig(P[u]): P[u] for u in sorted(set(P) - set(C))}
    origin = {}                                          # new uid -> source row (evolved) or None (caught)
    for u in sorted(set(C) - set(P)):                    # sorted (R-B review): hash order made the same walk print in random order
        origin[u] = gone.get(sig(C[u]))
    evolved_src = {id(v) for v in origin.values() if v is not None}
    released = [r for r in gone.values() if id(r) not in evolved_src]

    def arrived(r):
        """HOW a new copy came (H05-5): the walk's own proto fields, not a guess -- hatchedFromEgg_ (pogo_pipeline
        parse_pokemon @0xe1 -> hatched_from_egg / is_hatched_from_egg) and tradedTimeMs_ (@0x108 -> traded_time_ms).
        'caught' is what is left: wild, raid, research, rocket, gift ... the game has no single 'caught' flag."""
        if (r.get('traded_time_ms') or 0) > 0 or r.get('is_traded') == 1:
            return 'traded to you'                       # checked first: a traded mon keeps its first owner's hatch flag
        if r.get('hatched_from_egg') or r.get('is_hatched_from_egg') or (r.get('is_egg') == 1 and r.get('cp')):
            return 'hatched'                             # isEgg_ with a CP = a fresh hatch; hatchedFromEgg_ is set later (2026-11-10)
        return 'caught'

    sid = lambda r: pvid(r['species_name'], r['form'] or 0)
    stage = lambda r: (ef.stage_of(sid(r), r['fresh_form'] or r['form'] or 0),
                       ef.gender_key(r['pokemon_id'], r['gender']))
    stage_ng = lambda r: ef.stage_of(sid(r), r['fresh_form'] or r['form'] or 0)      # the shiny cap pools genders
    import trophy_pick
    from references import LEGENDARY_IDS, MYTHICAL_IDS, ULTRA_BEAST_IDS, PARADOX_IDS
    ROSTER = LEGENDARY_IDS | MYTHICAL_IDS | ULTRA_BEAST_IDS | PARADOX_IDS   # their Best is kept at ANY rank (LAW 2b, rule 15d)
    _BMT = keep_config.pvp('best_meta_top')

    def meta_out(lg, st, rk, pid):
        """LAW 2b since 2026-11-11 ("P2"): past pvp.ready_rank a non-legendary Best GL / UL needs a stage inside pvpoke's
        top pvp.best_meta_top of that league. True = that rule lets this (league, stage, rank) go. Unknown list = no gate."""
        if not _BMT or lg not in ('gl', 'ul') or rk is None or rk <= pv.READY_RANK or pid in ROSTER:
            return False
        _top = pv.meta_top(lg, _BMT)
        return _top is not None and st not in _top

    def meta_txt(lg, st):
        _mp = pv.meta_pos(lg, st)
        return ("%s is #%d in pvpoke's %s list" % (stg(st), _mp, lg.upper())) if _mp else (
            "%s is not in pvpoke's %s list" % (stg(st), lg.upper()))
    _xdc = []

    def xxl_dropped():
        """{uid: ('later', stage, points) | ('cutoff', points, n)} -- why size_line.xxl_keepers dropped a showcase keeper
        (2026-11-11: a later stage wins / the everyday cut-off). Computed once, from the selection itself."""
        if not _xdc:
            import size_line as _sl
            _d = {}
            _sl.xxl_keepers([x for x in C.values() if not keep_config.is_fused_component(x)], dropped=_d)
            _xdc.append(_d)
        return _xdc[0]

    def group(r, reason):
        """keep_policy's OWN group for `reason` -- see SPECIES_WIDE / IDENTITY_WIDE at the top (H05-2)."""
        if reason in SPECIES_WIDE:
            return r['pokemon_id']
        if reason in IDENTITY_WIDE:
            return sid(r)
        if reason == 'shiny':
            return stage_ng(r)
        if reason == 'location_card':                    # keep_policy 13b: top-N per (species, form, CARD TYPE)
            return (stage_ng(r), r['fresh_loc_card_enum'] or 0)
        if reason == 'rarity':                           # keep_policy rarity: (species, form, shadow, Max), shinies apart
            return (stage_ng(r), r['fresh_alignment'] == 1, r['fresh_bread_mode'] or 0, bool(r['fresh_shiny']))
        if reason == 'nundo':                            # one nundo per LOOK (trophy_pick.pick_nundos)
            return trophy_pick.look(r)
        return stage(r)

    def ladder_mate(x, r, reason):
        """Can x hold a place in the IV ladder r lost (keep_policy 1a / 1b, rule 3)? A shiny slot goes to ANY shiny of the
        same species+form: rule 3 ranks hundo and shadow shinies inside the cap too (keep_policy's _ranked exempts
        neither). A plain / variant ladder: a hundo never takes a slot (rule 4 keeps it outside the cap), a NON-shiny
        shadow is its own axis, a plain ladder is shared with every non-hundo special of its stage (1b: shinies -- shadow
        shinies included, _special_iv_grp -- and cosmetic variants displace plains), a costume / background / Max ladder
        only with its own variant (1a)."""
        if reason == 'shiny':
            return bool(x['fresh_shiny']) and stage_ng(x) == stage_ng(r)
        if ((x['iv_total'] or 0) == 45 or r['fresh_alignment'] == 1
                or (x['fresh_alignment'] == 1 and not x['fresh_shiny'])):
            return False
        if reason != 'variant_floor' or stage(x) != stage(r):
            return False
        _v = lambda y: (y['fresh_costume'] or 0, y['fresh_natural_art_bg'] or 0, y['fresh_bread_mode'] or 0)
        return _v(r) == (0, 0, 0) or _v(x) == _v(r)

    def outranks(x, r):
        """topn's own order (IV, then CP): x can have taken r's place only if it sorts at or above r (R-B review: "98%
        Ekans: lost its ladder slot to the just-caught 40% costume Ekans" printed with no such check)."""
        return ((x['iv_total'] or 0), (x['cp'] or 0)) >= ((r['iv_total'] or 0), (r['cp'] or 0))
    sym = {1: ' ♂', 2: ' ♀'}

    def desc(r, with_origin=True):
        bits = []
        if r['fresh_shiny']: bits.append('shiny')
        if (r['fresh_bread_mode'] or 0) == 1: bits.append('Dynamax')
        if (r['fresh_bread_mode'] or 0) == 2: bits.append('Gigantamax')
        if r['fresh_costume']: bits.append('costume')
        if r['fresh_alignment'] == 1: bits.append('shadow')
        g = sym.get(r['gender'], '') if ef.gender_key(r['pokemon_id'], r['gender']) else ''
        reg = {'alolan': 'Alolan ', 'galarian': 'Galarian ', 'hisuian': 'Hisuian ', 'paldean': 'Paldean '}.get(sid(r).split('_')[-1], '')
        s = '%d%% %s%s%s%s' % (pct(r), ' '.join(bits) + ' ' if bits else '', reg, species_label(r), g)
        if not with_origin:
            return s
        if r['uid_hex'] in origin:
            return ('the just-evolved ' if origin[r['uid_hex']] else 'the just-%s ' % arrived(r).replace(' to you', '')) + s
        return 'your ' + s

    def keepers(r, reason):
        """Kept copies sharing r's group for `reason`, best first."""
        g = group(r, reason)
        return sorted((x for u, x in C.items() if u != r['uid_hex'] and reason in (why.get(u) or ())
                       and group(x, reason) == g), key=lambda x: (-(x['iv_total'] or 0), -(x['cp'] or 0)))

    def kind_of(r):
        """'Alolan Raichu' -- the PvP identity by name (the group an XXL spot or a Best is decided in)."""
        return {'alolan': 'Alolan ', 'galarian': 'Galarian ', 'hisuian': 'Hisuian ', 'paldean': 'Paldean '}.get(
            sid(r).split('_')[-1], '') + species_label(r)

    def xxl_why(r):
        """Why an XXL copy holds no XXL spot -- size_line.xxl_keepers' own tests, in its order (H05-1): no height /
        weight = never a candidate; best_points under showcase_weights.min_points; else outside the top
        species_cap('xxl') of its PvP IDENTITY by points (+ outside the trim's per-type top-N while caps.xxl_per_type is
        on). Never an IV comparison: an XXL spot is not an IV ladder."""
        import size_line as _sl
        _mn, _trim = keep_config.showcase_weights()['min_points'], keep_config.cap('xxl_per_type')
        if r['height_m'] is None or r['weight_kg'] is None:
            return 'no height / weight was read, so the showcase rule cannot score it'
        _p = _sl.best_points(r)
        if _p is not None and _p < _mn:
            return '%d points, under the %d-point cut-off%s' % (_p, _mn, ' (XXL trim)' if _trim else '')
        _xd = xxl_dropped().get(r['uid_hex'])
        if _xd and _xd[0] == 'later':                    # keep_config rules.xxl_later_stage_wins (2026-11-11)
            return ('%s points at best, and your XXL %s already scores %d -- a later stage that scores at least as much '
                    'holds the showcase spot' % (_p, stg(_xd[1]), _xd[2]))
        if _xd and _xd[0] == 'cutoff':                   # showcase_weights.cutoff_points (2026-11-11)
            return '%s points, under your %d-point cut-off and not one of your best %d XXL of any of its types' % (
                _p, _xd[1], _xd[2])
        # an unknown template stays a candidate that sorts below every known score (xxl_keepers), never "None points"
        _pt = lambda x: ('%d' % _sl.best_points(x)) if _sl.best_points(x) is not None else 'unknown'
        _me = ('%d points' % _p) if _p is not None else 'showcase points unknown (no size template for it)'
        _ks = sorted(keepers(r, 'xxl'), key=lambda x: -(_sl.best_points(x) or -1))
        if _ks:
            return '%s, below the XXL %s you keep (%s points)%s' % (
                _me, kind_of(r), ', '.join(_pt(x) for x in _ks[:3]),
                ' and not in the top %d of its types (XXL trim)' % _trim if _trim else '')
        return ('%s, yet no XXL %s is kept -- ***CHECK: the XXL rule should keep it; nothing here explains why '
                'it is in the pile***' % (_me, kind_of(r)))

    def ladder(r):
        """The copies holding r's ladder: its plain (or shiny) keepers, plus same-stage copies held to EVOLVE -- they
        occupy a place too (a just-caught Rattata tagged Evolve Next sits in the female ladder)."""
        ks = keepers(r, 'shiny' if r['fresh_shiny'] else 'variant_floor')
        # the SAME ladder only: a costume, card, background or Max copy has its own (a costume Cottonee is not in the
        # plain Cottonee ladder, 2026-09-24)
        look = lambda x: (bool(x['fresh_costume']), bool(x['fresh_has_location_card']), bool(x['fresh_natural_art_bg']),
                          x['fresh_bread_mode'] or 0)
        ks = [x for x in ks if look(x) == look(r)] or ks
        if not r['fresh_shiny']:
            ev = [x for x in C.values() if x['uid_hex'] != r['uid_hex'] and stage(x) == stage(r) and x not in ks
                  and any(k.startswith('evolve_') for k in (why.get(x['uid_hex']) or ()))]
            ks = sorted(ks + ev, key=lambda x: (-(x['iv_total'] or 0), -(x['cp'] or 0)))
        tag = lambda x: ' (to evolve)' if any(k.startswith('evolve_') for k in (why.get(x['uid_hex']) or ())) else ''
        txt = ', '.join('%d%%%s' % (pct(x), tag(x)) for x in ks[:5])
        if any(pct(x) == pct(r) for x in ks[:5]):
            txt += ' -- it ties your %d%%, and the one you keep has more CP' % pct(r)
        return txt

    def shiny_why(r):
        """Why a shiny holds no shiny slot -- rule 3's own two tests (H05-11): a PLAIN shiny (no background, card, costume,
        costume form, Max or shadow -- keep_policy _scollect) under keep_config.shiny_floor_iv takes no plain slot; else the
        cap of its species + form is full. "outside your top 1 shinies" for a 24% under the floor named the wrong rule."""
        from costume_forms import is_costume_form
        _sfl = keep_config.shiny_floor_iv(r['pokemon_id'])   # the legendary roster keeps its own floor (2026-11-11)
        _plain = not ((r['fresh_natural_art_bg'] or 0) or (r['fresh_has_location_card'] and (r['fresh_loc_card_enum'] or 0))
                      or (r['fresh_costume'] or 0) or is_costume_form(r['fresh_form'] or r['form'] or 0)
                      or ef.max_axis(r['fresh_bread_mode']) or r['fresh_alignment'] == 1)
        if _sfl and _plain and (r['iv_total'] or 0) < _sfl:
            return 'a plain shiny under your %d/45 shiny floor (you keep %s)' % (_sfl, ladder(r) or 'no other shiny of it')
        # THE FLOOR ALSO FOR COSTUME SHINIES (2026-11-11, rules.shiny_floor_costume): a shiny that only a costume makes
        # special, under the floor, with shiny_floor_keep better ones in the same costume
        _cs = lambda x: (None if ((x['fresh_natural_art_bg'] or 0) or (x['fresh_has_location_card'] and (x['fresh_loc_card_enum'] or 0))
                                  or ef.max_axis(x['fresh_bread_mode']) or x['fresh_alignment'] == 1)
                         else ('cos', x['fresh_costume']) if (x['fresh_costume'] or 0)
                         else ('cosf', x['fresh_form'] if is_costume_form(x['fresh_form']) else x['form'])
                         if (is_costume_form(x['fresh_form']) or is_costume_form(x['form'])) else None)
        if _sfl and keep_config.rule_enabled('shiny_floor_costume') and _cs(r) and (r['iv_total'] or 0) < _sfl:
            _kn = keep_config.shiny_floor_keep()
            _better = [x for x in C.values() if x['fresh_shiny'] and x['uid_hex'] != r['uid_hex'] and stage_ng(x) == stage_ng(r)
                       and _cs(x) == _cs(r) and ((x['iv_total'] or 0), (x['cp'] or 0)) > ((r['iv_total'] or 0), (r['cp'] or 0))]
            if len(_better) >= _kn:
                return 'a costume shiny under your %d/45 shiny floor, past your best %d in that costume (you keep %s)' % (
                    _sfl, _kn, ', '.join('%d%%' % pct(x) for x in sorted((x for x in _better if x['uid_hex'] not in pile_set),
                                                                         key=lambda x: -(x['iv_total'] or 0))[:5]))
        return 'outside your top %d shinies (%s)' % (len(keepers(r, 'shiny')), ladder(r))

    def why_out(r):
        """The verdict for a copy that is in the pile, by the rule that put it there: an XXL by the showcase rule, a shiny
        by the shiny rule, everything else by its ladder (H05-1 / H05-11)."""
        _own = shiny_why(r) if r['fresh_shiny'] else 'you keep %s' % (ladder(r) or 'better copies')
        if (r['pokemon_size_category'] or 0) == 5 and 'xxl' not in (why.get(r['uid_hex']) or ()):
            return 'XXL -- %s; %s' % (xxl_why(r), _own)       # both reasons, never one hiding the other (R-B review)
        return _own

    lines, still, from_pile = [], [], []
    grouped = collections.OrderedDict()                  # same kind + same verdict -> one line (32 Rattatas, 2026-09-24)
    replaced = collections.defaultdict(list)             # new copy's uid -> the pile mons it pushed out
    for u in sorted(pile, key=lambda u: (C[u]['species_name'], -pct(C[u]))):
        r = C[u]
        if keep_config.is_fused_component(r):
            continue                                     # (2026-09-26) never a pile mon: the CHECK line at the top names it
        src = origin.get(u, 'old')
        if norm(u) in prev_pile:
            still.append((desc(r, False), why_out(r))); continue
        if src not in ('old', None) and norm(src['uid_hex']) in prev_pile:
            from_pile.append('**%s** (was %s): an extra at its new stage too; %s.' % (desc(r, False), desc(src, False), why_out(r)))
            continue
        # EVERY-LINE POOLS (florandez 2026-09-26): a plain copy competes for its LINE's 2 slots, not its stage's -- say
        # which copies of the line hold them ("84% Charizard: kept 69%, 69%" read as a bug; the 69% are specials).
        _lp = _line_pool_of(r)
        # an old copy that lost an XXL spot goes to the XXL attribution below, never to the line text (R-B review: on a
        # line_pool_all account the XXL reason was never printed)
        _xxl_lost = src == 'old' and 'xxl' in (prev_why.get(u) or _from_tags(P.get(u)))
        if (_lp is not None and not _xxl_lost and not r['fresh_shiny'] and not (r.get('fresh_costume') or 0)
                and r.get('fresh_alignment') != 1):
            _mates = sorted((x for x in C.values() if x['uid_hex'] not in pile and _line_pool_of(x) == _lp
                             and 'variant_floor' in (why.get(x['uid_hex']) or ())),
                            key=lambda x: (-(x['iv_total'] or 0), -(x['cp'] or 0)))
            if _mates:
                import evolve_targets as _et
                _how = '' if src == 'old' else (' (just evolved from %s)' % desc(src, False) if src else ' (just %s)' % arrived(r))
                _xt = ('; XXL -- %s' % xxl_why(r)) if ((r['pokemon_size_category'] or 0) == 5
                                                        and 'xxl' not in (why.get(u) or ())) else ''
                _keep = ', '.join(desc(x, False) for x in _mates[:3])
                if src is None and not _xt and arrived(r) == 'caught':
                    # JUST-CAUGHT FODDER -> the table (2026-09-30, "improve how we cull in respect to token usage"): 53
                    # one-line-per-mon rows on a line-pool pass became one row per kind, like every other account
                    grouped.setdefault((re.sub(r'^\d+% ', '', desc(r, False)), 'just caught', 'you keep ' + _keep, ''), []).append(pct(r))
                    continue
                lines.append('**%s**%s: the %s line keeps %s%s.' % (desc(r, False), _how, _et._nice(_lp[0][1][len('line:'):]),
                                                                    _keep, _xt))
                continue
        if src == 'old':
            _was = prev_why.get(u) or _from_tags(P.get(u))
            lost = [x for x in _was if x in LABEL and x != 'dex_only_copy']
            # a keep reason that is not a slot (a favorite star, the keep-all list, Adventure Effect ...): losing it is
            # its own fact -- say it, never dress it up as "outranked" (H05-3)
            _hl = held_later(r)                  # rule 15f: one plain clause instead of the IV-keeper / rank-spread ones
            _bh = below_half(r)                  # the top half (2026-11-16): the same, for stages outside pvpoke's top half
            parts = ['no longer %s' % NO_LONGER[x] for x in _was if x in NO_LONGER
                     and not ((_hl or _bh) and x in ('gl_iv', 'ul_iv'))]
            if _hl:
                parts.append('top %d only as %s: no longer kept for that (your 11-16 yes)' % (pv.READY_RANK, held_text(_hl)))
            if _bh:
                parts.append('top %d only as %s: no longer kept for that (your 11-16 top-half rule)' % (pv.READY_RANK, half_text(_bh)))
            if 'hundo' in _was and (r['iv_total'] or 0) != 45:
                # a hundo cannot stop being one: one of the two walks misread its IVs (R-B review)
                parts.append('***CHECK: kept as a hundo last time, but this walk reads %s/%s/%s -- an IV misread in one of '
                             'the two walks; do not release it until a re-read agrees***' % (r['iv_atk'], r['iv_def'], r['iv_sta']))
            to, _iv_to = collections.OrderedDict(), set()       # one clause per copy that took something
            for reason in lost:
                if reason.startswith('evolve_'):
                    # an EVOLVE promise is a slot at the TARGET stage: name the new copy now promised it (the 87% Pawmo
                    # whose Pawmot slot went to a just-caught 91% Pawmi, 2026-09-24)
                    old_t = set(prev_targets.get(norm(u)) or [])
                    took = sorted((x for x in C.values() if x['uid_hex'] in origin and old_t & set(prom_now.get(x['uid_hex']) or [])),
                                  key=lambda x: (-(x['iv_total'] or 0), -(x['cp'] or 0)))
                    if took:
                        _lbl = '%s slot' % ' / '.join(sorted(stg(t) for t in old_t))
                        to.setdefault(desc(took[0]), []).append(_lbl)
                        if desc(r, False) not in replaced[took[0]['uid_hex']]:
                            replaced[took[0]['uid_hex']].append(desc(r, False))
                        continue
                    # NO FALL-THROUGH (R-B review): no arrival is promised r's target, and the generic path below named any
                    # same-stage arrival holding an Evolve label ("lost its Evolve Once to the just-caught 89% Charcadet")
                    _tg = ' / '.join(sorted(stg(t) for t in old_t))
                    parts.append('lost its %s%s -- no just-arrived copy is promised %s' % (
                        LABEL[reason], (' (%s)' % _tg) if _tg else '', 'that target' if _tg else 'its target'))
                    continue
                if reason in NOT_A_SLOT and (_hl or _bh):
                    continue                             # rule 15f / the top half: said above
                if reason in NOT_A_SLOT:
                    # rule 15b keeps EVERY rank-1-5 spread at a stage that reaches its league: no copy takes that from another,
                    # so it was lost to a rank / reach change -- say what the ranks are now (H05-2)
                    _now = []
                    for _l, _cp in (('gl', pv.GL_CAP), ('ul', pv.UL_CAP)):
                        _rk, _st = r[_l + '_rank'], r[_l + '_stage']
                        if _rk is None:
                            _now.append('%s unranked' % _l.upper())
                            continue
                        _reach = bool(_st) and pv.maxcp(_st, BS) > _cp + pv.VIABILITY_MARGIN
                        _now.append('%s #%d as %s%s' % (_l.upper(), _rk, stg(_st or '?'),
                                                         '' if _reach else ', a stage that cannot reach the league'))
                    # "its ranks changed" only when they DID (R-B review): the same ranks with the spread dropped means the
                    # rank rule (keep_config READY_RANK / viability margin) or the stage's reach changed
                    _pr = P.get(u) or {}
                    _same = bool(_pr) and all(_pr.get(k) == r.get(k) for k in (
                        'gl_rank', 'gl_stage', 'ul_rank', 'ul_stage', 'gl_chain_ranks', 'ul_chain_ranks'))   # rule 15b reads the CHAIN
                    parts.append('no longer a GL/UL rank 1-%d spread -- no copy took it; %s (now %s)'
                                 % (pv.READY_RANK, 'its ranks read the same as last walk, so the rank rule or the league '
                                    'reach changed' if _same else 'its ranks changed', '; '.join(_now)))
                    continue
                ks = keepers(r, reason)
                new = [x for x in ks if x['uid_hex'] in origin]
                if reason == 'xxl':
                    # AN XXL SPOT IS NOT AN IV LADDER (2026-09-29: "69% Nidorino lost its XXL showcase spot to the just-evolved
                    # 87% Nidorino" -- a normal-size copy): only a new XXL of the SAME PvP identity with MORE points can have
                    # taken it, and never one that fell under the cut-off on its own. Otherwise say the points and the rule.
                    import size_line as _sl
                    _rp, _mn = _sl.best_points(r), keep_config.showcase_weights()['min_points']
                    _nx = sorted((x for x in new if _rp is not None and _rp >= _mn and (_sl.best_points(x) or -1) > _rp),
                                 key=lambda x: -(_sl.best_points(x) or -1))
                    if _nx:
                        to.setdefault('%s (%s points vs its %s)' % (desc(_nx[0]), _sl.best_points(_nx[0]), _rp), []).append(LABEL[reason])
                        if desc(r, False) not in replaced[_nx[0]['uid_hex']]:
                            replaced[_nx[0]['uid_hex']].append(desc(r, False))
                    else:
                        parts.append('lost its XXL showcase spot: %s' % xxl_why(r))
                    continue
                # A CUT-OFF MOVED (2026-09-29, 150 -> 100): a Best / best-shadow copy nobody replaced lost its slot to the
                # rule itself -- say the rank and the line it fell past, not "outside your top copies".
                _lg = {'pvp_best_gl': ('gl', 'Great League'), 'pvp_best_ul': ('ul', 'Ultra League'),
                       'pvp_best_ml': ('ml', 'Master League')}.get(reason)      # rule 15d floors Best ML too
                if reason == 'shadow_best':                  # best ML (top IV) or best UL shadow: name the rank nearest the line
                    _lg = min((('ml', 'Master League'), ('ul', 'Ultra League')), key=lambda t: r[t[0] + '_rank'] or 9999)
                _fl = keep_config.pvp('best_rank_floor' if reason != 'shadow_best' else 'shadow_rank_floor')
                # keep_policy 15d keeps a legendary / mythical / UB / paradox Best at ANY rank, so the cut-off never takes it
                # (R-B review: "87% Tornadus: lost its Best ML: Master League #59 is past the #55 cut-off"); shadows are floored
                if (not new and _lg and (r[_lg[0] + '_rank'] or 0) > _fl
                        and (reason == 'shadow_best' or r['pokemon_id'] not in ROSTER)):
                    parts.append('lost its %s: %s #%d is past the #%d cut-off' % (LABEL[reason], _lg[1], r[_lg[0] + '_rank'], _fl))
                    continue
                # BEST NEEDS A META SPECIES (LAW 2b since 2026-11-11): its own-stage spread is past the top READY_RANK and
                # its stage is outside pvpoke's top pvp.best_meta_top -- say the list place, not "no copy is kept"
                # BEST ML NEEDS A MASTER LEAGUE SPECIES (LAW 2026-11-18, rules.pvp_top_half_ml): say the list place
                if not new and reason == 'pvp_best_ml':
                    _ms = pv.pvid(r['species_name'], r['form'] or 0)
                    if _ms and not pv.competitive('ml', _ms):
                        parts.append('lost its Best ML: %s (your 11-18 Master League rule)' % half_txt('ml', _ms))
                        continue
                if not new and reason in ('pvp_best_gl', 'pvp_best_ul'):
                    _ms = pv.pvid(r['species_name'], r['form'] or 0)
                    if half_out(_lg[0], _ms):            # THE TOP HALF (2026-11-16): at any rank, the legendary roster too
                        parts.append(('lost its %s too' % LABEL[reason]) if any(b[:2] == (_lg[0], _ms) for b in _bh) else
                                     'lost its %s: %s (your 11-16 top-half rule)' % (LABEL[reason], half_txt(_lg[0], _ms)))
                        continue
                    _mk = next((k for s, k in pv.chain_stage_ranks(r, _lg[0]) if s == _ms), None)
                    if meta_out(_lg[0], _ms, _mk, r['pokemon_id']):
                        parts.append('lost its %s: %s, outside your top %d, so its #%d spread is no keeper (a top-%d spread '
                                     'still is)' % (LABEL[reason], meta_txt(_lg[0], _ms), _BMT, _mk, pv.READY_RANK))
                        continue
                # EVOLUTION COUNTS ONLY WHEN IT PAYS (user 2026-10-29: "both"): rule 15d ranks a Best as ITSELF, so a copy
                # that was a Best only for what it could become lost it -- unless evolving pays, when rule 15e tags it
                # Evolve for GL / UL instead. Say what it was kept for and why that evolve does not pay.
                _l = {'pvp_best_gl': 'gl', 'pvp_best_ul': 'ul'}.get(reason)
                _cap = pv.GL_CAP if _l == 'gl' else pv.UL_CAP
                _ub = pv.usable_best(r, _l, _cap, BS) if _l and not new and r['fresh_alignment'] != 1 else None
                _own = pv.pvid(r['species_name'], r['form'] or 0)
                if _ub and _ub[2] != _own:
                    _mine = next((k for s, k in pv.chain_stage_ranks(r, _l) if s == _own), None)
                    _bk = min((k for x in C.values() if x['uid_hex'] not in pile_set and x['fresh_alignment'] != 1
                               and pv.pvid(x['species_name'], x['form'] or 0) == _ub[2] and pv.fits(x, _ub[2], _cap, BS)
                               for s, k in pv.chain_stage_ranks(x, _l) if s == _ub[2]), default=None)
                    parts.append('lost its %s: a Best counts as itself now (%s); it was kept for what it could become, '
                                 '%s #%d as %s, and %s' % (
                                     LABEL[reason], ('#%d as %s' % (_mine, stg(_own))) if _mine else stg(_own), _lg[1],
                                     _ub[1], stg(_ub[2]),
                                     ('evolving it would put it over %s CP there' % format(_cap, ','))
                                     if not pv.fits(r, _ub[2], _cap, BS) else
                                     ('your best %s is already #%d' % (stg(_ub[2]), _bk)) if _bk is not None and _bk <= _ub[1]
                                     else 'it was not picked to evolve into one'))
                    continue
                if reason in IV_LADDER:
                    # only a copy that can SIT in r's ladder (same species+form, same look, not a hundo) AND sorts at or
                    # above r there can push it out
                    new = [x for x in new if ladder_mate(x, r, reason) and outranks(x, r)]
                if new:
                    to.setdefault(desc(new[0]), []).append(LABEL[reason])
                    if reason in IV_LADDER:
                        _iv_to.add(desc(new[0]))
                    if desc(r, False) not in replaced[new[0]['uid_hex']]:
                        replaced[new[0]['uid_hex']].append(desc(r, False))
                elif reason in IV_LADDER:
                    # the slot went to a new copy kept for ANOTHER reason (a just-caught Shellos tagged Evolve Next still
                    # takes a ladder place): the best new, KEPT copy that can sit in the same ladder and outranks r by
                    # topn's own order (IV, then CP) took it. (2026-09-26) fused components hold no ladder slot.
                    took = sorted((x for x in C.values() if x['uid_hex'] in origin and x['uid_hex'] not in pile_set
                                   and why.get(x['uid_hex']) and not keep_config.is_fused_component(x)
                                   and ladder_mate(x, r, reason)
                                   and ((x['iv_total'] or 0), (x['cp'] or 0)) > ((r['iv_total'] or 0), (r['cp'] or 0))),
                                  key=lambda x: (-(x['iv_total'] or 0), -(x['cp'] or 0)))
                    if took:
                        to.setdefault(desc(took[0]), []).append(LABEL[reason])
                        _iv_to.add(desc(took[0]))
                        if desc(r, False) not in replaced[took[0]['uid_hex']]:
                            replaced[took[0]['uid_hex']].append(desc(r, False))
                    elif reason == 'shiny':
                        parts.append('lost its shiny slot: %s' % shiny_why(r))
                    elif ks:
                        parts.append('lost its %s (kept: %s)' % (LABEL[reason], ', '.join('%d%%' % pct(x) for x in ks[:4])))
                else:
                    # a slot decided by PvP rank, points or its own group (Best GL/UL/ML, best shadow, location card, legacy,
                    # legendary, nundo, comb-up): no new copy of THAT group holds it, so no arrival took it -- name who does
                    _cl = {'pvp_combup_gl': 'gl', 'pvp_combup_ul': 'ul'}.get(reason)
                    _ct = None
                    if _cl and not ks:                   # a comb-up whose target would be a Best nobody keeps (2026-11-11)
                        _co = pv.pvid(r['species_name'], r['form'] or 0)
                        _cth = [(k, s) for s, k in pv.chain_stage_ranks(r, _cl) if s != _co and k <= keep_config.pvp('best_rank_floor')
                                and pv.fits(r, s, pv.GL_CAP if _cl == 'gl' else pv.UL_CAP, BS)]
                        if _cth and all(half_out(_cl, s, _shd(r)) for _k, s in _cth):   # THE TOP HALF (2026-11-16)
                            parts.append('lost its %s: its target %s (your 11-16 top-half rule)'
                                         % (LABEL[reason], half_txt(_cl, min(_cth)[1])))
                            continue
                        _ct = min(((k, s) for s, k in pv.chain_stage_ranks(r, _cl)
                                   if s != _co and k <= keep_config.pvp('best_rank_floor') and meta_out(_cl, s, k, r['pokemon_id'])
                                   and pv.fits(r, s, pv.GL_CAP if _cl == 'gl' else pv.UL_CAP, BS)), default=None)
                    if _ct:
                        parts.append('lost its %s: its target %s, outside your top %d, so a #%d spread there is no keeper' % (
                            LABEL[reason], meta_txt(_cl, _ct[1]), _BMT, _ct[0]))
                    else:
                        parts.append('lost its %s (%s)' % (LABEL[reason], ('now kept for that: ' + ', '.join(desc(x, False) for x in ks[:3]))
                                                           if ks else 'no copy is kept for that now'))
            parts = ['lost its %s to %s' % (' and '.join(v), k) for k, v in to.items()] + parts
            if any(('%d%% ' % pct(r)) in k for k in _iv_to):
                parts.append('same IV -- the one you keep has more CP')          # an IV tie goes to the stronger copy
            if not [p for p in parts if not p.startswith('no longer ')]:     # no slot explained yet: where it stands now
                _lr = 'shiny' if r['fresh_shiny'] else 'variant_floor'
                better = sorted((x for x in C.values() if x['uid_hex'] in origin and x['uid_hex'] not in pile_set
                                 and why.get(x['uid_hex'])               # KEPT: a copy in the pile outranks nothing (H05-3)
                                 and not keep_config.is_fused_component(x)      # (2026-09-26) fused components hold no ladder slot
                                 and ladder_mate(x, r, _lr)              # the same ladder: a plain never outranks a shiny
                                 and (x['iv_total'] or 0) > (r['iv_total'] or 0)),
                                key=lambda x: (-(x['iv_total'] or 0), -(x['cp'] or 0)))
                if better:
                    parts.append('outranked by %s' % desc(better[0]))
                    replaced[better[0]['uid_hex']].append(desc(r, False))
                elif r['fresh_shiny']:
                    parts.append(shiny_why(r))
                else:
                    # an empty ladder printed "()" (a 58% Drapion beside a kept 100% and a 98% shadow, 2026-09-25): name
                    # the copies of the species that DO stay instead
                    # (2026-09-26) fused components hold no ladder slot: not one of "your top copies"
                    _kin = sorted((x for x in C.values() if x['uid_hex'] not in pile and x['pokemon_id'] == r['pokemon_id']
                                   and not keep_config.is_fused_component(x)),
                                  key=lambda x: (-(x['iv_total'] or 0), -(x['cp'] or 0)))
                    parts.append('outside your top copies (%s)' % (ladder(r) or (
                        'you keep %s' % ', '.join(desc(x, False) for x in _kin[:3]) if _kin else 'none of this kind is kept')))
            lines.append('**%s**: %s.' % (desc(r, False), '; '.join(parts)))
        else:
            how = ('just evolved from %s' % desc(src, False)) if src else 'just %s' % arrived(r)
            meant = prev_targets.get(norm(src['uid_hex'])) if src else None
            miss = ''
            if meant and not any(sid(r).startswith(t.split('_')[0]) for t in meant):
                _m = ' or '.join(stg(t) for t in meant)
                # went PAST the promised stage (a Dratini tagged Evolve Next for a Dragonair slot, evolved twice)
                past = any(ef.can_reach_sid(t, sid(r)) for t in meant)
                miss = (' It was tagged to stop at %s (that is where the open slot was); evolving it again made it an extra.' % _m
                        if past else ' It was meant to become %s.' % _m)
            # THE XXL BADGE IS pokemon_size_category (H05-1): the column size_line.is_xxl / xxl_keepers / keep_policy read.
            # size_enum is a stale proto read (33 of the 234 in-bag XXLs carry it), so the 20% XXL Shieldon of 2026-09-29
            # 05:20 was printed as plain fodder "below what you keep: 98%" instead of "948 points, under the cut-off".
            what = why_out(r)
            grouped.setdefault((re.sub(r'^\d+% ', '', desc(r, False)), how, what, miss), []).append(pct(r))

    fodder = []                                          # just caught, below what he keeps: [(kind, [IV%], keep text)] -> a table
    for (kind, how, what, miss), ivs in grouped.items():
        if how == 'just caught' and not miss and what.startswith('you keep '):   # "below what you keep" must be TRUE of
            #                                                                          every row: an XXL cut gets its own line
            _k = what[len('you keep '):] if what.startswith('you keep ') else what
            fodder.append((kind, sorted(ivs, reverse=True), _k))
        elif len(ivs) == 1:
            lines.append('**%d%% %s** (%s): %s.%s' % (ivs[0], kind, how, what, miss))
        else:
            lines.append('**%d %s %s** (%s): %s.%s' % (len(ivs), {'just caught': 'just-caught', 'just hatched': 'just-hatched',
                                                                   'just traded to you': 'traded-in'}.get(how, how), kind,
                         ', '.join('%d%%' % v for v in sorted(ivs, reverse=True)), what, miss))
    # ---- what improved ----
    arr = [C[u] for u in origin]
    ev, ca = [r for r in arr if origin[r['uid_hex']]], [r for r in arr if not origin[r['uid_hex']]]
    hundo_prev = {stage_ng(x) for x in P.values() if (x['iv_total'] or 0) == 45}

    def _top1(x):
        """the leagues where x is #1 at a stage that reaches the cap -- gl_rank / ul_rank is the CHAIN's best (gl_stage may be a
        later stage): judge that stage's reach, and name it"""
        for _lg, _cap in (('gl', pv.GL_CAP), ('ul', pv.UL_CAP)):
            _st = x[_lg + '_stage'] or sid(x)
            if x[_lg + '_rank'] == 1 and pv.maxcp(_st, BS) > _cap + pv.VIABILITY_MARGIN:
                yield _lg, _st
    # what makes a new copy stand out: the bold marks of What improved AND the standout catches of the five jobs -- one test
    marks = new_copy_marks(arr, origin, P, stage_ng, _top1, keep_config.is_fused_component)
    # "YOUR FIRST" = the GAME'S record (user 2026-09-29: "that wasnt my first hundo panpour, ive had one before. i evolved
    # it."): the Pokedex FOUR_STAR category as it stood at the LAST REPORT's walk -- the same moment "since the last
    # report" counts from. H05-6: pokedex_hundos_live.prev.json is rotated by EVERY walk (pogo_pipeline.step_read_dex) and is
    # not parked by switch_account.py, so after an unreported walk it is too new (a real first goes unsaid) and after an
    # account switch it is the OTHER trainer's Pokedex (a false "your first"). So: the set this report saved with the last
    # one (last_report.json is parked per account); else the .prev file only when it lists every species of the last
    # report's bag (a Pokedex always does -- a foreign or partial one does not). An unreadable record claims nothing.
    def _dex_hundo_set(path, bag):
        try:
            _ents = json.load(open(path, encoding='utf-8'))['entries']
            _pids = {e['pid'] for e in _ents}
            _hun = {e['pid'] for e in _ents if e.get('hundo')}
        except (OSError, ValueError, KeyError, TypeError):
            return None
        if not {x['pokemon_id'] for x in bag.values() if x['pokemon_id']} <= _pids:
            return None                                  # not this trainer's Pokedex as of that bag
        # ...and every species that bag holds a hundo of must be FOUR_STAR in it (R-B review): the subset test alone takes
        # the main account's LARGER Pokedex as the alt's. The account's own dex passes (525 of 525 on 2026-09-29).
        if not {x['pokemon_id'] for x in bag.values() if x['pokemon_id'] and (x['iv_total'] or 0) == 45} <= _hun:
            return None
        return _hun
    _dexh = (set(state['dex_hundos']) if isinstance(state.get('dex_hundos'), list)
             else _dex_hundo_set('pokedex_hundos_live.prev.json', P))
    def _dex_is_this_walks(p):
        try:
            return bool(ef._walk_fresh(p, 7200, _walk_t))
        except OSError:
            return False
    _dexh_now = (_dex_hundo_set('pokedex_hundos_live.json', C)           # saved below: the next report's "before" --
                 if _dex_is_this_walks('pokedex_hundos_live.json') else None)   # -- only if this walk's read wrote it (R-B review)
    first_hundo = lambda x: stage_ng(x) not in hundo_prev and _dexh is not None and x['pokemon_id'] not in _dexh
    # (R-B review) the unused hundos / bests / gl1 / ul1 / xxl lists are gone: `bests` read best_prev[stage] on the
    # defaultdict BEFORE testing `in`, which inserted every arrival's stage -- so the `stage_ng(x) in best_prev` guard in
    # What improved was always true and the FIRST copy of a stage was called "new best at its stage"

    # ---- PvP SAFETY, independent of keep_policy (user 2026-09-24: "Careful with the PVP stuff. Don't be lazy.") ----
    # For every pile mon, every league and every stage it can become: (1) a top-5 spread at a stage that reaches the
    # league cap (the rank rule); (2) is it BETTER than every copy you keep that can reach that stage and still enter
    # the league (same shadow/non-shadow class)? (2) is lawful only below the Best-of-kind floor (keep_config
    # pvp.best_rank_floor) -- anything else is printed as a CHECK line, never smoothed over.
    CAPS = {'gl': pv.GL_CAP, 'ul': pv.UL_CAP, 'ml': None}
    NAMES = {'gl': 'Great League', 'ul': 'Ultra League', 'ml': 'Master League'}
    floor = keep_config.pvp('best_rank_floor')
    sfloor = keep_config.pvp('shadow_rank_floor')        # rule 7's cut-off: a SHADOW's, legendaries included (H09-4)
    cls = lambda r: 'shadow' if r['fresh_alignment'] == 1 else 'plain'
    chain = lambda r, lg: pv.chain_stage_ranks(r, lg) or ([(r[lg + '_stage'], r[lg + '_rank'])] if r[lg + '_rank'] else [])
    pset = set(pile)
    best_kept = {}
    for x in C.values():
        if x['uid_hex'] in pset or keep_config.is_fused_component(x):   # (2026-09-26) fused components hold no ladder slot
            continue
        for lg in CAPS:
            for st, rk in chain(x, lg):
                if st and (CAPS[lg] is None or pv.fits(x, st, CAPS[lg], BS)):
                    k = (lg, st, cls(x))
                    if k not in best_kept or rk < best_kept[k][0]:
                        best_kept[k] = (rk, x)
    close, checks, floor_notes, close_calls, species_notes, uncollected = None, [], [], [], [], []
    meta_notes = []                                      # stage bests of a species outside pvpoke's top N (2026-11-11)
    over_cap = []                                        # top-N spreads this copy can never play (2026-09-30)
    unc_best = set()                                     # leagues whose uncollected shadows a close call says nothing kept beats
    _ubc = {}
    def _ub(x, lg):
        if (x['uid_hex'], lg) not in _ubc:
            _ubc[(x['uid_hex'], lg)] = pv.usable_best(x, lg, CAPS[lg], BS)
        return _ubc[(x['uid_hex'], lg)]
    def _species_best_beats(m, lg):
        """(name, rank, stage) of the KEPT Best GL/UL copy of m's own species (same PvP identity, non-shadow) when its
        usable rank -- viable stage first, then rank, the key keep_policy picks the Best by -- is at least as good as m's."""
        # Master League has no cap: keep_policy picks its Best by ml_rank (the chain's best stage), not the usable key
        mine = (m['ml_rank'], m['ml_stage']) if lg == 'ml' else _ub(m, lg)
        if not mine or mine[0] is None:
            return None
        ident = pv.pvid(m['species_name'], m['form'] or 0)
        for x in C.values():
            if (x['uid_hex'] in pset or cls(x) != 'plain' or ('pvp_best_' + lg) not in (why.get(x['uid_hex']) or ())
                    or pv.pvid(x['species_name'], x['form'] or 0) != ident):
                continue
            if lg == 'ml':
                if x['ml_rank'] is not None and x['ml_rank'] <= mine[0]:
                    return (desc(x, False), x['ml_rank'], x['ml_stage'] or ident)
                continue
            ub = _ub(x, lg)
            if ub and (ub[0], ub[1]) <= (mine[0], mine[1]):
                return (desc(x, False), ub[1], ub[2])
        return None
    CLOSE_CALL = 100                                     # top ~2.5% of 4,096 spreads: worth a line even when lawful
    later_held = []                                      # rule 15f releases (2026-11-16): lawful, said in plain words
    below_list = []                                      # the top half (2026-11-16): lawful, said in plain words
    for u in pile:
        m = C[u]
        _hl = held_later(m)
        if _hl:
            later_held.append('%s is top %d only as %s' % (desc(m, False), pv.READY_RANK, held_text(_hl)))
        _bh = below_half(m)
        if _bh:
            below_list.append('%s is top %d only as %s' % (desc(m, False), pv.READY_RANK, half_text(_bh)))
        for lg in CAPS:
            for st, rk in chain(m, lg):
                if not st or (rk != 1 and half_out(lg, st, _shd(m))):
                    continue                             # outside pvpoke's top half: no keep there at any rank (named above)
                capreach = CAPS[lg] is not None and pv.maxcp(st, BS) > CAPS[lg] + pv.VIABILITY_MARGIN
                _held = bool(_hl) and any(x[0] == lg and x[1] == st for x in _hl)   # rule 15f: named above
                if capreach and not _held and (close is None or rk < close[0]):
                    close = (rk, m, NAMES[lg], st, CAPS[lg] is None or pv.fits(m, st, CAPS[lg], BS))
                if capreach and rk <= pv.READY_RANK and (CAPS[lg] is None or pv.fits(m, st, CAPS[lg], BS)):
                    if _held:
                        continue                         # rule 15f: a kept copy holds this stage as well or better (above)
                    checks.append('%s is %s #%d as %s (a top-%d spread)' % (desc(m, False), NAMES[lg], rk, st, pv.READY_RANK))
                elif capreach and rk <= pv.READY_RANK:
                    # user 2026-09-30: "Why would I keep any GL and UL pokemon that cant participate?" -- lawful, but say so
                    over_cap.append('%s is %s #%d as %s, but its CP is already over that league cap there, so it can never '
                                    'play it' % (desc(m, False), NAMES[lg], rk, st.replace('_', ' ').title()))
                elif capreach and rk <= CLOSE_CALL and (CAPS[lg] is None or pv.fits(m, st, CAPS[lg], BS)):
                    # a strong spread that is only second-best (a 1/15/14 Raticate GL #21 behind a #20, 2026-09-24):
                    # lawful to release, but he decides -- a Favorite keeps it
                    bk = best_kept.get((lg, st, cls(m)))
                    _txt = '%s (%d/%d/%d) is %s #%d as %s' % (desc(m, False), m['iv_atk'], m['iv_def'], m['iv_sta'], NAMES[lg],
                                                             rk, stg(st))
                    if bk and bk[0] <= rk:
                        close_calls.append(_txt + ' -- your best kept there is #%d, so the better one stays and this one goes.' % bk[0])
                    else:
                        # IT IS THE BETTER ONE (H05-4: "#58 ... your best kept there is #216, so the better one stays and this
                        # one goes" sent the better copy): say the rule that still lets it go, the same order as the notes below
                        if cls(m) == 'shadow' and lg != 'ml' and lg not in keep_config.shadow_leagues():
                            _rule = 'you no longer keep %s shadows' % NAMES[lg]
                            unc_best.add(NAMES[lg])      # the summary below must not say "none beats every copy you keep" over this
                        elif rk > (sfloor if cls(m) == 'shadow' else floor) and (cls(m) == 'shadow' or m['pokemon_id'] not in ROSTER):
                            _rule = '#%d is past your #%d %scut-off' % (rk, sfloor if cls(m) == 'shadow' else floor,
                                                                      'shadow ' if cls(m) == 'shadow' else '')
                        elif cls(m) == 'plain' and _species_best_beats(m, lg):
                            _rule = 'your Best %s %s wins at another stage (one per species)' % (NAMES[lg], species_label(m))
                        elif cls(m) == 'plain' and meta_out(lg, st, rk, m['pokemon_id']):
                            _rule = '%s, outside your top %d' % (meta_txt(lg, st), _BMT)
                        else:
                            _rule = 'of nothing -- ***CHECK: no rule lets it go***'
                        close_calls.append(_txt + ' -- nothing you keep there is better (%s), so it goes only because %s.'
                                           % (('next best kept #%d' % bk[0]) if bk else 'none kept there', _rule))
                if CAPS[lg] is not None and not pv.fits(m, st, CAPS[lg], BS):
                    continue
                if cls(m) == 'shadow' and lg != 'ml' and lg not in keep_config.shadow_leagues():
                    # a league whose shadows he no longer collects (GL since 2026-09-26: "remove the gl shadows") -- a note,
                    # not a CHECK: nothing of that kind is kept by law
                    if rk <= floor:
                        uncollected.append('%s is %s #%d as %s -- you no longer keep %s shadows'
                                           % (desc(m, False), NAMES[lg], rk, stg(st), NAMES[lg]))
                    continue
                # REACHES THE CAP FIRST (LAW 2b, pvp_iv_rule.usable_best): a GL/UL Best is judged at a stage that can reach
                # the cap whenever this copy has one, so a better rank at a stage that cannot is no Best to lose (2026-09-30:
                # a 93% Smoliv printed ***CHECK*** as "best Ultra League Dolliv #14" -- Dolliv tops out at 1,619 CP, and the
                # law judged it as Arboliva, #3262)
                if CAPS[lg] is not None and not capreach and (_ub(m, lg) or (1,))[0] == 0:
                    continue
                bk = best_kept.get((lg, st, cls(m)))
                if bk is None or rk < bk[0]:
                    note = '%s is your best %s %s (#%d%s)' % (desc(m, False), NAMES[lg], stg(st), rk,
                                                               ', next best kept #%d' % bk[0] if bk else '')
                    # A SHADOW is kept by rule 7 only inside pvp.shadow_rank_floor -- legendaries too: the roster's "Best at
                    # any rank" (LAW 2b) is the NON-shadow Best (H09-4, 2026-09-29: caps.rarity_shadow piled shadow Dialgas
                    # at UL #1053 / #1257 and this printed two false ***CHECK*** lines).
                    _sh = cls(m) == 'shadow'
                    if rk > (sfloor if _sh else floor) and (_sh or m['pokemon_id'] not in ROSTER):
                        # ONE LINE PER MON (2026-09-26): the #150 cut turned this into ~110 near-identical lines
                        floor_notes.append((m['uid_hex'], desc(m, False), '%s %s #%d%s%s' % (
                            NAMES[lg], stg(st), rk, ' (next best kept #%d)' % bk[0] if bk else '',
                            (' -- the shadow cut-off is #%d' % sfloor) if _sh and sfloor != floor else '')))
                    elif cls(m) == 'plain' and _species_best_beats(m, lg):
                        # ONE BEST PER SPECIES (LAW 2b), counted at every stage it can reach: a copy that is the best
                        # AS this stage can still lose to the species' Best, which wins as another stage (a 67% Murkrow
                        # GL #272 as Murkrow vs the kept 58% Murkrow, GL #162 as Honchkrow, 2026-09-25). Lawful -- a
                        # note, not a CHECK; a CHECK stays for a copy nothing of its species beats.
                        _sb = _species_best_beats(m, lg)          # cached via _ub: the repeat call is free
                        species_notes.append(note + ' -- but your Best %s %s is the %s (#%d as %s), one per species'
                                             % (NAMES[lg], species_label(m), _sb[0], _sb[1], stg(_sb[2])))
                    elif cls(m) == 'plain' and meta_out(lg, st, rk, m['pokemon_id']):
                        if (m['uid_hex'], desc(m, False)) not in meta_notes:      # lawful since 2026-11-11: a note, not a CHECK
                            meta_notes.append((m['uid_hex'], desc(m, False)))
                    else:
                        checks.append(note)

    out = []
    # ---- WHAT THIS REPORT STANDS ON (H05-7 / H05-8 / H05-10) ----
    # this walk's own time: every row the walk re-read carries it (pogo_pipeline reconcile_db, last_scanned)
    def _iso(s):
        try:
            return _dt.datetime.strptime(s[:19].replace('T', ' '), '%Y-%m-%d %H:%M:%S') if s else None
        except ValueError:
            return None
    _stamp_t = lambda st: _dt.datetime.strptime(st, '%Y-%m-%d_%H%M%S')
    walk_t = _iso(_walk_t)
    # the GAME'S storage numbers, read by THIS walk only when bag_count.json was written within 2 min of it
    try:
        _bc = json.load(open(os.path.join(A, 'bag_count.json'), encoding='utf-8'))
        if not isinstance(_bc, dict):
            _bc = {}
    except Exception:
        _bc = {}
    _bc_t = _iso(_bc.get('ts'))
    # ONE-SIDED (R-B review): the walk writes bag_count.json AFTER it stamps last_scanned (pogo_pipeline reconcile_db), so a
    # file from before the stamp is an earlier walk's; and every number printed as "the game's own count" must have been read
    _bc_ok = bool(_bc_t and walk_t and -5 <= (_bc_t - walk_t).total_seconds() <= 120
                  and all(isinstance(_bc.get(k), int) for k in ('game_count', 'pokemon_only', 'eggs_incubated')))
    try:
        cap = json.load(open(os.path.join(ROOT, 'player_state.json'), encoding='utf-8')).get('max_pokemon_storage')
    except Exception:
        cap = None
    # THIS WALK'S CAP, OR SAY WHOSE (R-B review: H06-6 flagged a stale cap in full_audit's line only -- this block is the
    # one relayed): the walk's cap read is fail-soft and keeps the previous player_state.json, which has no read time
    _cap_note = ''
    if cap:
        try:
            if _walk_t and not ef._walk_fresh(os.path.join(ROOT, 'player_state.json'), 7200, _walk_t):
                _cap_note = ' [storage cap NOT read by this walk -- player_state.json is from %s]' % _dt.datetime.fromtimestamp(
                    os.path.getmtime(os.path.join(ROOT, 'player_state.json'))).strftime('%m-%d %H:%M')
        except Exception as _ce:
            _cap_note = ' [storage cap: age unknown (%s)]' % _ce
    _pushed, _pushed_sha, _dfr = None, None, set()   # the prune step's own read-back of the Transfer tag after the write
    try:
        _sl_txt = open(os.path.join(A, 'last_job_api_sync.log'), encoding='utf-8', errors='replace').read()
        if ('.%s.before_sync' % cur_stamp) in _sl_txt and _sl_txt.startswith('rc=0') and 'ALL TARGETS EXACTLY SYNCED' in _sl_txt:
            # a DEFERRED member (a fresh hatch still flagged isEgg, a buddy): the game ignores the tag write, so it is not in
            # the tag and cannot be released by it -- the rest is confirmed (2026-09-30: an 84% Litten hatch made 71 of 72 read
            # "Do not release yet" although prune's verify said [OK])
            _rb = _transfer_readback(_sl_txt)
            if _rb:
                _pushed, _dfr = _rb[0], {_by.get(norm(u), u) for u in _rb[2]}
            # WHICH bytes were pushed: prune logs the preflight stamp's pile_sha256 prefix of Transfer.txt
            _h = re.search(r'^\s*pile\s+\S*Transfer\.txt\s+([0-9a-f]{16})\.\.\.', _sl_txt, re.M)
            _pushed_sha = _h.group(1) if _h else None
    except OSError:
        pass
    try:
        import hashlib
        _file_sha = hashlib.sha256(open(os.path.join(A, 'tagsets', 'Transfer.txt'), 'rb').read()).hexdigest()[:16]
    except OSError:
        _file_sha = None
    # WHAT THE WALK SAW (H05-7), decided BEFORE the lead line (R-B review: the frozen banner printed several lines below
    # "**Release the N in the Transfer tag.**"). Each walk is named by its OWN re-read time (the rows' last_scanned), the
    # snapshot stamp only when the rows carry none.
    _day = (walk_t or _stamp_t(cur_stamp)).date()
    _fmt = lambda t: t.strftime('%H:%M') if t.date() == _day else t.strftime('%m-%d %H:%M')
    _prev_t = _iso(max((x.get('last_scanned') or '') for x in P.values())) if P else None
    _hm = lambda st: _fmt(_prev_t if (st == prev_stamp and _prev_t) else _stamp_t(st))
    _cur_hm = _fmt(walk_t) if walk_t else _hm(cur_stamp)
    # not `prev_stamp != cur_stamp` (R-B review): that guard could only ever be False on an UNSYNCED walk, and hid the
    # frozen banner exactly there
    _same_bag = not _first and set(P) == set(C) and all(P[u]['cp'] == C[u]['cp'] for u in C)
    _no_new_walk = _same_bag and _prev_t is not None and _prev_t == walk_t   # a sync without a new walk (--skip-crawl)
    _frozen = _same_bag and not _no_new_walk
    # "RELEASE" ONLY FOR THE PILE THAT WAS PUSHED AND READ BACK (R-B review): the same bytes (prune's pile hash), the same
    # count, and a verify that did not fail afterwards (full_audit passes CULL_VERIFY=FAILED to this report)
    _stop = None
    if pile and _pushed is not None:
        _at = _stamp_t(cur_stamp).strftime('%H:%M')
        if _bc_ok and _bc.get('account_verified') is False:
            # pogo_pipeline writes account_verified=False when account_guard could not read / match the trainer: the guard only
            # WARNS then (H06-5), so this pile may have been built from another account's bag (R-B review)
            _stop = 'the account guard could not match the phone\'s trainer to this data set on this walk'
        elif os.environ.get('CULL_VERIFY') == 'FAILED':
            _stop = 'the verify after the %s sync FAILED' % _at
        elif not _pushed_sha:
            _stop = 'the %s sync log does not say which pile file it pushed' % _at
        elif _pushed_sha != _file_sha:
            _stop = ('Transfer.txt is not the file the %s sync pushed (pushed %s..., the file now %s...) -- it was rewritten '
                     'after the push' % (_at, _pushed_sha, _file_sha or '?'))
        elif _dfr - pile_set:
            _stop = 'the sync deferred %d mon(s) that are not in the pile file' % len(_dfr - pile_set)
        elif _pushed + len(_dfr) != len(pile):
            _stop = 'the game read back %d in the tag%s, but %d of the pile file are in this walk' % (
                _pushed, (' (+%d deferred)' % len(_dfr)) if _dfr else '', len(pile))
    if unsynced:
        out.append('**%d in the pile file -- NOT pushed to the phone**: this walk (%s) never reached a sync, so the '
                   'Transfer tag still holds the last synced pile. Do not release from the tag until a cull pushes this one.'
                   % (len(pile), walk_t.strftime('%H:%M')))
    elif pile and _pushed is None:
        # NOT CONFIRMED IS NOT "RELEASE" (H10-3, 2026-09-29): the release line is the one he acts on, irreversibly. Without
        # the game's own read-back of the Transfer tag for THIS walk (a failed / refused push, or a verify that did not
        # pass), the tag on the phone may hold another pile than the vetted file -- so the first line says stop.
        out.append('**Do not release yet -- the Transfer tag was not confirmed for this walk.** %d in the pile file, but '
                   'the sync log has no read-back of the Transfer tag for this walk (the push failed, was refused, or its '
                   'verify did not pass). Re-run the cull.' % len(pile))
    elif pile and _stop:
        out.append('**Do not release yet -- %s.** %d in the pile file; the explanations below are for that file, not '
                   'necessarily for what the tag holds. Re-run the cull.' % (_stop, len(pile)))
    elif pile and _frozen:
        out.append('**Do not release yet if you caught, hatched, evolved, released or powered up anything since %s** -- '
                   'this walk (%s) saw nothing change at all, so it may have read a frozen copy of the game: re-cull first. '
                   'If you did nothing in between, the %d below are the ones in the Transfer tag (the game read back %d '
                   'in the sync that started at %s).' % (_hm(prev_stamp), _cur_hm, len(pile), _pushed, _stamp_t(cur_stamp).strftime('%H:%M')))
    elif pile:
        # (the snapshot is taken when the sync STARTS, ~20-40 s before prune pushes: "after the 17:20 push" was a minute off)
        out.append('**Release the %d in the Transfer tag.** (the game read back %d in the tag in the sync that started at %s)'
                   % (_pushed, _pushed, _stamp_t(cur_stamp).strftime('%H:%M')))
        if _dfr:
            out.append('%s: in the pile file but not in the tag yet -- the game ignores tag writes on a fresh hatch still '
                       'flagged as an egg, or a buddy / gym / showcase mon; a later cull tags %s.' % (
                           ', '.join(sorted('%d%% %s' % (round((C[u]['iv_total'] or 0) / 45 * 100), species_label(C[u])) if u in C else u
                                            for u in _dfr)), 'it' if len(_dfr) == 1 else 'them'))
    else:
        out.append('**Nothing to release** -- the pile is empty.')
    if _bc_ok:
        _used, _eg = _bc['game_count'], _bc.get('eggs_incubated') or 0
        out.append('Bag %d%s%s -- the game\'s own count: %s Pokemon + %d egg%s in incubators%s' % (
            _used, ('/%d' % cap) if cap else '', (' (%d free)' % (cap - _used)) if cap else '',
            _bc.get('pokemon_only'), _eg, '' if _eg == 1 else 's', _cap_note))
        _hatch = [r for r in C.values() if r.get('is_egg') == 1 and r.get('cp')]   # fresh hatches the game still counts as eggs
        if _bc.get('pokemon_only') is not None and _hatch and _bc['pokemon_only'] == len(C) - len(_hatch):
            out.append('(the game\'s count leaves out %d fresh hatch%s still flagged as an egg: %s -- the walk has %d, so the counts match)'
                       % (len(_hatch), '' if len(_hatch) == 1 else 'es', ', '.join('%d%% %s' % (round((r['iv_total'] or 0) / 45 * 100),
                                                                                   species_label(r)) for r in _hatch), len(C)))
        elif _bc.get('pokemon_only') is not None and _bc['pokemon_only'] != len(C):
            out.append('***CHECK: the game counts %s Pokemon but this walk left %d in the bag -- the walk is incomplete, so '
                       'the counts and the pile below are not the whole bag***' % (_bc['pokemon_only'], len(C)))
    else:
        out.append('Bag %d%s%s -- Pokemon only, from this walk\'s rows (the game\'s own storage count was not read with '
                   'this walk, so eggs in incubators are not counted)%s' % (len(C), ('/%d' % cap) if cap else '',
                                                                            (' (%d free at most)' % (cap - len(C))) if cap else '',
                                                                            _cap_note))
    try:                                       # THE ROOM BAR (2026-11-12): said only when it moved in this pass, or cannot hold the room
        _rs = json.load(open(os.path.join(A, 'room_bar.json'), encoding='utf-8'))
        if _bc_ok and _rs.get('bag_ts') == _bc.get('ts'):
            out.extend(room_lines(_rs))
    except Exception:
        pass
    try:                                       # WHAT HE UNTAGS STAYS (2026-11-12): said in the pass that noticed it
        _hs = json.load(open(os.path.join(A, 'hand_kept_step.json'), encoding='utf-8'))
        if _bc_ok and _hs.get('bag_ts') == _bc.get('ts'):
            out.extend(hand_lines([desc(C[u], False) for u in _hs.get('new') or () if u in C], _hs.get('total') or 0))
    except Exception:
        pass
    # (2026-09-26) a fused component is kept as 'fused' and can never be released while held inside its Kyurem
    _fz = [C[u] for u in pile if keep_config.is_fused_component(C[u])]
    if _fz:
        out.append('***CHECK: %d in the pile %s held inside a fused Kyurem (%s) -- kept as fused, never releasable; '
                   'it must not be in the pile***' % (len(_fz), 'is' if len(_fz) == 1 else 'are',
                                                      ', '.join(desc(x, False) for x in _fz)))
    out.append('')
    # THE COUNTS SAY WHAT THEY ARE (H05-7): a diff of two walks -- name both, name the kinds of arrival the walk can prove
    # (H05-5), and say it outright when nothing at all changed: three frozen walks (2026-09-29 05:06 / 05:09 / 05:11 read
    # the stale 04:59 graph) printed "evolved 0, caught 0, released 0" while he caught, hatched and released 46.
    # (each walk's name -- _hm / _cur_hm -- and the frozen verdict are computed above, before the lead line)
    _kinds = collections.Counter(arrived(x) for x in arr if not origin[x['uid_hex']])
    _counts = 'evolved %d, caught %d%s, released or traded away %d' % (
        len(ev), _kinds['caught'], ''.join(', %s %d' % (k, _kinds[k]) for k in ('hatched', 'traded to you') if _kinds[k]),
        len(released))
    if _first:
        _basis = 'first report for this account -- nothing to compare yet'
    elif state.get('walk') == prev_stamp:
        _basis = 'since the last report, walk %s -> %s: %s' % (_hm(prev_stamp), _cur_hm, _counts)
    else:
        _basis = 'since the %s walk (%s) -> %s: %s' % (
            _hm(prev_stamp), ("the last report's walk %s has no snapshot left" % state['walk']) if state.get('walk')
            else 'no earlier report on record', _cur_hm, _counts)
    # A WALK PROVEN FROZEN SAYS SO (H03, 2026-09-29). The identical-bag banner below catches a walk that saw NOTHING new;
    # the snapshot proof also catches a walk that saw SOME catches but missed others made before it walked (2026-09-24
    # 17:33:25 saw 2 new mons and missed Houndour 17:25, Munna, Litten, Yanma 17:31) -- and names the passes whose
    # "tagged / in sync / verified" lines were about stale objects. Plus this walk's own tripwire verdict when not OK.
    try:
        import walk_tripwires as _wt
        _fz = {s: m for s, _w, m in _wt.retro_frozen(last_n=12)}
        if prev_stamp in _fz:
            out.append('***CHECK: the %s walk this report compares against read a FROZEN bag -- it missed %s, made before it '
                       'walked -- so the counts below are measured from stale data, and whatever that pass reported as '
                       'tagged never reached the game***' % (_hm(prev_stamp), ', '.join(nm for _c, nm, _s in _fz[prev_stamp][:5])))
        _fp = next((f for f in reversed(_wt.history()) if f.get('walk_iso') == _walk_t), None)
        if _fp and _fp.get('verdict') not in (None, 'OK'):
            out.append('***CHECK: the freshness verdict of this walk is %s: %s***' % (_fp.get('verdict'), '; '.join(
                '%s %s' % (c, m) for lv, c, m in (_fp.get('findings') or []) if lv != 'INFO')[:300]))
    except Exception as _e:
        out.append('(walk freshness: not checked -- %s)' % _e)
    # DID YOUR COLLECTION GET BETTER? (2026-11-16) -- the five jobs, by his definition: report only, never fails the report
    _jobs_state = None
    try:
        _js = saved.get('jobs') if isinstance(saved.get('jobs'), dict) else {}
        try:                                             # the rules in force: keep_policy's engine stamp (code, game master,
            #                                              pvpoke lists) + keep_config -- less the floor the ROOM BAR moves by
            #                                              itself each pass (full_audit.room_bar_step): that is the cull, not a rule
            import hashlib as _hl
            _cfg = {k: v for k, v in keep_config.CFG.items()
                    if k != '_note' and not (k == 'collection_floor_iv' and keep_config.room_bar())}
            _stamp = [json.load(open(os.path.join(A, 'pile_provenance.json'), encoding='utf-8')).get('engine_sha256'),
                      _hl.sha256(json.dumps(_cfg, sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()]
        except Exception:
            _stamp = None
        _was = _js.get('stamp_prev') if saved.get('walk') == cur_stamp and not unsynced else _js.get('stamp')
        _moved = bool(_stamp and _was and None not in _stamp and None not in _was and list(_was) != _stamp)
        _cn = {norm(u) for u in C}
        _built, _seed = set(_js.get('built') or ()), _js.get('seed')
        _evo = {norm(u) for u, s in origin.items() if s}                    # the copies you evolved this pass
        _series = [x for x in (_js.get('series') or [])       # a record of an earlier version counted other things: not this chart's
                   if isinstance(x, dict) and x.get('v') == JOB_SERIES_V and x.get('walk') != cur_stamp][-JOB_SERIES_MAX:]
        # the record first: a failure in the scoring below never loses this pass's evolutions or the rules in force
        _jobs_state = {'stamp': _stamp or _was, 'stamp_prev': _was, 'seed': _seed,
                       'built': sorted(b for b in _built | _evo if b in _cn), 'series': _series}
        if _seed != 'all':                               # the copies you evolved before this record began, a slice a pass
            _more, _seed = job_seed_built(snaps, _seed or prev_stamp, budget=0.25)
            _built |= _more
            _jobs_state.update(seed=_seed, built=sorted(b for b in _built | _evo if b in _cn))
        if _first or state.get('walk') != prev_stamp:
            # the two piles must belong to the two walks: the first report, or the last report's walk is gone from disk
            out.append('**Did your collection get better?** Not measured this pass: %s.' % (
                'first report for this account' if _first else "the last report's walk is not on disk, so its pile has no walk to pair with"))
        else:
            _jx = job_context(_gm['pokemon'])
            _res = job_pass(P, C, prev_pile, pile_set, origin, _built, _jx, _moved, job_standout(C, origin, pile_set, marks))
            out.extend(job_lines(_res, job_chart(_series), job_namer(P, C, _jx, stg), '%s -> %s' % (_hm(prev_stamp), _cur_hm)))
            _jobs_state['series'] = (_series + [{'walk': cur_stamp, 'v': JOB_SERIES_V, 'n': _res['n'],
                                                 'g': [_res['jobs'][j]['rg'] for j in JOBS],
                                                 'l': [_res['jobs'][j]['rl'] for j in JOBS]}])[-JOB_SERIES_MAX:]
        out.append('')
    except Exception as e:
        out.extend(['(did your collection get better: not computed -- %s: %s)' % (type(e).__name__, e), ''])
    out.append('**What improved** (%s)' % _basis)
    if _same_bag:
        if _no_new_walk:                                 # a sync without a new walk (--skip-crawl): the same rows, not a freeze
            out.append('(no new walk since the last report -- the bag was not re-read, so there is nothing new to count)')
        else:
            out.append('***Nothing in the bag changed between the %s and the %s walk -- not one catch, hatch, evolution, '
                       'release or power-up. If you did any of those in between, this walk read a frozen copy of the game: '
                       'do not act on this report.***' % (_hm(prev_stamp), _cur_hm))
    # ONE LINE PER NEW KEEPER: what it is now, what it holds, and which pile mon it replaced -- the other half of
    # "why each one is in the pile" (user 2026-09-24: "like what improved and why each one was culled....")
    SHOW = dict(LABEL, hundo='hundo', pvp_spread='0-15-15 spread', origin='traded by E+F', favorite='favorite',
                adventure_effect='Adventure Effect', mighty='Mighty', location_card='location card',
                # H05-13: a keeper held ONLY by one of these was skipped as if it "went straight to the pile" -- a new form
                # (dex_only_copy), a Pichu (protected), a GL/UL IV keeper -- and "no new keepers this time" could print
                dex_only_copy=('your last copy of its line' if keep_config.line_pool_all() else 'your last copy of its form'),
                species_min='one of your last %d of its species and form' % keep_config.cap('species_min'),
                pattern_min='one of your last %d of its pattern, color, season or letter' % keep_config.cap('pattern_min'),
                regular_min='one of your last %d regular copies of its species and form' % keep_config.cap('regular_min'),
                align_line='kept for a shadow / purified stage you lack',
                purify='a spare shadow worth purifying',
                protected='keep-every-copy list', gl_iv='GL IV keeper', ul_iv='UL IV keeper',
                # 'not read yet' was false: the ranks are computed and can stay missing for good (keep_policy 1467-1470)
                rank_unknown='missing its PvP ranks', data_incomplete='held for incomplete data',
                fused='held in a fused Kyurem', xxs='XXS')
    def _show(k, x):
        """One keep reason in his words; two of them depend on the mon (2026-11-12): the pattern minimum is a species' own
        number where it has one (Unown: 3), and 'protected' is also a copy he took out of the Transfer tag himself."""
        if k == 'pattern_min':
            import pattern_pools
            return 'one of your last %d of its pattern, color, season or letter' % pattern_pools.min_count(
                pattern_pools.min_group(x['pokemon_id'], x['species_name'], x['form'] or 0))
        if k == 'protected' and x['uid_hex'] in keep_config.hand_kept():
            return 'kept by hand (you took it out of the Transfer tag)'
        return SHOW.get(k, k.replace('_', ' '))

    imp, undecided = [], []
    for x in arr:
        if x['uid_hex'] in pile_set:
            continue                                     # went straight to the pile: it is in the next section
        rs = [_show(k, x) for k in (why.get(x['uid_hex']) or ())]   # EVERY reason it is kept for
        if not rs:
            # neither kept nor piled: the keep reasons are not from this walk (a manual run after an unsynced walk) --
            # never "no new keepers" over it (R-B review)
            undecided.append(desc(x, False))
            continue
        tag, _m = [], marks[x['uid_hex']]                # the facts are new_copy_marks': the five jobs read the same ones
        if _m['hundo']:
            # an EVOLVED hundo is the same hundo at a new stage, not a new one -- only the Pokedex "first" is news
            if not origin[x['uid_hex']]:
                tag.append('new hundo' + (', your first' if first_hundo(x) else ''))
            elif first_hundo(x):
                tag.append('your first hundo %s' % species_label(x))
        elif _m['best']:
            tag.append('new best at its stage')
        for _lg, _st in _m['top1']:
            tag.append(_lg.upper() + ' #1' + ('' if _st == sid(x) else ' as ' + stg(_st)))
        src = origin[x['uid_hex']]
        line = '**%s** (%s)%s: %s' % (desc(x, False), ('just evolved from %s' % species_label(src)) if src else 'just %s' % arrived(x),
                                      (' **%s**' % ', '.join(tag)) if tag else '', ', '.join(rs))
        if replaced.get(x['uid_hex']):
            line += ' -- replaces your %s' % ' and '.join(replaced[x['uid_hex']])
        rank = (0 if replaced.get(x['uid_hex']) else 1, 0 if tag else 1, -(x['iv_total'] or 0))
        imp.append((rank, line))
    imp.sort(key=lambda t: t[0])
    out.extend('- ' + l for _r, l in imp)       # EVERY one, never '+N more' (user 2026-09-26: "dont do this. always print it all out.")
    if undecided:
        out.append('- ***CHECK: %d new arrival%s with no keep decision -- not in policy_reasons.json and not in the pile '
                   '(%s): the keep reasons are not from this walk, so do not act on this report***'
                   % (len(undecided), '' if len(undecided) == 1 else 's', ', '.join(undecided)))
    elif not imp:
        out.append('- no new keepers this time')
    out.append('')
    if pile:
        out.append('**Why each one is in the pile**')
        if still:
            out.extend(still_lines(still))
        if from_pile:
            out.append('You evolved %d from the last pile instead of releasing them:' % len(from_pile))
            out.extend('%d. %s' % (i + 1, l) for i, l in enumerate(from_pile))
        n0 = len(from_pile)
        if lines:
            if still or from_pile:
                out.append('New this pass:')
            out.extend('%d. %s' % (n0 + i + 1, l) for i, l in enumerate(lines))
        if fodder:                                       # every mon still named -- as a table (2026-09-29: "Fix your formatting")
            if not lines and (still or from_pile):
                out.append('New this pass:')
            out.extend(fodder_lines(fodder))
        out.append('')
        out.append('**PvP safety check** (all %d, every league and every stage they can evolve into):' % len(pile))
        if later_held:
            out.append('- top %d only as an evolution you already keep as well or better (your 11-16 yes, %d): %s'
                       % (pv.READY_RANK, len(later_held), '; '.join(later_held)))
        if below_list:
            out.append("- top %d only at stages outside pvpoke's top half (your 11-16 top-half rule, %d): %s"
                       % (pv.READY_RANK, len(below_list), '; '.join(below_list)))
        if checks:
            out.extend('- ***CHECK: %s***' % c for c in checks)
        else:
            out.append('- none %sis a top-%d spread%s%s' % ('else ' if (later_held or below_list) else '', pv.READY_RANK, ' it can still play' if over_cap else '', (' -- closest: %s at %s #%d as %s%s'
                        % (desc(close[1], False), close[2], close[0], stg(close[3]),
                           '' if close[4] else ' (its CP is already over that league cap, so it can never play there)')) if close else ''))
            # a floor note IS a copy that beats every copy kept at that stage (bk is None or rk < bk[0]) -- the summary must
            # not say "none" above lines that say it is your best (H05-4)
            _exc = (["stage bests that lose to their species' Best at another stage"] if species_notes else []) + \
                   (['stage bests past your cut-off'] if floor_notes else []) + \
                   (["stage bests of a species outside pvpoke's top %d" % _BMT] if meta_notes else []) + \
                   (['shadow stage bests in a league you no longer collect (%s)' % ', '.join(sorted(unc_best))] if unc_best else [])
            out.append('- none beats every copy you keep at any stage it could still play' + (
                ', except the %s (below)' % ' and the '.join(_exc) if _exc else ''))
        for n in species_notes + uncollected:
            out.append('- %s' % n)
        _fn = collections.OrderedDict()
        for u, who, what in floor_notes:
            _fn.setdefault((u, who), []).append(what)
        if _fn:
            # ONE LINE, EVERY MON NAMED (2026-09-30, token trim): 13 lines of per-stage ranks on a 39-mon pass were the
            # longest part of the report; the near misses still get their own close-call lines below
            out.append('- past your #%d cut-off, so no Best is kept, though each is your best of its kind at some stage: %s'
                       % (floor, ', '.join(who for u, who in _fn)))
        if meta_notes:
            out.append("- outside pvpoke's top %d of that league, so a spread past #%d is no Best, though each is your best of "
                       'its kind at some stage: %s' % (_BMT, pv.READY_RANK, ', '.join(who for u, who in meta_notes)))
        for n in over_cap:
            out.append('- %s' % n)
        for n in close_calls:
            # user 2026-09-24: "I want whichever is best. Spares are not ok." -- say which one wins, never offer to keep both
            out.append('- close call: %s' % n)
    onward = {}
    try:
        import evolve_targets
        _adv = evolve_targets.advice()
        ww = evolve_targets.lines(_adv)
        onward = {norm(a['uid']): a['onward']['target'] for a in _adv if a.get('onward')}
        if ww:
            out.append('')
            out.append('**Which way to evolve**')
            # STANDING LINES ONCE (2026-09-29, pick 5): a line identical to last report's is a mon he has already been told
            # about (the gated Charcadets sat there for a week) -- name it, do not repeat the instruction.
            _prev_ww = set(state.get('which_way') or [])
            _new = [l for l in ww if l not in _prev_ww]
            _stand = [l for l in ww if l in _prev_ww]
            out.extend('- ' + l for l in _new)
            if _stand:
                out.append('- standing, unchanged (%d): %s' % (len(_stand), '; '.join(_ww_short(l) for l in _stand)))
        targets = {u: (e['fixed'] or list(e['split'] or [])) for u, e in evolve_targets._targets().items()}
    except Exception as e:
        out.append('(which way: not computed -- %s)' % e)
        targets = prev_targets
    # NEW SHINY POKEDEX ENTRIES (2026-11-11, pick "D2"). REPORT ONLY: the tags and holds are the rule's (refresh_evolve_shiny);
    # this lists them every cull while the entry is missing. Never fails the report.
    try:
        _dl = evolve_targets.dex_lines()
        if _dl:
            out.extend(['', '**New shiny Pokédex entries** (%d) -- each evolves into a shiny you have never registered' % len(_dl)])
            out.extend('- ' + l for l in _dl)
    except Exception as e:
        out.append('(new shiny Pokedex entries: not computed -- %s)' % e)
    # SHADOW / PURIFIED STAGES TO FILL (user 2026-11-16: "culling pokeon i dont have all shadow or puriefied evos of. i saved one
    # from the transfer you missed for example"). REPORT ONLY: the keep is the engine's
    # (rules.align_lines, reason 'align_line'); this names, every cull, each spare kept to evolve into a stage of its kind he lacks.
    try:
        if keep_config.rule_enabled('align_lines'):
            import keep_policy as _kpa
            _ag = _kpa.build_evo_graph(_gm, {e['pid'] for e in json.load(open(os.path.join(ROOT, 'pokedex_hundos_live.json')))['entries']},
                                       with_all=True)
            _abag = [x for x in C.values() if not keep_config.is_fused_component(x)]
            _okept = lambda u: bool(set(why.get(u) or ()) - {'align_line'})
            _hk = keep_config.hand_kept()
            _need, _fills, _gaps = _kpa.align_line_picks(_abag, _ag, _okept, _hk)
            _open = {(a, t) for a, t in _gaps}             # missing stages no spare is matched to yet
            _offered = set()

            def _al_line(a, t, u):
                """'58% shadow Poliwhirl -> Politoed (needs a Kings Rock), or Poliwrath': its matched stage first, then every other
                missing stage it can become that no spare holds -- he picks the branch (one copy, one evolution)."""
                s = desc(C[u], False)                       # '41% shadow Poliwhirl'; a purified copy says so too
                s = s.replace('% ', '% purified ', 1) if a == 2 else s
                src = pvid(C[u]['species_name'], C[u]['form'] or 0)
                opts = [t] + sorted(o for o in _kpa.align_targets(C[u], _ag) if (a, o) in _open and o != t)
                _offered.update((a, o) for o in opts)
                return '%s -> %s' % (s, ', or '.join(stg(o) + (' (needs %s)' % g if g else '')
                                                    for o in opts for g in (ef.gate_text(o, src),)))
            _al = [_al_line(a, t, u) for a, t, u in _fills if (u in _need or u in _hk) and u not in pile_set]   # a spare he saved by hand too
            _gaps = [(a, t) for a, t in _gaps if (a, t) not in _offered]
            if _al:
                out.extend(['', '**Shadow / purified stages to fill** (%d) -- kept so you can evolve each into a stage of its kind '
                            'you do not hold yet' % len(_al)])
            elif _gaps:
                out.extend(['', '**Shadow / purified stages you lack** -- no spare in the bag can become them yet'])
            # THE LINES THEMSELVES (2026-12-04, Benny: "Fix everything"). They sat under the elif, where _al is always
            # empty, so every pass that HAD spares printed the heading and nothing below it ("to fill (28)" over an
            # empty section, 12-02 .. 12-04). A spare the last report already named goes into one standing line, like
            # the which-way lines.
            _prev_al = set(state.get('align_fill') or [])
            out.extend('- ' + l for l in _al if l not in _prev_al)
            _st_al = [l for l in _al if l in _prev_al]
            if _st_al:
                out.append('- standing, unchanged (%d): %s' % (len(_st_al), '; '.join(_st_al)))
            if _gaps:
                out.append('- no spare yet for %d more: %s' % (len(_gaps), ', '.join(
                    '%s %s' % ({1: 'shadow', 2: 'purified'}[a], stg(t)) for a, t in _gaps)))
    except Exception as e:
        out.append('(shadow / purified stages: not computed -- %s)' % e)
    # PURIFY FIRST (user 2026-12-04: "please remember to make the most of the ones i catch ... i also have a purified dex to
    # complete but we don't need to neccasily keep them. and also some can be purifield to be advantagoues IVs like PVP or hundos
    # or etc."). REPORT ONLY: the hold is the engine's (rules.purify_first, reason 'purify', the Purify tag); this says, for every
    # copy held, what purifying it gives and what it costs.
    try:
        if keep_config.rule_enabled('purify_first'):
            import keep_policy as _kpp
            import game_opportunities as _gop
            _pg = _kpp.build_evo_graph(_gm, {e['pid'] for e in json.load(open(os.path.join(ROOT, 'pokedex_hundos_live.json')))['entries']},
                                       with_all=True)
            _pk = _kpp.purify_now(list(C.values()), lambda u: bool(set(why.get(u) or ()) - {'purify'}), _pg,
                                  {p['speciesId']: p.get('baseStats', {}) for p in _gm['pokemon']})
            _pl = purify_lines({u: v for u, v in _pk.items() if u not in pile_set}, C, desc, stg,
                               lambda pid: _gop._prices().get(pid, {}).get('purify', (None, None)),
                               lambda t, u: ef.gate_text(t, pvid(C[u]['species_name'], C[u]['form'] or 0)))
            if _pl:
                out.extend(['', '**Purify these first** (%d) -- each is a spare shadow in your Purify tag, worth more purified '
                            'than released' % len(_pl)])
                out.extend('- ' + l for l in _pl)
    except Exception as e:
        out.append('(purify first: not computed -- %s)' % e)
    # A STOP STAYS A STOP (2026-11-04 review of the 11-03 ask). REPORT ONLY: no tag, keep reason or pile decision reads it, and
    # it never fails the report. A copy that evolved INTO the stage the last report named for it and is now advised to evolve
    # AGAIN. ladder_history cannot see it (engine promises only; an evolution gives the copy a new uid). 10-23..11-04: 22 such
    # flips, all shiny upgrades or showcase picks; two shiny costume Greninjas evolved on flipped advice were piled 11-03 19:56.
    try:
        _now_t = {norm(_u): _t for _u, _t in targets.items()}
        _flip = []
        for _u, _src in sorted(origin.items()):
            _meant = prev_targets.get(norm(_src['uid_hex'])) if _src else None
            _nt = _now_t.get(norm(_u))
            if _meant and _nt and any(sid(C[_u]).startswith(t.split('_')[0]) for t in _meant):
                if set(_nt) == {prev_onward.get(norm(_src['uid_hex']))}:
                    continue                    # the last report's line said it may go on there (2026-11-15): no news
                _flip.append('%s (last report: %s -> now %s)' % (desc(C[_u], False), ' / '.join(stg(t) for t in _meant),
                                                            ' / '.join(stg(t) for t in _nt)))
        if _flip:
            if not ('ww' in dir() and ww):
                out.extend(['', '**Which way to evolve**'])
            out.append('- EVOLVE AGAIN (%d): it evolved into the stage the last report named, and this one says evolve again '
                       '-- it evolved as told, only the advice changed: %s' % (len(_flip), '; '.join(_flip)))
    except Exception as e:
        out.append('(stop check: not computed -- %s)' % e)
    # POWER UP COSTS (2026-09-30, Benny: "yes" to the game master's exact prices). REPORT ONLY: it reads the tag files and the walk's
    # balances and writes nothing -- no keep reason, no tag and no pile decision depends on it. Never fails the report.
    try:
        _pu = power_up_block(C, pile_set, why, lambda u: desc(C[u], False))
        if _pu:
            out.append('')
            out.extend(_pu)
    except Exception as e:
        out.append('(power up costs: not computed -- %s)' % e)
    print('\n'.join(l for l in out if l is not None))
    if unsynced:
        # an unsynced walk has no before_sync snapshot: remembering it under cur_stamp would pair THIS pile and these
        # reasons with ANOTHER walk's rows, and the next report would count from the wrong bag (H05-10)
        print('(this walk never reached a sync -- nothing remembered; the next report still counts from the %s walk)'
              % _hm(prev_stamp))
    elif '--dry-run' not in sys.argv:
        # 'which_way' and 'dex_hundos' ride along in 'prev' too: a RE-PRINT of this walk compares against what this report
        # compared against, and it said "standing, unchanged" from which_way (H05-9: the re-print re-announced them all)
        json.dump({'walk': cur_stamp, 'pile': pile, 'reasons': why, 'targets': {norm(u): v for u, v in targets.items()},
                   'which_way': (ww if 'ww' in dir() else []), 'onward': onward,
                   'align_fill': (_al if '_al' in dir() else []),
                   'dex_hundos': sorted(_dexh_now) if _dexh_now is not None else None,
                   'prev': {k: state.get(k) for k in ('walk', 'pile', 'reasons', 'targets', 'which_way', 'onward', 'dex_hundos',
                                                            'align_fill')},
                   'jobs': _jobs_state if _jobs_state is not None else saved.get('jobs')},
                  open(STATE, 'w', encoding='utf-8'))
    return 0


def room_lines(st, gmax=None):
    """The room bar's lines for the report, from full_audit.room_bar_step's record of this pass: said only when the bar
    moved, or when it stands at its ceiling with the room still short (user 2026-11-12, pick "A")."""
    pc = lambda iv: round(iv * 100 / 45)
    out, a, b = [], st.get('from'), st.get('to')
    if gmax is None:                           # Gigantamax is off limits for the bar (2026-11-12): the line must stay true for it
        import keep_config
        gmax = keep_config.rule_enabled('room_bar_skips_gigantamax')
    _g = (' Gigantamax copies stay at %d%%.' % pc(st['lo'])) if gmax else ''
    if a is not None and b is not None and b > a:
        out.append('Room: spare copies now need %d%% (was %d%%) -- %d free once this pile is released. The bar rises by itself '
                   'while that is under %d, and rests at %d%% when there is room.' % (pc(b), pc(a), st['free'], st['free_min'], pc(st['lo'])) + _g)
    elif a is not None and b is not None and b < a:
        out.append('Room: spare copies now need %d%% (was %d%%) -- %d free once this pile is released, so the bar came down one step.%s'
                   % (pc(b), pc(a), st['free'], _g))
    _pick = 'a higher ceiling, or a cut somewhere else' if st['hi'] < 45 else 'a cut somewhere else, or more storage'
    if st.get('short') and st.get('short_since') and st['short_since'] != st.get('bag_ts'):
        # the same short spell as an earlier pass: said, not asked again (2026-11-17: the bold question stood in 34 reports in a row)
        out.append('Room: still short since %s -- the bar is at its %d%% ceiling and %d will be free once this pile is released '
                   '(it wants %d). Still your pick: %s.' % (str(st['short_since'])[5:16], pc(st['hi']), st['free'], st['free_min'], _pick))
    elif st.get('short'):
        out.append('**ROOM SHORT:** the spare-copy bar is at its %d%% ceiling and only %d will be free once this pile is released '
                   '(under %d). Your pick: %s.' % (pc(st['hi']), st['free'], st['free_min'], _pick))
    return out



def hand_lines(names, total):
    """The line for the copies he took out of the Transfer tag himself: said once, in the pass that noticed them."""
    if not names:
        return []
    return ['You took %d out of the Transfer tag by hand: %s kept from now on (tag Never Cull; %d kept by hand in all) -- %s'
            % (len(names), 'it stays' if len(names) == 1 else 'they stay', total, ', '.join(names))]


def still_lines(still):
    """The mons still in the pile from the last report: one table row per kind with its IVs, never a comma wall (2026-09-29).
    still = [(description, why it is in the pile NOW)] -- the verdict of THIS pass, never "same reasons as before": a rule
    change (the XXL trim, a new cut-off) can keep a mon in the pile for a DIFFERENT reason (H05-11). 2026-11-15: the table
    had no reason at all, so three Meltan he left in the tag read as unexplained."""
    g = collections.OrderedDict()
    for d, w in still:
        m = re.match(r'^(\d+)% (.+)$', d)
        g.setdefault((m.group(2) if m else d, w), []).extend([int(m.group(1))] if m else [])
    out = ['Still here from last time: %d mon%s, in the last pile too and not released yet.' % (len(still), '' if len(still) == 1 else 's'), '',
           '| In the pile | IVs | Why |', '|---|---|---|']
    out += ['| %s | %s | %s |' % (k, ', '.join('%d%%' % v for v in sorted(ivs, reverse=True)) or '-', w.replace('|', '/'))
            for (k, w), ivs in g.items()]
    return out + ['']                   # a table swallows the next line unless a blank line ends it


def fodder_lines(fodder):
    """The just-caught fodder block: a count of MONS, then one table row per kind -- never a run-on line (2026-09-29)."""
    n = sum(len(ivs) for _, ivs, _ in fodder)
    who = lambda kind, ivs: ('%d%% %s' % (ivs[0], kind)) if len(ivs) == 1 else '%s x%d (%s)' % (kind, len(ivs), ', '.join('%d%%' % v for v in ivs))
    if len(fodder) == 1:
        kind, ivs, k = fodder[0]
        return ['', 'Just-caught fodder (%d), below what you keep: **%s** -- you keep %s.' % (n, who(kind, ivs), k)]
    out = ['', 'Just-caught fodder: %d mon%s, each below what you keep.' % (n, '' if n == 1 else 's'), '', '| In the pile | You keep instead |', '|---|---|']
    out += ['| %s | %s |' % (who(kind, ivs), k.replace('|', '/')) for kind, ivs, k in fodder]
    return out


POWER_UP_LINES = 12          # mons that get a full line; any beyond are still NAMED, in one short line (never a "+N more")


def _power_up_verdict(e, brief=False):
    """'doable now' / 'doable after exchanging N candy for M XL (if the game allows the exchange)' / 'short X' ... (status: see
    game_opportunities.power_up_plan). brief = the short form for the one-line list of the mons past POWER_UP_LINES."""
    f = lambda v: '{:,}'.format(v)
    need, sh, st = e.get('need'), e.get('short') or {}, e['status']
    if not need:
        return 'no price' if brief else 'no price for it (the game master tables, its candy family or its levels are unknown)'
    if st == 'now':
        return 'doable now'
    if st == 'exchange':
        return ('doable after exchanging %s candy' % f(e['swap'])) if brief else (
            'doable after exchanging %s candy for %s XL (if the game allows the exchange)' % (f(e['swap']), f(sh['xl'])))
    if st == 'short':
        v = 'short ' + ' + '.join(p for p in ('%s dust' % f(sh['dust']) if sh.get('dust') else '', '%s candy' % f(sh['candy']) if sh.get('candy') else '',
                                              '%s XL' % f(sh['xl']) if sh.get('xl') else '') if p)
        if not brief and sh.get('xl') and e.get('swap') and not sh.get('dust') and not sh.get('candy'):
            v += ' (swapping candy for it would take %s; %s to spare)' % (f(e['swap']), f(max(e['spare'] or 0, 0)))
        return v
    if st == 'level':
        return ('above your trainer-level cap (L%g)' % e['cap']) if not brief else 'above your trainer-level cap'
    return 'a balance it needs was not read this walk' if not brief else 'balance not read'


def _power_up_line(e, name):
    """One mon of the Power Up block: what it costs, what the family holds of it, and the verdict."""
    f = lambda v: '{:,}'.format(v)
    lvl = lambda v: ('L%g' % v) if isinstance(v, (int, float)) else 'L?'
    need, have = e.get('need'), e.get('have') or {}
    head = '%s: %s -> %s' % (name(e['uid']), lvl(e.get('lv')), lvl(e.get('target')))
    if not need:
        return '%s: %s' % (head, _power_up_verdict(e))
    price = ' + '.join(p for p in ('%s dust' % f(need['dust']), '%s candy' % f(need['candy']) if need['candy'] else '',
                                   '%s XL' % f(need['xl']) if need['xl'] else '') if p)
    hold = ' + '.join(p for p in ('%s candy' % f(have['candy']) if need['candy'] and have.get('candy') is not None else '',
                                  '%s XL' % f(have['xl']) if need['xl'] and have.get('xl') is not None else '') if p)
    # APPROXIMATE for a shadow / purified mon (2026-09-30, review of #27): the game master gives the x1.2 / x0.9 multipliers but not
    # how the game rounds them per step (_up rounds every step UP: shadow L40->50 = 360 XL here, 355-352 by other roundings)
    apx = {1: ' (approx.: shadow x1.2, the rounding is not checked in game)',
           2: ' (approx.: purified x0.9, the rounding is not checked in game)'}.get(e.get('align'), '')
    return '%s: %s%s%s -- %s' % (head, price, apx, (' (you hold %s)' % hold) if hold else '', _power_up_verdict(e))


def power_up_lines(plan, name, tags):
    """The Power Up block (2026-09-30, Benny: "yes" to the game master's exact prices): one line per mon a Power Up tag holds, best
    news first -- what it costs, what its family holds, 'doable now' / 'doable after exchanging N candy' / 'short X' -- and a total.
    REPORT ONLY: nothing here is a keep reason, a tag or a pile decision. `plan` = game_opportunities.power_up_plan's list, `name(uid)`
    a mon as this report names it, `tags` = {'gl': tag name, 'ul': tag name}. The first POWER_UP_LINES get a full line; any beyond
    that are still ALL named, with a short verdict, in one line -- Benny's rule is that no list in this report ends in "+N more"
    (2026-09-26: "dont do this. always print it all out."). [] when the tags hold no one."""
    if not plan:
        return []
    f = lambda v: '{:,}'.format(v)
    out, shown, rest = [], plan[:POWER_UP_LINES], plan[POWER_UP_LINES:]
    for lg in ('gl', 'ul'):
        mine = [e for e in shown if e['league'] == lg]
        if mine:
            out.append('**%s**%s' % (tags[lg], '' if out else " (report only -- nothing here changes what you keep; the game master's prices "
                                                                "against this walk's balances)"))
            out.extend('- ' + _power_up_line(e, name) for e in mine)
    if rest:
        out.append('- and the other %d, in short: %s' % (len(rest), '; '.join('%s -- %s' % (name(e['uid']), _power_up_verdict(e, brief=True)) for e in rest)))
    priced = [e for e in plan if e.get('need')]
    tot = {k: sum(e['need'][k] for e in priced) for k in ('dust', 'candy', 'xl')}
    held = next((e['have']['dust'] for e in plan if e.get('have') and e['have'].get('dust') is not None), None)
    cnt = collections.Counter(e['status'] for e in plan)
    said = ', '.join(t for t in ('%d doable now' % cnt['now'] if cnt['now'] else '',
                                 '%d after exchanging candy' % cnt['exchange'] if cnt['exchange'] else '',
                                 '%d short' % cnt['short'] if cnt['short'] else '', '%d above your trainer-level cap' % cnt['level'] if cnt['level'] else '',
                                 '%d not read this walk' % cnt['unread'] if cnt['unread'] else '', '%d without a price' % cnt['unknown'] if cnt['unknown'] else '') if t)
    # every line is judged on its own: two doable mons of ONE family draw on the same candy and XL candy, so say so
    byfam = collections.defaultdict(list)
    for e in plan:
        if e.get('need') and e.get('family') is not None and e['status'] in ('now', 'exchange'):
            byfam[e['family']].append(name(e['uid']))
    clash = [n for v in byfam.values() if len(v) > 1 for n in v]
    # ... and they all draw on ONE stardust balance (2026-11-10: "2 doable now" needed 595,000 of the 355,249 held)
    doable = [e['need']['dust'] for e in priced if e['status'] in ('now', 'exchange')]
    if held is not None and len(doable) > 1 and sum(doable) > held:
        said += '; the %d doable ones need %s dust together, so not all of them at once' % (len(doable), f(sum(doable)))
    out.append('Total for all %d: %s dust (%s), %s candy, %s XL -- %s%s' % (
        len(plan), f(tot['dust']), ('you hold %s' % f(held)) if held is not None else 'stardust not read this walk', f(tot['candy']), f(tot['xl']), said,
        ('; %s come from one family and share its candy, so they are not all doable together' % ', '.join(clash)) if clash else ''))
    return out


def power_up_block(C, pile_set, why, name):
    """The report's Power Up block for this walk: the members of the Power Up tags (the tag FILES -- what the game shows), each with
    granular_tags.power_ups' own (level now, best level), priced by game_opportunities against this walk's balances. [] when both
    tags are empty. C = {uid: bag row}, pile_set = the Transfer uids, why = policy_reasons.json, name(uid) = how the report names a mon."""
    import granular_tags, game_opportunities
    by = {norm(u): u for u in C}
    tags = {'gl': granular_tags.POWER_UP_GL, 'ul': granular_tags.POWER_UP_UL}
    mem = {}
    for lg, tag in tags.items():
        try:
            mem[lg] = [by[norm(u)] for u in open(os.path.join(A, 'tagsets', granular_tags.filename(tag)), encoding='utf-8').read().split()
                       if norm(u) in by]
        except OSError:
            mem[lg] = []
    if not any(mem.values()):
        return []
    _sets, detail = granular_tags.power_ups([r for u, r in C.items() if u not in pile_set], why)
    items = [(u, lg, *(detail.get((u, lg)) or (None, None))) for lg in ('gl', 'ul') for u in mem[lg]]
    return power_up_lines(game_opportunities.power_up_plan(items, C), name, tags)


# ---- DID YOUR COLLECTION GET BETTER? (user 2026-11-16: "After every cull, tell me whether my collection actually got better --
# by my definition, not the tool's counters ... one line per job my Pokemon hold (battlers, trophies, Pokedex, trade stock,
# projects): what changed, what caused it (my catch / evolve / power-up, the cull's releases, or a rule change), and whether it
# is real or noise. A pass where nothing real changed says so in one line.") REPORT ONLY: it reads the two walks and the two
# piles this report already holds, plus the engine stamp keep_policy wrote, and writes nothing but its own record in
# last_report.json ('jobs'). No keep reason, tag or pile decision depends on it.
# A job turns a kept set into ITEMS {key: quality}. Two kept sets are compared item by item: a key only in the new set is
# gained, only in the old one lost, a higher quality up, a lower one down. So a swap of equal copies or a label move changes
# nothing; a better copy raises a quality; a lost copy loses an item. Battlers count tier steps (#1 = 3, #2-5 = 2, #6-25 = 1),
# every other job one per item. The definitions, his words and actions behind each, and the backtest: PR "bag value line".
# REAL OR NOT (2026-11-17, replaces the first version's XmR chart over a job's whole change: its phase-1 cleaning threw away up
# to 16% of the passes, called a loss seen in 12 of 73 passes "normal none", and once an account's own passes took over it
# fired on 43% of them, e.g. "Pokedex +1: real (gained 1, normal up to 0)"; and a batch of his own evolutions was either
# hidden or flagged by a fluke). A job's change is real when
#   * YOU did it -- a power-up, an evolution, a trade, a release moved an item of it: a deliberate act is never noise, also
#     when its gains and losses cancel (a trophy evolved into the next stage is one item lost, one gained);
#   * A STANDOUT CATCH did it (2026-11-18, his "yes" to: "should a standout catch make the verdict say Yes? Standout means a
#     new hundo, a new shiny, a new PvP #1, or a new best at its stage. Ordinary catches would stay routine") -- the facts
#     behind the bold marks of What improved (new_copy_marks), so the verdict and that section cannot disagree; one that only
#     copies what you hold (a second shiny of a look, a second hundo) changes no job: the answer stays, a sentence says so;
#   * A RULE CHANGE did it;
#   * ROUTINE catching and culling (the other catches, the cull's pile, re-read data) moved it more than a control chart allows for a
#     pass of that size. The chart is a Laney u'-chart: the routine gains (and losses) per copy that arrived or changed, so a
#     5-minute pass and an overnight one are judged alike; its spread is never tighter than a plain count's.
JOBS = ('battlers', 'trophies', 'pokedex', 'trade', 'projects')
JOB_NAME = {'battlers': 'Battlers', 'trophies': 'Trophies', 'pokedex': 'Pokedex', 'trade': 'Trade stock', 'projects': 'Projects'}
# the order of the steps: his actions first (power-ups, evolutions, the catches that stand out -- before the other catches, so
# the credit for what they move is theirs --, the other catches, the copies that ARRIVED already built -- a trade, a catch he
# powered up before the walk --, his releases of kept copies), then the cull's pile as the rules of the LAST report would have
# built it, then the rule change (the same as replaying the old rules on the new bag)
JOB_STEPS = (('reread', 're-read data'), ('power-up', 'your power-ups'), ('evolve', 'your evolutions'),
             ('standout', 'your standout catches'), ('catch', 'your catches'), ('build', 'your trades and new builds'),
             ('release', 'your releases'), ('cull', "the cull's pile"), ('rule', 'a rule or ranking change'))     # (2026-12-04) a pvpoke re-rank moves copies the same way
JOB_YOURS, JOB_ROUTINE = ('power-up', 'evolve', 'build', 'release'), ('reread', 'catch', 'cull')
# the routine chart's memory before an account has JOB_SERIES_MIN passes of its own: the backtest's 119 recorded passes with a
# size, 10-29 -> 11-16 -- the copies that arrived or changed in them, each job's routine (gains, losses) summed over them, and
# each side's sigma_z. An account's own passes are added to these, and replace them at JOB_SERIES_MIN (the last JOB_SERIES_MAX
# count). Re-measured 2026-11-18 without the standout catches, which are no longer routine: they had been 98 of the 144
# Trophies gains, 78 of the 130 Pokedex ones, 81 of the 569 Trade stock ones and 28 of the 122 Battlers ones.
JOB_SEED_N = 4402
JOB_SEED_X = {'battlers': (94, 1), 'trophies': (46, 0), 'pokedex': (52, 3), 'trade': (488, 135), 'projects': (2, 64)}
JOB_SEED_SZ = {'battlers': (1.0, 1.0), 'trophies': (1.0, 1.0), 'pokedex': (1.0, 1.0), 'trade': (1.27, 1.0), 'projects': (1.0, 1.0)}
JOB_SERIES_MIN, JOB_SERIES_MAX, JOB_SIGMA_MIN = 100, 500, 20
JOB_SERIES_V = 2                                         # 1 (no 'v') counted the standout catches as routine: not this chart's
# what a power-up, a second move, a purification, a trade, a buddy walk or an evolution moves: a row that keeps all of these is
# a copy you did not touch
JOB_TOUCH = ('pokemon_id', 'form', 'fresh_form', 'level', 'cp', 'move1', 'move2', 'move3', 'fresh_alignment', 'is_lucky',
             'fresh_shiny', 'fresh_costume', 'is_traded', 'buddy_km_walked', 'mega_Points', 'is_powered_up')
# every column a job reads (here, in pvp_iv_rule.fits / true_level and in size_line.showcase_points): a copy whose row keeps them
# all is measured on its old row (the same answer, computed once); between two walks an untouched copy changes only its scan
# time, its raw proto bytes and its tags (measured 2026-11-16 over 45,513 copy pairs)
JOB_COLS = JOB_TOUCH + ('species_name', 'iv_atk', 'iv_def', 'iv_sta', 'iv_total', 'cp_multiplier', 'additional_cpm', 'gender',
                        'fresh_bread_mode', 'fresh_loc_card_enum', 'fresh_natural_art_bg', 'fresh_is_strong', 'is_component',
                        'pokemon_size_category', 'size_enum', 'height_m', 'weight_kg', 'gl_chain_ranks', 'ul_chain_ranks',
                        'ml_chain_ranks', 'gl_rank', 'ul_rank', 'ml_rank', 'gl_stage', 'ul_stage', 'ml_stage')
_JX = None


def _job_move_name(name):
    """a move as pvpoke spells an elite move: no _FAST suffix, one name per multi-type family (detect_legacy's own rules:
    the walk says COUNTER_FAST / HIDDEN_POWER_FAST / TECHNO_BLAST_WATER, pvpoke COUNTER / HIDDEN_POWER_FIRE / TECHNO_BLAST_DOUSE)"""
    import detect_legacy
    name = str(name or '')
    return detect_legacy.canon_move(name[:-5] if name.endswith('_FAST') else name)


def job_context(gm=None):
    """What the five jobs read, loaded once: pvpoke's game master (base stats, families, legacy moves, dex numbers; `gm` = its
    'pokemon' list when the caller has it already), its GL / UL / ML lists, the form names (a '<Species>Normal' form is the
    plain one), the move names, the species whose gender is a look, and the legendary / mythical / Ultra Beast / Paradox roster."""
    global _JX
    if _JX is None:
        import types, cpm_table, size_line, keep_config, pvp_iv_rule as pv
        from references import LEGENDARY_IDS, MYTHICAL_IDS, ULTRA_BEAST_IDS, PARADOX_IDS
        import detect_legacy
        ld = lambda *p: json.load(open(os.path.join(ROOT, *p), encoding='utf-8'))
        gm = gm if gm is not None else ld('pvpoke_gamemaster.json')['pokemon']
        _never = frozenset(detect_legacy.NEVER_LEGACY)       # Return / Frustration are never legacy (his 11-03 fix)
        bs = {q['speciesId']: q.get('baseStats', {}) for q in gm}
        lists = {}
        for lg, cap in (('gl', 1500), ('ul', 2500), ('ml', 10000)):
            try:
                ok = sorted((x for x in ld('system', 'analysis', 'pvpoke_rankings', 'rankings-%d.json' % cap)
                             if isinstance(x.get('score'), (int, float))), key=lambda x: -x['score'])
            except (OSError, ValueError):
                ok = []                                  # no list: no slot in that league on EITHER walk -- no false change
            ids = [x['speciesId'] for x in ok]
            lists[lg] = (frozenset(ids[:len(ids) // 2]), frozenset(ids), frozenset(ids[:300]))
        try:
            mv = {int(k): _job_move_name(v) for k, v in ld('move_id_to_name.json').items()}
        except (OSError, ValueError):
            mv = {}
        try:
            gv = ld('gender_variants.json')
            glook = {int(k) for k in (gv.get('pids') if isinstance(gv, dict) else gv)}
        except (OSError, ValueError, TypeError, AttributeError):
            glook = set()
        _JX = types.SimpleNamespace(
            bs=bs, lists=lists, moves=mv, gender_look=glook, dex={q['speciesId']: q.get('dex') for q in gm},
            family={q['speciesId']: (q.get('family') or {}).get('id') or q['speciesId'] for q in gm},
            elite={q['speciesId']: frozenset(_job_move_name(x) for x in (q.get('eliteMoves') or ())) - _never for q in gm},
            normal={int(k) for k, v in ld('form_enum.json').items() if str(v).lower().endswith('normal')},
            roster=LEGENDARY_IDS | MYTHICAL_IDS | ULTRA_BEAST_IDS | PARADOX_IDS, mythical=frozenset(MYTHICAL_IDS),
            pvid=pv.pvid, chain=pv.chain_stage_ranks, maxcp=lambda st: pv.maxcp(st, bs),
            fits=lambda r, st, cap: pv.fits(r, st, cap, bs), margin=pv.VIABILITY_MARGIN, cpm=cpm_table.CPM,
            caps=(cpm_table.LL_CAP, cpm_table.GL_CAP, cpm_table.UL_CAP), l50=cpm_table.LEVEL_50_IDX,
            points=size_line.showcase_points,
            # the everyday showcase cut-off the XXL keep uses (keep_config showcase_weights, 1,075 since 2026-11-28)
            xxl_bar=max(keep_config.showcase_weights()['min_points'], keep_config.showcase_weights()['cutoff_points']))
    return _JX


def _job_kind(r, X):
    f = r['fresh_form'] or r['form'] or 0
    return (r['pokemon_id'], 0 if f in X.normal else f)


def _job_look(r, X):
    return _job_kind(r, X) + (bool(r['fresh_shiny']), r['fresh_alignment'] or 0, r.get('fresh_costume') or 0,
                              r.get('fresh_bread_mode') or 0, r.get('fresh_loc_card_enum') or 0, r.get('fresh_natural_art_bg') or 0,
                              (r['gender'] or 0) if r['pokemon_id'] in X.gender_look else 0)


def _job_chain(r, lg, X):
    ch = X.chain(r, lg)
    if not ch and r.get(lg + '_rank') is not None:
        ch = [(r.get(lg + '_stage'), r.get(lg + '_rank'))]
    return [(s, k) for s, k in ch if s and k is not None]


def _job_band(r, own, X):
    """the league a hundo is BUILT for: CP at or under that cap where the next half level would pass it, or level 50 = ML"""
    b = X.bs.get(own)
    if not b or not r['cp'] or r['level'] is None:
        return None
    i = int(round((r['level'] - 1) * 2))
    if i >= min(X.l50, len(X.cpm) - 1):
        return 'ML'
    m = X.cpm[min(i + 1, len(X.cpm) - 1)]
    nxt = int(((b['atk'] + 15) * (b['def'] + 15) ** 0.5 * (b['hp'] + 15) ** 0.5 * m * m) / 10)
    return next((lg for lg, cap in zip(('LC', 'GL', 'UL'), X.caps) if r['cp'] <= cap < nxt), None)


def _job_invest(r):
    """a copy you put something into: powered up, a second move, purified, traded to you, buddy-walked or mega-evolved"""
    return bool(r['is_powered_up'] or (r['move3'] or 0) or r['fresh_alignment'] == 2 or r['is_traded']
                or (r.get('buddy_km_walked') or 0) > 0 or (r.get('mega_Points') or 0) > 0)


def _job_contrib(r, X):
    """What ONE copy gives the five jobs before pooling, or None for a copy held inside a fused Kyurem (no job of its own)."""
    if r.get('is_component'):
        return None
    ivs, tot = (r['iv_atk'], r['iv_def'], r['iv_sta']), r['iv_total'] or 0
    sh = 1 if r['fresh_alignment'] == 1 else 0
    own = X.pvid(r['species_name'], r['form'] or 0)
    k, lk = _job_kind(r, X), _job_look(r, X)
    mx = []
    slot = lambda st, lg: st + '_shadow' if sh and (st + '_shadow') in X.lists[lg][1] else st
    cap = {'gl': X.caps[1], 'ul': X.caps[2], 'ml': None}
    plays = lambda st, lg: cap[lg] is None or (X.maxcp(st) > cap[lg] + X.margin and X.fits(r, st, cap[lg]))
    # 1. Battlers: a (league, stage) slot at its best tier -- #1-5 only at a stage in the top half of pvpoke's list (11-16),
    #    #6-25 at a stage in its top 300 (11-11 "P2") -- for a copy that can play there; READY = its own stage, in the league's
    #    band, with a second charged move
    for lg in ('gl', 'ul', 'ml'):
        for st, rk in _job_chain(r, lg, X):
            if rk > 25:
                continue
            ss = slot(st, lg)
            if not (ss in X.lists[lg][0] if rk <= 5 else ss in X.lists[lg][2]) or not plays(st, lg):
                continue
            mx.append(('battlers', ('slot', lg, ss), 3 if rk == 1 else 2 if rk <= 5 else 1))
            if st == own and (r['move3'] or 0) and ((cap[lg] and cap[lg] - 100 <= (r['cp'] or 0) <= cap[lg])   # his 1400 / 2400
                                                     or (lg == 'ml' and (r['level'] or 0) >= 40)):
                mx.append(('battlers', ('ready', lg, ss), 1))
    # 2. Trophies: one item per look / kind / slot -- a second copy of the same thing adds nothing
    if ivs == (15, 15, 15):
        mx.append(('trophies', ('hundo',) + lk, 1))
    elif ivs == (0, 0, 0):
        mx.append(('trophies', ('nundo',) + lk, 1))
    elif ivs == (0, 15, 15):
        mx.append(('trophies', ('0-15-15',) + k, 1))
    for lg in ('gl', 'ul'):
        for st, rk in _job_chain(r, lg, X):
            if rk == 1 and plays(st, lg):
                mx.append(('trophies', ('#1', lg, slot(st, lg)), 1))
    if r['fresh_shiny']:
        mx.append(('trophies', ('shiny',) + lk, tot))
    if r['is_lucky']:
        mx.append(('trophies', ('lucky',) + k, 1))
    if r['fresh_is_strong']:
        mx.append(('trophies', ('mighty',) + k, 1))
    if r['pokemon_id'] in X.roster:
        mx.append(('trophies', ('legend',) + k + (bool(r['fresh_shiny']), r['fresh_alignment'] or 0), tot))
    if (r.get('pokemon_size_category') if r.get('pokemon_size_category') is not None else r.get('size_enum')) == 5:
        try:
            p = X.points(r)                              # the copy AS IT IS: a projection scored 49 points over the real one
        except Exception:
            p = None
        if p is not None and p >= X.xxl_bar:             # one showcase entry per evolution line (11-11 "X1" / "X3")
            mx.append(('trophies', ('xxl', X.family.get(own, own)), p))
    el = X.elite.get(own)
    if el and any(X.moves.get(m) in el for m in (r['move1'], r['move2'], r['move3']) if m):
        mx.append(('trophies', ('legacy', r['pokemon_id']), 1))
    # 3. Pokedex: what you hold, and the best one for you
    mx += [('pokedex', ('kind',) + k, 1), ('pokedex', ('look',) + lk, 1), ('pokedex', ('best',) + k, tot)]
    if r['fresh_alignment'] in (1, 2):
        mx.append(('pokedex', ('align',) + k + (r['fresh_alignment'],), 1))
    # 5. Projects: a hundo at the top of a league band fills that band (whoever holds it); every copy you put something into is
    #    a build of its own -- so a plain duplicate never counts and a copy you built never leaves for free, whatever the uids
    bd = _job_band(r, own, X) if ivs == (15, 15, 15) else None
    return {'max': mx, 'kind': k, 'look': lk, 'iv': tot, 'cp': r['cp'] or 0, 'hundo': ivs == (15, 15, 15), 'nuid': norm(r['uid_hex']),
            'band': ('band', own, bd) if bd else None,
            'invest': _job_invest(r),
            # 4. Trade stock reads: a regular copy (tradable, not a trophy) and a spare shiny
            'reg': (r['fresh_alignment'] != 1 and not r['is_traded'] and r['pokemon_id'] not in X.mythical
                    and tot not in (0, 45) and not r['fresh_shiny']),
            'shiny': bool(r['fresh_shiny']),
            'spare': r['fresh_alignment'] != 1 and not r['is_traded'] and r['pokemon_id'] not in X.mythical}


def job_items(rows, built, X, cache=None):
    """rows: the kept copies (walk rows); built: the copies you evolved (norm uids). -> {job: {key: quality}}"""
    J = {j: {} for j in JOBS}
    Pj = J['projects']
    by_kind, shiny = {}, {}
    cache = {} if cache is None else cache
    for r in sorted(rows, key=lambda x: x['uid_hex']):
        c = cache.get(id(r), 0)
        if c == 0:
            c = cache[id(r)] = _job_contrib(r, X)
        if c is None:
            continue
        for j, key, q in c['max']:
            d = J[j]
            if q > d.get(key, -1):
                d[key] = q
        if c['band']:
            Pj[c['band']] = 1
        if c['invest'] or c['nuid'] in built:
            Pj[('built', r['uid_hex'])] = 1
        by_kind.setdefault(c['kind'], []).append(c)
        if c['shiny']:
            shiny.setdefault(c['look'], []).append(c)
    # 4. Trade stock: per kind the backup and the one to trade (a hundo is the one for you, else the best regular copy is)
    T = J['trade']
    for k, cs in by_kind.items():
        start = 0 if any(c['hundo'] for c in cs) else 1
        reg = sorted((c for c in cs if c['reg']), key=lambda c: (-c['iv'], -c['cp']))
        if len(reg) > start:
            T[('backup',) + k] = reg[start]['iv']
        if len(reg) > start + 1:
            T[('trade',) + k] = reg[start + 1]['iv']
    for lk, cs in shiny.items():                         # spare shinies past the best two of a look, for Remote Trade
        spare = [c for c in sorted(cs, key=lambda c: (-c['iv'], -c['cp'], c['spare']))[2:] if c['spare']]   # equal copies: the
        #                                                                         ones that cannot be traded fill your best two
        if spare:
            T[('rt_shiny',) + lk] = len(spare)
    return J


def job_diff(a, b):
    """items a -> b: (gained, lost, up, down) lists of keys"""
    return ([k for k in b if k not in a], [k for k in a if k not in b],
            [k for k in b if k in a and b[k] > a[k]], [k for k in b if k in a and b[k] < a[k]])


def job_score(a, b, job):
    """the job's net change a -> b: Battlers count tier steps, every other job one per item"""
    g, l, u, d = job_diff(a, b)
    if job == 'battlers':
        return sum(b[k] for k in g) - sum(a[k] for k in l) + sum(b[k] - a[k] for k in u + d)
    return len(g) - len(l) + len(u) - len(d)


def job_rule_flips(P, C, prev_pile, pile, origin, X):
    """The copies a rule change moved: a copy whose row did not change, flipped between kept and pile, with nothing new in its
    evolution family this pass (no kept catch, no evolution, no power-up, no release of a kept copy). Checked 2026-11-16
    against sandbox replays of the old engine on the new bag: the same 14, 49, 8 and 8 copies on the four rule passes that
    moved any, none extra, and the same effect on every job. -> (kept -> pile, pile -> kept) as uids of C."""
    _fm = {}

    def fam(r):
        k = (r['species_name'], r['form'] or 0)
        if k not in _fm:
            st = X.pvid(*k)
            _fm[k] = X.family.get(st) or st
        return _fm[k]
    flip = [u for u in C if u in P and (norm(u) in prev_pile) != (u in pile)]      # only these can have flipped
    if not flip:
        return set(), set()
    srcs = {s['uid_hex'] for s in origin.values() if s}
    touched = {fam(C[u]) for u, s in origin.items() if s or u not in pile}   # a catch piled at once displaced nothing
    touched |= {fam(s) for s in origin.values() if s}
    touched |= {fam(r) for u, r in P.items() if u not in C and norm(u) not in prev_pile and u not in srcs}
    tch = lambda r: tuple(map(r.get, JOB_TOUCH))
    touched |= {fam(C[u]) for u in C if u in P and tch(P[u]) != tch(C[u])}
    calm = [u for u in flip if fam(C[u]) not in touched and tch(P[u]) == tch(C[u])]
    return ({u for u in calm if norm(u) not in prev_pile}, {u for u in calm if norm(u) in prev_pile})


def new_copy_marks(arr, origin, P, stage_of, top1, is_fused=lambda r: False):
    """What makes a NEW copy stand out: the facts behind the bold marks of What improved and -- for a catch or a hatch the cull
    keeps (job_standout) -- what makes it real in the five jobs. ONE test for both, so the two can never disagree.
    arr: this walk's new rows; origin: {uid: the row it evolved from, or None}; P: the last report's walk (rows by uid);
    stage_of(row) -> its stage, genders pooled; top1(row) -> [(league, stage)] where it is #1 at a stage that reaches the
    league's cap; is_fused(row): held inside a fused Kyurem (it holds no ladder slot).
    -> {uid: {'hundo': 15/15/15, 'best': it beats every copy you held at a stage you already had -- said of the best new copy
    of the stage only, never of a shiny or a hundo --, 'top1': [(league, stage)]}}"""
    best_prev, best_new = {}, {}
    for x in P.values():
        if not is_fused(x):                              # (2026-09-26) fused components hold no ladder slot
            k = stage_of(x)
            best_prev[k] = max(best_prev.get(k, 0), x['iv_total'] or 0)
    for x in arr:                                        # the best NEW copy per stage, ANY kind: only it can be "the new best"
        if is_fused(x):                                  # (R-B review: a new hundo or shiny at the stage outranks the rest)
            continue
        k = stage_of(x)
        if k not in best_new or ((x['iv_total'] or 0), (x['cp'] or 0)) > ((best_new[k]['iv_total'] or 0), (best_new[k]['cp'] or 0)):
            best_new[k] = x
    out = {}
    for x in arr:
        k, hundo = stage_of(x), (x['iv_total'] or 0) == 45
        out[x['uid_hex']] = {'hundo': hundo, 'top1': list(top1(x)),
                             'best': bool(not hundo and not x['fresh_shiny'] and best_new.get(k) is x and k in best_prev
                                          and (x['iv_total'] or 0) > best_prev[k])}
    return out


def job_standout(C, origin, pile, marks):
    """The catches and hatches that stand out: a new copy the cull keeps -- not one you evolved, not one that arrived already
    built (a trade, a catch you powered up before the walk: your build) -- that is a shiny or carries a mark of new_copy_marks
    (a new hundo, a new GL / UL #1, a new best at its stage). Any kept shiny counts, whichever rule keeps it: the shiny-slot
    reason alone would pass over the shinies another rule holds (a shiny legendary). -> uids of C"""
    return {u for u, s in origin.items() if not s and u not in pile and not _job_invest(C[u])
            and (C[u]['fresh_shiny'] or any(marks.get(u, {}).values()))}


def job_pass(P, C, prev_pile, pile, origin, built, X, rule_moved=False, standout=()):
    """One pass, step by step. P / C: the two walks' rows by uid; prev_pile: the last report's pile (norm uids); pile: this pass's
    pile (uids of C); origin: {uid of C that is new: the row it evolved from, or None}; built: the copies you evolved before
    this pass (norm uids); rule_moved: the engine or keep_config stamp moved since the last report; standout: the catches
    that stand out (job_standout) -- a step of their own, before the other catches, and never the routine chart's to judge.
    A copy that ARRIVED already built (a trade, a catch you powered up before the walk) is your doing, not a routine catch, and
    it is counted even when the cull piles it at once: the pile never takes a copy you put something into without a line.
    -> {'its': [(step, items)], 'jobs': {job: {'parts', 'net' (= the steps added up), 'rg' / 'rl' (what the routine steps
    gained / lost)}}, 'flips', 'built', 'n' (the copies that arrived or that you changed: the size of the pass), 'still' (item
    keys that name the standout catches when they changed no job)}"""
    cache = {}
    S0 = {u: r for u, r in P.items() if norm(u) not in prev_pile}           # what the last pass kept
    cols = lambda r: tuple(map(r.get, JOB_COLS))
    now = {u: (r if C.get(u) is None or cols(r) == cols(C[u]) else C[u]) for u, r in S0.items()}
    yours = {u for u, r in now.items() if r is not S0[u] and any(S0[u].get(f) != r.get(f) for f in JOB_TOUCH)}
    A0 = {u: (S0[u] if u in yours else r) for u, r in now.items()}         # what the walk read anew on copies you left alone
    A1 = now                                                                # your power-ups, second moves, purifications
    srcs = {s['uid_hex'] for s in origin.values() if s}
    evolved = [u for u, s in origin.items() if s]
    A2 = {u: r for u, r in A1.items() if u not in srcs}
    A2.update((u, C[u]) for u in evolved)                                   # your evolutions
    new = [u for u, s in origin.items() if not s]
    plain = [u for u in new if u not in pile and not _job_invest(C[u])]     # catches and hatches the cull kept
    stood = [u for u in plain if u in standout]
    A2s = dict(A2)
    A2s.update((u, C[u]) for u in stood)                                    # ... the ones that stand out
    A3 = dict(A2s)
    A3.update((u, C[u]) for u in plain)                                     # ... and the others
    A3b = dict(A3)
    A3b.update((u, C[u]) for u in new if _job_invest(C[u]))                 # the ones that arrived built: yours, piled or not
    A4 = {u: r for u, r in A3b.items() if u in C}                           # your releases of copies the last pass kept
    S3 = {u: A4.get(u) or r for u, r in C.items() if u not in pile}         # this pass's kept set
    flips, unflips = job_rule_flips(P, C, prev_pile, pile, origin, X) if rule_moved else (set(), set())
    old = {u: r for u, r in S3.items() if u not in unflips}                 # ... as the last report's rules would keep it
    old.update((u, A4.get(u) or C[u]) for u in flips)
    built1 = set(built) | {norm(u) for u in evolved}
    seq = [('start', S0, built), ('reread', A0, built), ('power-up', A1, built), ('evolve', A2, built1), ('standout', A2s, built1),
           ('catch', A3, built1), ('build', A3b, built1), ('release', A4, built1), ('cull', old, built1), ('rule', S3, built1)]
    its = []
    for i, (n, s, b) in enumerate(seq):                  # a step that moved no copy keeps the items it was handed
        same = i and len(s) == len(seq[i - 1][1]) and all(seq[i - 1][1].get(u) is r for u, r in s.items())
        its.append((n, its[-1][1] if same else job_items(s.values(), b, X, cache)))
    tch = lambda r: tuple(map(r.get, JOB_TOUCH))
    n = len(origin) + sum(1 for u, r in C.items() if u in P and tch(P[u]) != tch(r))
    out = {'its': its, 'jobs': {}, 'flips': (flips, unflips), 'built': built1, 'n': n, 'still': []}
    if stood and all(its[4][1][j] == its[3][1][j] for j in JOBS):          # its[3] = after your evolutions, its[4] = + these
        # standout catches that changed no job: each only copies a thing you hold (a second shiny of a look, a second hundo).
        # The block says so in words -- or What improved would print a bold mark the answer never mentions
        hun = lambda r: (r['iv_atk'], r['iv_def'], r['iv_sta']) == (15, 15, 15)
        out['still'] = [('hundo',) + _job_look(C[u], X) if hun(C[u]) else ('look',) + _job_look(C[u], X) if C[u]['fresh_shiny']
                        else ('kind',) + _job_kind(C[u], X) for u in stood]
    for j in JOBS:
        parts = {its[i][0]: job_score(its[i - 1][1][j], its[i][1][j], j) for i in range(1, len(its))}
        out['jobs'][j] = {'parts': parts, 'net': sum(parts.values()),
                          'rg': sum(parts[s] for s in JOB_ROUTINE if parts[s] > 0),
                          'rl': -sum(parts[s] for s in JOB_ROUTINE if parts[s] < 0)}
    return out


def job_chart(series):
    """The routine chart (Laney u'). series: this account's recorded passes, oldest first -- {'v': JOB_SERIES_V, 'n': the copies
    that arrived or changed, 'g' / 'l': each job's routine gains / losses, JOBS order}; a record of another shape or version
    is not counted. Until JOB_SERIES_MIN of them are on record the backtest's recorded passes (JOB_SEED_*) are counted with them.
    -> {job: ((rate per copy, sigma_z) of the routine gains, the same of the routine losses)}; sigma_z -- how much wider than a
    plain count the job runs, from the median moving range of the z-scores -- is never under 1."""
    ok = lambda s: (isinstance(s, dict) and s.get('v') == JOB_SERIES_V and isinstance(s.get('n'), int) and s['n'] > 0
                    and all(isinstance(s.get(k), list) and len(s[k]) == len(JOBS) for k in 'gl'))
    own = [s for s in series if ok(s)][-JOB_SERIES_MAX:]
    seed = len(own) < JOB_SERIES_MIN
    N = sum(s['n'] for s in own) + (JOB_SEED_N if seed else 0)
    out = {}
    for i, j in enumerate(JOBS):
        sides = []
        for k, side in enumerate('gl'):
            rate = (sum(s[side][i] for s in own) + (JOB_SEED_X[j][k] if seed else 0)) / N if N else 0.0
            sz = JOB_SEED_SZ[j][k]
            if len(own) >= JOB_SIGMA_MIN and rate:
                z = [(s[side][i] - rate * s['n']) / (rate * s['n']) ** 0.5 for s in own]
                mr = sorted(abs(z[t] - z[t - 1]) for t in range(1, len(z)))
                h = len(mr) // 2
                sz = max(1.0, (mr[h] if len(mr) % 2 else (mr[h - 1] + mr[h]) / 2) / 0.954)
            sides.append((rate, sz))
        out[j] = tuple(sides)
    return out


def job_ucl(rate, sz, n):
    """the chart's upper limit for a pass of n copies: the count it expects plus three sigmas -- 0 when it never happens"""
    m = rate * n
    return m + 3 * sz * m ** 0.5 if m > 0 else 0.0


def job_namer(P, C, X, stg=None):
    """item key (+ its quality before / after) -> words. A kind or a look is named by a copy of it (this walk's first)."""
    stg = stg or (lambda st: stage_name(st, X.dex.get(st)))
    rep, byid = {}, {}
    for rows in (P, C):
        for r in rows.values():
            rep[_job_kind(r, X)] = rep[_job_look(r, X)] = byid[r['uid_hex']] = r
            rep.setdefault(('pid', r['pokemon_id']), r)
    kname = lambda k: stg(X.pvid(rep[k]['species_name'], rep[k]['form'] or 0)) if k in rep else 'dex #%s' % (k[0],)
    pc = lambda v: '%d%%' % round(v * 100 / 45)
    TIER = {3: '#1', 2: '#2-5', 1: '#6-25'}

    def lname(lk):
        bits = [w for w, on in (('shiny', lk[2]), ('shadow', lk[3] == 1), ('purified', lk[3] == 2), ('costume', lk[4]),
                                ('Dynamax', lk[5] == 1), ('Gigantamax', lk[5] == 2), ('location card', lk[6]),
                                ('background', lk[7])) if on]
        return ' '.join(bits + [kname(lk[:2])]) + {1: ' ♂', 2: ' ♀'}.get(lk[8], '')

    def q(t, v):
        return (TIER.get(v, '') if t == 'slot' else pc(v) if t in ('best', 'shiny', 'legend', 'backup', 'trade')
                else '{:,} pts'.format(v) if t == 'xxl' else 'x%d' % v if t == 'rt_shiny' else '')

    def name(key, a=None, b=None):
        t = key[0]
        v = q(t, a) + ' -> ' + q(t, b) if a is not None and b is not None and q(t, a) else q(t, a if b is None else b)
        if t == 'slot':
            return '%s %s %s' % (stg(key[2]), key[1].upper(), v)
        if t == 'ready':
            return '%s ready for %s' % (stg(key[2]), key[1].upper())
        if t == '#1':
            return '%s #1 in %s' % (stg(key[2]), key[1].upper())
        if t in ('hundo', 'nundo'):
            return '%s %s' % (t, lname(key[1:]))
        if t == '0-15-15':
            return '0/15/15 ' + kname(key[1:3])
        if t == 'shiny':
            return '%s %s' % (lname(key[1:]), v)
        if t in ('lucky', 'mighty'):
            return '%s %s' % ('lucky' if t == 'lucky' else 'Mighty', kname(key[1:3]))
        if t == 'legend':
            return '%s%s%s %s' % ('shiny ' if key[3] else '', {1: 'shadow ', 2: 'purified '}.get(key[4], ''), kname(key[1:3]), v)
        if t == 'xxl':                                   # pvpoke names a line FAMILY_<FIRST STAGE>
            return 'XXL %s line %s' % (stg(key[1][7:].lower() if str(key[1]).startswith('FAMILY_') else key[1]), v)
        if t == 'legacy':
            r = rep.get(('pid', key[1]))
            return 'legacy move ' + (species_label(r) if r else 'dex #%s' % key[1])
        if t == 'kind':
            return kname(key[1:3])
        if t == 'look':                                  # the plain look is a look too: say so, or it reads as the species
            return lname(key[1:]) if lname(key[1:]) != kname(key[1:3]) else 'plain ' + kname(key[1:3])
        if t == 'align':                                 # not the look's words: both move when a shadow arrives
            return '%s in the %s dex' % (kname(key[1:3]), {1: 'shadow', 2: 'purified'}.get(key[3], ''))
        if t == 'best':
            return 'best %s %s' % (kname(key[1:3]), v)
        if t in ('backup', 'trade'):
            return '%s %s %s' % (kname(key[1:3]), 'backup' if t == 'backup' else 'trade copy', v)
        if t == 'rt_shiny':                              # the look's own words say shiny
            return 'spare %s %s' % (lname(key[1:]), v)
        if t == 'band':
            return 'hundo %s built for %s' % (stg(key[1]), key[2])
        if t == 'built':
            r = byid.get(key[1])
            if not r:
                return 'a copy you built'
            why = [w for w, on in (('powered up', r['is_powered_up']), ('2nd move', r['move3']),
                                   ('purified', r['fresh_alignment'] == 2), ('traded', r['is_traded']),
                                   ('buddy', (r.get('buddy_km_walked') or 0) > 0), ('mega', (r.get('mega_Points') or 0) > 0)) if on]
            return '%s%s %d/%d/%d CP %s (%s)' % (
                'shiny ' if r['fresh_shiny'] else '', stg(X.pvid(r['species_name'], r['form'] or 0)), r['iv_atk'], r['iv_def'],
                r['iv_sta'], '{:,}'.format(r['cp'] or 0), ', '.join(why) or 'you evolved it')
        return ' '.join(map(str, key))
    return name


def job_lines(res, chart, name, walks, show=3):
    """The block. The first words answer the question; then one line per job whose change is real -- you did it, a standout
    catch did it, a rule change did it (a step that moved an item, whatever its total), or routine catching and culling moved
    more than the chart (job_chart) allows for a pass of this size -- naming what moved and who moved it; the other jobs share
    one line. A pass where nothing real changed: one line. Standout catches that changed no job (res['still']: each copies a
    thing you hold) close the block in a sentence of their own, so the answer never passes over a bold mark of What improved."""
    words, n = dict(JOB_STEPS), res['n']
    steps = list(zip(res['its'], res['its'][1:]))
    usual = lambda lim: 'normal is %s for %d new or changed Pokemon' % ('none' if lim < 1 else 'up to %d' % int(lim), n)
    real, quiet, better, worse = [], [], [], []
    for j in JOBS:
        v = res['jobs'][j]
        (ug, sg), (ul, sl) = chart[j]
        lg, ll = job_ucl(ug, sg, n), job_ucl(ul, sl, n)
        moved = {st for (_s0, a), (st, b) in steps if a[j] is not b[j] and a[j] != b[j]}
        why = ((['your doing'] if moved.intersection(JOB_YOURS) else []) + (['a standout catch'] if 'standout' in moved else [])
               + (['a rule or ranking change'] if 'rule' in moved else []))
        if v['rg'] > lg:
            why.append('unusual: %d gained, %s' % (v['rg'], usual(lg)))
        if v['rl'] > ll:
            why.append('unusual: %d lost, %s' % (v['rl'], usual(ll)))
        if not why:
            quiet.append('%s %+d%s' % (JOB_NAME[j], v['net'], ' (%s)' % ', '.join(
                '%s %+d' % (w, v['parts'][st]) for st, w in JOB_STEPS if v['parts'].get(st)) if any(v['parts'].values()) else ''))
            continue
        bits = []
        for (_s0, a), (st, b) in steps:
            g, l, u, d = job_diff(a[j], b[j])
            g.sort(key=lambda k: k[0] != 'band')         # a built hundo is two items: name its band before its build
            l.sort(key=lambda k: k[0] != 'band')
            up = [name(k, None, b[j][k]) for k in g] + [name(k, a[j][k], b[j][k]) for k in u]
            down = ['lost ' + name(k, a[j][k]) for k in l] + [name(k, a[j][k], b[j][k]) for k in d]
            named = down + up if v['parts'][st] < 0 else up + down       # a step that cost you names its losses first
            if named:
                bits.append('%s %+d -- %s%s' % (words[st], v['parts'][st], ', '.join(named[:show]),
                                                ' and %d more' % (len(named) - show) if len(named) > show else ''))
        real.append('- **%s %+d: real** (%s): %s.' % (JOB_NAME[j], v['net'], '; '.join(why), '; '.join(bits) or 'no item moved'))
        if v['net']:
            (better if v['net'] > 0 else worse).append('%s %+d' % (JOB_NAME[j], v['net']))
    head = '**Did your collection get better?**'
    still = list(dict.fromkeys(name(k) for k in res.get('still', ())))      # standout catches that changed no job, by name
    note = ('Your standout catch%s changed none of the five jobs -- you already hold one as good%s: %s%s.' % (
        'es' if len(still) > 1 else '', ' of each' if len(still) > 1 else '', ', '.join(still[:show]),
        ' and %d more' % (len(still) - show) if len(still) > show else '')) if still else ''
    if not real:
        return ['%s Nothing real changed (walk %s): %s -- routine catching and culling, inside its normal range.%s'
                % (head, walks, ', '.join(quiet), ' ' + note if note else '')]
    verdict = ('Mixed: better %s; worse %s' % (', '.join(better), ', '.join(worse)) if better and worse
               else 'Yes: ' + ', '.join(better) if better else 'No: ' + ', '.join(worse) if worse else 'No net change')
    return (['%s %s (walk %s).' % (head, verdict, walks)] + real
            + (['- Routine, inside its normal range: %s.' % ', '.join(quiet)] if quiet else []) + (['- ' + note] if note else []))


def _job_sig_rows(path):
    """{uid: (IVs, creation time)} of one walk snapshot, read in memory (no temp file): what an evolution keeps"""
    import gzip as _gz
    b = bytearray(_gz.open(path, 'rb').read())
    if b[18:20] == b'\x02\x02':
        b[18] = b[19] = 1                                # WAL -> rollback: an in-memory copy has no -wal beside it
    c = sqlite3.connect(':memory:')
    try:
        c.deserialize(bytes(b))
        return {u: (a, d, s, t) for u, a, d, s, t in
                c.execute('SELECT uid_hex, iv_atk, iv_def, iv_sta, creation_date FROM pokemon WHERE in_bag=1')}
    finally:
        c.close()


def job_seed_built(snaps, upto, budget=0.4):
    """The copies you evolved BEFORE this record began, from the walk snapshots on disk, newest pairs first: at least one pair
    a pass, then more while `budget` seconds last. An unreadable snapshot is skipped (the next pair spans it).
    -> (norm uids, the stamp to resume from -- 'all' once the oldest snapshot is done)"""
    import time as _t
    st = [s for s in snaps if s <= upto]
    found, i, newer = set(), len(st) - 1, None
    while i >= 0 and newer is None:                      # the newest readable snapshot at or before `upto`
        try:
            newer = _job_sig_rows(snaps[st[i]])
        except Exception:
            i -= 1
    t0, j, done = _t.time(), i - 1, False
    while j >= 0 and (not done or _t.time() - t0 < budget):
        try:
            older = _job_sig_rows(snaps[st[j]])
        except Exception:
            j -= 1
            continue
        gone = {v for u, v in older.items() if u not in newer}
        found |= {norm(u) for u, v in newer.items() if u not in older and v in gone}
        newer, i, j, done = older, j, j - 1, True
    return found, ('all' if j < 0 else st[i])


def _selftest():
    import keep_config as _kcs                 # THE ROOM BAR (2026-11-12): one IV point at a time, inside its range
    _rb, _nx = {'lo': 37, 'hi': 42, 'free_min': 200, 'free_max': 400}, _kcs.room_bar_next
    assert [_nx(39, 83, _rb), _nx(40, 147, _rb), _nx(41, 229, _rb)] == [40, 41, 41], 'up one point at a time, until the room is back'
    assert _nx(42, 10, _rb) == 42 and _nx(37, 900, _rb) == 37, 'never past the ceiling, never under the 3-star line'
    assert _nx(41, 400, _rb) == 40 and _nx(41, 399, _rb) == 41, 'down one point only at free_max or more'
    assert _nx(30, 0, _rb) == 37 and _nx(44, 0, _rb) == 44 and _nx(44, 400, _rb) == 43, 'under the range -> lo; over it -> only ever down'
    assert room_lines(dict(_rb, **{'from': 39, 'to': 41, 'free': 229, 'short': False}), gmax=False)[0].startswith('Room: spare copies now need 91% (was 87%) -- 229 free')
    assert room_lines(dict(_rb, **{'from': 41, 'to': 41, 'free': 229, 'short': False}), gmax=False) == [], 'a steady bar says nothing'
    assert room_lines(dict(_rb, **{'from': 41, 'to': 40, 'free': 420, 'short': False}), gmax=False)[0].endswith('came down one step.')
    assert 'ROOM SHORT' in room_lines(dict(_rb, **{'from': 42, 'to': 42, 'free': 150, 'short': True}), gmax=False)[0]
    _sp = dict(_rb, **{'from': 42, 'to': 42, 'free': 150, 'short': True, 'bag_ts': '2026-11-16 18:52:10'})
    assert room_lines(dict(_sp, short_since='2026-11-16 18:52:10'), gmax=False)[0].startswith('**ROOM SHORT:**'), 'asked on the pass the spell starts'
    assert room_lines(dict(_sp, short_since='2026-11-16 18:38:02'), gmax=False) == [
        'Room: still short since 11-16 18:38 -- the bar is at its 93% ceiling and 150 will be free once this pile is released '
        '(it wants 200). Still your pick: a higher ceiling, or a cut somewhere else.'], 'said, not asked again, on the passes after'
    assert room_lines(dict(_rb, **{'from': 39, 'to': 41, 'free': 229, 'short': False}), gmax=True)[0].endswith('when there is room. Gigantamax copies stay at 82%.')
    assert 'Gigantamax' not in room_lines(dict(_rb, **{'from': 39, 'to': 41, 'free': 229, 'short': False}), gmax=False)[0]
    assert hand_lines([], 3) == [] and hand_lines(['89% Unown', '87% Mr. Rime'], 5)[0].startswith(
        'You took 2 out of the Transfer tag by hand: they stay kept from now on (tag Never Cull; 5 kept by hand in all) -- 89% Unown, ')
    _cfg0 = _kcs.CFG                               # ... and in the one shared floor: a Gigantamax copy is judged at the bar's lowest point
    try:
        _kcs.CFG = dict(_cfg0, room_bar=_rb, collection_floor_iv=41, roster_floor_iv=None, look_keep=3,
                        rules=dict(_cfg0.get('rules') or {}, room_bar_skips_gigantamax=True))
        _gm = [{'iv_total': v, 'fresh_bread_mode': 2, 'pokemon_id': 6} for v in (45, 44, 43, 39, 36)]
        assert [r['iv_total'] for r in _kcs.floor_top(_gm)] == [45, 44, 43, 39], 'Gigantamax: the bar at 91% must not take an 87% copy'
        assert [r['iv_total'] for r in _kcs.floor_top([{'iv_total': v, 'pokemon_id': 6} for v in (45, 39)])] == [45], 'a regular copy follows the bar'
        _kcs.CFG['rules']['room_bar_skips_gigantamax'] = False
        assert [r['iv_total'] for r in _kcs.floor_top(_gm)] == [45, 44, 43], 'switch off = the bar as before'
        import pattern_pools as _ppt           # the pattern minimum has a species' own number (2026-11-12, Unown: 3)
        _kcs.CFG = dict(_cfg0, caps=dict(_cfg0.get('caps') or {}, pattern_min=2), per_species_caps={'pattern_min': {'201': 3}},
                        rules=dict(_cfg0.get('rules') or {}, hand_kept=False))
        assert _ppt.min_count(('form', 201, 4)) == 3 and _ppt.min_count(('form', 327, 12)) == 2 and _ppt.min_count(None) == 2
        assert _ppt.min_count(('pattern', 'vivillon', 'Polar')) == 2, 'a pattern-pooled line uses the global number'
        assert _kcs.hand_kept() == frozenset() and not _kcs.is_protected({'pokemon_id': 1, 'uid_hex': 'x'}), 'rule off = the list is not read'
        _kcs.CFG['caps']['pattern_min'] = 0
        assert _ppt.min_count(('form', 201, 4)) == 0, 'the minimum off = off for every species'
    finally:
        _kcs.CFG = _cfg0
    assert _ww_short('Smoliv 76% 5/14/15 CP 221 (Evolve Once, Evolve for GL) -> Dolliv, then STOP -- do not evolve it on to '
                     'Arboliva') == 'Smoliv 76% 5/14/15 CP 221 -> Dolliv'
    assert _ww_short('Gloom 91% 15/13/13 CP 800 (Evolve Once) -> Vileplume (via Gloom), not Bellossom  [needs: x]') == \
        'Gloom 91% 15/13/13 CP 800 -> Vileplume'
    assert _ww_short("Eevee 80% 12/12/12 CP 900 (Evolve Once) -> Umbreon -- don't press the plain Evolve button") == \
        'Eevee 80% 12/12/12 CP 900 -> Umbreon'
    assert _ww_short('Smoliv 76%') == 'Smoliv 76%', 'an old-format line keeps its label'
    ok = '  Transfer         server=72 want=72  [OK]\n  Adventure Effect server=1 want=1  [OK]\n'
    assert _transfer_readback(ok) == (72, 72, set()), _transfer_readback(ok)
    hat = ('  Transfer         server=71 want=72  [OK]\r\n      deferred: 1 hatchling(s) still flagged isEgg (tag write ignored by '
           'the game until it clears): f068abc902c84887\r\n')
    assert _transfer_readback(hat) == (71, 72, {'f068abc902c84887'}), _transfer_readback(hat)
    lck = '      deferred (locked: buddy / gym / showcase, or fresh): 1a2b\n  Transfer         server=70 want=72  [OK]\n' + hat.split('\n', 1)[1]
    assert _transfer_readback(lck) == (70, 72, {'0000000000001a2b', 'f068abc902c84887'}), _transfer_readback(lck)
    assert _transfer_readback('  Transfer         server=70 want=72  [OK]\n') is None, 'an unnamed gap is not confirmed'
    assert _transfer_readback('  Transfer         server=72 want=72  [extra=1 short=1]\n') is None, 'not OK = not confirmed'
    rows = [('Bulbasaur', [91], '98%'), ('Cyndaquil', [71, 64], '96%, 91%, 89%'), ('Fletchling', [67, 67, 51], '84%')]
    got = fodder_lines(rows)
    assert got[0] == '' and got[1] == 'Just-caught fodder: 6 mons, each below what you keep.', got[:2]   # mons, not the 3 kinds; blank line first so the table never glues to a list item
    assert got[3:5] == ['| In the pile | You keep instead |', '|---|---|'] and len(got) == 5 + 3, got
    assert got[5] == '| 91% Bulbasaur | 98% |' and got[6] == '| Cyndaquil x2 (71%, 64%) | 96%, 91%, 89% |', got
    assert fodder_lines([('Alolan Graveler', [36], '91%')]) == ['', 'Just-caught fodder (1), below what you keep: **36% Alolan Graveler** -- you keep 91%.']
    st = still_lines([('91% Bulbasaur', 'you keep 98%'), ('71% Cyndaquil', 'you keep 96%, 91%'), ('64% Cyndaquil', 'you keep 96%, 91%'),
                      ('62% shadow Dialga', 'you keep 93% | 91%')])
    assert st[0] == 'Still here from last time: 4 mons, in the last pile too and not released yet.' and st[2:4] == ['| In the pile | IVs | Why |', '|---|---|---|'], st
    assert st[4:7] == ['| Bulbasaur | 91% | you keep 98% |', '| Cyndaquil | 71%, 64% | you keep 96%, 91% |',
                       '| shadow Dialga | 62% | you keep 93% / 91% |'] and st[7:] == [''], st
    # official names (2026-09-30): display only, and every doubt falls back to today's rendering
    global _NM
    assert _NM is not None and _NM.on, 'official_names_en.json did not load: %s' % (_pd.Names.load().error,)
    for sid, dex, want in (('mr_mime', 122, 'Mr. Mime'), ('ho_oh', 250, 'Ho-Oh'), ('nidoran_female', 29, 'Nidoran\u2640'),
                           ('raichu_alolan', 26, 'Alolan Raichu'), ('farfetchd_galarian', 83, "Galarian Farfetch'd"), ('flabebe', 669, 'Flab\u00e9b\u00e9'),
                           ('porygon_z', 474, 'Porygon-Z'), ('giratina_altered', 487, 'Giratina Altered'), ('machamp_shadow', 68, 'Machamp Shadow'),
                           ('unknown_thing', None, 'Unknown Thing'), ('?', None, '?')):
        assert stage_name(sid, dex) == want, (sid, stage_name(sid, dex), want)
    assert species_label({'pokemon_id': 29, 'species_name': 'Nidoran F'}) == 'Nidoran\u2640', 'Nidoran F'
    assert species_label({'pokemon_id': 1012, 'species_name': 'Poltchageist'}) == 'Poltchageist', 'a dex the game i18n lacks keeps the walk name'
    _saved, _NM = _NM, None
    try:
        assert stage_name('mr_mime', 122) == 'Mr Mime' and species_label({'pokemon_id': 29, 'species_name': 'Nidoran F'}) == 'Nidoran F', 'no names: today'
    finally:
        _NM = _saved
    # Power Up block (2026-09-30): the lines are pure text over game_opportunities.power_up_plan's dicts (the prices are tested there)
    nm = {'m': '100% Mandibuzz', 'd': '100% Dusknoir', 'l': '93% Lickilicky', 'x': '91% Mimikyu', 'u': '90% Seaking', 'n': '80% Nobody'}
    nd = lambda d, c, x: {'dust': d, 'candy': c, 'xl': x, 'steps': 0}
    hv = lambda c, x, d=2462829: {'dust': d, 'candy': c, 'xl': x}
    z = {'dust': 0, 'candy': 0, 'xl': 0}

    def pe(uid, lg, lv, tg, need, have, short, status, swap=0, spare=None, **kw):
        return dict({'uid': uid, 'league': lg, 'lv': lv, 'target': tg, 'need': need, 'have': have, 'short': short, 'status': status,
                     'swap': swap, 'spare': spare}, **kw)
    plan = [pe('m', 'ul', 16.0, 50.0, nd(492600, 264, 296), hv(4556, 601), z, 'now'),
            pe('d', 'ul', 49.5, 50.0, nd(15000, 0, 20), hv(6488, 18), dict(z, xl=2), 'exchange', 200, 6488),
            pe('l', 'ul', 43.0, 48.5, nd(142000, 0, 172), hv(982, 14), dict(z, xl=158), 'short', 15800, 982),
            pe('x', 'ul', 40.0, 50.0, nd(250000, 0, 296), hv(4, 4, 100000), dict(z, dust=150000, xl=292), 'short', 29200, 4),
            pe('u', 'ul', 40.0, 50.0, nd(250000, 0, 296), {'dust': None, 'candy': 1, 'xl': 1}, {}, 'unread'),
            pe('n', 'ul', 40.0, 52.0, None, None, {}, 'unknown')]
    tg = {'gl': 'Power Up to 1500', 'ul': 'Power Up to 2500'}
    got = power_up_lines(plan, nm.get, tg)
    want = ["**Power Up to 2500** (report only -- nothing here changes what you keep; the game master's prices against this walk's balances)",
            '- 100% Mandibuzz: L16 -> L50: 492,600 dust + 264 candy + 296 XL (you hold 4,556 candy + 601 XL) -- doable now',
            '- 100% Dusknoir: L49.5 -> L50: 15,000 dust + 20 XL (you hold 18 XL) -- doable after exchanging 200 candy for 2 XL (if the game allows the exchange)',
            '- 93% Lickilicky: L43 -> L48.5: 142,000 dust + 172 XL (you hold 14 XL) -- short 158 XL (swapping candy for it would take 15,800; 982 to spare)',
            '- 91% Mimikyu: L40 -> L50: 250,000 dust + 296 XL (you hold 4 XL) -- short 150,000 dust + 292 XL',
            '- 90% Seaking: L40 -> L50: 250,000 dust + 296 XL (you hold 1 XL) -- a balance it needs was not read this walk',
            '- 80% Nobody: L40 -> L52: no price for it (the game master tables, its candy family or its levels are unknown)',
            'Total for all 6: 1,149,600 dust (you hold 2,462,829), 264 candy, 1,080 XL -- 1 doable now, 1 after exchanging candy, 2 short, '
            '1 not read this walk, 1 without a price']
    assert got == want, '\n'.join(got)
    assert power_up_lines([], nm.get, tg) == [] and power_up_lines(None, nm.get, tg) == []
    assert '(approx.: shadow x1.2' in _power_up_line(dict(plan[0], align=1), nm.get) and 'purified x0.9' in _power_up_line(dict(plan[0], align=2), nm.get) \
        and 'approx' not in _power_up_line(dict(plan[0], align=0), nm.get), 'a shadow / purified price is marked approximate'
    # past 12 lines no mon is dropped (Benny 2026-09-26: no list ends in "+N more"): the rest are all NAMED in one short line, and the total counts all
    many = [pe('m', 'ul', 40.0, 50.0, nd(250000, 0, 296), hv(0, 400), z, 'now') for _ in range(14)] + [plan[2]]
    got = power_up_lines(many, nm.get, tg)
    assert len(got) == 1 + 12 + 1 + 1, got
    assert got[-2] == '- and the other 3, in short: 100% Mandibuzz -- doable now; 100% Mandibuzz -- doable now; 93% Lickilicky -- short 158 XL', got[-2]
    assert got[-1] == ('Total for all 15: 3,642,000 dust (you hold 2,462,829), 0 candy, 4,316 XL -- 14 doable now, 1 short; '
                       'the 14 doable ones need 3,500,000 dust together, so not all of them at once'), got[-1]
    got = power_up_lines([plan[0]] * 12 + [plan[1], plan[3], plan[4], plan[5], pe('m', 'ul', 40.0, 50.0, nd(250000, 0, 296), hv(0, 400), {}, 'level', cap=40.0)], nm.get, tg)
    assert got[-2] == ('- and the other 5, in short: 100% Dusknoir -- doable after exchanging 200 candy; 91% Mimikyu -- short 150,000 dust + 292 XL; '
                       '90% Seaking -- balance not read; 80% Nobody -- no price; 100% Mandibuzz -- above your trainer-level cap'), got[-2]
    both = power_up_lines([pe('m', 'gl', 30.0, 40.0, nd(10000, 15, 0), hv(20, 0), z, 'now'), pe('d', 'ul', 40.0, 50.0, nd(250000, 0, 296), hv(0, 400), z, 'now')],
                          nm.get, tg)
    assert both[0].startswith('**Power Up to 1500** (report only') and both[2] == '**Power Up to 2500**' and both[-1].startswith('Total for all 2:'), both
    fam = power_up_lines([pe('m', 'ul', 40.0, 50.0, nd(250000, 0, 296), hv(0, 400), z, 'now', family=355), pe('d', 'ul', 49.5, 50.0, nd(15000, 0, 20), hv(6488, 18), dict(z, xl=2), 'exchange', 200, 6488, family=355),
                          pe('l', 'ul', 43.0, 48.5, nd(142000, 0, 172), hv(982, 14), dict(z, xl=158), 'short', 15800, 982, family=355)], nm.get, tg)
    assert fam[-1].endswith('; 100% Mandibuzz, 100% Dusknoir come from one family and share its candy, so they are not all doable together'), fam[-1]
    two = power_up_lines([pe('m', 'ul', 40.0, 50.0, nd(250000, 0, 296), hv(0, 400), z, 'now', family=355), pe('d', 'ul', 49.5, 50.0, nd(15000, 0, 20), hv(6488, 18), dict(z, xl=2), 'exchange', 200, 6488, family=108)],
                         nm.get, tg)
    assert 'share its candy' not in two[-1] and 'share its candy' not in power_up_lines(plan, nm.get, tg)[-1], 'distinct families carry no note'
    pool = power_up_lines([pe('m', 'ul', 40.0, 50.0, nd(250000, 0, 296), hv(0, 400, 355249), z, 'now', family=355),
                           pe('d', 'ul', 40.0, 50.0, nd(250000, 0, 296), hv(0, 400, 355249), z, 'now', family=108)], nm.get, tg)
    assert pool[-1].endswith('2 doable now; the 2 doable ones need 500,000 dust together, so not all of them at once'), pool[-1]
    assert 'dust together' not in power_up_lines(plan, nm.get, tg)[-1] and 'dust together' not in two[-1], 'no note while the balance covers them'
    nodust = power_up_lines([pe('m', 'ul', 40.0, 50.0, nd(250000, 0, 296), hv(0, 400, None), z, 'unread')], nm.get, tg)
    assert '(stardust not read this walk)' in nodust[-1], nodust
    lv = power_up_lines([pe('m', 'ul', 40.0, 50.0, nd(250000, 0, 296), hv(0, 400), {}, 'level', cap=40.0)], nm.get, tg)
    assert lv[1].endswith('-- above your trainer-level cap (L40)'), lv
    _job_selftest()
    print('cull_report selftest (fodder tables, official names, Power Up block, the five jobs): ok')


def _job_selftest():
    """The five jobs on synthetic rows (no game data): an equal swap and a label move score zero; each cause lands on its own
    step; a copy you built never leaves for free; a rule flip goes to the rule; a catch piled at once moves nothing, a trade
    piled at once does; the chart, the printed line and the evolved-copies seed (a WAL snapshot too) say what they should."""
    import types, gzip as _gz, cpm_table, pvp_iv_rule as _pv
    X = types.SimpleNamespace(
        bs={'pikachu': {'atk': 112, 'def': 96, 'hp': 111}, 'raichu': {'atk': 193, 'def': 151, 'hp': 155},
            'eevee': {'atk': 104, 'def': 114, 'hp': 146}},
        lists={lg: (frozenset({'raichu'}), frozenset({'raichu', 'pikachu'}), frozenset({'raichu', 'pikachu'})) for lg in ('gl', 'ul', 'ml')},
        moves={}, gender_look=set(), dex={}, family={'pikachu': 'pikachu', 'raichu': 'pikachu', 'eevee': 'eevee'}, elite={},
        normal=set(), roster=set(), mythical=frozenset(), pvid=lambda n, f: n.lower(), chain=_pv.chain_stage_ranks,
        maxcp=lambda st: 3000, fits=lambda r, st, cap: (r['cp'] or 0) <= cap, margin=-101, cpm=cpm_table.CPM, points=lambda r: None, xxl_bar=1050,
        caps=(cpm_table.LL_CAP, cpm_table.GL_CAP, cpm_table.UL_CAP), l50=cpm_table.LEVEL_50_IDX)

    def mk(uid, sp, pid, ivs, **kw):
        r = dict(uid_hex=uid, species_name=sp, pokemon_id=pid, form=0, fresh_form=0, iv_atk=ivs[0], iv_def=ivs[1], iv_sta=ivs[2],
                 iv_total=sum(ivs), cp=500, level=20.0, move1=1, move2=2, move3=0, fresh_alignment=0, fresh_shiny=0, fresh_costume=0,
                 fresh_bread_mode=0, fresh_loc_card_enum=0, fresh_natural_art_bg=0, gender=1, is_lucky=0, fresh_is_strong=0,
                 is_traded=0, is_powered_up=0, buddy_km_walked=0, mega_Points=0, is_component=0, pokemon_size_category=3, size_enum=3,
                 height_m=0.4, weight_kg=6.0, cp_multiplier=0.6, additional_cpm=0, gl_chain_ranks='', ul_chain_ranks='',
                 ml_chain_ranks='', gl_rank=None, ul_rank=None, ml_rank=None, gl_stage=None, ul_stage=None, ml_stage=None,
                 creation_date='2026-11-16T10:00:%02dZ' % (int(uid, 16) % 60), auth_tag_names='')
        r.update(kw)
        return r
    bag = lambda *rs: {r['uid_hex']: r for r in rs}

    def run(P, C, pile=(), rule=False, built=(), standout=()):
        gone = {sig(P[u]): P[u] for u in sorted(set(P) - set(C))}
        return job_pass(P, C, set(), set(pile), {u: gone.get(sig(C[u])) for u in sorted(set(C) - set(P))}, set(built), X, rule,
                        standout)
    part = lambda res, j, st: res['jobs'][j]['parts'].get(st, 0)
    a1, a2, a3 = mk('a1', 'Pikachu', 25, (15, 14, 13)), mk('a2', 'Pikachu', 25, (10, 10, 10)), mk('a3', 'Pikachu', 25, (12, 12, 12))
    c1 = mk('c1', 'Pikachu', 25, (0, 15, 15), gl_chain_ranks='pikachu:3(99.0%);raichu:1(100.00%)')
    b1 = mk('b1', 'Eevee', 133, (14, 14, 14), is_powered_up=1, level=30.0, cp=1200)
    b2 = mk('b2', 'Eevee', 133, (5, 5, 5))
    # 1. an equal swap (a2 released, a4 caught with the same IVs) and a label move (a1's tags) change nothing
    a4 = mk('a4', 'Pikachu', 25, (10, 10, 10), creation_date='2026-11-16T11:00:00Z')
    r1 = run(bag(a1, a2, a3, c1), bag(dict(a1, auth_tag_names='Best GL'), a3, c1, a4))
    assert _from_tags({'auth_tag_names': 'My Best GL'}) == _from_tags({'auth_tag_names': 'Best GL'}) == ['pvp_best_gl'], \
        'a walk from before the 2026-11-18 rename reads as the same reason'
    assert all(v['net'] == 0 and not any(v['parts'].values()) for v in r1['jobs'].values()), r1['jobs']
    assert ('#1', 'gl', 'raichu') in r1['its'][-1][1]['trophies'], 'the #1 Raichu spread stays held'
    # 2. each cause on its own step: you evolved a3 (a Raichu now: built), powered up b2, and the cull piled b1 (built) -- a copy
    #    you built never leaves for free
    e1 = mk('e1', 'Raichu', 26, (12, 12, 12), creation_date=a3['creation_date'], cp=900)
    P2, C2 = bag(a1, a3, b1, b2), bag(a1, e1, b1, dict(b2, is_powered_up=1, level=25.0, cp=700))
    r2 = run(P2, C2, pile=['b1'])
    assert (part(r2, 'projects', 'evolve'), part(r2, 'projects', 'power-up'), part(r2, 'projects', 'cull')) == (1, 1, -1), r2['jobs']['projects']
    assert r2['jobs']['projects']['net'] == 1 and (r2['jobs']['projects']['rg'], r2['jobs']['projects']['rl']) == (0, 1), 'the pile is routine'
    assert r2['n'] == 2, 'the size of the pass: one copy arrived (the Raichu), one changed (the Eevee)'
    assert part(r2, 'pokedex', 'evolve') == 3 and 'e1' in r2['built'], 'Raichu: a kind, a look and a best IV; e1 is yours now'
    # 3. a rule flip: a1 untouched, nothing new in its family, now piled -> the rule change, not the cull (and the cull without one)
    r3 = run(bag(a1, b2), bag(a1, b2), pile=['a1'], rule=True)
    assert r3['flips'] == ({'a1'}, set()) and part(r3, 'pokedex', 'rule') == -3 and part(r3, 'pokedex', 'cull') == 0, r3['jobs']['pokedex']
    r3b = run(bag(a1, b2), bag(a1, b2), pile=['a1'])
    assert part(r3b, 'pokedex', 'cull') == -3 and part(r3b, 'pokedex', 'rule') == 0
    r3c = run(bag(a1, b2), bag(a1, b2, mk('a5', 'Pikachu', 25, (15, 15, 14))), pile=['a1'], rule=True)
    assert r3c['flips'] == (set(), set()), 'a new kept Pikachu could have displaced it: the cull, not the rule'
    # 4. a catch piled at once never held a job
    r4 = run(bag(a1), bag(a1, mk('f1', 'Pikachu', 25, (15, 15, 15))), pile=['f1'])
    assert all(not any(v['parts'].values()) for v in r4['jobs'].values()), r4['jobs']
    # 4b. a copy that ARRIVES built -- a trade, a catch you powered up before the walk -- is your doing, never the routine
    #     chart's to judge; and the cull cannot pile it at once without a line (2026-11-15: a trade went to the pile unseen)
    t1 = mk('f2', 'Eevee', 133, (9, 7, 8), is_traded=1, creation_date='2026-11-16T12:00:00Z')
    r4b = run(bag(a1), bag(a1, t1))
    assert (part(r4b, 'projects', 'build'), part(r4b, 'pokedex', 'build'), part(r4b, 'pokedex', 'catch')) == (1, 3, 0), r4b['jobs']
    assert r4b['jobs']['projects']['rg'] == 0 == r4b['jobs']['pokedex']['rg'], 'a trade is not a routine catch'
    r4c = run(bag(a1, b1), bag(a1, b1, t1), pile=['f2'])
    assert (part(r4c, 'projects', 'build'), part(r4c, 'projects', 'cull'), r4c['jobs']['projects']['net']) == (1, -1, 0), r4c['jobs']['projects']
    assert all(not any(v['parts'].values()) for j, v in r4c['jobs'].items() if j != 'projects'), 'a worse Eevee: nothing else moved'
    # 5. the routine chart: sized to the pass, never tighter than a plain count; a loss that is rare but regular is not "none"
    assert job_chart([])['trade'] == ((JOB_SEED_X['trade'][0] / JOB_SEED_N, JOB_SEED_SZ['trade'][0]),
                                      (JOB_SEED_X['trade'][1] / JOB_SEED_N, JOB_SEED_SZ['trade'][1]))
    assert job_ucl(0.0, 1.0, 50) == 0 and job_ucl(0.02, 1.0, 0) == 0 and job_ucl(0.02, 1.0, 400) > job_ucl(0.02, 1.0, 40) > 1
    own = [{'walk': 'w%d' % t, 'v': JOB_SERIES_V, 'n': 30, 'g': [0, 0, 0, 3, 0], 'l': [0, 0, int(t % 7 == 0), 0, 0]}
           for t in range(JOB_SERIES_MIN)]
    ch = job_chart(own + [{'walk': 'the first version', 'g': [9] * 5, 'l': [9] * 5}, 'junk', {'v': JOB_SERIES_V, 'n': 0, 'g': [9] * 5, 'l': [9] * 5},
                          {'walk': 'before the standout step', 'n': 30, 'g': [9] * 5, 'l': [9] * 5}])
    assert ch['trade'][0] == (0.1, 1.0) and ch['battlers'] == ((0.0, 1.0), (0.0, 1.0)), 'its own passes only; the odd records left out'
    assert 1 < job_ucl(*ch['pokedex'][1], 30) < 2, 'a loss seen in 1 pass of 7 is routine; two in one pass are not'
    assert job_ucl(*ch['pokedex'][1], 2) < 1, 'the same loss in a pass of 2 copies is not routine'
    assert job_chart([dict(s, g=[0, 0, 0, 3 + 40 * (t % 2), 0]) for t, s in enumerate(own)])['trade'][0][1] > 3, 'a job that swings gets wider limits'
    assert job_chart(own[:JOB_SIGMA_MIN])['trade'][0][0] == (JOB_SEED_X['trade'][0] + 3 * JOB_SIGMA_MIN) / (JOB_SEED_N + 30 * JOB_SIGMA_MIN), \
        'under %d passes of its own: counted with the backtest' % JOB_SERIES_MIN
    name = job_namer(P2, C2, X)
    assert name(('slot', 'gl', 'raichu'), None, 3) == 'Raichu GL #1' and name(('best', 25, 0), 30, 42) == 'best Pikachu 67% -> 93%'
    assert name(('built', 'b1')) == 'Eevee 14/14/14 CP 1,200 (powered up)', name(('built', 'b1'))
    assert name(('look', 25, 0, False, 0, 0, 0, 0, 0, 0)) == 'plain Pikachu' and name(('xxl', 'FAMILY_PIKACHU'), None, 1080) == 'XXL Pikachu line 1,080 pts'
    assert name(('built', 'e1')) == 'Raichu 12/12/12 CP 900 (you evolved it)', name(('built', 'e1'))
    assert name(('rt_shiny', 25, 0, True, 0, 0, 0, 0, 0, 0), 1, 2) == 'spare shiny Pikachu x1 -> x2', 'one "shiny", not two'
    assert name(('align', 25, 0, 1)) == 'Pikachu in the shadow dex' and name(('look', 25, 0, False, 1, 0, 0, 0, 0, 0)) == 'shadow Pikachu'
    # the block: real = you did it, a rule change did it, or routine catching and culling moved more than the chart allows
    wide, tight = {j: ((1.0, 1.0), (1.0, 1.0)) for j in JOBS}, {j: ((0.0, 1.0), (0.0, 1.0)) for j in JOBS}
    head = '**Did your collection get better?** '
    assert job_lines(r1, tight, name, '10:00 -> 10:05') == [
        head + 'Nothing real changed (walk 10:00 -> 10:05): Battlers +0, Trophies +0, Pokedex +0, Trade stock +0, Projects +0 '
        '-- routine catching and culling, inside its normal range.'], 'an equal swap and a label move: one line, whatever the chart'
    ln = job_lines(r2, wide, name, '10:00 -> 10:05')
    assert ln[0] == head + 'Mixed: better Pokedex +2, Projects +1; worse Trade stock -2 (walk 10:00 -> 10:05).', ln[0]
    assert ln[3] == ("- **Projects +1: real** (your doing): your power-ups +1 -- Eevee 5/5/5 CP 700 (powered up); your evolutions +1 "
                     "-- Raichu 12/12/12 CP 900 (you evolved it); the cull's pile -1 -- lost Eevee 14/14/14 CP 1,200 (powered up)."), ln[3]
    assert ln[2].startswith('- **Trade stock -2: real** (your doing): your evolutions -1 -- lost ') and len(ln) == 5, ln   # its losses first
    assert ln[4] == '- Routine, inside its normal range: Battlers +0, Trophies +0.', ln[4]
    assert '(your doing; unusual: 1 lost, normal is none for 2 new or changed Pokemon)' in job_lines(r2, tight, name, '10:00 -> 10:05')[3]
    l3 = job_lines(r3, wide, name, '10:00 -> 10:05')
    assert l3[0] == head + 'No: Pokedex -3 (walk 10:00 -> 10:05).' and l3[1].startswith('- **Pokedex -3: real** (a rule or ranking change): a rule or ranking change -3 -- lost '), l3
    r5 = run(bag(a1), bag(a1, b2))                       # a catch the cull keeps: routine, unless the chart says it never happens
    assert job_lines(r5, wide, name, '10:00 -> 10:05')[0].startswith(head + 'Nothing real changed') and r5['jobs']['pokedex']['rg'] == 3
    l5 = job_lines(r5, tight, name, '10:00 -> 10:05')
    assert l5[0] == head + 'Yes: Pokedex +3 (walk 10:00 -> 10:05).', l5[0]
    assert l5[1].startswith('- **Pokedex +3: real** (unusual: 3 gained, normal is none for 1 new or changed Pokemon): your catches +3 -- '), l5[1]
    e2 = mk('e2', 'Raichu', 26, (0, 15, 15), creation_date=c1['creation_date'], cp=900, gl_chain_ranks='raichu:1(100.00%)')
    r6 = run(bag(a1, c1), bag(a1, e2))     # your 0/15/15 Pikachu, evolved: the trophy moved to the next stage -- a total of zero
    assert r6['jobs']['trophies']['parts']['evolve'] == 0 and r6['jobs']['trophies']['net'] == 0
    l6 = job_lines(r6, wide, job_namer(bag(a1, c1), bag(a1, e2), X), '10:00 -> 10:05')
    assert '- **Trophies +0: real** (your doing): your evolutions +0 -- 0/15/15 Raichu, lost 0/15/15 Pikachu.' in l6, l6
    l4 = job_lines(r4c, wide, job_namer(bag(a1, b1), bag(a1, b1, t1), X), '10:00 -> 10:05')   # the trade the cull piled at once
    assert l4 == [head + 'No net change (walk 10:00 -> 10:05).',
                  "- **Projects +0: real** (your doing): your trades and new builds +1 -- Eevee 9/7/8 CP 500 (traded); "
                  "the cull's pile -1 -- lost Eevee 9/7/8 CP 500 (traded).",
                  '- Routine, inside its normal range: Battlers +0, Trophies +0, Pokedex +0, Trade stock +0.'], l4
    # 5b. a STANDOUT catch (2026-11-18): a new hundo, a shiny, a new #1 or a new best at its stage is real by itself and the
    #     verdict names it; every other catch stays routine. The facts are the ones What improved prints in bold
    st_of, t1 = (lambda r: (r['species_name'].lower(), 0)), (lambda r: [('gl', 'raichu')] if r['gl_rank'] == 1 else [])
    hd, be, lo = mk('e5', 'Pikachu', 25, (15, 15, 15), cp=560), mk('e6', 'Eevee', 133, (10, 10, 10)), mk('e7', 'Eevee', 133, (9, 9, 9))
    fs, k1, sh = mk('e8', 'Raichu', 26, (12, 12, 12)), mk('e9', 'Pikachu', 25, (0, 15, 15), gl_rank=1), mk('ea', 'Raichu', 26, (1, 1, 1), fresh_shiny=1)
    Pm, new7 = bag(a1, b2), [hd, be, lo, fs, k1, sh]
    og = {r['uid_hex']: None for r in new7}
    mk7 = new_copy_marks(new7, og, Pm, st_of, t1)
    assert mk7['e5'] == {'hundo': True, 'top1': [], 'best': False}, 'a hundo is a new hundo, not also a new best'
    assert mk7['e6']['best'] and not mk7['e7']['best'], 'only the best new copy of a stage can be the new best'
    assert not mk7['e8']['best'] and not mk7['ea']['best'], 'the first copy of a stage beats nothing; a shiny is never "the new best"'
    assert mk7['e9']['top1'] == [('gl', 'raichu')] and not mk7['e9']['best'], mk7['e9']
    assert not any(new_copy_marks([be], {'e6': None}, bag(a1, dict(b2, iv_total=40)), st_of, t1)['e6'].values()), 'a 67% Eevee under your 89% one'
    Cm = bag(a1, b2, *new7)
    assert job_standout(Cm, og, {'ea'}, mk7) == {'e5', 'e6', 'e9'}, 'a hundo, a new best, a #1; the shiny went to the pile'
    assert job_standout(Cm, dict(og, e5=a1), set(), mk7) == {'e6', 'e9', 'ea'}, 'a copy you evolved is your evolution, not a catch'
    C7 = bag(a1, b2, hd, lo)
    r7, name7 = run(Pm, C7, standout={'e5'}), job_namer(Pm, C7, X)
    assert (part(r7, 'trophies', 'standout'), part(r7, 'pokedex', 'standout'), part(r7, 'pokedex', 'catch')) == (1, 1, 1), r7['jobs']
    assert (r7['jobs']['trophies']['rg'], r7['jobs']['pokedex']['rg']) == (0, 1), 'only the other catch is the routine chart\'s'
    l7 = job_lines(r7, wide, name7, '10:00 -> 10:05')
    assert l7[0] == head + 'Yes: Trophies +1, Pokedex +2, Trade stock +2 (walk 10:00 -> 10:05).', l7[0]
    assert l7[1] == '- **Trophies +1: real** (a standout catch): your standout catches +1 -- hundo Pikachu.', l7[1]
    assert l7[2] == ('- **Pokedex +2: real** (a standout catch): your standout catches +1 -- best Pikachu 93% -> 100%; '
                     'your catches +1 -- best Eevee 33% -> 60%.'), l7[2]
    assert job_lines(run(Pm, C7), wide, name7, '10:00 -> 10:05')[0].startswith(head + 'Nothing real changed'), 'none marked: routine, as before'
    assert r7['still'] == [], 'a standout catch that moved a job needs no sentence of its own'
    s0, sb = mk('eb', 'Raichu', 26, (10, 10, 10), fresh_shiny=1), mk('ec', 'Raichu', 26, (1, 1, 1), fresh_shiny=1)
    P8, C8 = bag(a1, b2, s0), bag(a1, b2, s0, sb)
    r8 = run(P8, C8, standout={'ec'})                    # a second shiny of a look you hold: it stands out and changes no job
    assert r8['still'] == [('look',) + _job_look(sb, X)] and not any(any(v['parts'].values()) for v in r8['jobs'].values()), r8['still']
    l8 = job_lines(r8, wide, job_namer(P8, C8, X), '10:00 -> 10:05')
    assert l8 == [head + 'Nothing real changed (walk 10:00 -> 10:05): Battlers +0, Trophies +0, Pokedex +0, Trade stock +0, Projects +0 '
                  '-- routine catching and culling, inside its normal range. Your standout catch changed none of the five jobs -- '
                  'you already hold one as good: shiny Raichu.'], l8
    bt = mk('ed', 'Eevee', 133, (9, 9, 9), fresh_shiny=1, is_traded=1)
    assert job_standout(bag(a1, b2, bt), {'ed': None}, set(), {}) == set(), 'a shiny traded to you is your trade, not a catch'
    # 6. a band is filled whoever holds it, and each copy you built is its own item: equal plain copies move nothing, whatever the uids
    cpv = lambda i: int((193 + 15) * (151 + 15) ** 0.5 * (155 + 15) ** 0.5 * cpm_table.CPM[i] ** 2 / 10)
    li = next(i for i in range(len(cpm_table.CPM) - 1) if cpv(i) <= 500 < cpv(i + 1))
    for lo, hi in (('d1', 'd2'), ('d9', 'd0')):
        plain = mk(lo, 'Raichu', 26, (15, 15, 15), level=1 + li / 2, cp=cpv(li))
        built_ = mk(hi, 'Raichu', 26, (15, 15, 15), level=1 + li / 2, cp=cpv(li), is_powered_up=1, creation_date='2026-11-15T09:00:00Z')
        assert job_items([plain, built_], set(), X)['projects'] == {('band', 'raichu', 'LC'): 1, ('built', hi): 1}
        assert run(bag(plain, built_), bag(built_))['jobs']['projects']['net'] == 0, 'a plain duplicate released: nothing lost'
        assert run(bag(plain, built_), bag(plain))['jobs']['projects']['parts']['release'] == -1, 'your build released: -1'
        assert run(bag(built_), bag(built_, plain))['jobs']['projects']['net'] == 0, 'a plain duplicate caught: nothing gained'
    assert [_job_move_name(m) for m in ('COUNTER_FAST', 'HIDDEN_POWER_FAST', 'TECHNO_BLAST_WATER', 'TECHNO_BLAST_DOUSE', 'PSYSTRIKE')] == \
        ['COUNTER', 'HIDDEN_POWER', 'TECHNO_BLAST', 'TECHNO_BLAST', 'PSYSTRIKE'], 'the walk and pvpoke spell a move the same way'
    # 7. the evolved-copies seed reads the walk snapshots in memory -- a WAL-mode file too
    d = tempfile.mkdtemp(prefix='cull_jobs_')
    try:
        snaps = {}
        for n, (st, rows) in enumerate((('2026-11-16_100000', [('aa', 1, 2, 3, 't1'), ('bb', 4, 5, 6, 't2')]),
                                         ('2026-11-16_100500', [('cc', 1, 2, 3, 't1'), ('bb', 4, 5, 6, 't2')]))):
            p = os.path.join(d, 'x%d.db' % n)
            c = sqlite3.connect(p)
            if n:
                c.execute('PRAGMA journal_mode=WAL')
            c.execute('CREATE TABLE pokemon (uid_hex TEXT, iv_atk INT, iv_def INT, iv_sta INT, creation_date TEXT, in_bag INT)')
            c.executemany('INSERT INTO pokemon VALUES (?, ?, ?, ?, ?, 1)', rows)
            c.commit()
            c.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            c.close()
            snaps[st] = p + '.gz'
            with open(p, 'rb') as f, _gz.open(snaps[st], 'wb') as g:
                g.write(f.read())
        assert job_seed_built(snaps, '2026-11-16_100500') == ({'cc'}, 'all')
        assert job_seed_built(snaps, '2026-11-16_100500', budget=0) == ({'cc'}, 'all'), 'no time left: still one pair a pass'
        bad = os.path.join(d, 'bad.gz')
        with open(bad, 'wb') as f:
            f.write(b'not a snapshot')
        three = {'2026-11-16_100000': snaps['2026-11-16_100000'], '2026-11-16_100200': bad, '2026-11-16_100500': snaps['2026-11-16_100500']}
        assert job_seed_built(three, '2026-11-16_100500') == ({'cc'}, 'all'), 'an unreadable walk is skipped: the pair spans it'
        assert job_seed_built(dict(three, **{'2026-11-16_100900': bad}), '2026-11-16_100900') == ({'cc'}, 'all')
        assert job_seed_built({'2026-11-16_100000': bad}, '2026-11-16_100000') == (set(), 'all')
    finally:
        shutil.rmtree(d, ignore_errors=True)


if __name__ == '__main__':
    if '--selftest' in sys.argv:
        _selftest(); sys.exit(0)
    sys.exit(main())
