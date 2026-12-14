#!/bin/sh
# After the E0 queue: E0/G2 analysis -> pilot protocol -> lab smoke test of the adapter -> pilot ->
# frozen protocol. Stops at the first failed step; never starts the campaign (the first full round
# is started by hand after the files are checked, OPERACAO.md).
# Usage: depois_e0.sh BASE CONFIG E0_DIR KIT REFERENCE VIDEO SMOKE_CSV PILOT_CSV COMMIT_DOCKER COMMIT_CORE
# Log: BASE/depois_e0.jsonl ; stop between steps: touch BASE/PARAR_CADEIA
set -u
BASE=$1; CFG=$2; E0=$3; KIT=$4; REF=$5; VIDEO=$6; SMOKE=$7; PILOT=$8; CD=$9; shift 9; CC=$1
APP=$(cd "$(dirname "$0")/../app" && pwd)
# BASE/commits (two words: docker core), if present, overrides the arguments: the code may be
# updated (and committed) while the chain waits for E0
commits() { [ -f "$BASE/commits" ] && { read CD CC < "$BASE/commits"; }; true; }
LOG=$BASE/depois_e0.jsonl
log() { echo "{\"utc\":\"$(date -u +%FT%TZ)\",$1}" >> "$LOG"; }
stop_if() { [ -e "$BASE/PARAR_CADEIA" ] && { log "\"fase\":\"parado\""; exit 0; }; }

log "\"fase\":\"espera_e0\""
while pgrep -f "e0_fila.sh" > /dev/null; do sleep 30; done
log "\"fase\":\"e0_terminada\""
stop_if

# E0 analysis per series, then profiles and G2
for r in "$E0"/E0-*; do
  [ -f "$r/e0_resultado.json" ] || python3 "$APP/e0_analise.py" "$r" "$REF" > "$r/e0_analise.txt" 2>&1
done
python3 "$APP/perfis_e0.py" "$BASE/perfis.json" "$E0"/E0-*/e0_resultado.json > "$BASE/perfis.txt" 2>&1 \
  || { log "\"fase\":\"perfis_falhou\""; exit 1; }
python3 "$APP/g2_horizontes.py" "$BASE/g2.json" "$E0"/E0-* > "$BASE/g2.txt" 2>&1 \
  || { log "\"fase\":\"g2_falhou\""; exit 1; }
H=$(python3 -c "import json;print(json.load(open('$BASE/perfis.json')).get('H_proposto') or '')")
log "\"fase\":\"perfis\",\"H\":\"$H\""
[ -n "$H" ] || { log "\"fase\":\"sem_H\",\"nota\":\"nenhum nivel 3..5 dentro da capacidade nos dois sites\""; exit 1; }
stop_if

commits
# pilot protocol: template + H + observed versions (not frozen: modelo stays true)
python3 - "$KIT/protocolo.modelo.json" "$BASE/protocolo_piloto_em_uso.json" "$H" "$VIDEO" "$CD" "$CC" <<'EOF'
import json, sys
p = json.load(open(sys.argv[1]))
p['carga']['H'] = {'camaras': int(sys.argv[3])}
import hashlib
from pathlib import Path
h = hashlib.sha256()
for f in sorted(Path(sys.argv[4]).rglob('*')):
    if f.is_file():
        h.update(f.name.encode()); h.update(f.read_bytes())
p['carga']['video_sha256'] = h.hexdigest()
p['versoes_observadas'].update(commit_docker=sys.argv[5], commit_core=sys.argv[6], adaptador='secon-adaptador/1')
p['nota'] = 'protocolo do piloto: modelo + H de E0 + versoes; nao congelado'
json.dump(p, open(sys.argv[2], 'w'), indent=1)
EOF
log "\"fase\":\"protocolo_piloto_em_uso\""
stop_if

run_series() {  # $1 = csv, $2 = series folder under KIT
  python3 "$APP/adaptador.py" --config "$CFG" --protocolo "$BASE/protocolo_piloto_em_uso.json" --kit "$KIT" \
    --serie "$2" --referencia "$REF" --perfis "$BASE/perfis.json" --piloto "$1" --tentativas-max 2 \
    > "$BASE/$(basename "$2").log" 2>&1
  python3 - "$1" "$KIT/$2" <<'EOF'
import csv, json, sys
from pathlib import Path
rows = [r['id'] for r in csv.DictReader(open(sys.argv[1]))]
ok = {p.parent.parent.name for p in Path(sys.argv[2]).glob('*/*/qc.json') if json.loads(p.read_text()).get('dados_validos')}
missing = [r for r in rows if r not in ok]
print(json.dumps(missing))
sys.exit(1 if missing else 0)
EOF
}

log "\"fase\":\"smoke_inicio\""
if ! M=$(run_series "$SMOKE" dados/smoke); then log "\"fase\":\"smoke_falhou\",\"em_falta\":$M"; exit 1; fi
log "\"fase\":\"smoke_ok\""
stop_if

log "\"fase\":\"piloto_inicio\""
if ! M=$(run_series "$PILOT" dados/piloto); then log "\"fase\":\"piloto_incompleto\",\"em_falta\":$M"; exit 1; fi
log "\"fase\":\"piloto_ok\""
stop_if

commits
python3 "$APP/protocolo_piloto.py" --modelo "$KIT/protocolo.modelo.json" --out "$BASE/protocolo.congelado.json" \
  --perfis "$BASE/perfis.json" --g2 "$BASE/g2.json" --piloto "$KIT/dados/piloto" --config "$CFG" --video "$VIDEO" \
  --commit-docker "$CD" --commit-core "$CC" > "$BASE/protocolo_congelado.txt" 2>&1 \
  && log "\"fase\":\"protocolo_congelado\",\"ficheiro\":\"protocolo.congelado.json\"" \
  || log "\"fase\":\"congelar_falhou\""
log "\"fase\":\"fim\",\"nota\":\"campanha nao iniciada: verificar ficheiros e arrancar a 1a ronda\""
