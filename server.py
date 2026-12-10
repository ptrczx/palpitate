#!/usr/bin/env python3
"""Desk Player server.

Standard library only. Serves the page in web/, holds the Spotify tokens,
polls the Spotify player, looks up lyrics on LRCLIB, and exposes a small
JSON API to the page:

    GET  /api/state            current playback snapshot
    POST /api/control          {"action": "toggle|play|pause|next|previous|seek|volume", "value": n}
    GET  /api/lyrics?id=ID     lyrics for the current track
    POST /api/assistant        {"text": "..."} -> {"ok", "reply"}
    POST /api/timer/cancel     cancel or dismiss the timer
    POST /api/voice            {"muted": true|false}  microphone mute; {"end": true} ends the conversation
    GET  /api/backgrounds      the photos in backgrounds/ -> {"images": ["/backgrounds/..."]}
    GET  /api/next             the song that plays after this one -> {"next": {...} or null}
    GET  /api/chat             the current conversation with the assistant
    POST /api/notice/dismiss   take the reminder off the screen
    POST /api/email            {"send": true|false}: send or drop the email draft on screen
    GET  /api/events           server-sent events: dial turns and presses
    POST /api/dial             {"type": "turn", "steps": n} or {"type": "press|double|long"}
    GET  /login, /callback     Spotify login (Authorization Code with PKCE)

Run:  python3 server.py          (real Spotify, needs config.json)
      python3 server.py --demo   (fake playback, no account needed)
"""

import argparse
import base64
import functools
import hashlib
import json
import os
import queue
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "web"
BACKGROUNDS = ROOT / "backgrounds"   # photos shown behind the lyrics and the idle clock
IMAGE_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
CONFIG_PATH = ROOT / "config.json"
TOKENS_PATH = ROOT / "tokens.json"
LYRICS_CACHE = ROOT / "cache" / "lyrics"

SCOPES = ("user-read-playback-state user-modify-playback-state user-read-currently-playing "
          "playlist-read-private playlist-read-collaborative playlist-modify-private playlist-modify-public "
          "user-library-read user-library-modify user-read-recently-played user-top-read")
RELOGIN = ("Failed: this Spotify login does not include that permission yet. "
           "The owner needs to log in to Spotify again at /login on the device.")
USER_AGENT = "DeskPlayer/0.1 (hobby desk music display; python-urllib)"
SPOTIFY_API = "https://api.spotify.com/v1"
SPOTIFY_ACCOUNTS = "https://accounts.spotify.com"
LRCLIB = "https://lrclib.net/api"

DEFAULTS = {
    "client_id": "",
    "host": "127.0.0.1",
    "port": 8888,
    "redirect_uri": "",
    "poll_seconds": 2.0,
    "demo": False,
    "anthropic_api_key": "",
    "assistant_model": "claude-opus-5-5",
    "assistant_effort": "low",
    "web_search": False,             # lets the assistant search the web (billed per search)
    "memory": False,                 # lets the assistant remember things across days (memory.json)
    "files": False,                  # lets the assistant pass files to other devices (Mac with iCloud Drive)
    "reminders": False,              # lets the assistant set reminders and bring them up by herself
    "calendar": False,               # lets the assistant read and add calendar events (Mac only, see agenda.py)
    "event_heads_up_minutes": 10,    # she speaks up this long before an event starts; 0 for never
    # Call screening (see calls.py; set up with "python calls.py setup").
    "call_screening": False,
    "owner_name": "",                # how she refers to the owner on the phone
    "calls_number": "",              # the number she answers, as +1... (Telnyx, connected by SIP)
    "twilio_number": "",             # only for a Twilio number instead, with the two lines below
    "twilio_account_sid": "",
    "twilio_auth_token": "",
    "calls_agent_id": "",            # filled in by the setup
    "calls_phone_id": "",
    # Email (see mail.py): sends from this account; recipients come from contacts.json.
    "email_via": "smtp",             # "smtp" (app password), or "mail_app": send through the Mac's Mail app
    "email_address": "",             # with "mail_app" this may stay empty: the Mail app's first account is used
    "email_app_password": "",        # an app password for the mail account, not the normal password
    "email_name": "",                # the sender name people see; empty for the plain address
    "email_smtp_host": "smtp.gmail.com",
    # Voice (see voice.py). Needs the assistant and the packages in requirements-voice.txt.
    "voice": False,
    "wake_word": "hey_jarvis",       # a ready-made openWakeWord name, or a path to an .onnx file
    "wake_threshold": 0.5,           # 0-1; higher means fewer false wake-ups
    "save_wake_clips": "",           # "real": keep 2 s of audio when a wake-up led to a request; "all": false ones too
    "wake_patience": 2,              # 80 ms frames in a row over the threshold before it wakes
    # "elevenlabs/scribe_v2" sends the recorded request to ElevenLabs; the others run here.
    "stt_model": "moonshine/base",   # or "moonshine/tiny", "whisper/base.en"
    "stt_keywords": [],              # names to get right, e.g. ["2hollis"]; elevenlabs/... only
    "follow_up_seconds": 8,          # after a reply, listen this long for an answer; 0 turns it off
    "mic_device": "",                # part of the microphone's name; empty for the default
    "listen_volume": 20,             # music is turned down to this while listening and speaking
    "speak_replies": True,
    "wake_replies": ["Yeah?", "Mm-hm?"],  # said aloud when she hears the wake phrase; [] for silence
    "speech_volume": 0.6,            # 0-1 cap on spoken replies (the speaker is small)
    "speech_speed": 1.0,             # 0.7-1.3; below 1 is slower
    "speech_stability": 0.5,         # 0-1; lower is more expressive, higher is steadier
    "speech_style": 0.0,             # 0-1; exaggerates the voice's style (not used by eleven_v3)
    "elevenlabs_api_key": "",
    "elevenlabs_voice_id": "",
    "elevenlabs_model": "eleven_flash_v2_5",
}


def load_config():
    cfg = dict(DEFAULTS)
    if CONFIG_PATH.exists():
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg.update(json.load(f))
    return cfg


def http(method, url, headers=None, data=None, timeout=8):
    """One HTTP request. Returns (status, body bytes, headers).

    HTTP error statuses are returned, not raised. Network failures raise OSError.
    """
    h = {"User-Agent": USER_AGENT}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(), r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers


def parse_json(body):
    if not body:
        return None
    try:
        return json.loads(body)
    except ValueError:
        return None


# --------------------------------------------------------------------------
# Spotify
# --------------------------------------------------------------------------

class RateLimited(Exception):
    pass


class NotAuthed(Exception):
    pass


