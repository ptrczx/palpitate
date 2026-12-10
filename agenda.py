"""The owner's calendar for the assistant: read events, add new ones, speak up before one starts.

Mac only. It goes through mac/calhelper.swift (EventKit), which sees every account set up in
the Mac's Calendar app, so iCloud and a school or work account are covered together and no
password is kept here. The helper is compiled with swiftc the first time it is needed.
Existing events are never changed or deleted.
"""

import datetime as dt
import json
import subprocess
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT / "mac" / "calhelper.swift"
PLIST = ROOT / "mac" / "calhelper.plist"
HELPER = ROOT / "cache" / "calhelper"
STAMP = "%Y-%m-%dT%H:%M"
QUIET = ("birthdays", "us holidays", "united states holidays", "holidays")  # never announced


def _clock(t):
    return t.strftime("%I:%M %p").lstrip("0")


class Agenda:
    def __init__(self, notify=None, heads_up_minutes=10):
        self.notify = notify
        self.lead = float(heads_up_minutes) * 60
        self.told = {}  # events already announced: key -> start time

    def available(self):
        """Build the helper if needed. False when this is not a Mac with the Swift compiler."""
        try:
            if HELPER.exists() and HELPER.stat().st_mtime >= SOURCE.stat().st_mtime:
                return True
            HELPER.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["swiftc", "-O", str(SOURCE), "-o", str(HELPER), "-Xlinker", "-sectcreate",
                            "-Xlinker", "__TEXT", "-Xlinker", "__info_plist", "-Xlinker", str(PLIST)],
                           check=True, capture_output=True, timeout=300)
            return True
        except (OSError, subprocess.SubprocessError) as e:
            print("Calendar helper could not be built:", repr(e))
            return False

    def _ask(self, request):
        try:
            done = subprocess.run([str(HELPER)], input=json.dumps(request).encode(), capture_output=True, timeout=20)
            answer = json.loads(done.stdout or b"{}")
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "The calendar did not answer. macOS may be waiting for the owner to allow calendar access on the Mac's screen."}
        except (OSError, ValueError) as e:
            return {"ok": False, "error": "The calendar helper failed (%s)." % type(e).__name__}
        if answer.get("error") == "denied":
            answer["error"] = ("Calendar access is switched off for this app. The owner can allow it in "
                               "System Settings, Privacy & Security, Calendars.")
        return answer if isinstance(answer, dict) and "ok" in answer else {"ok": False, "error": "The calendar helper gave no answer."}

    def _events(self, start, end):
        answer = self._ask({"do": "list", "from": start.strftime(STAMP), "to": end.strftime(STAMP)})
        if not answer.get("ok"):
            return None, "Failed: " + str(answer.get("error"))
        for e in answer["events"]:
            e["start"], e["end"] = dt.datetime.strptime(e["start"], STAMP), dt.datetime.strptime(e["end"], STAMP)
        return answer["events"], None

    # ---- what the assistant can do -------------------------------------------

    def events(self, first="", last=""):
        try:
            a = dt.date.fromisoformat(str(first).strip()[:10]) if str(first).strip() else dt.date.today()
            b = dt.date.fromisoformat(str(last).strip()[:10]) if str(last).strip() else a
        except ValueError:
            return 'Failed: dates must be "YYYY-MM-DD".'
        if b < a or (b - a).days > 62:
            return "Failed: ask for at most two months, first day before last."
        found, problem = self._events(dt.datetime.combine(a, dt.time()), dt.datetime.combine(b + dt.timedelta(days=1), dt.time()))
        if found is None:
            return problem
        if not found:
            return "Nothing in the calendar %s." % ("on " + a.strftime("%A %B %d") if a == b else "in that period")
        lines, day = [], None
        for e in found[:60]:
            if e["start"].date() != day:
                day = e["start"].date()
                lines.append(day.strftime("%A %B %d:"))
            when = "all day" if e["all_day"] else "%s to %s" % (_clock(e["start"]), _clock(e["end"]))
            lines.append("  %s, %s%s (%s calendar)" % (when, e["title"], ", at " + e["location"].split("\n")[0] if e["location"] else "",
                                                       e["calendar"]))
        return "\n".join(lines) + ("\n  and %d more" % (len(found) - 60) if len(found) > 60 else "")

    def calendars(self):
        answer = self._ask({"do": "calendars"})
        if not answer.get("ok"):
            return "Failed: " + str(answer.get("error"))
        can = ["%s (%s)" % (c["name"], c["account"]) for c in answer["calendars"]
               if c["writable"] and c["name"].lower() not in QUIET]
        return "Calendars events can be added to: %s. New events go to %s unless another is named." % (
            ", ".join(can), answer.get("default") or "the default calendar")

    def add(self, title, start, end="", all_day=False, location="", calendar=""):
        try:
            a = dt.datetime.fromisoformat(str(start).strip())
            b = dt.datetime.fromisoformat(str(end).strip()) if str(end).strip() else a + dt.timedelta(hours=1)
        except ValueError:
            return 'Failed: times must look like "2026-12-11T19:00".'
        if b < a:
            return "Failed: the end is before the start."
        title = " ".join(str(title).split())[:120]
        answer = self._ask({"do": "add", "title": title, "start": a.strftime(STAMP), "end": b.strftime(STAMP),
                            "all_day": bool(all_day), "location": str(location)[:200], "calendar": str(calendar)})
        if not answer.get("ok"):
            if answer.get("error") == "no calendar":
                return "Failed: no calendar called that. The choices are: %s." % ", ".join(answer.get("calendars", []))
            return "Failed: " + str(answer.get("error"))
        when = a.strftime("%A %B %d") + ("" if all_day else " at " + _clock(a))
        return "Added %s on %s to the %s calendar (%s)." % (title, when, answer["calendar"], answer["account"])

    # ---- speaking up before an event ------------------------------------------

    def start(self):
        if self.notify and self.lead > 0:
            threading.Thread(target=self._run, name="agenda", daemon=True).start()

    def _run(self):
        while True:
            try:
                self.check(dt.datetime.now())
            except Exception as e:
                print("Calendar check hit a problem:", repr(e))
            time.sleep(60)

    def check(self, now):
        """Announce timed events that start within the lead time, once each."""
        found, _ = self._events(now, now + dt.timedelta(seconds=self.lead + 60))
        for e in found or []:
            key = (e["title"], e["start"])
            if e["all_day"] or e["calendar"].lower() in QUIET or key in self.told or e["start"] <= now:
                continue
            self.told[key] = e["start"]
            minutes = max(1, round((e["start"] - now).total_seconds() / 60))
            place = e["location"].split("\n")[0].strip()
            shown = "%s at %s%s" % (e["title"], _clock(e["start"]), ", " + place if place else "")
            self.notify(shown, "Heads up, %s starts in %d minute%s%s." % (
                e["title"], minutes, "" if minutes == 1 else "s", ", at " + place if place else ""))
        self.told = {k: v for k, v in self.told.items() if v > now - dt.timedelta(hours=1)}
