#!/usr/bin/env bash
# Refresh the IANA root zones the host-name check reads from
# packages/core/src/enggraph/core/zones.txt.
set -euo pipefail

SOURCE="https://data.iana.org/TLD/tlds-alpha-by-domain.txt"
TARGET="$(dirname "$0")/../packages/core/src/enggraph/core/zones.txt"
MIN_ZONES=1000

fetched="$(curl -fsS --retry 3 "$SOURCE")"
zones="$(grep -v '^#' <<<"$fetched" | tr '[:upper:]' '[:lower:]' | grep -E '^[a-z0-9-]+$' | sort -u)"
count="$(grep -c . <<<"$zones")"
if [ "$count" -lt "$MIN_ZONES" ] || ! grep -qx com <<<"$zones"; then
    echo "refusing a list of $count zones from $SOURCE" >&2
    exit 1
fi
{
    echo "# $SOURCE"
    echo "$zones"
} >"$TARGET"
echo "$count zones written to $TARGET"
