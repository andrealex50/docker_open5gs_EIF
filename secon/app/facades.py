#!/usr/bin/env python3
"""Facades over the SECON testbed, reproducing only the operations the paper uses.

  CAMARA Edge Application Management r1.1 (API 0.1.0-alpha.1)  {root}/edge-application-management/v0.1alpha1
      POST/GET /apps, GET/DELETE /apps/{appId}             application registration (appId)
      POST/GET /appinstances, DELETE /appinstances/{id}    one replica of the detector in a zone
      GET /edge-cloud-zones                                one zone per edge site (static discovery)
  CAMARA Traffic Influence r1.3 (API 0.10.0)                   {root}/traffic-influence/v0.10
      POST /traffic-influence-devices                      per camera (device), towards an instance or zone
      GET /traffic-influences, GET/DELETE /traffic-influences/{id}
  ETSI GS NFV-SOL 005 V5.4.1 (NS LCM 2.3.0, NS PM 2.3.0)       {root}/nslcm/v2, {root}/nspm/v2
      GET /ns_instances, GET /ns_instances/{id}            one NS per zone, VNF instance per app instance
      GET /ns_lcm_op_occs, GET /ns_lcm_op_occs/{id}        UPDATE occurrences for instance add/remove
      POST/GET /pm_jobs, GET /pm_jobs/{id}, GET /pm_jobs/{id}/reports/{rid}   local reads, no callback
  SECON (not standard)                                         {root}/secon/v1
      GET /declaration                                     facades, versions, local links, limitations
      GET /confirmations/{cam}                             per-camera confirmation from the application API
      GET /phases                                          phase timestamps of every TI operation

A traffic influence moves one camera's PDU session with the orchestrator's verified procedure
(orch.Run.move): SMF per-UE UPF preference (local NEF-SMF link, see /declaration), new session on the
destination UPF, N6 rule towards the instance, first packet, first useful result, confirmation, then
removal at the source. TI state: ordered (accepted) -> created (session on the destination UPF)
-> active (N6 rule installed: network path ready); error when the network part fails. After active a
policy runs (default: confirm useful video, then remove the source; no confirmation -> revert, error).
Every phase is logged with its timestamp; 'ready' (EAM) and 'active' (TI) are kept apart.
"""
import argparse
import json
import re
import threading
import time
import uuid
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import orch

NS = uuid.UUID('7f7a3c2e-5b1d-4c38-9a51-2f0e6d4c9b10')
EAM = '/edge-application-management/v0.1alpha1'
TI = '/traffic-influence/v0.10'
NSLCM = '/nslcm/v2'
NSPM = '/nspm/v2'
SECON = '/secon/v1'
NAME_RE = re.compile(r'^[A-Za-z][A-Za-z0-9_]{1,63}$')
PROVIDER_RE = re.compile(r'^[A-Za-z][A-Za-z0-9_]{7,63}$')
MANIFEST_REQ = ['name', 'version', 'appProvider', 'packageType', 'appRepo', 'requiredResources', 'componentSpec']


def iso(ns=None):
    ns = ns or time.time_ns()
    return time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(ns / 1e9)) + f'.{(ns // 1000000) % 1000:03d}Z'


class ApiError(Exception):
    def __init__(self, status, code, msg):
        super().__init__(msg)
        self.status, self.code, self.msg = status, code, msg


class FacadeRun(orch.Run):
    """orch.Run whose events also drive the TI resource states."""

    def __init__(self, cfg, run_dir, run_id, on_event):
        super().__init__(cfg, run_dir, run_id)
        self.on_event = on_event

    def event(self, **kw):
        e = super().event(**kw)
        self.on_event(e)
        return e


