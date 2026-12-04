# AutoCatcher

On-phone automation for Pokémon GO on a rooted Pixel 9 Pro. It catches wild, lure and incense Pokémon, taps event map
tappables (apples), spins stops, clears Field Research reward encounters, and reports when the server is refusing
actions. The code attaches to the game's Frida gadget and calls the game's own methods. Nothing forges server requests.

Owner: the **AutoCatcher** Claude session. `tools/gym_*.py`, `tools/buddy_tapper.py`, `tools/live_graph_js.py` and
`tools/test_graph_pick.py` belong to the **Gym Battle** session. `../pogo_extract/` (the bag database, culls and tags)
belongs to the **Pokemon Inventory** session. No session edits another's files.

## What runs where

| Where | What | Entry point |
|---|---|---|
| **Phone** (Termux, always on) | The catcher: wild/lure/incense catching, apples, auto-spin, limit detection | `system/scripts/game_write/catch_loop_fast.py`, run by `catch_phone.py` → `run_catch.sh` → `catcher_ctl.sh` |
| Phone | Toggles | flag files `/data/local/tmp/pogo_{catch,spin,tap,perfect,apples}.on` (content `1`/`0`), `pogo_berries.on` (`1` = Pinap and Razz, `pinap`, `razz`, anything else = none) and `pogo_dust.on` (High stardust only: a whole number; `0`, no file or anything else = catch everything, `1` = everything that pays more than a normal catch: higher-paying species and anything weather-boosted (+25%), `N` = only catches worth N or more stardust, a weather boost counted; every shiny is always caught); the Auto-Catcher app (its switch tiles, its High stardust bar and its Berries bar); or `catcher_ctl.sh <feature>-on/off`, `catcher_ctl.sh berries-off / berries-pinap / berries-razz / berries-on` and `catcher_ctl.sh dust-off / dust-on / dust-500 / dust-700 / dust-1000` (any `dust-<whole number>`). The berries and dust verbs write the flag and nothing else. What each High stardust step means today (how many species, which ones) is not in the app: it reads `/data/local/tmp/pogo_dust_levels.txt`, which the catcher writes (line 1 `base=100 species=1024 batch=<id>`, then `<N> <count>[ names]` for the levels 1, 500, 700, 1000) |
| Phone | Reward catcher, on demand | `catcher_ctl.sh rewards [--dry]` → `reward_phone.py` → `reward_catcher.py` |
| Phone → PC | CULL NOW button (app 1.2, 2026-11-05) | the app writes `/data/local/tmp/pogo_cull.req` as root; the PC's `pogo_extract/cull_button.py` (Pokemon Inventory) runs one cull per tap and writes `/data/local/tmp/pogo_cull_status.txt`, which the app shows |
| Phone | Gym Battle switch (app 1.3, 2026-11-18) | `/data/local/tmp/pogo_gym.on` (`1` = on, anything else off). The gym runner runs on the phone under its own supervisor, `~/pogo/run_gym.sh` (Gym Battle's file, see `tools/GYM.md`). The app's switch or `catcher_ctl.sh gym-on` writes the flag and starts the supervisor when it is not alive (no `run_gym.sh` on the phone: nothing is started). `gym-off` writes the flag and NOTHING else: the supervisor watches the flag and stops its runner by itself, and nothing here ever kills a gym process. `catcher_ctl.sh reconcile` (the boot hook) starts the supervisor again when the flag was left on. The catcher is blind to all of it: `running()` / `stop_proc` / `run_catch.sh` count neither the flag nor the gym processes. The runner writes ONE status line (`HH:MM:SS ...`, `STOPPED: ...` when it gave up) to `/data/local/tmp/pogo_gym_status.txt`, which the app shows under the switch. Switch on and that file older than 60 s, or missing: the app says the gym runner is not answering. Switch off: an old line is not shown |
| Phone | Rocket Battle switch (app 1.11, 2026-12-04) | `/data/local/tmp/pogo_rocket.on` (`1` = on). The Rocket runner (`tools/rocket_run.py`: jump to Team GO Rocket, win the fastest way, catch the shadow Pokemon, repeat -- every action an in-game call, never a screen tap) runs on the phone under its own supervisor, `~/pogo/run_rocket.sh` (see `tools/ROCKET.md`). `catcher_ctl.sh rocket-on` writes the flag only when it was off (the file's time is the run's identity) and starts the supervisor; `rocket-off` writes the flag and NOTHING else: the runner finishes its battle and leaves by itself. Options, flag-only files the runner reads between battles: `pogo_rocket_target.on` (`all` / `leaders` / `grunts`), `pogo_rocket_stop.on` (stop after N wins or N leaders, `0` = no count), `pogo_rocket_range.on` (metres it may jump, `0` = no jumps), `pogo_rocket_buddy.on` (`1` = the buddy fights last), `pogo_rocket_quick.on` (`1` = the minigame ends when Excellent). ONE status line in `/data/local/tmp/pogo_rocket_status.txt` (`STOPPED: ...` = it stopped itself, `DONE: ...` = the count is reached). Gym Battle outranks it: while the gym flag is on no Rocket runner is started, and one at work leaves after its battle; Catch Rewards needs both off. `catcher_ctl.sh reconcile` (the boot hook) starts the supervisor again when the flag was left on |
| Phone | Status notification and alerts (app 1.4, 2026-11-18) | `StatusService`, a foreground service of the Auto-Catcher app (type `specialUse`). ONE ongoing notification: the catcher's line as its title (`927 caught - 13.2/min - Star Piece OFF`), the `why=` problem under it, and three buttons that run the same `catcher_ctl.sh` verbs as the app's tiles -- a label says what a tap does (`Catch off`, `Spin off`, `Gym on`) and the tap is verified against the flag file like a tile's. The app's screen starts the service while a switch is on; it stops itself 30 minutes after Catch, Spin, Perfect Throw, Tap to Move and Gym are all off (app 1.5; it was 2 minutes, and `Catch on` was gone from the shade before he wanted it back). Alerts go to a second channel (heads-up, with sound; the app's Alerts switch turns them off), one per change and never again while the state holds (`Alerts.java`): `why=` turning into a reason that stops the catching (storage full, no balls, every throw fleeing, the game not answering, a game version the catcher cannot hook, the safety pause, the daily spin limit -- never "no Pokemon in range", a paused map or refused spins), `sp=` going 1 -> 0, and the gym status line starting with `STOPPED`. Android 13+ shows none of it until notifications are allowed for the app: the screen asks once, on its first open, and the Alerts tile says so until then. To check it without the screen: `su -c 'am start-foreground-service -n com.benny.autocatcher/.StatusService'`, then `dumpsys activity services com.benny.autocatcher` (`isForeground=true ... actions=3`) and the app's log line `status: in the shade: ...`, which carries the words and says HIDDEN while notifications are not allowed |
| Phone | One control for Catch + Spin (app 1.6, 2026-11-18) | A full-width button under the status card: `Start Catch + Spin` while both switches are off, `Stop Catch + Spin` while either is on (Benny flips the two together). It sends the tiles' own verbs through `catcher_ctl.sh`, one after the other (`catch-on` then `spin-on`, or `catch-off` then `spin-off`): the second goes out only when the first flag file has answered. It is off until both flags have answered, so one tap is one pair of verbs (`Logic.both`). The Transfer on Catch card is hidden while `/data/local/tmp/pogo_toc.json` does not exist and comes back by itself when it does. `build.ps1`: `AUTOCATCHER_KEYSTORE` names the keystore to sign with (a build in a git worktree must not make a new key), and d8 gets the classes as one archive (the file list no longer fits a cmd.exe command line under a long folder). |
| Phone | One card per feature (app 1.12, 2026-12-04) | The app's screen is grouped (Benny: "the settings are messy, toggles not next to their options ... make it beautiful and effective"). Every switch sits on top of its own card with its own options right under it: **Catch + Spin** (the one-tap button, Auto-Catch, Auto-Spin, High stardust only, Berries, Transfer on Catch once it is set up, Perfect Throw, Tap to Move), **Gym Battle** (its mode), **Rocket Battle** (its five options), the two actions, then Alerts on its own. Until 1.11 the page was a list in build order, with Auto-Catch's options two screens below its switch. A layout change only: the same verbs, flag files and tap handlers, `Logic` untouched. Only tiles, bars and buttons take a tap; a card itself never does, so a finger between two options switches nothing. |
| Phone | The stealth theme (app 1.13, 2026-12-04) | Benny on seeing 1.12: "i hate the theme, make it look like a stealth color coded thing cmon, FANG style". Black on black with hairlines, no yellow, and ONE COLOUR PER SYSTEM: the catcher green, Gym Battle blue, Rocket Battle purple, the app's own Alerts silver. A colour only ever means "this is on / this is chosen" in its system's colour, or a state (amber = wait or look here, red = wrong): a switch that is on wears it (tile, toggle, status), and so does the chosen segment of every option of that system, so a card says whose it is even while its switch is off. The palette and its three helpers (`tint`, `edge`, `ink`) sit at the top of `Screen`; a new system gets its colour with `system(tile, COLOUR)` and `bar.accent`. Colours only: nothing moved, the same verbs, files and tap handlers, `Logic` untouched. |
| **Cloud session** (Linux VM, the phone via the bridge) — the default place for AutoCatcher work | Everything the desktop does: deploys, toggles, reward catcher, probes, analysis | same files; `ADB_TARGET` is exported by the session hook |
| **Desktop** (Windows, adb over Tailscale) — fallback | Same as the cloud | `reward_catcher.py`, `tools/*.py` (attach through `pogo_il2cpp.get_session`) |

The desktop `pogo_il2cpp.py` is AutoCatcher's own copy. The phone runs its own, older `pogo_il2cpp.py`. Git keeps it
as `ondevice_toggle/phone_pogo_il2cpp.py`. `catch_phone.py` points `get_session` at the local gadget
(`127.0.0.1:27047`, `dev.attach("Gadget")`).

`ondevice_toggle/` holds the phone-side setup:
- the phone's own library, `phone_pogo_il2cpp.py`;
- the Auto-Catcher app (`apk/`; `apk/build.ps1` builds it, run it in PowerShell 7). `adb shell am instrument -w 'com.benny.autocatcher/.MainActivity$RenderProbe'`
  draws its screen off screen into two PNG files in the app's own files folder, without opening the app (add `-e demo 1`
  to `4` for a made-up state, `-e help 1` for the fold-out);
- the Termux:Boot starter `20-pogo-catcher.sh`;
- the gadget's listen config `config.listen.so` (the same bytes as the phone's live `/data/local/tmp/re.zyg.fri/libgadget.config.so`);
- the phone guide `AUTO_CATCHER_PHONE.html`;
- the Termux build and repair scripts.

