#!/usr/bin/env bash
# Install and start the forrest-commentary user service (starts at boot; linger is on).
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
mkdir -p ~/.config/systemd/user
ln -sf "$here/forrest-commentary.service" ~/.config/systemd/user/forrest-commentary.service
loginctl enable-linger "$USER"
systemctl --user daemon-reload
systemctl --user enable --now forrest-commentary.service
systemctl --user --no-pager status forrest-commentary.service | head -5
