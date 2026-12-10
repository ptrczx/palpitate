# palpitate

An app built for palpitate (my desk companion) that hosts Claudia (an AI assistant built on Claude) and Spotify playback features.

This is a personal project, shared as is. It is not affiliated with or endorsed by Anthropic,
Spotify, ElevenLabs, Telnyx or Vercel. You need your own accounts and keys for each service
you switch on, and the paid ones (Claude, ElevenLabs, Telnyx) bill you for what you use.

A desk device that shows and controls Spotify. A small Python server (standard library only)
plus a plain web page shown in a full-screen browser.

## Run

```
python3 server.py --demo     # fake playback, no account needed
python3 server.py            # real Spotify
```

Then open http://127.0.0.1:8888/

Keyboard stand-ins on a laptop: Space = play/pause, Left/Right = previous/next,
Up/Down = dial turn (volume).
Tap the progress bar or a lyric line to seek. Add `?idle=5` to the address to make the
idle clock appear after 5 seconds of pause instead of 5 minutes.

## Spotify setup (once)

1. In the Spotify developer dashboard, add the redirect URI
   `http://127.0.0.1:8888/callback` to your app (`localhost` is rejected by Spotify).
2. Put the Client ID in `config.json` (`client_id`). This file is ignored by git.
3. Start the server and open http://127.0.0.1:8888/login in a browser on the same machine.

The login is saved in `tokens.json` (ignored by git) and refreshed automatically, so logging
in again is only needed if Spotify revokes it.

### Logging in on the device

The redirect goes to 127.0.0.1, so the browser must reach the device's server at that
address. From a laptop:

```
ssh -L 8888:127.0.0.1:8888 user@device
```

and open http://127.0.0.1:8888/login on the laptop.

### Using a website as the callback (planned)

`redirect_uri` in `config.json` can be any URI registered in the Spotify dashboard. The
server's `/callback` only needs the `code` and `state` query values, however they arrive.
A page at `https://your-site/callback` can therefore forward them to the device. The
login must still be started from the device's `/login`, because the device holds the
PKCE verifier.

## Running on the board (Arduino UNO Q)

The board is reached over the USB-C cable with the adb tool that Arduino App Lab installs.
This works on networks that stop devices from talking to each other, where SSH does not.

```
deploy/usb.sh push       # copy the project to the board (tokens.json stays on each machine)
deploy/usb.sh forward    # show the board's page at http://127.0.0.1:8888/ on the Mac, e.g. to log in
deploy/usb.sh log        # board server log (before the service is installed)
deploy/usb.sh shell      # shell on the board
```

Once, on the board: `sh ~/deskplayer/deploy/install.sh America/New_York` (asks for the board
password). It sets the time zone, starts the server on boot, logs the desktop in automatically
and opens the page full-screen. `--remove` undoes it. After changing `server.py`, restart with
`sudo systemctl restart deskplayer` on the board; page files in `web/` only need a page reload.

Display settings (rotation, touch) are at the top of `deploy/kiosk.sh`.

## Assistant (Claudia)

Needs a Claude API key in `config.json` (`anthropic_api_key`) and the `anthropic` package:

```
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python server.py
```

On the board, `deploy/install.sh` sets this up. The model and effort are `assistant_model`
and `assistant_effort` in `config.json`. Open the assistant with the star button, or a long
press of the dial.

What Claudia can do:

- **Music:** play a song, album, artist or one of your playlists; play a set of songs she
  picks ("something calm"); queue songs; skip, pause, seek, volume, shuffle, repeat; like the
  current song; play Liked Songs; list playlists, add songs to one, create a new one; recent
  and most played music; list and switch Spotify devices. She cannot delete playlists or
  remove songs from them.
- **Timer:** one countdown shown on the screen.
- **Web search** (`"web_search": true`): looks things up, at most three searches per
  question; such answers take a few seconds longer.
- **Memory** (`"memory": true`): she saves facts you tell her to `memory.json` (local, never
  committed) and reads them at the start of every request. "Forget ..." deletes them; you can
  also edit or delete the file.
- **Files** (`"files": true`, Mac with iCloud Drive only): "send my essay to my phone" finds
  the file by name in Desktop, Documents or Downloads and copies it into a `Claudia` folder in
  iCloud Drive, which shows in the Files app on your other devices (icloud.com elsewhere).
  "Grab the file from my phone" moves what you put in that folder to the Mac's Desktop. She
  never deletes or overwrites, and this project's own folder (keys, logins) is off limits.
- **Email** (`email_address` and `email_app_password` in `config.json`; send only): she writes
  a draft, shows it in the chat with Send and Cancel, and sends after you say yes or tap Send.
  Recipients must be in `contacts.json` (local, never committed), for example
  `{"Maya": "maya@example.com"}`; "me" is your own address and needs no confirmation.
  The password is an app password from the mail account, not the normal one; for a provider
  other than Gmail set `email_smtp_host`.
  For an account behind a school or company login (Duo): add it to the Mac's Mail app and set
  `"email_via": "mail_app"`; she then sends through Mail from its first account and no
  password is needed. Mac only.
