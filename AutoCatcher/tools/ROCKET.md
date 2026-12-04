# Rocket Battle (AutoCatcher app 1.11, owned by the AutoCatcher session)

Benny 2026-12-02: "work like gym mode, fastest and most effective ways to win". 2026-12-04: "add this feature as a button
within the autocatcher app. with options." The switch runs ON THE PHONE (Termux), like Gym Battle: the PC can be off.

**It moves and battles in his game: it starts only when HE flips the switch.** Nobody else writes `pogo_rocket.on`.

## What it does
1. Reads the live Rocket stops from the game's own map directory and picks the next one by the options.
2. Jumps there (GPS Joystick TELEPORT, only when jumps are on and the joystick is spoofing) and circles the stop like gym
   mode (15 m, 10.4 km/h). Taps the grunt figure's own tap delegate. "Walk closer" = the same stop again, never a new jump.
3. On the party screen: ranks the LIVE bag for this grunt or leader (PvP numbers, real seconds to win), takes the two best
   + the buddy last (or the three best), heals to 90 %, writes the team into the party on screen, reads it back, submits.
4. Battles: fast attacks through the battle's own gesture handler; a charged move only when it is the fastest defeat
   (grunts never shield); shields answered; the minigame's own hit counter; a swap to the better counter.
5. Rewards, the shadow Pokemon's encounter (Premier Balls), back to the map, next one. A leader's "Use your Rocket Radar?"
   is answered YES in the game.

**No screen taps, ever** (Benny 12-03: "all these actions need to happen in game"): every action is the game's own method,
called on the game's thread from ONE hook (the scheduler's LateUpdate). The one exception is Android's BACK off an AR
screen. Giovanni (the Super Rocket Radar) is never fought. No Slaking, no Regigigas in a team.

## Files
| File | What it is |
|---|---|
| `rocket_run.py` | The runner: the in-game script (JS) + its host. The same file on the PC (adb) and on the phone (`on_phone.py`). |
| `rocket_counters.py` | Who fights whom: game master combat moves, type chart, lineups, the live roster. `--selftest`. |
| `rocket_lineups.json` | Grunt and leader lineups (Leek Duck; its `source` line says when it was read). Refresh it when the Rocket rotation changes, then deploy it. |
| `../run_rocket.sh` | The switch's supervisor on the phone. `run_rocket.sh --preflight` = the read-only check after a deploy. |
| `test_rocket_phone.py` | Offline check: the runner read (no screen taps, one hook, flag-only exports), its rules, and `run_rocket.sh` run under bash against a fake runner. CI runs it. |
| `rocket_state/` | Runtime state on the phone, NOT in git: `logs/rocket_MMDD_HHMMSS.log` (the last 20), `run_rocket.log`, `run.json` (this run's counters), `cycles.jsonl` (where each battle's seconds went), `cht.txt`, `fa_route.txt`, `gm_cache.json`, `preflight.log`. |

## The switch and its options (files in `/data/local/tmp`, written by `catcher_ctl.sh`)
| File | Verb | Meaning |
|---|---|---|
| `pogo_rocket.on` | `rocket-on` / `rocket-off` | `1` = on. `rocket-on` writes it only when it was off (the file's time is the run's identity) and starts `run_rocket.sh`; `rocket-off` writes the flag and nothing else. |
| `pogo_rocket_target.on` | `rocket-target-all` / `-leaders` / `-grunts` | all = every grunt and leader, nearest first. leaders = only the grunts a Rocket Radar needs (6 Mysterious Components), then the leader: "no extra battles". grunts = no leader, no radar used. |
| `pogo_rocket_stop.on` | `rocket-stop-<N>` | Stop after N wins (leaders mode: N leaders beaten), counted since the flip. `0` = no count. |
| `pogo_rocket_range.on` | `rocket-range-<metres>` | How far it may jump (default 2500). `0` = no jumps: it moves him nowhere and takes only Rocket stops already in reach. |
| `pogo_rocket_buddy.on` | `rocket-buddy-on` / `-off` | `1` = the buddy fights last (slot 3); `0` = the three best. |
| `pogo_rocket_quick.on` | `rocket-quick-on` / `-off` | `1` = the charged-move minigame ends as soon as it is Excellent (his yes, 12-03); `0` = it runs its full time. |
| `pogo_rocket_status.txt` | (the runner, the supervisor) | ONE line for the app, `HH:MM:SS text`, at least every 15 s. `STOPPED: ...` = it stopped itself, `DONE: ...` = the count is reached. |

