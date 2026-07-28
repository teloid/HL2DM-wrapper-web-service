# HL2DM dedicated server + web control panel

A Half-Life 2: Deathmatch dedicated server that runs on a **Steam Deck in desktop mode**
(SteamOS), wrapped in a self-contained web control panel: live console, custom-map upload
with automatic FastDL, per-bot AI control, SourceTV, and a single desktop icon to turn the
whole thing on and off.

It is built for the Deck, but the server and panel run on any modern Linux with
`systemd --user` — only the **Deck** tab (brightness, screen blank, sleep inhibit) is
SteamOS-specific. The panel depends on **nothing but the stock `python3`** (3.11+): SteamOS
has no `pip`, its root filesystem is read-only, and OS updates wipe `/usr`, so everything
lives in `$HOME`.

```
~/hl2dm-server/        the game server (HL2DM dedicated server, ~900 MB)
~/hl2dm-panel/lib/     panel code
~/hl2dm-panel/bin/     hl2dm-run, hl2dm-ctl, srcds-run-64
~/hl2dm-panel/data/    config.json, launch.args      <- the only stateful directory
~/.config/systemd/user/hl2dm{,-panel,-inhibit}.service
~/Desktop/hl2dm-server.desktop
```

> **Trademarks.** Half-Life 2: Deathmatch, Source, `srcds`, and Steam are trademarks of
> Valve Corporation. This is an unofficial community tool, not affiliated with Valve.
> Third-party bot software is downloaded by the installers, never bundled — see
> [THIRD-PARTY.md](THIRD-PARTY.md).

---

## 0. Prerequisites

* A **Steam Deck** (or any x86-64 Linux host) with a desktop session and SSH access.
* The **HL2DM dedicated server** installed at `~/hl2dm-server` (SteamCMD app `232370`;
  it reports app id `320` to Steam). `~/hl2dm-server/srcds_run` must exist.
* `python3` 3.11+, `script` (util-linux), `systemctl`. All ship with SteamOS.
* A second machine to drive the Deck over SSH is convenient but optional — you can also
  clone this repo onto the Deck and run `scripts/install.sh` there directly.

---

## 1. Install / update

If you develop on another machine, from that machine:

```bash
./scripts/deploy.sh
```

That syncs the repo to the Deck (over SSH) and runs `scripts/install.sh` there. Set the
target with `HOST=deck@<ip>` if the default `deck@steamdeck` mDNS name does not resolve.
It is idempotent — run it after every change. For panel-only edits there is a fast path
that skips the installer and just restarts the service:

```bash
./scripts/deploy.sh --code-only
```

Or, directly on the Deck:

```bash
./scripts/install.sh
```

Then open the panel (`http://<deck-ip>:27100/`), set a login password when it asks, and
work through the dashboard checklist. `install.sh --uninstall` removes the units, shortcut,
and panel code while leaving the game and your maps alone.

---

## 2. Ports to forward

Taken from the sockets the running server actually holds, not from documentation:

| Port | Protocol | Forward? | What it is |
|---|---|---|---|
| **27015** | **UDP** | **Yes — required** | Game traffic *and* Steam A2S server queries. Without it nobody can connect or see the server. |
| **27080** | **TCP** | **Yes — required for custom maps** | FastDL. Clients missing a map download it over HTTP from here. Without it they fall back to a very slow in-game transfer, capped at `net_maxfilesize`. |
| **27020** | **UDP** | Optional | SourceTV. Only needed if you want people *outside* your LAN to spectate. |
| 27015 | TCP | **No — never** | RCON. See the warning below. |
| 27100 | TCP | **No** | The web panel. Reach it over LAN or a VPN (e.g. ZeroTier/Tailscale) instead. |
| 27005 | UDP | No | srcds opens this locally for its own outbound traffic. Nothing needs to reach it. |

> **Forward 27015 as UDP only.** Many router UIs default to "TCP and UDP" for a port
> range. RCON — full remote console control of the server — listens on **TCP** 27015. It
> is bound to the Deck's LAN address, so it is not internet-reachable, but forwarding TCP
> 27015 would expose it to password guessing from anywhere. UDP only.

