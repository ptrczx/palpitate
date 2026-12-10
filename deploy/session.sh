#!/bin/sh
# The whole desktop session on the board: a black screen, a window manager with nothing to
# show, and the player. No panels, wallpaper or other desktop programs are started.
# Installed as the auto-login session by deploy/install.sh.
# With the boot animation installed, its last frame is still on screen: leave it there.
[ -d /usr/share/plymouth/themes/palpitate ] || xsetroot -solid black 2>/dev/null
command -v xfwm4 >/dev/null && xfwm4 --compositor=off >/dev/null 2>&1 &
# If the browser ever exits, start it again.
while true; do
  sh "$(dirname "$0")/kiosk.sh"
  sleep 2
done