class Facades:
    def __init__(self, cfg, out):
        self.cfg = cfg
        self.lock = threading.RLock()
        self.run = FacadeRun(cfg, out, Path(out).name, self.on_run_event)
        self.apps, self.instances, self.tis, self.ops, self.pm_jobs = {}, {}, {}, {}, {}
        self.op_index = {}           # orch op id -> TI id
        self.zones = {}
        for site in cfg['sites']:
            zid = str(uuid.uuid5(NS, f'zone:{site}'))
            self.zones[zid] = {'site': site, 'nsId': str(uuid.uuid5(NS, f'ns:{site}'))}
        self.state_file = Path(out) / 'facades_estado.json'
        self.after_active = None     # policy after TI active (None: confirm video, then remove the source)
        self.inject = {}             # E4 test injections: {'instancia_falha': {site}, 'ti_falha': {cam}}

    # ---------- persistence / log ----------
    def save(self):
        with self.lock:
            st = {'apps': self.apps, 'instances': self.instances, 'tis': self.tis, 'ops': self.ops,
                  'pm_jobs': {k: {**v, 'reports': v['reports'][-5:]} for k, v in self.pm_jobs.items()}}
            self.state_file.write_text(json.dumps(st, indent=1, default=str))

    def log(self, **kw):
        return self.run.event(camada='fachada', **kw)

    # ---------- zones ----------
    def zone_of_site(self, site):
        return next(z for z, v in self.zones.items() if v['site'] == site)

    def zone_status(self, zid):
        code, _ = self.run.agent(self.zones[zid]['site'], 'GET', '/n6/cams')
        return 'active' if code == 200 else 'inactive'

    def zone_json(self, zid):
        return {'edgeCloudZoneId': zid, 'edgeCloudZoneName': f"zone_{self.zones[zid]['site']}",
                'edgeCloudZoneStatus': self.zone_status(zid), 'edgeCloudProvider': 'secon_testbed',
                'edgeCloudRegion': 'secon_lab'}

    # ---------- EAM: apps ----------
    def submit_app(self, body):
        miss = [k for k in MANIFEST_REQ if k not in body]
        if miss:
            raise ApiError(400, 'INVALID_ARGUMENT', f'missing {miss}')
        if not NAME_RE.match(str(body['name'])) or not PROVIDER_RE.match(str(body['appProvider'])):
            raise ApiError(400, 'INVALID_ARGUMENT', 'name or appProvider does not match the pattern')
        with self.lock:
            for a in self.apps.values():
                if a['name'] == body['name'] and a['version'] == body['version'] and a['appProvider'] == body['appProvider']:
                    raise ApiError(409, 'CONFLICT', 'application already registered')
            app_id = str(uuid.uuid4())
            self.apps[app_id] = {**body, 'appId': app_id}
        self.log(fase='eam_app_registada', appId=app_id, name=body['name'])
        self.save()
        return 201, {'appId': app_id}, {}

    def get_app(self, app_id):
        if app_id not in self.apps:
            raise ApiError(404, 'NOT_FOUND', 'appId not found')
        return 200, {'appManifest': self.apps[app_id]}, {}

    def delete_app(self, app_id):
        with self.lock:
            if app_id not in self.apps:
                raise ApiError(404, 'NOT_FOUND', 'appId not found')
            if any(i['appId'] == app_id for i in self.instances.values()):
                raise ApiError(409, 'CONFLICT', 'application has instances')
            del self.apps[app_id]
        self.log(fase='eam_app_removida', appId=app_id)
        self.save()
        return 204, None, {}

    # ---------- EAM: instances ----------
    def free_replica(self, site):
        used = {i['_replica'] for i in self.instances.values() if i['_site'] == site}
        for rid in sorted(self.cfg['replica_ports']):
            if rid.startswith(site) and rid not in used:
                return rid
        raise ApiError(409, 'CONFLICT', f'no free replica slot in zone {site}')

    def create_instance(self, body):
        for k in ('name', 'appId', 'edgeCloudZoneId'):
            if k not in body:
                raise ApiError(400, 'INVALID_ARGUMENT', f'missing {k}')
        if not NAME_RE.match(str(body['name'])):
            raise ApiError(400, 'INVALID_ARGUMENT', 'name does not match the pattern')
        if body['appId'] not in self.apps:
            raise ApiError(404, 'NOT_FOUND', 'appId not registered')
        if body['edgeCloudZoneId'] not in self.zones:
            raise ApiError(404, 'NOT_FOUND', 'edgeCloudZoneId not found')
        site = self.zones[body['edgeCloudZoneId']]['site']
        with self.lock:
            rid = self.free_replica(site)
            iid = str(uuid.uuid4())
            inst = {'name': body['name'], 'appId': body['appId'], 'appInstanceId': iid,
                    'appProvider': self.apps[body['appId']]['appProvider'], 'status': 'instantiating',
                    'edgeCloudZoneId': body['edgeCloudZoneId'], '_site': site, '_replica': rid,
                    '_vnfId': str(uuid.uuid5(NS, f'vnf:{iid}')), '_t': {'aceite': time.time_ns()}}
            self.instances[iid] = inst
            op = self.new_op(site, 'UPDATE', {'updateType': 'ADD_VNF', 'addVnfIstance': [{'vnfInstanceId': inst['_vnfId']}]})
        self.log(fase='eam_instancia_aceite', appInstanceId=iid, site=site, replica=rid, nsLcmOpOccId=op)
        threading.Thread(target=self._instantiate, args=(iid, op), daemon=True).start()
        self.save()
        return 202, self.inst_json(inst), {'Location': f'{EAM}/appinstances/{iid}'}

    def _instantiate(self, iid, op):
        inst = self.instances[iid]
        try:
            if inst['_site'] in self.inject.get('instancia_falha', ()):
                raise RuntimeError('injected: instance does not start')
            h = self.run.ensure_replica(inst['_site'], inst['_replica'], *self.cfg['replica_ports'][inst['_replica']])
            with self.lock:
                inst['status'] = 'ready'
                inst['_t']['ready'] = time.time_ns()
            self.log(fase='eam_instancia_ready', appInstanceId=iid, health=h)
            self.end_op(op, 'COMPLETED')
        except Exception as e:  # noqa: BLE001
            with self.lock:
                inst['status'] = 'failed'
            self.log(fase='eam_instancia_falhou', appInstanceId=iid, erro=str(e))
            self.end_op(op, 'FAILED', str(e))
        self.save()

    def inst_json(self, i):
        out = {k: v for k, v in i.items() if not k.startswith('_')}
        if i['status'] == 'ready':
            out['componentEndpointInfo'] = [{'interfaceId': 'detector',
                                             'accessPoints': {'port': int(self.cfg.get('vip_port', 5000)),
                                                              'ipv4Addresses': [self.cfg['vip']]}}]
        return out

    def list_instances(self, q):
        r = [self.inst_json(i) for i in self.instances.values()
             if (not q.get('appId') or i['appId'] == q['appId'])
             and (not q.get('appInstanceId') or i['appInstanceId'] == q['appInstanceId'])]
        return 200, r, {}

    def delete_instance(self, iid):
        with self.lock:
            inst = self.instances.get(iid)
            if not inst:
                raise ApiError(404, 'NOT_FOUND', 'appInstanceId not found')
            busy = [t for t in self.tis.values() if t.get('appInstanceId') == iid and t['state'] in ('ordered', 'created', 'active')]
            if busy:
                raise ApiError(409, 'CONFLICT', 'instance serves an active traffic influence')
            inst['status'] = 'terminating'
            op = self.new_op(inst['_site'], 'UPDATE', {'updateType': 'REMOVE_VNF', 'removeVnfInstanceId': [inst['_vnfId']]})
        self.log(fase='eam_instancia_remocao', appInstanceId=iid, nsLcmOpOccId=op)
        threading.Thread(target=self._terminate, args=(iid, op), daemon=True).start()
        return 202, None, {}

    def _terminate(self, iid, op):
        inst = self.instances[iid]
        code, r = self.run.agent(inst['_site'], 'DELETE', f"/replicas/{inst['_replica']}")
        ok = code == 200
        with self.lock:
            if ok:
                del self.instances[iid]
            else:
                inst['status'] = 'failed'
        self.log(fase='eam_instancia_removida' if ok else 'eam_instancia_remocao_falhou', appInstanceId=iid, http=code, resp=r)
        self.end_op(op, 'COMPLETED' if ok else 'FAILED', None if ok else str(r))
        self.save()

    # ---------- TI ----------
    def cam_of_device(self, dev):
        if not isinstance(dev, dict) or not dev:
            raise ApiError(400, 'INVALID_ARGUMENT', 'device required')
        if 'phoneNumber' in dev or 'ipv6Address' in dev:
            raise ApiError(422, 'UNSUPPORTED_IDENTIFIER', 'only networkAccessIdentifier or ipv4Address')
        nai = dev.get('networkAccessIdentifier')
        ip = (dev.get('ipv4Address') or {}).get('privateAddress') or (dev.get('ipv4Address') or {}).get('publicAddress')
        for cam in self.cfg['cams']:
            if nai and nai == f'{cam}@secon.testbed':
                return cam
            if ip:
                s = self.run.session_of(cam)
                if s and s.get('ueIpv4') == ip:
                    return cam
        raise ApiError(404, 'IDENTIFIER_NOT_FOUND', 'device not found')

    def create_ti(self, body):
        for k in ('apiConsumerId', 'appId'):
            if k not in body:
                raise ApiError(400, 'INVALID_ARGUMENT', f'missing {k}')
        if body['appId'] not in self.apps:
            raise ApiError(404, 'NOT_FOUND', 'appId not registered (register with EAM first)')
        cam = self.cam_of_device(body.get('device'))
        inst = None
        if body.get('appInstanceId'):
            inst = self.instances.get(body['appInstanceId'])
            if not inst or inst['appId'] != body['appId']:
                raise ApiError(404, 'NOT_FOUND', 'appInstanceId not found for appId')
        elif body.get('edgeCloudZoneId'):
            cand = [i for i in self.instances.values() if i['appId'] == body['appId']
                    and i['edgeCloudZoneId'] == body['edgeCloudZoneId'] and i['status'] == 'ready']
            if not cand:
                raise ApiError(404, 'NOT_FOUND', 'no ready instance of appId in edgeCloudZoneId')
            inst = cand[0]
        else:
            raise ApiError(400, 'INVALID_ARGUMENT', 'appInstanceId or edgeCloudZoneId required')
        if inst['status'] != 'ready':
            raise ApiError(409, 'CONFLICT', 'instance not ready')
        sess = self.run.session_of(cam)
        upf_site = {v['upf']: k for k, v in self.cfg['sites'].items()}
        src = upf_site.get((sess or {}).get('upf'))
        if src is None:
            raise ApiError(409, 'CONFLICT', 'device has no operational session')
        with self.lock:
            if any(t['_cam'] == cam and t['state'] in ('ordered', 'created') for t in self.tis.values()):
                raise ApiError(409, 'CONFLICT', 'a traffic influence for this device is in progress')
            tid = str(uuid.uuid4())
            ti = {'trafficInfluenceID': tid, 'apiConsumerId': body['apiConsumerId'], 'appId': body['appId'],
                  'appInstanceId': inst['appInstanceId'], 'edgeCloudZoneId': inst['edgeCloudZoneId'],
                  'state': 'ordered', 'device': body['device'], '_cam': cam, '_src': src, '_dst': inst['_site'],
                  '_replica': inst['_replica'], '_fases': {'aceite': time.time_ns()}}
            for k in ('sourceTrafficFilters', 'destinationTrafficFilters', 'edgeCloudRegion'):
                if k in body:
                    ti[k] = body[k]
            self.tis[tid] = ti
        self.log(fase='ti_aceite', trafficInfluenceID=tid, cam=cam, origem=src, destino=inst['_site'],
                 appInstanceId=inst['appInstanceId'])
        threading.Thread(target=self._influence, args=(tid,), daemon=True).start()
        self.save()
        return 201, self.ti_json(ti), {'Location': f'{TI}/traffic-influences/{tid}'}

    def _influence(self, tid):
        ti = self.tis[tid]
        if ti['_src'] == ti['_dst']:
            # already served by that zone: point the N6 rule at the instance and confirm
            sess = self.run.session_of(ti['_cam'])
            code, r = self.run.agent(ti['_dst'], 'PUT', f"/n6/cams/{ti['_cam']}", {'ue_ip': sess['ueIpv4'], 'replica': ti['_replica']})
            self.set_ti(tid, 'created' if code in (200, 201) else 'error', 'regras_destino')
            if code in (200, 201):
                self.set_ti(tid, 'active', 'mesma_zona')
            return
        if ti['_cam'] in self.inject.get('ti_falha', ()):
            # E4 injection: this device's operation fails at the SMF (preference towards an unknown UPF)
            cam = ti['_cam']
            op = f"{self.run.id}:inj:{cam}:{tid[:8]}"
            self.run.event(fase='pedido', op=op, cam=cam, origem=ti['_src'], destino=ti['_dst'], injecao='ti_falha')
            code, r = self.run.smf('PUT', f'/init-{cam}', {'supi': self.cfg['cams'][cam]['supi'], 'dnn': 'internet',
                                                            'snssai': {'sst': 1}, 'validitySec': 60,
                                                            'upf': self.cfg.get('refused_upf', '192.0.2.1')})
            self.run.event(fase='erro', op=op, cam=cam, motivo=f'SMF {code}', resp=r)
            self.set_ti(tid, 'error', 'fim', http=code, injecao='ti_falha')
            return
        res = self.run.move(ti['_cam'], ti['_src'], ti['_dst'], ti['_replica'], pref_id=f"init-{ti['_cam']}",
                            confirm=False)
        if not res.get('ok_rede'):
            self.set_ti(tid, 'error', 'fim', resultado=res, op=res.get('op'))
            return
        ti['op'] = res.get('op')
        self.set_ti(tid, 'active', 'active', op=res.get('op'))
        policy = self.after_active or self.policy_video
        policy(tid, res)

    def policy_video(self, tid, res):
        """Default after TI active: confirm useful video at the destination instance, then remove the
        source rule; without confirmation, revert the camera to the source."""
        ti = self.tis[tid]
        conf = self.run.wait_confirm(ti['_cam'], ti['_dst'], ti['_replica'], res['op'], res['t_pedido'])
        if conf['t_confirmado'] is None:
            rev = self.run.revert(ti['_cam'], ti['_src'], ti['_dst'], f"init-{ti['_cam']}", res['op'])
            self.set_ti(tid, 'error', 'revertida', reversao=rev)
            return
        rem = self.run.remove_source(ti['_cam'], ti['_src'], ti['_dst'], res['op'])
        with self.lock:
            ti['_fases']['confirmado'] = conf['t_confirmado']
        self.log(fase='ti_confirmada', trafficInfluenceID=tid, cam=ti['_cam'], **conf, **rem)

    def on_run_event(self, e):
        """Map orchestrator phases of a TI move onto the TI resource."""
        if e.get('camada') == 'fachada' or 'op' not in e:
            return
        with self.lock:
            tid = self.op_index.get(e['op'])
            if tid is None and e.get('fase') == 'pedido':
                cand = [t for t in self.tis.values() if t['_cam'] == e.get('cam') and t['state'] == 'ordered'
                        and 'op' not in t]
                if cand:
                    tid = cand[0]['trafficInfluenceID']
                    self.op_index[e['op']] = tid
                    cand[0]['op'] = e['op']
            if tid is None:
                return
            ti = self.tis[tid]
            ti['_fases'][e['fase']] = e['utc_ns']
            if e['fase'] == 'sessao_destino' and ti['state'] == 'ordered':
                ti['state'] = 'created'

    def set_ti(self, tid, state, fase, **kw):
        with self.lock:
            ti = self.tis[tid]
            ti['state'] = state
            ti['_fases'][fase] = time.time_ns()
        self.log(fase=f'ti_{state}', trafficInfluenceID=tid, cam=ti['_cam'], **kw)
        self.save()

    def ti_json(self, t):
        return {k: v for k, v in t.items() if not k.startswith('_') and k != 'op'}

    def delete_ti(self, tid):
        with self.lock:
            ti = self.tis.get(tid)
            if not ti:
                raise ApiError(404, 'NOT_FOUND', 'trafficInfluenceID not found')
            if ti['state'] in ('ordered', 'created'):
                raise ApiError(409, 'CONFLICT', 'operation in progress')
            ti['state'] = 'deletion in progress'
        # the session stays where it is; the influence resource is withdrawn (the N6 rule stays with the
        # service; a later influence or EAM removal changes it)
        self.set_ti(tid, 'deleted', 'removida')
        return 202, self.ti_json(ti), {}

    # ---------- SOL005 ----------
    def new_op(self, site, op_type, params):
        oid = str(uuid.uuid4())
        zid = self.zone_of_site(site)
        self.ops[oid] = {'id': oid, 'operationState': 'PROCESSING', 'stateEnteredTime': iso(),
                         'statusEnteredTime': iso(), 'nsInstanceId': self.zones[zid]['nsId'],
                         'lcmOperationType': op_type, 'startTime': iso(), 'isAutomaticInvocation': False,
                         'operationParams': params, 'isCancelPending': False,
                         '_links': {'self': {'href': f'{NSLCM}/ns_lcm_op_occs/{oid}'},
                                    'nsInstance': {'href': f"{NSLCM}/ns_instances/{self.zones[zid]['nsId']}"}}}
        return oid

    def end_op(self, oid, state, err=None):
        with self.lock:
            o = self.ops[oid]
            o['operationState'] = state
            o['stateEnteredTime'] = o['statusEnteredTime'] = iso()
            if err:
                o['error'] = {'status': 500, 'detail': err}
        self.log(fase='sol005_op', nsLcmOpOccId=oid, operationState=state)

    def ns_json(self, zid):
        z = self.zones[zid]
        vnfs = []
        for i in self.instances.values():
            if i['edgeCloudZoneId'] != zid:
                continue
            vnfs.append({'id': i['_vnfId'], 'vnfInstanceName': i['name'], 'vnfdId': str(uuid.uuid5(NS, 'vnfd:detector')),
                         'vnfProvider': i['appProvider'], 'vnfProductName': self.apps.get(i['appId'], {}).get('name', 'detector'),
                         'vnfSoftwareVersion': self.apps.get(i['appId'], {}).get('version', ''), 'vnfdVersion': '1',
                         'vnfPkgId': str(uuid.uuid5(NS, 'pkg:detector')),
                         'instantiationState': 'INSTANTIATED' if i['status'] == 'ready' else 'NOT_INSTANTIATED',
                         'instantiatedVnfInfo': {'vnfState': 'STARTED' if i['status'] == 'ready' else 'STOPPED'},
                         # map to the CAMARA instance (E1: SOL005 with a map to the instance)
                         'metadata': {'camaraAppInstanceId': i['appInstanceId'], 'camaraAppId': i['appId']}})
        return {'id': z['nsId'], 'nsInstanceName': f"ns_{z['site']}", 'nsInstanceDescription': f"SECON zone {z['site']}",
                'nsdId': str(uuid.uuid5(NS, 'nsd:secon')), 'nsdInfoId': str(uuid.uuid5(NS, 'nsdinfo:secon')),
                'nsState': 'INSTANTIATED', 'vnfInstance': vnfs,
                '_links': {'self': {'href': f"{NSLCM}/ns_instances/{z['nsId']}"}}}

    def create_pm_job(self, body):
        for k in ('objectType', 'objectInstanceIds', 'criteria', 'callbackUri'):
            if k not in body:
                raise ApiError(400, 'INVALID_ARGUMENT', f'missing {k}')
        ns_ids = {z['nsId']: zid for zid, z in self.zones.items()}
        bad = [x for x in body['objectInstanceIds'] if x not in ns_ids]
        if body['objectType'] != 'Ns' or bad:
            raise ApiError(422, 'UNPROCESSABLE', 'objectType Ns with known nsInstanceIds only')
        jid = str(uuid.uuid4())
        period = float(body['criteria'].get('collectionPeriod', 10))
        job = {'id': jid, 'objectType': 'Ns', 'objectInstanceIds': body['objectInstanceIds'],
               'criteria': body['criteria'], 'callbackUri': body['callbackUri'], 'reports': [],
               '_links': {'self': {'href': f'{NSPM}/pm_jobs/{jid}'}}, '_data': {}}
        self.pm_jobs[jid] = job
        threading.Thread(target=self._pm_loop, args=(jid, period, ns_ids), daemon=True).start()
        self.log(fase='sol005_pm_job', pmJobId=jid, objetos=body['objectInstanceIds'])
        return 201, self.pm_json(job), {'Location': f'{NSPM}/pm_jobs/{jid}'}

    def _pm_loop(self, jid, period, ns_ids):
        """Local reading of capacity and performance per zone (no notification is sent to callbackUri)."""
        prev = {}
        while jid in self.pm_jobs:
            entries = []
            t = iso()
            for ns_id in self.pm_jobs[jid]['objectInstanceIds']:
                site = self.zones[ns_ids[ns_id]]['site']
                code, h = self.run.agent(site, 'GET', '/host')
                code_r, reps = self.run.agent(site, 'GET', '/replicas')
                if code != 200:
                    continue
                vals = {}
                if ns_id in prev:
                    da = [y - x for x, y in zip(prev[ns_id]['cpu_jiffies'], h['cpu_jiffies'])]
                    if sum(da) > 0:
                        vals['VCpuUsageMeanNs'] = round(100 * (1 - (da[3] + da[4]) / sum(da)), 2)
                prev[ns_id] = h
                vals['MemoryAvailableKb'] = h.get('mem_available_kb')
                vals['ReplicasRunning'] = len(reps or []) if isinstance(reps, list) else len((reps or {}).get('replicas', []))
                total = sum(1 for r in self.cfg['replica_ports'] if r.startswith(site))
                used = sum(1 for i in self.instances.values() if i['_site'] == site)
                vals['ReplicaSlotsFree'] = total - used
                for m, v in vals.items():
                    if v is not None:
                        entries.append({'objectType': 'Ns', 'objectInstanceId': ns_id, 'performanceMetric': m,
                                        'performanceValues': [{'timeStamp': t, 'value': v}]})
            job = self.pm_jobs.get(jid)
            if job is None:
                return
            rid = str(uuid.uuid4())
            with self.lock:
                job['_data'][rid] = {'entries': entries}
                job['reports'].append({'href': f'{NSPM}/pm_jobs/{jid}/reports/{rid}', 'readyTime': t})
                if len(job['reports']) > 360:
                    old = job['reports'].pop(0)
                    job['_data'].pop(old['href'].rsplit('/', 1)[1], None)
            time.sleep(period)

    def pm_json(self, j):
        return {k: v for k, v in j.items() if k != '_data'}

    # ---------- SECON ----------
    def declaration(self):
        return {
            'fachadas': {
                'eam': {'contrato': 'CAMARA EdgeApplicationManagement r1.1', 'apiVersion': '0.1.0-alpha.1', 'base': EAM,
                        'operacoes': ['submitApp', 'getApps', 'getApp', 'deleteApp', 'createAppInstance',
                                      'getAppInstance', 'deleteAppInstance', 'getEdgeCloudZones']},
                'ti': {'contrato': 'CAMARA TrafficInfluence r1.3', 'apiVersion': '0.10.0', 'base': TI,
                       'operacoes': ['postTrafficInfluenceDevice', 'getTrafficInfluences', 'getTrafficInfluence',
                                     'deleteTrafficInfluence']},
                'sol005': {'contrato': 'ETSI GS NFV-SOL 005 V5.4.1', 'apiVersion': {'nslcm': '2.3.0', 'nspm': '2.3.0'},
                           'base': [NSLCM, NSPM],
                           'operacoes': ['GET ns_instances', 'GET ns_instances/{id}', 'GET ns_lcm_op_occs',
                                         'GET ns_lcm_op_occs/{id}', 'POST/GET pm_jobs', 'GET pm_jobs/{id}/reports/{rid}']}},
            'ligacoes_locais': {
                'nef_smf': 'TI aplica a preferência de UPF por UE diretamente na API local do SMF '
                           '(/nsmf-upfpref/v1/preferences, h2c), em vez de NEF->UDR/PCF->SMF; '
                           'a mudança usa libertação com causa #39 e nova sessão (SMF_RELOCATION).',
                'nef_eif': 'NEF mínima subscreve a EIF (Neif_EventExposure) e reenvia à AF.',
            },
            'limitacoes': ['Descoberta de zonas estática (uma zona por edge); não valida seleção por capacidade.',
                           'TI apenas por dispositivo (traffic-influence-devices); sem subscrições/notificações CAMARA.',
                           'EAM sem implantação real de pacotes: uma instância é uma réplica do detetor já presente na edge.',
                           'SOL005 só leitura do estado e das ocorrências UPDATE; PM por leitura local, sem callback.',
                           'Eliminar uma TI não reverte a sessão.'],
            'zonas': {zid: z['site'] for zid, z in self.zones.items()},
        }

    def confirmation(self, cam):
        sess = self.run.session_of(cam)
        upf_site = {v['upf']: k for k, v in self.cfg['sites'].items()}
        site = upf_site.get((sess or {}).get('upf'))
        if site is None:
            raise ApiError(404, 'NOT_FOUND', 'no session')
        code, n6 = self.run.agent(site, 'GET', '/n6/cams')
        rule = (n6 or {}).get('cams', {}).get(cam)
        out = {'cam': cam, 'site': site, 'ueIpv4': sess.get('ueIpv4'), 'regra_n6': rule}
        if rule:
            port_http = self.cfg['replica_ports'][rule['replica']][1]
            try:
                with urllib.request.urlopen(f"http://{self.cfg['sites'][site]['upf']}:{port_http}/cams", timeout=1) as f:
                    out['aplicacao'] = json.load(f)['cams'].get(cam)
            except OSError as e:
                out['aplicacao_erro'] = str(e)
        return 200, out, {}

    def phases(self):
        return 200, {tid: {'cam': t['_cam'], 'state': t['state'], 'fases_ns': t['_fases']} for tid, t in self.tis.items()}, {}

    # ---------- routing ----------
    def route(self, method, path, q, body):
        p = path.rstrip('/')
        if p.startswith(EAM):
            r = p[len(EAM):]
            if r == '/apps' and method == 'POST':
                return self.submit_app(body)
            if r == '/apps' and method == 'GET':
                return 200, [{'appManifest': a} for a in self.apps.values()], {}
            m = re.fullmatch(r'/apps/([^/]+)', r)
            if m and method == 'GET':
                return self.get_app(m[1])
            if m and method == 'DELETE':
                return self.delete_app(m[1])
            if r == '/appinstances' and method == 'POST':
                return self.create_instance(body)
            if r == '/appinstances' and method == 'GET':
                return self.list_instances(q)
            m = re.fullmatch(r'/appinstances/([^/]+)', r)
            if m and method == 'DELETE':
                return self.delete_instance(m[1])
            if r == '/edge-cloud-zones' and method == 'GET':
                zs = [self.zone_json(z) for z in self.zones]
                if q.get('status'):
                    zs = [z for z in zs if z['edgeCloudZoneStatus'] == q['status']]
                return 200, zs, {'x-secon-discovery': 'static'}
        if p.startswith(TI):
            r = p[len(TI):]
            if r == '/traffic-influence-devices' and method == 'POST':
                return self.create_ti(body)
            if r == '/traffic-influences' and method == 'GET':
                return 200, [self.ti_json(t) for t in self.tis.values()
                             if not q.get('appId') or t['appId'] == q['appId']], {}
            if r == '/traffic-influences' and method == 'POST':
                raise ApiError(422, 'NOT_SUPPORTED', 'only per-device traffic influence is reproduced')
            m = re.fullmatch(r'/traffic-influences/([^/]+)', r)
            if m and method == 'GET':
                if m[1] not in self.tis:
                    raise ApiError(404, 'NOT_FOUND', 'trafficInfluenceID not found')
                return 200, self.ti_json(self.tis[m[1]]), {}
            if m and method == 'DELETE':
                return self.delete_ti(m[1])
        if p.startswith(NSLCM):
            r = p[len(NSLCM):]
            if r == '/api_versions' and method == 'GET':
                return 200, {'uriPrefix': NSLCM, 'apiVersions': [{'version': '2.3.0'}]}, {}
            if r == '/ns_instances' and method == 'GET':
                return 200, [self.ns_json(z) for z in self.zones], {}
            m = re.fullmatch(r'/ns_instances/([^/]+)', r)
            if m and method == 'GET':
                z = next((zid for zid, v in self.zones.items() if v['nsId'] == m[1]), None)
                if not z:
                    raise ApiError(404, 'NOT_FOUND', 'nsInstanceId not found')
                return 200, self.ns_json(z), {}
            if r == '/ns_lcm_op_occs' and method == 'GET':
                return 200, list(self.ops.values()), {}
            m = re.fullmatch(r'/ns_lcm_op_occs/([^/]+)', r)
            if m and method == 'GET':
                if m[1] not in self.ops:
                    raise ApiError(404, 'NOT_FOUND', 'nsLcmOpOccId not found')
                return 200, self.ops[m[1]], {}
        if p.startswith(NSPM):
            r = p[len(NSPM):]
            if r == '/api_versions' and method == 'GET':
                return 200, {'uriPrefix': NSPM, 'apiVersions': [{'version': '2.3.0'}]}, {}
            if r == '/pm_jobs' and method == 'POST':
                return self.create_pm_job(body)
            if r == '/pm_jobs' and method == 'GET':
                return 200, [self.pm_json(j) for j in self.pm_jobs.values()], {}
            m = re.fullmatch(r'/pm_jobs/([^/]+)', r)
            if m and method == 'GET' and m[1] in self.pm_jobs:
                return 200, self.pm_json(self.pm_jobs[m[1]]), {}
            if m and method == 'DELETE' and m[1] in self.pm_jobs:
                del self.pm_jobs[m[1]]
                return 204, None, {}
            m = re.fullmatch(r'/pm_jobs/([^/]+)/reports/([^/]+)', r)
            if m and method == 'GET':
                j = self.pm_jobs.get(m[1])
                if not j or m[2] not in j['_data']:
                    raise ApiError(404, 'NOT_FOUND', 'report not found')
                return 200, j['_data'][m[2]], {}
        if p.startswith(SECON):
            r = p[len(SECON):]
            if r == '/declaration':
                return 200, self.declaration(), {}
            m = re.fullmatch(r'/confirmations/([^/]+)', r)
            if m:
                if m[1] not in self.cfg['cams']:
                    raise ApiError(404, 'NOT_FOUND', 'camera not found')
                return self.confirmation(m[1])
            if r == '/phases':
                return self.phases()
        raise ApiError(404, 'NOT_FOUND', 'resource not found')