class Spotify:
    def __init__(self, client_id, redirect_uri):
        self.client_id = client_id
        self.redirect_uri = redirect_uri
        self.lock = threading.RLock()
        self.pending = {}  # state -> (verifier, created)
        self.backoff_until = 0.0
        self.tokens = None
        if TOKENS_PATH.exists():
            try:
                self.tokens = json.loads(TOKENS_PATH.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                self.tokens = None

    @property
    def authed(self):
        return bool(self.tokens and self.tokens.get("refresh_token"))

    # -- login ------------------------------------------------------------

    def begin_login(self):
        verifier = secrets.token_urlsafe(64)
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
        state = secrets.token_urlsafe(16)
        now = time.time()
        with self.lock:
            self.pending = {k: v for k, v in self.pending.items() if now - v[1] < 600}
            self.pending[state] = (verifier, now)
        query = urllib.parse.urlencode({
            "client_id": self.client_id,
            "response_type": "code",
            "redirect_uri": self.redirect_uri,
            "scope": SCOPES,
            "state": state,
            "code_challenge_method": "S256",
            "code_challenge": challenge,
        })
        return SPOTIFY_ACCOUNTS + "/authorize?" + query

    def finish_login(self, code, state):
        with self.lock:
            entry = self.pending.pop(state, None)
        if not entry:
            raise ValueError("Unknown or expired login attempt. Start again from /login.")
        self._token_request({
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.redirect_uri,
            "client_id": self.client_id,
            "code_verifier": entry[0],
        })

    # -- tokens -----------------------------------------------------------

    def _token_request(self, fields):
        status, body, _ = http(
            "POST", SPOTIFY_ACCOUNTS + "/api/token",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data=urllib.parse.urlencode(fields).encode("ascii"),
        )
        data = parse_json(body) or {}
        if status != 200 or "access_token" not in data:
            err = data.get("error_description") or data.get("error") or ("HTTP %s" % status)
            if data.get("error") == "invalid_grant" and fields["grant_type"] == "refresh_token":
                # The refresh token was revoked or expired: a new login is needed.
                with self.lock:
                    self.tokens = None
                try:
                    TOKENS_PATH.unlink()
                except OSError:
                    pass
                raise NotAuthed(err)
            raise ValueError("Spotify token request failed: %s" % err)
        with self.lock:
            old = self.tokens or {}
            self.tokens = {
                "access_token": data["access_token"],
                # Spotify rotates PKCE refresh tokens; keep the old one if none is sent.
                "refresh_token": data.get("refresh_token") or old.get("refresh_token"),
                "expires_at": time.time() + int(data.get("expires_in", 3600)) - 60,
            }
            tmp = TOKENS_PATH.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.tokens, f)
            os.replace(tmp, TOKENS_PATH)

    def _access_token(self, force=False):
        with self.lock:
            if not self.authed:
                raise NotAuthed("not logged in")
            if force or time.time() >= self.tokens.get("expires_at", 0):
                self._token_request({
                    "grant_type": "refresh_token",
                    "refresh_token": self.tokens["refresh_token"],
                    "client_id": self.client_id,
                })
            return self.tokens["access_token"]

    # -- API --------------------------------------------------------------

    def api(self, method, path, query=None, body=None):
        """Call the Web API. Returns (status, parsed JSON or None)."""
        if time.time() < self.backoff_until:
            raise RateLimited()
        url = SPOTIFY_API + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = None if method == "GET" else b""
        extra = {}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            extra["Content-Type"] = "application/json"
        for attempt in (0, 1):
            token = self._access_token(force=(attempt == 1))
            status, body, headers = http(method, url, dict(extra, Authorization="Bearer " + token), data)
            if status == 401 and attempt == 0:
                continue
            if status == 429:
                try:
                    wait = float(headers.get("Retry-After", "5"))
                except ValueError:
                    wait = 5.0
                self.backoff_until = time.time() + min(max(wait, 1.0), 600.0)
                print("Spotify rate limit: asked to wait %ss (%s %s)" % (headers.get("Retry-After"), method, path))
                raise RateLimited()
            return status, parse_json(body)
        return status, None


def spotify_tool(fn):
    """Wraps an assistant-facing method: turns the usual failures into a short sentence."""
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        try:
            return fn(self, *args, **kwargs)
        except RateLimited:
            return "Failed: Spotify is rate limiting. Try again in a moment."
        except NotAuthed:
            return "Failed: not logged in to Spotify."
        except OSError:
            return "Failed: the device is offline."
    return wrapper


def _plain(text):
    """Lower case, letters and digits only, for comparing names loosely."""
    return "".join(c for c in str(text or "").lower() if c.isalnum())


def _names(item):
    """ "Title by Artist" for a track, or just the name for anything else."""
    artists = ", ".join(a.get("name", "") for a in item.get("artists") or [])
    return "%s by %s" % (item.get("name"), artists) if artists else str(item.get("name"))


