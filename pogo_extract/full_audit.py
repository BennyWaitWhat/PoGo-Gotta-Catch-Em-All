"""ONE-COMMAND full audit: recrawl -> the audits IN PARALLEL -> hard gate -> sync -> verify.

    python full_audit.py              # full cycle
    python full_audit.py --no-sync    # audit only (read-only, never touches the phone's tags)
    python full_audit.py --skip-crawl # audit the CURRENT db (no recrawl)

Why this exists (user 2026-08-29 "There has to be a faster way"): the cycle used to be 5+ separate
round-trips with the audits run one after another. They are READ-ONLY sqlite scripts that share
nothing, so they run concurrently here; only the phone-bound steps (recrawl / sync / verify) stay
serial, because Frida is a single-attach resource and two attaches collide.

HARD GATE: the Transfer pile is the ONE irreversible output. If ANY audit fails, the sync does NOT run.
"""
import json, os, re, subprocess, sys, time, urllib.request
sys.stdout.reconfigure(encoding='utf-8', errors='replace')
ROOT = os.path.dirname(os.path.abspath(__file__)); os.chdir(ROOT)
API = 'http://127.0.0.1:%d' % int(os.environ.get('DASH_PORT') or 8765)   # moves off a foreign listener, see ensure_dashboard
PY = sys.executable
t0 = time.time()
_SAID = []                              # (seconds, text) of every say() line -- the phase timers read it
def el(): return '%5.1fs' % (time.time() - t0)
def say(s):
    _SAID.append((time.time() - t0, s))
    print('[%s] %s' % (el(), s), flush=True)

# PHASE TIMES + BUDGETS (Benny 2026-11-07: "Leave phase timers in full_audit.py (no new script) and a time budget per phase
# that flags a slowdown"). A phase ends at its last marker line. Budgets sit above the slowest typical pass of the 30 logged
# 10-29..11-07 (medians: walk 36.5 s, sync 11.5 s, post-push 11.3 s, audits 5.2 s, whole pass 70.7 s). A flag never fails a pass.
PHASES = [('dashboard', r'^dashboard started', 5), ('gamemaster', r'^gamemaster:', 15), ('walk', r'^recrawl', 60),
          ('tripwires', r'^bag \d', 5), ('audits', r'^(TRANSFER PRE-FLIGHT|AUDIT GATE)|^.{15} (PASS|FAIL)  ', 12),
          ('sync', r'^sync: ', 25), ('post-push', r'^retire: ', 30), ('verify', r'^VERIFY', 5),
          ('pages', r'^(gen_bag_pulse|dashboard stopped)', 15)]
PASS_BUDGET = 120


def phase_line(said):
    """'PHASES: walk 36.5 s, ... | whole pass 70.7 s [| SLOW: ...]' from (seconds, text) lines; None when no walk ran."""
    ends = {}
    for sec, text in said:
        for name, rx, _b in PHASES:
            if re.search(rx, text):
                ends[name] = max(ends.get(name, 0.0), sec)
    if 'walk' not in ends:
        return None
    out, slow, last = [], [], 0.0
    for name, _rx, budget in PHASES:
        if name in ends:
            d, last = ends[name] - last, ends[name]
            out.append('%s %.1f s' % (name, d))
            if d > budget:
                slow.append('%s %.1f s > %d s' % (name, d, budget))
    if last > PASS_BUDGET:
        slow.append('whole pass %.1f s > %d s' % (last, PASS_BUDGET))
    return 'PHASES: %s | whole pass %.1f s%s' % (', '.join(out), last, (' | SLOW: ' + '; '.join(slow)) if slow else '')

def api(path, method='GET', body=None, timeout=30):
    req = urllib.request.Request(API + path, method=method,
                                 data=(json.dumps(body).encode() if body is not None else None),
                                 headers={'Content-Type': 'application/json'})
    return json.load(urllib.request.urlopen(req, timeout=timeout))

def _port_open(timeout=0.25):
    """Raw TCP probe of the dashboard port. A closed port is refused at once here, while an HTTP request to it costs
    ~2 s on Windows (the refused connect is retried) -- half of every cull's 4 s 'dashboard started'."""
    import socket
    try:
        socket.create_connection(('127.0.0.1', int(API.rsplit(':', 1)[1])), timeout=timeout).close()
        return True
    except OSError:
        return False

_DASH = {'proc': None}          # the dashboard THIS run started (None = it was already up, or never started)
_WARN_LINE = re.compile(r'^\s+! |\[WARN\]|\*\*\* WARN|^ROOM SHORT')     # a say() line that is a warning (finish_step counts them)


