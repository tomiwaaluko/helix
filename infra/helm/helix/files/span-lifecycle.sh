#!/bin/sh
set -eu

target=$1
# The pinned mc exits nonzero when the bucket has no lifecycle configuration yet.
# Preserve unrelated lifecycle rules and fail setup on any other read error.
if ! rules=$(mc ilm rule ls --json "$target" 2>&1); then
    if ! printf '%s\n' "$rules" | grep -q '"Code":"NoSuchLifecycleConfiguration"'; then
        printf '%s\n' "$rules" >&2
        exit 1
    fi
fi

# mc generates a new ID on every add, even for identical rules.
if ! printf '%s\n' "$rules" | grep -Eq '"Expiration":\{"Days":90\},"ID":"[^"]+","Filter":\{"Tag":\{"Key":"helix-retention","Value":"span-payload"\}\},"Status":"Enabled"'; then
    mc ilm rule add --tags helix-retention=span-payload --expire-days 90 "$target"
fi
