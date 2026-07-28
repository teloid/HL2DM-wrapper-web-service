"""MOTD and periodic in-game chat, in English and Russian.

Two separate things:

**MOTD** — the panel that pops up when a player joins. The engine reads ``cfg/motd.txt``
(HTML, shown in the VGUI panel) and ``cfg/motd_text.txt`` (plain text, used by clients with
``cl_disablehtmlmotd 1``). Both are generated, so the web UI is the only place to edit them.

**Periodic chat** — a line of text posted to everyone every so often via ``say``. Only ever
posted when a human is actually connected: talking to an empty server is pointless, and it
would also drag srcds out of hibernation every few minutes for nobody.

On Cyrillic: the engine passes chat text through as bytes, and the client renders it with a
font that covers Cyrillic, so UTF-8 Russian works in ``say``. The one hard rule is that a
``say`` argument must not contain a double quote or a newline, or the console command gets
cut short — ``_sanitise`` enforces that.
"""

from __future__ import annotations

import random
import threading
import time

from . import config
from .rcon import RconError

# Deliberately not about the server owner: small encouragements and bits of perspective,
# each in English and Russian. Kept short because chat truncates around 120 bytes and
# Cyrillic costs two bytes a letter.
DEFAULT_MESSAGES: list[dict] = [
    {"en": "This game is older than some of the people playing it. Good taste is timeless.",
     "ru": "Эта игра старше некоторых игроков. Хороший вкус не стареет."},
    {"en": "Losing a round costs nothing. Log off proud of something.",
     "ru": "Проигранный раунд ничего не стоит. Уходи с чувством, что чем-то доволен."},
    {"en": "The crowbar is always an option.",
     "ru": "Лом — всегда вариант."},
    {"en": "Drink some water. Yes, you specifically.",
     "ru": "Выпей воды. Да, именно ты."},
    {"en": "Somebody built this map by hand for free. Nice, isn't it.",
     "ru": "Кто-то сделал эту карту вручную и бесплатно. Красиво, правда?"},
    {"en": "Whoever you are annoyed at today has also had a long week.",
     "ru": "Тот, на кого ты сегодня злишься, тоже пережил долгую неделю."},
    {"en": "Gravity gun. Prop. Face. You know what to do.",
     "ru": "Гравипушка. Ящик. Лицо. Ты знаешь, что делать."},
    {"en": "Stretch your hands. You will want them later.",
     "ru": "Размял руки? Они тебе ещё понадобятся."},
    {"en": "Being new at something is not embarrassing, it is the only way in.",
     "ru": "Быть новичком не стыдно — иначе никак и не начать."},
    {"en": "Twenty years on and this still feels good to play.",
     "ru": "Двадцать лет прошло, а играть всё ещё приятно."},
    {"en": "If the day was rough, at least the headcrabs are worse off.",
     "ru": "Если день был тяжёлым — хедкрабам всё равно хуже."},
    {"en": "Play like nobody is watching. Nobody is. Enjoy it.",
     "ru": "Играй так, будто никто не смотрит. Никто и не смотрит. Наслаждайся."},
    {"en": "Kindness in chat costs zero frags.",
     "ru": "Быть добрым в чате не стоит ни одного фрага."},
    {"en": "Rocket jumping is not in this game. That never stopped anyone.",
     "ru": "Ракетных прыжков тут нет. Это никого не останавливало."},
    {"en": "Whatever you were worrying about, it can wait ten more minutes.",
     "ru": "О чём бы ты ни переживал — это подождёт ещё десять минут."},
]


def _sanitise(text: str, limit: int = 180) -> str:
    """Make a string safe as a single console command argument."""
    out = str(text).replace('"', "'").replace("\n", " ").replace("\r", " ").replace(";", ",")
    out = " ".join(out.split())
    # Chat truncates on the client anyway; cut on a byte budget because Cyrillic is 2 bytes
    # per character in UTF-8 and a mid-character cut would render as a broken glyph.
    encoded = out.encode("utf-8")[:limit]
    return encoded.decode("utf-8", "ignore").strip()


