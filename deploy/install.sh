#!/bin/sh
# Run on the board (as the desktop user, normally "arduino"), once:
#   sh ~/deskplayer/deploy/install.sh [TIMEZONE]      e.g. America/New_York
# Installs: the server as a systemd service, and auto-login with no cursor and no screen
# blanking into a session that shows only the player (deploy/session.sh): no desktop.
# Undo with: sh ~/deskplayer/deploy/install.sh --remove
#
# Optional, once a screen is connected so the result can be seen. Run one of:
#   sh ~/deskplayer/deploy/install.sh --black-boot
#     Black screen from power-on until the browser's opening animation: hides the boot text,
#     the Linux logo and the cursor (kernel options) and the login prompt on the first
#     console. Nothing is installed.
#   sh ~/deskplayer/deploy/install.sh --boot-animation
#     The same, plus the opening animation played by the boot itself (plymouth, theme in
#     deploy/bootanim) as soon as the display is up, handing over to the browser in place.
#     Installs plymouth and rebuilds the initrd.
# The files they change are backed up next to them as *.deskplayer-bak; --remove restores them.
set -eu
APP="$HOME/deskplayer"
UNIT=/etc/systemd/system/deskplayer.service
LIGHTDM=/etc/lightdm/lightdm.conf.d/50-deskplayer.conf
AUTOSTART="$HOME/.config/autostart/deskplayer-kiosk.desktop"   # from older installs
SESSION=/usr/share/xsessions/deskplayer.desktop
CMDLINE=/etc/kernel/cmdline
QUIET_OPTS="quiet loglevel=0 systemd.show_status=false rd.udev.log_level=3 vt.global_cursor_default=0 logo.nologo"
THEME=/usr/share/plymouth/themes/palpitate
# Desktop programs that would cover or lock the kiosk screen. They are switched off for
# this user only, with the standard per-user autostart override; the system files stay.
HIDE="ArduinoAppLab light-locker"

if [ "${1:-}" = "--remove" ]; then
  sudo systemctl disable --now deskplayer 2>/dev/null || true
  sudo rm -f "$UNIT" "$LIGHTDM" "$SESSION"
  sudo systemctl unmask getty@tty1.service 2>/dev/null || true
  if [ -d "$THEME" ]; then
    sudo rm -rf "$THEME"
    sudo update-initramfs -u
  fi
  for f in "$CMDLINE" /boot/efi/loader/entries/*.conf; do
    [ -f "$f.deskplayer-bak" ] && sudo mv "$f.deskplayer-bak" "$f"
  done
  rm -f "$AUTOSTART"
  for name in $HIDE; do rm -f "$HOME/.config/autostart/$name.desktop"; done
  sudo systemctl daemon-reload
  echo "Removed. Reboot to return to the normal desktop."
  exit 0
fi

[ -f "$APP/server.py" ] || { echo "Expected the project in $APP" >&2; exit 1; }

if [ "${1:-}" = "--black-boot" ] || [ "${1:-}" = "--boot-animation" ]; then
  OPTS="$QUIET_OPTS"
  [ "$1" = "--boot-animation" ] && OPTS="$OPTS splash"
  # Kernel options: once in the file new kernels are installed from, once in the entry in use.
  for f in "$CMDLINE" /boot/efi/loader/entries/*.conf; do
    [ -f "$f" ] || continue
    grep -q "loglevel=0" "$f" && continue
    sudo cp "$f" "$f.deskplayer-bak"
    case "$f" in
      *.conf) sudo sed -i "/^options/ s/\$/ $OPTS/" "$f" ;;
      *)      sudo sed -i "1 s/\$/ $OPTS/" "$f" ;;
    esac
  done
  # No login prompt on the screen before the player starts. Other consoles still work.
  sudo systemctl mask getty@tty1.service
  if [ "$1" = "--boot-animation" ]; then
    # Add "splash" if an earlier --black-boot left the options without it.
    for f in "$CMDLINE" /boot/efi/loader/entries/*.conf; do
      [ -f "$f" ] && ! grep -q " splash" "$f" && case "$f" in
        *.conf) sudo sed -i "/^options/ s/\$/ splash/" "$f" ;;
        *)      sudo sed -i "1 s/\$/ splash/" "$f" ;;
      esac
    done
    sudo apt-get update
    sudo apt-get install -y plymouth plymouth-themes
    sudo mkdir -p "$THEME"
    sudo cp "$APP/deploy/bootanim/"* "$THEME/"
    # -R rebuilds the initrd so the animation starts before the disk is even mounted.
    sudo plymouth-set-default-theme -R palpitate
    # Keep the animation's last frame on screen while the desktop session starts.
    [ -f "$LIGHTDM" ] && sudo sed -i "s/^xserver-command=.*/xserver-command=X -s 0 -dpms -nocursor -background none/" "$LIGHTDM"
  fi
  echo "Done. Reboot to see it: sudo reboot"
  exit 0
fi

sudo tee "$UNIT" >/dev/null <<EOF
[Unit]
Description=Desk Player server
After=network.target

[Service]
User=$USER
WorkingDirectory=$APP
ExecStart=/bin/sh $APP/deploy/run.sh
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

# With the boot animation installed, X must not clear its last frame.
XFLAGS="-s 0 -dpms -nocursor"
[ -d "$THEME" ] && XFLAGS="$XFLAGS -background none"
sudo mkdir -p "$(dirname "$LIGHTDM")"
sudo tee "$LIGHTDM" >/dev/null <<EOF
[Seat:*]
autologin-user=$USER
autologin-session=deskplayer
xserver-command=X $XFLAGS
EOF

sudo tee "$SESSION" >/dev/null <<EOF
[Desktop Entry]
Type=Application
Name=Desk Player
Exec=sh $APP/deploy/session.sh
EOF
rm -f "$AUTOSTART"

# Python environment for the assistant (the player itself needs no packages).
if [ ! -x "$APP/.venv/bin/python" ]; then
  python3 -c "import ensurepip" 2>/dev/null || { sudo apt-get update; sudo apt-get install -y python3-venv; }
  python3 -m venv "$APP/.venv"
fi
"$APP/.venv/bin/pip" install -q -r "$APP/requirements.txt"

case "${1:-}" in
  */*) sudo timedatectl set-timezone "$1" ;;
esac

# Stop a server that was started by hand (deploy/usb.sh push), so the port is free.
if [ -f "$APP/server.pid" ]; then
  kill "$(cat "$APP/server.pid")" 2>/dev/null || true
  rm -f "$APP/server.pid"
  sleep 1
fi

mkdir -p "$HOME/.config/autostart"
for name in $HIDE; do
  printf '[Desktop Entry]\nType=Application\nName=%s\nHidden=true\n' "$name" \
    > "$HOME/.config/autostart/$name.desktop"
done

sudo systemctl daemon-reload
sudo systemctl enable deskplayer
sudo systemctl restart deskplayer
echo "Installed. Check the server with: systemctl status deskplayer"
echo "Reboot to start the player: sudo reboot"
