#!/usr/bin/env bash
# D4 (round 3): the two changed or new test files, N=3 times (xdist -n 4) and once in a
# seeded permuted order (node ids shuffled with seed 20261203, serial, passed explicitly).
set -uo pipefail
WORK="$(mktemp -d)"
export WORK
trap 'rm -rf "${WORK:?}"' EXIT
cd "$(dirname "$0")/../.."
export PYTHONPATH="$PWD/src"
FILES=(tests/test_images_route_one_row_class.py tests/test_images_evidence_hygiene.py)
for i in 1 2 3; do
  echo "== repeat $i"; .venv/bin/pytest "${FILES[@]}" -q --no-cov -p no:cacheprovider -n 4 2>&1 | grep -E "^(FAILED|ERROR)|passed|failed" | tail -5
done
echo "== permuted, seed 20261203"
.venv/bin/pytest "${FILES[@]}" --collect-only -qq --no-cov -p no:cacheprovider 2>/dev/null | grep "^tests/.*::" > "$WORK/ids.txt"
echo "collected node ids: $(wc -l < "$WORK/ids.txt")"
[ -s "$WORK/ids.txt" ] || { echo "FAIL: zero node ids collected"; exit 1; }
.venv/bin/python -c "
import os, random
p = os.environ['WORK'] + '/ids.txt'
ids = open(p).read().splitlines()
random.Random(20261203).shuffle(ids)
open(p, 'w').write('\n'.join(ids))
"
mapfile -t PERMUTED < "$WORK/ids.txt"  # ids can hold spaces: one per line
.venv/bin/pytest "${PERMUTED[@]}" -q --no-cov -p no:cacheprovider -p no:randomly 2>&1 | grep -E "^(FAILED|ERROR)|passed|failed" | tail -5
