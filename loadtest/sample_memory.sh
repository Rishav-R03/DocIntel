#!/usr/bin/env bash
# Samples container memory during a soak (§7.5: memory growth < 10 %) and reports the growth from
# the end of warm-up to the end of the run. Run alongside k6:
#   loadtest/sample_memory.sh 7200 30 loadtest/results/soak-memory.csv
# Args: duration seconds (default 7200), interval seconds (default 30), CSV path (default
# loadtest/results/memory.csv). Containers: api + worker of this compose project. Growth is from
# the first sample after WARMUP_S (default 300 s: pools, caches and the allocator settle) to the
# mean of the last 3 samples.
set -euo pipefail

duration=${1:-7200}
interval=${2:-30}
out=${3:-loadtest/results/memory.csv}
warmup=${WARMUP_S:-300}
mapfile -t containers < <(docker compose ps --format '{{.Name}}' api worker)
mkdir -p "$(dirname "$out")"

to_mib() {  # "123.4MiB" / "1.2GiB" / "800KiB" -> MiB
  awk -v v="$1" 'BEGIN {
    n = v + 0
    if (v ~ /GiB/) n *= 1024; else if (v ~ /KiB/) n /= 1024
    printf "%.1f", n
  }'
}

echo "elapsed_s,container,mem_mib" > "$out"
start=$(date +%s)
while elapsed=$(( $(date +%s) - start )); [ "$elapsed" -le "$duration" ]; do
  while IFS=, read -r name usage; do
    echo "$elapsed,$name,$(to_mib "${usage%% *}")" >> "$out"
  done < <(docker stats --no-stream --format '{{.Name}},{{.MemUsage}}' "${containers[@]}")
  sleep "$interval"
done

awk -F, -v warmup="$warmup" '
  NR == 1 { next }
  { if ($1 >= warmup && !($2 in first)) first[$2] = $3
    n[$2]++; tail[$2, n[$2] % 3] = $3 }
  END {
    status = 0
    for (c in first) {
      k = (n[c] < 3 ? n[c] : 3); sum = 0
      for (j = 0; j < k; j++) sum += tail[c, (n[c] - j) % 3]
      growth = (sum / k - first[c]) / first[c] * 100
      ok = growth < 10
      if (!ok) status = 1
      printf "%s: %.1f MiB after warm-up -> %.1f MiB at end: %+.1f %% %s\n", c, first[c], sum / k, growth, (ok ? "PASS" : "FAIL")
    }
    exit status
  }' "$out"
