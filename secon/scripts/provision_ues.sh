#!/usr/bin/env bash
# Provision camera subscribers in the Open5GS MongoDB (idempotent upsert).
# Usage: provision_ues.sh MONGO_CONTAINER IMSI [IMSI...]
# Key/OP/AMF from env UE1_KI, UE1_OP, UE1_AMF (same as the repo's .env).
set -euo pipefail
MONGO=$1; shift
: "${UE1_KI:?}" "${UE1_OP:?}" "${UE1_AMF:?}"
for IMSI in "$@"; do
docker exec "$MONGO" mongosh open5gs --quiet --eval "
db.subscribers.replaceOne({imsi: '$IMSI'}, {
  imsi: '$IMSI', msisdn: [], imeisv: [], mme_host: [], mme_realm: [], purge_flag: [],
  security: {k: '$UE1_KI', op: '$UE1_OP', opc: null, amf: '$UE1_AMF', sqn: NumberLong(64)},
  ambr: {downlink: {value: 1, unit: 3}, uplink: {value: 1, unit: 3}},
  slice: [{sst: 1, default_indicator: true, session: [{
    name: 'internet', type: 3,
    qos: {index: 9, arp: {priority_level: 8, pre_emption_capability: 1, pre_emption_vulnerability: 1}},
    ambr: {downlink: {value: 1, unit: 3}, uplink: {value: 1, unit: 3}},
    pcc_rule: [], _id: new ObjectId()}], _id: new ObjectId()}],
  access_restriction_data: 32, subscriber_status: 0, operator_determined_barring: 0,
  network_access_mode: 0, subscribed_rau_tau_timer: 12, __v: 0
}, {upsert: true});
print('$IMSI provisioned');
"
done
