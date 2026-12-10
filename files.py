"""Files for the assistant: find a file on this computer and pass it to the owner's other devices.

The route is a "Claudia" folder in iCloud Drive: what is copied in shows up in Files on the
owner's iPhone and iPad (and at icloud.com on anything else), and what they drop in from
there can be brought to this computer's Desktop. Nothing is ever deleted or overwritten.
Mac only: it needs iCloud Drive in the usual place.
"""

import os
import re
import shutil
import time
from pathlib import Path

HOME = Path.home()
ICLOUD = HOME / "Library" / "Mobile Documents" / "com~apple~CloudDocs"
SEARCH_IN = ("Desktop", "Documents", "Downloads")
SKIP_DIRS = {"node_modules", "__pycache__", "venv", "env", "build", "dist", "Library"}
BUNDLES = (".app", ".photoslibrary", ".xcodeproj", ".framework", ".bundle", ".pkg", ".musiclibrary")
PRIVATE = Path(__file__).resolve().parent  # this project holds keys and logins: never searched or sent
MAX_DEPTH = 4          # folders below Desktop, Documents or Downloads
MAX_SEEN = 60000       # files looked at before a search gives up
MAX_SECONDS = 4.0
MAX_BYTES = 2 * 1024 ** 3


def _words(text):
    return re.findall(r"[a-z0-9]+", str(text).lower())


def _size(n):
    for unit in ("bytes", "KB", "MB"):
        if n < 1024:
            return "%d %s" % (n, unit)
        n /= 1024
    return "%.1f GB" % n


def _when(t):
    days = int((time.time() - t) // 86400)
    if days < 1:
        return "today " + time.strftime("%H:%M", time.localtime(t))
    if days < 7:
        return "%d day%s ago" % (days, "" if days == 1 else "s")
    return time.strftime("%b %d, %Y", time.localtime(t))


def _free_name(folder, name):
    """A name in folder that is not taken: "essay.pdf", then "essay 2.pdf", and so on."""
    stem, ext = os.path.splitext(name)
    target, n = folder / name, 1
    while target.exists():
        n += 1
        target = folder / ("%s %d%s" % (stem, n, ext))
    return target


class Files:
    def __init__(self, drop_name="Claudia"):
        self.roots = [HOME / d for d in SEARCH_IN if (HOME / d).is_dir()]
        self.drop = ICLOUD / drop_name
        self.sent = set()  # names this computer put in the shared folder since the start

    def available(self):
        return ICLOUD.is_dir()

    def _walk(self):
        seen, stop_at = 0, time.time() + MAX_SECONDS
        for root in self.roots:
            base = len(root.parts)
            for folder, dirs, names in os.walk(root):
                deep = len(Path(folder).parts) - base >= MAX_DEPTH
                dirs[:] = [] if deep else [d for d in dirs if not d.startswith(".") and d not in SKIP_DIRS
                                           and not d.lower().endswith(BUNDLES)
                                           and (Path(folder) / d).resolve() != PRIVATE]
                for name in names:
                    if name.startswith(".") or name.startswith("~$"):
                        continue
                    seen += 1
                    yield Path(folder) / name
                if seen > MAX_SEEN or time.time() > stop_at:
                    return

    def find(self, query, limit=6):
        """Files whose name holds the query's words, best match first, then newest."""
        want = _words(query)
        found = []
        for path in self._walk():
            name = " ".join(_words(path.name))
            hits = sum(1 for w in want if w in name)
            if want and not hits:
                continue
            try:
                info = path.stat()
            except OSError:
                continue
            found.append((hits, info.st_mtime, path, info.st_size))
        found.sort(key=lambda f: (f[0], f[1]), reverse=True)
        if want and found and found[0][0] == len(want):  # some hold every word: drop the partial ones
            found = [f for f in found if f[0] == len(want)]
        if not found:
            return "No file with a name like that in Desktop, Documents or Downloads."
        lines = ["%s (%s, changed %s)" % (p.relative_to(HOME), _size(size), _when(t))
                 for _, t, p, size in found[:limit]]
        more = len(found) - limit
        return "\n".join(lines) + ("\nand %d more; a more exact name narrows it down." % more if more > 0 else "")

    def resolve(self, path):
        """The real file for a path from find(), or None. Only files inside the searched
        folders or the shared folder count, whatever the path claims."""
        try:
            p = Path(str(path)).expanduser()
            p = (p if p.is_absolute() else HOME / p).resolve()
            allowed = [r.resolve() for r in self.roots] + [self.drop.resolve()]
            inside = any(r in p.parents for r in allowed) and PRIVATE not in p.parents
            hidden = any(part.startswith(".") for part in p.relative_to(HOME.resolve()).parts)
        except (OSError, ValueError):
            return None
        return p if inside and not hidden and p.is_file() else None

    def share(self, path):
        """Copy a file into the shared folder."""
        if not self.available():
            return "Failed: iCloud Drive is not turned on on this computer."
        src = self.resolve(path)
        if src is None:
            return "Failed: no such file. Use find_files first and pass the path exactly as it is listed."
        size = src.stat().st_size
        if size > MAX_BYTES:
            return "Failed: %s is %s, too large to send this way." % (src.name, _size(size))
        try:
            self.drop.mkdir(exist_ok=True)
            target = _free_name(self.drop, src.name)
            shutil.copy2(src, target)
        except OSError as e:
            return "Failed: could not copy the file (%s)." % (e.strerror or e)
        self.sent.add(target.name)
        return ("Copied %s (%s) to the Claudia folder in iCloud Drive. It shows up in the Files app on the "
                "owner's other devices, under iCloud Drive, once it has uploaded." % (target.name, _size(size)))

    def _dropped(self):
        try:
            items = [(p.stat().st_mtime, p) for p in self.drop.iterdir()
                     if p.is_file() and not p.name.startswith(".")]
        except OSError:
            return []
        return [p for _, p in sorted(items, reverse=True)]

    def shared(self):
        """What is in the shared folder, newest first."""
        if not self.available():
            return "Failed: iCloud Drive is not turned on on this computer."
        items = self._dropped()
        if not items:
            return "The Claudia folder in iCloud Drive is empty."
        return "\n".join("%s (%s, %s%s)" % (p.name, _size(p.stat().st_size), _when(p.stat().st_mtime),
                                             ", put there from this Mac" if p.name in self.sent else "")
                         for p in items[:10])

    def bring(self, name):
        """Move a file from the shared folder to the Desktop."""
        want = _words(name)
        matches = [p for p in self._dropped() if all(w in " ".join(_words(p.name)) for w in want)]
        if not want and matches:
            matches = matches[:1]  # no name given: the newest one
        if not matches:
            return "Failed: nothing like that is in the Claudia folder. It may not have synced yet."
        if len(matches) > 1:
            return "Several files match: %s. Ask which one." % ", ".join(p.name for p in matches[:6])
        src = matches[0]
        try:
            target = _free_name(HOME / "Desktop", src.name)
            shutil.move(str(src), str(target))
        except OSError as e:
            return "Failed: could not move the file (%s)." % (e.strerror or e)
        return "Moved %s to the Desktop on this Mac." % target.name
