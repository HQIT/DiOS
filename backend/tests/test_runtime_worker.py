import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import time
import unittest
from uuid import uuid4
from sqlalchemy import select
from app.runtime.adapter import LaunchSpec, Observation, LogSnapshot, Mount
from app.runtime.artifacts import LocalArtifacts
from app.runtime.bridge import JsonlBridge
from app.runtime.database import Database, RuntimeErrorCode
from app.runtime.docker_adapter import DockerRuntimeAdapter
from app.runtime.lifecycle import Lifecycle
from app.runtime.schema import artifacts, attempts
from app.runtime.store import RuntimeStore
from app.runtime.worker import Worker, read_profile

ROOT = Path(__file__).resolve().parents[2]
OBSERVED_CONCURRENCY = []


def protocol(*, complete=True, evidence=True):
    lines = [{'type':'session','session_id':'fixture-session'}, {'type':'output','text':'中文🙂'}]
    if complete:
        lines.append({'type':'result','session_id':'fixture-session','result':{
            'summary':'合成结果','evidence':['fixture:source'] if evidence else []}})
    return b''.join((json.dumps(line,ensure_ascii=False)+'\n').encode() for line in lines)


class FakeAdapter:
    name = 'test-lifecycle'
    def __init__(self, data=None, exit_code=0, failure=False):
        self.data=protocol() if data is None else data
        self.exit_code, self.failure=exit_code, failure
        self.running, self.started, self.removed, self.stopped = False,0,False,False
    def observation(self, handle):
        return Observation(handle,'running' if self.running else 'exited',self.running,
            123 if self.running else None,'instance-1',None if self.running else self.exit_code,'not_configured','fixture-host')
    async def start(self,handle,spec):
        self.started+=1;self.running=True
        return self.observation(handle)
    async def observe(self,handle):
        if self.failure: raise TimeoutError('observer unavailable')
        self.running=False
        return self.observation(handle)
    async def logs(self,handle,max_bytes): return LogSnapshot(self.data,b'raw error detail')
    async def stop(self,handle,grace_seconds=5):
        self.running=False;self.stopped=True;return self.observation(handle)
    async def remove(self,handle): self.removed=True


