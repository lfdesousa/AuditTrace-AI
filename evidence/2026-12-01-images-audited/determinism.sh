#!/usr/bin/env bash
# D4: every new or changed test file, N=3 times (xdist -n 4) and once in a seeded permuted
# order (serial; the node ids are shuffled with seed 20261201 and passed explicitly).
set -uo pipefail
WORK="$(mktemp -d)"
export WORK
trap 'rm -rf "${WORK:?}"' EXIT
cd "$(dirname "$0")/../.."
export PYTHONPATH="$PWD/src"
FILES=(
  tests/test_images_route.py tests/test_images_integrity.py tests/test_images_trace_headers.py
  tests/test_images_event_loop.py tests/test_images_evidence_rows.py tests/test_alembic_output_media.py
  tests/test_alembic_output_media_downgrade_guard_pg.py tests/test_integrity_evidence.py
  tests/test_evidence_routes.py tests/test_images_evidence_hygiene.py "tests/test_memory_routes.py::TestEventClassValues"
  tests/test_alembic_console_evidence.py tests/test_lc10a_migration_039_static.py tests/test_refusal_ingest.py
  tests/bff/test_images_route.py tests/bff/test_chat_route_errors.py tests/bff/test_chat_exchange_scope.py
  tests/bff/test_chat_route_last_resort.py tests/bff/test_all_routes_errors.py
)
for i in 1 2 3; do
  echo "== repeat $i"; .venv/bin/pytest "${FILES[@]}" -q --no-cov -p no:cacheprovider -n 4 2>&1 | grep -E "^(FAILED|ERROR)|passed|failed" | tail -5
done
echo "== permuted, seed 20261201"
.venv/bin/pytest "${FILES[@]}" --collect-only -qq --no-cov -p no:cacheprovider 2>/dev/null | grep "::" > "$WORK/ids-det.txt"
IDS="$(wc -l < "$WORK/ids-det.txt")"
echo "collected node ids: $IDS"
[ "$IDS" -gt 0 ] || { echo "FAIL: zero node ids collected (a permuted run over zero ids would run the whole suite)"; exit 1; }
.venv/bin/python - <<'PY'
import os
import random
WORK = os.environ["WORK"]
ids = open(f"{WORK}/ids-det.txt").read().split("\n")
ids = [i for i in ids if i]
random.Random(20261201).shuffle(ids)
open(f"{WORK}/ids-det-shuffled.txt", "w").write("\n".join(ids))
PY
.venv/bin/python - <<'PY' 2>&1 | grep -E "^(FAILED|ERROR)|passed|failed" | tail -5
import os
import sys
import pytest
ids = [line for line in open(os.environ["WORK"] + "/ids-det-shuffled.txt").read().split("\n") if line]
assert ids, "zero node ids"
print(f"running {len(ids)} node ids in the shuffled order (ids may contain spaces: passed as a list)")
sys.exit(pytest.main([*ids, "-q", "--no-cov", "-p", "no:cacheprovider"]))
PY