def finish_step(rc):
    """THE LAST MILE, IN THE SAME COMMAND (2026-09-29, workflow review): after a full pass the two pages
    (gen_artifacts.py, gen_bag_pulse.py) were regenerated and the dashboard stopped by hand, three separate steps
    every cull. Now: pages on a clean pass (fail-soft, never the cull's rc), then the dashboard this run started is
    stopped on EVERY exit path -- pass, gate failure or crash -- unless --keep-dashboard. Publishing Bag Pulse stays
    a human/assistant step (it needs the artifact tool)."""
    argv = sys.argv[1:]
    if rc == 0 and '--audits-only' not in argv and '--no-sync' not in argv and '--no-pages' not in argv:
        # the dashboard pages feed neither the report nor Bag Pulse: written in the background (user 2026-10-29, "the
        # report process, it takes too long" -- 9 s of every pass). shortcut: a failure there prints nowhere; check the
        # art_*.html times if the dashboard looks stale.
        try:
            subprocess.Popen([PY, 'gen_artifacts.py'], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
            say('gen_artifacts: started in the background')
        except Exception as _e:
            say('gen_artifacts: skipped (%s)' % _e)
        for sc in ('gen_bag_pulse.py',):
            try:
                _p = subprocess.run([PY, sc], capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=600)
                _last = [l for l in (_p.stdout or '').splitlines() if l.strip()]
                say('%s: %s' % (sc[:-3], (_last[-1][:150] if _last else 'rc=%d' % _p.returncode) if _p.returncode == 0
                                else 'rc=%d %s' % (_p.returncode, ((_p.stderr or '').strip().splitlines() or ['?'])[-1][:150])))
            except Exception as _e:
                say('%s: skipped (%s)' % (sc[:-3], _e))
    if _DASH['proc'] is not None and '--keep-dashboard' not in argv:
        try:
            _DASH['proc'].terminate()
            say('dashboard stopped (started by this run)')
        except Exception as _e:
            say('dashboard: could not stop it (%s)' % _e)
    # THE WHOLE PASS'S WARNINGS, COUNTED ONCE (2026-11-17). The one count the pass printed was the structural audit's own
    # "(0 BLOCK, 0 WARN)", and that was relayed as the pass's for a whole evening while three warnings stood right beside it.
    _nw = sum(1 for _t, _s in _SAID if _WARN_LINE.search(_s))
    say('WARNING LINES THIS PASS: %d%s' % (_nw, ' -- each one is printed above; read and relay every one' if _nw else ''))
    _pl = phase_line(_SAID)
    if _pl:
        say(_pl)


def ensure_dashboard():
    global API
    if _port_open():
        try:
            api('/api/health', timeout=6); return 'up'
        except Exception:
            # SOMETHING ELSE HOLDS THE PORT (2026-09-26: another Claude session's `python -m http.server 8765` answered 404
            # on 127.0.0.1 and the cull died on "dashboard would not start"). Never fight it: take the next free port and
            # hand it to dashboard.py through DASH_PORT (it reads that already).
            base = int(API.rsplit(':', 1)[1])
            for p in range(base + 1, base + 11):
                API = 'http://127.0.0.1:%d' % p
                if not _port_open():
                    os.environ['DASH_PORT'] = str(p)
                    break
                try:
                    api('/api/health', timeout=3); return 'up on %d' % p     # our own dashboard, moved here earlier
                except Exception:
                    continue
            else:
                raise RuntimeError('ports %d-%d are all taken by something that is not the dashboard' % (base, base + 10))
    _DASH['proc'] = subprocess.Popen([PY, 'dashboard.py'], stdout=open('dashboard_run.log', 'w'), stderr=subprocess.STDOUT)
    deadline = time.time() + 60          # the CLOCK bounds the wait (the old loop was 15 x (2 s + ~2 s refusal) ~ 60 s)
    while time.time() < deadline:
        time.sleep(0.25)
        if not _port_open():
            continue
        try:
            api('/api/health', timeout=5); return 'started'
        except Exception:
            pass
    raise RuntimeError('dashboard would not start within 60 s')

def run_job(path, body=None, label='', on_poll=None):
    """POST a dashboard job and poll to completion. Returns (rc, log). on_poll(job) sees every poll of a running job."""
    api(path, 'POST', body if body is not None else {})
    while True:
        time.sleep(0.25)             # was 1 s: a finished job was noticed ~0.5 s late on average (speed study 2026-09-24)
        j = api('/api/job', timeout=10)
        if on_poll and j.get('running'):
            on_poll(j)
        if not j.get('running'):
            _log = j.get('log') or ''
            try:      # 2026-09-24: the job log lived only in the dashboard process -- a failed recrawl's last lines were
                #       lost the moment the dashboard was stopped. Keep every job's log on disk, one file per job name.
                open(os.path.join('system', 'analysis', 'last_job_%s.log' % path.strip('/').replace('/', '_')), 'w',
                     encoding='utf-8', errors='replace').write('rc=%s at %s\n%s' % (j.get('rc'), time.strftime('%Y-%m-%d %H:%M:%S'), _log))
            except Exception:
                pass
            return j.get('rc'), _log


# THE JOB LOG'S WARNINGS, IN THE CULL'S OWN OUTPUT (2026-09-29, H06-2). The walk and the sync are built FAIL-SOFT: a
# step that cannot read something keeps the previous file / the prior tag mirror / the old dex, skips the purge, or
# proceeds past a gate error -- and says so with a [WARN] / FAILED / KEEPING / skipped line in its job log. But this
# script printed only "recrawl ok" and the sync's 'apply_changes' / 'All tags in sync' lines, so every one of those
# lines died in a log file nobody opened (the live one on 2026-09-29 held an is_egg [WARN], a [live_graph] rebuild
# notice and keep_policy's "oracle export skipped" -- the last one failing every pass since 2026-09-20). A fail-soft
# step is only safe when someone hears it: echo them, every pass.
import re as _re
_JOB_WARN = _re.compile(
    r'\[WARN\]|\bWARN(?:ING|INGS)?\b|\bERROR\b|FAILED|\bfailed\b|\bthrew\b|COULD NOT|\bcould not\b|NOT written|not written|'
    r'not updated|unreadable|\bunread\b|unavailable|KEEPING|\bkeeping\b|left in place|disagrees|SKIPPED|skipped[:(]|'
    r'skipped \(|STALE|^!|\*\*\*|\[live_graph\]|\bdeferred\b|\bignored\b|IGNORED|account: None|UNREADABLE|NOT VERIFIED|'
    # R-B review: rc-0 fail-soft lines the list missed -- "Remote Trade NOT confirmed", sync_post_tags' "not verified",
    # sync_remote_trade's "partial apply -- the DB mirror was NOT rewritten", keep_policy's [GUARD] holds
    r'NOT confirmed|\bnot verified\b|NOT rewritten|partial apply|\[GUARD\]')
_JOB_WARN_ROUTINE = _re.compile(r'\bskipped \d+ (?:pid0|eggs)\b'      # every walk skips the egg / pid0 entries by design
                                r'|\(warm-up threw, ignored'           # the sacrificial first call of a fresh session
                                r'|^Remote Trade: same \d+ offers'     # the re-verify skip, already in the summary line
                                # (2026-12-04) the game rebuilt its service graphs and live_graph READ THE LIVE ONE: by
                                # design, not a step that kept going past a failure. It printed once per attach (4 `!`
                                # lines in the 12-02 22:48 cull); 'walk freshness' says it once per pass, and a graph
                                # it can NOT tell apart still raises GraphRefusal and stops the pass.
                                r'|\[live_graph\] the game holds \d+ service graphs \(it rebuilt them without a restart\): '
                                r'reading the live one')
_JOB_TICK = _re.compile(r'^\[t\+\s*[\d.]+s\]\s*')                     # pogo_pipeline's timer prefix


def job_warnings(log):
    """Distinct warning lines of a dashboard job log, in order (timer prefix stripped)."""
    out, seen = [], set()
    for l in (log or '').splitlines():
        s = _JOB_TICK.sub('', l.strip()).strip()
        if s and _JOB_WARN.search(s) and not _JOB_WARN_ROUTINE.search(s) and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def echo_job_warnings(name, log, logfile, limit=100):
    """Print a job's warnings (or one line saying there were none -- silence must not be the only evidence)."""
    w = job_warnings(log)
    if not w:
        say('%s: no warnings in its log' % name)
        return w
    say('%s: %d WARNING line(s) in its log -- a step that kept going past a failure, or a game-state notice; read them before trusting this pass (full log %s):' % (name, len(w), logfile))
    for s in w[:limit]:
        say('  ! %s' % s[:220])
    if len(w) > limit:
        say('  ... %d more in %s' % (len(w) - limit, logfile))
    return w


def _done_text(pile, sync_log):
    """'N tagged for Transfer' with N = what the GAME read back after the push (prune's verify line in this pass's sync log),
    not the pile file's length: a fresh hatch still flagged isEgg_ or a locked buddy / gym / showcase mon is in the file and
    not in the tag (2026-11-10: file 14, tag 13, and the phone's CULL NOW status said 14). cull_button.parse_cull reads
    'DONE -- N tagged for Transfer': that shape stays."""
    try:
        import cull_report as _cr
        _rb = _cr._transfer_readback(sync_log or '')
    except Exception:
        _rb = None
    if _rb and _rb[2]:
        return '%d tagged for Transfer (+%d in the pile the game has not tagged yet)' % (_rb[0], len(_rb[2]))
    return '%s tagged for Transfer' % pile


def state():
    """Bag/pile counters for the progress line. Storage cap is best-effort.

    The cap read used to be a bare json.load(...)['max_pokemon_storage']. player_state.json is written
    by read_player_state.py, so it is absent on a fresh checkout and stale-or-missing whenever that
    step failed -- and a KeyError/FileNotFoundError here aborted the whole run with a traceback instead
    of a diagnosis. It aborts BEFORE run_audits and before any sync, so it was fail-closed and never
    unsafe; it was just unreadable. autocull_watch.py already degrades gracefully on the same file.
    NEVER hardcode a fallback capacity: a hardcoded 11150 was wrong by ~2x (real value 5700)."""
    import sqlite3
    con = sqlite3.connect('pokemon.db')
    try:
        q = lambda s: con.execute(s).fetchone()[0]
        try:
            cap = json.load(open('player_state.json'))['max_pokemon_storage']
        except Exception as e:
            cap = None
            say('capacity UNKNOWN (player_state.json: %s) -- run read_player_state.py' % e)
        # THIS WALK'S CAP, OR SAY WHOSE (2026-09-29, H06-6). The walk's cap read is fail-soft: on any error it keeps the
        # PREVIOUS player_state.json, which carries no timestamp -- so this line printed an old cap and a free count off by
        # every storage upgrade since, as this pass's (the cull skill quotes it: "Bag and free-slot counts come only from
        # this pass's walk"). Same freshness rule as the engine's candy / item budget (evolvable_forms._walk_fresh).
        cap_old = None
        if cap is not None:
            try:
                import evolvable_forms as _efx
                _wk = q('SELECT MAX(last_scanned) FROM pokemon WHERE in_bag=1')
                if _wk and not _efx._walk_fresh('player_state.json', 7200, _wk):
                    cap_old = time.strftime('%Y-%m-%d %H:%M', time.localtime(os.path.getmtime('player_state.json')))
            except Exception as e:
                cap_old = 'unknown age (%s)' % e
        try:
            pile = len(open('system/analysis/tagsets/Transfer.txt').read().split())
        except FileNotFoundError:
            pile = None
        return dict(bag=q('SELECT COUNT(*) FROM pokemon WHERE in_bag=1'), cap=cap,
                    hundos=q('SELECT COUNT(*) FROM pokemon WHERE in_bag=1 AND iv_total=45'),
                    nundos=q('SELECT COUNT(*) FROM pokemon WHERE in_bag=1 AND iv_total=0'),
                    pile=pile, cap_old=cap_old)
    finally:
        con.close()

# audit name -> (script, the substring its OWN verdict line must contain when it passes)
def _read_by_walk(read_local, fmt):
    """Was a walk-output file written by the walk being judged? Its own read time (LOCAL, in `fmt`) against pokemon.db
    MAX(last_scanned), which the walk stamps BEFORE every in-walk read step. False = that fail-soft step left the
    PREVIOUS file in place; None = cannot tell. (2026-09-29, H04: 'read this pass' meant 'written under 45 min ago',
    so a failed read right after another pass was reported as this pass's, and the enum news of the previous scan was
    re-announced as this scan's.)"""
    try:
        import sqlite3 as _sq
        _c = _sq.connect('file:pokemon.db?mode=ro', uri=True)
        try:
            _ws = _c.execute('SELECT MAX(last_scanned) FROM pokemon WHERE in_bag=1').fetchone()[0]
        finally:
            _c.close()
        if not _ws or not read_local:
            return None
        _r = time.mktime(time.strptime(str(read_local)[:19], fmt))
        _w = time.mktime(time.strptime(str(_ws)[:19], '%Y-%m-%dT%H:%M:%S'))
        return _w - 5 <= _r <= _w + 900     # R-B review: a file much NEWER than the walk is another walk's / trainer's
    except Exception:
        return None


def game_news_step():
    """What the game added since the last scan, and whether the game itself updated (2026-09-23, user: "you're
    always falling behind on that"). Reads the recrawl's enum summary + the installed version. Never fails a cull."""
    _enum_fresh = None
    try:
        _p = os.path.join('system', 'analysis', 'enum_refresh.json')
        _s = json.load(open(_p, encoding='utf-8')) if os.path.exists(_p) else {}
        _lbl = {'Form': 'form', 'Costume': 'costume', 'LocationCard': 'card/background', 'HoloPokemonMove': 'move'}
        _bits, _bad = [], []
        for _k, _v in (_s.get('enums') or {}).items():
            if _v.get('status') != 'ok':
                _bad.append('%s %s' % (_lbl.get(_k, _k), _v.get('status')))
            elif _v.get('new'):
                _n = list(_v['new'].values())
                _bits.append('%d %s%s (%s%s)' % (len(_n), _lbl.get(_k, _k), '' if len(_n) == 1 else 's',
                                                 ', '.join(_n[:6]), ', ...' if len(_n) > 6 else ''))
        _enum_fresh = _read_by_walk(_s.get('ts'), '%Y-%m-%dT%H:%M:%S')
        if _enum_fresh is not True:     # False = the previous walk's summary; None = no summary / no ts (R-B review)
            say('new in the game: NOT CHECKED this scan -- %s' % (
                ("the in-walk enum refresh wrote no summary (the last one is from %s; its news and problems are not this "
                 "scan's)" % _s.get('ts')) if _enum_fresh is False else
                'no enum summary tied to this walk (%s)' % (_s.get('ts') or ('enum_refresh.json missing' if not _s else 'no ts'))))
        else:
            say('new in the game: %s' % ('; '.join(_bits) if _bits else 'no new forms, costumes, cards or moves'))
            if _bad:
                say('  enum refresh problems: %s' % '; '.join(_bad))
    except Exception as _e:
        say('new in the game: not checked (%s)' % _e)
    try:
        import pogo_il2cpp as _pg
        _o = subprocess.run(['adb', '-s', _pg.ADB_TARGET, 'shell', 'dumpsys package com.nianticlabs.pokemongo'],
                            capture_output=True, text=True, timeout=30).stdout
        _v = next((l.split('=', 1)[1].strip() for l in _o.splitlines() if 'versionName=' in l), None)
        _c = next(((l.split('versionCode=', 1)[1].split() or [None])[0] for l in _o.splitlines() if 'versionCode=' in l), None)
        # when the game was last INSTALLED (phone local time). That is not when it last CHANGED: the same version installed
        # again moves it too (0.435.2 twice on 2026-11-18), so gm_guard.game_version_record also keeps `since`, the install
        # time of the first pass that saw this version (name + code). I2.7 holds the game master's batch time against that
        _u = next((l.split('=', 1)[1].strip() for l in _o.splitlines() if 'lastUpdateTime=' in l), None)
        _vp = os.path.join('system', 'analysis', 'game_version.json')
        _pdoc = json.load(open(_vp, encoding='utf-8')) if os.path.exists(_vp) else {}
        _prev = _pdoc.get('version')
        # Pokemod too (2026-09-24): the +178 XXL bonus and the on-screen showcase formula come from ITS agent, so an
        # update means size_line.showcase_points must be re-matched against a screen before an XXL change is trusted
        _o2 = subprocess.run(['adb', '-s', _pg.ADB_TARGET, 'shell', 'dumpsys package com.pokemod.app.public'],
                             capture_output=True, text=True, timeout=30).stdout
        _pm = next((l.split('=', 1)[1].strip() for l in _o2.splitlines() if 'versionName=' in l), None)
        if _v:
            if _prev and _prev != _v:
                say('GAME UPDATED %s -> %s: forms/costumes/cards/moves %s; offsets and the Pokemod map may need a check'
                    % (_prev, _v, 'were re-read this scan' if _enum_fresh is True else
                       'were NOT re-read this scan (no enum summary from this walk) -- recrawl before trusting new-form handling'))
            if _pm and _pdoc.get('pokemod') and _pdoc.get('pokemod') != _pm:
                say('POKEMOD UPDATED %s -> %s: re-verify size_line.showcase_points against a Pokemod screen before trusting '
                    'any XXL top-2 change (its showcaseScoreMath is where the +178 XXL bonus comes from)' % (_pdoc.get('pokemod'), _pm))
            import gm_guard as _ggv
            json.dump(_ggv.game_version_record(_pdoc, _v, _c, _u, _pm, time.strftime('%Y-%m-%d %H:%M')),
                      open(_vp, 'w', encoding='utf-8'))
    except Exception as _e:
        say('game version: not read (%s)' % _e)


def walk_freshness_step():
    """THE WALK TRIPWIRES' VERDICT, EVERY PASS (H03, 2026-09-29). A frozen walk is complete and full-size, so the
    'rescanned N/N' line, the 11 audits and the sync's reconcile all agree with it -- the 05:06 / 05:09 / 05:11 passes
    printed "recrawl ok", 5661/5661 rescanned, ALL AUDITS PASS, "All tags in sync" and "VERIFY OK" over a graph the game
    had abandoned at 04:59:53. Two lines that do NOT re-read the walked objects:
      1. the pipeline's fingerprint verdict for this walk (walk_tripwires.check_graph / check_inventory): the inventory
         timestamp against the phone clock and the last pass, the lifetime counters, the catcher's own counter;
      2. the snapshot proof: a walk that missed catches a LATER walk shows already existed read a frozen bag -- it names
         every such pass (and so every "tagged / in sync / verified" line that was about stale objects). Offline, ~1 s.
    A STOP never reaches here (the recrawl exits 8). Never fails the cull on its own."""
    try:
        sys.path.insert(0, os.getcwd())
        import walk_tripwires as _wt
    except Exception as _e:
        say('walk freshness: NOT CHECKED (walk_tripwires unavailable: %s)' % _e)
        return
    try:
        import sqlite3 as _sq
        _c = _sq.connect('file:pokemon.db?mode=ro', uri=True)
        _walk = _c.execute("SELECT MAX(last_scanned) FROM pokemon WHERE in_bag=1").fetchone()[0]
        _c.close()
        fp = next((f for f in reversed(_wt.history()) if f.get('walk_iso') == _walk), None)
        if not fp:
            say('walk freshness: NOT RECORDED for the walk of %s -- nothing proves this walk read a live graph' % _walk)
        else:
            g = fp.get('graph') or {}
            age = (fp['phone_now_ms'] - g['ts']) / 1000.0 if fp.get('phone_now_ms') and g.get('ts') else None
            say('walk freshness: %s -- the inventory it read was updated %s before the walk; %s fresh catch(es) since the '
                'last pass%s' % (fp.get('verdict'), ('%.0f s' % age) if age is not None else '?',
                                 (fp.get('walk') or {}).get('new_since_prev'),
                                 ('; the game holds %d service graphs' % g['bags']) if (g.get('bags') or 0) > 1 else ''))
            for lv, code, msg in fp.get('findings') or []:
                if lv != 'INFO':
                    say('  ! %s: %s' % (code, msg))
    except Exception as _e:
        say('walk freshness: not checked (%s)' % _e)
    try:
        _seen_p = os.path.join('system', 'analysis', 'retro_frozen_seen.json')
        try:
            _seen = set(json.load(open(_seen_p, encoding='utf-8')))
        except Exception:
            _seen = set()
        found = _wt.retro_frozen(last_n=12)
        new = [f for f in found if f[0] not in _seen]
        for l in _wt.retro_lines(new):
            say('!! ' + l)
        say('frozen-walk proof (last 12 walks): %s' % (
            '%d NEW frozen walk(s) above' % len(new) if new else
            ('no new frozen walk (%d already reported)' % len(found)) if found else 'every walk saw every catch made before it'))
        json.dump(sorted(_seen | {f[0] for f in found}), open(_seen_p, 'w', encoding='utf-8'))
    except Exception as _e:
        say('frozen-walk proof: not run (%s)' % _e)


def showcase_change_step():
    """Did the showcase top-2 change since the previous pass? (user 2026-09-23: "needs to be check if anything
    changed"). Showcase.txt is rebuilt by every recrawl; this diffs it against the copy from the previous pass."""
    try:
        _cur_p = os.path.join('system', 'analysis', 'tagsets', 'XXL.txt')
        _prev_p = os.path.join('system', 'analysis', '_showcase_prev.txt')
        _cur = set(open(_cur_p).read().split()) if os.path.exists(_cur_p) else set()
        _prev = set(open(_prev_p).read().split()) if os.path.exists(_prev_p) else None
        if _prev is None:
            say('XXL showcase top-2: %d entries recorded (changes are reported from the next pass on)' % len(_cur))
        elif _cur == _prev:
            say('XXL showcase top-2: unchanged (%d entries)' % len(_cur))
        else:
            import sqlite3 as _sq
            _c = _sq.connect('file:pokemon.db?mode=ro', uri=True)
            def _nm(u):
                _r = _c.execute('SELECT species_name, iv_total, in_bag FROM pokemon WHERE uid_hex=?', (u,)).fetchone()
                return '%s %d%%%s' % (_r[0], round((_r[1] or 0) * 100 / 45), '' if _r[2] else ' (gone)') if _r else u[:8]
            _in = [_nm(u) for u in sorted(_cur - _prev)]
            _out = [_nm(u) for u in sorted(_prev - _cur)]
            _c.close()
            say('XXL showcase top-2 CHANGED: +%d (%s) -%d (%s)' % (len(_in), ', '.join(_in[:8]) + (' ...' if len(_in) > 8 else ''),
                                                              len(_out), ', '.join(_out[:8]) + (' ...' if len(_out) > 8 else '')))
        open(_prev_p, 'w').write('\n'.join(sorted(_cur)))
    except Exception as _e:
        say('showcase top-2: not checked (%s)' % _e)


def showcase_formula_step():
    """#5 EVERY PASS (user 2026-09-24: "5 should be done everytime"). The recrawl re-read the showcase formula's inputs
    from the GAME (showcase_gm_live.json: CONTEST_SETTINGS coefficients + flags, every bag stage's size bounds and
    pokedex numbers) and size_line now scores by them. This step says so in one line, and STOPS the pass (rc 7, before
    audits/sync) when the game's coefficients differ from what the engine assumes, the xxl adjustment is not the 1.0
    the flat +178 was matched under, or the CONTEST_SETTINGS shape (fields, flags, formula rows) changed since the
    previous pass -- every XXL winner would have to be re-ranked under a formula nobody has verified on a screen.
    Size-bound disagreements with the monthly file never stop anything: the live value wins and the XXL top-2 diff
    above shows the effect. A missing / stale live read is announced, never silently scored around."""
    try:
        sys.path.insert(0, os.getcwd())
        import size_line as _sl, keep_config as _kc, sqlite3 as _sq
        _p = os.path.join('system', 'analysis', 'showcase_gm_live.json')
        if not os.path.exists(_p):
            say('showcase formula: NO LIVE READ YET -- scoring from gamemaster_pokeminers.json (monthly dump); the recrawl step '
                'read_showcase_gm should write showcase_gm_live.json')
            return 0
        d = json.load(open(_p, encoding='utf-8'))
        _age = (time.time() - time.mktime(time.strptime(d['generated'], '%Y-%m-%d %H:%M:%S'))) / 60.0
        _this = _read_by_walk(d.get('generated'), '%Y-%m-%d %H:%M:%S')    # THE WALK decides "this pass", not 45 min (H04)
        _when = ('read this pass' if _this else
                 ('NOT READ THIS WALK -- the in-walk read failed; scored and compared on the read of %s (%.0f min ago)'
                  % (d['generated'], _age)) if _this is False else ('read %s, %.0f min ago' % (d['generated'], _age)))
        _ct = d.get('contest') or {}
        c = (_ct.get('coefficients') or [{}])[0]
        w = _kc.showcase_weights()
        want = (round(w['height'] * 1000), round(w['weight'] * 1000), round(w['iv'] * 1000))
        got = tuple(c.get(k) for k in ('heightCoefficient', 'weightCoefficient', 'ivCoefficient'))
        xadj = c.get('xxlAdjustmentFactor')
        shape = {'fields': _ct.get('fields'), 'scalars': _ct.get('scalars'), 'formulas': _ct.get('contestScoreFormulas'),
                 'coefficients': [{k: v for k, v in x.items() if k != 'scalars'} for x in (_ct.get('coefficients') or [])]}
        _pp = os.path.join('system', 'analysis', '_showcase_gm_prev.json')
        prev = json.load(open(_pp, encoding='utf-8')) if os.path.exists(_pp) else None
        changed = []
        if any(g is None for g in got) or tuple(round(g) for g in got) != want:
            changed.append('coefficients: game %s vs engine %s' % (got, want))
        if xadj is not None and abs(xadj - 1.0) > 1e-9:
            changed.append('xxlAdjustmentFactor %s (the flat +%d XXL bonus was matched on screen under 1.0)' % (xadj, w['xxl_bonus']))
        if prev is not None:
            for k in ('fields', 'scalars', 'formulas', 'coefficients'):
                if prev.get(k) != shape.get(k):
                    changed.append('CONTEST_SETTINGS %s changed: %s -> %s' % (k, json.dumps(prev.get(k))[:160], json.dumps(shape.get(k))[:160]))
        st = _sl.live_status()
        _c = _sq.connect('file:pokemon.db?mode=ro', uri=True); _c.row_factory = _sq.Row
        _xxl = [r for r in _c.execute('SELECT * FROM pokemon WHERE in_bag=1 AND pokemon_size_category=5')]
        _c.close()
        _unk = sum(1 for r in _xxl if _sl.showcase_points(r) is None)
        say('showcase formula: game says %s/%s/%s, xxl adj %s -> engine scores %d/%d/%d +%d XXL; live size bounds %s/%s stages%s; '
            '%d XXL mons scored, %d without a template (protected); %s'
            % (got[0], got[1], got[2], xadj, want[0], want[1], want[2], w['xxl_bonus'], d.get('with_size_settings'), d.get('pairs'),
               (' (%d numbers differ from the monthly file -> live wins)' % st['diff_total']) if st.get('diff_total') else ' (all agree with the monthly file)',
               len(_xxl) - _unk, _unk, _when))
        if d.get('errors'):
            say('  live read notes: %s' % json.dumps(d['errors'])[:200])
        if changed:
            say('!! SHOWCASE FORMULA CHANGED IN THE GAME: ' + ' | '.join(changed))
            say('!! stopping before audits/sync -- re-match size_line.showcase_points against a Pokemod screen, then refresh '
                'system/analysis/_showcase_gm_prev.json')
            return 7
        json.dump(shape, open(_pp, 'w', encoding='utf-8'), indent=1)
        return 0
    except Exception as _e:
        say('showcase formula: not checked (%s)' % _e)
        return 0


# ONE FRIDA CLIENT AT A TIME (AutoCatcher session, 2026-09-24): three PoGo deaths today came 54 s - 2.5 min after a cull
# attached while the on-phone catcher was attached to the same gadget. Handshake: write a PHONE-clock deadline to
# CATCHER_PAUSE; the catcher lets go of the gadget (:27047) within ~2 s and stays off until the deadline passes or we
# write 0. The deadline is a dead-man switch -- a cull that dies never leaves the catcher off for more than `secs`.
CATCHER_PAUSE = '/data/local/tmp/pogo_pause'
_catcher_paused = [False]
# OFF since 2026-09-24 ~23:10 (user, via the AutoCatcher session: run the cull and the catcher AT THE SAME TIME). The
# known freeze was JS running inside a stopped GC world while the catcher's JS held Frida's one JS lock; the shared
# liveness walk now runs in C (pogo_il2cpp LV_SRC, verified identical to the JS walk on the phone). Set True to go back
# to pausing the catcher around every phone phase (the handshake code below is kept for that).
CATCHER_PAUSE_ENABLED = False


def catcher_pause(secs=90, wait=True):
    """Arm (or re-arm) the pause before a phone phase; with `wait`, hold until the catcher has detached (max ~10 s)."""
    if not CATCHER_PAUSE_ENABLED:
        return False
    try:
        import pogo_il2cpp as _pg
        subprocess.run(['adb', '-s', _pg.ADB_TARGET, 'shell',
                        "su -c 'echo $(( $(date +%%s) + %d )) > %s'" % (secs, CATCHER_PAUSE)],
                       capture_output=True, text=True, timeout=15)
        _catcher_paused[0] = True
        if not wait:
            return True
        for _ in range(20):
            n = subprocess.run(['adb', '-s', _pg.ADB_TARGET, 'shell', "su -c 'ss -tn | grep -c :27047'"],
                               capture_output=True, text=True, timeout=15).stdout.strip()
            if n == '0':
                return True
            time.sleep(0.5)
        say('catcher pause: the catcher still holds the gadget after 10 s -- going ahead')
    except Exception as _e:
        say('catcher pause: skipped (%s)' % _e)
    return False


def catcher_resume():
    """Hand the gadget back (write 0). Silent no-op when this run never paused it."""
    if not _catcher_paused[0]:
        return
    try:
        import pogo_il2cpp as _pg
        subprocess.run(['adb', '-s', _pg.ADB_TARGET, 'shell', "su -c 'echo 0 > %s'" % CATCHER_PAUSE],
                       capture_output=True, text=True, timeout=15)
        _catcher_paused[0] = False
    except Exception as _e:
        say('catcher resume failed (%s) -- its deadline releases it anyway' % _e)


REPORT_STATE = os.path.join('system', 'analysis', 'last_report.json')
REPORT_MD = os.path.join('system', 'analysis', 'last_report.txt')   # this pass's report, for the Bag Pulse page (2026-11-10, "A1")


def report_start():
    """THE REPORT IN THE BACKGROUND (2026-10-29, user: "I need it to be 60 secs. With same results, just faster."), started
    with the post-push session, whose ~19 s of phone time it overlaps. It reads nothing that session writes: the sync
    log, this walk's files and the DB's non-tag columns (the Remote Trade mirror, the session's only DB write, is a tag
    column the report never reads). report_step(bg=...) prints it; a pass that ends without a report puts
    last_report.json back (report_cancel), as if it never ran. -> (Popen, last_report.json bytes or None) or None."""
    try:
        _bak = open(REPORT_STATE, 'rb').read() if os.path.exists(REPORT_STATE) else None
        _env = dict(os.environ)
        _env.pop('CULL_VERIFY', None)
        return subprocess.Popen([PY, 'cull_report.py'], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                encoding='utf-8', errors='replace', env=_env), _bak
    except Exception as _e:
        say('report: not started in the background (%s) -- it runs after the post-push session' % _e)
        return None


def report_cancel(bg):
    """No report this pass (or a re-run with CULL_VERIFY=FAILED): let the background one end -- a kill could tear
    last_report.json -- then put that file back exactly as it was."""
    if not bg:
        return
    try:
        bg[0].communicate(timeout=300)
    except Exception:
        bg[0].kill()
    try:
        if bg[1] is None:
            if os.path.exists(REPORT_STATE):
                os.remove(REPORT_STATE)
        else:
            open(REPORT_STATE, 'wb').write(bg[1])
    except OSError as _e:
        say('report: last_report.json NOT put back (%s) -- the next report may count from this walk' % _e)


def report_step(verify_failed=False, bg=None):
    """THE REPORT (user 2026-09-24: "Why does it take you so long to make the report? it shouldnt..."): what improved,
    why each pile mon is there, the safety check and which way to evolve -- written by cull_report.py from this pass's
    own files, printed verbatim after '=== REPORT ==='. Never fails the cull.
    verify_failed (R-B review): the report's lead line reads only the sync log, whose prune verify had passed -- after
    VERIFY *** FAILED *** it still said "Release the N ... (the game read back N ...)". CULL_VERIFY=FAILED stops that.
    bg: report_start()'s background run, printed instead of a new one (a failed verify re-runs it with the flag)."""
    if bg and verify_failed:
        report_cancel(bg)
        bg = None
    try:
        if os.path.exists(REPORT_MD):
            os.remove(REPORT_MD)                 # a pass whose report fails shows no report on the page, never the last one
    except OSError as _e:                        # held open by another program: the report below must still print
        say('report: the old %s could not be removed (%s)' % (os.path.basename(REPORT_MD), _e))
    try:
        _env = dict(os.environ)
        _env.pop('CULL_VERIFY', None)
        if verify_failed:
            _env['CULL_VERIFY'] = 'FAILED'
        if bg:
            try:
                _o, _e = bg[0].communicate(timeout=300)
            except subprocess.TimeoutExpired:
                bg[0].kill()
                raise
            _p = subprocess.CompletedProcess(bg[0].args, bg[0].returncode, _o, _e)
        else:
            _p = subprocess.run([PY, 'cull_report.py'], capture_output=True, text=True, encoding='utf-8',
                                errors='replace', timeout=300, env=_env)
        _txt = '\n'.join(l for l in (_p.stdout or '').splitlines() if not l.startswith('[adventure_effect]'))
        print('=== REPORT ===')
        print(_txt, flush=True)
        if _p.returncode == 0 and _txt.strip():
            try:
                with open(REPORT_MD, 'w', encoding='utf-8') as _f:
                    _f.write(_txt)
            except OSError as _e:
                say('report: not saved for the Bag Pulse page (%s)' % _e)
        if _p.returncode:
            _err = [l for l in (_p.stderr or '').splitlines() if l.strip()]
            say('report: rc=%d %s' % (_p.returncode, (_err[-1] if _err else '')[:200]))
    except Exception as _e:
        say('report: skipped (%s)' % _e)


# NO RECONCILE IN THE POST-PUSH SESSION (2026-10-29, user: "go 1." -- drop the second tag check after the write, ~6 s):
# the sync passes only on prune's own fresh post-write re-walk (set equality on every tag it pushed, then
# revalidate_graph). The dashboard's Sync still ends with reconcile_tags --report, and sync_post_tags.py --reconcile works.
POST_PUSH_ARGS = ('--retire',)


def post_push_start():
    """THE POST-PUSH SESSION, STARTED WITH THE SYNC (2026-10-29, user: "I need it to be 60 secs. With same results, just
    faster." -> "go 1 2"): sync_post_tags.py --go-file waits for this file's word -- 'attach' once prune's write was
    answered (post_push_say), 'go' after a clean sync, 'stop' otherwise -- so its start, imports and attach overlap prune's
    verify and the DB mirror instead of following them (no write in the sync: it attaches at 'go', as before). Its run after 'go' is the old one. -> (Popen, signal path) or None (then it runs after
    the sync, as before)."""
    import tempfile
    _f = os.path.join(tempfile.gettempdir(), 'pogo_post_push_%d.txt' % os.getpid())
    try:
        open(_f, 'w').write('wait')
        return subprocess.Popen([PY, 'sync_post_tags.py'] + list(POST_PUSH_ARGS) + ['--go-file', _f],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8',
                                errors='replace'), _f
    except Exception as _e:
        say('post-push: not started with the sync (%s) -- it runs after it' % _e)
        return None


def post_push_say(pp, word):
    """Tell the pre-started post-push session 'attach' / 'go' / 'stop' (never back from 'stop')."""
    if not pp:
        return
    try:
        with open(pp[1], encoding='utf-8') as f:
            if f.read().strip() == 'stop':
                return
        open(pp[1], 'w').write(word)
    except OSError as _e:
        say('post-push: could not signal %r (%s)' % (word, _e))


def post_tags_run(extra=(), pp=None):
    """sync_post_tags.py [extra] -> (CompletedProcess, {section: lines}), its job log saved. extra=('--reconcile',
    '--retire') (2026-09-30, cull speed pick 2): the post-push reconcile report and retire ride the same session as
    Remote Trade and the tag order -- one attach instead of three. pp: post_push_start()'s process, already told 'go' --
    its output is collected instead of a new run (2026-10-29). Raises only on a failure to run the process."""
    try:
        if pp:
            try:
                _o, _e = pp[0].communicate(timeout=900)
            except subprocess.TimeoutExpired:
                pp[0].kill()
                _o, _e = pp[0].communicate()
                raise subprocess.TimeoutExpired(pp[0].args, 900, _o, _e)
            _p = subprocess.CompletedProcess(pp[0].args, pp[0].returncode, _o, _e)
        else:
            _p = subprocess.run([PY, 'sync_post_tags.py'] + list(extra), capture_output=True, text=True,
                                encoding='utf-8', errors='replace', timeout=900)
    except subprocess.TimeoutExpired as _t:
        _o = _t.stdout.decode('utf-8', 'replace') if isinstance(_t.stdout, bytes) else (_t.stdout or '')
        _te = _t.stderr.decode('utf-8', 'replace') if isinstance(_t.stderr, bytes) else (_t.stderr or '')
        _p = subprocess.CompletedProcess(_t.cmd, -9, _o + '\nREMOTE TRADE / EVOLVE FOR SIZE TIMED OUT after 900 s -- '
                                         'a push above may already have landed\n', _te)
    sec, cur = {'RECONCILE': [], 'RETIRE': [], 'REMOTE TRADE': [], 'HUNDO BUCKETS': [], 'TAG ORDER': []}, None
    for _l in (_p.stdout or '').splitlines():
        _m = _l.strip()
        if _m.startswith('=== ') and _m.endswith(' ===') and _m[4:-4] in sec:
            cur = _m[4:-4]
            continue
        if cur:
            sec[cur].append(_l)
    # H06-2 FOR THE LABEL STEP TOO (2026-09-29): sync_remote_trade / order_tags print their fail-soft lines under the
    # section markers ("game refusal list unreadable -- pushing unfiltered", "sweep skipped", "! EditTag failed")
    # and only the summary lines were echoed. Saved like a job log, then echoed (post_tags_say).
    # stdout AND stderr (R-B review): tag_ops logs through logging.basicConfig() -> stderr, so its "change(s) NOT
    # written" / "FAILED after 3 retries" never reached the scan, which then said "no warnings in its log"
    _plog = (_p.stdout or '') + (('\n--- stderr ---\n' + _p.stderr) if (_p.stderr or '').strip() else '')
    try:
        open(os.path.join('system', 'analysis', 'last_job_post_tags.log'), 'w', encoding='utf-8', errors='replace').write(
            'rc=%s at %s\n%s' % (_p.returncode, time.strftime('%Y-%m-%d %H:%M:%S'), _plog))
    except OSError as _we:
        say('remote trade / tag order: log not saved (%s)' % _we)
    return _p, sec


def post_tags_say(_p, sec):
    """Remote Trade + the tag order ran in ONE gated Frida session (sync_post_tags.py, speed study 2026-09-24): one
    attach, one write gate, one bag/svc pick; each tag still runs its own unchanged sync() -- fresh walk, read, push,
    verify. This prints what that step always printed: its two summary lines, the warnings scan of its saved log, and
    an rc line when it crashed after a push. Never fails the cull -- these are labels, not the pile."""
    try:
        _to = [l for l in (_p.stdout or '').splitlines() if 'TIMED OUT' in l]
        _rt = [l for l in (_p.stdout or '').splitlines() if l.startswith('Remote Trade: same')] + \
              [l for l in sec['REMOTE TRADE'] if l.startswith(('Remote Trade', 'apply_changes', 'already up to date', 'REMOTE TRADE'))][-2:] + _to
        say('remote trade: %s' % (' | '.join(_rt) if _rt else 'no output'))
        # the four hundo power-up buckets, rebuilt from this walk (Benny 2026-11-08: "ongoing task buckets")
        _es = [l for l in sec.get('HUNDO BUCKETS', []) if l.startswith(('Hundo buckets:', 'Hundo buckets NOT', 'HUNDO BUCKETS'))]
        if _es:
            say('hundo buckets: %s' % ' | '.join(l[len('Hundo buckets'):].lstrip(': ') if l.startswith('Hundo buckets') else l for l in _es))
        _or = [l for l in sec['TAG ORDER'] if l.startswith('TAG ORDER')]
        if _or:
            say('tag order: %s' % ' | '.join(l[len('TAG ORDER '):] for l in _or))
        _pl = os.path.join('system', 'analysis', 'last_job_post_tags.log')
        _plog = (_p.stdout or '') + (('\n--- stderr ---\n' + _p.stderr) if (_p.stderr or '').strip() else '')
        echo_job_warnings('post-push session (retire / remote trade / hundo buckets / tag order)'
                          if (sec.get('RECONCILE') or sec.get('RETIRE')) else 'remote trade / tag order', _plog, _pl)
        # A CRASH AFTER A PUSH MUST NOT READ LIKE A CLEAN PUSH (2026-09-23) -- same rc line the old steps printed.
        if _p.returncode and not any(' rc=' in l or 'TIMED OUT' in l or ' stopped' in l or ' failed' in l or ' skipped' in l
                                     or 'read-back' in l or 'NOT confirmed' in l for l in _rt + _es + _or):
            _err = [l for l in (_p.stderr or '').splitlines() if l.strip()]
            say('remote trade / evolve for size: rc=%d -- %s' % (_p.returncode, (_err[-1] if _err else 'no stderr')[:200]))
    except Exception as _e:
        say('remote trade / evolve for size: skipped (%s)' % _e)


# SERVER PROOF ONLY WHEN THERE IS SOMETHING TO PROVE (speed study #6, user 2026-09-24: "ok fine"). When the phone is
# idle, verify_tags_live force-restarts PoGo to prove the tags persisted on the server (~110 s). A sync that wrote NO
# tag has nothing new to prove -- BUT a write made while he was playing had its proof DEFERRED to the next idle pass,
# so the restart is skipped only when this sync wrote nothing AND no earlier write is still waiting for its proof.
# The pending marker is set by any sync that writes, and cleared only by a verify that did the genuine server refetch.
PROOF_PENDING = os.path.join('system', 'analysis', 'server_proof_pending.json')

def _sync_changed_tags(log):
    """True when this sync wrote any tag: a nonzero per-tag delta ('-> remove N, add M'), prune's atomic apply line,
    or a tag it had to create. A log it cannot read -> True, so the restart proof runs exactly as before."""
    import re
    d = re.findall(r'-> remove (\d+), add (\d+)', log)
    if not d:
        return True
    return any(int(a) or int(b) for a, b in d) or '[atomic] applied' in log or 'NOT on server -> creating it' in log

def _proof_pending(changed):
    """Record a write that still needs its server proof; True while one is outstanding."""
    if changed and not os.path.exists(PROOF_PENDING):
        json.dump({'since': time.strftime('%Y-%m-%d %H:%M:%S')}, open(PROOF_PENDING, 'w'))
    return os.path.exists(PROOF_PENDING)


def _server_batches(log):
    """(confirmed, batches) summed over the sync log's 'SERVER: a/b batch(es) Success, r refused, n no answer' lines
    (prune_tags, H02-2 2026-09-29), or None when no write reported a server answer."""
    import re as _re2
    got = [tuple(int(x) for x in m) for m in _re2.findall(
        r'SERVER: (\d+)/(\d+) batch\(es\) Success, (\d+) refused, (\d+) no answer', log or '')]
    if not got:
        return None
    return sum(g[0] for g in got), sum(g[1] for g in got)


def _unproven_note(log=None):
    """NO SERVER PROOF RUNS ANY MORE (2026-09-29, H06-4). verify_tags_live.py is cache-only for good (user rule 2026-09-25:
    "the cull should never restart the game. ever." -- restart_pogo raises), so the marker above can never clear and the
    old "server proof deferred" promised a check that never comes. Every VERIFY line now says what it did check (the
    client tag cache) and since when the writes are unproven on the server."""
    _sb = _server_batches(log)
    if _sb and _sb[0] == _sb[1]:
        return 'the SERVER answered Success for every tag write this pass (%d batch(es))' % _sb[1]
    try:
        since = json.load(open(PROOF_PENDING, encoding='utf-8')).get('since')
    except (OSError, ValueError, AttributeError):
        since = None
    if _sb:
        return ('the SERVER confirmed only %d of %d batch(es) this pass -- see the SERVER line in the sync log'
                % _sb)
    return ('NOT server proof -- the cull never restarts PoGo, so no pass proves the writes reached the server'
            + ((' (unproven since %s)' % since) if since else ''))

def ladder_start():
    """Start the ladder report IN THE BACKGROUND right after the sync (speed study 2026-09-24): it makes no phone calls
    and reads only what the sync has already finalised (pokemon.db, policy_reasons.json, the tagsets, this pass's
    before_sync snapshot) -- nothing the Remote Trade / Evolve for Size steps write -- so it overlaps their ~30 s of
    phone time instead of adding its own ~2-6 s at the end. ladder_finish() prints its lines exactly as before."""
    try:
        # UTF-8 both ways (H05-12): ladder_report writes UTF-8, and text=True alone decoded it as cp1252 here ("Flabébé" ->
        # "FlabÃ©bÃ©" in the cull output) -- the same encoding report_step already passes for cull_report
        return subprocess.Popen([PY, 'ladder_report.py'], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                encoding='utf-8', errors='replace')
    except Exception as _e:
        say('ladder report: could not start (%s)' % _e)
        return None

def ladder_finish(p):
    if p is None:
        return
    try:
        _out, _err = p.communicate(timeout=300)
    except subprocess.TimeoutExpired:
        p.kill()
        say('ladder report: timed out after 300 s')
        return
    # EVERY LINE (H05-12, 2026-09-29): [-8:] kept only the tail, so the ladder's own head -- "LADDER ... vs ...", the bag
    # line and "since the HH:MM walk: evolved / released / caught | pile = pushed out + fresh + leftover" (and its
    # frozen-walk alarm) -- never reached the cull output once the ladder grew past 8 lines, while "new trophies" at the
    # bottom did. Same rule as the report: "dont do this. always print it all out." (user 2026-09-26)
    for _l in (_out or _err).strip().splitlines():
        say(_l)
    if p.returncode:
        # A CRASH MUST NOT READ LIKE THE END OF THE REPORT (2026-09-29, H06-9): the rc was never looked at and stderr was
        # dropped whenever stdout had lines, so a ladder_report that died halfway printed its first lines as if done. The
        # history entry is written BEFORE the first print (ladder_report.py), so what a crash loses is the TAIL: BROKEN
        # PROMISES, NOT RELEASED for a day or more, new trophies -- whose absence would read as "none" (R-B review).
        _e = [l for l in (_err or '').splitlines() if l.strip()]
        say('ladder report: rc=%d -- %s -- the ladder above is INCOMPLETE (BROKEN PROMISES / NOT RELEASED / new trophies may '
            'be missing)' % (p.returncode, (_e[-1] if _e else 'no stderr')[:200]))


AUDITS = [('8-layer cull',    'audit_cull.py',            'ALL LAYERS PASS'),
          ('tag membership',  'audit_tags_membership.py', 'ALL TAG MEMBERSHIPS CORRECT'),
          ('evo comb-up',     '_evocheck.py',             'none of the tagged mons would improve'),
          ('law re-derive',   '_lawcheck.py',             'UNEXPLAINED: 0'),
          ('label law',       'audit_labels.py',          'ALL LABELS LAWFUL'),
          ('promises',        'audit_promises.py',        'ALL PROMISES HOLD'),
          ('game master',     'audit_gamemaster.py',      'GAME MASTER CONSISTENT'),
          ('rank tags',       'audit_rank_tags.py',       'EVERY RANK TAG CHECKS OUT'),
          # TAG TRUTH (2026-09-23, user: "most of those pokemon dont have the adventure effect at all ... look at each
          # pokemon that actually has it"). Every audit above re-derives a RULE; this one tests each tag's CLAIM on
          # each member's own live data (its moves, IVs, size, owner, CP) -- it caught 19 Adventure Effect members
          # without the move and 6 Legacy Moves members whose move the game rolls normally now.
          ('tag truth',       'audit_tag_truth.py',       'EVERY TAG IS TRUE'),
          # STRUCTURAL invariants (added 2026-09-02). The four above all check a RESULT -- is this
          # pile keeper-free, does this tag match its rule, can every piled mon be explained. They
          # are re-derivations, so they catch a wrong ANSWER and are structurally blind to a wrong
          # QUESTION: an axis one file caps and another keeps in full, a column read that nothing
          # writes, a stale enum that reclassifies a costume as plain. That is the class that has
          # been surfacing here one bug at a time (costume bucket, XXL, Dynamax, Gigantamax, shiny
          # displacement, Unown, shadow, rarity-skips-shiny; special_bg_id; form_enum). This one
          # asserts the MODEL instead of the membership. Read-only, ~2s, no device contact.
          ('structural inv.', 'audit_invariants.py',       'ALL STRUCTURAL INVARIANTS HOLD'),
          # LOST-KEEPER FIXTURES (added 2026-09-07). The five above all judge the CURRENT bag: this
          # pile, these tags, this law. None of them can speak for a mon that is no longer in the bag
          # -- and the 2026-09-07 forensic audit found 24 that a correct engine would have kept, 18 of
          # them released and unrecoverable (17 from the pre-2026-06-05 IV-magnitude era that also
          # killed the GL#1 Mareep; 1 a Mudbray whose species parsed as "pid749", ranked NULL, and was
          # read as "no PvP protection" instead of "unknown -> protect"). This gate re-inserts those 18
          # real spreads into a SANDBOX copy of the bag, runs the real keep_policy, and demands every
          # one come out KEEP *by a PvP axis* -- measured, not assumed: with the PvP rules removed, 8
          # of the 17 are still kept by an incidental evolve/variant_floor reason, so asserting KEEP
          # alone would false-pass on half of them. Read-only, sandboxed, no device contact, ~4s.
          ('pvp keepers',    'system/scripts/regress_pvp_keepers.py', 'ALL PVP KEEPER FIXTURES KEPT')]

ROOM_STATE = os.path.join('system', 'analysis', 'room_bar.json')
HAND_KEPT = os.path.join('system', 'analysis', 'hand_kept.json')
PILE_ON_PHONE = os.path.join('system', 'analysis', 'pile_on_phone.json')
HAND_STATE = os.path.join('system', 'analysis', 'hand_kept_step.json')


def pile_on_phone_uids(uids, sync_log):
    """The pile members the phone really holds in the Transfer tag: the pile file minus the ones the sync's own read-back
    names as NOT tagged (a hatchling still flagged as an egg, a locked buddy / gym / showcase mon). None = the log has no
    clean read-back of the tag, so nothing may be recorded. 2026-11-15: a 76% Scorbunny hatchling the game had not tagged
    was in the record, so the next walk read it as 'you took 1 out of the Transfer tag by hand' and kept it for good."""
    import cull_report as _cr
    _rb = _cr._transfer_readback(sync_log or '')
    return None if _rb is None else [u for u in uids if u.zfill(16) not in _rb[2]]


def pile_on_phone_set(on, sync_log=''):
    """Which copies the phone holds in the Transfer tag: written after a sync whose read-back was clean (on=True), removed
    when a sync starts (on=False) -- a sync that dies half-way leaves no record, and the next pass then compares nothing."""
    try:
        if not on:
            if os.path.exists(PILE_ON_PHONE):
                os.remove(PILE_ON_PHONE)
            return
        uids = pile_on_phone_uids(open(os.path.join('system', 'analysis', 'tagsets', 'Transfer.txt')).read().split(), sync_log)
        if uids is None:
            raise ValueError("the sync log has no clean read-back of the Transfer tag")
        with open(PILE_ON_PHONE + '.tmp', 'w', encoding='utf-8') as f:
            json.dump({'ts': time.strftime('%Y-%m-%d %H:%M:%S'), 'uids': uids}, f)
        os.replace(PILE_ON_PHONE + '.tmp', PILE_ON_PHONE)
    except Exception as e:
        say('pile record: not %s (%s: %s) -- the next pass may not notice copies you untag'
            % ('written' if on else 'cleared', type(e).__name__, e))


def hand_kept_moves(d, db='pokemon.db'):
    """{old uid: (new uid, 'NN% Species')} for each hand-kept entry whose Pokemon EVOLVED since the last walk. The game
    gives an evolved Pokemon a new uid and keeps its IVs and creation time (cull_report.sig); pokemon.db keeps a uid that
    left the bag for exactly one walk (in_bag=0), so this runs every pass. A move needs the old row, a creation time, and
    exactly ONE copy in the bag with the same IVs + creationTimeMs that is not hand-kept already. Unknown = no move."""
    import sqlite3
    if not d:
        return {}
    c = sqlite3.connect('file:%s?mode=ro' % db, uri=True)
    try:
        keys, gone, out = sorted(d), [], {}
        for i in range(0, len(keys), 400):
            part = keys[i:i + 400]
            gone += c.execute('SELECT uid_hex, iv_atk, iv_def, iv_sta, creation_time_ms FROM pokemon WHERE in_bag=0 AND '
                              'uid_hex IN (%s)' % ','.join('?' * len(part)), part).fetchall()
        for u, a, df, s, t in gone:
            if not t or a is None or df is None or s is None:
                continue
            hit = c.execute('SELECT uid_hex, species_name, iv_total FROM pokemon WHERE in_bag=1 AND iv_atk=? AND iv_def=? '
                            'AND iv_sta=? AND creation_time_ms=?', (a, df, s, t)).fetchall()
            if len(hit) == 1 and hit[0][0] not in d and hit[0][0] not in {n for n, _w in out.values()}:
                out[u] = (hit[0][0], '%d%% %s' % (round((hit[0][2] or 0) * 100 / 45), hit[0][1]))
        return out
    finally:
        c.close()


def hand_kept_carry():
    """KEPT BY HAND STAYS KEPT THROUGH AN EVOLUTION (2026-12-04, Benny: "Fix everything"; open since 11-18, when the 64%
    Eevee he had taken out of the pile evolved into a Leafeon with a NEW uid, went back into the pile and was released
    with it). The entry of each such copy moves to the evolved copy (hand_kept_moves), the engine runs again, and the pass
    says so. It only ever KEEPS a copy; nothing reaches the pile through this. Returns (rc, [new uids]): rc 0 = carry on,
    2 = the engine did not run on the moved list (the pass stops before the audits and the sync). A list that cannot be
    read is left to hand_kept_step, which stops the pass for it."""
    try:
        with open(HAND_KEPT, encoding='utf-8') as f:
            d = json.load(f)
        if not isinstance(d, dict):
            return 0, []
        moved = hand_kept_moves(d)
    except FileNotFoundError:
        return 0, []
    except Exception as e:
        say('hand kept: evolved copies not checked (%s: %s)' % (type(e).__name__, e))
        return 0, []
    if not moved:
        return 0, []
    for old, (nu, now) in moved.items():
        ent = d.pop(old)
        d[nu] = dict(ent if isinstance(ent, dict) else {}, evolved_from=old, now=now)
    with open(HAND_KEPT + '.tmp', 'w', encoding='utf-8') as f:
        json.dump(d, f, indent=0)
    os.replace(HAND_KEPT + '.tmp', HAND_KEPT)
    for scr in ('keep_policy.py', 'build_tagsets.py'):
        p = subprocess.run([PY, os.path.join('system', 'scripts', scr)], capture_output=True, text=True,
                           encoding='utf-8', errors='replace', timeout=900)
        if p.returncode:
            say('HAND KEPT: %s rc=%d -- %s. STOPPED before the audits and the sync' % (scr, p.returncode, ' | '.join(
                ((p.stdout or '') + (p.stderr or '')).strip().splitlines()[-2:])[:300]))
            return 2, []
    say('hand kept: %d cop%s you kept by hand evolved and stay%s kept -- %s'
        % (len(moved), 'y' if len(moved) == 1 else 'ies', 's' if len(moved) == 1 else '',
           ', '.join('%s -> %s' % (d[nu].get('was') or '?', now) for nu, now in moved.values())[:400]))
    return 0, sorted(nu for nu, _now in moved.values())


def hand_kept_step():
    """WHAT HE UNTAGS STAYS (user 2026-11-12, after taking the same copies out of the Transfer tag twice in one night: "im
    just unclear on why youre removing unown", "i like my mr rime, those are hard to get"). A copy the last clean sync left
    in the Transfer tag (pile_on_phone.json) that this walk still finds in the bag WITHOUT that tag was taken out by him:
    it joins system/analysis/hand_kept.json and the engine keeps it from now on (keep_config.is_protected: reason
    'protected', tag Never Cull). New entries re-run the engine (keep_policy + build_tagsets, ~5 s) before the room bar,
    the pre-flight and the audits. UNKNOWN = NOTHING RECORDED: no record of a clean sync, or a walk that read tags on
    under half the bag. 0 = carry on; 2 = the list or the engine could not be used (the pass stops before the audits)."""
    import sqlite3
    import keep_config
    keep_config.reload()
    try:
        os.remove(HAND_STATE)
    except OSError:
        pass
    if not keep_config.rule_enabled('hand_kept'):
        return 0
    # first, and before every early return below: pokemon.db keeps a uid that left the bag for ONE walk only
    _crc, _evolved = hand_kept_carry()
    if _crc:
        return _crc
    try:
        with open(PILE_ON_PHONE, encoding='utf-8') as f:
            last = [u for u in json.load(f)['uids'] if isinstance(u, str)]
    except Exception:
        return 0                               # no clean sync on record: nothing to compare
    if not last:
        return 0
    c = sqlite3.connect('file:pokemon.db?mode=ro', uri=True)
    try:
        bag = c.execute('SELECT COUNT(*) FROM pokemon WHERE in_bag=1').fetchone()[0]
        tagged = c.execute("SELECT COUNT(*) FROM pokemon WHERE in_bag=1 AND auth_tag_names IS NOT NULL "
                           "AND auth_tag_names!=''").fetchone()[0]
        here = []
        for i in range(0, len(last), 400):
            part = last[i:i + 400]
            here += c.execute('SELECT uid_hex, species_name, iv_total, auth_tag_names FROM pokemon WHERE in_bag=1 AND '
                              'uid_hex IN (%s)' % ','.join('?' * len(part)), part).fetchall()
    finally:
        c.close()
    if tagged < 0.5 * bag:
        say('hand kept: not checked -- this walk read tags on only %d of %d Pokemon' % (tagged, bag))
        return 0
    out = [(u, n, iv) for u, n, iv, t in here if 'Transfer' not in (t or '').split(';')]
    try:
        known = keep_config.hand_kept()
        try:
            with open(HAND_KEPT, encoding='utf-8') as f:
                d = json.load(f)
        except FileNotFoundError:
            d = {}
        if not isinstance(d, dict):
            raise ValueError('not a JSON object')
    except Exception as e:
        say('HAND KEPT: %s cannot be read (%s: %s) -- STOPPED before the audits and the sync' % (HAND_KEPT, type(e).__name__, e))
        return 2
    new = [x for x in out if x[0] not in known]
    if new:
        stamp = time.strftime('%Y-%m-%d %H:%M')
        for u, n, iv in new:
            d[u] = {'since': stamp, 'was': '%d%% %s' % (round((iv or 0) * 100 / 45), n)}
        with open(HAND_KEPT + '.tmp', 'w', encoding='utf-8') as f:
            json.dump(d, f, indent=0)
        os.replace(HAND_KEPT + '.tmp', HAND_KEPT)
        for scr in ('keep_policy.py', 'build_tagsets.py'):
            p = subprocess.run([PY, os.path.join('system', 'scripts', scr)], capture_output=True, text=True,
                               encoding='utf-8', errors='replace', timeout=900)
            if p.returncode:
                say('HAND KEPT: %s rc=%d -- %s. STOPPED before the audits and the sync' % (scr, p.returncode, ' | '.join(
                    ((p.stdout or '') + (p.stderr or '')).strip().splitlines()[-2:])[:300]))
                return 2
        say('hand kept: %d cop%s you took out of the Transfer tag stay%s kept from now on -- %s'
            % (len(new), 'y' if len(new) == 1 else 'ies', 's' if len(new) == 1 else '',
               ', '.join(d[u]['was'] for u, _n, _iv in new)[:400]))
    try:
        with open(os.path.join('system', 'analysis', 'bag_count.json'), encoding='utf-8') as f:
            _ts = json.load(f).get('ts')
    except Exception:
        _ts = None
    with open(HAND_STATE, 'w', encoding='utf-8') as f:
        json.dump({'bag_ts': _ts, 'new': [u for u, _n, _iv in new], 'still_tagged': len(here) - len(out), 'total': len(d),
                   'evolved': _evolved}, f)
    return 0


def room_bar_step():
    """THE ROOM BAR (user 2026-11-12, pick "A": "Do A, but instead of 87%, do 82%. 3 star min."): the spare-copy bar
    (keep_config collection_floor_iv) follows the room. After the walk's engine run: the free room once this pile is
    released = capacity - (the game's count - pile). Under room_bar.free_min the bar goes up one IV point and the engine
    runs again (keep_policy + build_tagsets, ~5 s), until the room is back or the bar is at room_bar.hi; at free_max or
    more it comes down one point, never under room_bar.lo. Everything after this -- the pre-flight, the 11 audits, the
    sync -- judges the pile of the bar it ends on. UNKNOWN = NO MOVE: a capacity, game count or pile that is not this
    walk's leaves the bar where it is. 0 = carry on; 2 = the engine did not run at a new bar (the bar is put back and the
    pass stops before the audits and the sync)."""
    import keep_config
    keep_config.reload()
    rb = keep_config.room_bar()
    if not rb:
        return 0
    pc = lambda iv: round(iv * 100 / 45)
    if '--xxl-trim' in sys.argv[1:]:
        say('room bar: not moved in an XXL TRIM run (that run restores keep_config.json when it ends)')
        return 0

    def _free():
        s = state()
        try:
            bc = json.load(open(os.path.join('system', 'analysis', 'bag_count.json'), encoding='utf-8'))
        except Exception:
            bc = {}
        if (not isinstance(bc, dict) or _read_by_walk(bc.get('ts'), '%Y-%m-%d %H:%M:%S') is not True
                or not isinstance(bc.get('game_count'), int) or not s['cap'] or s.get('cap_old') or s['pile'] is None):
            return None, None
        return s['cap'] - (bc['game_count'] - s['pile']), bc.get('ts')

    def _engine():
        for scr in ('keep_policy.py', 'build_tagsets.py'):
            p = subprocess.run([PY, os.path.join('system', 'scripts', scr)], capture_output=True, text=True,
                               encoding='utf-8', errors='replace', timeout=900)
            if p.returncode:
                say('room bar: %s rc=%d -- %s' % (scr, p.returncode, ' | '.join(
                    ((p.stdout or '') + (p.stderr or '')).strip().splitlines()[-2:])[:300]))
                return False
        return True

    start = floor = keep_config.collection_floor_iv()
    free, ts = _free()
    if free is None:
        say("room bar: not moved -- the capacity, the game's count or the pile is not this walk's (the bar stays at %d%%)" % pc(floor))
        return 0
    trail = [(floor, free)]
    try:
        while len(trail) < 12:
            new = keep_config.room_bar_next(floor, free, rb)
            if new == floor or (new < floor and len(trail) > 1):
                break                          # steady -- or it already rose in this pass: never up and down in one
            keep_config.set_collection_floor(new)
            nfree = _free()[0] if _engine() else None
            if nfree is None:
                keep_config.set_collection_floor(floor)
                _engine()
                say('ROOM BAR: the engine did not run at %d%% -- the bar is back at %d%%. STOPPED before the audits and the sync'
                    % (pc(new), pc(floor)))
                return 2
            if new < floor and nfree < rb['free_min']:
                # coming down brought copies he has not released yet back, and the room is short again: it stays up
                keep_config.set_collection_floor(floor)
                if not _engine():
                    say('ROOM BAR: the engine did not run back at %d%%. STOPPED before the audits and the sync' % pc(floor))
                    return 2
                break
            down = new < floor
            floor, free = new, nfree
            trail.append((floor, free))
            if down:
                break                          # one point down per pass: the next catches decide the rest
    except Exception as e:
        say('ROOM BAR: %s: %s -- STOPPED before the audits and the sync (the bar goes back to %d%%)' % (type(e).__name__, e, pc(trail[-1][0])))
        try:
            keep_config.set_collection_floor(trail[-1][0])
            _engine()
        except Exception:
            pass
        return 2
    short = free < rb['free_min'] and floor >= rb['hi']
    since = None
    if short:        # ASKED ONCE PER SHORT SPELL (2026-11-17): the same bold "Your pick" stood in 34 reports in a row on 11-16
        try:
            _prev = json.load(open(ROOM_STATE, encoding='utf-8'))
        except Exception:
            _prev = {}
        since = ((_prev.get('short_since') or _prev.get('bag_ts')) if _prev.get('short') else None) or ts
    try:
        with open(ROOM_STATE, 'w', encoding='utf-8') as fh:
            json.dump(dict(rb, bag_ts=ts, **{'from': start, 'to': floor, 'free_before': trail[0][1], 'free': free, 'short': short,
                                             'short_since': since}), fh)
    except OSError as e:
        say('room bar: its record for the report was not written (%s)' % e)
    if floor != start:
        say('room bar: %s -- free once the pile is released: %s (it keeps %d or more; range %d%%-%d%%)'
            % (' -> '.join('%d%%' % pc(x) for x, _ in trail), ' -> '.join(str(n) for _, n in trail), rb['free_min'], pc(rb['lo']), pc(rb['hi'])))
    if short and since == ts:
        say("ROOM SHORT: the spare-copy bar is at its %d%% ceiling and only %d will be free once the pile is released (under %d) -- Benny's pick"
            % (pc(rb['hi']), free, rb['free_min']))
    elif short:
        say('room: still short since %s (the bar is at its %d%% ceiling, %d free once the pile is released, it keeps %d or more) -- '
            'his open pick, asked on that pass' % (str(since)[5:16], pc(rb['hi']), free, rb['free_min']))
    return 0



def _pile_members():
    """sha256 of the pile's sorted, normalised uids -- preflight_transfer.pile_members_sha256's exact rule (X3)."""
    import hashlib
    p = os.path.join('system', 'analysis', 'tagsets', 'Transfer.txt')
    uids = open(p).read().split() if os.path.exists(p) else []
    return hashlib.sha256('\n'.join(sorted(format(int(u, 16), 'x') for u in uids)).encode()).hexdigest()

PREFLIGHT_LOG = os.path.join('system', 'analysis', 'last_preflight.log')


def preflight_start():
    """THE WALK'S CLOSING PRE-FLIGHT, BESIDE THE AUDITS (2026-10-29, user: "I need it to be 60 secs. With same results,
    just faster."): pogo_pipeline --preflight-later skips it, and it starts here the moment the walk ends -- the same
    pile, DB and config it would have judged there, the same stamp the sync's pre-flight reuses -- while the walk
    tripwires and the 11 audits run (~3 s off every pass). No phone contact. preflight_finish() judges it before any sync."""
    try:
        return subprocess.Popen([PY, os.path.join('system', 'scripts', 'preflight_transfer.py')], stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace')
    except Exception as _e:
        say('TRANSFER PRE-FLIGHT: could not start (%s)' % _e)
        return None


def preflight_finish(p):
    """True when the pre-flight passed. Its whole output goes to last_preflight.log (it used to sit in the walk's log);
    a FAIL or a crash is the walk's old rc 4: the pile rebuilt this pass is not safe to sync."""
    if p is None:
        say('TRANSFER PRE-FLIGHT: COULD NOT RUN -- the pile rebuilt this pass is UNPROVEN; nothing is synced')
        return False
    _out = p.communicate()[0] or ''
    try:
        open(PREFLIGHT_LOG, 'w', encoding='utf-8', errors='replace').write('rc=%s at %s\n%s' % (
            p.returncode, time.strftime('%Y-%m-%d %H:%M:%S'), _out))
    except OSError:
        pass
    echo_job_warnings('pre-flight', _out, PREFLIGHT_LOG)
    if p.returncode != 0:
        print('\n'.join([l for l in _out.splitlines() if l.strip()][-10:]))
        say('TRANSFER PRE-FLIGHT FAILED rc=%s -- the pile rebuilt this pass is NOT safe to sync (log: %s)'
            % (p.returncode, PREFLIGHT_LOG))
        return False
    say('TRANSFER PRE-FLIGHT: PASS (beside the audits; log: %s)' % PREFLIGHT_LOG)
    return True


_AUDIT_WARN = re.compile(r'\*\*\* WARN|\bWARNING\b|LOCAL FALLBACK|STALE CACHE')


HEAVY_AUDITS = ('audit_rank_tags.py',)   # 1.9 GB on its own (the rank tables; measured 2026-11-18): alone when capped


def run_audits():
    """All of them concurrently -- read-only sqlite, no shared state, no phone contact. POGO_AUDIT_JOBS=N runs at most N
    at once, each of HEAVY_AUDITS alone first (the cull on the phone, 2026-11-18: 2.9 GB free beside the game, and all 11
    at once peak at 2.7 GB); unset = all at once, as on the PC. The results come back in AUDITS order either way."""
    try:
        jobs = max(0, int(os.environ.get('POGO_AUDIT_JOBS') or 0))
    except ValueError:
        jobs = 0
    start = lambda sc: subprocess.Popen([PY, sc], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        text=True, encoding='utf-8', errors='replace')
    done, queue = {}, [sc for nm, sc, need in AUDITS]
    for sc in ([s for s in queue if os.path.basename(s) in HEAVY_AUDITS] if jobs else []):
        p = start(sc)
        done[sc] = (p.communicate()[0] or '', p.returncode)
    queue, running = [s for s in queue if s not in done], []
    while queue or running:
        while queue and len(running) < (jobs or len(AUDITS)):
            sc = queue.pop(0)
            running.append((sc, start(sc)))
        sc, p = running.pop(0)
        done[sc] = (p.communicate()[0] or '', p.returncode)
    out = []
    for nm, sc, need in AUDITS:
        log, rc = done[sc]
        # BOTH conditions: exit 0 AND the script's own verdict line. Exit code alone has false-passed
        # before (a crashed subprocess printing nothing is not a pass).
        ok = (rc == 0) and (need in log)
        try:        # the full log, pass or fail (2026-11-10: "1 WARN -- see above" had no "above" to read)
            with open(os.path.join('system', 'analysis', 'last_audit_%s.log' % os.path.basename(sc)[:-3].lstrip('_')),
                      'w', encoding='utf-8', errors='replace') as f:
                f.write(log)
        except OSError:
            pass
        out.append((nm, ok, log))
    return out


def audit_warnings(res):
    """(audit, line) for every warning line of an audit that PASSED, once each: a WARN beside a PASS verdict is printed,
    never only counted (2026-11-10)."""
    return [(nm, t) for nm, ok, log in res if ok
            for t in dict.fromkeys(l.strip() for l in log.splitlines() if _AUDIT_WARN.search(l))]

def audits_only():
    """Run just the audits IN PARALLEL and exit nonzero if any fails.

    This is the form the dashboard's /api/full_audit job uses: it becomes ONE job step, so the
    existing 'a step with rc!=0 aborts the job' machinery gives the keeper gate for free -- the
    sync steps that follow simply never run."""
    res = run_audits()
    for nm, ok, log in res:
        verdict = ([l for l in log.splitlines() if 'VERDICT' in l or 'UNEXPLAINED' in l] or ['(no verdict line)'])[-1]
        print('%-15s %s  %s' % (nm, 'PASS' if ok else '*** FAIL ***', verdict.strip()[:88]), flush=True)
    for nm, w in audit_warnings(res):
        print('  ! %-15s %s' % (nm, w[:300]), flush=True)
    bad = [(nm, log) for nm, ok, log in res if not ok]
    for nm, log in bad:
        print('----- %s: failing lines -----' % nm)
        for l in log.splitlines():
            if any(k in l for k in ('FAIL', 'UNEXPLAINED', 'OVERLAP', '***', 'DRIFT')):
                print('   ', l.strip()[:130])
    if bad:
        print('AUDIT GATE FAILED -- the pile is NOT safe to sync (%s)' % ', '.join(nm for nm, _ in bad))
        return 1
    print('ALL %d AUDITS PASS -- pile is keeper-free' % len(AUDITS))
    return 0


XXL_TRIM = {'caps': {'xxl': 1, 'xxl_per_type': 5}, 'showcase_weights': {'min_points': 1050}}   # user: "Actually make the cut off 1050"
_TRIM_BAK = 'keep_config.json.pre_xxl_trim'


def xxl_trim_begin():
    """THE XXL TRIM (user 2026-09-29: "2, but 1,000" / "This is a one time thing, that will be done sometimes when i say,
    not every time"; cut-off "Actually make the cut off 1050"): for THIS run keep only the best 1 XXL per species + the
    best 5 per type, showcase points >= 1,050, so the other XXLs reach the pile. The everyday rule comes back when the run ends."""
    import shutil
    import keep_config
    shutil.copyfile(keep_config.PATH, _TRIM_BAK)
    cfg = json.load(open(keep_config.PATH, encoding='utf-8'))
    for k, v in XXL_TRIM.items():
        cfg.setdefault(k, {}).update(v)
    keep_config.write(cfg)
    open(_TRIM_SHA, 'w').write(_sha_file(keep_config.PATH))   # H10-7: restore only over THIS trimmed file
    say('XXL TRIM on for this run: best 1 XXL per species + best 5 per type, showcase points >= 1,050 (keep_config.json is restored at the end)')


_TRIM_SHA = _TRIM_BAK + '.sha256'          # sha256 of the TRIMMED keep_config.json the backup belongs to (H10-7)


def _sha_file(p):
    import hashlib
    return hashlib.sha256(open(p, 'rb').read()).hexdigest()


def xxl_trim_end():
    """Restore keep_config.json from the trim's backup (also at the START of every pass: a trim run that was killed
    hard must not leave the trim on). ONLY over the trimmed file the backup was taken against (H10-7, 2026-09-29): a
    leftover backup restored over a keep_config.json edited since would silently revert those edits. False = the two
    disagree: nothing is restored and the pass must not run (the trim might still be on, and XXLs would reach the pile)."""
    if not os.path.exists(_TRIM_BAK):
        return True
    try:
        want = open(_TRIM_SHA).read().strip()
    except OSError:
        want = None
    if want is None or _sha_file('keep_config.json') != want:
        say('!! XXL TRIM backup %s is left over, but keep_config.json is %s -- NOT restored. Compare the two by hand, '
            'keep the right one as keep_config.json and delete %s, then re-run.'
            % (_TRIM_BAK, 'not the trimmed file it was taken against (edited since)' if want else
               'unverifiable (no %s)' % _TRIM_SHA, _TRIM_BAK))
        return False
    os.replace(_TRIM_BAK, 'keep_config.json')
    os.remove(_TRIM_SHA)
    say('XXL TRIM off: keep_config.json restored (everyday XXL rule)')
    return True


FLAGS = ('--audits-only', '--keep-dashboard', '--no-pages', '--no-sync', '--skip-crawl', '--xxl-trim')


def main():
    rc = 1
    bad = [a for a in sys.argv[1:] if a not in FLAGS]
    if bad:     # an unknown flag -- even --help -- must never fall through to a full phone cycle (2026-09-29: it did)
        print(__doc__)
        print('flags: %s\nunknown: %s -- NOTHING was run' % (' '.join(FLAGS), ' '.join(bad)))
        return 2
    _db = os.path.join(ROOT, 'pokemon.db')
    if not os.path.exists(_db) or os.path.getsize(_db) < 1_000_000:
        # a fresh cloud checkout has no data until `pull`; running on nothing would judge (and later push) an empty bag
        print('pokemon.db is missing or empty here -- run `python tools/pogo_data.py pull` from the repo root first. '
              'NOTHING was run.')
        return 2
    # ONE pass at a time, held to the end of this process (2026-11-11, "A3"): the scheduled game-master check steps aside while
    # it is held. Taken before anything is touched. Behind another pass this one does not run -- and does not wait for it either:
    # two walks on one game, or one straight after another, froze it before. --audits-only only reads: no lock, no wait
    _pass_lock = None
    if '--audits-only' not in sys.argv[1:]:
        sys.path.append(os.path.join(ROOT, 'system', 'scripts'))
        from refresh_gamemaster import hold_lock, PASS_LOCK
        _pass_lock = hold_lock(PASS_LOCK, 2)   # 2 s: the scheduled check takes it for an instant to look
        if _pass_lock is None:
            say('STOPPED: another full_audit.py pass is running (it holds pass.lock) -- NOTHING was run here: one pass at a time')
            return 2
    if not xxl_trim_end():                     # a killed trim run never leaves the trim on -- or a conflict stops here
        return 9
    if '--xxl-trim' in sys.argv[1:]:
        xxl_trim_begin()
    try:
        rc = _main()
        return rc
    finally:
        catcher_resume()                       # the catcher gets the gadget back on every exit path
        finish_step(rc)                        # pages on a clean pass, then the dashboard this run started goes down
        xxl_trim_end()                         # the trim is one run only


def _main():
    argv = sys.argv[1:]
    if '--audits-only' in argv:
        return audits_only()
    say('dashboard %s' % ensure_dashboard())
    # 2026-09-08 (user: game master "should be checked often, at least once a month"). The refresh
    # script self-skips its pvpoke half when that file is under 30 days old, so this is free on normal runs. Exit 2 means
    # a rebalance moved a keep decision across the rank<=5 line -- or (2026-09-30, gm_guard: it asks PokeMiners on EVERY
    # run) a NEW client game master flips an in-bag keep verdict -- STOP before anything reaches the
    # phone and let a human look. Exit 1 (download failed) leaves the old file in place and is not fatal.
    _review = os.path.join('system', 'analysis', 'gamemaster_review_pending.json')
    try:
        # UTF-8 (R-B review): the child writes UTF-8 and text=True alone decodes cp1252 here -- a byte cp1252 cannot map
        # kills the reader thread, stdout comes back None and the '+' below raised TypeError
        _gm = subprocess.run([PY, os.path.join('system', 'scripts', 'refresh_gamemaster.py')],
                             capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=1800)
    except subprocess.TimeoutExpired:
        say('gamemaster: refresh_gamemaster.py TIMED OUT after 1800 s -- the pvpoke half (download + rank pass) never finished '
            '(the client game master check bounds its own downloads since 2026-09-30); a pvpoke file installed before the rank '
            'diff leaves an in-progress review that stops the next run too. Stopping before recrawl/sync')
        return 5
    _gm_line = ((_gm.stdout or '') + (_gm.stderr or '')).strip().splitlines()
    if _gm.returncode == 2 or os.path.exists(_review):
        # THE ROWS TO REVIEW, NOT ONLY THE LAST LINE (R-B review): "review the CROSSED/NULL rows above" pointed at rows this
        # step never printed, and the crossing run's last line was cut before its --ack command. A refresh that died after
        # installing the new file (rc 1, killed) leaves its pending record behind: that stops the pass as well.
        for _l in _gm_line:
            say('gamemaster: %s' % _l[:220])
        say('GAME MASTER REFRESH STOPPED THE PASS (rc %d) -- a keep decision moved (a rank<=5 crossing, or an in-bag verdict '
            'of the client game master), or the refresh itself could not finish (the lines above say which). Stopping before '
            'recrawl/sync. Review pending: %s; when reviewed: python system/scripts/refresh_gamemaster.py --ack (a HELD client '
            'game master: --ack installs it, --reject keeps the installed one -- both only on Benny\'s word)'
            % (_gm.returncode, 'YES' if os.path.exists(_review) else 'no'))
        return 5
    say('gamemaster: %s' % (_gm_line[-1][:110] if _gm_line else 'rc=%d' % _gm.returncode))
    _gw = job_warnings('\n'.join(_gm_line))
    if _gw:                                              # e.g. "rankings-1500.json: DOWNLOAD FAILED" above a final "REFRESH OK"
        echo_job_warnings('gamemaster', '\n'.join(_gm_line), '(this run only)')
    _pf = False                                # no walk this pass -> the sync's own pre-flight judges the pile
    if '--skip-crawl' not in argv:
        catcher_pause()                        # one Frida client at a time: the catcher lets go first
        try:
            rc, log = run_job('/api/recrawl', {'preflight_later': True})
        finally:
            catcher_resume()                   # the walk is done -- the audits below are offline (AutoCatcher ask, 2026-09-24)
        _rlog = os.path.join('system', 'analysis', 'last_job_api_recrawl.log')
        if rc:
            echo_job_warnings('recrawl', log, _rlog)          # H06-2: what the walk skipped before it died
            print('\n'.join([l for l in log.splitlines() if l.strip()][-10:]))
            if rc == 8:                                       # H03: the walk tripwires stopped it -- not a crash
                say('FROZEN OR IMPOSSIBLE READ (rc 8) -- the walk tripwires stopped the pass before anything was judged; '
                    'nothing was synced and the pile on disk is the last live pass\'s'); return 8
            say('RECRAWL FAILED rc=%s -- aborting' % rc); return 2
        say('recrawl ok')
        _hkrc = hand_kept_step()               # what he untagged stays kept; new ones re-run the engine (2026-11-12)
        if _hkrc:
            return _hkrc
        _rbrc = room_bar_step()                # the spare-copy bar follows the room; a move re-runs the engine (2026-11-12, "A")
        if _rbrc:
            return _rbrc
        _pf = preflight_start()                # the walk's closing pre-flight, beside what follows (2026-10-29)
        echo_job_warnings('recrawl', log, _rlog)              # H06-2: every fail-soft step's WARN, in the cull output
        try:                                   # 2026-09-23: prove every mon was re-read THIS scan
            import sqlite3 as _sq
            _c = _sq.connect('file:pokemon.db?mode=ro', uri=True)
            _t = _c.execute("SELECT MAX(last_scanned) FROM pokemon WHERE in_bag=1").fetchone()[0]
            _n, _all, _loc, _bm, _bv, _cs = _c.execute(
                "SELECT SUM(last_scanned=?), COUNT(*), SUM(lat IS NOT NULL), SUM(bread_moves IS NOT NULL AND bread_moves != '[]'), "
                "SUM(COALESCE(fresh_bonus_atk,0)+COALESCE(fresh_bonus_def,0)+COALESCE(fresh_bonus_sta,0)>0), "
                "SUM(contest_end_ms IS NOT NULL AND contest_end_ms > ?) FROM pokemon WHERE in_bag=1",
                (_t, int(time.time() * 1000))).fetchone()
            _c.close()
            # NOT A TAUTOLOGY ANY MORE (H07 2026-09-29): in_bag=1 is set by the very walk that stamps last_scanned, so N/N
            # could not come out short (5661/5661 on each frozen-graph pass). The game's own count is the independent side.
            try:
                _gm = json.load(open(os.path.join('system', 'analysis', 'bag_count.json'), encoding='utf-8')).get('pokemon_only')
            except Exception:
                _gm = None
            say('rescanned %s/%s mons this scan, the game counts %s (location %s, Max-move levels %s, item-boosted IVs %s, '
                'in a showcase now %s)%s' % (_n, _all, _gm if _gm is not None else '?', _loc, _bm, _bv, _cs,
                                             '' if _gm == _all == _n else
                                             '  *** [WARN] pokemon.db is NOT the bag the game counts -- read the recrawl warnings'))
        except Exception as _e:
            say('rescan coverage: not checked (%s)' % _e)
        walk_freshness_step()                   # H03: the tripwires' verdict + the snapshot proof, every pass
        game_news_step()
        showcase_change_step()
        _rc7 = showcase_formula_step()          # 2026-09-24: #5 every pass -- a changed game formula stops the pass
        if _rc7:
            return _rc7
        # 2026-09-08: the recrawl just re-read the game's Adventure-Effect registry in-walk; turn it into a
        # species roster and refuse to continue if the game names a species nothing protects (exit 2).
        _ae = subprocess.run([PY, os.path.join('system', 'scripts', 'derive_ae_roster.py')],
                             capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=600)
        _ae_line = ((_ae.stdout or '') + (_ae.stderr or '')).strip().splitlines()
        say('adventure effects: %s' % (_ae_line[-1][:110] if _ae_line else 'rc=%d' % _ae.returncode))
        if len(_ae_line) > 1 and job_warnings('\n'.join(_ae_line[:-1])):
            echo_job_warnings('adventure effects', '\n'.join(_ae_line[:-1]), '(this run only)')
        if _ae.returncode == 2:
            say('LIVE ADVENTURE-EFFECT SPECIES WITHOUT PROTECTION -- stopping before audits/sync; add the pid(s) to keep_config')
            return 6
    s = state()
    # THE GAME'S COUNT (user 2026-09-24: "Game shows 5743/5850"): eggs take storage too -- the walk writes them
    # -- the storage screen's number is the game's get_Count = Pokemon + eggs in incubators (the walk reads it)
    try:
        _bc = json.load(open(os.path.join('system', 'analysis', 'bag_count.json')))
        if not isinstance(_bc, dict):
            _bc = {}
    except Exception:
        _bc = {}
    # THIS WALK'S EGGS ONLY (R-B review, the H05-8 family -- this is the line the cull skill quotes): bag_count.json is
    # written right after the walk stamps last_scanned; an older (or another trainer's) file's eggs are not this bag's
    _bc_this = _read_by_walk(_bc.get('ts'), '%Y-%m-%d %H:%M:%S') is True and isinstance(_bc.get('eggs_incubated'), int)
    _inc = _bc['eggs_incubated'] if _bc_this else 0
    _used = s['bag'] + _inc
    cap_txt = (('%d (free %s%d)' % (s['cap'], '' if _bc_this else 'at most ', s['cap'] - _used)) if s['cap']
               else '? (capacity unknown)')
    if s.get('cap_old'):                       # H06-6: never an old cap passed off as this walk's
        cap_txt += ' [capacity NOT read this walk -- player_state.json is from %s; see the recrawl warnings]' % s['cap_old']
    say('bag %d%s/%s | hundos %d nundos %d | PILE %s'
        % (_used, (' (%d Pokemon + %d eggs in incubators)' % (s['bag'], _inc)) if _inc else
           ('' if _bc_this else ' (Pokemon only -- eggs in incubators not read by this walk)'), cap_txt, s['hundos'], s['nundos'],
           s['pile'] if s['pile'] is not None else '? (Transfer.txt missing)'))

    _audited = _pile_members()            # X3 (2026-09-24): the pile these audits judge -- the sync must push this one
    try:                                  # 2026-09-30, cull speed pick 1: the bytes these audits judge. Unchanged at the
        import granular_tags as _gtd      # sync -> it pushes them as they are (no second keep_policy + build_tagsets)
        _audited_files = _gtd.pushed_files_digest()
    except Exception:
        _audited_files = None             # no digest -> the sync re-runs them, as before
    res = run_audits()
    _pf_ok = preflight_finish(_pf) if _pf is not False else True   # False: no walk this pass, the sync's pre-flight runs it all
    for nm, ok, log in res:
        verdict = ([l for l in log.splitlines() if 'VERDICT' in l or 'UNEXPLAINED' in l] or ['(no verdict line)'])[-1]
        say('%-15s %s  %s' % (nm, 'PASS' if ok else '*** FAIL ***', verdict.strip()[:88]))
    for nm, w in audit_warnings(res):
        say('  ! %-15s %s' % (nm, w[:300]))
    bad = [(nm, log) for nm, ok, log in res if not ok]
    if bad:
        for nm, log in bad:
            print('\n----- %s: failing lines -----' % nm)
            for l in log.splitlines():
                if any(k in l for k in ('FAIL', 'UNEXPLAINED', 'OVERLAP', '***', 'DRIFT')):
                    print('   ', l.strip()[:130])
        say('AUDIT GATE FAILED -- SYNC NOT RUN (pile is irreversible; fix first)'); return 1
    if not _pf_ok:
        say('RECRAWL FAILED rc=4 -- aborting'); return 2      # the walk's rc 4 (its pre-flight rejected the pile), as before
    if '--no-sync' in argv:
        say('audits pass; --no-sync given, stopping before any phone write'); return 0

    catcher_pause()                            # phone again: the catcher lets go (~1 s)
    pile_on_phone_set(False)                   # a sync starts: the record of the phone's pile is void until its read-back is clean
    _pp = post_push_start()                    # starts with the sync; attaches once prune's session is up (2026-10-29)
    try:
        rc, log = run_job('/api/sync', {'dry': False, 'audited_pile_members': _audited, 'audited_tagsets': _audited_files,
                                        'reconcile': False},    # its reconcile rides the post-push session below (pick 2)
                          # attach once the write is answered: its attach overlaps prune's verify, never the write
                          on_poll=lambda j: post_push_say(_pp, 'attach') if 'INFO apply_changes:' in (j.get('log') or '') else None)
    except BaseException:
        post_push_say(_pp, 'stop')
        raise
    post_push_say(_pp, 'stop' if rc else 'go')
    # X4 (design review 2026-09-24): a write that still needs its server proof is recorded HERE, whatever the rc -- a
    # sync that failed after prune wrote some tags must not look proven on the next idle pass. Unreadable -> pending.
    _proof_pending(_sync_changed_tags(log))
    for l in log.splitlines():
        if 'apply_changes' in l or 'All tags in sync' in l or l.startswith('recompute: reusing'):
            say('  ' + l.strip()[:100])
    echo_job_warnings('sync', log, os.path.join('system', 'analysis', 'last_job_api_sync.log'))   # H06-2
    if rc:
        print('\n'.join([l for l in log.splitlines() if l.strip()][-8:]))
        if _pp:
            try:
                _pp[0].communicate(timeout=120)    # told 'stop': it detaches (if it attached) and ends
            except Exception:
                _pp[0].kill()
        say('SYNC FAILED rc=%s' % rc); return 3
    catcher_pause(wait=False)                  # re-arm (90 s) for retire / verify / Remote Trade / Evolve for Size / tag order

    # ONE POST-PUSH SESSION (2026-09-30, cull speed pick 2; user: "1,2, go"). The retire step and Remote Trade + the tag
    # order each attached on their own: each a crash roll and ~5-8 s. sync_post_tags.py --retire runs them in ONE
    # session, in the old order: retire (fail-soft), Remote Trade, the tag order. Its reconcile report left the cull
    # 2026-10-29 (POST_PUSH_ARGS). The ladder starts first so it overlaps that phone time; it already overlapped Remote
    # Trade's DB mirror, the only thing this session writes that it reads.
    _lr = ladder_start()
    _rb = report_start()
    try:
        _post = post_tags_run(POST_PUSH_ARGS, pp=_pp)
    except Exception as _pe:
        _post = (subprocess.CompletedProcess(['sync_post_tags.py'], 1, '', 'not run: %s' % _pe),
                 {'RECONCILE': [], 'RETIRE': [], 'REMOTE TRADE': [], 'HUNDO BUCKETS': [], 'TAG ORDER': []})
    catcher_pause(wait=False)                  # re-arm (90 s) for verify

    # RETIRED tag shells (2026-09-09): prune has just stripped their members; retire_tags deletes the empty shells one
    # at a time, up to its own --max, and stops at the first DeleteTag refusal (the game can cut a session off after
    # 1-3 deletions). FAIL-SOFT: never changes this run's rc. Since 2026-09-30 it runs inside the post-push session
    # above (every pass: its plan() does the grace bookkeeping, then deletes only a retired / due-empty shell that is
    # actually on the device). A census alarm right after the push ('Transfer 9 -> 0') was HIM releasing the pile in
    # those seconds, not collateral. Since 2026-11-18 retire reads WHO left: a member that is gone from the bag is his
    # release (one plain line, the run goes on); a Pokemon that left a tag and is still in the bag stops it as before.
    # THE REASON, NOT JUST THE TALLY (2026-09-23: "deleted 3 ... 7 left" was printed with no reason). retire_tags
    # prints a DeleteTag refusal, a collateral-census stop and its problem lines, a regained-member skip, a shell
    # that still holds members, or an uncleared DB mirror ABOVE its last line -- echo each of those, then the tally.
    _rl = [l for l in _post[1]['RETIRE'] if l.strip()]
    _rfail = [l for l in _rl if l.startswith('RETIRE failed')]
    _coll = False
    for _l in (_rl if _rfail else _rl[:-1]):
        _coll = _coll or 'COLLATERAL' in _l
        if _coll or any(k in _l for k in ('refused', 'regained', 'still holds', 'not cleared')):
            say('retire:   %s' % _l.strip()[:160])
    say('retire: %s' % ((_rfail[-1] if _rfail else _rl[-1]).strip()[:240] if _rl else 'no output'))

    try:
        sys.path.insert(0, os.getcwd())
        import verify_tags_live as _vtl
        _playing = _vtl.user_is_playing()
    except Exception:
        _playing = True
    # NEVER RESTART POGO UNDER THE CATCHER (user 2026-09-25: "without interrupting the catcher at all, cull"): the
    # server-proof restart kills the game the auto-catcher is attached to. A live catcher on the gadget (:27047)
    # counts as playing, so the proof stays deferred.
    if not _playing:
        try:
            import pogo_il2cpp as _pg
            _n = subprocess.run(['adb', '-s', _pg.ADB_TARGET, 'shell', "su -c 'ss -tn | grep -c :27047'"],
                                capture_output=True, text=True, timeout=15).stdout.strip()
            if _n not in ('', '0'):
                _playing = True
                say('catcher attached on :27047 -> counted as playing (no second cache read)')
        except Exception:
            _playing = True                    # cannot tell -> do not restart
    _pending = _proof_pending(_sync_changed_tags(log))
    if _playing or not _pending:
        # prune's fresh post-write re-walk already proved every pushed tag equal; a second cache read adds an attach
        # and nothing else. The restart-based SERVER proof only happens when the phone is idle AND a write is
        # still waiting for it (this pass's, or one deferred while he was playing) -- and since 2026-09-25 it never
        # happens at all (verify_tags_live is cache-only; see _unproven_note).
        say("VERIFY OK (prune's fresh read-back after the push is clean; %s) -- %s"
            % ('user playing -> no second cache read' if _playing else 'no tag written -> no second cache read',
               _unproven_note(log)))
        pile_on_phone_set(True, log)           # the phone holds this pile: the next walk can tell what he took out of it
        say('DONE -- %s' % _done_text(state()['pile'], log))
        post_tags_say(*_post)                  # Remote Trade + the tag order ran in the post-push session above
        catcher_resume()                       # last phone step done -- the reports are offline
        ladder_finish(_lr)
        report_step(bg=_rb)
        return 0
    catcher_pause(wait=False)                  # verify is a cache reconcile only -- it never restarts PoGo (2026-09-25)
    v = subprocess.run([PY, 'verify_tags_live.py'], capture_output=True, text=True,
                       encoding='utf-8', errors='replace')
    if v.returncode != 0:
        # CACHE LAG (2026-09-09): right after a large push the client's tag-binding cache can read 0 members
        # for the tags just rewritten, so the first reconcile reports DRIFT/rc=1 although prune's own fresh-walk
        # verify passed and a reconcile run a minute later is clean. One retry after 20 s before calling it a
        # failure -- a false VERIFY FAILED here makes the watcher report rc=4 "needs a look" for nothing.
        say('verify: first pass rc=%d -- waiting 20 s for the tag cache to settle, then retrying once' % v.returncode)
        time.sleep(20)
        v = subprocess.run([PY, 'verify_tags_live.py'], capture_output=True, text=True,
                           encoding='utf-8', errors='replace')
    vout = v.stdout or ''
    if v.returncode == 0 and 'genuine server refetch' in vout and os.path.exists(PROOF_PENDING):
        os.remove(PROOF_PENDING)             # every write so far is server-proven
    for l in vout.splitlines():
        if any(k in l for k in ('  OK', 'DRIFT', 'All tags in sync', 'VERIFIED', 'CACHE reconcile',
                                'VERIFICATION FAILED', 'ACTIVELY PLAYING')):
            print('    ' + l.rstrip()[:110])
    say('VERIFY %s' % (('OK (a second client-cache reconcile, fresh attach: clean) -- %s' % _unproven_note(log))
                        if v.returncode == 0 else '*** FAILED ***'))
    if v.returncode == 0:
        pile_on_phone_set(True, log)           # the phone holds this pile: the next walk can tell what he took out of it
    say('DONE -- %s%s' % (_done_text(state()['pile'], log), '' if v.returncode == 0 else ' (VERIFY FAILED)'))
    # THE FOREVER-FRIENDS TRADE WINDOW, REFRESHED EVERY CULL (user 2026-09-19: "make this a part of your cull every
    # time to update it"). Same session shape as the tag sync; never creates a tag, and a failure here never fails the
    # cull -- the pile is the irreversible output, a trade label is not.
    post_tags_say(*_post)                      # Remote Trade + the tag order ran in the post-push session above
    catcher_resume()                           # last phone step done -- the reports are offline
    ladder_finish(_lr)
    report_step(verify_failed=v.returncode != 0, bg=_rb)
    return 0 if v.returncode == 0 else 4

if __name__ == '__main__':
    sys.exit(main())
