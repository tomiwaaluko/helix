#!/bin/sh
# Run with the pinned mc against a disposable MinIO server.
set -eu

setup=$1
target=$2
mc mb "$target"
mc ilm rule add --prefix operator/ --expire-days 180 "$target"
mc ilm rule add --tags helix-retention=span-payload --expire-days 90 "$target"

sh "$setup" "$target"

# Fail immediately if a repeat setup attempts any lifecycle write.
repeat_setup() (
    mc() {
        if [ "$*" != "ilm rule ls --json $target" ]; then
            echo "unexpected mc command on repeat setup: $*" >&2
            return 1
        fi
        command mc "$@"
    }
    set -- "$target"
    . "$setup"
)
repeat_setup

# An operator may lengthen or disable the Helix rule. Setup must not add a
# second rule that would expire payloads earlier than the operator chose.
helix_id=$(mc ilm rule ls --json "$target" |
    grep -oE '"ID":"[a-z0-9]{20}","Filter":\{"And":\{"Prefix":"2"' |
    cut -d'"' -f4)
mc ilm rule edit --id "$helix_id" --expire-days 180 "$target"
repeat_setup
mc ilm rule edit --id "$helix_id" --disable "$target"
repeat_setup
mc ilm rule edit --id "$helix_id" --enable "$target"

span=2026/12/26/payload.bin
artifact=artifacts/checkpoint.tar.gz
legacy=2026/12/26/untagged.bin
operator=operator/example
for key in "$span" "$artifact" "$legacy" "$operator"; do
    printf 'fixture\n' | mc pipe "$target/$key"
done
for key in "$span" "$artifact"; do
    mc tag set "$target/$key" helix-retention=span-payload
done

# MinIO reports the matching expiration rule on HEAD; no wait for the scanner
# or artificial object age is needed. A failed HEAD must fail even for a kept key.
for key in "$span" "$operator" "$artifact" "$legacy"; do
    response=$(mc --debug stat "$target/$key" 2>&1)
    if printf '%s\n' "$response" | grep -qi '^X-Amz-Expiration:'; then
        case "$key" in
            "$span"|"$operator") ;;
            *) echo "$key unexpectedly expires" >&2; exit 1 ;;
        esac
    else
        case "$key" in
            "$span"|"$operator") echo "$key has no expiration" >&2; exit 1 ;;
        esac
    fi
done
