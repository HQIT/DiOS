"""Independent trusted Worker. One registered profile, bounded per-attempt supervision."""
import asyncio
from contextlib import suppress
import errno
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import signal
import socket
import time
from uuid import uuid4
from .adapter import LaunchSpec, Mount, RuntimeAdapter, bind_attempt
from .artifacts import LocalArtifacts
from .bridge import JsonlBridge
from .database import RuntimeErrorCode
from .store import RuntimeStore, encoded, identifier, runtime_handle
from .authorization import authorize_work
from .reporting import report_spool, enqueue_report, relay_reports, confirm_report
from .reconciliation import ExitReceipts, reconcile_run
from sqlalchemy import select
from sqlalchemy.exc import OperationalError, InterfaceError
from .schema import runs


def _service_profile(raw, publishing):
    package = "package_source" if publishing else "package_lock"
    fields = {package} if publishing else {package, "packaged_mounts"}
    launch = raw.get("launch", {})
    command = launch.get("command") if isinstance(launch, dict) else None
    if (not isinstance(launch, dict) or not isinstance(launch.get("image"), str)
            or not isinstance(launch.get("network"), str)
            or (command is not None and (not isinstance(command, list) or not command))
            or not raw.get(package) or not raw.get("agent_adapter")
            or launch.get("kind") != "service" or not launch.get("network")
            or launch["network"] in {"none", "host", "bridge", "default"} or raw.get("secrets")
            or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", launch["network"])
            or raw.get("governance") != {"mode": "e2ag"}
            or set(launch) - {"kind", "image", "command", "network"}
            or set(raw) - fields - {"id", "bridge", "launch", "agent_adapter", "governance", "secrets"}):
        raise RuntimeErrorCode("SERVICE_PROFILE_INVALID")
    spec = LaunchSpec(launch["image"], tuple(command) if command else None,
                      kind="service", network=launch["network"])
    spec.validate()
    if spec.command and any("\x00" in arg for arg in spec.command):
        raise RuntimeErrorCode("SERVICE_PROFILE_INVALID")
    return raw["id"], spec


def read_profile(path, *, value=None, allow_unfrozen_packages=False, package_revision=False):
    value = json.loads(Path(path).read_text(encoding='utf-8')) if value is None else value
    if not allow_unfrozen_packages and ('package_source' in value or 'package_lock' in value):
        from .package_payloads import validate_binding
        validate_binding(value)
        if 'package_lock' in value and not package_revision:
            raise RuntimeErrorCode('PACKAGE_REVISION_REQUIRED')
    if 'application_contract' in value and not (package_revision or allow_unfrozen_packages):
        raise RuntimeErrorCode('APPLICATION_REVISION_REQUIRED')
    if 'agent_adapter' in value and not (package_revision or allow_unfrozen_packages):
        raise RuntimeErrorCode('ADAPTER_REVISION_REQUIRED')
    if 'model_channel' in value:
        from .model_channel import validate_model_channel
        validate_model_channel(value)
    identifier(value['id'])
    if value.get('bridge') == 'service-http-v1' and (package_revision or allow_unfrozen_packages):
        return _service_profile(value, allow_unfrozen_packages)
    if value.get('bridge') == 'a2a-0.3-jsonrpc':
        if value.get('isolation') is not None:raise RuntimeErrorCode('EXECUTION_ISOLATION_UNSUPPORTED')
        from .a2a_profile import read
        return read(value)
    if value.get('bridge') != 'jsonl-v1': raise RuntimeErrorCode('BRIDGE_UNSUPPORTED')
    config = dict(value['launch'])
    from .worker_tool_channel import profile_policy, POLICY_ENV, SOCKET_ENV
    environment=dict(config.get('environment',{}))
    if 'DIOS_MODEL_SOCKET' in environment or 'DIOS_MODEL_POLICY_DIGEST' in environment:
        raise RuntimeErrorCode('MODEL_CHANNEL_ENV_RESERVED')
    if 'model_channel' in value:
        from .store import digest
        environment['DIOS_MODEL_POLICY_DIGEST']=digest(value['model_channel'])
    from .execution_isolation import POLICY_ENV as ISOLATION_ENV, policy as isolation_policy, validate as validate_isolation
    if ISOLATION_ENV in environment:raise RuntimeErrorCode('EXECUTION_ISOLATION_ENV_RESERVED')
    if value.get('isolation') is not None:
        if value.get('governance',{}).get('mode')!='e2ag':raise RuntimeErrorCode('WORK_AUTHORIZATION_REQUIRED')
        environment[ISOLATION_ENV]=encoded(isolation_policy(value['isolation'])).decode('utf-8')
    if POLICY_ENV in environment or SOCKET_ENV in environment:raise RuntimeErrorCode('TOOL_CHANNEL_ENV_RESERVED')
    if value.get('tool_channel') is not None:
        if value.get('governance',{}).get('mode')!='e2ag':raise RuntimeErrorCode('WORK_AUTHORIZATION_REQUIRED')
        environment[POLICY_ENV]=encoded(profile_policy(value['tool_channel'])).decode('utf-8')
    from .faults import POLICY_ENV as RECOVERY_ENV,policy as recovery_policy
    if RECOVERY_ENV in environment:raise RuntimeErrorCode('RECOVERY_ENV_RESERVED')
    if value.get('recovery') is not None:
        if value.get('governance',{}).get('mode')!='e2ag':raise RuntimeErrorCode('WORK_AUTHORIZATION_REQUIRED')
        environment[RECOVERY_ENV]=encoded(recovery_policy(value['recovery'])).decode('utf-8')
    config['environment']=environment
    if 'model_channel' not in value or config.get('command') is not None:
        config['command'] = tuple(config['command'])
    config['mounts'] = tuple(Mount(**m) for m in config.get('mounts', []))
    spec = LaunchSpec(**config)
    spec.validate()
    validate_isolation(spec)
    if spec.kind != 'task': raise RuntimeErrorCode('WORKER_REQUIRES_TASK_PROFILE')
    return value['id'], spec


