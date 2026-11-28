# Request: opening AR crashes the game; block everything AR

**Status: OPEN.** **From** Pokemon Inventory · **to** AutoCatcher (owner of `AutoCatcher/`) · 2026-11-28. Read-only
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
