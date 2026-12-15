"""Owned synthetic pilot: one frozen budget, four one-call document grants."""
import asyncio
from dataclasses import asdict
from datetime import datetime,timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import threading
from uuid import uuid4

from luojia.ai_task_store import AITaskStore,Grant,canonical,now
from luojia.ai_suggestions import SuggestionService
from luojia.cloud_authorization import confirm_cloud_plan
from luojia.cloud_organization import ControlledOrganizationWorkflow
from luojia.db import Database
from luojia.organization import OrganizationRepository
from luojia.organization_protocol import organization_context
from luojia.real_ingestion import Approval
from luojia.repositories import CourseRepository,DocumentRepository
from luojia.s6_preflight import PilotLimits,PriceSnapshot,prepare_plan
from luojia.sources import text_hash


class S6Pilot:
    KEY='s6.pilot.authorization.v1'

    def __init__(self,root,credential_loader=None,transport=None):
        self.root=Path(root).resolve();self.spec=json.loads((self.root/'pilot_spec.json').read_text(encoding='utf8'))
        if self.spec['root']!=str(self.root) or self.spec['kind']!='synthetic_s6_pilot_v1':raise ValueError('owned_synthetic_pilot_required')
        if text_hash(canonical({k:v for k,v in self.spec.items() if k!='spec_hash'}))!=self.spec['spec_hash']:raise ValueError('pilot_manifest_changed')
        self.db=Database(self.root/'data/pilot.db');self.price=PriceSnapshot(**self.spec['price'])
        self.workflow=ControlledOrganizationWorkflow(self.db,credential_loader,enabled=False,transport=transport,
            # 试点清单本身就是「实际配置」的独立来源，与 Grant 里的授权范围彼此独立。
            actual_config=lambda:{'provider':self.spec['provider'],'model':self.spec['model'],'endpoint':self.spec['endpoint']})
        self.execution_enabled=transport is not None and not self.spec.get('read_only_archive')
        self._lock=threading.Lock();self._thread=None;self.last_error=None

    @classmethod
    def create(cls,root,*,corpus,provider,model,endpoint,price,credential_loader=None,transport=None,config_info=None):
        root=Path(root).resolve()
        if not root.name.startswith('S6PILOT_') or root.exists():raise ValueError('fresh_pilot_directory_required')
        if corpus.get('kind')!='synthetic_offline_only' or len(corpus.get('documents',[]))!=4:raise ValueError('four_synthetic_documents_required')
        for item in corpus['documents']:
            if Path(item['name']).name!=item['name'] or Path(item['name']).suffix not in ('.txt','.md') or not isinstance(item['text'],str) or not 0<len(item['text'])<=5000:
                raise ValueError('invalid_synthetic_source')
        price.validate()
        if (provider,model)!=(price.provider,price.model):raise ValueError('model_price_mismatch')
        root.mkdir();db=Database(root/'data/pilot.db');db.init_schema()
        org=OrganizationRepository(db)
        for name in ['编程基础','数据库','生物学习','隐私与管理']:org.create_folder(name)
        org.create_tag('待读');org.create_tag('待复习')
        course=CourseRepository(db).create('S6受控合成试跑');docs=[]
        for item in corpus['documents']:
            data=item['text'].encode('utf8');path=root/'data/uploads'/item['name'];path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(data)
            did=DocumentRepository(db).create_pending(course_id=course,filename=path.name,stored_path=str(path),file_type=path.suffix,file_size=len(data),file_hash=hashlib.sha256(data).hexdigest())
            docs.append({'id':did,'filename':path.name,'file_hash':hashlib.sha256(data).hexdigest()})
        AITaskStore(db).install();SuggestionService(db).install()
        spec=dict(kind='synthetic_s6_pilot_v1',root=str(root),nonce=uuid4().hex,documents=docs,provider=provider,model=model,endpoint=endpoint,
            price=asdict(price),total_limit_cny='1',total_calls=4,config_info=config_info or {},created_at=now())
        spec['spec_hash']=text_hash(canonical(spec))
        (root/'pilot_spec.json').write_text(json.dumps(spec,ensure_ascii=False,indent=2),encoding='utf8');db.conn.close()
        return cls(root,credential_loader,transport)

    def preview(self):
        limits=PilotLimits(1,1,12000,4096,'0.25');plans=[]
        for doc in self.spec['documents']:
            plans.append(prepare_plan(self.db,document_ids=[doc['id']],provider=self.spec['provider'],model=self.spec['model'],endpoint=self.spec['endpoint'],
                purpose='S6合成资料文档理解与整理试跑',price=self.price,limits=limits,parser_version='s6-organization-source-v1',prompt_version='s6-organization-prompt-v2',
                organization_contexts={doc['id']:organization_context(self.db,doc['id'])}))
        total=sum((Decimal(p['manifest']['total_reservation_cny']) for p in plans if p['manifest']['total_reservation_cny'] is not None),Decimal(0))
        return {'plans':plans,'valid':all(p['manifest']['source_and_budget_preflight_passed'] for p in plans) and total<=Decimal('1'),
            'total_reservation_cny':str(total),'limit_cny':'1','calls':4,'plan_set_hash':text_hash(canonical([p['manifest']['plan_hash'] for p in plans]))}

    def state(self):
        raw=self.db.get_setting(self.KEY,None)
        return json.loads(raw) if raw else None

    def _save(self,value,*,create=False):
        with self.workflow.tasks.transaction() as conn:
            old=conn.execute('SELECT value FROM app_settings WHERE key=?',(self.KEY,)).fetchone()
            if create and old:return json.loads(old[0])
            conn.execute('INSERT INTO app_settings(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at',
                (self.KEY,canonical(value),now()))
        return value

    def authorize(self,actor,confirmed):
        if self.spec.get('read_only_archive'):raise ValueError('archive_cannot_create_cloud_authorization')
        if confirmed is not True or not isinstance(actor,str) or not actor.strip():raise ValueError('explicit_scope_and_budget_confirmation_required')
        state=self.state()
        if state and state['spec_hash']!=self.spec['spec_hash']:raise ValueError('pilot_policy_changed')
        if state and state['state']!='preparing':return state
        if state is None:
            preview=self.preview()
            if not preview['valid']:raise ValueError('source_or_budget_preflight_failed')
            state=self._save({'state':'preparing','spec_hash':self.spec['spec_hash'],'approved_by':actor,'approved_at':now(),
                'plans':[p['manifest'] for p in preview['plans']],'tasks':{},'results':[],'plan_set_hash':preview['plan_set_hash']},create=True)
        for doc,plan in zip(self.spec['documents'],state['plans'],strict=True):
            did=doc['id'];context=organization_context(self.db,did)
            ap=Approval('s6-'+self.spec['nonce']+'-'+str(did),state['approved_by'],state['approved_at'],self.spec['provider'],self.spec['model'],self.spec['endpoint'],(doc['file_hash'],),
                max_calls_per_document=1,max_input_chars=12000,max_output_tokens=4096,total_cost_limit_cny='0.25',
                input_price_per_million=self.price.input_per_million_cny,output_price_per_million=self.price.output_per_million_cny,price_version=self.price.version)
            self.workflow.tasks.authorize(Grant(ap,(did,),plan['purpose'],text_hash(canonical(context)),'cloud',{'manifest':plan,'confirmed_plan_hash':plan['plan_hash']}))
            task=self.workflow.enqueue(grant_id=ap.approval_id,document_id=did,request_key='s6-'+self.spec['nonce']+'-'+str(did),dispatch_plan_hash=plan['plan_hash'],prompt_version='s6-organization-prompt-v2')
            self.workflow.register(confirm_cloud_plan(self.workflow.tasks,task,plan=plan,confirmed_plan_hash=plan['plan_hash'],price=self.price,limits=PilotLimits(**plan['limits']),enabled=True))
            state['tasks'][str(did)]=task
        current=self.state()
        if current['state']!='preparing':return current
        state['state']='authorized';return self._save(state)

    async def execute(self,*,timeout=90):
        with self.workflow.tasks.transaction() as conn:
            state=self.state()
            if not state:raise ValueError('pilot_not_authorized')
            if state['state']=='finished':return state
            if state['state']!='authorized':raise ValueError('pilot_already_started_no_automatic_relaunch')
            if self.execution_enabled is not True:raise ValueError('pilot_host_execution_disabled')
            state['state']='running';state['started_at']=now()
            conn.execute('UPDATE app_settings SET value=?,updated_at=? WHERE key=?',(canonical(state),now(),self.KEY))
        self.workflow.enabled=True
        try:
            for doc in self.spec['documents']:
                task=state['tasks'][str(doc['id'])]
                try:
                    self.workflow.restore(task)
                    ids=await self.workflow.run(task,timeout=timeout)
                    item={'document_id':doc['id'],'task_id':task,'state':'completed','suggestions':ids}
                except Exception as exc:
                    code=str(exc) if isinstance(exc,ValueError) else 'pilot_worker_failed'
                    item={'document_id':doc['id'],'task_id':task,'state':self.workflow.tasks.task(task)['state'],'error':code}
                state['results'].append(item);self._save(state)
                if item.get('error') in ('credential_unavailable','authentication_failed','permission_denied','rate_limited','service_unavailable','provider_transport_failed','timed_out'):
                    state['stop_reason']=item['error'];break
            state['state']='finished';state['finished_at']=now();self._save(state)
            return state
        finally:self.workflow.enabled=False

    def start(self):
        with self._lock:
            if self._thread and self._thread.is_alive():return False
            if self.execution_enabled is not True:raise ValueError('pilot_host_execution_disabled')
            if not self.state() or self.state()['state']!='authorized':raise ValueError('pilot_not_authorized_or_already_started')
            def run():
                try:asyncio.run(self.execute())
                except Exception as exc:self.last_error=str(exc) if isinstance(exc,ValueError) else 'pilot_worker_failed'
                finally:self.db.conn.close()
            self._thread=threading.Thread(target=run,name='s6-authorized-pilot',daemon=False);self._thread.start();return True

    def revoke(self):
        state=self.state()
        if not state:return
        for task in state['tasks'].values():self.workflow.tasks.revoke(self.workflow.tasks.task(task)['grant_id'])

    def audit(self):
        calls=[dict(r) for r in self.db.query('SELECT * FROM ai_org_calls')]
        estimate=sum((Decimal(c['estimated_cost']) for c in calls if c['estimated_cost'] is not None),Decimal(0))
        reserved=sum((Decimal(c['reserved_cost']) for c in calls if c['estimated_cost'] is None),Decimal(0))
        experience=self.db.get_setting('s6.experience.v1',None)
        status='not_run_user_deferred'
        if experience:
            feedback=json.loads(experience);status=feedback['kind']+('_recorded' if feedback['finished_at'] else '_in_progress')
        return {'state':self.state(),'calls':calls,'dispatch_records':len(calls),'response_records':sum(c['model_returned'] is not None for c in calls),'estimated_known_cost_cny':str(estimate),
            'unsettled_reservation_cny':str(reserved),'cost_basis':'conservative_price_estimate_not_invoice','human_value_status':status}

    def start_experience(self,participant,confirmed):
        if confirmed is not True or not isinstance(participant,str) or not participant.strip():raise ValueError('explicit_human_experience_required')
        if self.db.get_setting('s6.experience.v1',None):raise ValueError('experience_already_recorded')
        data={'participant':participant.strip(),'started_at':now(),'start_rowid':self.db.scalar('SELECT COALESCE(MAX(rowid),0) FROM ai_org_review_events'),
            'timing_scope':'review_after_generation_not_total_organization_time','finished_at':None,
            'kind':'human_formative_pilot' if self.db.scalar("SELECT COUNT(*) FROM ai_org_calls WHERE origin='real_provider'") else 'fixture_feedback_test'}
        self.db.set_setting('s6.experience.v1',canonical(data));return data

    def finish_experience(self,rating,note=''):
        raw=self.db.get_setting('s6.experience.v1',None)
        if not raw:raise ValueError('experience_not_started')
        data=json.loads(raw)
        if data['finished_at']:return data
        if type(rating) is not int or not 1<=rating<=5 or not isinstance(note,str) or len(note)>2000:raise ValueError('invalid_experience_feedback')
        events=self.db.query("SELECT * FROM ai_org_review_events WHERE rowid>? AND actor=? AND decision IN ('accepted','modified_accepted','rejected')",(data['start_rowid'],data['participant']))
        valid=[]
        for event in events:
            row=self.workflow.suggestions._row(event['suggestion_id'])
            if self.workflow.suggestions._valid(row):valid.append(event)
        counts={k:sum(e['decision']==k for e in valid) for k in ('accepted','modified_accepted','rejected')}
        data.update(finished_at=now(),rating_1_to_5=rating,note=note,valid_reviewed=len(valid),counts=counts,
            rates={k:v/len(valid) if valid else None for k,v in counts.items()},excluded_reviews=len(events)-len(valid),
            source_validity_basis='current_verified_sources_at_feedback_time',manual_comparison=None,ordinary_chat_comparison=None)
        data['review_elapsed_seconds']=(datetime.fromisoformat(data['finished_at'])-datetime.fromisoformat(data['started_at'])).total_seconds()
        self.db.set_setting('s6.experience.v1',canonical(data));return data


