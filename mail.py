"""Email for the assistant: one draft at a time, sent only after the owner has seen it.

Sending goes through the owner's own mail account (send only; nothing here can read mail),
in one of two ways: over SMTP with an app password, or, with via="mail_app", by handing the
message to the Mac's Mail app, which sends it from an account set up there. The second way
is for accounts that sign in through a school or company login page (Duo and the like): no
password is kept here. Recipients come from contacts.json, a file the owner fills in:

    {"Maya": "maya@example.com", "Mr. Diaz": "diaz@school.example"}

"me" always means the owner's own address.
"""

import json
import mimetypes
import re
import smtplib
import subprocess
import threading
import time
from email.message import EmailMessage

DRAFT_LIFE_S = 600                 # an unanswered draft is dropped after this long
MAX_ATTACH = 24 * 1024 * 1024      # Gmail refuses messages over 25 MB


# Run by osascript with the message as arguments, so nothing in an email is ever read as script.
MAIL_APP_SEND = """on run argv
    set {theSender, theTo, theSubject, theBody, thePath} to argv
    tell application "Mail"
        set m to make new outgoing message with properties {subject:theSubject, content:theBody & return, visible:false}
        if theSender is not "" then set sender of m to theSender
        tell m
            make new to recipient at end of to recipients with properties {address:theTo}
            if thePath is not "" then
                make new attachment with properties {file name:(POSIX file thePath)} at after the last paragraph
                delay 3
            end if
        end tell
        send m
    end tell
end run"""

MAIL_APP_ADDRESS = """tell application "Mail"
    repeat with a in accounts
        set found to email addresses of a
        if enabled of a and (count of found) > 0 then return (item 1 of found) as text
    end repeat
    return ""
end tell"""


def mail_app_address():
    """The address of the first account in the Mac's Mail app, or "" (no Mail, no account)."""
    try:
        done = subprocess.run(["osascript", "-e", MAIL_APP_ADDRESS], capture_output=True, timeout=30)
        return done.stdout.decode("utf-8", "replace").strip() if done.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


