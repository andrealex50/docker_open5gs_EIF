# SECON testbed (work in progress)

Selective relocation of one camera's video between two edge sites, each with
its own UPF and detector replicas, with energy read per site.

- `smf/smf.yaml.tpl`: SMF with two UPFs (A, B) on the same DNN and S-NSSAI.
- `app/`: test application. `replica.py` (OpenCV HOG detector, one result per
  frame, per-instance log), `emitter.py` (one per UE, bound to the UE tunnel,
  planned 5 fps schedule kept during interruptions), `edge_agent.py` (per-camera
  N6 DNAT rule and byte counters in its own iptables chains, replica start/stop),
  `make_video.py` (deterministic clip and reference detections).
- `local/compose.yaml`: single-host rehearsal (core, 2 UPFs, gNB, 2 UEs, agents,
  emitters).
- `scripts/`: template rendering and subscriber provisioning.

The SMF side is in the open5gs-EIF submodule (`src/smf/upf-pref.c`): a local,
non-3GPP API `PUT /nsmf-upfpref/v1/preferences/{prefId}` with
`{"supi","dnn","snssai":{"sst"},"upf","validitySec","relocate"}`. It is used at
initial UPF selection and, for an existing session on another UPF, deletes the
N4 session first and then sends PDU Session Release Command with 5GSM cause #39
so the UE re-establishes on the preferred UPF.

Local rehearsal:

```bash
secon/scripts/render.sh local
cd secon/local && docker compose --env-file ../../.env up -d
```

Lab-specific addresses and data are kept outside this repository.
