"""Voice for the desk player: wake word, speech to text, the assistant, spoken reply.

The wake word runs on this machine; audio is kept in memory only and is never written to
disk. Speech to text runs locally ("moonshine/...", "whisper/...") or at ElevenLabs
("elevenlabs/scribe_v2"), in which case the recorded request, and nothing before the wake
word, is sent there. The transcript goes to the assistant (Claude), and the reply text goes
to ElevenLabs when spoken replies are configured.

When the assistant expects an answer (it asked something, or a chat is under way), the
microphone keeps listening for a few seconds after the reply, so the owner can answer
without the wake word. Quick commands get one reply and the conversation ends there.

Needs the packages in requirements-voice.txt. server.py imports this module only when
"voice" is true in config.json, and keeps running without it.
"""

import collections
import hashlib
import io
import json
import os
import queue
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import wave

import numpy as np
import sounddevice as sd

RATE = 16000
FRAME = 1280             # 80 ms, the step openWakeWord works in
FRAME_S = FRAME / RATE

# ---- tuning ---------------------------------------------------------------
CLIP_FRAMES = 25         # two seconds: what is kept of a wake-up when save_wake_clips is on
OFFLINE_REPLY = "The wifi's down, so I can't help right now."
NO_SPEECH_S = 3.0        # give up if nothing is said this long after the wake word
END_SILENCE_S = 0.8      # stop recording after this much silence
MAX_RECORD_S = 20.0
MIN_SPEECH_S = 0.25      # less speech than this is treated as noise
ECHO_GUARD_S = 0.3       # after speaking, ignore the microphone this long (the reply's tail)
LOCAL_FALLBACK = "moonshine/base"  # used when ElevenLabs speech to text fails
# Said on its own, one of these ends the conversation after the reply.
_END = r"(no|ok|okay|thanks|thank you|that's all|that is all|that's it|never ?mind|i'm good|goodbye|bye|good night|claudia)"
END_PHRASE = re.compile(r"^%s( %s)*$" % (_END, _END))


# Her own "yeah?" / "mm-hm?" as speech to text writes it, at the start of what was heard.
OWN_ACK = re.compile(r"^\W*(yeah|yea|yes|yep|yup|uh[- ]?huh|m+[- ]?h+m+|mhm+|h+m+)\b[\s?.!,;:\u2026-]*", re.I)


def without_ack(text):
    """What was heard, minus her own short answer if the microphone caught it."""
    return OWN_ACK.sub("", text or "", count=1).strip()


def is_goodbye(text):
    words = " ".join(re.sub(r"[^a-z' ]", " ", text.lower().replace("\u2019", "'")).split())
    return bool(END_PHRASE.match(words)) and words not in ("no", "ok", "okay", "claudia")


VAD_SPEECH = 0.5         # voice-activity score above which a frame counts as speech
TTS_RATE = 24000         # ElevenLabs "pcm_24000"
ELEVENLABS = "https://api.elevenlabs.io/v1/text-to-speech/%s?output_format=pcm_%d"
ELEVENLABS_STT = "https://api.elevenlabs.io/v1/speech-to-text"


def stretch(pcm, speed, rate):
    """Change the speed of int16 speech without changing its pitch (WSOLA).

    Overlapping 40 ms pieces are laid down closer together (or further apart); each piece is
    taken from where it lines up best with the end of the one before, which avoids warble.
    """
    if abs(speed - 1.0) < 0.01 or len(pcm) < rate // 5:
        return pcm
    n = int(rate * 0.04) // 2 * 2
    hop, tol = n // 2, int(rate * 0.008)
    x = np.concatenate([np.zeros(tol, np.float32), pcm.astype(np.float32), np.zeros(n + tol, np.float32)])
    window = np.hanning(n + 1)[:n].astype(np.float32)
    count = int((len(pcm) - n) / (hop * speed))
    out = np.zeros(count * hop + n, np.float32)
    at = tol
    for k in range(count):
        if k:
            ideal = tol + int(k * hop * speed)
            follow = x[at + hop:at + hop + n]  # what would naturally come next
            area = x[ideal - tol:ideal + tol + n]
            at = ideal - tol + int(np.argmax(np.correlate(area, follow, "valid")))
        out[k * hop:k * hop + n] += x[at:at + n] * window
    return np.clip(out, -32768, 32767).astype(np.int16)


