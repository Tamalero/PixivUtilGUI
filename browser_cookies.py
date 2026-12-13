"""
Read the Pixiv and FANBOX session cookies straight out of a web browser.

So the user never has to dig PHPSESSID out of the developer tools and paste it
into config.ini, where it would sit in plain text. The GUI calls
``find_session_cookies()`` when a job starts and hands the values to PixivUtil2
through a short-lived private copy of config.ini (see gui.py).

* Firefox family (Firefox, Zen, LibreWolf, Floorp, Waterfox): cookies.sqlite is
  plain SQLite. Read with the standard library only.
* Chromium family (Chromium, Chrome, Brave, Vivaldi, Edge, Opera): the values
  are encrypted with a key kept in KWallet / the Secret Service. Decrypting
  that is delegated to yt-dlp's cookie reader, which is optional: without
  yt-dlp those browsers report a clear error instead.

Never print or log a cookie value: a Pixiv PHPSESSID starts with the account's
numeric user id.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

# (name of the cookie, domain suffix it lives on) for each thing we look for.
WANTED = {
    "pixiv": ("PHPSESSID", "pixiv.net"),
    "fanbox": ("FANBOXSESSID", "fanbox.cc"),
}

FIREFOX, CHROMIUM = "firefox", "chromium"

# key, label, family, yt-dlp browser name (Chromium family only), profile roots
BROWSERS = (
    ("firefox", "Firefox", FIREFOX, "", (
        "~/.mozilla/firefox", "~/snap/firefox/common/.mozilla/firefox",
        "~/.var/app/org.mozilla.firefox/.mozilla/firefox")),
    ("zen", "Zen", FIREFOX, "", (
        "~/.zen", "~/.config/zen", "~/.var/app/app.zen_browser.zen/.zen")),
    ("librewolf", "LibreWolf", FIREFOX, "", (
        "~/.librewolf", "~/.var/app/io.gitlab.librewolf-community/.librewolf")),
    ("floorp", "Floorp", FIREFOX, "", ("~/.floorp", "~/.var/app/one.ablaze.floorp/.floorp")),
    ("waterfox", "Waterfox", FIREFOX, "", ("~/.waterfox",)),
    ("chromium", "Chromium", CHROMIUM, "chromium", (
        "~/.config/chromium", "~/.var/app/org.chromium.Chromium/config/chromium")),
    ("chrome", "Google Chrome", CHROMIUM, "chrome", (
        "~/.config/google-chrome", "~/.var/app/com.google.Chrome/config/google-chrome")),
    ("brave", "Brave", CHROMIUM, "brave", (
        "~/.config/BraveSoftware/Brave-Browser",
        "~/.var/app/com.brave.Browser/config/BraveSoftware/Brave-Browser")),
    ("vivaldi", "Vivaldi", CHROMIUM, "vivaldi", ("~/.config/vivaldi",)),
    ("edge", "Microsoft Edge", CHROMIUM, "edge", ("~/.config/microsoft-edge",)),
    ("opera", "Opera", CHROMIUM, "opera", ("~/.config/opera",)),
)
BY_KEY = {b[0]: b for b in BROWSERS}

# Substrings of a .desktop id, checked in order (zen before firefox, and so on).
DESKTOP_HINTS = (
    ("zen", "zen"), ("librewolf", "librewolf"), ("floorp", "floorp"),
    ("waterfox", "waterfox"), ("firefox", "firefox"), ("brave", "brave"),
    ("vivaldi", "vivaldi"), ("edge", "edge"), ("opera", "opera"),
    ("chrome", "chrome"), ("chromium", "chromium"),
)


@dataclass
class Found:
    """What one lookup found. `values` maps 'pixiv'/'fanbox' to the cookie."""
    browser: str
    values: dict = field(default_factory=dict)
    profiles: dict = field(default_factory=dict)   # what -> profile it came from
    expires: dict = field(default_factory=dict)    # what -> unix time (0 = session)
    error: str = ""

    def describe(self) -> str:
        """One line for the log. Names and dates only, never a value."""
        label = BY_KEY.get(self.browser, (self.browser, self.browser))[1]
        if self.error:
            return f"{label}: {self.error}"
        parts = []
        for what, title in (("pixiv", "Pixiv"), ("fanbox", "FANBOX")):
            if what in self.values:
                when = self.expires.get(what) or 0
                until = time.strftime("%Y-%m-%d", time.localtime(when)) if when else "end of session"
                parts.append(f"{title} login found (profile {self.profiles[what]}, valid until {until})")
            else:
                parts.append(f"no {title} login")
        return f"{label}: " + "; ".join(parts)


def profile_dirs(key: str) -> list[Path]:
    """Profile folders of a browser that hold a cookie database."""
    entry = BY_KEY.get(key)
    if entry is None:
        return []
    found = []
    for root in entry[4]:
        base = Path(root).expanduser()
        if not base.is_dir():
            continue
        for child in sorted(base.iterdir()):
            if not child.is_dir():
                continue
            if entry[2] == FIREFOX and (child / "cookies.sqlite").is_file():
                found.append(child)
            elif entry[2] == CHROMIUM and ((child / "Cookies").is_file()
                                           or (child / "Network" / "Cookies").is_file()):
                found.append(child)
    return found


def installed_browsers() -> list[str]:
    return [b[0] for b in BROWSERS if profile_dirs(b[0])]


def default_browser() -> str:
    """The desktop's default web browser as one of our keys, or ''."""
    for cmd in (["xdg-settings", "get", "default-web-browser"],
                ["xdg-mime", "query", "default", "x-scheme-handler/https"]):
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        desktop = out.strip().lower()
        if not desktop:
            continue
        for hint, key in DESKTOP_HINTS:
            if hint in desktop:
                return key
    return ""