class Mail:
    def __init__(self, address, password, contacts_path, name="", host="smtp.gmail.com", port=465, via="smtp"):
        self.via = "mail_app" if str(via).lower().strip() == "mail_app" else "smtp"
        self.address = str(address).strip()
        self.password = "".join(str(password).split())  # Google shows app passwords with spaces
        self.name = str(name).strip()
        self.host, self.port = host, int(port)
        self.contacts_path = contacts_path
        self.lock = threading.Lock()
        self.draft = None   # {"id", "to", "to_name", "subject", "body", "file", "turn", "at"}
        self.turn = 0       # counts the owner's messages
        self.next_id = 1
        self.notes = []     # things done from the screen that the assistant should hear about
        self.own_only = False  # True while a request made by phone is handled: mail goes to the owner only

    def ready(self):
        return bool(self.address and (self.password or self.via == "mail_app"))

    def contacts(self):
        try:
            data = json.loads(self.contacts_path.read_text(encoding="utf-8"))
            # A contact is "name": "email", or "name": {"email": "...", "phone": "+1..."} (the phone is for calls.py).
            emails = {k: (v.get("email") if isinstance(v, dict) else v) for k, v in data.items()}
            return {str(k).strip(): str(v).strip() for k, v in emails.items() if "@" in str(v or "")}
        except (OSError, ValueError, AttributeError):
            return {}

    def contact_names(self):
        names = sorted(self.contacts())
        return ("Contacts: " + ", ".join(names) + "." if names else "There are no contacts yet.") + \
            ' "me" is the owner. New contacts are added by the owner in contacts.json on the Mac.'

    def _lookup(self, who):
        """(name, address) for a contact, or an explanation of why not."""
        def plain(text):  # "Mr. Diaz" and "mr diaz" are the same name
            return " ".join(re.findall(r"[a-z0-9]+", str(text).lower()))
        want = plain(who)
        if want in ("me", "myself", "self", "the owner"):
            return ("me", self.address), None
        book = self.contacts()
        exact = [n for n in book if plain(n) == want]
        close = exact or [n for n in book if want and (want in plain(n) or plain(n) in want)]
        if len(close) == 1:
            return (close[0], book[close[0]]), None
        if close:
            return None, "Several contacts match: %s. Ask which one." % ", ".join(close)
        return None, ("Failed: %r is not in the contacts. %s Speech recognition may have misheard the name."
                      % (str(who), self.contact_names()))

    # -- the draft -----------------------------------------------------------------------

    def new_turn(self):
        """Called for each message from the owner. Returns notes for the assistant."""
        with self.lock:
            self.turn += 1
            if self.draft and time.time() - self.draft["at"] > DRAFT_LIFE_S:
                self.draft = None
            notes, self.notes = self.notes, []
            return notes

    def pending(self):
        with self.lock:
            return self.draft["id"] if self.draft else None

    def write(self, to, subject, body, file=None):
        """Make (or replace) the draft. Returns (card text for the screen, result for the assistant)."""
        if not self.ready():
            return None, "Failed: email is not set up. The owner needs to fill in the email settings in config.json."
        found, problem = self._lookup(to)
        if not found:
            return None, problem
        subject = " ".join(str(subject).split())[:150]
        body = str(body).strip()
        if not subject or not body:
            return None, "Failed: an email needs a subject and a body."
        if file is not None and file.stat().st_size > MAX_ATTACH:
            return None, "Failed: %s is too large to attach (the limit is about 24 MB)." % file.name
        name, address = found
        if self.own_only and name != "me":
            return None, "Failed: from a phone call, email can only go to the owner themselves. Anyone else has to wait until they are at the desk."
        with self.lock:
            self.draft = {"id": self.next_id, "to": address, "to_name": name, "subject": subject,
                          "body": body, "file": file, "turn": self.turn, "at": time.time()}
            self.next_id += 1
            draft_id = self.draft["id"]
        card = "To: %s\nSubject: %s%s\n\n%s" % (
            "me" if name == "me" else "%s <%s>" % (name, address), subject,
            "\nAttached: " + file.name if file else "", body)
        if name == "me":
            result = "Draft ready and shown on the screen. It goes to the owner's own address, so send it now with send_email."
        else:
            result = ("Draft ready and shown on the screen with Send and Cancel buttons. Now say who it is to "
                      "and what it says in a sentence or two, ask whether to send it, and end with [listen]. "
                      "Call send_email only after the owner says yes.")
        return {"text": card, "draft": draft_id}, result

    def send(self, by_tap=False):
        """Send the draft. From the assistant this works only once the owner has had a turn
        since the draft was shown; a tap on the screen's Send button is the owner."""
        with self.lock:
            d = self.draft
            if not d or time.time() - d["at"] > DRAFT_LIFE_S:
                self.draft = None
                return False, "Failed: there is no draft to send."
            if self.own_only and not by_tap and d["to_name"] != "me":
                return False, "Not sent: from a phone call, email can only go to the owner themselves."
            if not by_tap and d["to_name"] != "me" and d["turn"] >= self.turn:
                return False, ("Not sent: the owner has not answered yet. Tell them what the email says, "
                               "ask whether to send it, and end with [listen].")
            self.draft = None
        try:
            self._deliver(d)
        except smtplib.SMTPAuthenticationError:
            return False, "Failed: the mail account refused the login. The app password in config.json may be wrong."
        except (smtplib.SMTPException, OSError, subprocess.SubprocessError) as e:
            with self.lock:
                self.draft = self.draft or d  # keep it so it can be tried again
            why = getattr(e, "stderr", None) or getattr(e, "strerror", None) or type(e).__name__
            if isinstance(why, bytes):
                why = why.decode("utf-8", "replace").strip()[-200:]
            return False, "Failed: the email could not be sent (%s)." % why
        done = "Sent to %s." % ("the owner's own address" if d["to_name"] == "me" else d["to_name"])
        if by_tap:
            with self.lock:
                self.notes.append("the owner tapped Send on the screen and the email to %s went out" % d["to_name"])
        return True, done

    def cancel(self, by_tap=False):
        with self.lock:
            had, self.draft = self.draft, None
            if had and by_tap:
                self.notes.append("the owner tapped Cancel on the screen and the email draft was thrown away")
        return "Draft thrown away." if had else "There was no draft."

    def _deliver(self, d):
        if self.via == "mail_app":
            sender = "%s <%s>" % (self.name, self.address) if self.name else self.address
            subprocess.run(["osascript", "-e", MAIL_APP_SEND, sender, d["to"], d["subject"], d["body"],
                            str(d["file"]) if d["file"] is not None else ""],
                           check=True, capture_output=True, timeout=90)
            return
        msg = EmailMessage()
        msg["From"] = "%s <%s>" % (self.name, self.address) if self.name else self.address
        msg["To"] = d["to"]
        msg["Subject"] = d["subject"]
        msg.set_content(d["body"] + "\n")
        if d["file"] is not None:
            kind = mimetypes.guess_type(d["file"].name)[0] or "application/octet-stream"
            main, sub = kind.split("/", 1)
            msg.add_attachment(d["file"].read_bytes(), maintype=main, subtype=sub, filename=d["file"].name)
        with smtplib.SMTP_SSL(self.host, self.port, timeout=30) as smtp:
            smtp.login(self.address, self.password)
            smtp.send_message(msg)
