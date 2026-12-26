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

tag='"Key":"helix-retention","Value":"span-payload"'
expiration='"Expiration":\{"Days":90\},"ID":'

# Replace the old tag-only rule if this job ran before the prefix was added. Match
# only the exact shape and generated ID of that rule, leaving other policies alone.
legacy_ids=$(printf '%s\n' "$rules" |
    grep -oE "\{$expiration\"[a-z0-9]{20}\",\"Filter\":\{\"Tag\":\{$tag\}\},\"Status\":\"Enabled\"\}" |
    sed -E 's/.*"ID":"([^"]+)".*/\1/')
for id in $legacy_ids; do
    mc ilm rule rm --id "$id" "$target"
done

# Span keys are <year>/<month>/<day>/<span_id>.bin. S3 lifecycle prefixes are literal,
# so the leading "2" covers every dated key until the year 3000 and never artifacts/.
# mc reads and replaces the entire configuration on each edit. Skip the write when
# a rule with this filter exists, whatever its days or status: an operator may have
# lengthened or disabled it, and a second rule would expire payloads at 90 days.
# Run this job separately from other lifecycle edits.
filter="\{\"And\":\{\"Prefix\":\"2\",\"Tags\":\[\{$tag\}\]\}\}"
if ! printf '%s\n' "$rules" | grep -Eq "\"Filter\":$filter"; then
    mc ilm rule add --prefix 2 --tags helix-retention=span-payload --expire-days 90 "$target"
fi
