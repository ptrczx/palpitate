#!/bin/sh
# Run on the Mac: copy the project to the board.
#   deploy/push.sh arduino@BOARDNAME.local
# config.json and tokens.json are copied too, so the board is logged in to Spotify
# without a separate login. After that, run the Mac copy in --demo mode only: Spotify
# replaces the saved login each time it is refreshed, so two machines sharing one
# tokens.json will log each other out.
set -eu
[ $# -eq 1 ] || { echo "usage: deploy/push.sh user@host" >&2; exit 1; }
cd "$(dirname "$0")/.."
tar czf - --exclude .git --exclude cache --exclude __pycache__ --exclude .DS_Store . \
  | ssh "$1" 'mkdir -p ~/deskplayer && tar xzf - -C ~/deskplayer'
echo "Copied to $1:~/deskplayer"
echo "First time: ssh $1 'sh ~/deskplayer/deploy/install.sh'"
echo "Afterwards: ssh $1 'sudo systemctl restart deskplayer'"