class SpotifyPlayer:
    """Polls GET /me/player and keeps the latest snapshot."""

    mode = "spotify"

    def __init__(self, sp, poll_seconds):
        self.sp = sp
        self.poll_seconds = max(1.5, float(poll_seconds))
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.state = {
            "online": True, "active": False, "track": None, "is_playing": False,
            "progress_ms": 0, "volume": None, "supports_volume": False,
            "device": None, "note": None, "source": None,
        }
        self.sources = {}  # context uri -> (looked up at, source or None)
        self.sampled_at = time.time()
        self.paused_since = None
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            delay = self.poll_seconds
            if self.sp.authed:
                try:
                    self._poll_once()
                except Exception as e:  # never let the poller die
                    print("poll error:", repr(e))
                with self.lock:
                    if not self.state["active"] or not self.state["online"]:
                        delay = 5.0
                delay = max(delay, self.sp.backoff_until - time.time())
            # Waited in short slices against the wall clock: one long wait does not count the
            # time the computer spent asleep, so after a sleep it could sit idle for minutes.
            until = time.time() + delay
            while not self.wake.wait(max(0.05, min(2.0, until - time.time()))):
                if time.time() >= until:
                    break
            self.wake.clear()

    def _set(self, **kw):
        with self.lock:
            self.state.update(kw)

    def _poll_once(self):
        try:
            status, data = self.sp.api("GET", "/me/player")
        except RateLimited:
            return
        except NotAuthed:
            self._set(active=False, track=None, is_playing=False)
            return
        except OSError:
            self._set(online=False)
            return
        now = time.time()
        if status == 204 or (status == 200 and not data):
            self._set(online=True, active=False, track=None, is_playing=False, note=None)
            return
        if status != 200:
            self._set(online=True, note="Spotify error %s" % status)
            return

        item = data.get("item")
        device = data.get("device") or {}
        track = None
        note = None
        if item and item.get("type") == "track":
            images = (item.get("album") or {}).get("images") or []
            artists = [a.get("name", "") for a in item.get("artists") or []]
            track = {
                "id": item.get("id") or item.get("uri") or item.get("name"),
                "title": item.get("name", ""),
                "artist": ", ".join(a for a in artists if a),
                "first_artist": artists[0] if artists else "",
                "album": (item.get("album") or {}).get("name", ""),
                "art": images[0]["url"] if images else None,
                "duration_ms": item.get("duration_ms") or 0,
            }
        elif data.get("currently_playing_type") in ("episode", "ad"):
            note = "Playing a podcast or ad"
        playing = bool(data.get("is_playing"))
        with self.lock:
            if playing:
                self.paused_since = None
            elif self.paused_since is None:
                self.paused_since = now
            self.sampled_at = now
            self.state.update(
                online=True, active=True, track=track, is_playing=playing,
                progress_ms=data.get("progress_ms") or 0,
                volume=device.get("volume_percent"),
                supports_volume=bool(device.get("supports_volume")),
                device=device.get("name"), note=note,
            )
        # Looked up outside the lock: the first time a playlist is seen this is a network call.
        source = self._source(data.get("context"))
        if (not source or source["kind"] == "artist") and track and track["album"]:
            # Not from a playlist (a queued song, a search, an artist page): show its album.
            images = (item.get("album") or {}).get("images") or []
            source = {"kind": "album", "name": track["album"], "image": images[-1].get("url") if images else None}
        self._set(source=source)

    def _source(self, context):
        """Where the music is playing from: {"kind", "name", "image"} or None.

        kind is playlist, album, artist or liked. Names and pictures are cached; a failed
        lookup is retried after five minutes.
        """
        uri = (context or {}).get("uri") or ""
        parts = uri.split(":")
        kind = parts[-2] if len(parts) >= 3 else ""
        if kind == "collection" or uri.endswith(":collection"):
            return {"kind": "liked", "name": "Liked Songs", "image": None}
        if kind not in ("playlist", "album", "artist"):
            return None
        cached = self.sources.get(uri)
        if cached and (cached[1] or time.time() - cached[0] < 300):
            return cached[1]
        source = None
        try:
            status, data = self.sp.api("GET", "/%ss/%s" % (kind, parts[-1]))
            if status == 200 and data and data.get("name"):
                images = data.get("images") or []
                # The last picture is the smallest one, which is all a thumbnail needs.
                source = {"kind": kind, "name": data["name"], "image": images[-1].get("url") if images else None}
        except (RateLimited, NotAuthed, OSError):
            pass
        if len(self.sources) > 200:
            self.sources.clear()
        self.sources[uri] = (time.time(), source)
        return source

    def current_track(self):
        with self.lock:
            return self.state["track"]

    def snapshot(self):
        now = time.time()
        with self.lock:
            s = dict(self.state)
            s["age_ms"] = int((now - self.sampled_at) * 1000) if s["is_playing"] else 0
            s["paused_for_s"] = int(now - self.paused_since) if self.paused_since and not s["is_playing"] else 0
        s["mode"] = self.mode
        if not self.sp.client_id:
            s["setup"] = "need_client_id"
        elif not self.sp.authed:
            s["setup"] = "need_login"
        else:
            s["setup"] = "ok"
        return s

    # -- used by the assistant -------------------------------------------

    def _start(self, body):
        """PUT /me/player/play with a body. Falls back to the first available device."""
        status, data = self.sp.api("PUT", "/me/player/play", None, body)
        if status == 404:
            _, found = self.sp.api("GET", "/me/player/devices")
            devices = (found or {}).get("devices") or []
            if not devices:
                return "Failed: no Spotify device is available. Open Spotify on a phone or computer first."
            status, data = self.sp.api("PUT", "/me/player/play", {"device_id": devices[0]["id"]}, body)
        if status in (200, 202, 204):
            threading.Timer(0.5, self.wake.set).start()
            return None
        reason = ((data or {}).get("error") or {}).get("message") or ("HTTP %s" % status)
        return "Failed: Spotify refused (%s)." % reason

    def play_songs(self, queries):
        try:
            found, missed = [], []
            for q in queries:
                item = self._find_track(q)
                if item:
                    found.append((item["uri"], _names(item)))
                else:
                    missed.append(q)
            if not found:
                return "Failed: none of those songs were found on Spotify."
            problem = self._start({"uris": [uri for uri, _ in found]})
            if problem:
                return problem
            text = "Now playing, in order: " + "; ".join(name for _, name in found) + "."
            return text + (" Not found: " + "; ".join(missed) + "." if missed else "")
        except RateLimited:
            return "Failed: Spotify is rate limiting. Try again in a moment."
        except NotAuthed:
            return "Failed: not logged in to Spotify."
        except OSError:
            return "Failed: the device is offline."

    def play_playlist(self, name):
        try:
            status, data = self.sp.api("GET", "/me/playlists", {"limit": 50})
            if status == 403:
                return ("Failed: this Spotify login does not include playlist access yet. "
                        "The owner needs to log in to Spotify again on the device.")
            if status != 200:
                return "Failed: could not read the playlists (HTTP %s)." % status
            lists = [p for p in (data.get("items") or []) if p]
            want = name.lower().strip()
            match = next((p for p in lists if p.get("name", "").lower() == want), None) or \
                next((p for p in lists if want in p.get("name", "").lower()), None)
            if not match:
                names = ", ".join(p.get("name", "") for p in lists[:20]) or "none"
                return "Failed: no playlist matches that name. The owner's playlists: %s." % names
            return self._start({"context_uri": match["uri"]}) or "Now playing the playlist %s." % match["name"]
        except RateLimited:
            return "Failed: Spotify is rate limiting. Try again in a moment."
        except NotAuthed:
            return "Failed: not logged in to Spotify."
        except OSError:
            return "Failed: the device is offline."

    # The methods below are the assistant's wider Spotify access. Spotify trimmed the Web
    # API for Development Mode apps in 2026: search returns at most 10 results, library
    # changes go through /me/library, playlist tracks through /playlists/{id}/items.

    def _fail(self, status, data, what):
        if status in (401, 403):
            return RELOGIN
        if status == 404:
            return "Failed: no active Spotify device. Start playback in a Spotify app first."
        reason = ((data or {}).get("error") or {}).get("message") or ("HTTP %s" % status)
        return "Failed: could not %s (%s)." % (what, reason)

    def _search(self, query, kind, limit=1):
        status, data = self.sp.api("GET", "/search", {"q": query, "type": kind, "limit": limit})
        return [i for i in (((data or {}).get(kind + "s") or {}).get("items") or []) if i] if status == 200 else []

    def _find_track(self, query):
        """The track that best fits a "title artist" phrase, or None.

        Spotify's first hit is sometimes a better-known song with the same title, so look at
        the first few and prefer one whose artist, and then whose title, is named in the phrase.
        """
        items = self._search(query, "track", 10)
        want = _plain(query)

        def fit(item):
            artist = any(_plain(a.get("name")) in want for a in item.get("artists") or [] if _plain(a.get("name")))
            title = _plain(item.get("name"))
            return 2 * artist + bool(title and title in want)

        return max(items, key=fit) if items else None  # max keeps Spotify's order among equals

    def _own_playlist(self, name):
        """(playlist, None) or (None, problem). Looks through the owner's playlists by name."""
        lists, offset = [], 0
        while offset < 200:
            status, data = self.sp.api("GET", "/me/playlists", {"limit": 50, "offset": offset})
            if status != 200:
                return None, self._fail(status, data, "read the playlists")
            page = [p for p in (data.get("items") or []) if p]
            lists += page
            offset += 50
            if not data.get("next") or not page:
                break
        want = name.lower().strip()
        match = next((p for p in lists if p.get("name", "").lower() == want), None) or \
            next((p for p in lists if want and want in p.get("name", "").lower()), None)
        if not match:
            names = ", ".join(p.get("name", "") for p in lists[:25]) or "none"
            return None, "Failed: no playlist matches that name. The owner's playlists: %s." % names
        return match, None

    @spotify_tool
    def play_music(self, query, kind):
        if kind == "playlist":
            return self.play_playlist(query)
        if kind not in ("track", "album", "artist"):
            return "Failed: kind must be track, album, artist or playlist."
        items = [self._find_track(query)] if kind == "track" else self._search(query, kind)
        if not items or not items[0]:
            return "Failed: nothing on Spotify matched that %s." % kind
        item = items[0]
        body = {"uris": [item["uri"]]} if kind == "track" else {"context_uri": item["uri"]}
        return self._start(body) or "Now playing the %s %s." % (kind, _names(item))

    @spotify_tool
    def add_to_queue(self, queries):
        added, missed = [], []
        for q in queries:
            items = [self._find_track(q)]
            if not items[0]:
                missed.append(q)
                continue
            status, data = self.sp.api("POST", "/me/player/queue", {"uri": items[0]["uri"]})
            if status not in (200, 202, 204):
                return self._fail(status, data, "add to the queue")
            added.append(_names(items[0]))
        if not added:
            return "Failed: none of those songs were found on Spotify."
        return "Added to the queue: " + "; ".join(added) + "." + (" Not found: " + "; ".join(missed) + "." if missed else "")

    def next_track(self):
        """The song that plays after this one: {"title", "artist", "art"} or None."""
        try:
            status, data = self.sp.api("GET", "/me/player/queue")
        except (RateLimited, NotAuthed, OSError):
            return None
        item = next((i for i in ((data or {}).get("queue") or []) if i and i.get("type") == "track"), None)
        if status != 200 or not item:
            return None
        images = (item.get("album") or {}).get("images") or []
        return {"title": item.get("name", ""),
                "artist": ", ".join(a.get("name", "") for a in item.get("artists") or []),
                # the middle picture (300 px) when there is one: sharp at this size, still small
                "art": images[min(1, len(images) - 1)].get("url") if images else None}

    @spotify_tool
    def get_queue(self):
        status, data = self.sp.api("GET", "/me/player/queue")
        if status != 200:
            return self._fail(status, data, "read the queue")
        queue = [_names(i) for i in (data.get("queue") or []) if i][:8]
        return "Up next: " + "; ".join(queue) + "." if queue else "The queue is empty."

    @spotify_tool
    def set_liked(self, liked):
        track = self.current_track()
        if not track:
            return "Failed: nothing is playing."
        status, data = self.sp.api("PUT" if liked else "DELETE", "/me/library",
                                   {"uris": "spotify:track:" + track["id"]})
        if status not in (200, 201, 202, 204):
            return self._fail(status, data, "change the liked songs")
        return "%s %s by %s." % ("Liked" if liked else "Removed the like from", track["title"], track["artist"])

    @spotify_tool
    def play_liked_songs(self):
        status, data = self.sp.api("GET", "/me/tracks", {"limit": 50})
        if status != 200:
            return self._fail(status, data, "read the liked songs")
        uris = [i["track"]["uri"] for i in (data.get("items") or []) if i and i.get("track")]
        if not uris:
            return "Failed: there are no liked songs yet."
        return self._start({"uris": uris}) or "Now playing the %d most recently liked songs." % len(uris)

    @spotify_tool
    def list_playlists(self):
        status, data = self.sp.api("GET", "/me/playlists", {"limit": 50})
        if status != 200:
            return self._fail(status, data, "read the playlists")
        names = [p.get("name", "") for p in (data.get("items") or []) if p]
        return "Playlists: " + "; ".join(names) + "." if names else "There are no playlists."

    @spotify_tool
    def add_to_playlist(self, playlist, queries):
        """queries: song search phrases, or empty for the song playing now."""
        match, problem = self._own_playlist(playlist)
        if problem:
            return problem
        uris, names, missed = [], [], []
        if not queries:
            track = self.current_track()
            if not track:
                return "Failed: nothing is playing."
            uris, names = ["spotify:track:" + track["id"]], ["%s by %s" % (track["title"], track["artist"])]
        for q in queries:
            items = [i for i in [self._find_track(q)] if i]
            if items:
                uris.append(items[0]["uri"])
                names.append(_names(items[0]))
            else:
                missed.append(q)
        if not uris:
            return "Failed: none of those songs were found on Spotify."
        status, data = self.sp.api("POST", "/playlists/%s/items" % match["id"], None, {"uris": uris})
        if status not in (200, 201):
            return self._fail(status, data, "add to the playlist")
        return "Added to %s: %s." % (match["name"], "; ".join(names)) + \
            (" Not found: " + "; ".join(missed) + "." if missed else "")

    @spotify_tool
    def create_playlist(self, name, queries):
        status, data = self.sp.api("POST", "/me/playlists", None, {"name": name, "public": False})
        if status not in (200, 201):
            return self._fail(status, data, "create the playlist")
        uris, missed = [], []
        for q in queries:
            items = [i for i in [self._find_track(q)] if i]
            (uris.append(items[0]["uri"]) if items else missed.append(q))
        if uris:
            status, more = self.sp.api("POST", "/playlists/%s/items" % data["id"], None, {"uris": uris})
            if status not in (200, 201):
                return "Created the playlist %s, but adding songs failed." % name
        return "Created the private playlist %s with %d songs." % (name, len(uris)) + \
            (" Not found: " + "; ".join(missed) + "." if missed else "")

    @spotify_tool
    def recently_played(self):
        status, data = self.sp.api("GET", "/me/player/recently-played", {"limit": 10})
        if status != 200:
            return self._fail(status, data, "read the listening history")
        names = [_names(i["track"]) for i in (data.get("items") or []) if i and i.get("track")]
        return "Most recent first: " + "; ".join(names) + "." if names else "No listening history was returned."

    @spotify_tool
    def top_music(self, kind, period):
        if kind not in ("tracks", "artists") or period not in ("short_term", "medium_term", "long_term"):
            return "Failed: kind is tracks or artists; period is short_term, medium_term or long_term."
        status, data = self.sp.api("GET", "/me/top/" + kind, {"limit": 10, "time_range": period})
        if status != 200:
            return self._fail(status, data, "read the top " + kind)
        names = [_names(i) for i in (data.get("items") or []) if i]
        return "Top %s: %s." % (kind, "; ".join(names)) if names else "Spotify returned no top %s." % kind

    @spotify_tool
    def set_mode(self, shuffle=None, repeat=None):
        done = []
        if shuffle is not None:
            status, data = self.sp.api("PUT", "/me/player/shuffle", {"state": "true" if shuffle else "false"})
            if status not in (200, 202, 204):
                return self._fail(status, data, "change shuffle")
            done.append("shuffle " + ("on" if shuffle else "off"))
        if repeat is not None:
            if repeat not in ("off", "track", "context"):
                return "Failed: repeat is off, track or context."
            status, data = self.sp.api("PUT", "/me/player/repeat", {"state": repeat})
            if status not in (200, 202, 204):
                return self._fail(status, data, "change repeat")
            done.append("repeat " + repeat)
        return "Set " + " and ".join(done) + "." if done else "Nothing to change."

    @spotify_tool
    def devices(self, switch_to=None):
        status, data = self.sp.api("GET", "/me/player/devices")
        if status != 200:
            return self._fail(status, data, "read the devices")
        found = [d for d in (data.get("devices") or []) if d]
        if not switch_to:
            return "Devices: " + "; ".join(
                d.get("name", "") + (" (active)" if d.get("is_active") else "") for d in found) + "." \
                if found else "No Spotify devices are available."
        want = switch_to.lower().strip()
        match = next((d for d in found if want in d.get("name", "").lower()), None)
        if not match:
            return "Failed: no device matches that. Available: %s." % ("; ".join(d.get("name", "") for d in found) or "none")
        status, data = self.sp.api("PUT", "/me/player", None, {"device_ids": [match["id"]], "play": True})
        if status not in (200, 202, 204):
            return self._fail(status, data, "switch device")
        threading.Timer(0.5, self.wake.set).start()
        return "Playback moved to %s." % match.get("name")

    def control(self, action, value=None):
        with self.lock:
            playing = self.state["is_playing"]
            supports_volume = self.state["supports_volume"]
        if action == "toggle":
            action = "pause" if playing else "play"
        if action == "play":
            call = ("PUT", "/me/player/play", None)
        elif action == "pause":
            call = ("PUT", "/me/player/pause", None)
        elif action == "next":
            call = ("POST", "/me/player/next", None)
        elif action == "previous":
            call = ("POST", "/me/player/previous", None)
        elif action == "seek":
            call = ("PUT", "/me/player/seek", {"position_ms": max(0, int(value or 0))})
        elif action == "volume":
            if not supports_volume:
                return {"ok": False, "error": "This Spotify device does not allow volume control."}
            call = ("PUT", "/me/player/volume", {"volume_percent": min(100, max(0, int(value or 0)))})
        else:
            return {"ok": False, "error": "Unknown action."}

        try:
            status, data = self.sp.api(*call)
        except RateLimited:
            return {"ok": False, "error": "Spotify is rate limiting. Try again in a moment."}
        except NotAuthed:
            return {"ok": False, "error": "Not logged in to Spotify."}
        except OSError:
            self._set(online=False)
            return {"ok": False, "error": "Offline."}
        if status in (200, 202, 204):
            now = time.time()
            with self.lock:  # optimistic update; the next poll confirms it
                if action in ("play", "pause"):
                    if self.state["is_playing"]:
                        self.state["progress_ms"] += int((now - self.sampled_at) * 1000)
                    self.sampled_at = now
                    self.state["is_playing"] = action == "play"
                    self.paused_since = None if action == "play" else now
                elif action == "seek":
                    self.state["progress_ms"] = call[2]["position_ms"]
                    self.sampled_at = now
                elif action == "volume":
                    self.state["volume"] = call[2]["volume_percent"]
            threading.Timer(0.5, self.wake.set).start()
            return {"ok": True}
        if status == 404:
            return {"ok": False, "error": "No active Spotify device. Start playback in a Spotify app first."}
        reason = ((data or {}).get("error") or {}).get("message") or ("HTTP %s" % status)
        return {"ok": False, "error": "Spotify refused: %s" % reason}