A missing option file or nonsense in it = the default. The runner reads the options between battles; nothing restarts.

## How it stops
- **Switch off:** the runner reads the switch itself, finishes the battle in progress (never left without attacks), lets go
  of the game; the supervisor writes `off` and leaves. Nothing is ever killed.
- **DONE** (exit code 87): the count of STOP AFTER is reached. Raise the count, change the target, or flip the switch off and
  on, and it goes on (the supervisor asks the runner afresh; it answers without touching the game when the count still holds).
- **STOPPED** (exit code 86), until the switch is set again: two lost battles in a row; no fast attack landed in a battle; a
  team could not be set; a game version it cannot hook; the game closed twice within 30 s of its attach (10 minutes).
- Three runs in a row that failed inside 60 s = STOPPED as well.
- **Gym Battle goes first:** while `pogo_gym.on` is 1 (or a gym process is alive) no Rocket runner is started, and one at work
  leaves after its battle. `run_gym.sh` starts no gym runner beside a Rocket runner. Catch Rewards needs both off.
- Pokemon GO off screen: nothing acts; after 60 s it lets go of the game and attaches again when the game is back.
- The first bag read waits for two things and never fails on them: he is in another app (the app itself, right after
  the flip -- the game's thread stands still) and he is in a battle (the bag is never read during one). Only 25 s on
  screen, with no battle, and still no answer is a STOPPED.
- "The game closed" means the game's process is gone after the session was lost. The runner's own detach is never counted
  (frida reports it as `application-requested`; counted, every quick normal stop looked like a crash -- found 12-04).
- The game is never started, stopped or restarted by any of this.

## After a deploy
```
./deploy.sh tools/rocket_run.py tools/rocket_counters.py tools/rocket_lineups.json run_rocket.sh catcher_ctl.sh
adb -s <phone> shell "su -c 'am startservice --user 0 -n com.termux/com.termux.app.RunCommandService -a com.termux.RUN_COMMAND \
  --es com.termux.RUN_COMMAND_PATH /data/data/com.termux/files/usr/bin/bash \
  --esa com.termux.RUN_COMMAND_ARGUMENTS /data/data/com.termux/files/home/pogo/run_rocket.sh,--preflight --ez com.termux.RUN_COMMAND_BACKGROUND true'"
adb -s <phone> shell "su -c 'cat /data/data/com.termux/files/home/pogo/tools/rocket_state/preflight.log'"     # last line: PREFLIGHT PASS
```
The preflight is read-only (attach, read the map / the radar parts / the bag / the buddy, rank a team, unload) and runs in
Termux's own context, which is what the switch uses. A new runner file is picked up at the runner's next start; never edit
`run_rocket.sh` in place while it runs (deploy.sh replaces the file, which is safe).

## Game facts the runner depends on (0.437)
- The Rocket / GBL battle handler is `CombatVNextGestureHandler` (found with `UnityEngine.Object.FindObjectOfType`). A fast
  attack fires on touch-DOWN: `pressGesture.pressedInvoker`, then `releaseGesture.releasedInvoker`.
- Grunt talk = `IncidentInvasionDialogGui.ClickedToContinue()`; the BATTLE prompt = `NpcTrainerInterstitialGui.PressChallenge()`;
  radar YES = `BaseModalDialog.ButtonPressed(ModalEvent.OK = 1)`; a swap = `SwapButtonVNext.Swap()` on the button whose CP label matches.
- `InvasionCharacter`: 4 / 5 plain grunts, 6..39 typed, 41 Cliff, 42 Arlo, 43 Sierra, 44 Giovanni, 45 / 46 decoy, 47 / 48 ghost, 49 / 50 electric.
- Items: 1501 Mysterious Component (1 per grunt win; the 6th builds a radar), 1502 Rocket Radar (a leader then appears on the
  map by itself), 1503 Super Rocket Radar.
- The bag's list is read on the game thread (`PokemonBagImpl.get_AllPokemon`, the layout the cull's walk uses), 800 Pokemon a
  frame, never during a battle.
