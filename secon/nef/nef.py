"""SECON minimal NEF: energy event exposure from the EIF to an AF.

Northbound (AF, HTTP/1.1 or h2c):
  POST   /3gpp-energy/v1/{afId}/subscriptions        create; NEF subscribes at the EIF
  GET    /3gpp-energy/v1/{afId}/subscriptions[/{id}]
  DELETE /3gpp-energy/v1/{afId}/subscriptions/{id}   NEF removes the EIF subscription
  body: {"notificationDestination": url, "supi": "imsi-...", "dnn": "internet",
         "snssai": {"sst": 1, "sd": "..."}, "event": "PDU_SESSION_ENERGY",
         "repPeriod": 10, "propagateMeta": true}
  No appId is sent to the core (PDU_SESSION_ENERGY per camera session).

Southbound (EIF, h2c with prior knowledge, served by hypercorn):
  POST /nef-callback/v1/energy/{id}   EnergyEeNotif from the EIF (validated), forwarded to the AF.

Every hop is logged to NEF_LOG (JSONL): AF request, EIF request/response, EIF notification as
received, AF forward status. Not a 3GPP-conformant NEF: only what the testbed needs.
"""
import json
import os
import time
import uuid

import httpx
from fastapi import FastAPI, HTTPException, Request, Response

EIF = os.environ.get('NEF_EIF_URI', 'http://172.22.0.43:7777')
SELF = os.environ.get('NEF_CALLBACK_BASE', 'http://172.22.0.45:7777')
LOG = os.environ.get('NEF_LOG', '/data/nef.jsonl')
EVENTS = {'UE_ENERGY', 'PDU_SESSION_ENERGY', 'UE_SNSSAI_ENERGY'}

app = FastAPI(title='SECON minimal NEF')
subs = {}  # id -> dict(afId, request, eifSubId, eifLocation, created)
_log = open(LOG, 'a', buffering=1) if LOG else None


def log(**kw):
    if _log:
        _log.write(json.dumps({'utc_ns': time.time_ns(), **kw}, separators=(',', ':')) + '\n')


def eif_client():
    # h2c with prior knowledge towards the Open5GS SBI server
    return httpx.Client(http1=False, http2=True, timeout=5)


@app.post('/3gpp-energy/v1/{af_id}/subscriptions', status_code=201)
async def create(af_id: str, request: Request, response: Response):
    body = await request.json()
    for k in ('notificationDestination', 'supi'):
        if not body.get(k):
            raise HTTPException(400, f'{k} required')
    event = body.get('event', 'PDU_SESSION_ENERGY')
    if event not in EVENTS:
        raise HTTPException(400, f'event {event} not exposed by this NEF')
    sid = uuid.uuid4().hex[:12]
    sset = {'event': event, 'subscSetId': 's1', 'supi': body['supi']}
    if body.get('dnn'):
        sset['dnn'] = body['dnn']
    if body.get('snssai'):
        sset['snssai'] = body['snssai']
    if body.get('repPeriod'):
        sset['repPeriod'] = int(body['repPeriod'])
    eif_req = {'notifUri': f'{SELF}/nef-callback/v1/energy/{sid}', 'eventsSubscSets': {'s1': sset}}
    log(hop='af->nef', op='create', afId=af_id, id=sid, body=body)
    t0 = time.time_ns()
    with eif_client() as c:
        r = c.post(f'{EIF}/neif-ee/v1/subscriptions', json=eif_req)
    log(hop='nef->eif', op='create', id=sid, request=eif_req, status=r.status_code,
        location=r.headers.get('location'), http_version=r.http_version, ms=(time.time_ns() - t0) / 1e6,
        response=r.text[:2000])
    if r.status_code != 201:
        raise HTTPException(502, f'EIF refused: {r.status_code} {r.text[:300]}')
    loc = r.headers.get('location', '')
    subs[sid] = dict(afId=af_id, request=body, eifSubId=loc.rstrip('/').split('/')[-1], eifLocation=loc,
                     created=time.time_ns(), notifications=0)
    response.headers['location'] = f'/3gpp-energy/v1/{af_id}/subscriptions/{sid}'
    return {'id': sid, 'eifSubId': subs[sid]['eifSubId'], **body}