# --------------------------------------------------------------------------
# Demo mode
# --------------------------------------------------------------------------

_DEMO_LINES = [
    "Streetlights hum a quiet tune",
    "Paper lanterns chase the moon",
    "Every window holds a glow",
    "Counting stories as we go",
    "Hold the night a little longer",
    "Let the morning take its time",
    "Footsteps echo, soft and slow",
    "Down the lanes we used to know",
    "Paper lanterns in a row",
    "Carry us wherever they go",
    "Hold the night a little longer",
    "This long line is here to check that wrapping works when a lyric runs past the column width",
    "Let the morning take its time",
    "And we drift on",
    "",
    "Paper lanterns, fading slow",
]

DEMO_TRACKS = [
    {
        "id": "demo-1", "title": "Paper Lanterns", "artist": "The Night Shift",
        "first_artist": "The Night Shift", "album": "Demo Mode", "art": "/demo/art/1.svg",
        "duration_ms": 84000,
        "lyrics": {"status": "synced",
                   "lines": [{"t": 5000 + i * 4600, "text": s} for i, s in enumerate(_DEMO_LINES)]},
    },
    {
        "id": "demo-2", "title": "Slow Tide (plain lyrics only)", "artist": "Harbor & Vale, Guest Singer",
        "first_artist": "Harbor & Vale", "album": "Demo Mode", "art": "/demo/art/2.svg",
        "duration_ms": 45000,
        "lyrics": {"status": "plain", "text": "\n".join(
            ["The tide comes in, the tide goes out", "I keep my shoes above the line",
             "", "A gull is laughing at my doubt", "The afternoon is doing fine",
             "", "Slow tide, slow tide", "Take the long way to the shore"] * 3)},
    },
    {
        "id": "demo-3", "title": "Blueprint", "artist": "Quiet Machines",
        "first_artist": "Quiet Machines", "album": "Demo Mode", "art": "/demo/art/3.svg",
        "duration_ms": 30000, "lyrics": {"status": "instrumental"},
    },
    {
        "id": "demo-4", "title": "A Very Long Track Title That Has To Be Cut Off Somewhere Sensible",
        "artist": "Nobody In Particular", "first_artist": "Nobody In Particular",
        "album": "Demo Mode", "art": None, "duration_ms": 30000,
        "lyrics": {"status": "not_found"},
    },
]