The June config-swap toggles and installers are retired and not in git. They force-stopped PoGo, switched the gadget out of
listen mode, wiped `~/pogo` or wrote Magisk root grants. Their phone copies are in `/data/local/tmp/retired_2026-09-29/`.

## For cloud sessions

Cloud sessions reach the phone through the **bridge** that `.claude/hooks/cloud_session_start.sh` sets up. It runs
Tailscale in userspace mode and forwards the phone's adb port onto the VM's loopback: the phone's own address
`100.98.158.56:5555` when it can bind it, otherwise `127.0.0.1:5555`. It exports `ADB_TARGET` (and
`TZ=America/New_York`). Every tool here reads `ADB_TARGET`, so deploys, toggles, the reward catcher, probes and
recorders all work from the cloud, with the same rules as on the PC:

- **Crash rules** (below) and the **phone-access rules** apply unchanged. Nobody pauses anything for anyone; the busy
  marker is advisory.
- **Data:**
  - The catcher's logs, map data and recordings are not in git. They live on the phone in
    `/data/local/tmp/pogo_data/catcher.tar.gz`. Get them with `python tools/pogo_data.py pull --group catcher`.
  - After a run that changes them, save them back with `python tools/pogo_data.py push --group catcher`.
  - `system/analysis/game_limits.json` (the game's Google Maps key) is never shipped.
- **Before trusting any number,** re-read the game's own records from the phone (bag counts, the catcher's status line).
- If the bridge is down (`adb -s "$ADB_TARGET" get-state` is not `device`), do code and analysis only. Never guess at the phone's state.

