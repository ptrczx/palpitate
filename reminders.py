"""Reminders the assistant brings up by herself: once or repeating, with days off and breaks.

Kept in reminders.json (local, not committed):

    {"reminders": [{"id", "text", "say", "time": "16:00", "repeat": "once|daily|weekdays|days",
                    "days": [0-6, Monday is 0], "date": "2026-12-10" (once only),
                    "skip": [["2026-12-24", "2026-12-26"]], "breaks": true, "call": true, "fired": "2026-12-09",
                    "made": 1796870000.0}],
     "breaks": [{"name": "Winter break", "from": "2026-12-20", "to": "2027-01-10"}]}

A reminder with "breaks" true stays quiet during the breaks. One that comes due while the
computer is asleep is delivered late if it wakes within GRACE_S, and shown as missed after that.
"""

import datetime as dt
import json
import os
import re
import threading
import time

GRACE_S = 30 * 60
NOTICE_LIFE_S = 2 * 3600   # a reminder nobody dismissed leaves the screen after this long
BRIEF_LIFE_S = 5           # other news (a call came in, how a call went) only flashes up
DAY_NAMES = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def _day(text):
    return dt.date.fromisoformat(str(text).strip()[:10])


def _clock(hhmm):
    """"16:00" as "4:00 PM"."""
    t = dt.datetime.strptime(hhmm, "%H:%M")
    return t.strftime("%I:%M %p").lstrip("0")


def _words(text):
    return re.findall(r"[a-z0-9]+", str(text).lower())


