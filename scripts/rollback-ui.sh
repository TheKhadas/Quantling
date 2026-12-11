#!/bin/zsh
# Undo the dashboard redesign (2026-12-11): restores the previous index.html, app.js and theme. Reload the page after.
set -e
cd "$(dirname "$0")/.."
cp backups/ui-redesign-1457/{index.html,app.js,style.css,theme-future.css} dashboard/static/
echo "Old dashboard restored. Reload the page (no restart needed). theme-desk.css is left in place, unused."