DEMO_ART_COLORS = {"1": ("#ff9a3c", "#7a1f5c"), "2": ("#2bb3a3", "#123a6b"), "3": ("#8f7bff", "#1a1440")}


class DemoPlayer:
    mode = "demo"
    NOT_SIMULATED = ("play_music", "add_to_queue", "get_queue", "set_liked", "play_liked_songs",
                     "list_playlists", "add_to_playlist", "create_playlist", "recently_played",
                     "top_music", "set_mode", "devices")

    def __getattr__(self, name):
        if name in self.NOT_SIMULATED:
            return lambda *args, **kwargs: "Failed: this is not available in demo mode."
        raise AttributeError(name)

    def __init__(self):
        self.lock = threading.Lock()
        self.idx = 0
        self.playing = True
        self.pos = 0.0
        self.anchor = time.time()
        self.paused_since = None
        self.volume = 50

    def _advance(self):
        now = time.time()
        if self.playing:
            self.pos += (now - self.anchor) * 1000
        self.anchor = now
        while self.pos >= DEMO_TRACKS[self.idx]["duration_ms"]:
            self.pos -= DEMO_TRACKS[self.idx]["duration_ms"]
            self.idx = (self.idx + 1) % len(DEMO_TRACKS)

    def _public(self, t):
        return {k: v for k, v in t.items() if k != "lyrics"}

    def current_track(self):
        with self.lock:
            self._advance()
            return DEMO_TRACKS[self.idx]

    def snapshot(self):
        with self.lock:
            self._advance()
            return {
                "mode": "demo", "setup": "ok", "online": True, "active": True,
                "track": self._public(DEMO_TRACKS[self.idx]), "is_playing": self.playing,
                "progress_ms": int(self.pos), "age_ms": 0,
                "paused_for_s": int(time.time() - self.paused_since) if self.paused_since else 0,
                "volume": self.volume, "supports_volume": True, "device": "Demo", "note": None,
            }

    def play_songs(self, queries):
        self.control("next")
        return "Demo mode: pretended to play %d songs and skipped to the next demo track." % len(queries)

    def play_playlist(self, name):
        self.control("next")
        return "Demo mode: pretended to start the playlist %s." % name

    def control(self, action, value=None):
        with self.lock:
            self._advance()
            if action == "toggle":
                action = "pause" if self.playing else "play"
            if action == "play":
                self.playing, self.paused_since = True, None
            elif action == "pause":
                self.playing, self.paused_since = False, time.time()
            elif action == "next":
                self.idx, self.pos = (self.idx + 1) % len(DEMO_TRACKS), 0.0
            elif action == "previous":
                if self.pos < 3000:
                    self.idx = (self.idx - 1) % len(DEMO_TRACKS)
                self.pos = 0.0
            elif action == "seek":
                self.pos = float(min(max(0, int(value or 0)), DEMO_TRACKS[self.idx]["duration_ms"] - 1))
            elif action == "volume":
                self.volume = min(100, max(0, int(value or 0)))
            else:
                return {"ok": False, "error": "Unknown action."}
            return {"ok": True}