class MessagePoster:
    """Posts a rotating line to chat, at most once per interval, only with humans present."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last_post = 0.0
        self._index = 0
        self._last_text = ""

    def messages(self, cfg: dict | None = None) -> list[dict]:
        cfg = cfg or config.load()
        custom = cfg.get("messages") or []
        out: list[dict] = []
        for item in custom:
            if isinstance(item, dict) and (item.get("en") or item.get("ru")):
                out.append({"en": str(item.get("en", "")), "ru": str(item.get("ru", ""))})
            elif isinstance(item, str) and item.strip():
                # A plain string is treated as the same text in both languages.
                out.append({"en": item.strip(), "ru": item.strip()})
        return out or list(DEFAULT_MESSAGES)

    def next_message(self, cfg: dict | None = None) -> dict:
        cfg = cfg or config.load()
        pool = self.messages(cfg)
        with self._lock:
            if str(cfg.get("message_order", "sequential")) == "random":
                choice = random.choice(pool)
            else:
                choice = pool[self._index % len(pool)]
                self._index += 1
            return choice

    def due(self, humans: int, cfg: dict | None = None) -> bool:
        cfg = cfg or config.load()
        if not cfg.get("messages_enabled"):
            return False
        if humans <= 0:
            return False
        interval = max(1, int(cfg.get("message_interval_min", 10))) * 60
        with self._lock:
            return time.time() - self._last_post >= interval

    def post(self, rcon_pool, humans: int, cfg: dict | None = None) -> dict | None:
        """Post one message (both languages) if due. Returns what was said."""
        cfg = cfg or config.load()
        if not self.due(humans, cfg):
            return None
        entry = self.next_message(cfg)
        langs = [lang for lang in ("en", "ru") if entry.get(lang)]
        if str(cfg.get("message_languages", "both")) != "both":
            wanted = str(cfg.get("message_languages", "both"))
            langs = [lang for lang in langs if lang == wanted] or langs[:1]
        said = []
        try:
            for lang in langs:
                text = _sanitise(entry[lang])
                if not text:
                    continue
                rcon_pool.command(f'say "{text}"')
                said.append(text)
                # A tiny gap so the two languages do not arrive as one wall of text.
                time.sleep(0.4)
        except RconError as exc:
            return {"error": str(exc)}
        if not said:
            return None
        with self._lock:
            self._last_post = time.time()
            self._last_text = said[0]
        return {"said": said, "humans": humans}

    def post_now(self, rcon_pool, text: str | None = None) -> dict:
        """Operator-triggered post, ignoring the interval and the human check."""
        if text:
            body = _sanitise(text)
            rcon_pool.command(f'say "{body}"')
            with self._lock:
                self._last_post = time.time()
            return {"said": [body]}
        entry = self.next_message()
        said = []
        for lang in ("en", "ru"):
            if entry.get(lang):
                body = _sanitise(entry[lang])
                rcon_pool.command(f'say "{body}"')
                said.append(body)
                time.sleep(0.4)
        with self._lock:
            self._last_post = time.time()
        return {"said": said}

    def status(self) -> dict:
        cfg = config.load()
        with self._lock:
            last = self._last_post
        interval = max(1, int(cfg.get("message_interval_min", 10))) * 60
        return {
            "enabled": bool(cfg.get("messages_enabled")),
            "interval_min": cfg.get("message_interval_min", 10),
            "languages": cfg.get("message_languages", "both"),
            "order": cfg.get("message_order", "sequential"),
            "count": len(self.messages(cfg)),
            "last_post": int(last) if last else 0,
            "last_text": self._last_text,
            "next_in_s": max(0, int(interval - (time.time() - last))) if last else 0,
        }


POSTER = MessagePoster()


# ----------------------------------------------------------------------------- MOTD

MOTD_CSS = """
  body { background:#0b0e13; color:#dfe7f0; font:14px/1.6 'Trebuchet MS', sans-serif;
         margin:0; padding:16px; }
  h1 { color:#f59e0b; font-size:20px; margin:0 0 2px; letter-spacing:.5px; }
  h2 { color:#8d9cae; font-size:12px; font-weight:normal; margin:0 0 14px;
       text-transform:uppercase; letter-spacing:.12em; }
  .quote { border-left:3px solid #f59e0b; padding:6px 0 6px 12px; margin:14px 0; }
  .quote .ru { color:#8d9cae; margin-top:3px; }
  ul { margin:8px 0 0 18px; padding:0; }
  li { margin:3px 0; }
  .dim { color:#64748b; }
  code { color:#f59e0b; }
"""


def render_motd(cfg: dict | None = None) -> tuple[str, str]:
    """Write cfg/motd.txt (HTML) and cfg/motd_text.txt (plain). Returns both paths."""
    cfg = cfg or config.load()
    entry = POSTER.next_message(cfg)
    hostname = str(cfg.get("hostname") or "HL2DM")
    body = str(cfg.get("motd") or "")

    html = f"""<html><head><meta charset="utf-8"><style>{MOTD_CSS}</style></head><body>
<h1>{_html(hostname)}</h1>
<h2>Half-Life 2: Deathmatch &middot; Steam Deck</h2>
{f"<p>{_html(body)}</p>" if body else ""}
<div class="quote">
  <div class="en">{_html(entry.get('en', ''))}</div>
  <div class="ru">{_html(entry.get('ru', ''))}</div>
</div>
<ul>
  <li>Custom maps download automatically &mdash; no need to hunt for files.</li>
  <li>Карты скачиваются автоматически.</li>
  <li class="dim">Deathmatch &middot; {_html(str(cfg.get('maxplayers', 16)))} slots &middot;
      bots fill the server when someone is playing</li>
</ul>
</body></html>"""

    text = "\n".join(
        [
            hostname,
            "Half-Life 2: Deathmatch on a Steam Deck",
            "",
            body,
            "",
            entry.get("en", ""),
            entry.get("ru", ""),
            "",
            "Custom maps download automatically. Карты скачиваются автоматически.",
        ]
    ).strip() + "\n"

    config._atomic_write(config.CFG_DIR / "motd.txt", html, mode=0o644)
    config._atomic_write(config.CFG_DIR / "motd_text.txt", text, mode=0o644)
    return str(config.CFG_DIR / "motd.txt"), str(config.CFG_DIR / "motd_text.txt")


def _html(text: str) -> str:
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )
