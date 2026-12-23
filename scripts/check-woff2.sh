#!/usr/bin/env bash
# Reject a .woff2 file that does not start with the WOFF2 header.
set -euo pipefail

status=0
for file in "$@"; do
  if [ "$(head -c 4 "$file" | od -An -tx1 | tr -d ' \n')" != "774f4632" ]; then
    echo "$file: not a WOFF2 font" >&2
    status=1
  fi
done
exit "$status"
