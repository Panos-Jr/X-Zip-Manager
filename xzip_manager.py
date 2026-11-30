"""
X-Zip Manager — get an Xbox 360 ready for Bad Update, extract your own game backups
(ISO / ZIP / RAR / 7Z) and copy them to a USB drive laid out for Aurora.

Requires:  pip install customtkinter
Optional:  pip install send2trash   (deleted files go to the Recycle Bin)
Tools:     exiso.exe (extract-xiso) next to this app  — needed for .iso files
           7-Zip (7z.exe) or UnRAR.exe, installed or next to this app — needed for .rar / .7z

The ISO extraction core is ported from xzip.py (list pass, path-length checks, ANSI
checks, live progress, safe cancel) and extended: extraction goes to a short temporary
folder that is only renamed into place once it succeeded, so a cancelled or failed run
never leaves a half-extracted game behind and never deletes anything that existed before.
"""

from __future__ import annotations

import ctypes
import itertools
import json
import os
import queue
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import tkinter as tk
import tkinter.font as tkfont
from tkinter import ttk, filedialog, messagebox

import customtkinter as ctk

try:
    import game_parse
except Exception:
    game_parse = None

try:
    from send2trash import send2trash
except Exception:
    send2trash = None


APP_NAME = "X-Zip Manager"
APP_VERSION = "2.0"
IS_WIN = os.name == "nt"
CREATE_NO_WINDOW = 0x08000000 if IS_WIN else 0
OUT_ENC = "mbcs" if IS_WIN else "utf-8"


def base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


BASE_DIR = base_dir() / "assets" if (base_dir() / "assets").is_dir() else base_dir()


def resource(name) -> Path:
    for d in (getattr(sys, "_MEIPASS", None), BASE_DIR, BASE_DIR / "_internal"):
        if d and (Path(d) / name).exists():
            return Path(d) / name
    return BASE_DIR / name


SETTINGS_FILE = BASE_DIR / "xzip_manager.json"
LEGACY_SETUP_FILE = BASE_DIR / "setup.txt"
TITLEID_FILE = BASE_DIR / "titleids.json"


class Settings(dict):
    DEFAULTS = {
        "games_dir": str(BASE_DIR / "Games"),
        "exiso_path": "",
        "extractor_path": "",
        "skip_sysupdate": True,
        "auto_shorten": True,
        "watch_folder": True,
        "auto_extract": False,
        "chain_archives": True,
        "flatten_archives": True,
        "delete_iso_after": False,
        "delete_archive_after": False,
        "drive_games_folder": "Games",
        "eject_after": False,
        "last_drive": "",
        "setup_done": False,
        "extracted": {},
        "window": "",
    }

    def __init__(self):
        super().__init__(self.DEFAULTS)
        self._lock = threading.Lock()
        try:
            data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self.update({k: v for k, v in data.items() if k in self.DEFAULTS})
        except FileNotFoundError:
            pass
        except Exception as e:
            log_console("settings", e)
        if LEGACY_SETUP_FILE.exists():
            self["setup_done"] = True

    def save(self):
        with self._lock:
            try:
                tmp = SETTINGS_FILE.with_suffix(".tmp")
                tmp.write_text(json.dumps(dict(self), indent=2), encoding="utf-8")
                os.replace(tmp, SETTINGS_FILE)
            except Exception as e:
                log_console("settings save", e)

    @property
    def games_dir(self) -> Path:
        return Path(self["games_dir"] or BASE_DIR / "Games")


def log_console(where, exc):
    print(f"[{where}] {type(exc).__name__}: {exc}", file=sys.stderr)