Router entries, with the Deck at `192.168.1.50` (use your Deck's actual LAN IP):

```
UDP 27015 -> 192.168.1.50:27015     (game + queries)
TCP 27080 -> 192.168.1.50:27080     (FastDL)
UDP 27020 -> 192.168.1.50:27020     (SourceTV, optional)
```

Set your public hostname (a DDNS name or bare public IP) in **Settings → Identity →
Public hostname**; the panel uses it to build the connect strings players use:

```
connect your-server.example.com:27015
```

**Give the Deck a static DHCP reservation** for its LAN IP in the router, otherwise the
forwards will silently point at nothing after a lease change.

**No firewall work is needed on the Deck.** `firewalld` *is* running (which is easy to
trip over), but SteamOS ships its `public` zone already allowing `1024-65535/tcp` and
`1024-65535/udp`, so every port here is open. Verify with `firewall-cmd --list-all` if a
future SteamOS update changes it.

### Testing the forward from outside

The panel's diagnostics only see the inside of the network. To prove the forward works,
query the server from off-network (e.g. from a laptop on a phone hotspot):

```bash
python3 -c "import sys; sys.path.insert(0,'panel'); from hl2dm_panel.a2s import A2S; print(A2S('your-server.example.com',27015,timeout=4).info())"
```

An open UDP port returns the server info block; a closed one times out.

---

## 3. Going public

Two things to do, in this order.

**a. Get a Game Server Login Token (GSLT).** A public Source server needs one to appear in
the server browser.

* Go to <https://steamcommunity.com/dev/managegameservers>
* Create a token with **App ID 320** (that is HL2DM — the dedicated server's own app id,
  232370, is not the right value here)
* Paste it into the panel: **Settings → Public server → GSLT**

**b. Switch the server to public.** Settings → Visibility → Public. That sets `sv_lan 0`
and needs a **restart**, which the panel will tell you.

Without a token the server still runs and direct connects still work, but it will not be
listed in the server browser. Note that `sv_lan 0` also turns VAC on — that is normal and
wanted.

---

## 4. Custom maps — one folder, no duplication

**`~/hl2dm-server/hl2mp/maps/` is the only place maps live.** The FastDL HTTP server serves
that same directory directly, so each map exists once on disk and is both playable and
downloadable. `sv_downloadurl` points at `http://<public-host>:27080/hl2mp`, and a client
needing `maps/dm_foo.bsp` fetches `/hl2mp/maps/dm_foo.bsp` from it. Nothing to copy or keep
in sync.

Two useful facts, both tested on the real server:

* A `.bsp` dropped into `maps/` is **immediately playable** with `changelevel` — no restart.
  Only the engine's own `maps *` console listing is cached from boot, which does not matter
  because the panel lists maps by scanning the directory.
* Alongside each map the panel keeps a **`.bsp.bz2`** pack. That is what clients actually
  download, and stock maps are 13–32 MB, so it is a large speed difference. Packing happens
  automatically in the background after an upload.

### Uploading through the web panel

Maps tab → drag files onto the drop zone. Uploads are sliced into 8 MB chunks and are
resumable, so a large map survives a flaky WiFi moment. You can tick "add to mapcycle".

The mapcycle editor writes `hl2mp/cfg/mapcycle.txt`. Note the path: the engine reads the
mapcycle from **`cfg/`**, not from the game root.

---

## 5. Bots

The game's own bots (Valve's `hl2mp_bot_*` NextBots) segfault this build the moment they
start thinking, so this project uses **server-plugin bots** instead. Two engines are
supported; pick one in the panel's **Bots** tab:

| Engine | Bits | Waypoints | Best for |
|---|---|---|---|
| **Botrix** (default) | 64-bit | ships stock-map waypoints; **auto-analyzes** unknown maps on load | the primary choice — per-bot AI levels, chat, combat that reads well |
| **hrcbot** (Hurricane Bot) | 32-bit | **none needed** — derives navigation at runtime | any map nobody has waypointed; movement is more robotic |
| None | — | — | bots off |

**The bot engine is coupled to the engine mode.** Botrix is an x86-64 plugin, so choosing
it flips the server to the **64-bit engine** (see §6); hrcbot and None run on the stock
**32-bit** engine. 32-bit plugins can't load in 64-bit and vice versa, so the panel
parks/unparks each plugin's `.vdf` per mode — only the compatible one is ever active.
Switching engines needs a restart, which the panel performs.

### Installing an engine

Run the matching installer on the Deck (each downloads its plugin from the author — see
[THIRD-PARTY.md](THIRD-PARTY.md)), then select it in the Bots tab:

```bash
# Botrix (also sets up the 64-bit engine it needs)
./scripts/install-64bit.sh && ./scripts/install-botrix.sh

# hrcbot (runs on the stock 32-bit engine)
./scripts/install-hrcbot.sh
```

### Botrix controls (Bots tab)

* **Quota** — target *total* players (bots + humans). The plugin tops the server up to this
  number and backs bots out as humans join. `0` disables the quota and lets an empty server
  hibernate; any value above 0 keeps bots in at all times.
