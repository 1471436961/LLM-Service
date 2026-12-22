#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
: "${API_KEY:?API_KEY required}" "${ADMIN_API_KEY:?ADMIN_API_KEY required}" "${KEY_HASH_SECRET:?KEY_HASH_SECRET required}"
export LLM_API_KEY="$API_KEY"
tools="$(python3 benchmarks/fetch_tools.py)"
python3 -m venv .runtime/bench
client=.runtime/bench/bin/python
"$client" -m pip install --disable-pip-version-check -r benchmarks/requirements.lock
out="results/serving-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$out"
cp "$tools"/{tools-manifest.json,acceptance.json} "$out/"
git rev-parse HEAD > "$out/commit.txt"
for profile in baseline optimized; do
  BENCH_PROFILE="$profile" bash setup.sh | grep '^Ready ' | tee "$out/$profile-setup.txt"
  BENCH_PROFILE="$profile" bash setup.sh | grep '^Ready ' | tee "$out/$profile-reuse.txt"
  "$client" benchmarks/observe.py "$out" "$profile" --sample &
  sampler=$!
  trap 'kill "$sampler" 2>/dev/null || true' EXIT
  "$client" "$tools/serving_benchmark.py" --base-url "http://127.0.0.1:${PORT:-8000}" \
      --profile "$profile" --config "$tools/acceptance.json" --seed 20261018 --local-files-only --out "$out"
  kill "$sampler"
  wait "$sampler" || [[ $? == 143 ]]
  trap - EXIT
  "$client" benchmarks/observe.py "$out" "$profile"
done
PYTHONPATH="$tools" "$client" benchmarks/audit.py "$out"
.venv-gpu/bin/python benchmarks/report.py "$out"
base="http://127.0.0.1:${PORT:-8000}"
"$client" "$tools/selftest.py" check --base-url "$base" --verify-tokens --out "$out/sse-check.json"
"$client" "$tools/selftest.py" bench --base-url "$base" --verify-tokens --concurrency 4 --requests 16 --out "$out/sse-bench.json"
"$client" scripts/check_control_plane.py --base-url "http://127.0.0.1:${PORT:-8000}" --suite live --out "$out/control-plane-live.json"
