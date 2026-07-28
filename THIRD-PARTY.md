# Third-party components

This project's own code (the panel, the launcher, the installers) is MIT-licensed —
see [LICENSE](LICENSE).

It does **not** bundle or redistribute any third-party server software. The installer
scripts download the components below **at install time, onto your own machine**, each
directly from its author's official location. Each is the property of its authors and is
covered by its own license — consult the linked project for terms before you redistribute
anything.

| Component | What it is | Used by | Source |
|---|---|---|---|
| **Botrix** | HL2DM server-plugin bots with per-bot AI levels and auto-waypointing (x86-64). The default bot engine here. | `scripts/install-botrix.sh` | <https://github.com/borzh/botrix> |
| **Hurricane Bot (hrcbot)** | 2013 HL2DM server-plugin bots that generate their own navigation at runtime — the any-map fallback (32-bit). | `scripts/install-hrcbot.sh` | <https://hurrikhan.eu/hrcbot/> |
| **A 64-bit `libsteam_api.so`** | A vintage-matched Steamworks library already present on the machine (from a Proton/game install); copied, not downloaded. Needed only by the 64-bit engine. | `scripts/install-64bit.sh` | Valve / Steamworks |

Half-Life 2: Deathmatch, the Source engine, `srcds`, and Steam are trademarks of Valve
Corporation. This project is an unofficial community tool and is not affiliated with or
endorsed by Valve.