def boot_identity():
    path = Path('/proc/sys/kernel/random/boot_id')
    return path.read_text().strip() if path.exists() else 'unknown'


class Worker:
    def __init__(self, store: RuntimeStore, adapter: RuntimeAdapter, profile_id, spec: LaunchSpec,
                 artifacts: LocalArtifacts, *, poll_interval=.25, timeout=300, output_limit=1024*1024, authorization_verifier=None, secret_resolver=None, secret_requests=(), tool_gate=None, remote_tools=None, revision_ref=None):
        from .storage_lease import bind_storage
        bind_storage(artifacts,getattr(store,'db',None))
        if not 0 < poll_interval <= 5 or not 0 < timeout <= 86400 or not 1 <= output_limit <= 4*1024*1024:
            raise RuntimeErrorCode('INVALID_WORKER_LIMIT')
        spec.validate()
        if spec.kind != 'task': raise RuntimeErrorCode('WORKER_REQUIRES_TASK_PROFILE')
        self.store, self.adapter, self.profile_id, self.spec = store, adapter, profile_id, spec
        self.revision_ref=revision_ref
        self._revisions = (revision_ref,)
        self._slots = 1
        self.artifacts = artifacts
        from .faults import from_spec
        self.recovery_policy=from_spec(spec)
        self.tool_gate=tool_gate;self.remote_tools=remote_tools
        if tool_gate is not None and remote_tools is not None:raise RuntimeErrorCode('TOOL_PROVIDER_CONFLICT')
        if remote_tools and 'DIOS_TOOL_CHANNEL_POLICY' not in spec.environment:raise RuntimeErrorCode('TOOL_CHANNEL_PROFILE_INVALID')
        self.spool = report_spool(artifacts, store.scope)
        self.receipts = ExitReceipts(artifacts, store.scope)
        self.authorization_verifier = authorization_verifier
        self.secret_resolver, self.secret_requests = secret_resolver, list(secret_requests)
        self.poll_interval, self.timeout, self.output_limit = poll_interval, timeout, output_limit
        self.worker_id, self.instance = (getattr(store,'worker_id',None) or (remote_tools.worker_id if remote_tools else str(uuid4()))), str(uuid4())
        self.boot_id = boot_identity()
        self.stopping = False
        self._recovery_cursor = None

    async def _configure_slots(self, slots, additional_revisions):
        from .execution_revisions import load_profile
        revisions = (self.revision_ref, *additional_revisions)
        if type(slots) is not int or not 1 <= slots <= len(revisions) <= 128:
            raise RuntimeErrorCode('INVALID_WORKER_LIMIT')
        if additional_revisions:
            if not isinstance(self.store, RuntimeStore) or not self.revision_ref:
                raise RuntimeErrorCode('WORKER_REVISION_REQUIRED')
            baseline, agents = None, set()
            for ref in revisions:
                raw, name, spec, mode, secrets = await load_profile(self.store.db, self.store.scope, ref)
                adapter = raw.get('agent_adapter', {})
                agent = adapter.get('agent_ref')
                if (not agent or agent in agents or mode != 'e2ag' or name != self.profile_id
                        or spec.fingerprint() != self.spec.fingerprint() or secrets != self.secret_requests):
                    raise RuntimeErrorCode('WORKER_REVISION_MISMATCH')
                agents.add(agent)
                config = encoded(dict(raw, agent_adapter=dict(adapter, agent_ref=None)))
                if baseline is not None and config != baseline:
                    raise RuntimeErrorCode('WORKER_REVISION_MISMATCH')
                baseline = config
        self._slots, self._revisions = slots, revisions

    async def _claim(self):
        await self.store.register_worker(self.worker_id, self.instance, socket.gethostname(), os.getpid(), slots=self._slots)
        from .child_capacity import from_spec as child_capacity_plan
        capacity_plan = await asyncio.to_thread(child_capacity_plan, self.spec) if isinstance(self.store, RuntimeStore) else None
        # Only this loop claims. Rotate after each successful response, never on a lost reply.
        for ref in self._revisions:
            if self.stopping: break
            a = await self.store.claim(self.worker_id, self.instance, profile_id=self.profile_id,recovery_policy=self.recovery_policy,
                profile_digest=self.spec.fingerprint(),revision_ref=ref,child_capacity=capacity_plan)
            self._revisions = self._revisions[1:] + (ref,)
            if a is not None: return a

    async def once(self):
        a = await self._claim()
        if a is None: return {'worker_id':self.worker_id,'state':'idle'}
        return await self._execute(a)

    async def _execute(self, a):
        binding = (a['run_id'], a['id'], self.worker_id, self.instance, a['epoch'])
        budget_observation_started = time.monotonic()
        run = await self.store.get(a['run_id'])
        budget = run.get('execution_budget')
        # Conservatively subtract the full observation round trip; host clocks need not agree.
        budget_deadline = budget_observation_started+budget['remaining_seconds'] if budget else None
        if run['input'].get('profile_digest') != self.spec.fingerprint():
            await self.store.reject_unlaunched(binding,'PROFILE_CHANGED')
            return await self.store.get(a['run_id'])
        channel=None
        handle, started, paused_instance = None, None, None
        async def maintain_authority():
            if handle is None:return  # No Grant exists yet; initial wait stays below the claim lease.
            if budget_deadline is not None and time.monotonic() >= budget_deadline:
                raise RuntimeErrorCode('RUN_BUDGET_EXHAUSTED')
            if started is not None and time.monotonic()-started >= self.timeout:
                raise RuntimeErrorCode('PROCESS_DEADLINE_EXCEEDED')
            await self.store.heartbeat(*binding)
            if paused_instance is not None:
                current=await self.adapter.observe(handle)
                if current.process_instance!=paused_instance:raise RuntimeErrorCode('PROCESS_CHANGED')
                await observe(current)
        async def suspend_identity():
            nonlocal paused_instance
            if handle is None:return
            current=await self.adapter.observe(handle)
            if not current.alive and current.state in {'exited','dead'}:return
            if not callable(getattr(self.adapter,'pause',None)) or not callable(getattr(self.adapter,'resume',None)):
                raise RuntimeErrorCode('AUTH_PROVIDER_UNAVAILABLE')
            paused=await self.adapter.pause(handle,current.process_instance)
            await observe(paused)
            if paused.state!='paused' or not paused.alive:
                raise RuntimeErrorCode('RUNTIME_PAUSE_UNCONFIRMED')
            paused_instance=paused.process_instance
        async def resume_identity():
            nonlocal paused_instance
            if paused_instance is None:return
            resumed=await self.adapter.resume(handle,paused_instance)
            await observe(resumed)
            if resumed.state not in {'running','exited','dead'}:
                raise RuntimeErrorCode('RUNTIME_RESUME_UNCONFIRMED')
            paused_instance=None
        async def authorized(action,session_id=None):
            from .identity_wait import identity_wait
            async def check():
                return await authorize_work(self.store,await self.store.get(a['run_id']),a,action,
                    session_id=session_id,verifier=self.authorization_verifier)
            await identity_wait(check,maintain=maintain_authority,suspend=suspend_identity,resume=resume_identity,
                timeout=min(60,self.timeout-(time.monotonic()-started) if started is not None else 15))
        try:
            adapter = bind_attempt(self.adapter, a)
            managed_result = resident_tools = False
            model_enabled = 'DIOS_MODEL_POLICY_DIGEST' in self.spec.environment
            required = ()
            catalog_digest = None
            if (isinstance(self.store, RuntimeStore) and run['input'].get('agent_ref')
                    and (model_enabled or self.spec.command == ('--resident',) or callable(getattr(adapter, 'get_result', None)))):
                from .execution_revisions import load_profile
                raw, *_ = await load_profile(self.store.db, self.store.scope, run['input']['revision_ref'])
                required = raw['agent_adapter']['requires']
                managed_result = 'task-result-v2' in required and callable(getattr(adapter, 'get_result', None))
                if getattr(adapter, 'resident_jsonl', False) != ('resident-jsonl-v1' in required):
                    raise RuntimeErrorCode('ADAPTER_CAPABILITY_MISSING')
            if model_enabled and ('model-socket-v1' not in required or self.remote_tools or self.spec.network!='none'):
                raise RuntimeErrorCode('MODEL_CHANNEL_PROFILE_INVALID')
            await authorized('execute')
            from .execution_isolation import from_spec as isolation_from_spec
            if isolation_from_spec(self.spec) and self.adapter.name!='local-docker-v1':
                raise RuntimeErrorCode('EXECUTION_ISOLATION_UNSUPPORTED')
            if isolation_from_spec(self.spec) and not run['input'].get('work_authorization_ref'):
                raise RuntimeErrorCode('WORK_AUTHORIZATION_REQUIRED')
            secret_mounts = ()
            from .worker_tool_channel import WorkerToolChannel, POLICY_ENV, SOCKET_ENV, MOUNT_PATH
            if POLICY_ENV in self.spec.environment:
                if self.tool_gate is None and self.remote_tools is None:raise RuntimeErrorCode('TOOL_GATE_NOT_CONFIGURED')
                resident_tools = getattr(adapter, 'resident_jsonl', False)
                if resident_tools:
                    if self.remote_tools or 'resident-tools-v1' not in required or not hasattr(adapter, 'tool_directory'):
                        raise RuntimeErrorCode('TOOL_CHANNEL_RUNTIME_UNSUPPORTED')
                elif self.adapter.name!='local-docker-v1':raise RuntimeErrorCode('TOOL_CHANNEL_RUNTIME_UNSUPPORTED')
                if not self.spec.user.split(':')[0].isdigit() or int(self.spec.user.split(':')[0])==0:raise RuntimeErrorCode('TOOL_CHANNEL_NUMERIC_USER_REQUIRED')
                if any(m.target==MOUNT_PATH or m.target.startswith(MOUNT_PATH+'/') for m in self.spec.mounts+secret_mounts):
                    raise RuntimeErrorCode('SECRET_TARGET_CONFLICT')
                policy=json.loads(self.spec.environment[POLICY_ENV]);uid=int(self.spec.user.split(':')[0])
                if model_enabled:
                    from .model_channel import ModelToolChannel
                    channel=ModelToolChannel(self.tool_gate,binding,policy,uid,raw['model_channel'],self.authorization_verifier)
                else:
                    channel=self.remote_tools.channel(binding,policy,uid) if self.remote_tools else WorkerToolChannel(self.tool_gate,binding,policy,uid)
                if resident_tools:
                    await channel.initialize()
                    from .store import digest
                    catalog_digest = digest({alias:reg['digest'] for alias,reg in channel.registered.items()})
                    # Only the gateway may resolve these references, at dispatch time.
                    refs = [r['credential_ref'] for r in channel.registered.values() if r.get('credential_ref')]
                    if model_enabled:refs.append(channel.credential)
                    if (channel.worker_secret_refs or any(r not in refs for r in self.secret_requests)
                            or any(r not in self.secret_requests for r in refs)):
                        raise RuntimeErrorCode('SECRET_ACCESS_DENIED')
                else:
                    secret_mounts=secret_mounts+(await channel.open(),)
            if self.secret_requests:
                if not run['input'].get('work_authorization_ref'):
                    raise RuntimeErrorCode('SECRET_AUTHORIZATION_REQUIRED')
                if run['input'].get('secret_refs') != self.secret_requests:
                    raise RuntimeErrorCode('SECRET_REFERENCE_CHANGED')
                requested=self.secret_requests
                if channel:requested=[x for x in requested if x['ref'] in channel.worker_secret_refs]
                if requested:
                    if self.secret_resolver is None:raise RuntimeErrorCode('SECRET_AUTHORIZATION_REQUIRED')
                    resolved=await asyncio.to_thread(self.secret_resolver.resolve,self.profile_id,requested)
                    from .secret_provider import validate_worker_mounts
                    await asyncio.to_thread(validate_worker_mounts,resolved,self.spec.user)
                    if channel and any(m.target==MOUNT_PATH or m.target.startswith(MOUNT_PATH+'/') or MOUNT_PATH.startswith(m.target.rstrip('/')+'/') for m in resolved):
                        raise RuntimeErrorCode('SECRET_TARGET_CONFLICT')
                    secret_mounts=secret_mounts+resolved
                if {m.target for m in self.spec.mounts}.intersection(m.target for m in secret_mounts):
                    raise RuntimeErrorCode('SECRET_TARGET_CONFLICT')

        except Exception as exc:
            if channel:await channel.close()
            code=exc.code if isinstance(exc,RuntimeErrorCode) else 'WORK_PREFLIGHT_UNAVAILABLE'
            await self.store.reject_unlaunched(binding, code)
            return await self.store.get(a['run_id'])
        handle = runtime_handle(a)
        spec = replace(self.spec, mounts=self.spec.mounts+secret_mounts, environment=dict(self.spec.environment,
            DIOS_RUN_ID=a['run_id'], DIOS_ATTEMPT_ID=a['id'],
            DIOS_WORK_INPUT=encoded(run['input'].get('payload',{})).decode('utf-8')))
        if getattr(adapter, 'resident_jsonl', False):
            from .store import digest
            context = digest([self.store.scope, run['input']['agent_ref'], run['input']['revision_ref'],
                              run['input']['work_policy_digest'], run['input']['work_scope_digest']])
            spec = replace(spec, environment=dict(spec.environment, DIOS_CONTEXT=context))
        if channel:spec=replace(spec,environment=dict(spec.environment,**{SOCKET_ENV:MOUNT_PATH+'/channel.sock'}))
        if model_enabled:spec=replace(spec,environment=dict(spec.environment,DIOS_MODEL_SOCKET=MOUNT_PATH+'/model.sock'))
        bridge = JsonlBridge()
        sequence, phase, output_count = 0, 'claimed', 0
        last_receipt, code = None, None
        usage_cursor = 0
        confirming = False
        async def report(next_phase, *, output=False, usage=None):
            nonlocal sequence, phase, last_receipt
            sequence += 1
            last_receipt = await enqueue_report(self.store, self.spool, binding, sequence, next_phase,
                session_id=bridge.session_id, output=output, usage=usage,
                output_excerpt=bridge.output_excerpt if output else None,
                output_observed_at=time.time() if output else None, authorization_epoch=a['authorization_epoch'])
            phase = next_phase
        async def observe(observation):
            await self.store.observe_process(binding, observation, adapter=self.adapter.name, boot_id=self.boot_id)
        async def read_runtime(operation):
            try:
                return await operation()
            except (TimeoutError, ConnectionError, RuntimeErrorCode) as exc:
                if isinstance(exc, RuntimeErrorCode) and exc.code != 'RUNTIME_OBSERVATION_UNAVAILABLE':
                    raise
                # A failed read cannot refresh process evidence or release ownership.
                await relay_reports(self.store, self.spool)
                await asyncio.sleep(max(.25, self.poll_interval))
                return None
        async def retain(logs):
            for kind, data in [('stdout',logs.stdout),('stderr',logs.stderr)]:
                if data:
                    blob = await asyncio.to_thread(self.artifacts.put,[data])
                    await self.store.retain_output(binding,self.artifacts,blob.key,kind)
        try:
            previous = None
            if (managed_result and raw.get('instance_policy') and not spec.mounts
                    and (resident_tools or not (self.secret_requests or channel))
                    and callable(getattr(adapter, 'release', None)) and callable(getattr(adapter, 'reuse', None))):
                from .managed_instance import take_instance, reuse_instance
                reserved = await take_instance(self, binding, run['input']['revision_ref'], catalog_digest)
                if reserved:
                    a, previous = reserved
                    handle, adapter = runtime_handle(a), bind_attempt(self.adapter, a)
            if channel and resident_tools:
                mount = await channel.listen(instance_dir=adapter.tool_directory(handle), reuse=previous is not None)
                spec = replace(spec, mounts=(mount,))
            # Save launch intent before touching the execution backend.
            sequence += 1
            last_receipt = await enqueue_report(self.store,self.spool,binding,sequence,'preparing',
                authorization_epoch=a['authorization_epoch'],remote=None if previous else {
                'launch':{'handle':handle,'adapter':self.adapter.name,'profile_id':self.profile_id,
                          'profile_digest':self.spec.fingerprint(),'worker_boot_id':self.boot_id,
                          **({'tool_catalog':catalog_digest} if resident_tools else {}),
                          **({'managed_result':True} if managed_result else {})}})
            phase = 'preparing'
            await report('creating_session')
            await confirm_report(self.store,self.spool,last_receipt)
            # Check current ownership/authorization after the asynchronous verifier.
            await self.store.heartbeat(*binding)
            if budget_deadline is not None and time.monotonic() >= budget_deadline:
                raise RuntimeErrorCode('RUN_BUDGET_EXHAUSTED')
            if getattr(adapter, 'resident_jsonl', False):
                await authorized('execute')
            observation = (await asyncio.wait_for(reuse_instance(self, adapter, previous, spec, binding), min(5, self.timeout)) if previous
                           else await adapter.start(handle, spec))
            await observe(observation)
            started, heartbeat_at = time.monotonic(), time.monotonic()
            code = None
            while True:
                # Database read failures cannot be interpreted as process death.
                budget_expired = budget_deadline is not None and time.monotonic() >= budget_deadline
                if budget_expired:
                    current = run
                elif budget_deadline is not None:
                    try:
                        current = await asyncio.wait_for(self.store.get(a['run_id']),max(.001,budget_deadline-time.monotonic()))
                    except TimeoutError:
                        if time.monotonic()<budget_deadline:raise
                        current,budget_expired=run,True
                else:
                    current = await self.store.get(a['run_id'])
                cancelled = current['cancel_requested']
                revoked = current['revoked']
                budget_expired = budget_expired or bool(current.get('execution_budget') and current['execution_budget']['exhausted'])
                if not code and time.monotonic()-heartbeat_at >= 5:
                    if run['input'].get('work_authorization_ref'):
                        try:
                            await authorized('execute',bridge.session_id)
                            if self.secret_requests and requested:
                                await asyncio.to_thread(self.secret_resolver.resolve,self.profile_id,requested)
                        except Exception as exc:
                            code=exc.code if isinstance(exc,RuntimeErrorCode) else 'WORK_AUTHORIZATION_UNAVAILABLE'
                            # Offline execution is disabled for governed work. Preserve exit output.
                            observation=await adapter.stop(handle)
                            await observe(observation)
                            continue
                    await self.store.heartbeat(*binding)
                    heartbeat_at = time.monotonic()
                if code or cancelled or revoked or budget_expired or time.monotonic()-started >= self.timeout:
                    observation = await adapter.stop(handle)
                    await observe(observation)
                    code = code or ('AUTH_REVOKED' if revoked else 'RUN_BUDGET_EXHAUSTED' if budget_expired else 'PROCESS_DEADLINE_EXCEEDED')
                else:
                    observation = await read_runtime(lambda: adapter.observe(handle))
                    if observation is None:continue
                    await observe(observation)
                if observation.state == 'absent':
                    await self.store.mark_unknown(binding,'RUNTIME_DISAPPEARED')
                    return await self.store.get(a['run_id'])
                logs = await read_runtime(lambda: adapter.logs(handle,self.output_limit))
                if logs is None:continue
                if logs.truncated: code = 'OUTPUT_LIMIT_EXCEEDED'
                if not cancelled and not revoked and not code:
                    try:
                        bridge.feed(logs.stdout)
                        if bridge.session_id and phase == 'creating_session':
                            if run['input'].get('work_authorization_ref'):
                                await authorized('execute',bridge.session_id)
                            await report('waiting_model')
                            if channel:await channel.bind_session(bridge.session_id)
                        if bridge.output_count > output_count:
                            await report('streaming',output=True)
                            output_count = bridge.output_count
                    except RuntimeErrorCode as exc:
                        code = exc.code
                    if phase!='creating_session':
                        while usage_cursor < len(bridge.usage):
                            batch=bridge.usage[usage_cursor:usage_cursor+16]
                            await report(phase,usage=batch)
                            usage_cursor+=len(batch)
                if (managed_result and observation.alive and not (code or revoked or cancelled)
                        and bridge.result is not None):
                    from .managed_result import confirm_managed_result
                    from .managed_instance import release_instance
                    bridge.feed(logs.stdout, final=True)
                    snapshot = await read_runtime(lambda: asyncio.wait_for(
                        adapter.get_result(handle, bridge.session_id), min(5, self.timeout)))
                    if snapshot is None: continue
                    if isinstance(snapshot, dict) and snapshot.get('status') in {'unknown', 'incomplete'}:
                        await asyncio.sleep(self.poll_interval)
                        continue
                    await report('validating')
                    await confirm_report(self.store, self.spool, last_receipt)
                    await retain(logs)
                    current = await self.store.get(a['run_id'])
                    attempt = next(item for item in current['attempts'] if item['id'] == a['id'])
                    if resident_tools:
                        await channel.close(keep_directory=True)
                        channel = None
                    confirming = True
                    try:
                        await confirm_managed_result(self.store, current, attempt, self.artifacts, snapshot,
                            frame=bridge.result, verifier=self.authorization_verifier)
                    except (ConnectionError, TimeoutError, OperationalError, InterfaceError):
                        # A lost acknowledgement may follow a durable commit. Only re-read the decision.
                        current = await self.store.get(a['run_id'])
                        if current['state'] != 'succeeded': raise
                        await confirm_managed_result(self.store, current, attempt, self.artifacts, snapshot,
                            frame=bridge.result, verifier=self.authorization_verifier)
                    if channel:
                        await channel.close()
                        channel = None
                    await release_instance(self.store, adapter, attempt)
                    return await self.store.get(a['run_id'])
                if code and observation.alive:
                    observation = await adapter.stop(handle)
                    await observe(observation)
                    logs = await self.adapter.logs(handle,self.output_limit)
                if not observation.alive:
                    cancelled=(await self.store.get(a['run_id']))['cancel_requested']
                    # "Created" or a missing container does not prove execution/cleanup.
                    if observation.state not in {'exited','dead'} or not observation.process_instance:
                        await retain(logs)
                        await self.store.mark_unknown(binding,'RUNTIME_EXIT_UNCONFIRMED')
                        return await self.store.get(a['run_id'])
                    # Persist original bytes and exit evidence before controller writes.
                    await asyncio.to_thread(self.receipts.save, a, observation, logs, failure=code)
                    if managed_result and not (cancelled or revoked or code) and bridge.result is not None:
                        await retain(logs)
                        await self.store.mark_unknown(binding, 'RESULT_INCOMPLETE')
                        return await self.store.get(a['run_id'])
                    # Publish the small validation phase before transferring retained output.
                    # A slow/unavailable detail channel must not leave the UI at "streaming".
                    if not cancelled and not revoked and not code and bridge.result is not None and phase != 'creating_session':
                        await report('validating')
                        await confirm_report(self.store,self.spool,last_receipt)
                    await retain(logs)
                    if cancelled:
                        await self.store.confirm_cancel(*binding,'runtime-exit:'+observation.process_instance)
                    else:
                        recover_complete=bridge.result is not None and self.recovery_policy and self.recovery_policy['accept_complete_on_error']
                        if not code and bridge.result is not None and self.recovery_policy and observation.exit_code != 0 and not recover_complete:
                            code='RESULT_EXIT_CONFLICT'
                        code = code or ('PROCESS_EXITED' if observation.exit_code != 0 and not recover_complete else None)
                        if not code:
                            try:
                                bridge.feed(logs.stdout,final=True)
                                from .result_contract import validate_result
                                validate_result(run['input'],bridge.result)
                            except RuntimeErrorCode as exc: code = exc.code
                        if code:
                            await self.store.finish_failed(binding,code)
                        else:
                            if phase == 'creating_session':
                                if run['input'].get('work_authorization_ref'):
                                    await authorized('execute',bridge.session_id)
                                await report('waiting_model')
                            if phase != 'validating':await report('validating')
                            await confirm_report(self.store,self.spool,last_receipt)
                            await authorized('accept_result',bridge.session_id)
                            blob = await asyncio.to_thread(self.artifacts.put,[encoded(bridge.result)])
                            await self.store.complete(*binding,self.artifacts,blob.key,JsonlBridge.validate)
                    # Explicit cleanup follows durable terminal state and raw-output retention.
                    await adapter.remove(handle)
                    return await self.store.get(a['run_id'])
                await relay_reports(self.store, self.spool)
                await asyncio.sleep(self.poll_interval)
        except asyncio.CancelledError:
            # Abrupt Worker loss leaves a discoverable workload; restart must reconcile it.
            raise
        except Exception as exc:
            # Best effort local evidence, independent of controller availability.
            # A live workload stays discoverable; a read error never proves its death.
            exception_code = exc.code if isinstance(exc,RuntimeErrorCode) else (
                'CONTROL_PLANE_UNAVAILABLE' if isinstance(exc,(ConnectionError,TimeoutError,OperationalError,InterfaceError))
                else 'STORAGE_FULL' if isinstance(exc,OSError) and exc.errno in {errno.ENOSPC,errno.EDQUOT}
                else 'RUNTIME_OBSERVATION_UNAVAILABLE')
            if confirming:
                with suppress(RuntimeErrorCode, ConnectionError, TimeoutError, OperationalError, InterfaceError):
                    await self.store.mark_unknown(binding, exception_code)
                if isinstance(exc, RuntimeErrorCode):
                    return await self.store.get(a['run_id'])
                raise
            if previous and started is None:
                # The transfer may not have happened. Never stop through an uncertain binding.
                await self.store.mark_unknown(binding, exception_code)
                return await self.store.get(a['run_id'])
            try:
                observed = await adapter.stop(handle) if run['input'].get('work_authorization_ref') or budget else await self.adapter.observe(handle)
                if not observed.alive and observed.state in {'exited','dead'}:
                    saved_logs = await self.adapter.logs(handle,self.output_limit)
                    await asyncio.to_thread(self.receipts.save,a,observed,saved_logs,
                        failure=code or (exception_code if exception_code in {'RUN_BUDGET_EXHAUSTED','CONTROL_PLANE_UNAVAILABLE'} else None))
            except Exception:
                pass
            code = exception_code
            try:
                await self.store.mark_unknown(binding,code)
                if code == 'TOOL_RECONCILIATION_REQUIRED':
                    return await self.store.get(a['run_id'])
            except Exception:
                # Storage unavailable: lease expiration supplies the durable uncertainty state.
                pass
            raise
        finally:
            if channel:await channel.close()

    async def recover(self, *, limit=100):
        """Bounded maintenance pass, including while the scope is draining."""
        if type(limit) is not int or not 1 <= limit <= 100: raise RuntimeErrorCode('INVALID_LIMIT')
        if hasattr(self.store,'recover_worker'):return await self.store.recover_worker(self,limit)
        await relay_reports(self.store, self.spool)
        if self.tool_gate:self.last_tool_recovery=await self.tool_gate.recover_pending(self.profile_id,limit)
        await self.store.expire()
        from .managed_instance import maintain_instances
        await maintain_instances(self, limit)
        async with self.store.db.read(self.store.scope) as c:
            query = select(runs.c.id).where(runs.c.scope == self.store.scope,
                runs.c.state == 'reconciliation_required',
                runs.c.input['runtime_profile'].as_string() == self.profile_id)
            revision = runs.c.input['revision_ref'].as_string()
            query=query.where(revision.in_(self._revisions) if self.revision_ref is not None else revision.is_(None))
            if self._recovery_cursor: query = query.where(runs.c.id > self._recovery_cursor)
            ids = (await c.execute(query.order_by(runs.c.id).limit(limit))).scalars().all()
        # Cycle through unresolved work; an old live/blocked batch cannot starve later runs.
        self._recovery_cursor = ids[-1] if len(ids) == limit else None
        results = []
        for run_id in ids:
            try:
                result = await reconcile_run(self.store,self.adapter,self.artifacts,run_id,
                    output_limit=self.output_limit,verifier=self.authorization_verifier)
                results.append({'run_id':run_id,'state':result['state']})
            except (RuntimeErrorCode, ConnectionError, TimeoutError) as exc:
                results.append({'run_id':run_id,'error':getattr(exc,'code','OBSERVATION_UNAVAILABLE')})
        self.last_recovery = results
        return results

    async def serve(self, *, once=False, slots=1, additional_revisions=()):
        await self._configure_slots(slots, additional_revisions)
        if once: self._slots = 1
        active = set()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM,signal.SIGINT):
            try: loop.add_signal_handler(sig,lambda:setattr(self,'stopping',True))
            except (NotImplementedError,RuntimeError): pass
        try:
            recovered_at, backoff, storage_blocked = 0, 1, False
            while not self.stopping:
                try:
                    if len(active) == self._slots:
                        await asyncio.wait(active, return_when=asyncio.FIRST_COMPLETED)
                    for task in tuple(active):
                        if task.done():
                            active.remove(task)
                            task.result()
                    if self.stopping: break
                    if storage_blocked:
                        # A successful query does not prove the local volume is writable.
                        # One small, content-addressed probe is reused across recoveries.
                        await asyncio.to_thread(self.artifacts.put,[b'dios-storage-probe-v1'])
                        await relay_reports(self.store,self.spool)
                        status=await asyncio.to_thread(self.spool.status)
                        if status['retained'] >= self.spool.max_records or status['payload_bytes'] >= self.spool.max_bytes:
                            raise RuntimeErrorCode('SPOOL_FULL')
                        storage_blocked=False
                        recovered_at=0
                    if time.monotonic()-recovered_at >= 5:
                        await self.recover()
                        recovered_at = time.monotonic()
                    if self._slots == 1:
                        result = await self.once()
                    else:
                        attempt = await self._claim()
                        if attempt is not None:
                            active.add(asyncio.create_task(self._execute(attempt)))
                            backoff = 1
                            continue
                        result = {'state':'idle'}
                    backoff = 1
                except (ConnectionError, TimeoutError, OperationalError, InterfaceError):
                    if once: raise
                    # One probe at a time; no new claims while storage is unavailable.
                    await asyncio.sleep(backoff)
                    backoff = min(30, backoff*2)
                    continue
                except OSError as exc:
                    if once or exc.errno not in {errno.ENOSPC,errno.EDQUOT}: raise
                    storage_blocked=True
                    await asyncio.sleep(backoff)
                    backoff=min(30,backoff*2)
                    continue
                except RuntimeErrorCode as exc:
                    if exc.code=='SPOOL_FULL' and not once:
                        storage_blocked=True
                        await asyncio.sleep(backoff)
                        backoff=min(30,backoff*2)
                        continue
                    if once or exc.code not in {'REPORT_DELIVERY_PENDING','WRITE_QUEUE_FULL',
                            'WRITE_QUEUE_TIMEOUT','WRITE_DRAINING','STALE_OWNER','AUTH_REVOKED'}: raise
                    await asyncio.sleep(backoff)
                    backoff = min(30,backoff*2)
                    continue
                if once: return result
                if result.get('state')=='idle': await asyncio.sleep(self.poll_interval)
        except asyncio.CancelledError:
            for task in active: task.cancel()
            raise
        finally:
            try:
                with suppress(RuntimeErrorCode, OperationalError, InterfaceError, ConnectionError, TimeoutError):
                    await self.store.drain(self.worker_id)
            finally:
                try:
                    if active: await asyncio.gather(*active, return_exceptions=True)
                    if (self.stopping or (once and getattr(self.adapter, 'resident_jsonl', False))) and isinstance(self.store, RuntimeStore):
                        from .managed_instance import maintain_instances
                        await maintain_instances(self, len(self._revisions))
                finally:
                    for sig in (signal.SIGTERM,signal.SIGINT):
                        with suppress(NotImplementedError, RuntimeError):
                            loop.remove_signal_handler(sig)
        for task in active: task.result()
        return {'worker_id':self.worker_id,'state':'drained'}