class Reminders:
    def __init__(self, path, notify):
        """notify(shown, speech) puts a reminder on the screen and, if speech is given, says it."""
        self.path = path
        self.notify = notify
        self.ring = None  # ring(say, text) calls the owner's phone, for reminders with "call"; set by the server
        self.lock = threading.Lock()
        self.items, self.breaks = [], []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            self.items, self.breaks = list(data["reminders"]), list(data.get("breaks", []))
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def start(self):
        threading.Thread(target=self._run, name="reminders", daemon=True).start()

    def _save(self):
        try:
            self.path.write_text(json.dumps({"reminders": self.items, "breaks": self.breaks}, indent=1),
                                 encoding="utf-8")
            os.chmod(self.path, 0o600)
        except OSError as e:
            print("Could not save the reminders:", e)

    # ---- when is one due ---------------------------------------------------

    def _on(self, r, day):
        """Whether reminder r goes off on that day."""
        iso = day.isoformat()
        if r["repeat"] == "once":
            return r.get("date") == iso
        if r["repeat"] == "weekdays" and day.weekday() > 4:
            return False
        if r["repeat"] == "days" and day.weekday() not in r.get("days", []):
            return False
        if any(a <= iso <= b for a, b in r.get("skip", [])):
            return False
        if r.get("breaks") and any(b["from"] <= iso <= b["to"] for b in self.breaks):
            return False
        return True

    def _next(self, r, now):
        """The next time r goes off, or None."""
        hh, mm = [int(x) for x in r["time"].split(":")]
        for n in range(0, 400):
            day = now.date() + dt.timedelta(days=n)
            at = dt.datetime.combine(day, dt.time(hh, mm))
            if at > now and self._on(r, day):
                return at
        return None

    def _run(self):
        while True:
            try:
                self.tick(dt.datetime.now())
            except Exception as e:
                print("Reminders hit a problem:", repr(e))
            time.sleep(5)

    def tick(self, now):
        """Bring up whatever has come due. Called every few seconds."""
        due = []
        with self.lock:
            today = now.date().isoformat()
            changed = False
            for r in list(self.items):
                hh, mm = [int(x) for x in r["time"].split(":")]
                at = dt.datetime.combine(now.date(), dt.time(hh, mm))
                if r["repeat"] == "once" and r.get("date", "") < today:
                    self.items.remove(r)  # its day passed while this was not running
                    changed = True
                    continue
                if r.get("fired") == today or now < at or not self._on(r, now.date()):
                    continue
                if r.get("made", 0) > at.timestamp():
                    continue  # set after today's time had already passed
                r["fired"] = today
                changed = True
                due.append((r, (now - at).total_seconds() > GRACE_S))
                if r["repeat"] == "once":
                    self.items.remove(r)
            # Breaks and days off that are over are of no more use.
            keep = [b for b in self.breaks if b["to"] >= today]
            changed = changed or len(keep) != len(self.breaks)
            self.breaks = keep
            if changed:
                self._save()
        for r, late in due:
            if late:
                self.notify("Missed at %s: %s" % (_clock(r["time"]), r["text"]), None)
            else:
                self.notify(r["text"], r.get("say") or r["text"])
                if r.get("call") and self.ring:
                    self.ring(r.get("say") or r["text"], r["text"])

    # ---- what the assistant can do -------------------------------------------

    def add(self, text, say, at, repeat="once", days=(), date="", skip_breaks=False, call=False):
        text = " ".join(str(text).split())[:80]
        if call and not self.ring:
            return "Failed: phone calls are not set up, so this can only be a reminder at the desk."
        try:
            hhmm = dt.datetime.strptime(str(at).strip(), "%H:%M").strftime("%H:%M")
        except ValueError:
            return 'Failed: the time must be 24-hour "HH:MM", for example "16:00".'
        repeat = str(repeat).lower().strip()
        if repeat not in ("once", "daily", "weekdays", "days") or not text:
            return 'Failed: repeat must be "once", "daily", "weekdays" or "days", and the reminder needs a text.'
        r = {"text": text, "say": " ".join(str(say).split())[:300], "time": hhmm, "repeat": repeat,
             "made": time.time(), "skip": [], "breaks": bool(skip_breaks) and repeat != "once"}
        if call:
            r["call"] = True
        now = dt.datetime.now()
        if repeat == "days":
            r["days"] = sorted({DAY_NAMES.index(d) for d in (str(x).lower().strip() for x in days) if d in DAY_NAMES})
            if not r["days"]:
                return "Failed: name the days, for example [\"monday\", \"wednesday\"]."
        if repeat == "once":
            try:
                day = _day(date) if str(date).strip() else None
            except ValueError:
                return 'Failed: the date must be "YYYY-MM-DD".'
            hh, mm = [int(x) for x in hhmm.split(":")]
            if day is None:  # the next time the clock shows that time
                day = now.date() if dt.datetime.combine(now.date(), dt.time(hh, mm)) > now else now.date() + dt.timedelta(days=1)
            if dt.datetime.combine(day, dt.time(hh, mm)) <= now:
                return "Failed: that time has already passed."
            r["date"] = day.isoformat()
        with self.lock:
            r["id"] = max([x["id"] for x in self.items] + [0]) + 1
            self.items.append(r)
            self._save()
            nxt = self._next(r, now)
        return "Reminder set%s. It next goes off %s." % (", with a call to their phone" if call else "", nxt.strftime("%A %B %d at ") + _clock(hhmm) if nxt else "never, as things stand")

    def _match(self, about):
        want = _words(about)
        return [r for r in self.items if all(w in " ".join(_words(r["text"])) for w in want)]

    def listing(self):
        now = dt.datetime.now()
        with self.lock:
            lines = []
            for r in self.items:
                how = {"once": "once", "daily": "every day", "weekdays": "Monday to Friday"}.get(r["repeat"]) or \
                    "on " + ", ".join(DAY_NAMES[d].capitalize() for d in r.get("days", []))
                nxt = self._next(r, now)
                off = [("%s to %s" % (a, b) if a != b else a) for a, b in r.get("skip", [])]
                lines.append("%s at %s, %s%s%s; next: %s" % (
                    r["text"] + (" (with a phone call)" if r.get("call") else ""), _clock(r["time"]), how,
                    ", not during breaks" if r.get("breaks") else "",
                    ", off " + " and ".join(off) if off else "",
                    nxt.strftime("%A %B %d") if nxt else "none"))
            for b in self.breaks:
                lines.append("Break: %s, %s to %s" % (b["name"], b["from"], b["to"]))
        return "\n".join(lines) or "There are no reminders."

    def cancel(self, about):
        with self.lock:
            gone = self._match(about)
            if not gone:
                return "No reminder matched that."
            if len(gone) > 1 and not _words(about):
                return "Failed: say which reminder to cancel."
            self.items = [r for r in self.items if r not in gone]
            self._save()
        return "Cancelled: %s." % ", ".join(r["text"] for r in gone)

    def skip(self, about, first, last=""):
        """Days off for repeating reminders."""
        try:
            a = _day(first)
            b = _day(last) if str(last).strip() else a
        except ValueError:
            return 'Failed: dates must be "YYYY-MM-DD".'
        if b < a:
            return "Failed: the last day is before the first."
        with self.lock:
            hit = [r for r in self._match(about) if r["repeat"] != "once"]
            if not hit:
                return "No repeating reminder matched that."
            for r in hit:
                r.setdefault("skip", []).append([a.isoformat(), b.isoformat()])
                r["skip"] = [s for s in r["skip"] if s[1] >= dt.date.today().isoformat()]
            self._save()
        span = a.strftime("%A %B %d") + ("" if a == b else " to " + b.strftime("%A %B %d"))
        return "%s will stay quiet %s." % (", ".join(r["text"] for r in hit), span)

    def set_break(self, name, first, last):
        try:
            a, b = _day(first), _day(last)
        except ValueError:
            return 'Failed: dates must be "YYYY-MM-DD".'
        if b < a:
            return "Failed: the last day is before the first."
        name = " ".join(str(name).split())[:40] or "Break"
        with self.lock:
            self.breaks = [x for x in self.breaks if x["name"].lower() != name.lower()]
            self.breaks.append({"name": name, "from": a.isoformat(), "to": b.isoformat()})
            self.breaks.sort(key=lambda x: x["from"])
            self._save()
        return "Saved: %s, %s to %s. Reminders marked to skip breaks stay quiet then." % (
            name, a.strftime("%B %d"), b.strftime("%B %d"))

    def drop_break(self, name):
        with self.lock:
            keep = [b for b in self.breaks if str(name).lower().strip() not in b["name"].lower()]
            gone = len(self.breaks) - len(keep)
            self.breaks = keep
            if gone:
                self._save()
        return "Removed %d break%s." % (gone, "" if gone == 1 else "s") if gone else "No break matched that."


class Notice:
    """The message at the top of the screen. A reminder stays until it is tapped away or
    answered; brief news leaves by itself after a few seconds."""

    def __init__(self):
        self.lock = threading.Lock()
        self.now = None

    def show(self, text, brief=False):
        with self.lock:
            self.now = {"text": text, "at": time.time(), "time": time.strftime("%I:%M %p").lstrip("0"),
                        "life": BRIEF_LIFE_S if brief else NOTICE_LIFE_S}

    def clear(self):
        with self.lock:
            self.now = None

    def snapshot(self):
        with self.lock:
            if self.now and time.time() - self.now["at"] > self.now["life"]:
                self.now = None
            return dict(self.now) if self.now else None
