#!/bin/sh
set -eu
here=$(dirname "$(readlink -f "$0")")
bin="$HOME/.local/bin"
mkdir -p "$bin"
if [ -e "$bin/agentwatch" ] && [ ! -L "$bin/agentwatch" ]; then
  echo "Cannot replace existing file $bin/agentwatch" >&2
  exit 1
fi
ln -sfnT "$here/agentwatch" "$bin/agentwatch"
echo "Installed $bin/agentwatch"
case ":${PATH:-}:" in
  *":$bin:"*) ;;
  *) echo "Warning: $bin is not on PATH. Run \"$bin/agentwatch\" directly or add $bin to PATH." >&2 ;;
esac
