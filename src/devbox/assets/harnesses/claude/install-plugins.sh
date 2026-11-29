#!/bin/sh
# Build-time, best-effort install of host-enabled plugins: install-plugins.sh MARKETPLACES PLUGINS.
# A private, renamed or removed plugin must not fail the image, which would block every Claude launch.
while IFS= read -r source; do
    [ -n "$source" ] || continue
    claude plugin marketplace add "$source" || echo "devbox: skipped Claude marketplace $source" >&2
done < "$1"
while IFS= read -r plugin; do
    [ -n "$plugin" ] || continue
    claude plugin install "$plugin" || echo "devbox: skipped Claude plugin $plugin" >&2
done < "$2"
exit 0
