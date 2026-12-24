#!/bin/bash
# reports.sh SLUG: the tool's text report and its JSON for one board, with run time and exit code
T=/tmp/claude-0/s/655830748225/scratchpad/tool; . $T/.venv/cloud-env.sh
slug=$1; pcb=$(ls /tmp/blind4/boards/$slug/*.kicad_pcb | head -1)
cd /tmp/blind4
t0=$(date +%s.%N)
timeout 1800 python -m emc_advisor report "$pcb" --all --held > reports/$slug.txt 2> reports/$slug.err; code=$?
t1=$(date +%s.%N)
timeout 1800 python -m emc_advisor report "$pcb" --json > json/$slug.json 2> json/$slug.err; code2=$?
echo -e "$slug\t$code\t$(echo "$t1 - $t0" | bc)\t$code2" >> reports/times.tsv