def human(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{int(n)} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def fmt_dur(sec):
    if sec is None or sec < 0 or sec > 360000:
        return "—"
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def short(text, n=60):
    text = str(text)
    return text if len(text) <= n else text[: n - 1] + "…"


def key_of(path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def lp(path) -> str:
    """Path usable beyond MAX_PATH on Windows (\\\\?\\ prefix)."""
    p = os.path.abspath(str(path))
    if IS_WIN and not p.startswith("\\\\?\\"):
        return "\\\\?\\UNC\\" + p[2:] if p.startswith("\\\\") else "\\\\?\\" + p
    return p


def strip_lp(p: str) -> str:
    if p.startswith("\\\\?\\UNC\\"):
        return "\\\\" + p[8:]
    return p[4:] if p.startswith("\\\\?\\") else p


def is_empty_dir(path):
    try:
        return os.path.isdir(path) and not os.listdir(path)
    except OSError:
        return False


def unique_dir(path):
    """`path` if free (or an empty folder), otherwise 'path (2)', 'path (3)', ..."""
    path = str(path)
    if not os.path.exists(path) or is_empty_dir(path):
        return path
    n = 2
    while True:
        p = f"{path} ({n})"
        if not os.path.exists(p) or is_empty_dir(p):
            return p
        n += 1


def remove_path(path, to_trash=False):
    path = str(path)
    if not os.path.exists(path):
        return
    if to_trash and send2trash:
        send2trash(path)
    elif os.path.isdir(path):
        shutil.rmtree(lp(path), ignore_errors=False)
    else:
        os.remove(lp(path))


def rename_retry(src, dst, attempts=12):
    """Rename with retries: antivirus scanners briefly lock freshly written files."""
    for i in range(attempts):
        try:
            os.rename(src, dst)
            return
        except PermissionError:
            if i == attempts - 1:
                raise
            time.sleep(0.35)


def open_path(path):
    path = str(path)
    try:
        if IS_WIN:
            os.startfile(path)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
    except Exception as e:
        log_console("open", e)


def reveal(path):
    path = str(path)
    if IS_WIN and os.path.exists(path):
        subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
    else:
        open_path(path if os.path.isdir(path) else os.path.dirname(path))


def make_tmp_dir_name(parent) -> str:
    """Short, unique scratch folder name next to the final destination."""
    for n in itertools.count(1):
        p = os.path.join(str(parent), f"~xz{n}")
        if not os.path.exists(p):
            return p


TMP_DIR_RE = re.compile(r"^~xz\d+$", re.I)
PARTIAL_EXTS = (".part", ".crdownload", ".download", ".tmp", ".partial", ".!qb",
                ".!ut", ".fdmdownload", ".opdownload", ".xzpart")
IGNORED_DIRS = {"$recycle.bin", "system volume information"}


def ignored_dir(name):
    return name.lower() in IGNORED_DIRS or bool(TMP_DIR_RE.match(name))


def is_partial(name):
    return name.lower().endswith(PARTIAL_EXTS)


XISO_MAGIC = b"MICROSOFT*XBOX*MEDIA"
XISO_HEADER = 0x10000
XISO_PARTITIONS = (0x0, 0x0FD90000, 0x02080000, 0x18300000)
XISO_SECTOR = 2048

TITLE_ID_RE = re.compile(r"^[0-9A-Fa-f]{8}$")
CONTENT_TYPES = {
    "00007000": "Games on Demand",
    "00004000": "Installed game",
    "000D0000": "Arcade game",
    "00080000": "Demo",
    "02000000": "Indie game",
    "00000002": "DLC",
    "000B0000": "Title update",
    "00000001": "Saves",
}
BUILTIN_TITLE_IDS = {
    "4D5307E6": "Halo 3",
    "4D53085B": "Halo: Reach",
    "FFFE07D1": "Xbox 360 Dashboard (system)",
}


def load_title_ids():
    ids = dict(BUILTIN_TITLE_IDS)
    try:
        if TITLEID_FILE.exists():
            data = json.loads(TITLEID_FILE.read_text(encoding="utf-8"))
            ids.update({str(k).upper(): str(v) for k, v in data.items()})
    except Exception as e:
        log_console("titleids.json", e)
    return ids


def xiso_partition(f, size):
    for off in XISO_PARTITIONS:
        pos = off + XISO_HEADER
        if pos + 0x20 <= size:
            f.seek(pos)
            if f.read(len(XISO_MAGIC)) == XISO_MAGIC:
                return off
    return None


def xiso_root_lookup(f, part, names):
    """Find a file in the XISO root directory (binary tree of entries). -> (sector, size, name)."""
    f.seek(part + XISO_HEADER + 0x14)
    root_sector, root_size = struct.unpack("<II", f.read(8))
    if not root_size or root_size > 16 * 1024 * 1024:
        return None
    f.seek(part + root_sector * XISO_SECTOR)
    data = f.read(root_size)
    wanted = {n.lower() for n in names}
    stack, seen = [0], set()
    while stack:
        off = stack.pop()
        if off in seen or off + 14 > len(data):
            continue
        seen.add(off)
        left, right, sector, fsize, attr, nlen = struct.unpack_from("<HHIIBB", data, off)
        if left == 0xFFFF:
            continue
        name = data[off + 14: off + 14 + nlen].decode("latin-1", "replace")
        if name.lower() in wanted and not attr & 0x10:
            return sector, fsize, name
        if left:
            stack.append(left * 4)
        if right:
            stack.append(right * 4)
    return None


def xex_info(data):
    """Title ID / disc number from an XEX2 header (execution-info optional header)."""
    if len(data) < 0x18 or data[:4] != b"XEX2":
        return None
    count = struct.unpack_from(">I", data, 0x14)[0]
    for i in range(min(count, 128)):
        pos = 0x18 + i * 8
        if pos + 8 > len(data):
            break
        key, val = struct.unpack_from(">II", data, pos)
        if key == 0x00040006 and val + 0x18 <= len(data):
            tid = struct.unpack_from(">I", data, val + 0x0C)[0]
            disc, discs = data[val + 0x12], data[val + 0x13]
            return {"title_id": f"{tid:08X}", "disc": disc, "discs": discs}
    return None


def stfs_info(path):
    """Display name / title ID / content type from a CON/LIVE/PIRS package header."""
    try:
        with open(lp(path), "rb") as f:
            h = f.read(0x1712)
    except OSError:
        return None
    if len(h) < 0x1711 or h[:4] not in (b"CON ", b"LIVE", b"PIRS"):
        return None

    def u16(off):
        return h[off: off + 0x80].decode("utf-16-be", "ignore").split("\x00", 1)[0].strip()

    return {"content_type": f"{struct.unpack_from('>I', h, 0x344)[0]:08X}",
            "title_id": f"{struct.unpack_from('>I', h, 0x360)[0]:08X}",
            "name": u16(0x411) or u16(0x1691)}


_info_cache: dict = {}
_info_lock = threading.Lock()


def _cached(kind, path, fn):
    try:
        st = os.stat(lp(path))
        key = (kind, key_of(path), st.st_size, st.st_mtime_ns)
    except OSError:
        return None
    with _info_lock:
        if key in _info_cache:
            return _info_cache[key]
    val = fn()
    with _info_lock:
        _info_cache[key] = val
    return val


def iso_info(path):
    def read():
        info = {"valid": False, "title_id": None, "disc": 0, "discs": 0}
        try:
            size = os.path.getsize(lp(path))
            with open(lp(path), "rb") as f:
                part = xiso_partition(f, size)
                if part is None:
                    return info
                info["valid"] = True
                hit = xiso_root_lookup(f, part, ("default.xex", "default.xbe"))
                if hit and hit[2].lower().endswith(".xex"):
                    f.seek(part + hit[0] * XISO_SECTOR)
                    x = xex_info(f.read(min(hit[1], 0x40000)))
                    if x:
                        info.update(x)
                elif hit:
                    info["xbe"] = True
        except (OSError, struct.error):
            pass
        return info
    return _cached("iso", path, read) or {"valid": False}


def folder_xex_info(folder):
    p = os.path.join(str(folder), "default.xex")

    def read():
        try:
            with open(lp(p), "rb") as f:
                return xex_info(f.read(0x40000))
        except OSError:
            return None
    return _cached("xex", p, read) if os.path.isfile(lp(p)) else None


def titleid_dir_info(folder):
    """Name + content summary for a Content\\0000000000000000\\<TitleID> folder."""
    types, name = [], None
    try:
        subs = sorted(d for d in os.listdir(lp(folder)) if TITLE_ID_RE.match(d))
    except OSError:
        subs = []
    order = ["00007000", "00004000", "000D0000", "02000000", "00080000", "00000002", "000B0000"]
    for t in sorted(subs, key=lambda s: order.index(s.upper()) if s.upper() in order else 99):
        types.append(CONTENT_TYPES.get(t.upper(), f"type {t.upper()}"))
        if name:
            continue
        sub = os.path.join(str(folder), t)
        try:
            for fname in sorted(os.listdir(lp(sub)))[:4]:
                fp = os.path.join(sub, fname)
                if os.path.isfile(lp(fp)):
                    info = _cached("stfs", fp, lambda fp=fp: stfs_info(fp))
                    if info and info["name"]:
                        name = info["name"]
                        break
        except OSError:
            pass
    return name, types


SKIP_EXTS = (".iso", ".zip", ".rar", ".7z")
SPLIT_PART_RE = re.compile(r"\.(?:r\d{2}|z\d{2}|s\d{2}|\d{3})$")
RAR_EXTRA_PART = re.compile(r"\.part0*(?:[2-9]|[1-9]\d+)\.rar$")
GAME_MARKERS = ("default.xex", "default.xbe")
DETECT_JUNK_EXTS = (".txt", ".nfo", ".diz", ".sfv", ".md5", ".sha1", ".url",
                    ".jpg", ".jpeg", ".png", ".log")
DETECT_JUNK_NAMES = {"thumbs.db", "desktop.ini", ".ds_store"}


def is_skipped_file(name):
    """Disc images / archives are never copied to the console drive."""
    n = name.lower()
    return n.endswith(SKIP_EXTS) or bool(SPLIT_PART_RE.search(n)) or is_partial(n)


def is_first_volume(name):
    n = name.lower()
    if is_partial(n):
        return False
    if n.endswith((".zip", ".7z")):
        return True
    if n.endswith(".rar"):
        return not RAR_EXTRA_PART.search(n)
    return bool(re.search(r"\.(7z|zip|rar)\.001$", n))


def archive_stem(name):
    n = name
    n = re.sub(r"\.(7z|zip|rar)\.001$", "", n, flags=re.I)
    n = re.sub(r"\.part0*1\.rar$", "", n, flags=re.I)
    return re.sub(r"\.(zip|rar|7z)$", "", n, flags=re.I)


def archive_volumes(path: Path):
    """All files of a (possibly multi-part) archive set."""
    parent, name = path.parent, path.name
    stem = archive_stem(name)
    pats = []
    m = re.search(r"\.part0*1\.rar$", name, re.I)
    if m:
        pats.append(re.compile(re.escape(stem) + r"\.part\d+\.rar$", re.I))
    elif re.search(r"\.(7z|zip|rar)\.001$", name, re.I):
        pats.append(re.compile(re.escape(name[:-4]) + r"\.\d{3}$", re.I))
    elif name.lower().endswith(".rar"):
        pats.append(re.compile(re.escape(stem) + r"\.(rar|r\d{2}|s\d{2})$", re.I))
    elif name.lower().endswith(".zip"):
        pats.append(re.compile(re.escape(stem) + r"\.(zip|z\d{2})$", re.I))
    else:
        return [path]
    try:
        vols = [parent / f for f in os.listdir(parent) if any(p.fullmatch(f) for p in pats)]
    except OSError:
        vols = []
    return sorted(vols) or [path]


def real_files(files):
    return [f for f in files
            if not is_skipped_file(f)
            and not f.lower().endswith(DETECT_JUNK_EXTS)
            and f.lower() not in DETECT_JUNK_NAMES]


def has_content(path):
    try:
        return any(True for _ in os.scandir(path))
    except OSError:
        return False


def is_title_id_dir(path: Path):
    """8 hex characters AND it behaves like a title folder."""
    if not TITLE_ID_RE.match(path.name):
        return False
    if path.parent.name == "0000000000000000":
        return True
    try:
        return any(p.is_dir() and TITLE_ID_RE.match(p.name) for p in path.iterdir())
    except OSError:
        return False


def folder_has_real_files(path):
    for _, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if not ignored_dir(d)]
        if real_files(files):
            return True
    return False


_size_cache: dict = {}


def folder_size(path):
    """Bytes that would actually be transferred (cached by folder mtime)."""
    try:
        mt = os.stat(lp(path)).st_mtime_ns
    except OSError:
        return 0
    k = (key_of(path), mt)
    if k in _size_cache:
        return _size_cache[k]
    total = 0
    for root, dirs, files in os.walk(lp(path)):
        dirs[:] = [d for d in dirs if not ignored_dir(d)]
        for f in files:
            if is_skipped_file(f):
                continue
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    _size_cache[k] = total
    return total


class Entry:
    """One item in the library: iso | archive | game | titleid."""

    def __init__(self, kind, path, label, note=""):
        self.kind = kind
        self.path = Path(path)
        self.key = key_of(path)
        self.label = label
        self.notes = [note] if note else []
        self.size = 0
        self.mtime = 0.0
        self.done = False
        self.dest = None
        self.weak = False
        self.valid = True
        self.title_id = None
        self.xbe = False
        self.volumes = []

    def add_note(self, text):
        if text and text not in self.notes:
            self.notes.append(text)

    @property
    def note(self):
        return "  •  ".join(self.notes)

    @property
    def transferable(self):
        return self.kind in ("game", "titleid")

    @property
    def type_label(self):
        if self.kind == "iso":
            return "ISO"
        if self.kind == "archive":
            return "Archive"
        if self.kind == "titleid":
            return "Title ID"
        return "OG Xbox" if self.xbe else "Game"


def scan_library(root: Path, title_ids, extracted):
    entries = []
    if not root.exists():
        return entries
    strong = set()

    for current, dirs, files in os.walk(root):
        cur = Path(current)
        dirs[:] = sorted(d for d in dirs if not ignored_dir(d))
        files = [f for f in files if not is_partial(f) and not f.lower().startswith("~xz")]
        lower = {f.lower() for f in files}

        if cur != root and any(m in lower for m in GAME_MARKERS):
            e = Entry("game", cur, cur.name)
            e.xbe = "default.xex" not in lower
            if e.xbe:
                e.add_note("Original Xbox game")
            else:
                info = folder_xex_info(cur)
                if info:
                    e.title_id = info["title_id"]
                    if info.get("discs", 0) > 1:
                        e.add_note(f"Disc {info['disc']} of {info['discs']}")
            entries.append(e)
            strong.add(cur)
            dirs[:] = []
            continue

        for d in list(dirs):
            sub = cur / d
            if is_title_id_dir(sub):
                tid = d.upper()
                stfs_name, types = titleid_dir_info(sub)
                name = title_ids.get(tid) or stfs_name
                e = Entry("titleid", sub, name or tid)
                e.title_id = tid
                if types:
                    e.add_note(" + ".join(dict.fromkeys(types)))
                if not name:
                    e.add_note("unknown title — add it to titleids.json")
                entries.append(e)
            elif (d.lower() + ".iso") in lower and has_content(sub):
                entries.append(Entry("game", sub, d))
            elif cur != root and d.lower() == cur.name.lower() and has_content(sub):
                entries.append(Entry("game", sub, d,
                                     "inside a same-named folder (outer one is a wrapper)"))
            else:
                continue
            strong.add(sub)
            dirs.remove(d)

        for f in files:
            fl = f.lower()
            p = cur / f
            if is_first_volume(fl):
                e = Entry("archive", p, archive_stem(f))
                e.volumes = archive_volumes(p)
                if len(e.volumes) > 1:
                    e.add_note(f"{len(e.volumes)}-part archive")
                entries.append(e)
            elif fl.endswith(".iso"):
                e = Entry("iso", p, p.stem)
                info = iso_info(p)
                e.valid = info.get("valid", False)
                e.title_id = info.get("title_id")
                e.xbe = bool(info.get("xbe"))
                if not e.valid:
                    e.add_note("No Xbox signature found — may not be an Xbox disc image")
                elif info.get("discs", 0) > 1:
                    e.add_note(f"Disc {info['disc']} of {info['discs']}")
                entries.append(e)

    for current, dirs, files in os.walk(root):
        cur = Path(current)
        dirs[:] = [d for d in dirs if (cur / d) not in strong and not ignored_dir(d)]
        if cur == root:
            continue
        lower = [f.lower() for f in files]
        has_iso = any(f.endswith(".iso") for f in lower)
        has_arc = any(f.endswith((".zip", ".rar", ".7z")) for f in lower)
        direct_real = real_files(files)
        if has_iso or (has_arc and not direct_real):
            continue
        if any(cur in s.parents for s in strong):
            continue
        if folder_has_real_files(cur):
            e = Entry("game", cur, cur.name,
                      "no default.xex/xbe, Title ID or ISO match — detected from folder "
                      "contents only, so it starts unticked")
            e.weak = True
            entries.append(e)
            dirs[:] = []

    games = [e for e in entries if e.transferable]
    for e in entries:
        try:
            if e.kind == "iso":
                st = os.stat(lp(e.path))
                e.size, e.mtime = st.st_size, st.st_mtime
            elif e.kind == "archive":
                sts = [os.stat(lp(v)) for v in e.volumes]
                e.size = sum(s.st_size for s in sts)
                e.mtime = max(s.st_mtime for s in sts)
            else:
                e.size = folder_size(e.path)
        except OSError:
            pass

        if e.kind in ("iso", "archive"):
            rec = extracted.get(e.key)
            default = e.path.parent / (e.path.stem if e.kind == "iso" else archive_stem(e.path.name))
            for cand in ([Path(rec)] if rec else []) + [default]:
                if cand.is_dir() and has_content(cand):
                    e.done, e.dest = True, cand
                    break
            if e.done:
                inner = [g for g in games if g.path == e.dest or e.dest in g.path.parents]
                if e.kind == "archive":
                    e.add_note(f"Extracted — {len(inner)} game(s) inside" if inner
                               else "Extracted — extract the ISO inside next")
                else:
                    e.add_note(f"Extracted to {e.dest.name}")
        if e.kind == "game" and e.title_id is None:
            info = folder_xex_info(e.path)
            if info:
                e.title_id = info["title_id"]

    return entries


def cleanup_stale(root):
    """Remove scratch folders / partial files left behind by a crash or power cut."""
    removed = []
    for cur, dirs, files in os.walk(lp(root)):
        for d in list(dirs):
            if TMP_DIR_RE.match(d):
                shutil.rmtree(os.path.join(cur, d), ignore_errors=True)
                dirs.remove(d)
                removed.append(d)
            elif d.lower() in IGNORED_DIRS:
                dirs.remove(d)
        for f in files:
            if f.endswith(".xzpart") or (f.lower().startswith("~xz") and f.lower().endswith(".iso")):
                try:
                    os.remove(os.path.join(cur, f))
                    removed.append(f)
                except OSError:
                    pass
    return removed


def tree_signature(root):
    """Cheap change detector: folder paths + modification times (files are not stat'ed)."""
    sig, stack = [], [str(root)]
    while stack:
        d = stack.pop()
        try:
            sig.append((d, os.stat(d).st_mtime_ns))
            with os.scandir(d) as it:
                for e in it:
                    if e.is_dir(follow_symlinks=False) and not ignored_dir(e.name):
                        stack.append(e.path)
        except OSError:
            pass
    return hash(tuple(sorted(sig)))


def find_exiso(settings):
    p = settings.get("exiso_path")
    if p and os.path.isfile(p):
        return p
    for name in ("exiso.exe", "extract-xiso.exe", "exiso", "extract-xiso"):
        q = BASE_DIR / name
        if q.is_file():
            return str(q)
    for name in ("extract-xiso", "exiso"):
        q = shutil.which(name)
        if q:
            return q
    return None


def find_extractor(settings):
    p = settings.get("extractor_path")
    if p and os.path.isfile(p):
        return p
    for name in ("7z.exe", "7za.exe", "7zz.exe", "UnRAR.exe"):
        if (BASE_DIR / name).exists():
            return str(BASE_DIR / name)
    for name in ("7z", "7zz", "7za", "unrar"):
        q = shutil.which(name)
        if q:
            return q
    for q in (r"C:\Program Files\7-Zip\7z.exe", r"C:\Program Files (x86)\7-Zip\7z.exe",
              r"C:\Program Files\WinRAR\UnRAR.exe", r"C:\Program Files (x86)\WinRAR\UnRAR.exe"):
        if os.path.exists(q):
            return q
    return None


class Cancelled(Exception):
    pass


class JobError(Exception):
    pass


class Job:
    _ids = itertools.count(1)

    def __init__(self, kind, title, fn, key=None, on_done=None):
        self.id = next(self._ids)
        self.kind = kind
        self.title = title
        self.fn = fn
        self.key = key
        self.on_done = on_done
        self.state = "queued"
        self.progress = None
        self.detail = ""
        self.speed = 0.0
        self.eta = None
        self.result = None
        self.error = None
        self.cancelled = False
        self.proc = None
        self.started = self.ended = None
        self.log = lambda msg, tag=None: None
        self._lock = threading.Lock()
        self._spd = (0.0, 0)

    def popen(self, cmd, cwd=None):
        with self._lock:
            if self.cancelled:
                raise Cancelled()
            self.proc = subprocess.Popen(
                cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, bufsize=0, creationflags=CREATE_NO_WINDOW)
            return self.proc

    def cancel(self):
        with self._lock:
            self.cancelled = True
            p = self.proc
        if p and p.poll() is None:
            try:
                p.terminate()
            except Exception:
                pass

    def check(self):
        if self.cancelled:
            raise Cancelled()

    def set_bytes(self, done, total):
        self.progress = min(1.0, done / total) if total else None
        now = time.monotonic()
        t0, b0 = self._spd
        if not t0:
            self._spd = (now, done)
        elif now - t0 >= 0.6:
            inst = (done - b0) / (now - t0)
            self.speed = inst if not self.speed else self.speed * 0.7 + inst * 0.3
            self._spd = (now, done)
            self.eta = (total - done) / self.speed if self.speed > 1 else None


class JobManager:
    def __init__(self, post, log):
        self.post = post
        self.log = log
        self.jobs: list[Job] = []
        self.current: Job | None = None
        self._q = queue.Queue()
        threading.Thread(target=self._worker, daemon=True, name="jobs").start()

    def add(self, job):
        job.log = lambda msg, tag=None, j=job: self.log(msg, tag)
        self.jobs.append(job)
        self._q.put(job)
        return job

    def find(self, key):
        for j in self.jobs:
            if j.key == key and j.state in ("queued", "running"):
                return j
        return None

    def pending(self):
        return [j for j in self.jobs if j.state == "queued"]

    def busy(self):
        return any(j.state in ("queued", "running") for j in self.jobs)

    def cancel_all(self):
        for j in self.jobs:
            if j.state in ("queued", "running"):
                j.cancel()

    def clear_finished(self):
        self.jobs = [j for j in self.jobs if j.state in ("queued", "running")]

    def _worker(self):
        while True:
            job = self._q.get()
            if job.cancelled:
                job.state = "cancelled"
                self.post(lambda j=job: self._finished(j))
                continue
            job.state, job.started = "running", time.time()
            self.current = job
            self.log(f"▶ {job.title}", "head")
            try:
                job.result = job.fn(job)
                job.state = "cancelled" if job.cancelled else "done"
            except Cancelled:
                job.state = "cancelled"
            except JobError as e:
                job.state, job.error = "failed", str(e)
            except Exception as e:
                traceback.print_exc()
                job.state, job.error = "failed", f"{type(e).__name__}: {e}"
            finally:
                job.ended = time.time()
                job.proc = None
                self.current = None
            if job.state == "done":
                self.log(f"✓ {job.title} — done in {fmt_dur(job.ended - job.started)}", "ok")
            elif job.state == "failed":
                self.log(f"✗ {job.title} — {job.error}", "err")
            else:
                self.log(f"■ {job.title} — cancelled", "dim")
            self.post(lambda j=job: self._finished(j))

    def _finished(self, job):
        if job.on_done:
            try:
                job.on_done(job)
            except Exception:
                traceback.print_exc()


PCT_RE = re.compile(r"\[(\d+)%\]")
ITEM_RE = re.compile(r"^\s*(?:extracting\s+|creating\s+)?(?P<name>.*?)\s*\((?P<size>\d+)\s*bytes\)", re.I)
MAX_FILE_PATH = 259
MAX_DIR_PATH = 247


def parse_item(line):
    m = ITEM_RE.search(line)
    if not m:
        return None
    p = PCT_RE.search(line, m.end())
    return m.group("name").strip(), int(m.group("size")), (int(p.group(1)) if p else None)


def is_sysupdate(path):
    return "$systemupdate" in path.lower()


def path_needs(entries):
    longest_file = longest_dir = 0
    worst = ""
    for rel, _size in entries:
        if rel.endswith(("\\", "/")):
            longest_dir = max(longest_dir, len(rel.rstrip("\\/")))
        elif len(rel) > longest_file:
            longest_file, worst = len(rel), rel
    return longest_file, longest_dir, worst


def fits(target, need):
    base = len(str(target).rstrip("\\/")) + 1
    return ((not need[0] or base + need[0] <= MAX_FILE_PATH)
            and (not need[1] or base + need[1] <= MAX_DIR_PATH))


def shorter_target(target, need):
    """A shorter folder name next to `target` whose deepest path fits, or None."""
    parent, name = os.path.split(str(target).rstrip("\\/"))
    base = len(parent.rstrip("\\/")) + 1
    budget = min(MAX_FILE_PATH - base - 1 - need[0] if need[0] else 255,
                 MAX_DIR_PATH - base - 1 - need[1] if need[1] else 255)
    budget -= 4
    if budget < 4:
        return None

    def tidy(s):
        return re.sub(r"\s+", " ", s).strip(" .")

    no_langs = tidy(re.sub(r"\s*[\(\[][^\)\]]*,[^\)\]]*[\)\]]", "", name))
    no_tags = tidy(re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", no_langs)) or no_langs
    for cand in (no_langs, no_tags, tidy(no_tags[:budget]), tidy(name[:budget])):
        if cand and len(cand) <= budget and cand != name:
            alt = unique_dir(os.path.join(parent, cand))
            if fits(alt, need):
                return alt
    return None


def too_long_message(target, need):
    full = len(str(target).rstrip("\\/")) + 1 + need[0]
    return (f"This ISO has very deep file paths (the longest is {need[0]} characters inside "
            f"the game folder). Extracting to\n{target}\nwould create {full}-character paths, "
            f"but exiso can't handle paths over {MAX_FILE_PATH + 1} characters.\n\n"
            "Turn on 'Shorten long folder names automatically' in Settings, or move the "
            "Games folder closer to the root of the drive (e.g. D:\\Games).")


def ansi_ok(path):
    if not IS_WIN:
        return True
    try:
        str(path).encode("mbcs", "strict")
        return True
    except (UnicodeEncodeError, LookupError):
        return False


def iter_output(proc):
    """Yield output lines; '\\r' and '\\b' (progress redraws) count as line breaks."""
    buf = b""
    while True:
        chunk = proc.stdout.read(4096)
        if not chunk:
            break
        buf += chunk.replace(b"\r\n", b"\n").replace(b"\r", b"\n").replace(b"\x08", b"\n")
        *lines, buf = buf.split(b"\n")
        for ln in lines:
            if ln.strip():
                yield ln.decode(OUT_ENC, "replace").rstrip()
    if buf.strip():
        yield buf.decode(OUT_ENC, "replace").rstrip()


def extract_iso(job: Job, exiso, iso: Path, final: Path, skip_sys=True, auto_shorten=True,
                replace=False):
    """Extract `iso` so that the game ends up in `final`. Returns the folder actually used."""
    iso_arg, link = str(iso), None
    tmp = None
    try:
        if not ansi_ok(iso_arg):
            link = make_tmp_dir_name(iso.parent) + ".iso"
            try:
                os.link(iso_arg, link)
                iso_arg = link
                job.log("ISO name has characters exiso can't read — using a temporary link.", "dim")
            except OSError:
                link = None
                raise JobError("The ISO's path contains characters exiso can't handle:\n"
                               f"{iso}\n\nRename it using plain letters and try again.")
        if not ansi_ok(str(final.parent)):
            raise JobError("The Games folder path contains characters exiso can't handle:\n"
                           f"{final.parent}\n\nPick a folder with a plain-letter path in Settings.")

        job.detail = "Reading disc layout…"
        entries, tail = [], []
        proc = job.popen([exiso, "-l", iso_arg], cwd=str(iso.parent))
        for ln in iter_output(proc):
            tail = (tail + [ln])[-8:]
            item = parse_item(ln)
            if item:
                rel = item[0].lstrip("\\/")
                if rel and not (skip_sys and is_sysupdate(rel)):
                    entries.append((rel, item[1]))
        rc = proc.wait()
        job.check()
        if rc != 0 or not entries:
            raise JobError("exiso could not read this ISO"
                           + (f" (exit code {rc})" if rc else "") + ".\n" + "\n".join(tail))
        total = sum(s for r, s in entries if not r.endswith(("\\", "/")))

        need = path_needs(entries)
        if not fits(final, need):
            alt = shorter_target(final, need)
            if alt and auto_shorten:
                job.log(f"Paths would be too long — using shorter folder name “{Path(alt).name}”.")
                final = Path(alt)
            else:
                raise JobError(too_long_message(final, need))

        tmp = make_tmp_dir_name(final.parent)
        if not fits(tmp, need):
            raise JobError(too_long_message(tmp, need))
        os.makedirs(tmp)

        cmd = [exiso] + (["-s"] if skip_sys else []) + ["-d", tmp, "-x", iso_arg]
        job.log("> " + subprocess.list2cmdline(cmd), "dim")
        proc = job.popen(cmd, cwd=tmp)
        tail, finished, cur_name, cur_size = [], 0, None, 0
        for ln in iter_output(proc):
            tail = (tail + [ln])[-8:]
            item = parse_item(ln)
            if not item:
                if re.search(r"error|failed|unable", ln, re.I):
                    job.log(ln, "err")
                continue
            name, size, pct = item
            if name != cur_name:
                finished += cur_size
                cur_name, cur_size = name, size
            if not is_sysupdate(name):
                job.detail = os.path.basename(name.rstrip("\\/"))
                job.set_bytes(finished + cur_size * (pct or 0) // 100, total)
        rc = proc.wait()
        job.check()
        if rc != 0:
            raise JobError(f"exiso stopped with exit code {rc}. Nothing was kept.\n" + "\n".join(tail))

        if skip_sys:
            for name in os.listdir(tmp):
                if name.lower() == "$systemupdate":
                    shutil.rmtree(lp(os.path.join(tmp, name)), ignore_errors=True)
        if not os.listdir(tmp):
            raise JobError("No files were extracted (the ISO may be damaged or unsupported).")

        job.detail = "Finishing…"
        final = Path(final)
        if final.exists() and not is_empty_dir(final):
            if replace:
                job.log(f"Replacing previous extraction “{final.name}”.")
                remove_path(final)
            else:
                final = Path(unique_dir(final))
        if is_empty_dir(final):
            os.rmdir(final)
        rename_retry(tmp, final)
        tmp = None
        return final
    finally:
        if tmp and os.path.exists(tmp):
            shutil.rmtree(lp(tmp), ignore_errors=True)
        if link:
            try:
                os.remove(link)
            except OSError:
                pass


PCT_ANY_RE = re.compile(r"(\d{1,3})%")


def extract_archive(job: Job, arc: Path, final: Path, tool, flatten=True, replace=False):
    vols = archive_volumes(arc)
    use_zipfile = arc.suffix.lower() == ".zip" and len(vols) == 1
    tmp = make_tmp_dir_name(final.parent)
    os.makedirs(tmp)
    try:
        if use_zipfile:
            try:
                with zipfile.ZipFile(arc) as zf:
                    members = zf.infolist()
                    total = sum(m.file_size for m in members) or 1
                    done = 0
                    for m in members:
                        job.check()
                        if m.flag_bits & 0x1:
                            raise JobError("This zip is password-protected. Extract it with "
                                           "7-Zip using the password, then rescan.")
                        job.detail = os.path.basename(m.filename.rstrip("/"))
                        parts = [p.replace(":", "_") for p in m.filename.replace("\\", "/").split("/")
                                 if p not in ("", ".", "..")]
                        if not parts:
                            continue
                        dest = os.path.join(lp(tmp), *parts)
                        if m.is_dir():
                            os.makedirs(dest, exist_ok=True)
                            continue
                        os.makedirs(os.path.dirname(dest), exist_ok=True)
                        with zf.open(m) as src, open(dest, "wb") as out:
                            while True:
                                job.check()
                                chunk = src.read(4 * 1024 * 1024)
                                if not chunk:
                                    break
                                out.write(chunk)
                                done += len(chunk)
                                job.set_bytes(done, total)
            except zipfile.BadZipFile:
                raise JobError(f"{arc.name} is not a valid zip file (incomplete download?).")
        else:
            if not tool:
                raise JobError(f"Extracting {arc.suffix} files needs 7-Zip or UnRAR.\n"
                               "Install 7-Zip, or put 7z.exe next to X-Zip, then try again.")
            if "unrar" in os.path.basename(tool).lower():
                cmd = [tool, "x", "-y", "-o+", "-p-", str(arc), tmp + os.sep]
            else:
                cmd = [tool, "x", str(arc), f"-o{tmp}", "-y", "-aoa", "-bsp1", "-bso1"]
            job.detail = "Extracting…"
            job.log("> " + subprocess.list2cmdline(cmd), "dim")
            proc = job.popen(cmd)
            tail, last_pct = [], -1
            for ln in iter_output(proc):
                m = None
                for m in PCT_ANY_RE.finditer(ln):
                    pass
                if m:
                    pct = min(100, int(m.group(1)))
                    if pct != last_pct:
                        last_pct = pct
                        job.set_bytes(pct, 100)
                    rest = ln[m.end():].strip(" -")
                    if rest and not rest.isdigit():
                        job.detail = os.path.basename(rest.split(" - ", 1)[-1])
                elif ln.strip():
                    tail = (tail + [ln.strip()])[-6:]
            rc = proc.wait()
            job.check()
            if rc not in (0, 1):
                text = "\n".join(tail)
                if re.search(r"password|encrypted", text, re.I):
                    raise JobError("This archive is password-protected. Extract it manually "
                                   "with the password, then rescan.")
                if re.search(r"missing volume|next volume|unexpected end", text, re.I):
                    raise JobError("Part of this multi-part archive is missing or still "
                                   "downloading.\n" + text)
                raise JobError(f"The extractor stopped with exit code {rc}.\n{text}")

        items = os.listdir(tmp)
        if not items:
            raise JobError("The archive was empty.")
        src = tmp
        if flatten and len(items) == 1 and os.path.isdir(os.path.join(tmp, items[0])):
            src = os.path.join(tmp, items[0])
            final = final.parent / items[0] if items[0].lower() != final.name.lower() \
                and not final.exists() else final
        if final.exists() and not is_empty_dir(final):
            if replace:
                remove_path(final)
            else:
                final = Path(unique_dir(final))
        if is_empty_dir(final):
            os.rmdir(final)
        rename_retry(src, final)
        return final
    finally:
        if os.path.exists(tmp):
            shutil.rmtree(lp(tmp), ignore_errors=True)


FAT32_MAX_FILE = 0xFFFFFFFF


def list_drives():
    """[{root, label, fs, kind, free, total, system}] — removable first."""
    out = []
    if IS_WIN:
        k32 = ctypes.windll.kernel32
        mask = k32.GetLogicalDrives()
        sysdrive = os.environ.get("SystemDrive", "C:").upper()
        old = k32.SetErrorMode(1)
        try:
            for i in range(26):
                if not (mask >> i) & 1:
                    continue
                root = f"{chr(65 + i)}:\\"
                dtype = k32.GetDriveTypeW(root)
                if dtype not in (2, 3, 4):
                    continue
                name = ctypes.create_unicode_buffer(261)
                fs = ctypes.create_unicode_buffer(261)
                if not k32.GetVolumeInformationW(root, name, 261, None, None, None, fs, 261):
                    continue
                try:
                    du = shutil.disk_usage(root)
                except OSError:
                    continue
                out.append({"root": root, "label": name.value, "fs": fs.value,
                            "kind": {2: "USB", 3: "Drive", 4: "Network"}[dtype],
                            "free": du.free, "total": du.total,
                            "system": root[:2].upper() == sysdrive})
        finally:
            k32.SetErrorMode(old)
    else:
        fstypes = {}
        try:
            with open("/proc/mounts") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) > 2:
                        fstypes[parts[1].replace("\\040", " ")] = parts[2]
        except OSError:
            pass
        user = os.environ.get("USER", "")
        cands = []
        for base in (f"/media/{user}", f"/run/media/{user}", "/media", "/mnt", "/Volumes"):
            try:
                cands += [os.path.join(base, d) for d in os.listdir(base)]
            except OSError:
                pass
        for root in dict.fromkeys(cands):
            if not os.path.isdir(root) or (root not in fstypes and sys.platform != "darwin"):
                continue
            try:
                du = shutil.disk_usage(root)
            except OSError:
                continue
            fs = fstypes.get(root, "")
            out.append({"root": root, "label": os.path.basename(root),
                        "fs": "FAT32" if fs == "vfat" else fs.upper(), "kind": "USB",
                        "free": du.free, "total": du.total, "system": False})
    out.sort(key=lambda d: (d["system"], d["kind"] != "USB", d["root"]))
    return out


def drive_signature():
    if IS_WIN:
        try:
            return ctypes.windll.kernel32.GetLogicalDrives()
        except Exception:
            return 0
    try:
        with open("/proc/mounts") as f:
            return hash(f.read())
    except OSError:
        return 0


def drive_label(d):
    name = d["root"].rstrip("\\/") if IS_WIN else d["root"]
    bits = [b for b in (d["label"], d["fs"], d["kind"] if d["kind"] != "Drive" else "") if b]
    return f"{name}  {' · '.join(bits)}"


def destination_for(drive_root, e, games_folder):
    root = Path(drive_root)
    if e.kind == "titleid":
        return root / "Content" / "0000000000000000" / e.path.name
    return root / (games_folder or "Games") / e.path.name


def eject_drive(root):
    if not IS_WIN:
        return False
    letter = root[:2]
    ps = ("(New-Object -ComObject Shell.Application).Namespace(17)"
          f".ParseName('{letter}').InvokeVerb('Eject')")
    try:
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                       creationflags=CREATE_NO_WINDOW, timeout=30, capture_output=True)
        time.sleep(1.5)
        return not os.path.exists(root)
    except Exception:
        return False


def copy_trees(job: Job, pairs, fs="", check_fat32=True):
    """Copy [(label, src_dir, dst_dir)], skipping disc images/archives.
    Unchanged files (same size + time) are skipped, so re-running resumes.
    Each file is written to '<name>.xzpart' and renamed when complete."""
    job.detail = "Planning…"
    plan, skipped_items, total, already = [], [], 0, 0
    fat32 = fs.upper().startswith("FAT") if fs else check_fat32
    for label, src_root, dst_root in pairs:
        files, too_big = [], []
        src_l = lp(src_root)
        for root, dirs, names in os.walk(src_l):
            job.check()
            dirs[:] = [d for d in dirs if not ignored_dir(d)]
            rel = os.path.relpath(root, src_l)
            for n in names:
                if is_skipped_file(n):
                    continue
                sp = os.path.join(root, n)
                try:
                    st = os.stat(sp)
                except OSError:
                    continue
                dp = os.path.join(lp(dst_root), n) if rel == "." else \
                    os.path.join(lp(dst_root), rel, n)
                if fat32 and st.st_size > FAT32_MAX_FILE:
                    too_big.append(os.path.join(rel, n) if rel != "." else n)
                files.append((sp, dp, st.st_size, st.st_mtime))
        if too_big:
            skipped_items.append(label)
            job.log(f"Skipped “{label}”: {len(too_big)} file(s) are larger than 4 GB, which "
                    f"FAT32 (the only USB format the Xbox 360 reads) can't store — e.g. "
                    f"{too_big[0]}. Convert this game to Games on Demand format instead.", "err")
            continue
        plan.extend(files)

    to_copy = []
    for sp, dp, size, mt in plan:
        try:
            dst = os.stat(dp)
            if dst.st_size == size and abs(dst.st_mtime - mt) <= 2.1:
                already += size
                continue
        except OSError:
            pass
        to_copy.append((sp, dp, size, mt))
        total += size

    free = None
    if pairs:
        probe = Path(strip_lp(pairs[0][2]))
        while not probe.exists() and probe.parent != probe:
            probe = probe.parent
        try:
            free = shutil.disk_usage(probe).free
        except OSError:
            pass
    if free is not None and total > free - 8 * 1024 * 1024:
        raise JobError(f"Not enough space: {human(total)} to copy but only {human(free)} free.")

    done = 0
    for i, (sp, dp, size, mt) in enumerate(to_copy, 1):
        job.check()
        job.detail = f"{os.path.basename(sp)}  ({i}/{len(to_copy)})"
        os.makedirs(os.path.dirname(dp), exist_ok=True)
        part = dp + ".xzpart"
        try:
            with open(sp, "rb") as s, open(part, "wb") as d:
                while True:
                    if job.cancelled:
                        raise Cancelled()
                    chunk = s.read(8 * 1024 * 1024)
                    if not chunk:
                        break
                    d.write(chunk)
                    done += len(chunk)
                    job.set_bytes(done, total)
                d.flush()
                os.fsync(d.fileno())
            os.replace(part, dp)
        except BaseException:
            try:
                os.remove(part)
            except OSError:
                pass
            raise
        try:
            os.utime(dp, (mt, mt))
        except OSError:
            pass
    return {"copied": len(to_copy), "bytes": total, "unchanged": len(plan) - len(to_copy),
            "unchanged_bytes": already, "skipped_items": skipped_items}


def presence_on_drive(drive_root, entries, games_folder):
    """{key: 'full'|'partial'} for entries already found on the drive."""
    out = {}
    for e in entries:
        if not e.transferable:
            continue
        dst = destination_for(drive_root, e, games_folder)
        if not os.path.isdir(lp(dst)):
            continue
        have = 0
        for root, _, files in os.walk(lp(dst)):
            for f in files:
                if not f.endswith(".xzpart"):
                    try:
                        have += os.path.getsize(os.path.join(root, f))
                    except OSError:
                        pass
        out[e.key] = "full" if have >= e.size and e.size else ("partial" if have else None)
    return {k: v for k, v in out.items() if v}


class C:
    BG = "#131417"
    SIDEBAR = "#0e0f12"
    CARD = "#1b1c21"
    CARD2 = "#22242b"
    HOVER = "#2a2d35"
    BORDER = "#2b2e36"
    TEXT = "#eceef3"
    MUTED = "#9da1ae"
    FAINT = "#686c79"
    ACCENT = "#10AC4A"
    ACCENT_HI = "#14c457"
    ACCENT_DK = "#0d8f3d"
    WARN = "#f0b429"
    DANGER = "#ef5350"
    DANGER_DK = "#c43c3a"
    INFO = "#5b9cf6"
    PURPLE = "#a07cf5"
    TEAL = "#2cc4b0"
    SELECT = "#23382c"


KIND_COLORS = {"iso": C.WARN, "archive": C.PURPLE, "game": C.ACCENT, "titleid": C.INFO}
F: dict = {}


def init_fonts(root):
    fams = set(tkfont.families(root))
    ui = next((f for f in ("Segoe UI Variable Text", "Segoe UI", "SF Pro Text", "Inter",
                           "Helvetica Neue", "Cantarell", "Ubuntu", "DejaVu Sans") if f in fams),
              tkfont.nametofont("TkDefaultFont").actual("family"))
    mono = next((f for f in ("Cascadia Mono", "Consolas", "SF Mono", "Menlo", "DejaVu Sans Mono")
                 if f in fams), tkfont.nametofont("TkFixedFont").actual("family"))
    F.update(
        family=ui, mono_family=mono,
        h1=ctk.CTkFont(ui, 22, "bold"), h2=ctk.CTkFont(ui, 15, "bold"),
        h3=ctk.CTkFont(ui, 13, "bold"), body=ctk.CTkFont(ui, 13), small=ctk.CTkFont(ui, 12),
        tiny=ctk.CTkFont(ui, 11), badge=ctk.CTkFont(ui, 10, "bold"),
        mono=ctk.CTkFont(mono, 12), nav=ctk.CTkFont(ui, 13),
        tree=tkfont.Font(root=root, family=ui, size=10),
        tree_head=tkfont.Font(root=root, family=ui, size=9, weight="bold"),
        log=tkfont.Font(root=root, family=mono, size=9),
    )


def btn(parent, text, cmd, kind="secondary", **kw):
    styles = {
        "primary": dict(fg_color=C.ACCENT, hover_color=C.ACCENT_DK, text_color="#ffffff"),
        "secondary": dict(fg_color=C.CARD2, hover_color=C.HOVER, text_color=C.TEXT,
                          border_width=1, border_color=C.BORDER),
        "ghost": dict(fg_color="transparent", hover_color=C.HOVER, text_color=C.MUTED),
        "danger": dict(fg_color=C.DANGER, hover_color=C.DANGER_DK, text_color="#ffffff"),
        "purple": dict(fg_color=C.PURPLE, hover_color="#8a66e0", text_color="#ffffff"),
    }
    opts = dict(height=32, corner_radius=7, font=F["body"])
    opts.update(styles[kind])
    opts.update(kw)
    return ctk.CTkButton(parent, text=text, command=cmd, **opts)


def label(parent, text="", font="body", color=C.TEXT, **kw):
    return ctk.CTkLabel(parent, text=text, font=F[font], text_color=color, **kw)


def card(parent, **kw):
    opts = dict(fg_color=C.CARD, corner_radius=10, border_width=1, border_color=C.BORDER)
    opts.update(kw)
    return ctk.CTkFrame(parent, **opts)


class Tooltip:
    def __init__(self, widget, text, delay=500):
        self.w, self.text, self.delay = widget, text, delay
        self.job = self.tip = None
        widget.bind("<Enter>", self._sched, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _sched(self, _=None):
        self._hide()
        self.job = self.w.after(self.delay, self._show)

    def _show(self):
        if not self.text:
            return
        x = self.w.winfo_rootx() + 8
        y = self.w.winfo_rooty() + self.w.winfo_height() + 6
        self.tip = tk.Toplevel(self.w)
        self.tip.wm_overrideredirect(True)
        self.tip.configure(bg=C.BORDER)
        tk.Label(self.tip, text=self.text, bg=C.CARD2, fg=C.TEXT, font=F["tree"], justify="left",
                 padx=8, pady=5, wraplength=380).pack(padx=1, pady=1)
        self.tip.wm_geometry(f"+{x}+{y}")

    def _hide(self, _=None):
        if self.job:
            self.w.after_cancel(self.job)
            self.job = None
        if self.tip:
            self.tip.destroy()
            self.tip = None


def style_ttk(root):
    s = ttk.Style(root)
    s.theme_use("clam")
    rowh = F["tree"].metrics("linespace") + 14
    s.configure("XZ.Treeview", background=C.CARD, fieldbackground=C.CARD, foreground=C.TEXT,
                rowheight=rowh, borderwidth=0, relief="flat", font=F["tree"])
    s.map("XZ.Treeview", background=[("selected", C.SELECT)], foreground=[("selected", C.TEXT)])
    s.layout("XZ.Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
    s.configure("XZ.Treeview.Heading", background=C.CARD, foreground=C.FAINT, relief="flat",
                borderwidth=0, font=F["tree_head"], padding=(8, 7))
    s.map("XZ.Treeview.Heading", background=[("active", C.CARD)],
          foreground=[("active", C.TEXT)])
    s.configure("XZ.Vertical.TScrollbar", background=C.CARD2, troughcolor=C.CARD,
                bordercolor=C.CARD, lightcolor=C.CARD2, darkcolor=C.CARD2, arrowcolor=C.FAINT,
                gripcount=0)
    s.map("XZ.Vertical.TScrollbar", background=[("active", C.HOVER)])
    s.layout("XZ.Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
        ("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})])


def make_tree(parent, columns, heights=10, selectmode="extended"):
    frame = tk.Frame(parent, bg=C.CARD)
    frame.rowconfigure(0, weight=1)
    frame.columnconfigure(0, weight=1)
    tree = ttk.Treeview(frame, style="XZ.Treeview", columns=[c[0] for c in columns],
                        show="headings", selectmode=selectmode, height=heights)
    for cid, text, width, anchor, stretch in columns:
        tree.heading(cid, text=text, anchor=anchor)
        tree.column(cid, width=width, minwidth=min(width, 40), anchor=anchor, stretch=stretch)
    sb = ttk.Scrollbar(frame, orient="vertical", command=tree.yview,
                       style="XZ.Vertical.TScrollbar")
    tree.configure(yscrollcommand=sb.set)
    tree.grid(row=0, column=0, sticky="nsew")
    sb.grid(row=0, column=1, sticky="ns", padx=(4, 0))
    return frame, tree


class LibraryPage(ctk.CTkFrame):
    FILTERS = ["All", "To extract", "Ready", "On drive"]

    def __init__(self, master, app):
        super().__init__(master, fg_color="transparent")
        self.app = app
        self.filter = "All"
        self.sort = ("name", False)
        self.rowmap = {}
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        head = ctk.CTkFrame(self, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", pady=(0, 12))
        box = ctk.CTkFrame(head, fg_color="transparent")
        box.pack(side="left")
        label(box, "Library", "h1").pack(anchor="w")
        self.summary = label(box, "Scanning…", "small", C.MUTED)
        self.summary.pack(anchor="w")
        btn(head, "Rescan", app.rescan, "ghost", width=80).pack(side="right")
        btn(head, "Open folder", lambda: open_path(app.games_dir()), "ghost",
            width=100).pack(side="right", padx=4)
        btn(head, "+  Add files…", app.add_files, "secondary", width=120).pack(side="right",
                                                                              padx=4)

        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.grid(row=1, column=0, sticky="ew", pady=(0, 10))
        self.search = ctk.CTkEntry(bar, placeholder_text="Search  (Ctrl+F)", width=240,
                                   height=32, font=F["body"], fg_color=C.CARD,
                                   border_color=C.BORDER)
        self.search.pack(side="left")
        self.search.bind("<KeyRelease>", lambda e: self.refresh())
        self.seg = ctk.CTkSegmentedButton(bar, values=self.FILTERS, command=self._set_filter,
                                          font=F["small"], height=32,
                                          selected_color=C.ACCENT,
                                          selected_hover_color=C.ACCENT_DK,
                                          unselected_color=C.CARD2,
                                          unselected_hover_color=C.HOVER, fg_color=C.CARD2)
        self.seg.set("All")
        self.seg.pack(side="left", padx=10)
        self.extract_all_btn = btn(bar, "Extract all pending", app.extract_all, "secondary",
                                   width=150)
        self.extract_all_btn.pack(side="right")
        Tooltip(self.extract_all_btn, "Queue every archive and ISO that hasn't been extracted "
                                      "yet. Archives run first so the ISOs inside follow.")

        body = ctk.CTkFrame(self, fg_color="transparent")
        body.grid(row=2, column=0, sticky="nsew")
        body.grid_columnconfigure(0, weight=1)
        body.grid_rowconfigure(0, weight=1)
        tcard = card(body)
        tcard.grid(row=0, column=0, sticky="nsew")
        cols = [("tick", "", 34, "center", False), ("name", "NAME", 250, "w", True),
                ("type", "TYPE", 86, "w", False), ("status", "STATUS", 150, "w", False),
                ("size", "SIZE", 86, "e", False), ("where", "LOCATION", 150, "w", True)]
        frame, self.tree = make_tree(tcard, cols)
        frame.pack(fill="both", expand=True, padx=8, pady=8)
        for c in ("name", "type", "status", "size", "where"):
            self.tree.heading(c, command=lambda c=c: self._sort_by(c))
        self.tree.heading("tick", text="✓", command=self._toggle_all_visible)
        self.tree.tag_configure("weak", foreground=C.MUTED)
        self.tree.tag_configure("pending", foreground="#f3d38a")
        self.tree.tag_configure("active", foreground=C.INFO)
        self.tree.tag_configure("failed", foreground=C.DANGER)
        self.tree.tag_configure("ondrive", foreground="#8fe0ad")
        self.tree.tag_configure("bad", foreground=C.FAINT)
        self.tree.bind("<Button-1>", self._on_click, add="+")
        self.tree.bind("<Double-1>", self._on_double)
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.app.details.show(self.selected()))
        self.tree.bind("<space>", self._toggle_selected)
        self.tree.bind("<Return>", lambda e: self.app.primary_action(self.selected()))
        self.tree.bind("<Delete>", lambda e: self.app.delete_entries(self.selected()))
        self.tree.bind("<Button-3>", self._menu)
        self.empty = label(tcard, "", "body", C.MUTED, justify="center")

        self.app.details = DetailsPanel(body, app)
        self.app.details.grid(row=0, column=1, sticky="ns", padx=(12, 0))

        tb = card(self)
        tb.grid(row=3, column=0, sticky="ew", pady=(12, 0))
        inner = ctk.CTkFrame(tb, fg_color="transparent")
        inner.pack(fill="x", padx=14, pady=12)
        label(inner, "Copy to", "h3").pack(side="left", padx=(0, 10))
        self.drive_menu = ctk.CTkOptionMenu(inner, values=["No drives found"], width=270,
                                            height=32, font=F["body"], fg_color=C.CARD2,
                                            button_color=C.CARD2, button_hover_color=C.HOVER,
                                            dropdown_font=F["body"],
                                            command=lambda v: app.select_drive(v))
        self.drive_menu.pack(side="left")
        rb = btn(inner, "↻", app.refresh_drives, "ghost", width=34)
        rb.pack(side="left", padx=(4, 8))
        Tooltip(rb, "Refresh drives (they also refresh automatically when plugged in)")
        self.drive_info = label(inner, "", "small", C.MUTED)
        self.drive_info.pack(side="left")
        self.transfer_btn = btn(inner, "Copy to drive", app.transfer_ticked, "primary",
                                width=140)
        self.transfer_btn.pack(side="right")
        self.sel_info = label(inner, "", "small", C.MUTED)
        self.sel_info.pack(side="right", padx=12)

    def _set_filter(self, v):
        self.filter = v
        self.refresh()

    def _sort_by(self, col):
        cur, rev = self.sort
        self.sort = (col, not rev if cur == col else False)
        self.refresh()

    def visible_entries(self):
        q = self.search.get().strip().lower()
        out = []
        for e in self.app.entries.values():
            st = self.app.status_of(e)
            if q and q not in e.label.lower() and q not in str(e.path).lower() \
                    and q != (e.title_id or "").lower():
                continue
            if self.filter == "To extract" and not (e.kind in ("iso", "archive") and not e.done):
                continue
            if self.filter == "Ready" and not e.transferable:
                continue
            if self.filter == "On drive" and st[1] != "ondrive":
                continue
            out.append(e)
        col, rev = self.sort
        keyf = {
            "name": lambda e: e.label.lower(),
            "type": lambda e: (e.type_label, e.label.lower()),
            "status": lambda e: (self.app.status_of(e)[0], e.label.lower()),
            "size": lambda e: e.size,
            "where": lambda e: str(e.path.parent).lower(),
        }[col]
        out.sort(key=keyf, reverse=rev)
        return out

    def row_values(self, e):
        status, _ = self.app.status_of(e)
        tick = ("☑" if e.key in self.app.ticked else "☐") if e.transferable else ""
        try:
            where = str(e.path.parent.relative_to(self.app.games_dir()))
            where = "" if where == "." else where
        except ValueError:
            where = str(e.path.parent)
        name = e.label + (f"   [{e.title_id}]" if e.title_id and e.kind != "titleid" else "")
        return (tick, name, e.type_label, status, human(e.size) if e.size else "—", where)

    def refresh(self):
        sel = set(self.tree.selection())
        y = self.tree.yview()[0]
        self.tree.delete(*self.tree.get_children())
        self.rowmap = {}
        vis = self.visible_entries()
        for e in vis:
            self.tree.insert("", "end", iid=e.key, values=self.row_values(e),
                             tags=(self.app.status_of(e)[1],))
            self.rowmap[e.key] = e
        keep = [k for k in sel if k in self.rowmap]
        if keep:
            self.tree.selection_set(keep)
        self.tree.yview_moveto(y)
        col, rev = self.sort
        for c, t in (("name", "NAME"), ("type", "TYPE"), ("status", "STATUS"), ("size", "SIZE"),
                     ("where", "LOCATION")):
            self.tree.heading(c, text=t + ((" ▾" if rev else " ▴") if c == col else ""))
        if vis:
            self.empty.place_forget()
        else:
            if self.app.entries:
                msg = "Nothing matches this filter."
            else:
                msg = ("Your Games folder is empty.\n\nAdd your own disc backups (.iso), "
                       "extracted games, Title ID folders\nor .zip / .rar / .7z archives with "
                       "“+ Add files…”, or drop them into the folder.")
            self.empty.configure(text=msg)
            self.empty.place(relx=0.5, rely=0.45, anchor="center")
        self.update_summary()

    def update_row(self, key):
        e = self.rowmap.get(key)
        if e and self.tree.exists(key):
            self.tree.item(key, values=self.row_values(e), tags=(self.app.status_of(e)[1],))

    def update_summary(self):
        es = list(self.app.entries.values())
        pend = sum(1 for e in es if e.kind in ("iso", "archive") and not e.done)
        ready = [e for e in es if e.transferable]
        self.summary.configure(
            text=f"{len(es)} items  ·  {pend} to extract  ·  {len(ready)} ready to copy  ·  "
                 f"{human(sum(e.size for e in ready))} of games")
        ticked = [self.app.entries[k] for k in self.app.ticked if k in self.app.entries]
        self.sel_info.configure(text=f"{len(ticked)} ticked · {human(sum(e.size for e in ticked))}"
                                if ticked else "Tick games to copy")
        self.extract_all_btn.configure(state="normal" if pend else "disabled")

    def selected(self):
        return [self.rowmap[k] for k in self.tree.selection() if k in self.rowmap]

    def _on_click(self, e):
        if self.tree.identify_region(e.x, e.y) != "cell" or self.tree.identify_column(e.x) != "#1":
            return None
        key = self.tree.identify_row(e.y)
        ent = self.rowmap.get(key)
        if ent and ent.transferable:
            self.app.set_ticked([ent], ent.key not in self.app.ticked)
        return "break"

    def _toggle_selected(self, _=None):
        ents = [e for e in self.selected() if e.transferable]
        if ents:
            self.app.set_ticked(ents, not all(e.key in self.app.ticked for e in ents))
        return "break"

    def _toggle_all_visible(self):
        ents = [e for e in self.rowmap.values() if e.transferable]
        if ents:
            self.app.set_ticked(ents, not all(e.key in self.app.ticked for e in ents))

    def _on_double(self, e):
        if self.tree.identify_region(e.x, e.y) != "cell" or self.tree.identify_column(e.x) == "#1":
            return
        ent = self.rowmap.get(self.tree.identify_row(e.y))
        if ent:
            self.app.primary_action([ent])

    def _menu(self, e):
        key = self.tree.identify_row(e.y)
        if not key:
            return
        if key not in self.tree.selection():
            self.tree.selection_set(key)
        ents = self.selected()
        m = tk.Menu(self, tearoff=0, bg=C.CARD2, fg=C.TEXT, activebackground=C.ACCENT,
                    activeforeground="#fff", bd=0, font=F["tree"])
        ex = [x for x in ents if x.kind in ("iso", "archive")]
        tr = [x for x in ents if x.transferable]
        if ex:
            m.add_command(label="Extract", command=lambda: self.app.queue_extract(ex))
            m.add_command(label="Extract && copy to drive",
                          command=lambda: self.app.queue_extract(ex, then_transfer=True))
        if tr:
            m.add_command(label="Copy to drive", command=lambda: self.app.transfer(tr))
            m.add_command(label="Tick / untick", command=self._toggle_selected)
        if ex or tr:
            m.add_separator()
        m.add_command(label="Show in folder", command=lambda: reveal(ents[0].path))
        m.add_separator()
        m.add_command(label="Delete…", command=lambda: self.app.delete_entries(ents))
        try:
            m.tk_popup(e.x_root, e.y_root)
        finally:
            m.grab_release()


class DetailsPanel(ctk.CTkFrame):
    def __init__(self, master, app):
        super().__init__(master, fg_color=C.CARD, corner_radius=10, border_width=1,
                         border_color=C.BORDER, width=300)
        self.app = app
        self.grid_propagate(False)
        self.pack_propagate(False)
        self.inner = ctk.CTkFrame(self, fg_color="transparent")
        self.inner.pack(fill="both", expand=True, padx=16, pady=16)
        self.current = []
        self.show([])

    def _clear(self):
        for w in self.inner.winfo_children():
            w.destroy()

    def _row(self, k, v, color=C.TEXT):
        r = ctk.CTkFrame(self.inner, fg_color="transparent")
        r.pack(fill="x", pady=2)
        label(r, k, "small", C.FAINT, width=74, anchor="w").pack(side="left", anchor="n")
        label(r, v, "small", color, anchor="w", justify="left", wraplength=190).pack(
            side="left", fill="x", expand=True)

    def show(self, ents):
        self.current = ents
        self._clear()
        if not ents:
            label(self.inner, "Nothing selected", "h3", C.MUTED).pack(anchor="w")
            label(self.inner, "Select an item to see details and actions.\n\n"
                              "Tick games (☐) to choose what gets copied to the drive.\n\n"
                              "Double-click an ISO or archive to extract it.",
                  "small", C.FAINT, justify="left", wraplength=260).pack(anchor="w", pady=8)
            return
        if len(ents) > 1:
            label(self.inner, f"{len(ents)} items selected", "h2").pack(anchor="w")
            self._row("Total", human(sum(e.size for e in ents)))
            self._actions(ents)
            return
        e = ents[0]
        badge = ctk.CTkLabel(self.inner, text=f"  {e.type_label.upper()}  ", font=F["badge"],
                             fg_color=KIND_COLORS.get(e.kind, C.FAINT), corner_radius=5,
                             text_color="#101010", height=20)
        if e.kind == "game" and e.xbe:
            badge.configure(fg_color=C.TEAL)
        badge.pack(anchor="w")
        label(self.inner, e.label, "h2", wraplength=260, justify="left").pack(anchor="w",
                                                                           pady=(8, 10))
        status, tag = self.app.status_of(e)
        self._row("Status", status, {"failed": C.DANGER, "pending": C.WARN,
                                     "ondrive": C.ACCENT_HI, "active": C.INFO}.get(tag, C.TEXT))
        self._row("Size", human(e.size) if e.size else "—")
        if e.title_id:
            name = self.app.title_ids.get(e.title_id)
            self._row("Title ID", e.title_id + (f"  ({name})" if name and name != e.label else ""))
        self._row("File" if e.kind in ("iso", "archive") else "Folder", str(e.path))
        if e.dest:
            self._row("Extracted", str(e.dest))
        if e.transferable and self.app.drive:
            dst = destination_for(self.app.drive["root"], e, self.app.settings["drive_games_folder"])
            self._row("On drive", str(dst))
        if e.note:
            label(self.inner, e.note, "tiny", C.MUTED, wraplength=260, justify="left").pack(
                anchor="w", pady=(8, 0))
        err = self.app.failures.get(e.key)
        if err:
            label(self.inner, short(err, 300), "tiny", C.DANGER, wraplength=260,
                  justify="left").pack(anchor="w", pady=(8, 0))
        self._actions(ents)

    def _actions(self, ents):
        box = ctk.CTkFrame(self.inner, fg_color="transparent")
        box.pack(side="bottom", fill="x")
        ex = [e for e in ents if e.kind in ("iso", "archive")]
        tr = [e for e in ents if e.transferable]
        if ex:
            done = all(e.done for e in ex)
            btn(box, "Re-extract" if done else "Extract",
                lambda: self.app.queue_extract(ex, replace=done), "primary").pack(fill="x", pady=3)
            btn(box, "Extract & copy to drive",
                lambda: self.app.queue_extract(ex, then_transfer=True), "secondary").pack(
                fill="x", pady=3)
        if tr:
            btn(box, "Copy to drive", lambda: self.app.transfer(tr),
                "primary" if not ex else "secondary").pack(fill="x", pady=3)
        if len(ents) == 1:
            btn(box, "Show in folder", lambda: reveal(ents[0].path), "secondary").pack(
                fill="x", pady=3)
        btn(box, "Delete…", lambda: self.app.delete_entries(ents), "ghost",
            text_color=C.DANGER).pack(fill="x", pady=3)


class DownloadsPage(ctk.CTkScrollableFrame):
    def __init__(self, master, app):
        super().__init__(master, fg_color="transparent")
        self.app = app
        self._search_id = 0
        self.grid_columnconfigure((0, 1), weight=1, uniform="download_cards")

        head = ctk.CTkFrame(self, fg_color="transparent")
        head.pack(fill="x", pady=(0, 14))
        label(head, "Downloads", "h1").pack(anchor="w")
        label(head, "Find game files and manage large downloads.", "small", C.MUTED).pack(
            anchor="w", pady=(2, 0))

        top = ctk.CTkFrame(self, fg_color="transparent")
        top.pack(fill="x", pady=(0, 12))
        top.grid_columnconfigure((0, 1), weight=1, uniform="download_cards")

        archive = card(top)
        archive.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        label(archive, "Method 1", "h2").pack(anchor="w", padx=16, pady=(14, 1))
        label(archive, "Archive.org", "small", C.ACCENT_HI).pack(anchor="w", padx=16)
        label(archive, "Browse the Xbox 360 collection. Some downloads may require a free "
              "Archive.org account.", "body", C.MUTED, wraplength=360,
              justify="left").pack(anchor="w", padx=16, pady=(9, 12))
        archive_actions = ctk.CTkFrame(archive, fg_color="transparent")
        archive_actions.pack(anchor="w", padx=16, pady=(0, 14))
        btn(archive_actions, "Create account", lambda: webbrowser.open(
            "https://archive.org/signup"), "secondary").pack(side="left", padx=(0, 7))
        btn(archive_actions, "Browse collection", lambda: webbrowser.open(
            "https://r-roms.github.io/Microsoft/microsoft-xbox360"), "primary").pack(side="left")

        fdm = card(top)
        fdm.grid(row=0, column=1, sticky="nsew", padx=(6, 0))
        label(fdm, "Download manager", "h2").pack(anchor="w", padx=16, pady=(14, 1))
        label(fdm, "Free Download Manager", "small", C.ACCENT_HI).pack(anchor="w", padx=16)
        label(fdm, "FDM can resume supported transfers and handle large downloads. Install "
              "the desktop app, then enable its browser integration.", "body", C.MUTED,
              wraplength=360, justify="left").pack(anchor="w", padx=16, pady=(9, 12))
        fdm_actions = ctk.CTkFrame(fdm, fg_color="transparent")
        fdm_actions.pack(anchor="w", padx=16, pady=(0, 9))
        setup = BASE_DIR / "fdm-x64_setup.exe"
        btn(fdm_actions, "Run setup", lambda: self._run_fdm(setup), "primary").pack(
            side="left", padx=(0, 7))
        btn(fdm_actions, "FDM website", lambda: webbrowser.open(
            "https://www.freedownloadmanager.org/"), "secondary").pack(side="left")
        label(fdm, "Browser extensions", "h3").pack(anchor="w", padx=16, pady=(3, 5))
        ext = ctk.CTkFrame(fdm, fg_color="transparent")
        ext.pack(anchor="w", padx=16, pady=(0, 8))
        btn(ext, "Firefox", lambda: webbrowser.open(
            "https://addons.mozilla.org/en-GB/firefox/addon/free-download-manager-addon/"),
            "ghost", width=76).pack(side="left", padx=(0, 4))
        btn(ext, "Chrome", lambda: webbrowser.open(
            "https://chromewebstore.google.com/detail/free-download-manager/ahmpjcflkgiildlgicmcieglgoilbfdp"),
            "ghost", width=76).pack(side="left")
        label(fdm, "Other Chromium- or Firefox-based browsers may support these extensions. "
              "Keep FDM running and make sure the extension is enabled.", "tiny", C.FAINT,
              wraplength=360, justify="left").pack(anchor="w", padx=16, pady=(0, 14))

        search_card = card(self)
        search_card.pack(fill="x", pady=(0, 12))
        label(search_card, "Method 2 · Site search", "h2").pack(
            anchor="w", padx=16, pady=(14, 4))
        label(search_card, "Search configured sites with game_parse and open matching results "
              "in your browser.", "body", C.MUTED, wraplength=820,
              justify="left").pack(anchor="w", padx=16, pady=(0, 10))
        search_row = ctk.CTkFrame(search_card, fg_color="transparent")
        search_row.pack(fill="x", padx=16, pady=(0, 10))
        self.query = ctk.CTkEntry(search_row, placeholder_text="Enter a game name…", height=34,
                                  font=F["body"], fg_color=C.CARD2, border_color=C.BORDER)
        self.query.pack(side="left", fill="x", expand=True, padx=(0, 8))
        self.query.bind("<Return>", lambda _e: self.search())
        self.search_btn = btn(search_row, "Search", self.search, "primary", width=100)
        self.search_btn.pack(side="left")
        self.results = ctk.CTkFrame(search_card, fg_color="transparent")
        self.results.pack(fill="x", padx=16, pady=(0, 14))
        if game_parse is None:
            label(self.results, "Scraper unavailable: include game_parse.py and its "
                  "dependencies with the app.", "small", C.WARN,
                  wraplength=800, justify="left").pack(anchor="w")

        label(self, "When a download finishes, move the ISO or archive into your configured "
              "Games folder. X-Zip will detect it automatically.", "small", C.MUTED,
              wraplength=820, justify="left").pack(anchor="w", pady=(2, 18))

    def _run_fdm(self, path):
        if not path.exists():
            messagebox.showerror("Setup not found",
                                 "fdm-x64_setup.exe was not found next to X-Zip. "
                                 "Use the FDM website button to download it.", parent=self)
            return
        try:
            os.startfile(str(path))
        except Exception as e:
            messagebox.showerror("Could not start setup", str(e), parent=self)

    def search(self):
        query = self.query.get().strip()
        if not query:
            messagebox.showwarning("Search", "Enter a game name first.", parent=self)
            return
        if game_parse is None:
            messagebox.showerror("Scraper unavailable",
                                 "game_parse could not be imported. Check the app files.", parent=self)
            return
        sites_path = resource("sites.json")
        if not sites_path.exists():
            messagebox.showerror("Sites list missing",
                                 "sites.json was not found next to the app or in its bundled resources.",
                                 parent=self)
            return
        self._search_id += 1
        search_id = self._search_id
        for w in self.results.winfo_children():
            w.destroy()
        label(self.results, f"Searching for ‘{query}’…", "small", C.MUTED).pack(anchor="w")
        self.search_btn.configure(state="disabled", text="Searching…")
        threading.Thread(target=self._search_worker, args=(query, search_id, sites_path),
                         daemon=True, name="site-search").start()

    def _search_worker(self, query, search_id, sites_path):
        try:
            sites = game_parse.load_sites(str(sites_path))
            valid = [site for site in sites if any(
                word in site.get("name", "").lower() for word in ("rom", "game", "vimm", "gog"))]
            found = []
            with ThreadPoolExecutor(max_workers=10) as pool:
                futures = {pool.submit(game_parse.search_site, site, query): site
                           for site in valid}
                for future in as_completed(futures):
                    try:
                        site_name, links = future.result()
                        if links:
                            found.append((site_name, links))
                    except Exception:
                        continue
            self.app.post(lambda: self._show_results(found, query, None, search_id))
        except Exception as e:
            self.app.post(lambda err=str(e): self._show_results([], query, err, search_id))

    def _show_results(self, results, query, error, search_id):
        if search_id != self._search_id:
            return
        for w in self.results.winfo_children():
            w.destroy()
        self.search_btn.configure(state="normal", text="Search")
        if error:
            label(self.results, f"Search failed: {error}", "small", C.DANGER,
                  wraplength=800, justify="left").pack(anchor="w")
            return
        if not results:
            label(self.results, f"No results found for ‘{query}’.", "small", C.MUTED).pack(
                anchor="w")
            return
        count = sum(len(links) for _, links in results)
        label(self.results, f"{count} result(s) across {len(results)} site(s)",
              "small", C.MUTED).pack(anchor="w", pady=(0, 6))
        for site_name, links in results:
            group = ctk.CTkFrame(self.results, fg_color=C.CARD2, corner_radius=7)
            group.pack(fill="x", pady=4)
            label(group, site_name, "h3", C.ACCENT_HI).pack(anchor="w", padx=10, pady=(8, 3))
            for link in links:
                btn(group, str(link), lambda url=link: webbrowser.open(url), "ghost",
                    anchor="w", height=28).pack(fill="x", padx=6, pady=1)
            ctk.CTkFrame(group, height=5, fg_color="transparent").pack()


class ActivityPage(ctk.CTkFrame):
    def __init__(self, master, app):
        super().__init__(master, fg_color="transparent")
        self.app = app
        head = ctk.CTkFrame(self, fg_color="transparent")
        head.pack(fill="x", pady=(0, 12))
        label(head, "Activity", "h1").pack(side="left")
        btn(head, "Clear finished", self._clear, "ghost", width=120).pack(side="right")
        btn(head, "Cancel all", app.jobs.cancel_all, "secondary", width=100).pack(side="right",
                                                                                 padx=6)
        qc = card(self)
        qc.pack(fill="both", expand=True)
        cols = [("job", "TASK", 380, "w", True), ("state", "STATE", 110, "w", False),
                ("prog", "PROGRESS", 90, "e", False), ("time", "TIME", 80, "e", False)]
        frame, self.tree = make_tree(qc, cols, heights=8, selectmode="browse")
        frame.pack(fill="both", expand=True, padx=8, pady=8)
        self.tree.tag_configure("failed", foreground=C.DANGER)
        self.tree.tag_configure("done", foreground="#8fe0ad")
        self.tree.tag_configure("running", foreground=C.INFO)
        self.tree.tag_configure("cancelled", foreground=C.FAINT)
        self.tree.bind("<Delete>", lambda e: self._cancel_sel())
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._show_err())
        row = ctk.CTkFrame(qc, fg_color="transparent")
        row.pack(fill="x", padx=12, pady=(0, 10))
        btn(row, "Cancel selected", self._cancel_sel, "secondary", width=130).pack(side="left")
        self.err = label(row, "", "small", C.DANGER, wraplength=700, justify="left")
        self.err.pack(side="left", padx=12)

        lc = card(self)
        lc.pack(fill="both", expand=True, pady=(12, 0))
        lh = ctk.CTkFrame(lc, fg_color="transparent")
        lh.pack(fill="x", padx=14, pady=(10, 0))
        label(lh, "Log", "h3").pack(side="left")
        btn(lh, "Copy", self._copy_log, "ghost", width=60, height=26).pack(side="right")
        tf = tk.Frame(lc, bg=C.CARD)
        tf.pack(fill="both", expand=True, padx=10, pady=10)
        self.text = tk.Text(tf, bg="#121317", fg=C.MUTED, insertbackground=C.TEXT, relief="flat",
                            wrap="word", font=F["log"], padx=10, pady=8, height=10,
                            state="disabled", borderwidth=0, highlightthickness=0)
        sb = ttk.Scrollbar(tf, command=self.text.yview, style="XZ.Vertical.TScrollbar")
        self.text.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.text.pack(side="left", fill="both", expand=True)
        for tag, color in (("err", C.DANGER), ("ok", "#8fe0ad"), ("dim", C.FAINT),
                           ("head", C.TEXT), ("warn", C.WARN)):
            self.text.tag_configure(tag, foreground=color)

    def append(self, msg, tag=None):
        self.text.configure(state="normal")
        self.text.insert("end", time.strftime("%H:%M:%S  ") + msg + "\n", tag or ())
        if int(self.text.index("end-1c").split(".")[0]) > 5000:
            self.text.delete("1.0", "1000.0")
        self.text.see("end")
        self.text.configure(state="disabled")

    def _copy_log(self):
        self.clipboard_clear()
        self.clipboard_append(self.text.get("1.0", "end"))

    def _clear(self):
        self.app.jobs.clear_finished()
        self.refresh()

    def _cancel_sel(self):
        for iid in self.tree.selection():
            for j in self.app.jobs.jobs:
                if str(j.id) == iid:
                    j.cancel()

    def _show_err(self):
        for iid in self.tree.selection():
            for j in self.app.jobs.jobs:
                if str(j.id) == iid:
                    self.err.configure(text=short(j.error or "", 400))

    def refresh(self):
        existing = set(self.tree.get_children())
        ids = []
        for j in reversed(self.app.jobs.jobs):
            iid = str(j.id)
            ids.append(iid)
            prog = f"{int(j.progress * 100)}%" if j.state == "running" and j.progress is not None \
                else ("100%" if j.state == "done" else "")
            el = (j.ended or time.time()) - j.started if j.started else None
            vals = (j.title, j.state.capitalize(), prog, fmt_dur(el) if el is not None else "")
            if iid in existing:
                self.tree.item(iid, values=vals, tags=(j.state,))
            else:
                self.tree.insert("", "end", iid=iid, values=vals, tags=(j.state,))
        for iid in existing - set(ids):
            self.tree.delete(iid)
        for i, iid in enumerate(ids):
            if self.tree.index(iid) != i:
                self.tree.move(iid, "", i)


SETUP_STEPS = [
    {
        "title": "Before you start",
        "warn": "Read this before turning the console on.",
        "body": [
            "Bad Update is a software-only exploit: nothing is installed permanently, so the "
            "console boots normally every time and you run the exploit again after each restart.",
            "• Disconnect the internet: unplug Ethernet and delete saved Wi-Fi networks "
            "(Settings › System › Network Settings).",
            "• Never sign in to Xbox Live or use a Live-enabled profile while using Bad Update — "
            "that will almost certainly get the console banned. Use a local, offline profile.",
            "• Set the console language to English; other languages can interfere with the exploit.",
            "• You need a USB stick and Rock Band Blitz (the free trial works) or Tony Hawk's "
            "American Wasteland.",
        ],
    },
    {
        "title": "Update the console (offline)",
        "copy": "update",
        "body": [
            "Bad Update needs dashboard 2.0.17559 — the final Xbox 360 update. Update offline "
            "from USB, never over the internet.",
            "This copies the $SystemUpdate folder (place it next to X-Zip) to the root of the USB "
            "stick. Plug the stick into the console and switch it on; accept the update when "
            "prompted. If your console is already on 17559 you can skip this step.",
        ],
    },
    {
        "title": "Copy the exploit files",
        "copy": "exploit",
        "body": [
            "This copies the contents of the 'exploit' folder (place it next to X-Zip) to the "
            "root of the USB stick. For Rock Band Blitz the stick should then contain "
            "BadUpdatePayload, Content and name.txt.",
        ],
    },
    {
        "title": "Format on the console",
        "body": [
            "The Xbox 360 only reads FAT32 USB drives. If the copy failed or the console doesn't "
            "see the stick, let the console format it:",
            "1. Plug the stick into the Xbox 360.\n2. Settings › System › Storage.\n"
            "3. Select the drive (it may show as 'Unformatted') and choose Format — this erases "
            "everything on it.\n4. Plug it back into the PC and repeat the copy steps.",
            "Formatting on the console is the most reliable option for drives over 32 GB, which "
            "Windows won't format as FAT32 itself.",
        ],
    },
    {
        "title": "Run the exploit",
        "body": [
            "You do this every time the console is switched on.",
            "1. Switch on with the Bad Update stick as the only USB storage connected.\n"
            "2. Sign in to a local profile (or none), then start Rock Band Blitz.\n"
            "3. Press A at the title screen and choose USB storage if asked.\n"
            "4. Wait for “Running exploit”. If the music or the background animation freezes, "
            "the attempt failed — switch off, switch on and try again.",
            "It can take several attempts; Bad Update 1.2 and later succeed far more often than "
            "the first releases.",
        ],
    },
    {
        "title": "Save your keys",
        "body": [
            "When the exploit succeeds, XeUnshackle shows your console's CPU key and DVD key. "
            "Write them down or take a photo.",
            "Use XeUnshackle's on-screen options to save the key files — they are written to the "
            "BadUpdatePayload folder on the USB stick. Copy them to your PC and keep them safe; "
            "they're unique to your console.",
            "Exiting XeUnshackle continues to your dashboard (normally Aurora).",
        ],
    },
    {
        "title": "Back up the NAND",
        "body": [
            "A full NAND (flash) backup protects you from a permanent brick if something ever "
            "goes wrong.",
            "1. In Aurora, open the File Manager.\n2. On the USB stick, open apps and launch "
            "Simple 360 NAND Flasher.\n3. Choose the option to dump the NAND and wait until "
            "flashdmp.bin has been written to the stick.\n4. Exit, then copy flashdmp.bin to "
            "your PC together with your keys.",
        ],
    },
    {
        "title": "All set",
        "body": [
            "Your console is ready. Next:",
            "• Put your own game backups in the Games folder (Library › Add files).\n"
            "• Extract them, tick the games you want and press “Copy to drive”.\n"
            "• Follow the Aurora guide to add the Games and Content folders as scan paths.",
            "You can reopen this guide any time from the sidebar.",
        ],
    },
]


class SetupPage(ctk.CTkFrame):
    def __init__(self, master, app):
        super().__init__(master, fg_color="transparent")
        self.app = app
        self.step = 0
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(1, weight=1)
        label(self, "Console setup", "h1").grid(row=0, column=0, columnspan=2, sticky="w",
                                                pady=(0, 12))
        self.steplist = card(self, width=230)
        self.steplist.grid(row=1, column=0, sticky="ns", padx=(0, 12))
        self.steplist.pack_propagate(False)
        self.step_labels = []
        for i, s in enumerate(SETUP_STEPS):
            lb = ctk.CTkLabel(self.steplist, text=f"  {i + 1}.  {s['title']}", anchor="w",
                              font=F["small"], height=30, corner_radius=6, cursor="hand2")
            lb.pack(fill="x", padx=8, pady=(8 if i == 0 else 1, 0))
            lb.bind("<Button-1>", lambda e, i=i: self.go(i))
            self.step_labels.append(lb)
        self.content = card(self)
        self.content.grid(row=1, column=1, sticky="nsew")
        nav = ctk.CTkFrame(self, fg_color="transparent")
        nav.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(12, 0))
        self.prog = ctk.CTkProgressBar(nav, height=6, progress_color=C.ACCENT, fg_color=C.CARD2)
        self.prog.pack(side="left", fill="x", expand=True, padx=(0, 16))
        self.back = btn(nav, "Back", lambda: self.go(self.step - 1), "secondary", width=100)
        self.back.pack(side="left")
        self.next = btn(nav, "Next", self._next, "primary", width=120)
        self.next.pack(side="left", padx=(8, 0))
        self.skip = btn(nav, "Skip setup", self._finish, "ghost", width=100)
        self.skip.pack(side="left", padx=(8, 0))
        self.copy_status = {}
        self.go(0)

    def _next(self):
        if self.step >= len(SETUP_STEPS) - 1:
            self._finish()
        else:
            self.go(self.step + 1)

    def _finish(self):
        self.app.settings["setup_done"] = True
        self.app.settings.save()
        self.app.show_page("library")

    def go(self, i):
        self.step = max(0, min(len(SETUP_STEPS) - 1, i))
        for j, lb in enumerate(self.step_labels):
            lb.configure(fg_color=C.SELECT if j == self.step else "transparent",
                         text_color=C.TEXT if j == self.step else (C.MUTED if j < self.step
                                                                   else C.FAINT))
        self.prog.set((self.step + 1) / len(SETUP_STEPS))
        self.back.configure(state="normal" if self.step else "disabled")
        last = self.step == len(SETUP_STEPS) - 1
        self.next.configure(text="Finish" if last else "Next")
        self.skip.configure(text="" if last else "Skip setup",
                            state="disabled" if last else "normal")
        self._render()

    def _render(self):
        for w in self.content.winfo_children():
            w.destroy()
        s = SETUP_STEPS[self.step]
        box = ctk.CTkScrollableFrame(self.content, fg_color="transparent")
        box.pack(fill="both", expand=True, padx=10, pady=10)
        label(box, f"Step {self.step + 1} of {len(SETUP_STEPS)}", "small", C.FAINT).pack(
            anchor="w", padx=10, pady=(8, 0))
        label(box, s["title"], "h2").pack(anchor="w", padx=10, pady=(2, 10))
        if s.get("warn"):
            label(box, s["warn"], "h3", C.DANGER).pack(anchor="w", padx=10, pady=(0, 6))
        for para in s["body"]:
            label(box, para, "body", C.MUTED, wraplength=640, justify="left").pack(
                anchor="w", padx=10, pady=5)
        if s.get("copy"):
            self._copy_ui(box, s["copy"])

    def _copy_ui(self, box, mode):
        folder = "$SystemUpdate" if mode == "update" else "exploit"
        src = BASE_DIR / folder
        c = card(box, fg_color=C.CARD2)
        c.pack(fill="x", padx=10, pady=(14, 6))
        inner = ctk.CTkFrame(c, fg_color="transparent")
        inner.pack(fill="x", padx=14, pady=12)
        if src.is_dir():
            size = folder_size(src)
            info = f"✓  Found “{folder}” next to X-Zip  ({human(size)})"
            color = C.ACCENT_HI
            if mode == "exploit":
                names = {n.lower() for n in os.listdir(src)}
                missing = [n for n in ("BadUpdatePayload", "Content", "name.txt")
                           if n.lower() not in names]
                if missing:
                    info += f"\n⚠  Expected for Rock Band Blitz but missing: {', '.join(missing)}"
                    color = C.WARN
        else:
            info = f"✗  “{folder}” not found. Put it here:\n{BASE_DIR}"
            color = C.DANGER
        label(inner, info, "small", color, justify="left").pack(anchor="w")
        row = ctk.CTkFrame(inner, fg_color="transparent")
        row.pack(fill="x", pady=(10, 0))
        values = [drive_label(d) for d in self.app.drives] or ["No drives found"]
        var = ctk.StringVar(value=drive_label(self.app.drive) if self.app.drive else values[0])
        ctk.CTkOptionMenu(row, values=values, variable=var, width=280, height=32,
                          font=F["body"], fg_color=C.CARD, button_color=C.CARD,
                          button_hover_color=C.HOVER).pack(side="left")
        go = btn(row, "Copy to USB", lambda: self.app.setup_copy(mode, var.get(), self),
                 "primary", width=130)
        go.pack(side="left", padx=8)
        if not src.is_dir():
            go.configure(state="disabled")
            btn(row, "Open X-Zip folder", lambda: open_path(BASE_DIR), "ghost",
                width=140).pack(side="left")
        st = self.copy_status.get(mode)
        self.status_lbl = label(inner, st[0] if st else "", "small",
                                st[1] if st else C.MUTED, justify="left", wraplength=600)
        self.status_lbl.pack(anchor="w", pady=(8, 0))

    def set_copy_status(self, mode, text, color):
        self.copy_status[mode] = (text, color)
        if SETUP_STEPS[self.step].get("copy") == mode:
            try:
                self.status_lbl.configure(text=text, text_color=color)
            except Exception:
                pass


GUIDE = [
    ("What is Aurora?", [
        ("text", "Aurora is a homebrew dashboard for the Xbox 360. Once Bad Update has run, it "
                 "launches your extracted games, Games on Demand packages, homebrew and DLC from "
                 "USB or the internal drive. Point it at the folders X-Zip copies to:"),
    ]),
    ("Where X-Zip puts things on the drive", [
        ("text", "Extracted games (folders with default.xex):"),
        ("path", "Usb0:\\Games\\<game name>\\"),
        ("text", "Title ID folders (Games on Demand, title updates, DLC):"),
        ("path", "Usb0:\\Content\\0000000000000000\\<Title ID>\\"),
        ("text", "The folder name for extracted games can be changed in Settings."),
    ]),
    ("Add the scan paths", [
        ("text", "1. In Aurora press Start (or Back) to open Settings.\n"
                 "2. Go to Content › Manage Paths.\n"
                 "3. Choose Add, then Change Path and browse to the folder.\n"
                 "4. Highlight the folder and press Y to select it.\n"
                 "5. Set the scan depth, scroll down and Save, then choose Scan Now."),
    ]),
    ("Recommended paths", [
        ("text", "Extracted games — scan depth 2"),
        ("path", "Usb0:\\Games\\"),
        ("text", "Games on Demand & content on USB — scan depth 3"),
        ("path", "Usb0:\\Content\\0000000000000000\\"),
        ("text", "Games on Demand on the internal drive — scan depth 3"),
        ("path", "Hdd1:\\Content\\0000000000000000\\"),
        ("text", "Homebrew & apps — scan depth 2"),
        ("path", "Usb0:\\apps\\"),
    ]),
    ("Drive tips", [
        ("text", "• USB drives must be FAT32. FAT32 can't hold files over 4 GB; X-Zip checks this "
                 "and tells you which games need converting to Games on Demand format instead.\n"
                 "• Usb0 / Usb1 follow the order the drives were plugged in.\n"
                 "• The 42-character name limit you may read about applies to the console's "
                 "internal FATX drive, not to FAT32 USB drives."),
        ("warn", "Stay offline from Xbox Live while using Bad Update."),
    ]),
]


class GuidePage(ctk.CTkScrollableFrame):
    def __init__(self, master, app):
        super().__init__(master, fg_color="transparent")
        label(self, "Aurora guide", "h1").pack(anchor="w", pady=(0, 12))
        for title, blocks in GUIDE:
            c = card(self)
            c.pack(fill="x", pady=(0, 12))
            label(c, title, "h2").pack(anchor="w", padx=18, pady=(14, 6))
            for i, (kind, text) in enumerate(blocks):
                bottom = 16 if i == len(blocks) - 1 else 4
                if kind == "path":
                    pf = ctk.CTkFrame(c, fg_color="#0f1013", corner_radius=6)
                    pf.pack(fill="x", padx=18, pady=(3, bottom))
                    label(pf, text, "mono", C.ACCENT_HI).pack(anchor="w", padx=10, pady=6)
                else:
                    label(c, text, "h3" if kind == "warn" else "body",
                          C.DANGER if kind == "warn" else C.MUTED, wraplength=820,
                          justify="left").pack(anchor="w", padx=18, pady=(4, bottom))


class SettingsPage(ctk.CTkScrollableFrame):
    def __init__(self, master, app):
        super().__init__(master, fg_color="transparent")
        self.app = app
        s = app.settings
        label(self, "Settings", "h1").pack(anchor="w", pady=(0, 12))

        c = self._card("Folders & tools")
        self.games_entry = self._path_row(c, "Games folder", "games_dir", folder=True,
                                          on_change=app.on_games_dir_changed)
        self._path_row(c, "exiso.exe", "exiso_path",
                       placeholder=find_exiso({}) or "Not found — put exiso.exe next to X-Zip")
        self._path_row(c, "7-Zip / UnRAR", "extractor_path",
                       placeholder=find_extractor({}) or "Not found — install 7-Zip")
        r = ctk.CTkFrame(c, fg_color="transparent")
        r.pack(fill="x", padx=18, pady=(4, 14))
        btn(r, "Edit Title ID names (titleids.json)", app.edit_title_ids, "secondary",
            width=250).pack(side="left")
        btn(r, "consolemods.org Title ID list", lambda: webbrowser.open(
            "https://consolemods.org/wiki/Xbox_360:List_of_Every_Xbox_360_Title_ID"),
            "ghost", width=220).pack(side="left", padx=8)

        c = self._card("Extraction")
        self._switch(c, "skip_sysupdate", "Skip $SystemUpdate folders",
                     "Game discs carry a console update the game doesn't need. Skipping it "
                     "saves space.")
        self._switch(c, "auto_shorten", "Shorten long folder names automatically",
                     "exiso can't write paths over 260 characters. If a game's deepest file "
                     "would be too long, use a shorter folder name (e.g. drop the language list) "
                     "instead of failing.")
        self._switch(c, "chain_archives", "Extract ISOs found inside archives",
                     "After an archive is unpacked, queue any ISO inside it straight away.")
        self._switch(c, "flatten_archives", "Remove single wrapper folders from archives",
                     "If an archive just contains one folder, don't nest it inside another "
                     "folder of the same name.")
        self._switch(c, "delete_iso_after", "Delete the ISO after a successful extraction",
                     "Goes to the Recycle Bin when send2trash is installed.")
        self._switch(c, "delete_archive_after", "Delete archives after a successful extraction",
                     "Removes every part of multi-part archives.")

        c = self._card("Automation")
        self._switch(c, "watch_folder", "Watch the Games folder for changes",
                     "Rescan automatically when files are added, removed or renamed.",
                     on_change=lambda: app.update_watch())
        self._switch(c, "auto_extract", "Automatically extract new ISOs and archives",
                     "Waits until a file has stopped changing for 20 seconds (so downloads "
                     "and copies in progress are left alone), then queues it.",
                     on_change=lambda: app.auto_extract_check())

        c = self._card("Copying to the drive")
        r = ctk.CTkFrame(c, fg_color="transparent")
        r.pack(fill="x", padx=18, pady=6)
        label(r, "Games folder on the drive", "body", width=200, anchor="w").pack(side="left")
        self.dgf = ctk.CTkEntry(r, width=200, height=30, font=F["body"], fg_color=C.CARD2,
                                border_color=C.BORDER)
        self.dgf.insert(0, s["drive_games_folder"])
        self.dgf.pack(side="left")
        self.dgf.bind("<FocusOut>", self._save_dgf)
        self.dgf.bind("<Return>", self._save_dgf)
        self._switch(c, "eject_after", "Safely eject the drive when copying finishes",
                     "Windows only. Skipped while more copies to that drive are queued.")

        c = self._card("Console setup")
        r = ctk.CTkFrame(c, fg_color="transparent")
        r.pack(fill="x", padx=18, pady=(4, 14))
        btn(r, "Open the console setup guide", lambda: app.show_page("setup"), "secondary",
            width=240).pack(side="left")
        label(self, f"{APP_NAME} {APP_VERSION}  ·  settings file: {SETTINGS_FILE}", "tiny",
              C.FAINT).pack(anchor="w", pady=(4, 20))

    def _card(self, title):
        c = card(self)
        c.pack(fill="x", pady=(0, 12))
        label(c, title, "h2").pack(anchor="w", padx=18, pady=(14, 8))
        return c

    def _switch(self, parent, key, text, sub="", on_change=None):
        r = ctk.CTkFrame(parent, fg_color="transparent")
        r.pack(fill="x", padx=18, pady=(2, 8))
        var = ctk.BooleanVar(value=bool(self.app.settings[key]))

        def changed():
            self.app.settings[key] = bool(var.get())
            self.app.settings.save()
            if on_change:
                on_change()

        ctk.CTkSwitch(r, text=text, variable=var, command=changed, font=F["body"],
                      progress_color=C.ACCENT, text_color=C.TEXT).pack(anchor="w")
        if sub:
            label(r, sub, "tiny", C.FAINT, wraplength=760, justify="left").pack(anchor="w",
                                                                               padx=(50, 0))

    def _path_row(self, parent, title, key, folder=False, placeholder="", on_change=None):
        r = ctk.CTkFrame(parent, fg_color="transparent")
        r.pack(fill="x", padx=18, pady=5)
        label(r, title, "body", width=130, anchor="w").pack(side="left")
        ent = ctk.CTkEntry(r, height=30, font=F["body"], fg_color=C.CARD2, border_color=C.BORDER,
                           placeholder_text=placeholder)
        if self.app.settings[key]:
            ent.insert(0, self.app.settings[key])
        ent.pack(side="left", fill="x", expand=True)

        def commit(_=None):
            v = ent.get().strip().strip('"')
            if v != self.app.settings[key]:
                self.app.settings[key] = v
                self.app.settings.save()
                if on_change:
                    on_change()

        def browse():
            v = filedialog.askdirectory(parent=self) if folder else \
                filedialog.askopenfilename(parent=self)
            if v:
                ent.delete(0, "end")
                ent.insert(0, os.path.normpath(v))
                commit()

        ent.bind("<FocusOut>", commit)
        ent.bind("<Return>", commit)
        btn(r, "Browse", browse, "secondary", width=80).pack(side="left", padx=(6, 0))
        return ent

    def _save_dgf(self, _=None):
        v = re.sub(r'[\\/:*?"<>|]', "", self.dgf.get()).strip() or "Games"
        if v != self.app.settings["drive_games_folder"]:
            self.app.settings["drive_games_folder"] = v
            self.app.settings.save()
            self.app.refresh_presence()


class App(ctk.CTk):
    def __init__(self):
        ctk.set_appearance_mode("dark")
        super().__init__(fg_color=C.BG)
        self.settings = Settings()
        init_fonts(self)
        style_ttk(self)
        self.title("X-Zip  |  Xbox 360 Game Manager")
        self.minsize(1100, 700)
        geo = re.match(r"^(\d+)x(\d+)", self.settings.get("window") or "")
        self.geometry(f"{geo.group(1)}x{geo.group(2)}" if geo else "1280x800")
        try:
            ico = resource("xzip.ico")
            if IS_WIN and ico.exists():
                self.iconbitmap(str(ico))
        except tk.TclError:
            pass

        self.title_ids = load_title_ids()
        self.uiq = queue.Queue()
        self.entries: dict[str, Entry] = {}
        self.ticked: set[str] = set()
        self.known: set[str] = set()
        self.failures: dict[str, str] = {}
        self.presence: dict[str, str] = {}
        self.drives = []
        self.drive = None
        self.details = None
        self._scanning = False
        self._rescan_again = False
        self._closing = False
        self._last_sig = None
        self._drive_sig = None
        self._auto_timer = None
        self.games_dir().mkdir(parents=True, exist_ok=True)

        self.jobs = JobManager(self.post, lambda m, t=None: self.post(lambda: self.log(m, t)))
        self._build()
        self.refresh_drives(initial=True)
        self.show_page("library" if self.settings["setup_done"] else "setup")
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.report_callback_exception = self._tk_error
        self.bind_all("<F5>", lambda e: self.rescan())
        self.bind_all("<Control-f>", lambda e: (self.show_page("library"),
                                                self.lib.search.focus_set()))
        self._pump()
        self._tick()

        def startup():
            try:
                gone = cleanup_stale(self.games_dir())
            except Exception as e:
                gone = []
                log_console("cleanup", e)
            if gone:
                self.post(lambda: self.log(f"Removed {len(gone)} leftover temporary item(s) "
                                           "from an interrupted run.", "dim"))
            self.post(self.rescan)
        threading.Thread(target=startup, daemon=True, name="startup").start()
        threading.Thread(target=self._watcher, daemon=True, name="watcher").start()
        self.log(f"{APP_NAME} {APP_VERSION} started. Games folder: {self.games_dir()}", "dim")
        if not find_exiso(self.settings):
            self.log("exiso.exe not found — ISO extraction is unavailable until you put it next "
                     f"to X-Zip ({BASE_DIR}) or choose it in Settings.", "warn")

    def _build(self):
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)
        side = ctk.CTkFrame(self, fg_color=C.SIDEBAR, corner_radius=0, width=210)
        side.grid(row=0, column=0, rowspan=2, sticky="ns")
        side.pack_propagate(False)
        logo = ctk.CTkFrame(side, fg_color="transparent")
        logo.pack(fill="x", padx=18, pady=(22, 26))
        ctk.CTkLabel(logo, text="X", width=34, height=34, corner_radius=8, fg_color=C.ACCENT,
                     font=ctk.CTkFont(F["family"], 18, "bold"), text_color="#fff").pack(side="left")
        tb = ctk.CTkFrame(logo, fg_color="transparent")
        tb.pack(side="left", padx=10)
        label(tb, "X-Zip", "h2").pack(anchor="w")
        label(tb, "Game manager", "tiny", C.FAINT, anchor="w").pack(anchor="w")
        self.nav = {}
        for key, text in (("library", "Library"), ("downloads", "Downloads"),
                          ("activity", "Activity"), ("setup", "Console setup"),
                          ("guide", "Aurora guide"), ("settings", "Settings")):
            b = ctk.CTkButton(side, text=text, anchor="w", height=38, corner_radius=8,
                              font=F["nav"], fg_color="transparent", hover_color=C.HOVER,
                              text_color=C.MUTED, command=lambda k=key: self.show_page(k))
            b.pack(fill="x", padx=12, pady=2)
            self.nav[key] = b
        self.tools_lbl = label(side, "", "tiny", C.FAINT, justify="left", wraplength=180)
        self.tools_lbl.pack(side="bottom", anchor="w", padx=18, pady=16)
        self._update_tools_label()

        self.main = ctk.CTkFrame(self, fg_color="transparent")
        self.main.grid(row=0, column=1, sticky="nsew", padx=22, pady=(20, 10))
        self.main.grid_columnconfigure(0, weight=1)
        self.main.grid_rowconfigure(0, weight=1)
        self.lib = LibraryPage(self.main, self)
        self.pages = {"library": self.lib, "downloads": DownloadsPage(self.main, self),
                      "activity": ActivityPage(self.main, self),
                      "setup": SetupPage(self.main, self), "guide": GuidePage(self.main, self),
                      "settings": SettingsPage(self.main, self)}
        self._build_activity_bar()

    def _build_activity_bar(self):
        bar = ctk.CTkFrame(self, fg_color=C.CARD, corner_radius=0, height=58, border_width=0)
        bar.grid(row=1, column=1, sticky="ew")
        bar.grid_propagate(False)
        bar.grid_columnconfigure(1, weight=1)
        left = ctk.CTkFrame(bar, fg_color="transparent")
        left.grid(row=0, column=0, sticky="w", padx=(22, 12), pady=8)
        self.act_title = label(left, "Ready", "h3", anchor="w", width=360)
        self.act_title.pack(anchor="w")
        self.act_detail = label(left, "", "tiny", C.FAINT, anchor="w", width=360)
        self.act_detail.pack(anchor="w")
        self.act_bar = ctk.CTkProgressBar(bar, height=8, progress_color=C.ACCENT,
                                          fg_color=C.CARD2)
        self.act_bar.grid(row=0, column=1, sticky="ew", padx=12)
        self.act_bar.set(0)
        right = ctk.CTkFrame(bar, fg_color="transparent")
        right.grid(row=0, column=2, sticky="e", padx=(12, 22))
        self.act_pct = label(right, "", "small", C.MUTED, width=190, anchor="e")
        self.act_pct.pack(side="left")
        self.act_queue = btn(right, "", lambda: self.show_page("activity"), "ghost", width=90,
                             height=28, font=F["small"])
        self.act_queue.pack(side="left", padx=6)
        self.act_cancel = btn(right, "Cancel", self._cancel_current, "secondary", width=80,
                              height=28, font=F["small"])
        self.act_cancel.pack(side="left")

    def show_page(self, key):
        for k, p in self.pages.items():
            if k == key:
                p.grid(row=0, column=0, sticky="nsew")
            else:
                p.grid_forget()
        for k, b in self.nav.items():
            b.configure(fg_color=C.SELECT if k == key else "transparent",
                        text_color=C.TEXT if k == key else C.MUTED)
        if key == "activity":
            self.pages["activity"].refresh()
        if key == "setup":
            self.pages["setup"].go(self.pages["setup"].step)

    def _update_tools_label(self):
        ex = find_exiso(self.settings)
        ar = find_extractor(self.settings)
        self.tools_lbl.configure(
            text=f"{'●' if ex else '○'} exiso {'ready' if ex else 'missing'}\n"
                 f"{'●' if ar else '○'} 7-Zip/UnRAR {'ready' if ar else 'missing'}",
            text_color=C.FAINT if ex and ar else C.WARN)

    def post(self, fn):
        self.uiq.put(fn)

    def _pump(self):
        try:
            for _ in range(200):
                fn = self.uiq.get_nowait()
                try:
                    fn()
                except Exception:
                    traceback.print_exc()
        except queue.Empty:
            pass
        if not self._closing:
            self.after(40, self._pump)

    def _tk_error(self, exc, val, tb):
        traceback.print_exception(exc, val, tb)
        self.log(f"Unexpected error: {val}", "err")

    def log(self, msg, tag=None):
        self.pages["activity"].append(msg, tag)

    def games_dir(self) -> Path:
        return self.settings.games_dir

    def _tick(self):
        j = self.jobs.current
        pend = len(self.jobs.pending())
        if j:
            self.act_title.configure(text=short(j.title, 48))
            self.act_detail.configure(text=short(j.detail, 64))
            if j.progress is None:
                if self.act_bar.cget("mode") != "indeterminate":
                    self.act_bar.configure(mode="indeterminate")
                    self.act_bar.start()
            else:
                if self.act_bar.cget("mode") != "determinate":
                    self.act_bar.stop()
                    self.act_bar.configure(mode="determinate")
                self.act_bar.set(j.progress)
            bits = []
            if j.progress is not None:
                bits.append(f"{int(j.progress * 100)}%")
            if j.speed and j.kind in ("transfer", "copy", "extract-iso", "extract-archive") \
                    and j.progress is not None and j.speed > 1024:
                bits.append(f"{human(j.speed)}/s")
            if j.eta:
                bits.append(f"{fmt_dur(j.eta)} left")
            self.act_pct.configure(text="  ·  ".join(bits))
            self.act_cancel.configure(state="normal")
            if j.key:
                self.lib.update_row(j.key)
        else:
            if self.act_bar.cget("mode") == "indeterminate":
                self.act_bar.stop()
                self.act_bar.configure(mode="determinate")
            self.act_pct.configure(text="")
            self.act_cancel.configure(state="disabled")
        self.act_queue.configure(text=f"+{pend} queued" if pend else "Activity")
        if self.pages["activity"].winfo_ismapped():
            self.pages["activity"].refresh()
        if not self._closing:
            self.after(150, self._tick)

    def set_idle_status(self, title, detail="", progress=None):
        if not self.jobs.current:
            self.act_title.configure(text=short(title, 48))
            self.act_detail.configure(text=short(detail, 64))
            if progress is not None:
                self.act_bar.set(progress)

    def _cancel_current(self):
        j = self.jobs.current
        if j:
            j.cancel()

    def _watcher(self):
        n = 0
        while not self._closing:
            time.sleep(1.5)
            n += 1
            try:
                ds = drive_signature()
                if ds != self._drive_sig:
                    self._drive_sig = ds
                    self.post(self.refresh_drives)
                elif n % 8 == 0 and self.drive:
                    self.post(self._update_drive_info)
                if self.settings["watch_folder"] and n % 2 == 0:
                    sig = tree_signature(self.games_dir())
                    if self._last_sig is not None and sig != self._last_sig:
                        self.post(self.rescan)
                    self._last_sig = sig
            except Exception as e:
                log_console("watcher", e)

    def update_watch(self):
        self._last_sig = None

    def rescan(self):
        if self._scanning:
            self._rescan_again = True
            return
        self._scanning = True
        self.title_ids = load_title_ids()
        root, extracted = self.games_dir(), dict(self.settings["extracted"])
        title_ids = dict(self.title_ids)

        def work():
            try:
                ents = scan_library(root, title_ids, extracted)
                err = None
            except Exception as e:
                traceback.print_exc()
                ents, err = [], str(e)
            self.post(lambda: self._scanned(ents, err))

        threading.Thread(target=work, daemon=True, name="scan").start()

    def _scanned(self, ents, err):
        self._scanning = False
        if err:
            self.log(f"Scan failed: {err}", "err")
        new = {e.key: e for e in ents}
        for k, e in new.items():
            if k not in self.known and e.transferable and not e.weak:
                self.ticked.add(k)
            self.known.add(k)
        self.ticked &= set(new)
        self.entries = new
        self.lib.refresh()
        if self.details:
            sel = self.lib.selected()
            self.details.show(sel)
        self.refresh_presence()
        self.auto_extract_check()
        if self._rescan_again:
            self._rescan_again = False
            self.rescan()

    def on_games_dir_changed(self):
        self.games_dir().mkdir(parents=True, exist_ok=True)
        self.known.clear()
        self.update_watch()
        self.log(f"Games folder changed to {self.games_dir()}", "dim")
        self.rescan()

    def status_of(self, e):
        j = self.jobs.find(e.key)
        if j:
            if j.state == "queued":
                return "Queued", "active"
            pct = f" {int(j.progress * 100)}%" if j.progress is not None else "…"
            verb = "Copying" if j.kind == "transfer" else "Extracting"
            return verb + pct, "active"
        if e.key in self.failures:
            return "Failed", "failed"
        if e.kind in ("iso", "archive"):
            if e.kind == "iso" and not e.valid:
                return "Not an Xbox disc?", "bad"
            return ("Extracted", "") if e.done else ("Needs extracting", "pending")
        p = self.presence.get(e.key)
        if p == "full":
            return "On drive", "ondrive"
        if p == "partial":
            return "Partly on drive", ""
        return ("Ready", "weak" if e.weak else "")

    def set_ticked(self, ents, value):
        for e in ents:
            if e.transferable:
                (self.ticked.add if value else self.ticked.discard)(e.key)
                self.lib.update_row(e.key)
        self.lib.update_summary()

    def refresh_drives(self, initial=False):
        old = {d["root"] for d in self.drives}
        try:
            self.drives = list_drives()
        except Exception as e:
            log_console("drives", e)
            self.drives = []
        labels = [drive_label(d) for d in self.drives] + ["Choose folder…"]
        self.lib.drive_menu.configure(values=labels)
        added = [d for d in self.drives if d["root"] not in old]
        want = self.drive["root"] if self.drive else self.settings["last_drive"]
        pick = next((d for d in self.drives if d["root"] == want), None)
        if not initial and added and added[0]["kind"] == "USB":
            self.log(f"Drive connected: {drive_label(added[0])}", "dim")
            if not pick or pick["system"]:
                pick = added[0]
        if pick is None and self.drive and self.drive.get("custom"):
            pick = self.drive
        if pick is None:
            pick = next((d for d in self.drives if d["kind"] == "USB"), None)
        if self.drive and self.drive["root"] not in {d["root"] for d in self.drives} \
                and not self.drive.get("custom"):
            self.log(f"Drive removed: {self.drive['root']}", "dim")
        self._set_drive(pick)

    def _set_drive(self, d):
        changed = (d or {}).get("root") != (self.drive or {}).get("root")
        self.drive = d
        if d:
            self.lib.drive_menu.set(drive_label(d))
            self.settings["last_drive"] = d["root"]
        else:
            self.lib.drive_menu.set("No drive selected")
        self._update_drive_info()
        if changed:
            self.refresh_presence()
            if self.details:
                self.details.show(self.lib.selected())

    def select_drive(self, value):
        if value == "Choose folder…":
            p = filedialog.askdirectory(parent=self, title="Copy games to this folder or drive")
            if p:
                try:
                    du = shutil.disk_usage(p)
                    self._set_drive({"root": os.path.normpath(p), "label": "folder", "fs": "",
                                     "kind": "Folder", "free": du.free, "total": du.total,
                                     "system": False, "custom": True})
                except OSError as e:
                    messagebox.showerror(APP_NAME, str(e), parent=self)
            else:
                self._set_drive(self.drive)
            return
        d = next((d for d in self.drives if drive_label(d) == value), None)
        self._set_drive(d)
        self.settings.save()

    def _update_drive_info(self):
        d = self.drive
        if not d:
            self.lib.drive_info.configure(text="Plug in a USB drive", text_color=C.FAINT)
            self.lib.transfer_btn.configure(state="disabled")
            return
        try:
            du = shutil.disk_usage(d["root"])
            d["free"], d["total"] = du.free, du.total
        except OSError:
            pass
        text = f"{human(d['free'])} free of {human(d['total'])}"
        color = C.MUTED
        if d.get("custom"):
            pass
        elif d["fs"] and not d["fs"].upper().startswith("FAT"):
            text += f"  ·  ⚠ {d['fs']} — the Xbox 360 only reads FAT32"
            color = C.WARN
        elif d["system"]:
            text += "  ·  ⚠ this is your system drive"
            color = C.WARN
        self.lib.drive_info.configure(text=text, text_color=color)
        self.lib.transfer_btn.configure(state="normal")

    def refresh_presence(self):
        d = self.drive
        if not d:
            self.presence = {}
            self.lib.refresh()
            return
        ents = [e for e in self.entries.values() if e.transferable]
        gf = self.settings["drive_games_folder"]

        def work():
            try:
                pres = presence_on_drive(d["root"], ents, gf)
            except Exception:
                pres = {}
            self.post(lambda: self._presence_done(d, pres))

        threading.Thread(target=work, daemon=True, name="presence").start()

    def _presence_done(self, d, pres):
        if self.drive is not d:
            return
        self.presence = pres
        for k in list(self.lib.rowmap):
            self.lib.update_row(k)

    def queue_extract(self, ents, replace=False, then_transfer=False, auto=False):
        ents = sorted(ents, key=lambda e: e.kind != "archive")
        exiso = find_exiso(self.settings)
        tool = find_extractor(self.settings)
        if then_transfer and not self._drive_ready():
            return
        if any(e.kind == "iso" for e in ents) and not exiso:
            messagebox.showerror(APP_NAME, "exiso.exe was not found.\n\nPut exiso.exe next to "
                                 f"X-Zip:\n{BASE_DIR}\n\nor choose it in Settings.", parent=self)
            ents = [e for e in ents if e.kind != "iso"]
        if replace and not auto and any(e.done for e in ents):
            names = "\n".join(f"• {e.dest.name if e.dest else e.label}" for e in ents if e.done)
            if not messagebox.askyesno(APP_NAME, "Replace these previous extractions?\n\n"
                                       f"{names}\n\nThe old folders are only removed after the "
                                       "new extraction succeeded.", parent=self):
                return
        for e in ents:
            if self.jobs.find(e.key):
                continue
            self.failures.pop(e.key, None)
            if e.kind == "iso":
                self._queue_iso(e, exiso, replace, then_transfer)
            elif e.kind == "archive":
                self._queue_archive(e, tool, replace, then_transfer)
        self.lib.refresh()

    def _queue_iso(self, e, exiso, replace, then_transfer):
        s = dict(self.settings)
        final = e.dest if (replace and e.dest) else e.path.parent / e.path.stem

        def fn(job):
            return extract_iso(job, exiso, e.path, Path(final), skip_sys=s["skip_sysupdate"],
                               auto_shorten=s["auto_shorten"], replace=replace)

        def done(job):
            self._extracted(e, job, s["delete_iso_after"], then_transfer)

        self.jobs.add(Job("extract-iso", f"Extract {e.path.name}", fn, key=e.key, on_done=done))

    def _queue_archive(self, e, tool, replace, then_transfer):
        s = dict(self.settings)
        final = e.dest if (replace and e.dest) else e.path.parent / archive_stem(e.path.name)

        def fn(job):
            return extract_archive(job, e.path, Path(final), tool,
                                   flatten=s["flatten_archives"], replace=replace)

        def done(job):
            self._extracted(e, job, s["delete_archive_after"], then_transfer)

        self.jobs.add(Job("extract-archive", f"Extract {e.path.name}", fn, key=e.key,
                          on_done=done))

    def _extracted(self, e, job, delete_after, then_transfer):
        if job.state == "failed":
            self.failures[e.key] = job.error
            self.set_idle_status(f"Extraction failed: {e.label}", short(job.error, 80))
            self.rescan()
            return
        if job.state != "done":
            self.rescan()
            return
        dest = Path(job.result)
        self.settings["extracted"][e.key] = str(dest)
        self.settings.save()
        self.set_idle_status(f"Extracted {e.label}", str(dest), 1.0)
        if delete_after:
            try:
                for v in (e.volumes or [e.path]):
                    remove_path(v, to_trash=True)
                self.log(f"Deleted {e.path.name} after extraction.", "dim")
            except Exception as ex:
                self.log(f"Couldn't delete {e.path.name}: {ex}", "warn")
        isos = []
        if e.kind == "archive" and (self.settings["chain_archives"] or then_transfer):
            for root, _, files in os.walk(dest):
                isos += [Path(root) / f for f in files if f.lower().endswith(".iso")]
        if isos:
            exiso = find_exiso(self.settings)
            if not exiso:
                self.log("The archive contains ISOs but exiso.exe is missing.", "warn")
            for p in isos:
                ent = Entry("iso", p, p.stem)
                self._queue_iso(ent, exiso, False, then_transfer)
        elif then_transfer:
            game = Entry("game", dest, dest.name)
            targets = [game]
            if e.kind == "archive" and not any(n.lower() in GAME_MARKERS for n in os.listdir(dest)):
                found = [x for x in scan_library(dest, self.title_ids, {}) if x.transferable]
                targets = found or targets
            self.transfer(targets, confirm=False)
        self.rescan()

    def extract_all(self):
        pend = [e for e in self.entries.values()
                if e.kind in ("iso", "archive") and not e.done and (e.kind != "iso" or e.valid)]
        if pend:
            self.queue_extract(pend)
            self.log(f"Queued {len(pend)} extraction(s).", "dim")

    def auto_extract_check(self):
        if self._auto_timer:
            self.after_cancel(self._auto_timer)
            self._auto_timer = None
        if not self.settings["auto_extract"]:
            return
        now = time.time()
        waiting, go = False, []
        for e in self.entries.values():
            if e.kind not in ("iso", "archive") or e.done or e.key in self.failures \
                    or self.jobs.find(e.key) or (e.kind == "iso" and not e.valid):
                continue
            if now - e.mtime >= 20 and e.size > 0:
                go.append(e)
            else:
                waiting = True
        if go:
            self.log(f"Auto-extract: queued {len(go)} new item(s).", "dim")
            self.queue_extract(go, auto=True)
        if waiting:
            self._auto_timer = self.after(10000, self.rescan)

    def primary_action(self, ents):
        if not ents:
            return
        e = ents[0]
        if e.kind in ("iso", "archive"):
            if e.done:
                reveal(e.dest or e.path)
            else:
                self.queue_extract(ents)
        else:
            open_path(e.path)

    def _drive_ready(self):
        if not self.drive:
            messagebox.showinfo(APP_NAME, "Plug in a USB drive or choose a destination folder "
                                "first (Library › Copy to).", parent=self)
            return False
        return True

    def transfer_ticked(self):
        ents = [self.entries[k] for k in self.ticked if k in self.entries]
        if not ents:
            messagebox.showinfo(APP_NAME, "Tick the games you want to copy (click ☐ in the first "
                                "column, or press Space).", parent=self)
            return
        self.transfer(ents)

    def transfer(self, ents, confirm=True):
        if not self._drive_ready():
            return
        d = self.drive
        ents = [e for e in ents if e.transferable and not self.jobs.find(e.key)]
        if not ents:
            return
        if confirm:
            warn = []
            if d.get("fs") and not d["fs"].upper().startswith("FAT") and not d.get("custom"):
                warn.append(f"{d['root']} is formatted {d['fs']}. The Xbox 360 only reads FAT32 "
                            "USB drives — format it on the console (Settings › System › Storage).")
            if d.get("system"):
                warn.append(f"{d['root']} is your system drive.")
            need = sum(e.size for e in ents if self.presence.get(e.key) != "full")
            if need > d.get("free", 0):
                warn.append(f"The selection needs up to {human(need)} but only "
                            f"{human(d['free'])} is free (games already on the drive are "
                            "skipped, so it may still fit).")
            if warn and not messagebox.askyesno(APP_NAME, "\n\n".join(warn) + "\n\nCopy anyway?",
                                                parent=self, icon="warning"):
                return
        gf = self.settings["drive_games_folder"]
        for e in ents:
            src = e.path
            dst = destination_for(d["root"], e, gf)
            if e.kind == "game" and src.is_dir():
                content_dir = next((p for p in src.iterdir()
                                    if p.is_dir() and p.name.casefold() == "content"), None)
                if content_dir is not None:
                    src = content_dir
                    dst = Path(d["root"]) / "Content"
                    self.log(f"{e.label}: copying its Content folder to the drive root.", "dim")
            pairs = [(e.label, str(src), str(dst))]

            def fn(job, pairs=pairs, fs=d.get("fs", "")):
                return copy_trees(job, pairs, fs, check_fat32=not d.get("custom"))

            self.jobs.add(Job("transfer", f"Copy {e.label} → {d['root']}", fn, key=e.key,
                              on_done=lambda job, e=e, d=d: self._transferred(e, d, job)))
        self.lib.refresh()

    def _transferred(self, e, d, job):
        if job.state == "done":
            r = job.result
            if r["skipped_items"]:
                self.failures[e.key] = ("Contains files over 4 GB, which FAT32 can't store. "
                                        "Convert this game to Games on Demand format.")
                self.set_idle_status(f"Skipped {e.label}", "file over 4 GB — see Activity")
            else:
                self.failures.pop(e.key, None)
                msg = f"{r['copied']} files, {human(r['bytes'])}"
                if r["unchanged"]:
                    msg += f"  ·  {r['unchanged']} already up to date"
                self.set_idle_status(f"Copied {e.label}", msg, 1.0)
        elif job.state == "failed":
            self.failures[e.key] = job.error
            self.set_idle_status(f"Copy failed: {e.label}", short(job.error, 80))
        self.refresh_presence()
        self._update_drive_info()
        more = any(j.kind == "transfer" and j.state in ("queued", "running")
                   for j in self.jobs.jobs)
        if not more and self.settings["eject_after"] and IS_WIN and not d.get("custom") \
                and job.state == "done":
            def ej():
                ok = eject_drive(d["root"])
                self.post(lambda: self.log(
                    f"{'Ejected' if ok else 'Could not eject'} {d['root']}.",
                    "ok" if ok else "warn"))
            threading.Thread(target=ej, daemon=True).start()

    def setup_copy(self, mode, drive_value, page):
        d = next((x for x in self.drives if drive_label(x) == drive_value), None)
        if not d:
            messagebox.showinfo(APP_NAME, "Plug in a USB drive first.", parent=self)
            return
        folder = "$SystemUpdate" if mode == "update" else "exploit"
        src = BASE_DIR / folder
        dst = Path(d["root"]) / folder if mode == "update" else Path(d["root"])
        page.set_copy_status(mode, f"Copying to {d['root']}…", C.MUTED)

        def fn(job):
            return copy_trees(job, [(folder, str(src), str(dst))], d.get("fs", ""))

        def done(job):
            if job.state == "done":
                page.set_copy_status(mode, f"✓  Copied to {d['root']} "
                                           f"({job.result['copied']} files).", C.ACCENT_HI)
            elif job.state == "failed":
                page.set_copy_status(mode, f"✗  {job.error}\nIf this keeps failing, format the "
                                           "stick on the console (next step).", C.DANGER)
            else:
                page.set_copy_status(mode, "Cancelled.", C.FAINT)

        if d.get("fs") and not d["fs"].upper().startswith("FAT"):
            if not messagebox.askyesno(APP_NAME, f"{d['root']} is {d['fs']}, but the Xbox 360 "
                                       "only reads FAT32. Copy anyway?", parent=self):
                page.set_copy_status(mode, "", C.MUTED)
                return
        self.jobs.add(Job("copy", f"Copy {folder} → {d['root']}", fn, on_done=done))

    def add_files(self):
        exts = "*.iso *.zip *.rar *.7z *.001"
        paths = filedialog.askopenfilenames(parent=self, title="Add game backups",
                                            filetypes=[("Disc images & archives", exts),
                                                       ("All files", "*.*")])
        if not paths:
            return
        gd = self.games_dir()
        paths = [Path(p) for p in paths]
        if all(gd in p.parents for p in paths):
            self.rescan()
            return
        move = messagebox.askyesnocancel(
            APP_NAME, f"Add {len(paths)} file(s) to the Games folder.\n\n"
                      "Yes — move them (fast on the same drive, originals are removed)\n"
                      "No — copy them", parent=self)
        if move is None:
            return
        extra = []
        for p in paths:
            if is_first_volume(p.name):
                extra += [v for v in archive_volumes(p) if v not in paths]
        paths += extra

        def fn(job):
            total = sum(p.stat().st_size for p in paths if p.exists()) or 1
            done = 0
            for p in paths:
                job.check()
                job.detail = p.name
                dst = gd / p.name
                if dst.exists():
                    stem, suf = os.path.splitext(p.name)
                    dst = Path(unique_dir(gd / stem) + suf)
                if move:
                    try:
                        os.rename(p, dst)
                        done += p.stat().st_size if p.exists() else dst.stat().st_size
                        job.set_bytes(done, total)
                        continue
                    except OSError:
                        pass
                part = str(dst) + ".xzpart"
                with open(p, "rb") as s, open(part, "wb") as o:
                    while True:
                        job.check()
                        chunk = s.read(8 * 1024 * 1024)
                        if not chunk:
                            break
                        o.write(chunk)
                        done += len(chunk)
                        job.set_bytes(done, total)
                os.replace(part, dst)
                shutil.copystat(p, dst)
                if move:
                    os.remove(p)
            return len(paths)

        self.jobs.add(Job("copy", f"{'Move' if move else 'Copy'} {len(paths)} file(s) to Games",
                          fn, on_done=lambda j: self.rescan()))

    def delete_entries(self, ents):
        if not ents:
            return
        where = "the Recycle Bin" if send2trash else "disk permanently"
        names = "\n".join(f"• {e.path.name}" for e in ents[:12]) + \
            (f"\n… and {len(ents) - 12} more" if len(ents) > 12 else "")
        if not messagebox.askyesno(APP_NAME, f"Delete from {where}?\n\n{names}", parent=self,
                                   icon="warning"):
            return
        busy = [e for e in ents if self.jobs.find(e.key)]
        if busy:
            messagebox.showinfo(APP_NAME, "Some items are being processed — cancel them first.",
                                parent=self)
            return
        targets = []
        for e in ents:
            targets += e.volumes if e.kind == "archive" and e.volumes else [e.path]

        def fn(job):
            for i, t in enumerate(targets, 1):
                job.detail = t.name
                job.progress = i / len(targets)
                remove_path(t, to_trash=True)
            return len(targets)

        for e in ents:
            self.settings["extracted"].pop(e.key, None)
        self.settings.save()
        self.jobs.add(Job("delete", f"Delete {len(ents)} item(s)", fn,
                          on_done=lambda j: self.rescan()))

    def edit_title_ids(self):
        if not TITLEID_FILE.exists():
            TITLEID_FILE.write_text(json.dumps({"4D5307E6": "Halo 3"}, indent=2), encoding="utf-8")
        open_path(TITLEID_FILE)

    def on_close(self):
        if self.jobs.busy():
            if not messagebox.askyesno(APP_NAME, "Tasks are still running. Cancel them and quit?"
                                       "\n\nPartly extracted folders and partly copied files are "
                                       "cleaned up.", parent=self):
                return
            self.jobs.cancel_all()
            self.act_title.configure(text="Cancelling…")
            self._wait_then_close(time.time())
            return
        self._close()

    def _wait_then_close(self, t0):
        if self.jobs.current and time.time() - t0 < 15:
            self.after(200, lambda: self._wait_then_close(t0))
        else:
            self._close()

    def _close(self):
        self._closing = True
        try:
            self.settings["window"] = f"{self.winfo_width()}x{self.winfo_height()}"
        except Exception:
            pass
        self.settings.save()
        self.destroy()


if __name__ == "__main__":
    App().mainloop()