## Deploying to the phone

```bash
./deploy.sh system/scripts/game_write/catch_loop_fast.py catcher_ctl.sh      # md5-verified push, owner kept as Termux
./deploy.sh --restart system/scripts/game_write/catch_loop_fast.py           # ... then restart the catcher (~1 s)
```

`deploy.sh` runs on Linux (the cloud VM) and on Git Bash (it uses `cygpath` only when it exists). It needs `adb`,
`md5sum` and root on the phone, and it honours `ADB_TARGET`. It also deletes the phone's stale
`__pycache__/*.pyc` for every `.py` it deploys.

`deploy.sh` puts `ondevice_toggle/phone_pogo_il2cpp.py` at `~/pogo/pogo_il2cpp.py`. It refuses the desktop
`pogo_il2cpp.py`, which has never run on the phone.

Verify on the phone:
- the `attached ...` line in `~/pogo/system/analysis/pokemod/catch_loop.log`;
- `catcher_ctl.sh status` (read only; it prints `proc=up catch=1 spin=1 perfect=0 tap=0 apples=1 gym=0 gymmode=order berries=pinap dust=0 rocket=0 rtarget=all rstop=0 rrange=2500 rbuddy=1 rquick=1`).

## Crash rules (each one is a PoGo crash we had)

1. Every managed call into the game runs on **UnityMain**, inside the `CameraFollowingGround.LateUpdate` pump. A C
   (CModule) gate enters JS every 6th frame. RPC exports may only set flags or read caches.
