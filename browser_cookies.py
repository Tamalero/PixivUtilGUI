"""
Read the Pixiv and FANBOX session cookies straight out of a web browser.

So the user never has to dig PHPSESSID out of the developer tools and paste it
into config.ini, where it would sit in plain text. The GUI calls
``find_session_cookies()`` when a job starts and hands the values to PixivUtil2
through a short-lived private copy of config.ini (see gui.py).

* Firefox family (Firefox, Zen, LibreWolf, Floorp, Waterfox): cookies.sqlite is
  plain SQLite. Read with the standard library only.
* Chromium family (Chromium, Chrome, Brave, Vivaldi, Edge, Opera): the values
  are AES-128-CBC encrypted, the same scheme as Chromium's os_crypt on Linux
  (components/os_crypt/sync/os_crypt_linux.cc). "v10" values use a fixed
  password; "v11" values use the "<Name> Safe Storage" password the browser
  keeps in KWallet (KDE) or the Secret Service (GNOME and others). Needs the
  `cryptography` package; `secretstorage` only for the Secret Service.

Never print or log a cookie value: a Pixiv PHPSESSID starts with the account's
numeric user id.
"""

from __future__ import annotations

import hashlib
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

# key, label, family, keyring name (Chromium family: "<name> Safe Storage" in
# KWallet / the Secret Service, as observed on Linux), profile roots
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
    ("chromium", "Chromium", CHROMIUM, "Chromium", (
        "~/.config/chromium", "~/.var/app/org.chromium.Chromium/config/chromium")),
    ("chrome", "Google Chrome", CHROMIUM, "Chrome", (
        "~/.config/google-chrome", "~/.var/app/com.google.Chrome/config/google-chrome")),
    ("brave", "Brave", CHROMIUM, "Brave", (
        "~/.config/BraveSoftware/Brave-Browser",
        "~/.var/app/com.brave.Browser/config/BraveSoftware/Brave-Browser")),
    ("vivaldi", "Vivaldi", CHROMIUM, "Chrome", ("~/.config/vivaldi",)),
    ("edge", "Microsoft Edge", CHROMIUM, "Chromium", ("~/.config/microsoft-edge",)),
    ("opera", "Opera", CHROMIUM, "Chromium", ("~/.config/opera",)),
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
        # Opera keeps a single profile in the root folder itself.
        candidates = [base, *sorted(base.iterdir())] if entry[2] == CHROMIUM else sorted(base.iterdir())
        for child in candidates:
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


# ── Chromium family ──────────────────────────────────────────────────────────

CHROME_EPOCH_OFFSET = 11644473600        # seconds from 1601-01-01 to 1970-01-01


def _derive_key(password: bytes) -> bytes:
    return hashlib.pbkdf2_hmac("sha1", password, b"saltysalt", 1, 16)


