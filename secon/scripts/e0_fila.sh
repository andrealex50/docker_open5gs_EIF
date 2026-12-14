#!/bin/sh
# E0 queue on the central node: alternating edges so each edge's three series fall at different
# hours (about 3 h apart). One series at a time; nothing else may run on the machines meanwhile.
# Usage: e0_fila.sh CONFIG OUT_DIR [SEQUENCE]   (default sequence: A B A B A B; seeds 1..6)
# Stop: touch OUT_DIR/PARAR (takes effect between series).
set -u
CFG=$1; OUT=$2; SEQ=${3:-"A B A B A B"}
APP=$(dirname "$0")/../app
mkdir -p "$OUT"
n=0
for site in $SEQ; do
  n=$((n + 1))
  [ -e "$OUT/PARAR" ] && { echo "{\"fila\":\"parada\",\"antes_da_serie\":$n}" >> "$OUT/fila.jsonl"; exit 0; }
  echo "{\"fila\":\"inicio\",\"serie\":$n,\"site\":\"$site\",\"utc\":\"$(date -u +%FT%TZ)\"}" >> "$OUT/fila.jsonl"
  python3 "$APP/orch.py" --config "$CFG" e0 --site "$site" --out "$OUT" --seed "$n" > "$OUT/serie_$n.log" 2>&1
  rc=$?
  echo "{\"fila\":\"fim\",\"serie\":$n,\"site\":\"$site\",\"rc\":$rc,\"utc\":\"$(date -u +%FT%TZ)\"}" >> "$OUT/fila.jsonl"
done
