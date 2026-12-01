#!/bin/sh
# Installs the Silk Cleanup action plugin for KiCad 10 (PCB Editor) by linking this folder into
# KiCad's legacy scripting plugins folder. Edits here take effect after Tools > External Plugins >
# Refresh Plugins (or a KiCad restart).
set -e
here="$(cd "$(dirname "$0")" && pwd)"
case "$(uname)" in
  Darwin) plugins="$HOME/Documents/KiCad/10.0/scripting/plugins" ;;
  *) plugins="${XDG_DATA_HOME:-$HOME/.local/share}/kicad/10.0/scripting/plugins" ;;
esac
dest="$plugins/silk_cleanup_4ms"
mkdir -p "$plugins"
rm -rf "$dest"
ln -s "$here" "$dest"
echo "Installed at $dest -> $here"
echo "In the PCB Editor: Tools > External Plugins > Refresh Plugins. The button is in the top toolbar."