class BridgeTests(unittest.TestCase):
    def test_utf8_cumulative_bytes_never_decode_partial_characters(self):
        data=protocol();b=JsonlBridge()
        for n in range(1,len(data)+1):b.feed(data[:n])
        b.feed(data,final=True)
        self.assertEqual(b.output_count,1);self.assertEqual(b.result['summary'],'合成结果')
    def test_session_switch_truncation_and_missing_evidence_rejected(self):
        for data,code in [(protocol(complete=False),'RESULT_INCOMPLETE'),
            (protocol(evidence=False),'EVIDENCE_INSUFFICIENT'),
            (protocol().replace(b'"type": "result", "session_id": "fixture-session"',b'"type": "result", "session_id": "other"'),'SESSION_CHANGED')]:
            with self.assertRaisesRegex(RuntimeErrorCode,code):JsonlBridge().feed(data,final=True)
    def test_rotated_output_rejected_instead_of_replaying_events(self):
        b=JsonlBridge();b.feed(protocol())
        with self.assertRaisesRegex(RuntimeErrorCode,'OUTPUT_CURSOR_LOST'):b.feed(b'{}\n')


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
        self.url=getattr(self,'database_url',None) or 'sqlite+aiosqlite:///'+str(self.root/'runtime.sqlite')
        self.db=Database(self.url);await self.db.migrate()
        self.scope='worker-test-'+str(uuid4());self.store=RuntimeStore(self.db,self.scope)
        self.provider=LocalArtifacts(self.root/'artifacts')
        self.spec=LaunchSpec('test-image',('test-command',))
    async def asyncTearDown(self):await self.db.close();self.temp.cleanup()
    async def submit(self,key='one',**payload):
        return await self.store.submit(key,{'runtime_profile':'test-profile',
            'profile_digest':self.spec.fingerprint(),'payload':payload})
    def worker(self,adapter):return Worker(self.store,adapter,'test-profile',self.spec,self.provider,poll_interval=.05)
    async def test_success_links_real_observations_raw_and_validated_artifacts(self):
        r=await self.submit();adapter=FakeAdapter();result=await self.worker(adapter).once()
        self.assertEqual(result['state'],'succeeded');self.assertTrue(adapter.removed)
        a=result['attempts'][0]
        self.assertEqual(a['session_id'],'fixture-session');self.assertEqual(a['process_id'],123)
        self.assertEqual(a['remote']['runtime']['alive'],False)
        async with self.db.read(self.scope) as c:
            rows=(await c.execute(select(artifacts).where(artifacts.c.run_id==r['id']))).mappings().all()
        self.assertEqual(len(rows),3)
        self.assertTrue(all(self.provider.verify(x['storage_key']) for x in rows))

    async def test_another_relay_can_ack_launch_without_false_worker_exit(self):
        from unittest.mock import patch
        from app.runtime import reporting
        from app.runtime.spool import accept_report
        await self.submit();adapter=FakeAdapter();worker=self.worker(adapter)
        reserved=asyncio.Event();release=asyncio.Event();other=[]
        original=reporting.relay_reports
        async def relay(store,spool):
            if not reserved.is_set():
                delivery=await asyncio.to_thread(spool.claim)
                self.assertIsNotNone(delivery)
                async def send():
                    await release.wait()
                    receipt=await accept_report(store,delivery)
                    await asyncio.to_thread(spool.acknowledge,delivery,receipt)
                other.append(asyncio.create_task(send()));reserved.set()
                return {'acknowledged':0,'deferred':0,'blocked':0}
            return await original(store,spool)
        with patch.object(reporting,'relay_reports',side_effect=relay):
            task=asyncio.create_task(worker.once())
            try:
                await asyncio.wait_for(reserved.wait(),3);await asyncio.sleep(.1)
                self.assertEqual(adapter.started,0)
                self.assertFalse(task.done())
                release.set()
                result=await asyncio.wait_for(task,5)
                self.assertEqual(result['state'],'succeeded');self.assertEqual(adapter.started,1)
            finally:
                release.set();await asyncio.gather(*other,return_exceptions=True)
                if not task.done():task.cancel()
                await asyncio.gather(task,return_exceptions=True)

    async def test_unconfirmed_report_deadline_keeps_original_receipt(self):
        from app.runtime.reporting import confirm_report
        await self.submit();worker=self.worker(FakeAdapter())
        await self.store.register_worker(worker.worker_id,worker.instance,'host',os.getpid())
        a=await self.store.claim(worker.worker_id,worker.instance)
        binding=(a['run_id'],a['id'],worker.worker_id,worker.instance,a['epoch'])
        receipt=worker.spool.enqueue(self.scope,*binding,1,'preparing')
        delivery=worker.spool.claim()
        with self.assertRaisesRegex(RuntimeErrorCode,'REPORT_DELIVERY_PENDING'):
            await confirm_report(self.store,worker.spool,receipt,timeout=.1)
        self.assertTrue(worker.spool.contains(receipt))
        self.assertEqual(delivery.event_id,receipt.event_id)
    async def test_incomplete_and_insufficient_never_succeed_and_keep_raw_output(self):
        for n,data in enumerate([protocol(complete=False),protocol(evidence=False)]):
            await self.submit(str(n));a=FakeAdapter(data);r=await self.worker(a).once()
            self.assertEqual(r['state'],'failed');self.assertTrue(a.removed)
            self.assertIn(r['attempts'][0]['error']['code'],{'RESULT_INCOMPLETE','EVIDENCE_INSUFFICIENT'})
    async def test_exit_failure_not_overridden_by_valid_result(self):
        await self.submit();r=await self.worker(FakeAdapter(exit_code=7)).once()
        self.assertEqual(r['state'],'failed');self.assertEqual(r['attempts'][0]['error']['code'],'PROCESS_EXITED')
    async def test_observer_timeout_keeps_ownership_until_query_recovers(self):
        r=await self.submit();a=FakeAdapter(failure=True)
        worker=self.worker(a);task=asyncio.create_task(worker.once())
        try:
            async with asyncio.timeout(3):
                while not a.running:await asyncio.sleep(.01)
            await asyncio.sleep(.3)
            self.assertFalse(task.done());self.assertFalse(a.stopped)
            self.assertEqual((await self.worker(FakeAdapter()).once())['state'],'idle')
            saved=await self.store.get(r['id'])
            self.assertEqual(len(saved['attempts']),1)
            a.failure=False
            result=await asyncio.wait_for(task,3)
            self.assertEqual(result['state'],'succeeded')
            self.assertEqual(result['attempts'][0]['id'],saved['attempts'][0]['id'])
            self.assertEqual(a.started,1)
        finally:
            if not task.done():task.cancel()
            await asyncio.gather(task,return_exceptions=True)
    async def test_profile_mismatch_cannot_launch_and_other_profiles_not_claimed(self):
        await self.store.submit('other',{'runtime_profile':'other'})
        r=await self.store.submit('mismatch',{'runtime_profile':'test-profile','profile_digest':'changed'})
        a=FakeAdapter();result=await self.worker(a).once()
        self.assertEqual(result['state'],'idle');self.assertEqual(a.started,0)
        pending=await self.store.get(r['id'])
        self.assertEqual(pending['state'],'queued');self.assertEqual(pending['attempts'],[])
        self.assertEqual((await self.worker(a).once())['state'],'idle')
    async def test_scope_drain_blocks_new_launch(self):
        await self.submit();await Lifecycle(self.db,self.scope).begin_drain()
        a=FakeAdapter();self.assertEqual((await self.worker(a).once())['state'],'idle');self.assertEqual(a.started,0)
    async def test_failed_requires_confirmed_exit_and_stale_owner_cannot_observe(self):
        await self.submit();w=self.worker(FakeAdapter())
        await self.store.register_worker(w.worker_id,w.instance,'host',os.getpid())
        a=await self.store.claim(w.worker_id,w.instance);binding=(a['run_id'],a['id'],w.worker_id,w.instance,a['epoch'])
        with self.assertRaisesRegex(RuntimeErrorCode,'PROCESS_EXIT_NOT_CONFIRMED'):await self.store.finish_failed(binding,'TEST')
        async with self.db.transaction(self.scope) as c:
            await c.execute(attempts.update().where(attempts.c.id==a['id']).values(lease_until=0))
        await self.store.expire()
        with self.assertRaisesRegex(RuntimeErrorCode,'STALE_OWNER'):
            await self.store.observe_process(binding,FakeAdapter().observation(a['id']),adapter='test',boot_id='boot')