* **Intelligence range** — auto-spawned bots get a random level between a min and a max, so
  you get a "some dumb, some lethal" mix. Levels, weakest to strongest:
  `fool → stupied → normal → smart → pro` (yes, the plugin really spells it "stupied").
* **Team** — `unassigned`, `combines`, or `rebels`.
* **Auto-analyze waypoints** — on an unwaypointed map, Botrix generates a waypoint graph on
  load (seeded from spawn points). Set the max-waypoint budget, or 0 to turn it off.
* **Add bots** — add N bots now at a chosen level and team.

Botrix is persisted through the generated `server.cfg` (the plugin keeps quota/intelligence
as runtime state only) and re-applied live over RCON on every change.

### hrcbot controls (Bots tab)

* **Preferred count** — how many bots to keep.
* **Handicap** — roughly 0–10; higher goes easier on the humans.
* **Freeze if empty** — stop simulating bots when nobody is watching.

hrcbot writes its navigation data to `addons/hrcbot_server_plugin/<map>-<n>.hrcbot`. Back
those up — the author calls them "a critical part of the AI".

> **Empty-server behavior is normal.** With a quota of 0 the server hibernates at ~3% of
> one core when nobody is connected, so an idle server showing 0 bots is healthy, not
> broken. A quota above 0 keeps it awake with bots in.

---

## 6. The 64-bit engine (for Botrix)

Valve ships **no `srcds_linux64` launcher** in the HL2DM dedicated-server depot — only the
32-bit `srcds_linux` and the Windows `srcds_win64.exe`. But `bin/linux64/` *does* contain
all the engine `.so` files. This project supplies the two missing pieces so the server runs
64-bit **with no compiler, no Steam login, and no extra download**:

* **The launcher → a ctypes shim** (`panel/bin/srcds-run-64`). The 32-bit `srcds_linux` is
  just a stub that `dlopen`s tier0/vstdlib/dedicated and calls `DedicatedMain`, which
  `bin/linux64/dedicated_srv.so` exports. The stock SteamOS `python3` is 64-bit, so `ctypes`
  does exactly the same thing.
* **`libsteam_api.so` → a vintage-matched copy already on the machine.** The engine needs
  the un-suffixed `SteamInternal_GameServer_Init` + `SteamInternal_FindOrCreate*` (17
  symbols); modern runtimes only export the `_V2` forms. `install-64bit.sh` scans every
  `libsteam_api.so` on the machine (Proton and game bundles have suitable ones) and installs
  a 17/17 match. It also creates the un-suffixed `libtier0.so`/`libvstdlib.so` symlinks that
  Botrix's binary links against.

Verified on the hardware: an ELF64 process that reaches "Server is hibernating", gets a
gameserver Steam ID, answers A2S, and runs Botrix. The engine mode is a panel setting
(`engine_mode` 32/64) coupled to the bot engine, and `panel/bin/hl2dm-run` picks the right
launcher at boot from `data/engine.mode`.

---

## 7. Playing and spectating

Set your public hostname in Settings; the dashboard then shows copy-paste connect strings:

* **Play:** `connect <public-host>:27015`
* **Spectate via SourceTV:** `connect <public-host>:27020`

SourceTV is enabled with `tv_transmitall 1`, so a spectator can free-roam the whole map
rather than being locked to one player's view. `tv_delay` is 0, so it is live.

Two things worth knowing:

* `tv_enable` **only works from the command line**. Setting it after the map has loaded
  does nothing — the panel always puts it on the launch line.
* SourceTV takes an extra player slot — `maxplayers 16` becomes 17.

> On a machine with no native HL2DM client (e.g. macOS), the working path is **Steam Remote
> Play**: run the HL2DM client on the Deck itself and stream it with the Steam Link app.

---

## 8. The desktop shortcut

`~/Desktop/HL2DM Server` — **click it to toggle** the server: it starts the game server,
the panel, and the sleep blocker if they are down, or stops the game server if it is up.
Either way you get a desktop notification with the connect string.

**Right-click** it for everything else: open the control panel, start, stop, restart, live
console, show status.

From a terminal the same operations are:

```bash
~/hl2dm-panel/bin/hl2dm-ctl status
~/hl2dm-panel/bin/hl2dm-ctl toggle
~/hl2dm-panel/bin/hl2dm-ctl console      # live game console
~/hl2dm-panel/bin/hl2dm-ctl secrets      # show the RCON password
```

---

## 9. How it runs

Three systemd **user** services, all enabled at boot:

