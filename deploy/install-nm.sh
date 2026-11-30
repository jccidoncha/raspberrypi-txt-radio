#!/bin/sh
# Enables Network Mode (NMP-1) on one Pi: the shared implementation is vendored
# in network_mode/ (see network_mode/README.md for provenance); this script only
# adds its radio dependency to the repo venv and the NM_PA setting. Run as root,
# once, with network access:  sudo sh deploy/install-nm.sh
# Not tested on a board yet.
set -eu
[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 1; }
REPO=$(cd "$(dirname "$0")/.." && pwd)
VENV="$REPO/.venv/bin"
[ -x "$VENV/python" ] || { echo "missing $REPO/.venv (see README install steps)" >&2; exit 1; }
# pyrf24 (SPIDEV) may compile on the Pi; if the wheel is missing, install
# build tools first:  apt-get install -y build-essential cmake python3-dev
"$VENV/pip" install --disable-pip-version-check 'pyrf24==0.6.0'
if ! grep -qs '^NM_PA=' /etc/pt-radio.env 2>/dev/null; then
  printf '# NM radio power: min|low|high|max (module/antenna dependent)\nNM_PA=low\n' >> /etc/pt-radio.env
  echo "Added NM_PA=low to /etc/pt-radio.env; adjust to the module/antenna"
fi
echo "NM ready. Usage: put nm.flag on the stick root (see network-mode.md)."
