#!/bin/sh
# Installs Network Mode (NMP-1) on one Pi: clones the shared implementation at
# the pinned commit and builds its own venv with pyrf24. Run as root, once, with
# network access:  sudo sh deploy/install-nm.sh
# The NM code is not vendored in this repo (upstream ships no license).
# Not tested on a board yet.
set -eu
[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 1; }
NM_HOME=/opt/pt-radio/nm
PINNED=c77ce6959531351560f9ad25df1831b20b7e6d04
if [ ! -d "$NM_HOME/.git" ]; then
  git clone https://github.com/sofiavaleero/MTP-Protocol-NM "$NM_HOME"
fi
cd "$NM_HOME"
git fetch -q origin
git checkout -q "$PINNED"
[ -x .venv/bin/python ] || python3 -m venv .venv
# pyrf24 (SPIDEV) may compile on the Pi; if the wheel is missing, install
# build tools first:  apt-get install -y build-essential cmake python3-dev
.venv/bin/pip install --disable-pip-version-check 'pyrf24==0.6.0'
if ! grep -qs '^NM_PA=' /etc/pt-radio.env 2>/dev/null; then
  printf '# NM radio power: min|low|high|max (module/antenna dependent)\nNM_PA=low\n' >> /etc/pt-radio.env
  echo "Added NM_PA=low to /etc/pt-radio.env; adjust to the module/antenna"
fi
echo "NM ready at $NM_HOME @ $PINNED. Usage: put nm.flag on the stick root (see network-mode.md)."
