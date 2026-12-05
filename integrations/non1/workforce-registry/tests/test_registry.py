import copy
import json
from pathlib import Path
import tempfile
import subprocess
import sys
import unittest

from dios_workforce.registry import Registry, RegistryError


IDENTITY = {"issuer":"test:issuer","scope":"test","id":"agent-a","subject":"subject:a","actor":"actor:a"}


def sample(digest="a"*64):
    return {"name":"技术助手","role":"研发支持","responsibilities":"提供带出处的分析","owner":"负责人",
            "audience":"团队成员","capability_refs":["review"],"knowledge_refs":[],
            "bindings":{"review":{"profile_id":"review","profile_digest":digest,"requires":{"e2ag-work":">=1,<2"}}}}


class Client:
    def __init__(self):
        self.owner=copy.deepcopy(IDENTITY); self.fingerprint="a"*64; self.mode="e2ag"
        self.requests=[]; self.runs={}; self.fail=False
    async def identity(self):
        return {"mode":"principal","principal":self.owner,"profiles":{"review":["run.read","run.submit"]}}
    async def profiles(self):
        return [{"id":"review","profile_digest":self.fingerprint,"governance":self.mode,"policy_configured":True,
                 "execution_kind":"managed-process","revision_ref":"revision-1","deployment_id":None,"implementation":"fixture"}]
    async def runtime_contract(self):
        return {"interfaces":{"e2ag-work":"1.0","profile-precondition":"1.0"},
                "execution_interfaces":{"jsonl-v1":{"confirmed-cancellation":"1.0"}}}
    async def submit(self, **request):
        self.requests.append(copy.deepcopy(request))
        if request["expected_profile_digest"] != self.fingerprint: raise RegistryError("PROFILE_VERSION_CONFLICT")
        result=self.runs.setdefault(request["idempotency_key"], {"id":"run-"+str(len(self.runs))})
        if self.fail: self.fail=False; raise TimeoutError()
        return result


class Admin:
    def __init__(self): self.version=1; self.enabled=True; self.fail=False; self.calls=[]
    async def projection(self,pid): return {"issuer":"test:issuer","scope":"test","revision":self.version}
    async def apply(self, patch):
        self.calls.append(copy.deepcopy(patch)); self.enabled=False
        if self.version == patch["expected_revision"]: self.version+=1
        if self.fail: self.fail=False; raise TimeoutError()
        return {"principal_id":patch["principal_id"],"revision":self.version,"enabled":False}


class RegistryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.path=Path(self.temp.name)/"registry"
        self.registry=Registry(self.path); self.client=Client()
        self.registry.template("assistant",1,sample())
        self.registry.revise("employee", "assistant",1,{},expected_version=0,identity=IDENTITY)
    def tearDown(self): self.registry.close(); self.temp.cleanup()










if __name__ == "__main__": unittest.main()
