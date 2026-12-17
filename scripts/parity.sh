#!/usr/bin/env bash
#
# parity.sh — capture one API save and one writer save, and prove they agree.
#
#   scripts/parity.sh            # item, labels/descriptions/aliases
#   scripts/parity.sh property   # property, datatype and terms
#   scripts/parity.sh claims     # item with a claim, a qualifier and two references
#
# This is step 5 of the wikibase-fast-insert method. It needs the binlog grants that
# scripts/check-env.sh reports, and a wiki whose `comment`, `content_models` and
# `slot_roles` rows already exist (a wiki that has served one API save). The save of
# each path uses a token of its own, because the API refuses a duplicate label, and
# the comparison masks the token and the entity id.
#
# Exit status is the comparison's: 0 when the sequence and the rows agree.
set -euo pipefail

prog=${0##*/}
script_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
root=$(cd "$script_dir/.." && pwd)
capture=${CAPTURE:-$root/.omp/skills/wikibase-fast-insert/scripts/capture.sh}
python=${PYTHON:-$root/.venv/bin/python}
kind=${1:-item}

cd "$root"
export PYTHONPATH=${PYTHONPATH:-src}

if [[ ! -x $python ]]; then
    printf '%s: error: %s is not executable; point PYTHON at the virtualenv\n' "$prog" "$python" >&2
    exit 1
fi
if [[ ! -x $capture ]]; then
    printf '%s: error: %s is missing; run `mise run skill:init`\n' "$prog" "$capture" >&2
    exit 1
fi

base=${PARITY_TOKEN:-$($python -c 'import uuid; print(uuid.uuid4().hex[:8])')}
export PARITY_TOKEN=$base
# The two tokens must not be equal (the API refuses a duplicate label) and must have
# the same length (the size of the blob is compared).
api_token="${base}a"
writer_token="${base}b"
tmp=${TMPDIR:-/tmp}
api=$tmp/arw-parity-api-$base.json
writer=$tmp/arw-parity-writer-$base.json
export PARITY_FIXTURE=$tmp/arw-parity-fixture-$base.json

cleanup() { rm -f "$PARITY_FIXTURE"; }
trap cleanup EXIT

if [[ $kind == claims ]]; then
    printf '%s: setup  the properties and the target item\n' "$prog"
    "$python" "$script_dir/parity_write.py" setup "$base" >/dev/null
fi

printf '%s: capture the API save\n' "$prog"
"$capture" --json -o "$api" -- "$python" "$script_dir/parity_write.py" api "$kind" "$api_token"

printf '%s: capture the writer save\n' "$prog"
"$capture" --json -o "$writer" -- "$python" "$script_dir/parity_write.py" writer "$kind" "$writer_token"

printf '%s: compare %s and %s\n' "$prog" "$api" "$writer"
"$python" "$script_dir/capture-parity.py" "$api" "$writer" \
    --api-token "$api_token" --writer-token "$writer_token"
