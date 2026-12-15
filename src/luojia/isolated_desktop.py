"""Nonce/PID-bound opt-in desktop channel for explicitly owned temporary scopes."""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import sys
import time
from luojia.native_chroma_factory import IsolatedNativeScope


class ShutdownChannel:
    def __init__(self,scope):
        if not isinstance(scope,IsolatedNativeScope):raise ValueError('explicit_isolated_scope_required')
        scope.verify();self.scope=scope
        self.request_path=scope.root/'control/shutdown.json'
        self.receipt_path=scope.root/'control/closed.json'

    def request(self,pid):
        self.scope.verify()
        if type(pid) is not int or pid<=0:raise ValueError('child_pid_required')
        self.request_path.parent.mkdir(parents=True,exist_ok=True)
        temporary=self.request_path.with_suffix('.new')
        temporary.write_text(json.dumps({'pid':pid,'nonce':self.scope.nonce,'requested_at':time.time()}),encoding='utf8')
        temporary.replace(self.request_path)

    def requested(self,pid):
        self.scope.verify()
        try:value=json.loads(self.request_path.read_text(encoding='utf8'))
        except (OSError,ValueError):return False
        return value.get('pid')==pid and value.get('nonce')==self.scope.nonce

    def acknowledge(self,pid,result):
        self.scope.verify()
        self.receipt_path.parent.mkdir(parents=True,exist_ok=True)
        self.receipt_for(pid).write_text(json.dumps({**result,'pid':pid,'nonce':self.scope.nonce}),encoding='utf8')

    def receipt_for(self,pid):return self.receipt_path.with_name(f'closed-{pid}.json')

    def confirmed(self,pid):
        self.scope.verify()
        try:value=json.loads(self.receipt_for(pid).read_text(encoding='utf8'))
        except (OSError,ValueError):return False
        return (value.get('pid')==pid and value.get('nonce')==self.scope.nonce and
                value.get('state')=='CLOSED' and value.get('resource_close_confirmed') is True and
                value.get('owners')==0 and value.get('leases')==0)


@dataclass(frozen=True)
class IsolatedDesktopLaunch:
    scope:object
    script:Path
    spec_file:Path
    script_sha256:str
    close_timeout:float=30

    def prepare(self,port):
        if not isinstance(self.scope,IsolatedNativeScope):raise ValueError('explicit_isolated_scope_required')
        self.scope.verify()
        script,spec=self.script.resolve(),self.spec_file.resolve()
        if not script.is_relative_to(self.scope.root) or not spec.is_relative_to(self.scope.root):
            raise ValueError('desktop_launch_outside_scope')
        if hashlib.sha256(script.read_bytes()).hexdigest()!=self.script_sha256:
            raise ValueError('desktop_entry_changed')
        if json.loads(spec.read_text(encoding='utf8'))['scope']!=self.scope.spec():
            raise ValueError('desktop_spec_scope_mismatch')
        if type(port) is not int or not 1<=port<=65535:raise ValueError('invalid_local_port')
        if not 0<self.close_timeout<=60:raise ValueError('invalid_close_timeout')
        env=dict(os.environ,LUOJIA_DATA_DIR=str(self.scope.root/'data'),PYTHONIOENCODING='utf8',
                 PYTHONDONTWRITEBYTECODE='1',HF_HUB_OFFLINE='1',ANONYMIZED_TELEMETRY='False')
        # Windows venv python.exe may be a redirector whose PID differs from the
        # service interpreter. Explicit base executable keeps control bound to
        # the owned Popen PID; inherited import paths retain this venv's packages.
        executable=getattr(sys,'_base_executable',sys.executable) if os.name=='nt' else sys.executable
        if not Path(executable).is_file():raise ValueError('direct_interpreter_unavailable')
        env['PYTHONPATH']=os.pathsep.join(dict.fromkeys(p for p in sys.path if p))
        command=[executable,'-B',str(script),'--spec',str(spec),'--port',str(port)]
        return command,env,self.scope.root/'data/logs/desktop-server.log'

    @property
    def channel(self):return ShutdownChannel(self.scope)
