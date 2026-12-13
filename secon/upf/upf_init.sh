#!/bin/bash
# SECON UPF init: create ogstun for the UE pool (no NAT rule), render config, run UPF.
# Env: SECON_UPF_ADDR, SECON_SMF_ADDR, SECON_UE_SUBNET (e.g. 192.168.100.0/24)
set -e
export LD_LIBRARY_PATH=/open5gs/install/lib/$(uname -m)-linux-gnu
: "${SECON_UPF_ADDR:?}" "${SECON_SMF_ADDR:?}" "${SECON_UE_SUBNET:?}"
GW=$(python3 -c "import ipaddress,sys; print(next(ipaddress.ip_network(sys.argv[1]).hosts()))" "$SECON_UE_SUBNET")
PFX=${SECON_UE_SUBNET#*/}
ip link delete ogstun 2>/dev/null || true
ip tuntap add name ogstun mode tun
ip addr add $GW/$PFX dev ogstun
ip link set ogstun up
mkdir -p /open5gs-EIF/install/etc/open5gs
sed -e "s|SECON_UPF_ADDR|$SECON_UPF_ADDR|g; s|SECON_SMF_ADDR|$SECON_SMF_ADDR|g" \
    -e "s|SECON_UE_SUBNET|$SECON_UE_SUBNET|g; s|SECON_UE_GW|$GW|g" \
    /mnt/secon-upf/upf.yaml > /open5gs-EIF/install/etc/open5gs/upf.yaml
cd /open5gs/install/bin
exec ./open5gs-upfd -c /open5gs-EIF/install/etc/open5gs/upf.yaml
