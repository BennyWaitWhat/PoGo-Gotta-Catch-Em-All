#!/data/data/com.termux/files/usr/bin/bash
# Rocket Battle supervisor: the AutoCatcher app's Rocket Battle switch, ON THE PHONE, no PC. Benny 2026-12-04: "add this
# feature as a button within the autocatcher app. with options." (the Rocket runner of 12-02/03: jump to Team GO Rocket,
# win the fastest way, catch the shadow Pokemon, repeat). It lives ONLY while /data/local/tmp/pogo_rocket.on holds 1 (the
# app writes it: catcher_ctl.sh rocket-on / rocket-off). While it does:
#   - the game is up and no Rocket runner is alive: it starts ONE, from ~/pogo,
#       python -u tools/rocket_run.py --switch /data/local/tmp/pogo_rocket.on --status /data/local/tmp/pogo_rocket_status.txt
#     (the log: tools/rocket_state/logs/rocket_MMDD_HHMMSS.log; one line of extra options, if you want any:
#     tools/rocket_state/switch_args.txt). The runner reads the switch and the app's options itself, live, and writes the
#     app's status line itself while it lives.
#   - nothing is started while Gym Battle is on or a gym process is alive ("waiting: Gym Battle is on"), nor while Catch
#     Rewards runs: two battle helpers never run in one game. Gym Battle switched on while a Rocket runner is at work:
#     the runner finishes its battle and leaves by itself.
#   - the runner ended with exit code 0 (the switch, Gym Battle, or the game went away): it is started again when its turn
#     comes. 87 = the count of STOP AFTER is reached: "DONE: ..." stays on the app's line until the switch, the count or the
#     target changes. 86 = the runner stopped itself (a lost battle twice, no attack landing, a game version it cannot
#     hook): "STOPPED: ..." stays until the switch is set again. Any other code: three runs in a row that each ended inside
#     60 s = STOPPED as well.
#   - the switch goes off: the runner sees it itself, finishes the battle in progress, lets go of the game; then this
#     writes "off" and leaves.
# It never kills a runner, never starts or restarts the game, never sends the joystick anything, never writes the switch.
# Safe to start twice: the second copy finds the lock and leaves. One line for the app, /data/local/tmp/
# pogo_rocket_status.txt ("HH:MM:SS text"), rewritten at least every 15 s -- the app calls it dead after 60 s.
# tools/ROCKET.md has the rest.
#   run_rocket.sh --preflight    after a deploy, before the switch is ever flipped: a READ-ONLY check, one PASS / FAIL line each.
export PREFIX=/data/data/com.termux/files/usr
export HOME=/data/data/com.termux/files/home
export LD_LIBRARY_PATH=$HOME/applibs:$PREFIX/lib
export PATH=$PREFIX/bin:/system/bin
export POGO_ON_PHONE=1 PYTHONIOENCODING=utf-8
T=/data/local/tmp
FLAG=$T/pogo_rocket.on
STATUS=$T/pogo_rocket_status.txt
GYMFLAG=$T/pogo_gym.on
P=$HOME/pogo                       # the phone's copy of the repo's AutoCatcher folder
POLL=5                             # s between looks at the switch
EVERY=15                           # a line of this script is rewritten at least this often (the app's limit: 60 s)
QUICK_S=60; QUICK_MAX=3            # this many failed runs in a row that each ended inside QUICK_S = stop trying
GAP=5                              # a runner that ended gets this long to let go of the game before the next one starts
GAME_EVERY=10                      # while the game is closed, its gadget is looked for this often (each look is one su call)
SILENT=75                          # a live runner that has written no status line for this long is said to be not answering
LOCK_WAIT=10                       # a second copy waits this long for a first one that may be on its way out
KEEP_LOGS=20
# The newest installed python3.N, a real file (run_catch.sh says why it is never hard-coded).
PY=
for p in "$PREFIX"/bin/python3.[0-9] "$PREFIX"/bin/python3.[0-9][0-9]; do [ -f "$p" ] && PY=$p; done
PY=${PY:-$PREFIX/bin/python3}
flag() { tr -d '[:space:]' 2>/dev/null < "$FLAG"; }
# ON = the switch file holds 1. One read can land between the app's truncate and its write: "not 1" is believed only twice.
on() { [ "$(flag)" = 1 ] || { sleep 0.3; [ "$(flag)" = 1 ]; }; }
# PoGo's gadget listens only while the game runs. Read its LISTEN entry, never connect (run_catch.sh: a connect-and-hang-up
# probe aborts the game).
game_up() { su -c 'cat /proc/net/tcp' 2>/dev/null | grep -q ':69A7 00000000:0000 0A'; }
# Every Rocket runner this user has ([r]: never this grep itself).
runners() { ps -ef 2>/dev/null | grep '[r]ocket_run\.py' | awk '{print $2}'; }
root_id() { su -c 'id -u' 2>/dev/null; }
# Gym Battle: its switch, and its processes (the supervisor can start a runner at any moment; a runner outlives it while
# it unloads; its --preflight attaches as well).
gym_on() { [ "$(tr -d '[:space:]' 2>/dev/null < "$GYMFLAG")" = 1 ]; }
gym_busy() { ps -ef 2>/dev/null | grep -qE '[r]un_gym\.sh|[g]ym_run\.py'; }
# Catch Rewards (the app's one-shot reward catcher) needs the game to itself (catcher_ctl.sh: NEVER TWO GAME CLIENTS).
rewards_alive() { ps -ef 2>/dev/null | grep -q '[r]eward_phone\.py'; }
# The offline check only (tools/test_rocket_phone.py): a temp folder stands in for the phone. Nothing on the phone sets this.
[ -n "${ROCKET_TEST_ENV:-}" ] && . "$ROCKET_TEST_ENV"
S=$P/tools/rocket_state
LOCK=$S/run_rocket.lock