def _kwallet_password(name: str) -> bytes | None:
    """The "<name> Safe Storage" password from KWallet, or None."""
    if not shutil.which("kwallet-query"):
        return None
    version = os.environ.get("KDE_SESSION_VERSION", "")
    service = {"6": "kwalletd6", "5": "kwalletd5"}.get(version, "kwalletd")
    wallet = "kdewallet"
    try:
        out = subprocess.run(
            ["dbus-send", "--session", "--print-reply=literal", f"--dest=org.kde.{service}",
             f"/modules/{service}", "org.kde.KWallet.networkWallet"],
            capture_output=True, text=True, timeout=10)
        if out.returncode == 0 and out.stdout.strip():
            wallet = out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        out = subprocess.run(
            ["kwallet-query", "--read-password", f"{name} Safe Storage",
             "--folder", f"{name} Keys", wallet],
            capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0 or out.stdout.lower().startswith(b"failed to read"):
        return None
    return out.stdout.rstrip(b"\n")


def _secret_service_password(name: str) -> bytes | None:
    """The "<name> Safe Storage" password from the Secret Service, or None."""
    try:
        import secretstorage
    except ImportError:
        return None
    try:
        con = secretstorage.dbus_init()
        try:
            collection = secretstorage.get_default_collection(con)
            if collection.is_locked():
                collection.unlock()
            for item in collection.get_all_items():
                if item.get_label() == f"{name} Safe Storage":
                    return item.get_secret()
        finally:
            con.close()
    except Exception:
        return None
    return None


def _keyring_password(name: str) -> bytes | None:
    """
    Where Chromium keeps its v11 password depends on the desktop: KWallet on
    KDE, the Secret Service elsewhere. Try the likely one first, then the other.
    """
    desktop = (os.environ.get("XDG_CURRENT_DESKTOP", "") + ":"
               + os.environ.get("DESKTOP_SESSION", "")).lower()
    order = ((_kwallet_password, _secret_service_password) if "kde" in desktop
             else (_secret_service_password, _kwallet_password))
    for lookup in order:
        password = lookup(name)
        if password is not None:
            return password
    return None


class _ChromiumDecryptor:
    def __init__(self, keyring_name: str):
        try:
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        except ImportError as ex:
            raise RuntimeError("reading Chromium-based browsers needs the cryptography "
                               "package (sudo pacman -S python-cryptography)") from ex
        self._cipher = lambda key: Cipher(algorithms.AES(key), modes.CBC(b" " * 16))
        self._keyring_name = keyring_name
        self._v10 = _derive_key(b"peanuts")
        self._empty = _derive_key(b"")
        self._v11 = None
        self._v11_looked_up = False

    def _v11_key(self):
        if not self._v11_looked_up:        # one keyring lookup per read, at most
            self._v11_looked_up = True
            password = _keyring_password(self._keyring_name)
            self._v11 = _derive_key(password) if password is not None else None
        return self._v11

    def decrypt(self, blob: bytes, host: str, meta_version: int) -> str | None:
        version, data = blob[:3], blob[3:]
        if version == b"v10":
            keys = (self._v10, self._empty)
        elif version == b"v11":
            keys = tuple(k for k in (self._v11_key(), self._empty) if k is not None)
        else:
            return None
        if not data or len(data) % 16:
            return None
        for key in keys:
            decryptor = self._cipher(key).decryptor()
            plain = decryptor.update(data) + decryptor.finalize()
            pad = plain[-1]
            if not 1 <= pad <= 16 or plain[-pad:] != bytes([pad]) * pad:
                continue
            plain = plain[:-pad]
            # Database version 24+ prefixes each value with SHA-256(host).
            if meta_version >= 24:
                if plain[:32] != hashlib.sha256(host.encode()).digest():
                    continue
                plain = plain[32:]
            try:
                return plain.decode("utf-8")
            except UnicodeDecodeError:
                continue
        return None


def _chromium_profile(keyring_name: str, profile: Path) -> dict:
    """what -> (value, expiry, last_accessed) for one Chromium-family profile."""
    db = profile / "Network" / "Cookies"
    if not db.is_file():
        db = profile / "Cookies"
    out = {}
    decryptor = None
    with _private_tempdir() as tmp:
        for suffix in ("", "-journal", "-wal"):
            src = Path(str(db) + suffix)
            if src.exists():
                shutil.copyfile(src, Path(tmp) / f"Cookies{suffix}")
        con = sqlite3.connect(str(Path(tmp) / "Cookies"))
        try:
            row = con.execute("SELECT value FROM meta WHERE key = 'version'").fetchone()
            meta_version = int(row[0]) if row else 0
            now = time.time()
            for what, (name, domain) in WANTED.items():
                rows = con.execute(
                    "SELECT host_key, value, encrypted_value, expires_utc, last_access_utc "
                    "FROM cookies WHERE name = ? AND (host_key = ? OR host_key LIKE ?)",
                    (name, domain, f"%.{domain}")).fetchall()
                for host, value, blob, expires_utc, accessed in rows:
                    if not value and blob:
                        if decryptor is None:
                            decryptor = _ChromiumDecryptor(keyring_name)
                        value = decryptor.decrypt(bytes(blob), host, meta_version)
                    if not value:
                        continue
                    expiry = expires_utc // 1_000_000 - CHROME_EPOCH_OFFSET if expires_utc else 0
                    if expiry and expiry < now:
                        continue
                    if what not in out or (accessed or 0) > out[what][2]:
                        out[what] = (value, expiry, accessed or 0)
        finally:
            con.close()
    if decryptor is not None and not out:
        raise RuntimeError("found a login but could not decrypt it (keyring password unavailable?)")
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