@unittest.skipUnless(os.environ.get('DIOS_TEST_DOCKER')=='1','explicit isolated Docker regression not enabled')
class DockerWorkerTests(WorkerTests):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        _, self.spec=read_profile(ROOT/'examples/runtime/fixture-profile.json')
        self.adapter=DockerRuntimeAdapter(self.scope)
        self.handles=[];self.children=[]
    async def asyncTearDown(self):
        for p in self.children:
            if p.returncode is None:p.kill()
            await p.communicate()
        # Only objects labelled with this disposable test scope are cleaned up.
        containers=await asyncio.to_thread(self.adapter.client.containers.list,all=True,
            filters={'label':'dios.runtime.scope='+self.adapter.scope})
        for c in containers:await asyncio.to_thread(c.remove,force=True)
        self.adapter.client.close()
        await super().asyncTearDown()
    async def child(self,once=True):
        profile=self.root/'profile.json'
        value=json.loads((ROOT/'examples/runtime/fixture-profile.json').read_text());value['id']='test-profile'
        if hasattr(self,'barrier'):
            value['launch']['mounts']=[{'source':str(self.barrier),'target':'/run/fixture','read_only':True}]
        profile.write_text(json.dumps(value))
        args=[sys.executable,'-m','app.runtime.cli','--database-url',self.url,'--scope',self.scope,
            'worker','--profile',str(profile),'--artifacts',str(self.provider.root),'--poll-interval','.1']
        if once:args.append('--once')
        p=await asyncio.create_subprocess_exec(*args,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
        self.children.append(p);return p
    async def test_docker_host_proxy_is_not_injected_into_authorized_environment(self):
        from docker.utils.proxy import ProxyConfig
        prior=self.adapter.client.api._proxy_configs
        self.adapter.client.api._proxy_configs=ProxyConfig.from_dict({
            'httpProxy':'http://unapproved.invalid:3128',
            'httpsProxy':'http://unapproved.invalid:3128',
            'noProxy':'unapproved.invalid'})
        try:
            handle='proxy-'+uuid4().hex
            spec=replace(self.spec,command=('python','-c','import time; time.sleep(30)'),
                environment={'HTTPS_PROXY':'http://approved.invalid:3128'})
            await self.adapter.start(handle,spec)
            container=self.adapter.client.containers.get(self.adapter._name(handle))
            actual=dict(item.split('=',1) for item in container.attrs['Config']['Env'])
            self.assertEqual(actual['HTTPS_PROXY'],'http://approved.invalid:3128')
            self.assertFalse(any('unapproved.invalid' in value for value in actual.values()))
            self.assertNotIn('https_proxy',actual)
        finally:
            self.adapter.client.api._proxy_configs=prior
    async def wait_state(self,predicate,timeout=20):
        deadline=time.monotonic()+timeout
        while time.monotonic()<deadline:
            status=await self.store.runtime_status()
            if predicate(status):return status
            await asyncio.sleep(.1)
        self.fail('runtime observation deadline exceeded')
    async def test_docker_three_independent_workers_sessions_and_natural_drain(self):
        self.barrier=self.root/'barrier';self.barrier.mkdir(mode=0o755)
        self.spec=replace(self.spec,mounts=(Mount(str(self.barrier),'/run/fixture',True),))
        runs=[await self.submit(str(n),delay=.1,barrier=True) for n in range(3)]
        children=[await self.child() for _ in range(3)]
        status=await self.wait_state(lambda s:s['actual_concurrency']==3)
        self.assertEqual(len({w['pid'] for w in status['workers']}),3)
        self.assertEqual(len({a['process_id'] for a in status['attempts']}),3)
        self.assertEqual(len({a['session_id'] for a in status['attempts']}),3)
        self.assertEqual(status['registered_slots'],3)
        OBSERVED_CONCURRENCY.append({
            'configured_slots':status['registered_slots'],'actual_concurrency':status['actual_concurrency'],
            'workers':[{k:w[k] for k in ('id','pid','instance')} for w in status['workers']],
            'attempts':[{k:a[k] for k in ('run_id','attempt_id','worker_id','session_id','process_id','process_instance','freshness')}
                        for a in status['attempts']]})
        await self.submit('queued-after-active',delay=.1)
        await Lifecycle(self.db,self.scope).begin_drain()
        extra=await self.child();stdout,stderr=await asyncio.wait_for(extra.communicate(),20)
        self.assertEqual(extra.returncode,0,stderr);self.assertEqual(json.loads(stdout)['state'],'idle')
        (self.barrier/'release').touch()
        for p in children:
            _,err=await asyncio.wait_for(p.communicate(),20);self.assertEqual(p.returncode,0,err)
        for r in runs:self.assertEqual((await self.store.get(r['id']))['state'],'succeeded')
        final=await Lifecycle(self.db,self.scope).wait_drained(3)
        self.assertTrue(final['ready_for_cutover']);self.assertEqual(final['queued_runs'],1)
        self.assertEqual((await self.store.runtime_status())['actual_concurrency'],0)
    async def test_docker_cancel_confirms_exit_and_retains_logs(self):
        r=await self.submit(delay=30);p=await self.child()
        await self.wait_state(lambda s:s['actual_concurrency']==1)
        # Worker phase events may commit between the client's read and cancel.
        for _ in range(10):
            current=await self.store.get(r['id'])
            try:
                await self.store.cancel(r['id'],current['version'])
                break
            except RuntimeErrorCode as exc:
                if exc.code!='VERSION_CONFLICT':raise
        else:self.fail('cancel revision did not converge')
        _,err=await asyncio.wait_for(p.communicate(),20);self.assertEqual(p.returncode,0,err)
        final=await self.store.get(r['id']);self.assertEqual(final['state'],'cancelled')
        self.assertEqual(final['attempts'][0]['remote']['runtime']['alive'],False)
        self.assertEqual((await self.adapter.observe(final['attempt_id'])).state,'absent')
    async def test_one_worker_two_agents_renew_independently_and_drain(self):
        from app.runtime.execution_revisions import compile_profile, load_profile
        from app.runtime.revisions import Revisions
        from package_admission_fixtures import admit_fixture
        from test_adapter_admission import frozen, harness, manifest
        from work_auth_fixtures import policy_fixture
        item = manifest(harness(max_input_bytes=64))
        await admit_fixture(self.db, self.scope, self.root, item)
        barrier = self.root/'barrier'
        barrier.mkdir(mode=0o755)
        raw = frozen(item)
        raw.pop('tool_channel')
        raw['launch'] = json.loads((ROOT/'examples/runtime/fixture-profile.json').read_text())['launch']
        raw['launch']['image'] = self.adapter.client.images.get(self.spec.image).id
        raw['launch']['mounts'] = [{'source':str(barrier),'target':'/run/fixture'}]
        raw['input_mount_targets'] = ['/run/fixture']
        refs = {}
        for agent in ('a','b','other'):
            raw['agent_adapter']['agent_ref'] = agent
            saved = await Revisions(self.db,self.scope).create(agent,compile_profile(raw),actor='operator')
            refs[agent] = saved['revision']['id']
        _, name, spec, _, _ = await load_profile(self.db,self.scope,refs['a'])
        _, grant = policy_fixture(self.root,name,spec)
        async def queue(key,agent,**payload):
            value = dict(runtime_profile=name,profile_digest=spec.fingerprint(),payload=payload)
            return (await self.store.submit(key,value,authorization=grant,revision_ref=refs[agent]))['id']
        other = await queue('unlisted','other')
        a = await queue('first','a',barrier=True)
        b = await queue('second','b',delay=8)
        p = await asyncio.create_subprocess_exec(sys.executable,'-m','app.runtime.cli',
            '--database-url',self.url,'--scope',self.scope,'worker','--slots','2',
            '--revision-ref',refs['a'],'--revision-ref',refs['b'],'--artifacts',str(self.provider.root),
            '--policy-file',str(self.root/'work-policy.json'),'--poll-interval','.1',
            stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
        self.children.append(p)
        status = await self.wait_state(lambda s:s['actual_concurrency']==2 or p.returncode is not None)
        if p.returncode is not None: self.fail(await p.communicate())
        self.assertEqual(status['registered_slots'],2)
        self.assertEqual([w['pid'] for w in status['workers']],[p.pid])
        self.assertEqual({x['run_id'] for x in status['attempts']},{a,b})
        queued = await queue('next','a')
        async with asyncio.timeout(20):
            while (current := await self.store.get(b))['state'] in {'executing','validating'}:
                await asyncio.sleep(.1)
        self.assertEqual(current['state'],'succeeded')
        attempt = current['attempts'][0]
        self.assertGreater(attempt['lease_until'],attempt['started_at']+64)
        self.assertEqual((await self.store.get(a))['state'],'executing')
        next_b = await queue('next-b','b',delay=.1)
        async with asyncio.timeout(10):
            while (await self.store.get(next_b))['state'] != 'succeeded':
                await asyncio.sleep(.1)
        self.assertEqual((await self.store.get(queued))['attempts'],[])
        p.send_signal(signal.SIGTERM)
        (barrier/'release').touch()
        out,err = await asyncio.wait_for(p.communicate(),20)
        self.assertEqual(p.returncode,0,(out,err))
        self.assertEqual((await self.store.get(a))['state'],'succeeded')
        for run in (queued,other):
            self.assertEqual((await self.store.get(run))['attempts'],[])
    async def test_docker_crash_incomplete_and_evidence_failure(self):
        for mode,code in [('crash','PROCESS_EXITED'),('incomplete','RESULT_INCOMPLETE'),('insufficient','EVIDENCE_INSUFFICIENT')]:
            await self.submit(mode,mode=mode)
            result=await self.worker(self.adapter).once()
            self.assertEqual(result['state'],'failed')
            self.assertEqual(result['attempts'][0]['error']['code'],code)
    async def test_docker_worker_loss_retains_live_container_and_never_double_dispatches(self):
        r=await self.submit(delay=30);p=await self.child()
        status=await self.wait_state(lambda s:s['actual_concurrency']==1)
        handle=status['attempts'][0]['attempt_id']
        p.kill();await p.communicate()
        self.assertTrue((await self.adapter.observe(handle)).alive)
        other=await self.child();out,err=await asyncio.wait_for(other.communicate(),20)
        self.assertEqual(other.returncode,0,err);self.assertEqual(json.loads(out)['state'],'idle')
        async with self.db.transaction(self.scope) as c:
            await c.execute(attempts.update().where(attempts.c.id==handle).values(lease_until=0))
        await self.store.expire()
        saved=await self.store.get(r['id'])
        self.assertEqual(saved['state'],'reconciliation_required');self.assertEqual(len(saved['attempts']),1)
        self.assertIsNone((await self.store.runtime_status())['actual_concurrency'])
    async def test_docker_sigterm_drains_worker_and_keeps_next_run_queued(self):
        r=await self.submit('active',delay=2);await self.submit('pending')
        p=await self.child(once=False);await self.wait_state(lambda s:s['actual_concurrency']==1)
        p.send_signal(signal.SIGTERM)
        _,err=await asyncio.wait_for(p.communicate(),20);self.assertEqual(p.returncode,0,err)
        self.assertEqual((await self.store.get(r['id']))['state'],'succeeded')
        self.assertEqual((await Lifecycle(self.db,self.scope).status())['queued_runs'],1)
    async def test_managed_controls_fence_stale_owners_and_replaced_processes(self):
        from app.runtime.adapter import bind_attempt
        handle = 'rt-' + uuid4().hex
        attempt = dict(id='a1', run_id='run', worker_id='worker', worker_instance='owner', epoch=1,
                       remote={'runtime_instance_id': handle}, process_instance=None)
        spec = replace(self.spec, command=('python', '-c', 'import time; time.sleep(60)'))
        active = bind_attempt(self.adapter, attempt)
        original = await active.start(handle, spec)
        attempt['process_instance'] = original.process_instance
        stale = bind_attempt(self.adapter, dict(attempt, epoch=0))
        other = bind_attempt(self.adapter, dict(attempt, id='a2', worker_instance='next'))
        with self.assertRaisesRegex(RuntimeErrorCode, 'PROCESS_CHANGED'):
            await bind_attempt(self.adapter, dict(attempt, process_instance=None)).stop(handle, 0)
        for caller in (stale, other, self.adapter):
            with self.assertRaisesRegex(RuntimeErrorCode, 'STALE_OWNER'):
                await caller.stop(handle, 0)
        self.assertTrue((await active.observe(handle)).alive)
        await active.stop(handle, 0)
        with self.assertRaisesRegex(RuntimeErrorCode, 'STALE_OWNER'):
            await stale.remove(handle)
        await bind_attempt(self.adapter, attempt).remove(handle)

        # Same name and owner, different native process.
        replacement = bind_attempt(self.adapter, dict(attempt, process_instance=None))
        second = await replacement.start(handle, spec)
        self.assertNotEqual(original.process_instance, second.process_instance)
        with self.assertRaisesRegex(RuntimeErrorCode, 'PROCESS_CHANGED'):
            await active.stop(handle, 0)
        self.assertTrue((await replacement.observe(handle)).alive)
        await replacement.stop(handle, 0)
        with self.assertRaisesRegex(RuntimeErrorCode, 'PROCESS_CHANGED'):
            await active.remove(handle)
        await replacement.remove(handle)
        self.assertEqual((await self.adapter.observe(handle)).state, 'absent')

    async def test_docker_service_identity_resources_logs_stop_cleanup_and_scope(self):
        handle=str(uuid4());spec=replace(self.spec,kind='service',command=('python','-u','-c',
            "import time;print('service ready',flush=True);time.sleep(30)"))
        first=await self.adapter.start(handle,spec);second=await self.adapter.start(handle,spec)
        self.assertEqual(first.process_instance,second.process_instance);self.assertTrue(first.alive)
        c=await asyncio.to_thread(self.adapter.client.containers.get,'dios-worker-'+handle)
        self.assertEqual(c.attrs['HostConfig']['Memory'],spec.memory_bytes)
        self.assertEqual(c.attrs['HostConfig']['PidsLimit'],spec.pids_limit)
        self.assertTrue(c.attrs['HostConfig']['ReadonlyRootfs'])
        with self.assertRaisesRegex(RuntimeErrorCode,'RUNTIME_SPEC_CONFLICT'):
            await self.adapter.start(handle,replace(spec,cpu_count=2))
        with self.assertRaisesRegex(RuntimeErrorCode,'RUNTIME_SCOPE_MISMATCH'):
            await DockerRuntimeAdapter('other',self.adapter.client).observe(handle)
        with self.assertRaisesRegex(RuntimeErrorCode,'RUNTIME_STILL_RUNNING'):await self.adapter.remove(handle)
        for _ in range(30):
            logs=await self.adapter.logs(handle,1024)
            if logs.stdout:break
            await asyncio.sleep(.1)
        self.assertIn(b'service ready',logs.stdout)
        self.assertFalse((await self.adapter.stop(handle,0)).alive)
        self.assertFalse((await self.adapter.start(handle,spec)).alive)
        await self.adapter.remove(handle);self.assertEqual((await self.adapter.observe(handle)).state,'absent')


if __name__=='__main__':unittest.main()