class Voice:
    """States: starting, idle (waiting for the wake word), listening, thinking, speaking,
    muted, error."""

    def __init__(self, cfg, assistant, player, events, state_path):
        self.cfg = cfg
        self.assistant = assistant
        self.player = player
        self.events = events
        self.state_path = state_path
        self.lock = threading.Lock()
        self.state = "starting"
        self.error = None
        self.muted = self._load_muted()
        self.changed = threading.Event()  # set when muted changes
        self.frames = queue.Queue(maxsize=125)  # 10 s
        self.stop = False        # set to end the conversation in progress
        self.stt_warned = False
        self.offline = False     # the last wake-up found no internet
        self.stream = None
        self.announcements = queue.Queue()  # things to say unasked: (shown, speech, answered)
        self.acks = []           # short "I'm listening" clips in her voice, ready to play
        self.wake_name = os.path.splitext(os.path.basename(str(cfg["wake_word"])))[0]
        self.phrase = self.wake_name.split("_v0")[0].replace("_", " ")

    # ---- public -------------------------------------------------------------

    def start(self):
        threading.Thread(target=self._run, name="voice", daemon=True).start()

    def snapshot(self):
        with self.lock:
            return {"state": self.state, "muted": self.muted, "phrase": self.phrase,
                    "error": self.error}

    def set_muted(self, muted):
        with self.lock:
            self.muted = bool(muted)
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(json.dumps({"muted": self.muted}))
        except OSError:
            pass
        self.changed.set()
        if self.muted:
            self._set("muted")

    def announce(self, shown, speech, answered=None, listen=True):
        """Say something without being asked (a reminder). speech None: show it only.
        answered() is called if the owner replies to it; listen False: say it and do not
        wait for a reply."""
        self.announcements.put((shown, speech, answered, listen))

    def end_conversation(self):
        """Stop listening or speaking now and go back to waiting for the wake word."""
        self.stop = True

    # ---- state --------------------------------------------------------------

    def _load_muted(self):
        try:
            return bool(json.loads(self.state_path.read_text()).get("muted"))
        except (OSError, ValueError, AttributeError):
            return False

    def _set(self, state, error=None, **extra):
        with self.lock:
            self.state = state
            self.error = error
        event = {"type": "voice", "state": state}
        if error:
            event["error"] = error
        event.update(extra)
        self.events.publish(event)

    # ---- models -------------------------------------------------------------

    def _load(self):
        import openwakeword
        from openwakeword.model import Model
        from openwakeword.vad import VAD

        wake = str(self.cfg["wake_word"])
        models = os.path.join(os.path.dirname(openwakeword.__file__), "resources", "models")
        if not os.path.exists(os.path.join(models, "melspectrogram.onnx")) or (
                not wake.endswith(".onnx") and not any(
                    f.startswith(wake) and f.endswith(".onnx") for f in os.listdir(models))):
            # First run: fetch the shared feature models (and the ready-made wake word).
            openwakeword.utils.download_models([wake if not wake.endswith(".onnx") else "hey_jarvis"])
        self.wake = Model(wakeword_models=[wake], inference_framework="onnx")
        self.vad = VAD()

        kind, _, name = str(self.cfg["stt_model"]).partition("/")
        if kind == "elevenlabs":
            try:
                local = self._local_stt(*LOCAL_FALLBACK.split("/"))
            except Exception as e:  # the local packages are optional in this mode
                print("No local speech to text to fall back on:", repr(e))
                local = None

            def transcribe(audio):
                try:
                    return self._scribe(audio, name)
                except Exception as e:
                    detail = e.read(300).decode("utf-8", "replace") if isinstance(e, urllib.error.HTTPError) else ""
                    print("ElevenLabs speech to text failed:", repr(e), detail)
                    if local is None:
                        raise
                    if not self.stt_warned:
                        self.stt_warned = True
                        self._set("thinking", "ElevenLabs speech to text failed; using the built-in one.")
                    return local(audio)
            self.transcribe = transcribe
        else:
            self.transcribe = self._local_stt(kind, name)

    def _local_stt(self, kind, name):
        """A function from float32 audio at 16 kHz to text, running on this machine."""
        if kind == "moonshine":
            import tokenizers
            import moonshine_onnx
            model = moonshine_onnx.MoonshineOnnxModel(model_name=name)
            tok = tokenizers.Tokenizer.from_file(str(moonshine_onnx.ASSETS_DIR / "tokenizer.json"))
            transcribe = lambda audio: tok.decode_batch(model.generate(audio[None, :]))[0].strip()
        elif kind == "whisper":
            from pywhispercpp.model import Model as Whisper
            model = Whisper(name, print_realtime=False, print_progress=False)
            transcribe = lambda audio: " ".join(s.text for s in model.transcribe(audio)).strip()
        else:
            raise ValueError('stt_model must look like "elevenlabs/scribe_v2", "moonshine/base" or "whisper/base.en"')
        transcribe(np.zeros(RATE, dtype=np.float32))  # warm up
        return transcribe

    def _scribe(self, audio, model):
        """Transcribe with ElevenLabs. The audio is sent as a WAV file built in memory."""
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes((np.clip(audio, -1, 1) * 32767).astype(np.int16).tobytes())
        mark = uuid.uuid4().hex
        fields = [("model_id", model), ("language_code", "en"), ("tag_audio_events", "false")]
        # Names it should recognise and spell this way ("2hollis", not "Two Hollis").
        # ElevenLabs takes at most 100, each under 50 characters.
        words = [" ".join(str(w).split())[:49] for w in self.cfg.get("stt_keywords") or []]
        fields += [("keyterms", w) for w in words if w][:100]
        body = b"".join(
            ('--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n' % (mark, k, v)).encode()
            for k, v in fields)
        body += ('--%s\r\nContent-Disposition: form-data; name="file"; filename="request.wav"\r\n'
                 'Content-Type: audio/wav\r\n\r\n' % mark).encode() + buf.getvalue() + \
            ("\r\n--%s--\r\n" % mark).encode()
        req = urllib.request.Request(
            ELEVENLABS_STT, data=body, method="POST",
            headers={"xi-api-key": str(self.cfg["elevenlabs_api_key"]).strip(),
                     "Content-Type": "multipart/form-data; boundary=" + mark})
        with urllib.request.urlopen(req, timeout=15) as resp:
            return str(json.loads(resp.read()).get("text") or "").strip()

    # ---- microphone ---------------------------------------------------------

    def _open_mic(self):
        if self.stream is not None:
            return

        def callback(indata, frames, when, status):
            try:
                self.frames.put_nowait(indata[:, 0].copy())
            except queue.Full:
                pass

        self.stream = sd.InputStream(samplerate=RATE, channels=1, dtype="int16", blocksize=FRAME,
                                     device=self.cfg["mic_device"] or None, callback=callback)
        self.stream.start()

    def _close_mic(self):
        if self.stream is not None:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass
            self.stream = None
        self._drain()

    def _drain(self):
        while True:
            try:
                self.frames.get_nowait()
            except queue.Empty:
                return

    def _frame(self, timeout=2.0):
        try:
            return self.frames.get(timeout=timeout)
        except queue.Empty:
            return None

    # ---- main loop ----------------------------------------------------------

    def _run(self):
        try:
            self._load()
        except Exception as e:  # missing package, model download failed, bad config
            print("Voice disabled:", repr(e))
            self._set("error", "Voice could not start: %s" % e)
            return
        print('Voice ready: say "%s".' % self.phrase)
        threading.Thread(target=self._load_acks, daemon=True).start()
        threshold = float(self.cfg["wake_threshold"])
        patience = max(1, int(self.cfg.get("wake_patience") or 1))
        near, near_at = 0.0, 0.0  # highest score of a wake attempt that fell short, for the log
        hits = 0  # frames in a row over the threshold; a one-frame spike (music, a cough) is not the phrase
        recent = collections.deque(maxlen=CLIP_FRAMES)  # the last two seconds, for _save_clip
        while True:
            try:
                due = self.announcements.get_nowait()
            except queue.Empty:
                due = None
            if due:
                hears = False
                if not self.muted:
                    try:
                        self._open_mic()
                        hears = True
                    except Exception:
                        pass
                try:
                    self._announce(*due[:3], listen=hears and due[3])
                except Exception as e:
                    print("Announcement failed:", repr(e))
                    self._set("muted" if self.muted else "idle", ended=True, turns=0)
                if hears:
                    self._drain()
                    self.wake.reset()
                hits, near, near_at = 0, 0.0, 0.0
                recent.clear()
                continue
            if self.muted:
                self._close_mic()  # really off: the microphone is released
                if self.state != "muted":
                    self._set("muted")
                self.changed.clear()
                if self.muted:
                    self.changed.wait(2.0)  # wakes for unmuting, or to look for something to announce
                continue
            try:
                self._open_mic()
            except Exception as e:
                self._set("error", "No microphone: %s" % e)
                time.sleep(10)
                # The list of sound devices is read once, when the sound library starts. If a
                # device has come or gone since (an iPhone offering its microphone, a headset),
                # the list is stale and opening keeps failing, so read it again.
                try:
                    sd._terminate()
                    sd._initialize()
                except Exception as again:
                    print("Could not restart the sound library:", repr(again))
                continue
            if self.state != "idle":
                self._set("idle")
            frame = self._frame()
            if frame is None:  # the device stopped delivering audio; reopen it
                self._close_mic()
                continue
            recent.append(frame)
            score = max(self.wake.predict(frame).values())
            hits = hits + 1 if score >= threshold else 0
            # Near misses go in the log (scores only, no audio), to tell "too quiet under the
            # music" from "heard nothing at all" when the owner says it did not wake.
            if score >= 0.1:
                near, near_at = max(near, score), near_at or time.time()
            if near_at and time.time() - near_at > 2.5:
                if hits == 0:
                    print("Voice: near miss, peak %.2f (wakes at %.2f for %d frames)." % (near, threshold, patience))
                near, near_at = 0.0, 0.0
            if hits >= patience:
                hits, near, near_at = 0, 0.0, 0.0
                clip, turns = np.concatenate(recent), 0
                recent.clear()
                try:
                    turns = self._conversation(score)
                except Exception as e:
                    print("Voice turn failed:", repr(e))
                    self._set("idle", "Voice hit a problem: %s" % e, ended=True, turns=0)
                self._save_clip(clip, bool(turns) and not self.offline, score)
                self._drain()
                self.wake.reset()

    def _online(self):
        """False if the internet is clearly down. Slow or unclear answers count as up."""
        result = []

        def check():
            try:
                socket.create_connection(("api.elevenlabs.io", 443), timeout=1.5).close()
                result.append(True)
            except OSError:
                result.append(False)
        t = threading.Thread(target=check, daemon=True)
        t.start()
        t.join(1.5)
        return not result or result[0]

    def _say_offline(self):
        """Answer in text only: with no internet she can neither understand nor speak."""
        print("Voice: woke but the internet is down.")
        self.offline = True
        self.assistant.say(OFFLINE_REPLY)
        self._set("speaking", reply=OFFLINE_REPLY)
        time.sleep(4.0)  # leave the text on screen for a moment

    def _conversation(self, score):
        """Exchanges until the owner stops answering. Only the first one needs the wake word."""
        self.stop = False
        self.offline = False
        if not self._online():
            self._say_offline()
            self._set("idle", ended=True, turns=1)
            return 0
        follow = float(self.cfg["follow_up_seconds"])
        restore = self._duck()
        turns, error, missed = 0, None, False
        try:
            while True:
                more, error, missed = self._turn(score, follow if turns else NO_SPEECH_S, turns > 0)
                if error is None and not missed:
                    turns += 1
                if not more or follow <= 0 or self.muted or self.stop:
                    break
                time.sleep(ECHO_GUARD_S)  # do not take the end of the reply for an answer
                self._drain()
        finally:
            restore()
        if missed and turns == 0:
            print("Voice: woke (%.2f) but heard no request." % score)
        if not self.muted:
            self._set("idle", error, ended=True, turns=turns, missed=missed and turns == 0)
        return turns

    def _announce(self, shown, speech, answered=None, listen=True):
        """Speak up unasked, then listen for an answer the way a follow-up does. With the
        microphone muted she still says it, but does not listen."""
        self.stop = False
        self.assistant.announce(shown, speech)
        if not speech:
            self._set(self.state, reply=shown)  # the page reloads the chat; nothing is said
            return
        follow = float(self.cfg["follow_up_seconds"])
        restore = self._duck()
        turns = 0
        try:
            self._speak(speech, shown, force=True)
            while listen and follow > 0 and not self.muted and not self.stop:
                time.sleep(ECHO_GUARD_S)
                self._drain()
                more, error, missed = self._turn(0.0, follow, True)
                if error is None and not missed:
                    turns += 1
                if not more:
                    break
        finally:
            restore()
        if turns and answered:
            answered()
        self._set("muted" if self.muted else "idle", ended=True, turns=max(1, turns))

    def _save_clip(self, clip, real, score):
        """Keep the two seconds that woke her, as training material for the wake word.

        save_wake_clips in config.json: "real" keeps the clip only when a request followed
        (the owner saying the phrase); "all" also keeps false wake-ups, in their own folder;
        anything else keeps nothing. Clips stay on this device, in wake_clips/.
        """
        mode = str(self.cfg.get("save_wake_clips") or "").lower()
        if mode not in ("real", "all") or (not real and mode != "all"):
            return
        try:
            folder = os.path.join(os.path.dirname(os.path.abspath(__file__)), "wake_clips", "real" if real else "false")
            os.makedirs(folder, exist_ok=True)
            name = "%s-%02d.wav" % (time.strftime("%Y%m%d-%H%M%S"), int(score * 100))
            with wave.open(os.path.join(folder, name), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(RATE)
                w.writeframes(clip.astype(np.int16).tobytes())
        except OSError as e:
            print("Could not save the wake clip:", e)

    def _turn(self, score, wait, follow):
        """One exchange: record, transcribe, ask, speak.

        Returns (more, error, missed): whether to listen for an answer afterwards, a message
        if something failed, and whether nothing was understood.
        """
        t0 = time.time()
        self._set("listening", follow=follow)
        # On the wake phrase she answers aloud that she is listening (not in a follow-up,
        # where she has just spoken). The recorder listens from halfway through it and does
        # not take her own voice for the owner speaking.
        own = 0.0 if follow else self._ack()
        audio = self._record(wait, own)
        if audio is None or self.muted or self.stop:
            return False, None, audio is None
        self._set("thinking")
        t1 = time.time()
        try:
            text = self.transcribe(audio.astype(np.float32) / 32768.0)
        except OSError:  # the internet went away after she woke
            if self._online():
                raise
            self._say_offline()
            return False, None, False
        t2 = time.time()
        if own:
            text = without_ack(text)  # the microphone hears her "yeah?" too
        if not text or self.stop:
            return False, None, not text
        self._set("thinking", heard=text)
        result = self.assistant.ask(text[:2000])
        t3 = time.time()
        if not result.get("ok") and not self._online():
            self._say_offline()
            return False, None, False
        if not result.get("ok"):
            return False, result.get("error") or "That did not work.", False
        if self.stop:
            return False, None, False
        reply = result["reply"]
        first = self._speak(result.get("speech") or reply, reply)
        # Timings only; what was said is not logged.
        print("Voice turn: wake %.2f, recorded %.1fs, transcribe %.2fs, assistant %.2fs, first audio %s"
              % (score, len(audio) / RATE, t2 - t1, t3 - t2,
                 "%.2fs" % first if first is not None else "none"), "(total %.1fs)" % (time.time() - t0))
        # The assistant decides whether an answer is likely; otherwise one exchange and done.
        return bool(result.get("follow")) and not is_goodbye(text), None, False

    def _duck(self):
        """Turn the music down while listening and speaking. Returns a function that undoes it."""
        low = int(self.cfg["listen_volume"])
        s = self.player.snapshot()
        before = s.get("volume")
        if not (s.get("is_playing") and s.get("supports_volume") and before is not None and before > low):
            return lambda: None
        threading.Thread(target=self.player.control, args=("volume", low), daemon=True).start()

        def restore():
            # Leave it alone if the request itself changed the volume.
            if self.player.snapshot().get("volume") == low:
                self.player.control("volume", before)
        return restore

    def _record(self, wait, own=0.0):
        """Record until the speaker pauses. None if nothing is said within `wait` seconds.

        `own` is the length of her spoken "yeah?", which is playing as this starts. She
        listens from halfway through it: the first half is kept but not judged. Speech heard
        from then until a little after her clip ends (the speaker starts late) may be her own voice, so it is kept as the
        possible start of a request but does not by itself count as the owner speaking;
        speech that carries on past that point does, and nothing said so far is lost.
        """
        self.vad.reset_states()
        chunks, spoke, quiet, t, speech = [], False, 0.0, 0.0, 0.0
        skip, mine, early = own / 2, (own / 2 + 0.4 if own else 0.0), False
        while t < MAX_RECORD_S + wait and not self.muted and not self.stop:
            frame = self._frame()
            if frame is None:
                break
            chunks.append(frame)
            if skip > 0:
                skip -= FRAME_S
                continue
            t += FRAME_S
            talking = self.vad.predict(frame, frame_size=640) >= VAD_SPEECH
            if talking and t <= mine:
                early, quiet = True, 0.0
            elif talking:
                spoke, quiet, speech = True, 0.0, speech + FRAME_S
            else:
                quiet += FRAME_S
                if spoke and quiet >= END_SILENCE_S:
                    break
                if not spoke:
                    if t >= wait:
                        return None
                    if early and quiet >= 0.4:
                        early = False  # that was only her own voice; nothing followed it
                    if not early:
                        chunks = chunks[-6:]  # keep half a second before the first word
        return np.concatenate(chunks) if speech >= MIN_SPEECH_S else None

    # ---- speech out ---------------------------------------------------------

    def _synth(self, text):
        """The text spoken by ElevenLabs: 16-bit samples at TTS_RATE, at the configured pace."""
        key = str(self.cfg["elevenlabs_api_key"]).strip()
        voice = str(self.cfg["elevenlabs_voice_id"]).strip()
        model = str(self.cfg["elevenlabs_model"])
        stability = max(0.0, min(1.0, float(self.cfg["speech_stability"])))
        # speech_speed is the base; quick remarks go a little faster and long explanations a
        # little slower, on top of the pace the voice and the reply's wording already give.
        words = len(text.split())
        pace = 1.05 if words <= 8 else 0.96 if words > 45 else 1.0
        speed = max(0.7, min(1.3, float(self.cfg["speech_speed"]) * pace))
        if model.startswith("eleven_v3"):
            # v3 takes only three stability levels and no style, and it ignores "speed"
            # (measured), so the audio is sped up here after it arrives.
            settings = {"stability": round(stability * 2) / 2}
        elif model.startswith("eleven_v4"):
            # v4 takes any stability and a style, but also ignores "speed" (measured).
            settings = {"stability": stability,
                        "style": max(0.0, min(1.0, float(self.cfg["speech_style"])))}
        else:
            settings = {"stability": stability,
                        "style": max(0.0, min(1.0, float(self.cfg["speech_style"]))),
                        "speed": min(1.2, speed)}
            speed = 1.0
        body = {"text": text, "model_id": model, "voice_settings": settings}
        req = urllib.request.Request(
            ELEVENLABS % (urllib.parse.quote(voice, safe=""), TTS_RATE),
            data=json.dumps(body).encode("utf-8"),
            headers={"xi-api-key": key, "Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = resp.read()
        pcm = np.frombuffer(data[:len(data) - len(data) % 2], dtype=np.int16)
        return stretch(pcm, speed, TTS_RATE)

    # ---- "I'm listening" ------------------------------------------------------

    def _load_acks(self):
        """Get the short clips she answers the wake phrase with, in her own voice.

        Each is made once at ElevenLabs and kept in cache/ack/, so answering costs nothing
        and needs no wait. Runs in the background at start; until a clip is there she
        simply does not answer aloud.
        """
        key = str(self.cfg["elevenlabs_api_key"]).strip()
        voice = str(self.cfg["elevenlabs_voice_id"]).strip()
        phrases = [str(p).strip() for p in (self.cfg.get("wake_replies") or []) if str(p).strip()]
        if not (phrases and self.cfg["speak_replies"] and key and voice):
            return
        folder = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cache", "ack")
        os.makedirs(folder, exist_ok=True)
        for phrase in phrases:
            tag = "|".join([voice, str(self.cfg["elevenlabs_model"]), str(self.cfg["speech_stability"]),
                            str(self.cfg["speech_style"]), str(self.cfg["speech_speed"]), phrase])
            path = os.path.join(folder, hashlib.sha1(tag.encode("utf-8")).hexdigest()[:16] + ".pcm")
            try:
                if not os.path.exists(path):
                    pcm = self._synth(phrase)
                    # Cut the silence around the word, so she answers at once and briefly.
                    loud = np.nonzero(np.abs(pcm.astype(np.int32)) > 0.03 * (np.abs(pcm).max() or 1))[0]
                    if len(loud):
                        pcm = pcm[max(0, loud[0] - TTS_RATE // 50):loud[-1] + TTS_RATE // 10]
                    with open(path, "wb") as f:
                        f.write(pcm.astype(np.int16).tobytes())
                self.acks.append(np.fromfile(path, dtype=np.int16))
            except Exception as e:
                print("Could not prepare the wake reply %r:" % phrase, repr(e))

    def _ack(self):
        """Say a short "yeah?" without holding anything up. Returns its length in seconds."""
        if not self.acks:
            return 0.0
        gain = max(0.0, min(1.0, float(self.cfg["speech_volume"])))
        pcm = (self.acks[int(time.time() * 1000) % len(self.acks)] * gain).astype(np.int16)
        spoken = len(pcm) / TTS_RATE
        pcm = np.concatenate([pcm, np.zeros(TTS_RATE // 5, np.int16)])

        def play():
            try:
                with sd.OutputStream(samplerate=TTS_RATE, channels=1, dtype="int16") as out:
                    out.write(pcm)
            except Exception as e:
                print("Wake reply failed:", repr(e))
        threading.Thread(target=play, daemon=True).start()
        return spoken

    def _speak(self, text, shown=None, force=False):
        """Speak with ElevenLabs. Returns seconds until the first audio, or None if not spoken."""
        key = str(self.cfg["elevenlabs_api_key"]).strip()
        voice = str(self.cfg["elevenlabs_voice_id"]).strip()
        if not (self.cfg["speak_replies"] and key and voice):
            self._set("speaking", reply=shown or text)
            time.sleep(min(4.0, 1.0 + len(text) / 30))  # leave the text on screen for a moment
            return None
        gain = max(0.0, min(1.0, float(self.cfg["speech_volume"])))
        t0, first = time.time(), None
        try:
            # The whole reply arrives in a fraction of a second, so fetch it all and then
            # play it: playing pieces as they arrive can stutter.
            pcm = (self._synth(text) * gain).astype(np.int16)
            pcm = np.concatenate([np.zeros(TTS_RATE // 10, np.int16), pcm, np.zeros(TTS_RATE // 5, np.int16)])
            first = time.time() - t0
            # Only now does the page show the reply: until the voice is ready it keeps the
            # "thinking" animation, so the text and the speech start together.
            self._set("speaking", reply=shown or text)
            with sd.OutputStream(samplerate=TTS_RATE, channels=1, dtype="int16", latency="high") as out:
                step = TTS_RATE // 10
                loud = float(np.percentile(np.abs(pcm), 99)) or 1.0
                for i in range(0, len(pcm), step):
                    if (self.muted and not force) or self.stop:
                        break
                    piece = pcm[i:i + step]
                    # How loud this tenth of a second is, 0 to 1: the page moves the
                    # assistant's mark with it.
                    level = float(np.sqrt(np.mean(piece.astype(np.float32) ** 2))) / loud
                    self.events.publish({"type": "level", "v": round(min(1.0, level * 1.6), 2)})
                    out.write(piece)
                self.events.publish({"type": "level", "v": 0})
        except urllib.error.HTTPError as e:
            reason = {401: "the ElevenLabs key was rejected", 402: "the ElevenLabs plan does not cover this voice",
                      404: "the ElevenLabs voice was not found",
                      429: "ElevenLabs is out of credits or rate limited"}.get(e.code, "ElevenLabs error %s" % e.code)
            print("Speech failed:", e.code, e.read(300).decode("utf-8", "replace"))
            self._set("speaking", "Could not speak: %s." % reason, reply=shown or text)
            time.sleep(3)
        except (OSError, sd.PortAudioError) as e:
            print("Speech failed:", repr(e))
            self._set("speaking", "Could not speak (network or speaker).", reply=shown or text)
            time.sleep(3)
        return first
