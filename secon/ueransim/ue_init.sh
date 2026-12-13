#!/bin/bash
# SECON camera UE: one UERANSIM UE per container, one PDU session (internet, SST 1).
# Env: CAM_IMSI, CAM_IMEI, CAM_IMEISV, optional CAM_KI/CAM_OP/CAM_AMF (default UE1_*),
#      NR_GNB_IP (gNB RLS address), MCC, MNC.
set -e
CFG=/UERANSIM/config/ue_cam.yaml
cp /mnt/secon/ue_cam.yaml $CFG
sed -i "s|MNC|${MNC}|g; s|MCC|${MCC}|g" $CFG
sed -i "s|CAM_KI|${CAM_KI:-$UE1_KI}|g; s|CAM_OP|${CAM_OP:-$UE1_OP}|g; s|CAM_AMF|${CAM_AMF:-$UE1_AMF}|g" $CFG
sed -i "s|CAM_IMEISV|${CAM_IMEISV}|g; s|CAM_IMEI|${CAM_IMEI}|g; s|CAM_IMSI|${CAM_IMSI}|g" $CFG
sed -i "s|NR_GNB_IP|${NR_GNB_IP}|g" $CFG
cd /UERANSIM/build
exec ./nr-ue -c $CFG