2. Every `NativeFunction` uses `{exceptions: 'propagate'}`. Frida's default steals ART's own faults, and the next GC then crashes.
3. The object lookup (Unity liveness walk) runs **in C with the world stopped**. There must be no JS inside the stopped world:
   Frida has one JS lock for every script in the gadget.
4. No game pointer outlives the tick that read it. Track things by id, and re-validate klass and fields before acting.
5. CModule static variables are read-only in this gadget. Keep state in JS-allocated buffers.
6. Never restart or force-stop PoGo from a tool. Never attach to a cold-starting PoGo.
7. **The live service graph:** the game can rebuild its services in-process, and the old copies answer with frozen
   data. Pick the copy whose `InventoryCache.latestTimestamp` is newest (`pickLive` in the catcher, `live_graph` in
   `pogo_il2cpp.py`).

## Phone access between sessions

- **The busy marker (advisory).** `/data/local/tmp/pogo_desktop_busy` holds `"<name> <epoch-seconds>"`. Every desktop Frida attacher writes it
  before attaching and holds it while attached (`pogo_il2cpp.get_session` does this). A foreign live marker is only
  logged: nobody waits on it or refuses ("no one should be pausing anything for anyone"). The on-phone catcher is exempt.
- **The pause handshake.** `/data/local/tmp/pogo_pause` holds an epoch deadline. The on-phone catcher detaches until it
  passes. Only the reward catcher uses it; culls run alongside the catcher.
- **Contract with the cull.** Keep the `^HH:MM:SS CATCH ` log line format, the log path
  `~/pogo/system/analysis/pokemod/catch_loop.log`, and `caught=` in `/data/local/tmp/pogo_state.txt`. Tell the Pokemon
  Inventory session before changing any of them.

## The legendary skip list (`CFG["legendary"]` in `catch_loop_fast.py`)

The catcher skips every species in this hand list (`walk()` runs `finish(enc, 'legendary')` before `priority` and before any
catch); a species that is not listed is auto-thrown at, up to 12 balls. The list mirrors the client game master's
`pokemonClass` LEGENDARY / MYTHIC / ULTRA_BEAST (111 dex today).

- **2026-09-30 (Benny: "fix it"):** added the six Paradox legendaries the list had missed: 1009 Walking Wake, 1010 Iron Leaves,
  1020 Gouging Fire, 1021 Raging Bolt, 1022 Iron Boulder, 1023 Iron Crown. **Code only: it ships at the next deploy, which needs
  Benny's go.** Nothing was deployed or run.
- **144 / 145 / 146 stay out on purpose.** The Galarian birds are in `CFG["priority"]` (opened first, best ball), and the skip runs
  before it, so listing them would skip them.
- **Drift guard:** `pogo_extract/audit_gamemaster.py` (check 1b, one of the 11 audits in the cull gate) parses the list from the
  catcher's source text with `ast` (the catcher is never run) and BLOCKS when the game master classes a LEGENDARY / MYTHIC /
  ULTRA_BEAST dex that is missing, except 144 / 145 / 146. It only WARNs about a listed dex the game master does not class so.
  When a game master refresh brings a new legendary, add its dex to the list; the audit passes from the source text alone, no deploy needed.

## Offline tests (run after changing the logic)

```bash
python tools/catcher_apple_sim.py    # apple tapping decisions (9 scenarios)
python tools/reward_sim.py           # reward catcher state machine (4 scenarios)
python tools/apple_sim.py            # desktop apple collector
```

They need `node`. Desktop Python needs `frida` (17.x) and `s2sphere`.

## Hard limits (the user's standing rules)

- Never release or transfer a Pokémon. The user releases in game.
- Never use Golden Razz (706) or Silver Pinap (708) when catching.
- Never change phone system settings without asking.
- No game automation without the user's explicit go, after the 2026-09-26 lockout.