@app.get('/3gpp-energy/v1/{af_id}/subscriptions')
def list_subs(af_id: str):
    return [{'id': k, **v} for k, v in subs.items() if v['afId'] == af_id]


@app.get('/3gpp-energy/v1/{af_id}/subscriptions/{sid}')
def get_sub(af_id: str, sid: str):
    if sid not in subs or subs[sid]['afId'] != af_id:
        raise HTTPException(404)
    return {'id': sid, **subs[sid]}


@app.delete('/3gpp-energy/v1/{af_id}/subscriptions/{sid}', status_code=204)
def delete_sub(af_id: str, sid: str):
    s = subs.get(sid)
    if not s or s['afId'] != af_id:
        raise HTTPException(404)
    with eif_client() as c:
        r = c.delete(f"{EIF}/neif-ee/v1/subscriptions/{s['eifSubId']}")
    log(hop='nef->eif', op='delete', id=sid, eifSubId=s['eifSubId'], status=r.status_code)
    subs.pop(sid, None)
    return Response(status_code=204)


def validate_notif(n):
    if not isinstance(n, dict) or not isinstance(n.get('subId'), str):
        return 'subId'
    reps = n.get('reports')
    if not isinstance(reps, list) or not reps:
        return 'reports'
    for r in reps:
        if r.get('event') not in EVENTS or not r.get('subscSetId') or not r.get('timeStamp'):
            return 'report fields'
        ei = r.get('energyInfo')
        if ei is not None and not isinstance(ei.get('energy'), (int, float)):
            return 'energyInfo.energy'
        if ei is None and 'x-energyMeta' not in r:
            return 'report without energyInfo nor x-energyMeta'
    return None


def to_af(r, keep_meta):
    """EIF report -> AF view: subscSetId stays inside the core (hidden); energyInfo is exposed as
    energyInfoData (TS 29.122 naming on the AF side); the provenance extension only when asked."""
    out = {}
    for k, v in r.items():
        if k == 'subscSetId' or (k == 'x-energyMeta' and not keep_meta):
            continue
        out['energyInfoData' if k == 'energyInfo' else k] = v
    return out


@app.post('/nef-callback/v1/energy/{sid}', status_code=204)
async def eif_notify(sid: str, request: Request):
    t_rx = time.time_ns()
    raw = await request.body()
    try:
        n = json.loads(raw)
    except ValueError:
        n = None
    s = subs.get(sid)
    err = 'unknown subscription' if s is None else validate_notif(n)
    if s is not None and err is None and n['subId'] != s['eifSubId']:
        err = f"subId {n['subId']} != {s['eifSubId']}"
    log(hop='eif->nef', id=sid, http_version=request.scope.get('http_version'), valid=err is None, erro=err,
        body=n if n is not None else raw[:2000].decode(errors='replace'))
    if err:
        raise HTTPException(400, err)
    s['notifications'] += 1
    keep_meta = bool(s['request'].get('propagateMeta'))
    out = {'subscription': f"/3gpp-energy/v1/{s['afId']}/subscriptions/{sid}", 'supi': s['request']['supi'],
           'reports': [to_af(r, keep_meta) for r in n['reports']],
           'nefReceivedNs': t_rx}
    t0 = time.time_ns()
    try:
        async with httpx.AsyncClient(timeout=5) as c:
            r = await c.post(s['request']['notificationDestination'], json=out)
        status = r.status_code
    except httpx.HTTPError as e:
        status = f'erro: {e}'
    log(hop='nef->af', id=sid, status=status, ms=(time.time_ns() - t0) / 1e6, reports=len(out['reports']))
    return Response(status_code=204)


@app.get('/health')
def health():
    return {'subscriptions': len(subs), 'eif': EIF}
