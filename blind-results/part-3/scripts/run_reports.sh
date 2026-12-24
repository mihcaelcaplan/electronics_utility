#!/bin/bash
# run_reports.sh WORK RES : the tool's report (--all --held) and its JSON for each fetched board, with run time and exit code
WORK=$1; RES=$2; PY=$WORK/../repo/.venv/bin/python
one() {
  slug=$1; pcb=$(ls "$WORK/boards/$slug"/*.kicad_pcb | head -1)
  cd "$WORK/empty"
  t0=$(date +%s.%N)
  timeout 2400 "$PY" -m emc_advisor report "$pcb" --all --held > "$RES/reports/$slug.txt" 2> "$RES/reports/$slug.err"; code=$?
  t1=$(date +%s.%N)
  timeout 2400 "$PY" -m emc_advisor report "$pcb" --json > "$WORK/json/$slug.json" 2>/dev/null
  printf '%s\t%s\t%.1f\n' "$slug" "$code" "$(echo "$t1 - $t0" | bc)" >> "$RES/report_runs.tsv"
  [ -s "$RES/reports/$slug.err" ] || rm -f "$RES/reports/$slug.err"
}
export -f one; export WORK RES PY
mkdir -p "$WORK/empty"; : > "$RES/report_runs.tsv"
awk -F'\t' 'NR>1 && $2=="read" {print $1}' "$RES/download.tsv" | xargs -P 3 -I{} bash -c 'one {}'