def _private_tempdir() -> tempfile.TemporaryDirectory:
    """A 0700 temp dir, on the per-user runtime tmpfs when there is one."""
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    base = runtime if runtime and os.path.isdir(runtime) else None
    return tempfile.TemporaryDirectory(prefix="pixivutil-gui-", dir=base)


def _firefox_profile(profile: Path) -> dict:
    """what -> (value, expiry, last_accessed) for one Firefox-family profile."""
    out = {}
    # The browser keeps the database locked and recent writes live in the -wal
    # file, so read a private copy of both rather than the live file.
    with _private_tempdir() as tmp:
        for suffix in ("", "-wal"):
            src = profile / f"cookies.sqlite{suffix}"
            if src.exists():
                shutil.copyfile(src, Path(tmp) / f"cookies.sqlite{suffix}")
        con = sqlite3.connect(str(Path(tmp) / "cookies.sqlite"))
        try:
            for what, (name, domain) in WANTED.items():
                rows = con.execute(
                    "SELECT value, expiry, lastAccessed FROM moz_cookies "
                    "WHERE name = ? AND (host = ? OR host LIKE ?)",
                    (name, domain, f"%.{domain}")).fetchall()
                now = time.time()
                for value, expiry, accessed in rows:
                    expiry = expiry or 0
                    if expiry > 10 ** 11:          # newer Firefox stores milliseconds
                        expiry //= 1000
                    if not value or (expiry and expiry < now):
                        continue
                    if what not in out or accessed > out[what][2]:
                        out[what] = (value, expiry, accessed)
        finally:
            con.close()
    return out


class _QuietLogger:
    """yt-dlp wants a logger; keep its chatter (and any values) out of the log."""
    def debug(self, *a, **k): pass
    def info(self, *a, **k): pass
    def warning(self, *a, **k): pass
    def error(self, *a, **k): pass


def _chromium_profile(ytdlp_name: str, profile: Path) -> dict:
    try:
        from yt_dlp.cookies import extract_cookies_from_browser
    except ImportError as ex:
        raise RuntimeError(
            "reading Chromium-based browsers needs yt-dlp (sudo pacman -S yt-dlp)") from ex
    jar = extract_cookies_from_browser(ytdlp_name, str(profile), _QuietLogger())
    out = {}
    now = time.time()
    for cookie in jar:
        for what, (name, domain) in WANTED.items():
            host = (cookie.domain or "").lstrip(".")
            if cookie.name == name and (host == domain or host.endswith("." + domain)):
                if not cookie.value or (cookie.expires and cookie.expires < now):
                    continue
                # Chromium gives no last-access time here; prefer the later expiry.
                if what not in out or (cookie.expires or 0) > out[what][2]:
                    out[what] = (cookie.value, cookie.expires or 0, cookie.expires or 0)
    return out


def find_session_cookies(key: str) -> Found:
    """
    The Pixiv / FANBOX session cookies in every profile of one browser. When
    several profiles are logged in, the most recently used login wins.
    """
    result = Found(browser=key)
    entry = BY_KEY.get(key)
    if entry is None:
        result.error = f"unknown browser '{key}'"
        return result
    profiles = profile_dirs(key)
    if not profiles:
        result.error = "no profile found"
        return result

    best = {}
    errors = []
    for profile in profiles:
        try:
            got = (_firefox_profile(profile) if entry[2] == FIREFOX
                   else _chromium_profile(entry[3], profile))
        except Exception as ex:                       # one bad profile must not stop the rest
            errors.append(f"{profile.name}: {ex}")
            continue
        for what, (value, expiry, rank) in got.items():
            if what not in best or rank > best[what][2]:
                best[what] = (value, expiry, rank, profile.name)

    for what, (value, expiry, _rank, name) in best.items():
        result.values[what] = value
        result.expires[what] = expiry
        result.profiles[what] = name
    if not best and errors:
        result.error = "could not read cookies (" + "; ".join(errors)[:300] + ")"
    return result