- **Reminders** (`"reminders": true`): "remind me to clock in at 4 on weekdays" or "in 20
  minutes"; kept in `reminders.json` (local). When one is due she turns the music down, says
  it, shows it at the top of the screen until tapped or answered, and listens for "snooze 10
  minutes". Days off ("no work tomorrow") and school breaks keep repeating ones quiet. One
  that comes due while the computer sleeps is said up to 30 minutes late, then shown as missed.
- **Call screening** (`calls.py`): a copy of her answers the calls you don't take, on a
  Telnyx number your mobile carrier forwards them to, as an ElevenLabs agent with her voice.
  She says she is an AI assistant, takes a message, and the desk player reports each call
  when it ends. In Telnyx: buy a number; create a SIP connection of type FQDN with the FQDN
  `sip.rtc.elevenlabs.io` (port 5060); Inbound: number format `+E.164`, transport TCP; give
  it an outbound voice profile; assign the number to it. Then put `owner_name` and
  `calls_number` (`+1...`) in `config.json`, give the ElevenLabs key the ElevenAgents
  permission, run `.venv/bin/python calls.py setup` and restart.
- **More on the phone** (all optional, each builds on call screening; see "Phone features" below):
  a different greeting when you call her yourself, reminders that ring your phone, asking her
  for things by phone, and calls she places to your contacts for you.
- **Calendar** (`"calendar": true`, Mac only): reads and adds events in every account of the
  Mac's Calendar app through a small helper (`mac/calhelper.swift`, built with `swiftc` on
  first use; macOS asks once for calendar access). She cannot change or delete events. She
  speaks up `event_heads_up_minutes` (10) before a timed event; 0 turns that off.

The playlist, Liked Songs and history features need a Spotify login made after those
permissions were added; log in again at `/login` if the assistant says so.

## Voice

Optional, and so far set up on the Mac only. Say the wake phrase, then the request. The
assistant panel opens by itself and shows the conversation as a chat, and the reply is spoken.
Quick commands get a one-line reply and that is the end of it. When Claudia expects an answer
(she asked something, or you are chatting or studying with her), the microphone listens for a
few seconds after her reply, so you can answer without the wake phrase. The conversation ends when you stay silent, say "thanks" or "that's all", or close
the panel; the panel then closes by itself after about 10 seconds. The microphone button is
in the panel; the corner of the player shows it only while the microphone is off.

```
.venv/bin/pip install -r requirements-voice.txt
.venv/bin/pip install --no-deps openwakeword
```

Then set `"voice": true` in `config.json`. The first start downloads the speech models
(about 250 MB). Settings, all in `config.json`:

- `wake_word`: a ready-made openWakeWord name (`hey_jarvis`) or the path to a trained `.onnx` file.
  No trained "hey claudia" model is included, because it was trained on the author's voice; use
  `hey_jarvis` or train your own with openWakeWord
- `wake_threshold`: 0 to 1; raise it if it wakes by mistake, lower it if it misses you
- `save_wake_clips`: `"real"` saves the two seconds of microphone audio that woke her whenever a
  request followed, into `wake_clips/real/` on this device, as training material for the wake
  word; `"all"` also saves false wake-ups into `wake_clips/false/`; empty (default) saves nothing
- `wake_patience`: how many 80 ms frames in a row must pass the threshold (default 2); raise it
  if it still wakes on music or noise
- `stt_model`: `elevenlabs/scribe_v2` (most accurate; sends the recorded request to ElevenLabs,
  and the key needs the Speech to Text permission; falls back to `moonshine/base` if it fails),
  or local: `moonshine/base`, `moonshine/tiny`, `whisper/base.en` (the last needs `pywhispercpp`)
- `stt_keywords`: names it should hear and spell correctly, for example
  `["2hollis", "Lizzy McAlpine"]` (up to 100; only used with `elevenlabs/...`)
- `follow_up_seconds`: how long to listen for an answer after a reply; 0 turns that off
- `wake_replies`: what she says aloud when she hears the wake phrase (default `["Yeah?", "Mm-hm?"]`,
  one picked each time; `[]` for silence). Each is made once at ElevenLabs and kept in `cache/ack/`
- `elevenlabs_api_key`, `elevenlabs_voice_id`, `elevenlabs_model`: the spoken voice; without a
  key, replies are text only. With `eleven_v3` or `eleven_v4` Claudia may add audio tags such as `[laughs]`;
  they are spoken as sounds and left out of the text on screen. v3 costs about twice as many
  credits as `eleven_flash_v2_5`
