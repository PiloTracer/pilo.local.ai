#!/bin/sh
# Run once with sudo. Arms Wake-on-LAN and keeps it armed across sleep.
set -eu

IFACE="${1:-enp4s0}"
USER_NAME="${SUDO_USER:-admin}"

if [ "$(id -u)" -ne 0 ]; then
  echo "Run this as root: sudo sh install-wol.sh" >&2
  exit 1
fi

arm() {
  dev="/sys/class/net/$IFACE"
  node=$(readlink -f "$dev/device")
  i=0
  while [ "$i" -lt 5 ] && [ -n "$node" ]; do
    if [ -e "$node/power/wakeup" ]; then
      echo enabled > "$node/power/wakeup" || true
    fi
    node=$(dirname "$node")
    i=$((i + 1))
  done
  ethtool -s "$IFACE" wol g || true
}

arm

HOOK_DIR="/usr/lib/systemd/system-sleep"
if [ ! -d "$HOOK_DIR" ]; then
  HOOK_DIR="/lib/systemd/system-sleep"
fi
mkdir -p "$HOOK_DIR"
cat > "$HOOK_DIR/brief-wol" << EOF
#!/bin/sh
if [ "\$1" = "pre" ]; then
  dev="/sys/class/net/$IFACE"
  node=\$(readlink -f "\$dev/device")
  i=0
  while [ "\$i" -lt 5 ] && [ -n "\$node" ]; do
    if [ -e "\$node/power/wakeup" ]; then
      echo enabled > "\$node/power/wakeup" || true
    fi
    node=\$(dirname "\$node")
    i=\$((i + 1))
  done
  ethtool -s "$IFACE" wol g || true
fi
EOF
chmod 755 "$HOOK_DIR/brief-wol"

cat > /etc/udev/rules.d/99-brief-wol.rules << EOF
ACTION=="add", SUBSYSTEM=="net", KERNEL=="$IFACE", RUN+="/bin/sh -c 'echo enabled > /sys/class/net/%k/device/power/wakeup'"
EOF

loginctl enable-linger "$USER_NAME" || true
echo "Wake-on-LAN armed on $IFACE"
ethtool "$IFACE" | grep -i wake || true
cat "/sys/class/net/$IFACE/device/power/wakeup" || true
