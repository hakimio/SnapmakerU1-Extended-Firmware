#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later

if [[ $# -ne 1 ]]; then
  echo "Usage: $0 <rootfs-dir>"
  exit 1
fi

set -eo pipefail

EXTRAS_DIR="$1/home/lava/klipper/klippy/extras"
ACE_DIR="$1/usr/local/share/ace_device"

# `S58ace-mod` installs the ACE variants of these files only when Ace Mod is
# enabled, so `patches/` changes copies of them. The copies include the patches
# of earlier overlays.
echo ">> Copying stock Klipper files for the ACE patches..."
mkdir -p "$ACE_DIR"
cp -v "$EXTRAS_DIR/filament_detect.py" \
  "$EXTRAS_DIR/filament_entangle_detect.py" \
  "$EXTRAS_DIR/filament_feed.py" \
  "$ACE_DIR/"