def archive_review(pilot,target):
    """Copy only owned synthetic assets. Never moves originals or reissues calls."""
    import shutil,sqlite3
    target=Path(target).resolve()
    if target.exists() or target==pilot.root or not pilot.state() or pilot.state()['state']!='finished':raise ValueError('fresh_finished_pilot_archive_required')
    target.mkdir(parents=True);(target/'data/uploads').mkdir(parents=True)
    for doc in pilot.spec['documents']:
        source=pilot.root/'data/uploads'/doc['filename']
        if hashlib.sha256(source.read_bytes()).hexdigest()!=doc['file_hash']:raise ValueError('source_changed_before_archive')
        shutil.copyfile(source,target/'data/uploads'/doc['filename'])
    source=sqlite3.connect(pilot.db.path.as_uri()+'?mode=ro',uri=True);copy=sqlite3.connect(target/'data/pilot.db')
    try:
        source.backup(copy)
        for doc in pilot.spec['documents']:copy.execute('UPDATE documents SET stored_path=? WHERE id=?',(str(target/'data/uploads'/doc['filename']),doc['id']))
        copy.commit()
    finally:copy.close();source.close()
    spec={**pilot.spec,'root':str(target),'archived_from':str(pilot.root),'read_only_archive':True}
    spec['spec_hash']=text_hash(canonical({k:v for k,v in spec.items() if k!='spec_hash'}))
    (target/'pilot_spec.json').write_text(json.dumps(spec,ensure_ascii=False,indent=2),encoding='utf8')
    return target