def serve(f, bind, port):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def handle_any(self, method):
            from urllib.parse import parse_qsl, urlsplit
            u = urlsplit(self.path)
            q = dict(parse_qsl(u.query))
            corr = self.headers.get('x-correlator')
            body = None
            n = int(self.headers.get('content-length') or 0)
            try:
                if n:
                    body = json.loads(self.rfile.read(n))
                    if not isinstance(body, dict):
                        raise ApiError(400, 'INVALID_ARGUMENT', 'body must be an object')
                elif method == 'POST':
                    raise ApiError(400, 'INVALID_ARGUMENT', 'body required')
                code, obj, hdr = f.route(method, u.path, q, body)
            except ApiError as e:
                code, obj, hdr = e.status, {'status': e.status, 'code': e.code, 'message': e.msg}, {}
            except ValueError as e:
                code, obj, hdr = 400, {'status': 400, 'code': 'INVALID_ARGUMENT', 'message': str(e)}, {}
            except Exception as e:  # noqa: BLE001
                code, obj, hdr = 500, {'status': 500, 'code': 'INTERNAL', 'message': str(e)}, {}
            f.log(fase='http', metodo=method, caminho=u.path, http=code)
            b = b'' if obj is None else json.dumps(obj).encode()
            self.send_response(code)
            if corr:
                self.send_header('x-correlator', corr)
            for k, v in hdr.items():
                self.send_header(k, v)
            if b:
                self.send_header('content-type', 'application/json')
            self.send_header('content-length', str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            self.handle_any('GET')

        def do_POST(self):
            self.handle_any('POST')

        def do_DELETE(self):
            self.handle_any('DELETE')

    ThreadingHTTPServer((bind, port), H).serve_forever()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--config', required=True)
    ap.add_argument('--out', required=True, help='new folder for this facade session (events, state)')
    ap.add_argument('--bind', default='127.0.0.1')
    ap.add_argument('--port', type=int, default=7100)
    a = ap.parse_args()
    cfg = json.load(open(a.config))
    cfg['_path'] = str(Path(a.config).resolve())
    f = Facades(cfg, a.out)
    f.log(fase='fachadas_inicio', declaracao=f.declaration())
    serve(f, a.bind, a.port)


if __name__ == '__main__':
    main()
