"""Explicit admission/drain coordination; no global session, paths or clients."""
from contextlib import contextmanager
import threading
import time


class SessionError(ValueError):
    pass


class AdmissionGate:
    def __init__(self):
        self._condition=threading.Condition();self._local=threading.local()
        self._state='OPEN';self._active=0

    @contextmanager
    def operation(self):
        depth=getattr(self._local,'depth',0)
        with self._condition:
            if not depth and self._state!='OPEN':raise SessionError('session_draining')
            if not depth:self._active+=1
            self._local.depth=depth+1
        try:yield
        finally:
            with self._condition:
                self._local.depth=depth
                if not depth:self._active-=1
                self._condition.notify_all()

    def drain(self):
        with self._condition:
            if self._state=='OPEN':self._state='DRAINING'
            self._condition.notify_all()

    def wait_idle(self,timeout):
        deadline=time.monotonic()+timeout
        with self._condition:
            while self._active:
                remaining=deadline-time.monotonic()
                if remaining<=0:raise SessionError('session_operations_not_drained')
                self._condition.wait(remaining)

    def snapshot(self):
        with self._condition:return {'state':self._state,'active_operations':self._active}


class ManagedSession:
    def __init__(self,store,*,close_database=lambda:None):
        self.store=store;self.gate=AdmissionGate();self._close_db=close_database
        self._lock=threading.Lock();self._done=threading.Event();self._started=False;self._result=None

    def begin_close(self,timeout=20):
        self.gate.drain()
        with self._lock:
            if self._started:return
            self._started=True
            def finish():
                try:
                    self.gate.wait_idle(timeout)
                    self.store.close()
                    state=self.store.wait_closed(timeout=timeout)
                    if state.state.value!='CLOSED' or state.owner_count or state.active_lease_count:
                        raise SessionError('native_resources_not_closed')
                    self._close_db()
                    result={'state':'CLOSED','owners':state.owner_count,'leases':state.active_lease_count,
                            'generation':state.generation,'resource_close_confirmed':True}
                except BaseException as exc:
                    result={'state':'BROKEN','resource_close_confirmed':False,'error':str(exc),'error_type':type(exc).__name__}
                with self._lock:self._result=result
                self._done.set()
            # Never let normal interpreter exit abandon a still-closing native call.
            threading.Thread(target=finish,name='managed-session-close',daemon=False).start()

    def wait_closed(self,timeout=25):
        if not self._done.wait(timeout):raise SessionError('session_close_not_finished')
        with self._lock:return dict(self._result)

    def close(self,timeout=25):
        self.begin_close(timeout=max(.01,timeout-1))
        return self.wait_closed(timeout)
