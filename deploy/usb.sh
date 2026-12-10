#!/bin/sh
# Run on the Mac with the board plugged in by USB-C. Uses the adb tool that
# Arduino App Lab installs, so it works without SSH or a shared network.
#
#   deploy/usb.sh push      copy the project to the board (not tokens.json) and restart the server
#   deploy/usb.sh forward   make http://127.0.0.1:8888/ on the Mac show the board's page
#                           (for the Spotify login; stop any server running on the Mac first)
#   deploy/usb.sh log       show the board's server log
#   deploy/usb.sh shell     open a shell on the board
set -eu
ADB=$(ls "$HOME/Library/Application Support/arduino_applab_workspace/arduino15/data/packages/arduino/tools/adb/"*/adb 2>/dev/null | tail -1)
[ -x "$ADB" ] || { echo "adb not found. Is Arduino App Lab installed?" >&2; exit 1; }
cd "$(dirname "$0")/.."
DEST=/home/arduino/deskplayer

case "${1:-}" in
  push)
    "$ADB" shell "mkdir -p $DEST"
    for f in server.py assistant.py voice.py requirements.txt requirements-voice.txt config.json config.example.json README.md web deploy; do
      "$ADB" push "$f" "$DEST/" | tail -1
    done
    # Restart: through systemd if the service is installed, by hand otherwise.
    "$ADB" shell "cd $DEST && chmod -R go-w . && chmod 600 config.json
      if systemctl is-enabled deskplayer >/dev/null 2>&1; then
        echo 'Service installed: restart it with: sudo systemctl restart deskplayer'
      else
        [ -f server.pid ] && kill \$(cat server.pid) 2>/dev/null; sleep 1
        setsid nohup sh deploy/run.sh > server.log 2>&1 < /dev/null &
        echo \$! > server.pid
        sleep 2; tail -3 server.log
      fi"
    ;;
  forward)
    "$ADB" forward tcp:8888 tcp:8888 >/dev/null
    echo "Open http://127.0.0.1:8888/ on this Mac. It now shows the board's page."
    echo "Undo with: \"$ADB\" forward --remove tcp:8888"
    ;;
  log)   "$ADB" shell "tail -30 $DEST/server.log" ;;
  shell) "$ADB" shell ;;
  *) sed -n '2,10p' "$0"; exit 1 ;;
esac
