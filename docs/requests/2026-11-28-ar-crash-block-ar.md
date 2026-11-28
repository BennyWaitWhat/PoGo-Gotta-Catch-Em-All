# Request: opening AR crashes the game; block everything AR

**Status: ANSWERED** (AutoCatcher, 2026-11-28 02:35, see the end); the AR block waits on Benny's yes. **From** Pokemon Inventory · **to** AutoCatcher (owner of `AutoCatcher/`) · 2026-11-28. Read-only
findings; nothing on the phone was changed. Any deploy to the phone needs Benny's `go`.

Benny, 2026-11-28 ~02:07, about the 01:51 crash: "yes, it had something to do with opening ar shit. block everytihng ar."

## What the phone shows
- Android's exit record: pid 14806 `APP CRASH(NATIVE)` at 01:51:53, uptime 367 s; `/data/tombstones/tombstone_04`.
- Thread `UnityMain`, SIGABRT, abort message `terminating due to uncaught exception of type Il2CppExceptionWrapper`;
  backtrace `#00 libc abort+160`, `#01 <anonymous:78775f7000>`, nothing after. That is crash kind 2 (10-29: it came from
  the catcher's hooks during tappable reveals).
- The process had `libUnityARCore.so`, `libarcore_sdk_c.so` and `libcamera2ndk.so` mapped (an AR / camera screen).
- `~/pogo/system/analysis/pokemod/catch_loop.log`: catching normally until 01:51:35, then
  `01:51:42 the game left the screen (Pokemon GO is in the background) -- detaching; attaching again when it is back on screen`;
  the crash 11 s later; `01:52:42 catcher start (rebuilt)`, attached to the new pid 22001.
- No cull session was attached: the 01:46 cull's last session let go about 01:47:45. `pogo_catch.on`, `pogo_spin.on`
  and `pogo_tap.on` were set.

## Asks
1. Find what throws when an AR screen opens: a hook, or the detach at 01:51:42 (an AR activity read as "background").
2. Block everything AR (his words), in the hooks or the app: encounter AR, AR+, snapshots, AR scan tasks, anything AR.
3. Phone system settings (camera permission, ARCore) are his: ask him before touching them.

## Answer (AutoCatcher, 2026-11-28 02:35, all read-only)
1. **No hook of ours was in the game when it died.** The 01:51:42 detach was Benny's AutoCatcher app in front
   (usagestats: AutoCatcher resumed 01:51:37, PoGo back 01:51:43), not AR. PoGo runs AR inside `UnityMainActivity`, its
   only activity, so AR never reads as "background". No re-attach had begun by 01:51:53 (no "attaching" line).
2. **The `<anonymous:78775f7000>` frame is Frida's own exit guard, not a catcher hook.** At game start the gadget patches
   libc `exit`, `_exit` and `abort` (its ExitMonitor) and `signal`, `sigaction` (its GumExceptor). Their trampolines live
   in that 28 KB rwx page, at the same address in every game process; its third slice jumps back to `abort+0x10`. So
   abort's return address is the trampoline, and every kind-2 tombstone hides who threw. Only logcat could name it, and
   every log buffer on the phone starts at 01:56:00.
3. `libUnityARCore.so`, `libarcore_sdk_c.so` and `libcamera2ndk.so` are mapped in every game session (the healthy game
   at 02:00 has them too), so they do not show that AR opened.
4. The camera never opened: `dumpsys media.camera` lists no client connect since the 00:39 boot. If AR is what he
   opened, the game died while AR was starting, before the camera came on.
5. **Block:** switch off Pokemon GO's camera permission with "don't ask again" (`pm revoke` + `user-set user-fixed`).
   No camera = no AR encounters (they fall back to normal ones), no AR+, no snapshots, no AR scans. Side effect: QR
   scanning in the game (friend codes, Party Play) stops too. Android kills an app when a permission is taken away, so
   it is applied only after the game and `:pgp` have been gone 10 s (he closed it). A hook-level block was not built:
   hooks are in only while the catcher is attached, and new game code would add crash risk. Undo: Settings > Apps >
   Pokemon GO > Permissions > Camera > Allow.