now() { date +%s; }
log() { echo "$(date '+%m-%d %H:%M:%S') $*" 2>/dev/null >> "$S/run_rocket.log"; }
ftime() { date -r "$1" +%s 2>/dev/null; }
flag_time() { ftime "$FLAG"; }
# What a DONE answers to: the switch, the count, the target. One of them written again = the runner is asked afresh (it
# says DONE again at once, without touching the game, when the count is still reached).
sig() { echo "$(ftime "$FLAG")/$(ftime "$T/pogo_rocket_stop.on")/$(ftime "$T/pogo_rocket_target.on")"; }
# A runner of THIS switch: --switch on its command line (and not the look-only --preflight, which leaves by itself).
is_switch_runner() {
  local c; c=$(tr '\0' ' ' 2>/dev/null < "/proc/$1/cmdline")
  case "$c" in *--preflight*) return 1 ;; *--switch*) return 0 ;; esac
  return 1
}
extra() { grep -v '^[[:space:]]*#' "$S/switch_args.txt" 2>/dev/null | tr '\n\r' '  '; }
# Another copy of this supervisor is alive: the lock's pid lives and is a run_rocket (never this process itself).
sup_alive() {
  local p; p=$(cat "$LOCK/pid" 2>/dev/null)
  [ -n "$p" ] && [ "$p" != "$$" ] && kill -0 "$p" 2>/dev/null && grep -q run_rocket "/proc/$p/cmdline" 2>/dev/null
}