- `speech_speed` (0.7 to 1.3), `speech_stability`, `speech_style`: voice settings. `eleven_v3`
  and `eleven_v4` ignore speed, so for them the audio is sped up on this device without changing its pitch
- `speak_replies`, `speech_volume` (0 to 1 cap), `listen_volume` (music level while listening)
- `mic_device`: part of the microphone's name, if the default is the wrong one

What leaves the device: the wake word runs locally and audio is never saved. With a local
`stt_model` speech-to-text is local too; with `elevenlabs/...` the recording of each request
(what you say after the wake phrase and in the follow-up window) goes to ElevenLabs. The
transcript goes to Claude (with the saved memory, if on) and the reply text goes to
ElevenLabs. The microphone listens for the wake phrase all the time unless muted. The mic button in the
corner mutes: it closes the microphone, and the choice survives a restart.

## Background photos

Put JPG, PNG or WebP photos in `backgrounds/` (local only, never committed) and reload the
page. They show dimmed behind the lyrics and the idle clock, a new one with every song and
every five minutes on the idle clock. An empty folder gives the plain black screen.

## Phone features

The phone agent runs at ElevenLabs with one script (`SCRIPT` in `calls.py`) that has a section
for each kind of call: **screening** (a stranger called and you did not pick up), **owner** (you
called her), **reminder** (she called you) and **errand** (she called one of your contacts for
you). Run `.venv/bin/python calls.py setup` after changing any setting below, then restart.

- **Your own greeting** (`owner_number`, `calls_hook_url`, `calls_hook_secret`): ElevenLabs asks
  a small function before she speaks, which answers with the greeting and the kind of call
  from the caller's number. Deploy `hook/` to Vercel (`cd hook && vercel deploy --prod`) and set
  its environment variables `HOOK_SECRET` (any long random string, the same as
  `calls_hook_secret`), `OWNER_NUMBER`, `OWNER_NAME` and `STOCK_GREETING`. Put the deployed
  `.../api/greeting` address in `calls_hook_url`. If the function is down, calls may not connect;
  remove `calls_hook_url` and run the setup again to go back to one fixed greeting.
- **Reminders that call you** (`telnyx_sip_user`, `telnyx_sip_password`): in Telnyx, give the SIP
  connection credentials authentication for outbound calls and an outbound voice profile (set a
  daily spend limit on it). Then "call me at 7:45 to remind me" rings your phone as well as
  showing at the desk. The computer has to be awake at that time.
- **Asking her for things by phone** (`"calls_relay": true`): add an Upstash Redis store to the
  Vercel project. While you are on a call with her, she passes your requests to the desk
  player through `hook/api/ask.js`; the desk collects them from `hook/api/desk.js`, so nothing
  on your computer is opened to the internet. Only calls from `owner_number` get through, and
  email from a phone request can only go to yourself.
- **Calls for you** (needs outgoing calls): "call Max and ask if Saturday still works". Only
  contacts with a phone number in `contacts.json` can be called, written as
  `"Max": {"email": "max@example.com", "phone": "+14045551234"}`. She says she is an AI
  assistant calling for you, does that one errand, and reports how it went.

Things to know before switching these on:

- Caller ID can be faked. The owner check is by phone number only; there is no passcode.
- She always says she is an AI and the script forbids committing you to anything or discussing
  payments, codes or account details. Keep those rules if you change the script.
- Automated calls with an AI voice are restricted in many places. This is built for single
  calls to people you know; do not use it for lists or unsolicited calls. Check the rules where
  you live, including for recording: ElevenLabs keeps a transcript of each call.
- Every call costs Telnyx and ElevenLabs minutes, and anyone who has the number can call it.

## Files

- `assistant.py`: Claude tool loop, Spotify tools, timer, web search and memory
- `files.py`, `mail.py`: file passing through iCloud Drive, and email drafts and sending
- `calls.py`: the phone agent (setup, the four kinds of call, outgoing calls, the desk side of the relay)
- `hook/`: two small Vercel functions for the phone features (greeting by caller, and the relay)
- `reminders.py`, `agenda.py`, `mac/`: reminders, and the calendar with its Mac helper
- `voice.py`: wake word, recording, speech to text, spoken replies
- `server.py`: tokens, Spotify polling, LRCLIB lyrics, JSON API
- `web/`: the page (`index.html`, `style.css`, `app.js`); tuning values are at the top of `app.js`
- `config.json`, `tokens.json`, `cache/`: local only, never committed

## Credits

Lyrics come from [LRCLIB](https://lrclib.net), a free community service. Wake word detection
uses [openWakeWord](https://github.com/dscripka/openWakeWord). Playback goes through the Spotify
Web API with your own Spotify app; Spotify's developer terms apply to how you use it.

## License

MIT, see `LICENSE`.