| Unit | Job |
|---|---|
| `hl2dm.service` | the game server |
| `hl2dm-panel.service` | web panel (27100) + FastDL (27080) in one Python process |
| `hl2dm-inhibit.service` | holds an idle inhibitor so the Deck does not suspend |

`loginctl enable-linger <user>` is turned on by the installer. Without it SteamOS kills the
user's processes when you log out of SSH, which silently takes the server down.

### The pty problem

`srcds_run` **hangs silently** if it has no controlling terminal: it prints ~39 lines,
finishes Steam init, and then never loads a map. Over plain SSH or a bare systemd unit it
looks completely broken. The unit therefore launches it under `script(1)`, which allocates
a pty while staying in the foreground, so systemd supervises the process directly
(`Restart=always`) and journald captures the game console. The panel's live console is a
`journalctl -f` stream; console *input* goes over RCON.

### server.cfg is generated

`hl2mp/cfg/server.cfg` and `cfg/mapcycle.txt` are written from `data/config.json` on every
start and every settings change. **Do not hand-edit them** — use the panel, and its "Extra
cvars" box for anything the UI does not model.

---

## 10. Panel reference

| Tab | What is there |
|---|---|
| Dashboard | Online state, current map, player list with scores, start/stop/restart, autostart toggle, connect strings, Deck temperature/load/memory/disk, FastDL counters, activity history, self-check list |
| Console | Live server console, RCON command box with history and a command reference |
| Maps | Inventory with bot-waypoint + download-pack status, upload, play now, delete, mapcycle editor |
| Bots | Engine picker (Botrix / hrcbot / None) and the per-engine controls from §5 |
| Settings | Identity, gameplay, network, SourceTV, FastDL, public/GSLT, panel password |
| Deck | Brightness, blank the screen, sleep inhibit (SteamOS only) |

### Security model

The panel binds all interfaces so LAN and VPN both work, but it is **not meant to be
port-forwarded** — only FastDL is. It still assumes it might be reached: scrypt-hashed
password, signed `HttpOnly` `SameSite=Strict` session cookie, per-IP login throttling, a
required custom header on every mutating request, and no directory listings.

There is **no TLS**. A real certificate needs port 80 or DNS control plus a renewal daemon,
and a self-signed one just teaches you to click through warnings. Over LAN or a VPN the
traffic is already on a trusted path.

The generated `server.cfg` also hardens the game server itself: RCON brute-force limits
with the Deck's own address whitelisted (so the panel cannot lock itself out), and A2S
query rate limits, which matter as soon as UDP 27015 faces the internet — Source servers
are a known reflection-amplification target.

---

## 11. Engine facts worth remembering

All checked against this exact build (`cvarlist` has 1828 convars; re-dump it over RCON
rather than trusting the wiki):

1. **srcds needs a pty** or it hangs silently after Steam init → run under `script(1)`.
2. **SteamOS kills user processes on logout** unless `enable-linger` is set.
3. **`tv_enable`, `mp_teamplay`, `-port`, `+maxplayers`, and `sv_lan` only take effect from
   the command line** — not from `server.cfg` after a map has loaded. The panel owns the
   launch arguments for this reason.
4. **RCON's TCP socket binds the LAN address, not `0.0.0.0`**, even though the UDP game
   socket listens on `0.0.0.0`. `127.0.0.1` gets connection-refused; A2S queries are the
   same. The panel detects the bound address rather than assuming loopback. (`-ip 0.0.0.0`
   would fix that but makes SourceTV advertise `0.0.0.0` as its address — don't.)
5. **`changelevel` re-executes `server.cfg`**, which resets `sv_cheats` to 0. Anything
   cheat-gated must be enabled *after* the map change.
6. **A `.bsp` in `maps/` is instantly playable** via `changelevel`; only the `maps *`
   listing is cached from boot. Uploads accept BSP versions 19–20.
7. **`net_maxfilesize` defaults to 16 MB** and most HL2DM maps are larger, so FastDL is not
   optional for custom maps. The panel raises it as a fallback.
8. Several cvars commonly recommended for Source servers **do not exist** in HL2DM and are
   deliberately absent: `sv_downloadfilter`, `sv_unlag`, `sv_hibernate_*`, `mp_logdetail`,
   `setmaster`, `sv_master_legacy_mode`. `sv_consistency` exists but the engine describes it
   as "Legacy variable with no effect".
9. This build has **VScript (Squirrel)** — `script`, `script_execute`, and friends — a
   scripting route that needs no SourceMod. Unused here.

---

## License

MIT — see [LICENSE](LICENSE). Third-party bot software is downloaded, not bundled; see
[THIRD-PARTY.md](THIRD-PARTY.md).
