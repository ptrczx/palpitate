#!/bin/sh
# Started by deploy/session.sh on the board. Sets up the display, then opens the loading
# screen full-screen, which hands over to the page (URL in loading.html) once the server is up.

# ---- settings -------------------------------------------------------------
ROTATE=normal          # normal for a landscape monitor; right or left for the portrait AMOLED panel
TOUCH_NAME=""          # touch device name from "xinput list"; empty = no touch mapping
# ---------------------------------------------------------------------------

xset s off; xset s noblank; xset -dpms

OUTPUT=$(xrandr | awk '/ connected/{print $1; exit}')
if [ -n "$OUTPUT" ] && [ "$ROTATE" != normal ]; then
  xrandr --output "$OUTPUT" --rotate "$ROTATE"
fi
if [ -n "$OUTPUT" ] && [ -n "$TOUCH_NAME" ] && command -v xinput >/dev/null; then
  xinput map-to-output "$TOUCH_NAME" "$OUTPUT"   # follows the rotation set above
fi

# The loading screen opens at once and moves on to the page when the server answers.
LOADING="file://$(cd "$(dirname "$0")" && pwd)/loading.html"
# With the boot animation installed the lockup is already on screen: carry on from it.
[ -d /usr/share/plymouth/themes/palpitate ] && LOADING="$LOADING#carried"

BROWSER=$(command -v chromium || command -v chromium-browser)
exec "$BROWSER" --kiosk --no-first-run --noerrdialogs --disable-infobars \
  --disable-session-crashed-bubble --force-dark-mode --disable-pinch --overscroll-history-navigation=0 \
  --password-store=basic --check-for-update-interval=31536000 "$LOADING"
