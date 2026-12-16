#!/usr/bin/env bash
# Run from product-hub with the locked Python and web dependencies installed.
set -euo pipefail
export PYTHONHASHSEED=0
unset PRODUCT_INTEL_V4_LEXICON_DIR
m25_out=$(mktemp -d "${TMPDIR:-/tmp}/m25-accept.XXXXXXXX")
echo "M2.5 reports: $m25_out"
m25_python=.venv/bin/python
pnpm --dir web typecheck
pnpm --dir web build
"$m25_python" scripts/build_m25_perf_db.py --mode synthetic --seed 20261214 --out "$m25_out/perf.db"
"$m25_python" -m pytest tests/e2e/test_m25_review_e2e.py \
  tests/e2e/test_product_intel_csrf_regression_e2e.py tests/e2e/test_m25_review_perf.py \
  --screenshot-dir "$m25_out/screens" --perf-db "$m25_out/perf.db" \
  --perf-report "$m25_out/perf.json" -v "$@" | tee "$m25_out/pytest.log"
