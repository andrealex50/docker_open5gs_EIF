# SECON testbed SMF: two UPFs (A = SMF_UPF_IP, B = SECON_UPF_B_ADDR), same DNN and S-NSSAI.
# SMF GTP-U on port 2153: in the lab the gNB uses UDP 2152 on the same host.
# Rendered by secon/scripts/render.sh; the SMF init script substitutes the remaining names.
logger:
    file:
      path: /open5gs/install/var/log/open5gs/smf.log

sbi:
    server:
      no_tls: true
    client:
      no_tls: true

global:
  max:
    ue: MAX_NUM_UE
  parameter:
      no_ipv4v6_local_addr_in_packet_filter: true

smf:
    freeDiameter: /open5gs/install/etc/freeDiameter/smf.conf
    sbi:
      server:
        - address: SMF_IP
          port: 7777
      client:
        nrf:
          - uri: http://NRF_IP:7777
        scp:
          - uri: http://SCP_IP:7777
    gtpc:
      server:
        - address: SMF_IP
    gtpu:
      server:
        - address: SMF_IP
          port: 2153
    pfcp:
      server:
        - address: SMF_IP
      client:
        upf:
          - address: SMF_UPF_IP
          - address: SECON_UPF_B_ADDR
    session:
      - subnet: UE_IPV4_INTERNET_APN_SUBNET
        gateway: UE_IPV4_INTERNET_APN_GATEWAY_IP
        dnn: internet
    dns:
      - SMF_DNS1
      - SMF_DNS2
      - 2001:4860:4860::8888
      - 2001:4860:4860::8844
    p-cscf:
      - PCSCF_IP
    mtu: 1450
    metrics:
      server:
        - address: SMF_IP
          port: 9091