# status TEXT [once]: the app's one line. The same text again is rewritten only every $EVERY s (once: never again).
status() {
  local t; t=$(now)
  if [ "$1" = "$said" ] && { [ -n "${2:-}" ] || [ $((t - said_at)) -lt "$EVERY" ]; }; then return 0; fi
  if { printf '%s %s\n' "$(date +%H:%M:%S)" "$1" > "$STATUS"; } 2>/dev/null || mkstatus "$1"; then
    [ "$1" = "$said" ] || log "status: $1"
    said=$1; said_at=$t
  fi
}
# The file is gone (never made, or a cleanup): Termux cannot create one in /data/local/tmp, root can -- root-owned, 666,
# shell_data_file, the way catcher_ctl.sh makes a flag. (The text goes through a quoted shell word: no quote may be in it.)
mkstatus() {
  local s=${1//\'/}
  su -c "echo '$(date +%H:%M:%S) $s' > $STATUS && chmod 666 $STATUS && chcon u:object_r:shell_data_file:s0 $STATUS" >/dev/null 2>&1
}

# One supervisor at a time (mkdir is atomic). A copy that is alive keeps the lock: wait a little -- it may be on its way
# out while the switch was set again -- then leave. A lock nobody alive holds (a reboot, a kill) is taken over.
take_lock() {
  local i=0 e=0 p
  while ! mkdir "$LOCK" 2>/dev/null; do
    p=$(cat "$LOCK/pid" 2>/dev/null)
    if [ -z "$p" ] && [ "$e" -lt 3 ]; then e=$((e + 1)); sleep 1; continue; fi     # (made this instant: its pid is not written yet)
    if [ -n "$p" ] && kill -0 "$p" 2>/dev/null && grep -q run_rocket "/proc/$p/cmdline" 2>/dev/null; then
      i=$((i + 1)); [ "$i" -gt "$LOCK_WAIT" ] && return 1
      sleep 1
    else
      rm -rf "$LOCK"
    fi
  done
  echo $$ > "$LOCK/pid"
}

start_runner() {
  ls -1t "$S/logs"/rocket_*.log 2>/dev/null | tail -n +"$KEEP_LOGS" | while IFS= read -r f; do rm -f "$f"; done
  LOG=$S/logs/rocket_$(date +%m%d_%H%M%S).log
  [ -e "$STATUS" ] || mkstatus "starting: attaching to the game"      # the runner can only write a file that is there
  # (trap '' HUP: a terminal that goes away must never take an attached runner with it)
  ( set -f; trap '' HUP; cd "$P" && exec "$PY" -u tools/rocket_run.py --switch "$FLAG" --status "$STATUS" $(extra) >> "$LOG" 2>&1 ) &
  pid=$!; child=1; started=$(now)
  echo "$pid $started $LOG" > "$S/run_rocket.child"
}

# The runner's last word: the newest "HH:MM:SS STOP: / DONE: / FAIL: text" line near the end of its log -> kind, why.
last_word() {
  local l
  l=$(tail -n 14 "$LOG" 2>/dev/null | grep -E '^[0-9:]{8} (STOP|DONE|FAIL): ' | tail -n 1); l=${l%$'\r'}
  kind=; why=
  [ -n "$l" ] || return 0
  l=${l#* }; kind=${l%%:*}; why=${l#*: }
}

# The switch is ON: what this pass does about it.
step_on() {
  local o age
  if [ -n "$latched" ]; then
    if [ "$latch_kind" = done ]; then
      if [ "$(sig)" != "$latch_sig" ]; then log "the switch, the count or the target was set again: asking the runner afresh"; latched=; fi
    elif [ "$(flag_time)" != "$latch_sig" ]; then
      log "the switch was set again: trying afresh"; latched=; quick=0
    fi
  fi
  if [ -n "$latched" ]; then status "$latched"; return; fi
  if [ -n "$pid" ]; then             # the runner writes the app's line itself: this only says so when it does not
    age=$(( t - $(ftime "$STATUS" || echo 0) ))
    if [ $((t - started)) -gt "$SILENT" ] && [ "$age" -gt "$SILENT" ]; then status "the Rocket runner is not answering (no status line for $age s)"; fi
    return
  fi
  for o in $(runners); do            # (a runner of this switch was adopted before this)
    status "another Rocket runner is already running on the phone -- left alone"; return
  done
  if gym_on; then status "waiting: Gym Battle is on -- switch it off first"; return; fi
  if gym_busy; then status "waiting: Gym Battle is still letting go of the game"; return; fi
  if rewards_alive; then status "waiting: Catch Rewards is running"; return; fi
  if [ $((t - gcheck)) -ge "$GAME_EVERY" ]; then gcheck=$t; if game_up; then gup=1; else gup=0; fi; fi
  if [ "$gup" != 1 ]; then status "the game is closed -- the runner attaches when you open it"; return; fi
  if [ $((t - ended_at)) -lt "$GAP" ]; then status "starting again in a moment"; return; fi
  start_runner
  log "switch ON, the game is up: runner started (pid $pid, log ${LOG##*/})"
  said=; status "starting: attaching to the game"
}

# run_rocket.sh --preflight: a READ-ONLY check after a deploy, before the switch is ever flipped. One PASS / FAIL line per
# check, on the screen and in tools/rocket_state/preflight.log; exit code 0 = no FAIL. It never writes the switch, the
# status line or the lock, starts no runner and stops none. Its second half is rocket_run.py --preflight: attach, read (the
# Rocket stops on the map, the radar parts, your Pokemon, the buddy), rank a team, unload -- nothing is tapped, set,
# submitted or thrown, the joystick gets nothing. Never beside a live Rocket runner, its supervisor, or Catch Rewards.
preflight() {
  local bad=0 f o rc
  trap '' HUP PIPE                 # a terminal that goes away (adb drops) must not cut the attach half off mid-look
  mkdir -p "$S/logs" 2>/dev/null
  : 2>/dev/null > "$S/preflight.log"
  tell() { printf '%s\n' "$*"; printf '%s\n' "$*" 2>/dev/null >> "$S/preflight.log"; }
  ok() { tell "PASS  $*"; }
  no() { tell "FAIL  $*"; bad=$((bad + 1)); }
  tell "$(date '+%Y-%m-%d %H:%M:%S') Rocket Battle switch preflight (read-only)"
  if [ -x "$PY" ]; then ok "python: $("$PY" -V 2>&1 | tr -d '\r') ($PY)"; else no "python: $PY is not there"; fi
  for f in run_rocket.sh catcher_ctl.sh pogo_il2cpp.py tools/rocket_run.py tools/rocket_counters.py tools/rocket_lineups.json \
           tools/live_graph_js.py tools/dump_game_limits.py tools/cutoff_hunt.py tools/on_phone.py \
           pogo_extract/gamemaster_pokeminers.json pogo_extract/form_enum.json; do
    if [ -r "$P/$f" ]; then ok "file $f ($(($(wc -c < "$P/$f"))) bytes)"; else no "file $f is not in $P"; fi
  done
  if grep -q 'rocket-on)' "$P/catcher_ctl.sh" 2>/dev/null; then ok "catcher_ctl.sh knows the rocket verbs"; else no "catcher_ctl.sh on the phone has no rocket verbs (deploy it)"; fi
  if [ -w "$S" ] && [ -w "$S/logs" ]; then ok "folder tools/rocket_state: this user can write it"
  else no "folder tools/rocket_state: cannot be written (it must belong to the Termux user)"; fi
  if [ -r "$FLAG" ]; then ok "switch file: readable, it holds '$(flag)' (left as it is)"
  else tell "NOTE  switch file: not there yet (the first tap of the switch makes it, through root)"; fi
  if [ -w "$STATUS" ]; then ok "status file: writable (left as it is)"
  else tell "NOTE  status file: not there yet (the supervisor makes it at its first line, through root)"; fi
  o=$(root_id)
  if [ "$o" = 0 ]; then ok "root: su answers"; else no "root: su gave '$o' (Magisk must allow Termux)"; fi
  if game_up; then ok "game: its gadget is listening (port 27047)"; else no "game: not running -- open it, wait a minute, run this again"; fi
  o=$(runners | tr '\n' ' ')
  if [ -n "$o" ]; then
    no "a Rocket runner is alive (pid $o): the attach checks are never run beside one -- switch off first"
  elif sup_alive; then
    no "the switch's supervisor is running: it may start a runner at any moment -- switch off, wait for 'off', run this again"
  elif rewards_alive; then
    no "Catch Rewards is running (reward_phone.py): the attach checks are never run beside it -- wait until it is done"
  elif [ "$bad" != 0 ]; then
    tell "SKIP  the attach checks (rocket_run.py --preflight): fix the FAIL lines above first"
  else
    if gym_busy; then tell "NOTE  a gym process is alive: this check only reads; the Rocket runner itself waits while Gym Battle is on"; fi
    ( cd "$P" && exec "$PY" -u tools/rocket_run.py --preflight ) 2>&1 | while IFS= read -r o; do tell "${o%$'\r'}"; done
    rc=${PIPESTATUS[0]}
    [ "$rc" = 0 ] || no "rocket_run.py --preflight ended with exit code $rc (its own lines are above)"
  fi
  if [ "$bad" = 0 ]; then tell "PREFLIGHT PASS"; return 0; fi
  tell "PREFLIGHT FAIL ($bad)"; return 1
}
if [ "${1:-}" = --preflight ]; then preflight; exit $?; fi

said=; said_at=0
mkdir -p "$S/logs" 2>/dev/null
ready=
[ -f "$P/tools/rocket_run.py" ] && [ -f "$P/tools/rocket_counters.py" ] || ready="tools/rocket_run.py is not on the phone"
[ -w "$S" ] && [ -w "$S/logs" ] || ready="pogo/tools/rocket_state cannot be written"
if [ -n "$ready" ]; then           # a deploy that is not finished: say so for as long as the switch is on, start nothing
  while on; do status "STOPPED: $ready -- ask Claude"; sleep "$POLL"; done
  status off once
  exit 0
fi
take_lock || exit 0
trap 'rm -rf "$LOCK"' EXIT
trap 'exit 0' TERM INT
trap '' HUP                        # its terminal going away is not the switch going off
pid=; child=0; started=0; LOG=; quick=0; latched=; latch_kind=; latch_sig=; ended_at=0; gup=0; gcheck=0; kind=; why=
[ "$(wc -c 2>/dev/null < "$S/run_rocket.log" || echo 0)" -gt 1000000 ] 2>/dev/null && mv -f "$S/run_rocket.log" "$S/run_rocket.log.1"
log "supervisor up (pid $$)"

while :; do
  t=$(now)
  if [ -n "$pid" ] && ! kill -0 "$pid" 2>/dev/null; then                       # the runner ended
    rc='?'; if [ "$child" = 1 ]; then wait "$pid" 2>/dev/null; rc=$?; fi
    ran=$((t - started)); rm -f "$S/run_rocket.child"
    last_word
    # A runner this copy did not start itself has no exit code to give: its last word stands in for it.
    if [ "$rc" = '?' ]; then case "$kind" in DONE) rc=87 ;; STOP) rc=86 ;; FAIL) rc=1 ;; *) rc=0 ;; esac; fi
    case "$rc" in
      0)  log "the runner (pid $pid) ended after $ran s (exit code 0: the switch, Gym Battle, or the game went away)"; quick=0 ;;
      87) latched="DONE: ${why:-the count is reached -- for more: raise STOP AFTER, or flip the switch off and on}"; latch_kind=done; latch_sig=$(sig); quick=0
          log "the runner (pid $pid) ended after $ran s: $latched" ;;
      86) latched="STOPPED: ${why:-the Rocket runner stopped itself -- ask Claude}"; latch_kind=stopped; latch_sig=$(flag_time)
          log "the runner (pid $pid) ended after $ran s: $latched (the last log: ${LOG##*/})" ;;
      *)  log "the runner (pid $pid) ended by itself after $ran s (exit code $rc)${why:+: $why}"
          if [ "$ran" -lt "$QUICK_S" ]; then quick=$((quick + 1)); else quick=0; fi
          if [ "$quick" -ge "$QUICK_MAX" ]; then
            latched="STOPPED: the Rocket runner quit $quick times in a row${why:+ ($why)} -- ask Claude"; latch_kind=stopped; latch_sig=$(flag_time)
            log "$latched (the last log: ${LOG##*/})"
          fi ;;
    esac
    pid=; child=0; ended_at=$t
  fi
  if [ -z "$pid" ]; then                                                       # a runner of this switch that outlived its
    for o in $(runners); do                                                    # supervisor is this copy's now
      is_switch_runner "$o" || continue
      pid=$o; child=0; started=$t; LOG=$(ls -1t "$S/logs"/rocket_*.log 2>/dev/null | head -1)
      if read -r cp cs cl 2>/dev/null < "$S/run_rocket.child" && [ "$cp" = "$o" ]; then started=$cs; LOG=$cl; fi
      log "a runner this switch started earlier is alive (pid $pid): it is this supervisor's now"
      break
    done
  fi
  if on; then
    step_on
  elif [ -n "$pid" ]; then                                                     # OFF: never a kill -- the runner reads the switch
    if [ "${off_said:-}" != "$pid" ]; then off_said=$pid; log "switch OFF: the runner (pid $pid) finishes its battle and lets go by itself"; fi
    age=$(( t - $(ftime "$STATUS" || echo 0) ))
    if [ "$age" -gt "$SILENT" ]; then status "stopping: the Rocket runner has not let go yet (no status line for $age s)"; fi
  else
    status off once                                                            # one last line, then nothing more is written
    log "switch OFF, no runner alive: leaving"
    exit 0
  fi
  sleep "$POLL"
done