# --------------------------------------------------------------------------
# Lyrics (LRCLIB)
# --------------------------------------------------------------------------

_LRC_TIME = re.compile(r"\[(\d+):(\d+(?:[.:]\d+)?)\]")


def parse_lrc(text):
    lines = []
    for raw in text.splitlines():
        stamps = _LRC_TIME.findall(raw)
        if not stamps:
            continue
        body = _LRC_TIME.sub("", raw).strip()
        for mm, ss in stamps:
            lines.append({"t": int((int(mm) * 60 + float(ss.replace(":", "."))) * 1000), "text": body})
    lines.sort(key=lambda l: l["t"])
    return lines


def _normalize(rec):
    if rec.get("instrumental"):
        return {"status": "instrumental"}
    synced = parse_lrc(rec.get("syncedLyrics") or "")
    if synced:
        return {"status": "synced", "lines": synced}
    plain = (rec.get("plainLyrics") or "").strip()
    if plain:
        return {"status": "plain", "text": plain}
    return {"status": "not_found"}


def _clean_title(title):
    """Drop suffixes such as ' - Remastered 2011' and '(feat. X)' that hurt matching."""
    t = re.sub(r"\s+-\s+.*$", "", title)
    t = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", t)
    return t.strip() or title


def _lrclib(path, params):
    status, body, _ = http("GET", LRCLIB + path + "?" + urllib.parse.urlencode(params), timeout=10)
    if status == 404:
        return None
    if status != 200:
        raise OSError("LRCLIB HTTP %s" % status)
    return parse_json(body)


class Lyrics:
    def __init__(self):
        self.lock = threading.Lock()
        self.locks = {}

    def get(self, track):
        if "lyrics" in track:  # demo tracks carry their own
            return track["lyrics"]
        key = re.sub(r"[^A-Za-z0-9]", "", str(track["id"]))[:64] or "unknown"
        with self.lock:
            lock = self.locks.setdefault(key, threading.Lock())
        with lock:  # one lookup per track at a time
            path = LYRICS_CACHE / (key + ".json")
            if path.exists():
                try:
                    return json.loads(path.read_text(encoding="utf-8"))
                except (ValueError, OSError):
                    pass
            try:
                result = self._lookup(track)
            except (OSError, ValueError) as e:
                print("lyrics error:", repr(e))
                return {"status": "error"}  # not cached, so it is retried later
            try:
                LYRICS_CACHE.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(result), encoding="utf-8")
            except OSError:
                pass
            return result

    def _lookup(self, track):
        seconds = round(track["duration_ms"] / 1000)
        rec = _lrclib("/get", {
            "track_name": track["title"], "artist_name": track["first_artist"],
            "album_name": track["album"], "duration": seconds,
        })
        if rec:
            result = _normalize(rec)
            if result["status"] != "not_found":
                return result
        best = None
        for title in dict.fromkeys([track["title"], _clean_title(track["title"])]):
            found = _lrclib("/search", {"track_name": title, "artist_name": track["first_artist"]}) or []
            for cand in found:
                if abs((cand.get("duration") or 0) - seconds) > 3:
                    continue
                result = _normalize(cand)
                if result["status"] == "synced":
                    return result
                if result["status"] != "not_found" and best is None:
                    best = result
        return best or {"status": "not_found"}


# --------------------------------------------------------------------------
# Dial events
# --------------------------------------------------------------------------

