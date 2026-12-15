"""Scope-proven opt-in discovery; original workspace-only gate is unchanged."""
from pathlib import Path

from luojia.duplicate_files import DuplicateAudit
from luojia.document_open import managed_root
from luojia.managed_build_store import ManagedIndexVersionService
from luojia.managed_session import AdmissionGate
from luojia.native_chroma_factory import IsolatedNativeScope
from luojia.semantic_discovery import SemanticDiscovery,DiscoveryError


class GuardedAudit(DuplicateAudit):
    def __init__(self,db,gate):super().__init__(db);self.gate=gate
    def documents(self,*args,**kwargs):
        with self.gate.operation():return super().documents(*args,**kwargs)
    def verify(self,*args,**kwargs):
        with self.gate.operation():return super().verify(*args,**kwargs)


class ManagedSemanticDiscovery(SemanticDiscovery):
    def __init__(self,db,store,space,*,scope,gate):
        if not isinstance(scope,IsolatedNativeScope):raise DiscoveryError('explicit_isolated_scope_required')
        scope.verify()
        expected=scope.descriptor(store.path.name)
        if store.identity!=expected.identity or store.path!=expected.physical_root or not Path(db.path).resolve().is_relative_to(scope.root):
            raise DiscoveryError('managed_scope_binding_mismatch')
        if space.provider!='local':raise DiscoveryError('remote_embedding_blocked_no_production_authorization_bridge')
        if not isinstance(gate,AdmissionGate):raise DiscoveryError('explicit_admission_gate_required')
        self.db,self.store,self.space,self.root=db,store,space,scope.root
        self.scope,self.gate=scope,gate
        self.versions=ManagedIndexVersionService(db,store,source_root=managed_root(db))
        self.files=GuardedAudit(db,gate)

    def _load(self,identifier):
        self.scope.verify()
        return super()._load(identifier)

    def search(self,*args,**kwargs):
        with self.gate.operation():return super().search(*args,**kwargs)
    def source_segments(self,*args,**kwargs):
        with self.gate.operation():return super().source_segments(*args,**kwargs)
    def validate_candidate(self,*args,**kwargs):
        with self.gate.operation():return super().validate_candidate(*args,**kwargs)
    def literal_analysis(self,*args,**kwargs):
        with self.gate.operation():return super().literal_analysis(*args,**kwargs)
