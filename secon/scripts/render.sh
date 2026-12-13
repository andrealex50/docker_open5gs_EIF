#!/usr/bin/env bash
# Render SECON templates into secon/run/<profile>/ (not versioned).
# Usage: render.sh local            -> UPF B = 172.22.0.60
#        render.sh lab LAB_ENV_FILE  -> UPF B from SECON_UPF_B_ADDR in that file
set -euo pipefail
cd "$(dirname "$0")/.."
PROFILE=$1
case "$PROFILE" in
  local) SECON_UPF_B_ADDR=172.22.0.60 ;;
  lab)   set -a; . "$2"; set +a; : "${SECON_UPF_B_ADDR:?}" ;;
  *) echo "profile: local|lab"; exit 1 ;;
esac
mkdir -p run/$PROFILE run/log-b
sed "s|SECON_UPF_B_ADDR|$SECON_UPF_B_ADDR|g" smf/smf.yaml.tpl > run/$PROFILE/smf.yaml
echo "rendered run/$PROFILE/smf.yaml (UPF B = $SECON_UPF_B_ADDR)"