class Events:
    """Fans dial events out to every connected page (server-sent events).

    The server only relays them. The page decides what a turn or press means.
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.subs = set()

    def subscribe(self):
        q = queue.Queue(maxsize=200)
        with self.lock:
            self.subs.add(q)
        return q

    def unsubscribe(self, q):
        with self.lock:
            self.subs.discard(q)

    def publish(self, event):
        with self.lock:
            subs = list(self.subs)
        for q in subs:
            try:
                q.put_nowait(event)
            except queue.Full:
                pass


# --------------------------------------------------------------------------
# HTTP server
# --------------------------------------------------------------------------

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8", ".svg": "image/svg+xml",
    ".png": "image/png", ".ico": "image/x-icon", ".json": "application/json",
}


def message_page(title, detail):
    esc = lambda s: s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return ("<!doctype html><meta charset=utf-8><title>Desk Player</title>"
            "<body style='background:#000;color:#eee;font:20px system-ui;padding:8vh 8vw'>"
            "<h1>%s</h1><p>%s</p><p><a style='color:#8cf' href='/'>Back to the player</a></p>"
            % (esc(title), esc(detail)))


class Handler(BaseHTTPRequestHandler):
    server_version = "DeskPlayer/0.1"
    protocol_version = "HTTP/1.1"
    app = None  # set in main()

    def log_message(self, fmt, *args):
        if self.path.startswith("/api/state"):
            return
        if self.path.startswith("/callback"):  # keep login codes out of the log
            return
        super().log_message(fmt, *args)

    # -- helpers ----------------------------------------------------------

    def send_body(self, status, body, ctype, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, obj, status=200):
        self.send_body(status, json.dumps(obj).encode("utf-8"), "application/json")

    def send_html(self, html, status=200):
        self.send_body(status, html.encode("utf-8"), "text/html; charset=utf-8")

    def redirect(self, location):
        self.send_body(302, b"", "text/plain", {"Location": location})

    # -- routes -----------------------------------------------------------

    def do_GET(self):
        try:
            self.route_get()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def route_get(self):
        url = urllib.parse.urlsplit(self.path)
        q = urllib.parse.parse_qs(url.query)
        path = url.path
        app = self.app

        if path == "/api/state":
            state = app["player"].snapshot()
            state["timer"] = app["timers"].snapshot() if app["timers"] else None
            state["assistant"] = app["assistant"] is not None
            state["voice"] = app["voice"].snapshot() if app["voice"] else None
            state["notice"] = app["notice"].snapshot() if app.get("notice") else None
            return self.send_json(state)

        if path == "/api/lyrics":
            track = app["player"].current_track()
            want = (q.get("id") or [""])[0]
            if not track or str(track["id"]) != want:
                return self.send_json({"status": "stale"})
            return self.send_json(app["lyrics"].get(track))

        if path == "/api/next":
            find = getattr(app["player"], "next_track", None)
            return self.send_json({"next": find() if find else None})

        if path == "/api/chat":
            return self.send_json(app["assistant"].chat() if app["assistant"] else {"log": []})

        if path == "/api/events":
            return self.stream_events()

        if path == "/login":
            sp = app["spotify"]
            if sp is None:
                return self.send_html(message_page("Demo mode", "Login is not used in demo mode."))
            if not sp.client_id:
                return self.send_html(message_page(
                    "Client ID missing", "Add your Spotify Client ID to config.json and restart the server."), 400)
            return self.redirect(sp.begin_login())

        if path == "/callback":
            sp = app["spotify"]
            if sp is None:
                return self.redirect("/")
            if "error" in q:
                return self.send_html(message_page("Spotify login was cancelled", q["error"][0]), 400)
            try:
                sp.finish_login((q.get("code") or [""])[0], (q.get("state") or [""])[0])
            except (ValueError, NotAuthed) as e:
                return self.send_html(message_page("Spotify login failed", str(e)), 400)
            except OSError:
                return self.send_html(message_page("Spotify login failed", "Could not reach Spotify. Check the network."), 502)
            app["player"].wake.set()
            return self.redirect("/")

        if path.startswith("/demo/art/"):
            colors = DEMO_ART_COLORS.get(path.rsplit("/", 1)[1].split(".")[0])
            if not colors:
                return self.send_body(404, b"not found", "text/plain")
            svg = ("<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'>"
                   "<defs><linearGradient id='g' x1='0' y1='0' x2='1' y2='1'>"
                   "<stop offset='0' stop-color='%s'/><stop offset='1' stop-color='%s'/>"
                   "</linearGradient></defs><rect width='100' height='100' fill='url(#g)'/>"
                   "<circle cx='50' cy='50' r='22' fill='none' stroke='#fff' stroke-opacity='.5' stroke-width='3'/>"
                   "</svg>" % colors)
            return self.send_body(200, svg.encode("utf-8"), "image/svg+xml")

        if path == "/api/backgrounds":
            try:
                names = sorted(p.name for p in BACKGROUNDS.iterdir()
                               if p.is_file() and p.suffix.lower() in IMAGE_TYPES and not p.name.startswith("."))
            except OSError:
                names = []
            return self.send_json({"images": ["/backgrounds/" + urllib.parse.quote(n) for n in names]})

        if path.startswith("/backgrounds/"):
            target = (BACKGROUNDS / urllib.parse.unquote(path[len("/backgrounds/"):])).resolve()
            ctype = IMAGE_TYPES.get(target.suffix.lower())
            if BACKGROUNDS.resolve() not in target.parents or not target.is_file() or not ctype:
                return self.send_body(404, b"not found", "text/plain")
            return self.send_body(200, target.read_bytes(), ctype)

        # static files
        rel = "index.html" if path == "/" else path.lstrip("/")
        target = (WEB / rel).resolve()
        if WEB.resolve() not in target.parents or not target.is_file():
            return self.send_body(404, b"not found", "text/plain")
        ctype = CONTENT_TYPES.get(target.suffix, "application/octet-stream")
        return self.send_body(200, target.read_bytes(), ctype)

    def stream_events(self):
        events = self.app["events"]
        q = events.subscribe()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while True:
                try:
                    chunk = b"data: " + json.dumps(q.get(timeout=15)).encode("utf-8") + b"\n\n"
                except queue.Empty:
                    chunk = b": ping\n\n"  # keeps the connection alive, and detects a closed page
                self.wfile.write(chunk)
                self.wfile.flush()
        except OSError:
            pass
        finally:
            events.unsubscribe(q)

    def do_POST(self):
        try:
            self.route_post()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def route_post(self):
        # Only the page served by this server may send commands.
        origin = self.headers.get("Origin")
        if origin and urllib.parse.urlsplit(origin).netloc != self.headers.get("Host"):
            return self.send_json({"ok": False, "error": "Cross-origin request refused."}, 403)
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > 65536:
            return self.send_json({"ok": False, "error": "Request too large."}, 413)
        body = parse_json(self.rfile.read(length)) if length else None

        if urllib.parse.urlsplit(self.path).path == "/api/control":
            if not isinstance(body, dict):
                return self.send_json({"ok": False, "error": "Expected a JSON object."}, 400)
            try:
                result = self.app["player"].control(str(body.get("action")), body.get("value"))
            except (TypeError, ValueError):
                result = {"ok": False, "error": "Bad value."}
            return self.send_json(result)
        if urllib.parse.urlsplit(self.path).path == "/api/assistant":
            text = str(body.get("text", "")).strip() if isinstance(body, dict) else ""
            if not text:
                return self.send_json({"ok": False, "error": "Say or type something first."}, 400)
            if self.app["assistant"] is None:
                return self.send_json({"ok": False, "error": self.app["assistant_error"]})
            return self.send_json(self.app["assistant"].ask(text[:2000]))

        if urllib.parse.urlsplit(self.path).path == "/api/email":  # Send or Cancel on the draft shown
            if self.app["assistant"] is None or not isinstance(body, dict):
                return self.send_json({"ok": False, "error": "Email is not set up."})
            return self.send_json(self.app["assistant"].email_tap(bool(body.get("send"))))

        if urllib.parse.urlsplit(self.path).path == "/api/notice/dismiss":  # the reminder on screen was tapped
            if self.app.get("notice"):
                self.app["notice"].clear()
            return self.send_json({"ok": True})

        if urllib.parse.urlsplit(self.path).path == "/api/timer/cancel":
            if self.app["timers"]:
                self.app["timers"].cancel()
            return self.send_json({"ok": True})

        if urllib.parse.urlsplit(self.path).path == "/api/voice":
            if self.app["voice"] is None or not isinstance(body, dict):
                return self.send_json({"ok": False, "error": "Voice is not set up on this device."})
            if body.get("end"):  # the chat window was closed
                self.app["voice"].end_conversation()
            if "muted" in body:
                self.app["voice"].set_muted(bool(body.get("muted")))
            return self.send_json({"ok": True})

        if urllib.parse.urlsplit(self.path).path == "/api/dial":
            kind = body.get("type") if isinstance(body, dict) else None
            if kind == "turn":
                try:
                    steps = max(-50, min(50, int(body.get("steps", 0))))
                except (TypeError, ValueError):
                    steps = 0
                if steps:
                    self.app["events"].publish({"type": "turn", "steps": steps})
            elif kind in ("press", "double", "long"):
                self.app["events"].publish({"type": kind})
            else:
                return self.send_json({"ok": False, "error": "Unknown dial event."}, 400)
            return self.send_json({"ok": True})
        return self.send_json({"ok": False, "error": "Not found."}, 404)


def reminders_brief_s():
    import reminders
    return reminders.BRIEF_LIFE_S


def notify(shown, speech, listen=True, brief=False):
    """Bring something up without being asked: on the screen until dismissed (brief: for a few
    seconds only), and spoken if there is something to say and a voice to say it with."""
    app = Handler.app
    app["notice"].show(shown, brief)
    app["events"].publish({"type": "notice"})
    if brief:  # the page hears about it going away without waiting for its next look
        t = threading.Timer(reminders_brief_s() + 0.3, lambda: app["events"].publish({"type": "notice"}))
        t.daemon = True
        t.start()
    if app["voice"] is not None:
        app["voice"].announce(shown, speech, app["notice"].clear, listen)
    elif app["assistant"] is not None:
        app["assistant"].announce(shown, speech)


def main():
    ap = argparse.ArgumentParser(description="Desk Player server")
    ap.add_argument("--demo", action="store_true", help="fake playback, no Spotify account needed")
    ap.add_argument("--port", type=int, help="override the port from config.json")
    args = ap.parse_args()

    cfg = load_config()
    port = args.port or int(cfg["port"])
    demo = args.demo or bool(cfg["demo"])
    redirect_uri = cfg["redirect_uri"] or "http://127.0.0.1:%d/callback" % port

    if demo:
        spotify, player = None, DemoPlayer()
    else:
        spotify = Spotify(str(cfg["client_id"]).strip(), redirect_uri)
        player = SpotifyPlayer(spotify, cfg["poll_seconds"])
    Handler.app = {"spotify": spotify, "player": player, "lyrics": Lyrics(), "events": Events(),
                   "assistant": None, "timers": None, "voice": None, "notice": None,
                   "assistant_error": "Add anthropic_api_key to config.json to use the assistant."}
    key = str(cfg["anthropic_api_key"]).strip()
    if key:
        try:
            import assistant  # needs the anthropic package; the player works without it
            Handler.app["timers"] = assistant.Timers()
            # ElevenLabs v3 and v4 act on tags such as [laughs]; other voices would read them aloud.
            sharing, sender = None, None
            if cfg["files"]:
                import files
                sharing = files.Files()
                if not sharing.available():
                    print("File sharing is off: iCloud Drive was not found on this computer.")
                    sharing = None
            by_app = str(cfg["email_via"]).lower().strip() == "mail_app"
            address = str(cfg["email_address"]).strip()
            if by_app or (address and str(cfg["email_app_password"]).strip()):
                import mail
                address = address or mail.mail_app_address()
                if address:
                    sender = mail.Mail(address, cfg["email_app_password"], ROOT / "contacts.json",
                                       cfg["email_name"], str(cfg["email_smtp_host"]), via=cfg["email_via"])
                else:
                    print("Email is off: the Mail app has no account to send from.")
            minder, diary = None, None
            phone = None
            if cfg["reminders"] or cfg["calendar"] or cfg["call_screening"]:
                import reminders
                Handler.app["notice"] = reminders.Notice()
            if cfg["reminders"]:
                minder = reminders.Reminders(ROOT / "reminders.json", notify)
            if cfg["calendar"]:
                import agenda
                diary = agenda.Agenda(notify, cfg["event_heads_up_minutes"])
                if not diary.available():
                    print("Calendar is off: it needs a Mac with the Swift compiler.")
                    diary = None
            if cfg["call_screening"] and str(cfg["calls_agent_id"]).strip():
                import calls
                # News about calls only flashes up at the top; reminders and events stay until tapped.
                phone = calls.Calls(cfg, lambda shown, speech, listen=True: notify(shown, speech, listen, brief=True),
                                    ROOT / "cache" / "calls.json")
                if minder and phone.can_ring:
                    minder.ring = phone.ring  # reminders the owner asked to be called for
            tags = bool(cfg["voice"]) and str(cfg["elevenlabs_model"]).startswith(("eleven_v3", "eleven_v4"))
            Handler.app["assistant"] = assistant.Assistant(
                key, cfg["assistant_model"], cfg["assistant_effort"], player, Handler.app["timers"], tags,
                bool(cfg["web_search"]),
                assistant.Memory(ROOT / "memory.json") if cfg["memory"] else None,
                ROOT / "cache" / "chat.json", sharing, sender, minder, diary, phone)
            print("Assistant ready (%s)%s%s%s%s." % (cfg["assistant_model"], ", file sharing" if sharing else "",
                                                     ", email" if sender else "", ", reminders" if minder else "",
                                                     ", calendar" if diary else ""))
            if phone:
                # Requests the owner makes on a call with her.
                phone.answer = lambda text: Handler.app["assistant"].ask_phone(text, str(cfg["owner_name"]).strip())
                print("Call screening is on.")
            for service in (minder, diary, phone):  # started last: they may speak up straight away
                if service:
                    threading.Timer(15, service.start).start()
        except ImportError as e:
            Handler.app["assistant_error"] = "The assistant needs the anthropic package (see README)."
            print("Assistant disabled:", e)
    if cfg["voice"] and Handler.app["assistant"]:
        try:
            import voice  # needs the packages in requirements-voice.txt
            Handler.app["voice"] = voice.Voice(cfg, Handler.app["assistant"], player, Handler.app["events"],
                                               ROOT / "cache" / "voice.json")
            Handler.app["voice"].start()
        except (ImportError, OSError) as e:  # OSError: the audio library is missing
            print("Voice disabled:", e)
    elif cfg["voice"]:
        print("Voice needs the assistant; it is off.")

    server = ThreadingHTTPServer((cfg["host"], port), Handler)
    server.daemon_threads = True
    print("Desk Player (%s mode) at http://127.0.0.1:%d/" % ("demo" if demo else "Spotify", port))
    if not demo and not spotify.client_id:
        print("No client_id in config.json yet. Copy config.example.json to config.json and fill it in.")
    elif not demo and not spotify.authed:
        print("Not logged in. Open http://127.0.0.1:%d/login in a browser on this machine." % port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
