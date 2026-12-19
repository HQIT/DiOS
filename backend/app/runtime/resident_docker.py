"""Local Docker transport for the opt-in resident JSONL contract."""
import json
from dataclasses import replace

from .adapter import LogSnapshot
from .database import RuntimeErrorCode
from .docker_adapter import DockerRuntimeAdapter
from .store import encoded


class ResidentDocker(DockerRuntimeAdapter):
    name = "resident-docker-jsonl-v1"
    resident_jsonl = True
    # A paused process cannot acknowledge an ownership fence. Stop on lost authority.
    pause = resume = None
    _binding = None
    _frames = b""

    def __init__(self, store):
        super().__init__(store.scope)
        self.store = store
        if self.client.api.base_url != 'http+docker://localhost':
            raise RuntimeErrorCode("LOCAL_DOCKER_REQUIRED")

    def bind_attempt(self, attempt):
        bound = super().bind_attempt(attempt)
        # The container label identifies the instance. The live adapter fences each Attempt.
        bound._binding, bound._owner = bound._owner, 'resident:' + bound._handle
        bound._attempt_id, bound._run_id = attempt['id'], attempt['run_id']
        return bound

    def _submission(self, spec, previous=None):
        env = spec.environment
        if (not self._binding or env['DIOS_ATTEMPT_ID'] != self._attempt_id or spec.mounts
                or spec.command != ('--resident',) or not env.get('DIOS_CONTEXT')):
            raise RuntimeErrorCode('ADAPTER_BINDING_INVALID')
        return dict(op='submit', previous=previous, owner=self._binding, scope=env['DIOS_CONTEXT'],
                    run_id=env['DIOS_RUN_ID'], attempt_id=self._attempt_id, input=env['DIOS_WORK_INPUT'])

    async def start(self, handle, spec):
        request = self._submission(spec)
        env = {k:v for k,v in spec.environment.items() if k not in
               ('DIOS_RUN_ID','DIOS_ATTEMPT_ID','DIOS_WORK_INPUT','DIOS_CONTEXT')}
        env['DIOS_CONTROL'] = encoded(request).decode()
        return await super().start(handle, replace(spec, environment=env))

    async def _request(self, handle, op, **fields):
        def invoke():
            c = self._control(handle)
            if c is None or not self._binding or not c.attrs['State']['Running']:
                raise RuntimeErrorCode('RUNTIME_BINDING_NOT_FOUND')
            command = c.attrs['Config']['Entrypoint']
            request = dict(fields, owner=self._binding, op=op)
            code, output = c.exec_run([*command, '--control'], stderr=False,
                                      environment={'DIOS_CONTROL':encoded(request).decode()})
            if code or not output or len(output)>131072:
                raise RuntimeErrorCode('RUNTIME_OBSERVATION_UNAVAILABLE')
            try:
                value = json.loads(output)
            except ValueError:
                raise RuntimeErrorCode('RUNTIME_OBSERVATION_UNAVAILABLE') from None
            if not isinstance(value,dict) or value.get('ok') is False:
                raise RuntimeErrorCode('STALE_OWNER')
            return value
        return await self._read(invoke)

    async def observe(self, handle):
        obs = await super().observe(handle)
        if obs.alive and self._binding:
            status = await self._request(handle, 'status')
            self._frames = b''.join(encoded(frame)+b'\n' for frame in status['frames'])
            if status['state']=='idle':
                return replace(obs, state='idle')
        return obs

    async def logs(self, handle, max_bytes):
        # Only JSONL frames for this binding. Never replay another Attempt's output.
        if self._binding and not self._frames:
            await self.observe(handle)  # A restarted Worker holds no cached frames.
        return LogSnapshot(self._frames[:max_bytes], b'', len(self._frames)>max_bytes)

    async def get_result(self, handle, session_id):
        return await self._request(handle, 'result', session_id=session_id)

    async def release(self, handle, session_id, receipt):
        return await self._request(handle, 'release', session_id=session_id, receipt=receipt)

    async def reuse(self, handle, spec, previous):
        request = self._submission(spec, self.bind_attempt(previous)._binding)
        ack = await self._request(handle, **request)
        if ack != {'ok':True}:
            raise RuntimeErrorCode('STALE_OWNER')
        return await self.observe(handle)

    async def _current(self):
        if not self._binding:
            raise RuntimeErrorCode('STALE_OWNER')
        run = await self.store.get(self._run_id)
        a = next(x for x in run['attempts'] if x['id']==self._attempt_id)
        if a['remote'].get('disposition') in ('consumed','ready','removed'):
            raise RuntimeErrorCode('STALE_OWNER')

    async def stop(self, handle, grace_seconds=5):
        await self._current()
        if (await super().observe(handle)).alive:
            if await self._request(handle, 'fence') != {'ok':True}:
                raise RuntimeErrorCode('STALE_OWNER')
        return await super().stop(handle, grace_seconds)

    async def remove(self, handle):
        await self._current()
        await super().remove(handle)
