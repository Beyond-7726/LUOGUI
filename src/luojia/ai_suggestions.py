"""S2 deterministic suggestions and atomic review. No model calls, UI or indexes."""
import json
import threading
from contextlib import contextmanager
from uuid import uuid4

from luojia.ai_task_store import AITaskStore, TaskError, canonical, now
from luojia.ingestion_ai import ProviderResponse, validate_analysis
from luojia.organization import OrganizationRepository, _name
from luojia.sources import text_hash


class SuggestionError(ValueError):
    pass


ORIGIN_PROVENANCE={'mock':'mock_ai_suggestion','http_fixture':'http_fixture_ai_suggestion','real_provider':'real_ai_suggestion'}


SCHEMA = (
    """CREATE TABLE IF NOT EXISTS ai_org_suggestions(
        suggestion_id TEXT PRIMARY KEY,task_id TEXT NOT NULL REFERENCES ai_org_tasks(task_id) ON DELETE CASCADE,
        slot INTEGER NOT NULL, document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
        document_hash TEXT NOT NULL,kind TEXT NOT NULL,payload TEXT NOT NULL,reason TEXT NOT NULL,
        evidence TEXT NOT NULL,context TEXT NOT NULL,provenance TEXT NOT NULL,
        generated_at TEXT NOT NULL,status TEXT NOT NULL CHECK(status IN
        ('pending','accepted','modified_accepted','rejected','expired')),
        validity TEXT NOT NULL CHECK(validity IN ('current','expired')), review_context TEXT, UNIQUE(task_id,slot))""",
    "CREATE INDEX IF NOT EXISTS ai_org_suggestion_doc ON ai_org_suggestions(document_id,status)",
    """CREATE TABLE IF NOT EXISTS ai_org_review_requests(
        request_key TEXT PRIMARY KEY,digest TEXT NOT NULL,result TEXT NOT NULL,created_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS ai_org_review_events(
        event_id TEXT PRIMARY KEY,suggestion_id TEXT NOT NULL,request_key TEXT NOT NULL,
        decision TEXT NOT NULL,edited_payload TEXT,operations TEXT NOT NULL,actor TEXT NOT NULL,created_at TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS ai_org_review_suggestion ON ai_org_review_events(suggestion_id,created_at)",
    """CREATE TABLE IF NOT EXISTS ai_org_regenerations(
        parent_id TEXT NOT NULL,task_id TEXT NOT NULL,created_at TEXT NOT NULL,PRIMARY KEY(parent_id,task_id))""",
    """CREATE TRIGGER IF NOT EXISTS ai_org_suggestion_original_immutable
        BEFORE UPDATE OF suggestion_id,task_id,slot,document_id,document_hash,kind,payload,reason,evidence,context,provenance,generated_at
        ON ai_org_suggestions BEGIN SELECT RAISE(ABORT,'immutable original suggestion'); END""",
    """CREATE TRIGGER IF NOT EXISTS ai_org_review_event_immutable BEFORE UPDATE ON ai_org_review_events
        BEGIN SELECT RAISE(ABORT,'immutable review event'); END""",
)


class SuggestionService:
    KINDS = {'overview','topic','keyword','knowledge_point','structure','tag','folder'}

    def __init__(self, db):
        self.db, self.tasks, self.org = db, AITaskStore(db), OrganizationRepository(db)
        self._snapshots=threading.local()

    @contextmanager
    def display_snapshot(self):
        """One UI listing only; acceptance never uses this cache."""
        previous=getattr(self._snapshots,'current',None);self._snapshots.current={}
        try:yield
        finally:self._snapshots.current=previous

    def install(self):
        with self.tasks.transaction() as conn:
            if self.db.get_setting('ai_suggestion_schema_version') not in ('','1'):
                raise SuggestionError('unsupported_schema_version')
            for statement in SCHEMA: conn.execute(statement)
            conn.execute("INSERT OR IGNORE INTO app_settings VALUES('ai_suggestion_schema_version','1',?)", (now(),))

    def _analysis(self, task_id):
        cache=getattr(self._snapshots,'current',None)
        if cache is not None and task_id in cache:return cache[task_id]
        task = self.tasks.task(task_id)
        if task['state'] != 'completed': raise SuggestionError('task_not_completed')
        call = self.db.query_one('SELECT origin FROM ai_org_calls WHERE task_id=?', (task_id,))
        if not call or call[0] not in ORIGIN_PROVENANCE: raise SuggestionError('unsupported_task_origin')
        data = json.loads(task['result_json'])
        request = self.tasks.request(task_id)
        analysis=validate_analysis(ProviderResponse(data['text']), request)
        if call[0] in ('http_fixture','real_provider'):
            from dataclasses import replace
            from luojia.organization_protocol import validate_proposals
            context=json.loads(task['request_json']).get('organization_context')
            if not context or data.get('observation_kind')!=call[0]:raise SuggestionError('organization_protocol_required')
            if call[0]=='real_provider' and not json.loads(task['request_json']).get('dispatch_plan_hash'):
                raise SuggestionError('approved_dispatch_plan_required')
            validate_proposals(data.get('proposals'),analysis,context,allow_new_folders=request.prompt_version in ('s6-organization-prompt-v7','s6-organization-prompt-v8','s6-organization-prompt-v9','s6-organization-prompt-v10'))
            analysis=replace(analysis,annotations={k:[{**item,'provenance':ORIGIN_PROVENANCE[call[0]]} for item in items] for k,items in analysis.annotations.items()})
        if cache is not None:cache[task_id]=(task,analysis)
        return task, analysis

    def _payload(self, kind, payload):
        if type(payload) is not dict: raise SuggestionError('invalid_payload')
        if kind == 'tag':
            if set(payload) == {'name'}:
                name, _ = _name(payload['name'])
                return {'name': name}
            if set(payload) == {'tag_id'} and type(payload['tag_id']) is int and payload['tag_id'] > 0:
                self.org._require('pkm_tags', payload['tag_id'])
                return payload
        elif kind == 'folder':
            if set(payload) == {'folder_id'} and type(payload['folder_id']) is int and payload['folder_id'] > 0:
                self.org._require('pkm_folders', payload['folder_id'])
                return payload
        elif kind in self.KINDS and set(payload) == {'text'}:
            if isinstance(payload['text'], str) and 0 < len(payload['text'].strip()) <= 2000:
                return payload
        if kind=='folder' and set(payload)=={'name','parent_id'}:
            name,_=_name(payload['name']);parent=payload['parent_id']
            if parent is not None:
                if type(parent) is not int:raise SuggestionError('invalid_folder_parent')
                self.org._require('pkm_folders',parent)
            return {'name':name,'parent_id':parent}
        raise SuggestionError('invalid_payload')

    def _target(self, kind, payload, course_id=None):
        if kind == 'folder' and 'name' in payload:
            name,key=_name(payload['name']);parent=payload['parent_id']
            from luojia.space_folders import SpaceFolders
            if SpaceFolders(self.db).available() and course_id is not None:
                exists=self.db.scalar('SELECT 1 FROM pkm_folders WHERE name_key=? AND parent_id IS ? AND course_id=?',(key,parent,course_id),None)
            else:exists=self.db.scalar('SELECT 1 FROM pkm_folders WHERE name_key=? AND parent_id IS ?',(key,parent),None)
            if exists:raise SuggestionError('new_folder_candidate_already_exists')
            return {'absent_name':key,'parent':self._target('folder',{'folder_id':parent}) if parent is not None else None}
        if kind == 'folder':
            # Include ancestors so renaming or moving any ancestor invalidates the target path.
            result, identifier, seen = [], payload['folder_id'], set()
            while identifier is not None:
                if identifier in seen: raise SuggestionError('folder_cycle')
                seen.add(identifier)
                row = self.org._require('pkm_folders', identifier)
                result.append(row); identifier = row['parent_id']
            return result
        if kind == 'tag':
            if 'tag_id' in payload:
                return self.org._require('pkm_tags', payload['tag_id'])
            _, key = _name(payload['name'])
            row = self.db.query_one('SELECT * FROM pkm_tags WHERE name_key=?', (key,))
            if row: raise SuggestionError('new_tag_candidate_already_exists')
            return {'absent_name_key': key}
        return None

    @contextmanager
    def _existing_connection(self, conn):
        self.org._check_connection(conn)
        yield conn

    def import_mock(self, task_id, proposals, *, _conn=None):
        """Deterministic test/provider boundary. These are explicitly simulated suggestions."""
        if self.db.scalar('SELECT origin FROM ai_org_calls WHERE task_id=?',(task_id,),None)!='mock':
            raise SuggestionError('S2_requires_explicit_mock_task')
        return self._import_proposals(task_id,proposals,_conn=_conn)

    def import_verified(self,task_id):
        """Only stored, validated non-Mock output. No caller-supplied AI prose."""
        with self.tasks.transaction() as conn:
            if self.db.scalar('SELECT origin FROM ai_org_calls WHERE task_id=?',(task_id,),None) not in ('http_fixture','real_provider'):
                raise SuggestionError('verified_fixture_task_required')
            task,_=self._analysis(task_id)
            if not self.db.scalar('SELECT COUNT(*) FROM ai_org_suggestions WHERE task_id=?',(task_id,)):
                self.tasks.request(task_id,check_context=True)
            return self._import_proposals(task_id,json.loads(task['result_json'])['proposals'],_conn=conn)

    def _import_proposals(self,task_id,proposals,*,_conn=None):
        if not isinstance(proposals, list) or not 0 < len(proposals) <= 100:
            raise SuggestionError('invalid_proposal_count')
        with (self.tasks.transaction() if _conn is None else self._existing_connection(_conn)) as conn:
            task, analysis = self._analysis(task_id)
            segments = {s.segment_id: s for s in analysis.segments}
            result = []
            for slot, item in enumerate(proposals):
                if type(item) is not dict or set(item) != {'kind','payload','reason','evidence_ids'}:
                    raise SuggestionError('invalid_proposal')
                kind, refs, reason = item['kind'], item['evidence_ids'], item['reason']
                if kind not in self.KINDS or not isinstance(reason,str) or not 0 < len(reason.strip()) <= 2000:
                    raise SuggestionError('invalid_kind_or_reason')
                payload = self._payload(kind, item['payload'])
                if not isinstance(refs,list) or not refs or len(refs)>100 or any(not isinstance(i,str) or i not in segments for i in refs):
                    raise SuggestionError('invalid_evidence')
                evidence = canonical({'segment_ids': refs})
                old = conn.execute('SELECT * FROM ai_org_suggestions WHERE task_id=? AND slot=?', (task_id,slot)).fetchone()
                if old:
                    if (old['kind'],old['payload'],old['reason'],old['evidence']) != (kind,canonical(payload),reason,evidence):
                        raise SuggestionError('generation_slot_conflict')
                    result.append(old['suggestion_id']); continue
                context = canonical({'document': self.org.document_state(task['document_id']), 'target': self._target(kind,payload,self.org.document_state(task['document_id'])['course_id'])})
                identifier = uuid4().hex
                conn.execute("INSERT INTO ai_org_suggestions VALUES(?,?,?,?,?,?,?,?,?,?,?,?, 'pending','current',NULL)",
                    (identifier,task_id,slot,task['document_id'],task['document_hash'],kind,canonical(payload),reason,evidence,context,
                     ORIGIN_PROVENANCE[self.db.scalar('SELECT origin FROM ai_org_calls WHERE task_id=?',(task_id,))],now()))
                result.append(identifier)
            return result

    def _row(self, identifier):
        row = self.db.query_one('SELECT * FROM ai_org_suggestions WHERE suggestion_id=?', (identifier,))
        if row is None: raise SuggestionError('suggestion_missing')
        return dict(row)

    def _valid(self, row):
        try:
            task, analysis = self._analysis(row['task_id'])
            origin=self.db.scalar('SELECT origin FROM ai_org_calls WHERE task_id=?',(row['task_id'],))
            if row['provenance']!=ORIGIN_PROVENANCE.get(origin):return False
            refs = json.loads(row['evidence'])['segment_ids']
            context, payload = json.loads(row['context']), json.loads(row['payload'])
            if row['status'] in ('accepted','modified_accepted'):
                reviewed = json.loads(row['review_context'])
                return ((task['document_id'],task['document_hash']) == (row['document_id'],row['document_hash'])
                    and bool(refs) and all(i in {s.segment_id for s in analysis.segments} for i in refs)
                    and reviewed['target'] == self._target(row['kind'],reviewed['payload']))
            return ((task['document_id'],task['document_hash']) == (row['document_id'],row['document_hash'])
                and bool(refs) and all(i in {s.segment_id for s in analysis.segments} for i in refs)
                and context['document'] == self.org.document_state(row['document_id'])
                and context['target'] == self._target(row['kind'],payload,self.org.document_state(row['document_id'])['course_id']))
        except (ValueError,TypeError,KeyError): return False

    def _event(self, conn, row, key, decision, payload, operations, actor):
        conn.execute('INSERT INTO ai_org_review_events VALUES(?,?,?,?,?,?,?,?)',
            (uuid4().hex,row['suggestion_id'],key,decision,canonical(payload) if payload is not None else None,
             canonical(operations),actor,now()))

    def get(self, identifier):
        with self.tasks.transaction() as conn:
            row = self._row(identifier)
            valid = self._valid(row)
            if not valid and row['validity'] == 'current':
                conn.execute("UPDATE ai_org_suggestions SET validity='expired',status=CASE WHEN status='pending' THEN 'expired' ELSE status END WHERE suggestion_id=?", (identifier,))
                self._event(conn,row,'expire:'+uuid4().hex,'expired',None,[],'system')
                row = self._row(identifier)
            row['evidence_valid'] = valid
            row['direct_evidence'] = False
            task = self.tasks.task(row['task_id'])
            grant = self.tasks._grant(task['grant_id'],active=False)
            request = json.loads(task['request_json'])
            row['generation_info'] = {'provider':grant['approval']['provider'],'model':grant['approval']['model'],
                'prompt_version':request['prompt_version'],'task_finished_at':task['finished_at'],
                'origin':self.db.scalar('SELECT origin FROM ai_org_calls WHERE task_id=?',(row['task_id'],))}
            row['organization_applied'] = None
            if row['review_context'] and row['kind'] in ('tag','folder'):
                payload = json.loads(row['review_context'])['payload']
                current = self.org.document_state(row['document_id'])
                row['organization_applied'] = (payload['tag_id'] in current['tag_ids'] if row['kind']=='tag'
                    else payload['folder_id']==current['folder_id'])
            # Never expose a source excerpt as valid after invalidation.
            row['verified_spans'] = []
            if valid:
                from dataclasses import asdict
                _, analysis = self._analysis(row['task_id'])
                refs = json.loads(row['evidence'])['segment_ids']
                row['verified_spans'] = [asdict(span) for s in analysis.segments if s.segment_id in refs for span in s.spans]
            return row

    def review(self, *, request_key, actor, actions, _before_apply=None):
        """Entire batch, organization logs and review events share ONE transaction."""
        if not isinstance(request_key,str) or not 0 < len(request_key)<=200 or not isinstance(actor,str) or not actor.strip():
            raise SuggestionError('review_identity_required')
        if not isinstance(actions,list) or not 0 < len(actions)<=100: raise SuggestionError('invalid_batch')
        digest = text_hash(canonical({'actor':actor,'actions':actions}))
        with self.tasks.transaction() as conn:
            prior = conn.execute('SELECT * FROM ai_org_review_requests WHERE request_key=?',(request_key,)).fetchone()
            if prior:
                if prior['digest'] != digest: raise SuggestionError('review_idempotency_conflict')
                return json.loads(prior['result'])
            if _before_apply is not None:_before_apply()
            prepared, seen, moving = [],set(),set()
            # Validate the whole user preview before applying any of its changes.
            for action in actions:
                if type(action) is not dict or not {'suggestion_id','decision'} <= set(action) or set(action)-{'suggestion_id','decision','payload','confirm_move'}:
                    raise SuggestionError('invalid_action')
                row = self._row(action['suggestion_id'])
                if row['suggestion_id'] in seen: raise SuggestionError('duplicate_suggestion')
                seen.add(row['suggestion_id'])
                decision = action['decision']
                if decision not in ('accept','modify_accept','reject') or row['status'] != 'pending':
                    raise SuggestionError('already_reviewed_or_invalid_decision')
                payload = json.loads(row['payload'])
                if decision != 'reject':
                    if row['validity'] != 'current' or not self._valid(row): raise SuggestionError('suggestion_expired_refresh_required')
                    if decision == 'modify_accept':
                        payload = self._payload(row['kind'],action.get('payload'))
                        self._target(row['kind'],payload,self.org.document_state(row['document_id'])['course_id'])
                    elif 'payload' in action: raise SuggestionError('edited_payload_requires_modify_accept')
                    if row['kind']=='folder':
                        if row['document_id'] in moving: raise SuggestionError('conflicting_folder_batch')
                        moving.add(row['document_id'])
                        current = self.org.document_state(row['document_id'])['folder_id']
                        if current is not None and current != payload.get('folder_id') and action.get('confirm_move') is not True:
                            raise SuggestionError('explicit_move_confirmation_required')
                prepared.append((row,decision,payload))
            result = []
            for row,decision,payload in prepared:
                operations = []
                effective = payload
                if decision != 'reject':
                    if row['kind']=='tag':
                        if 'tag_id' in payload: tag_id = payload['tag_id']
                        else:
                            # Multiple approved suggestions may propose the same new tag.
                            _, key = _name(payload['name'])
                            existing = conn.execute('SELECT id FROM pkm_tags WHERE name_key=?',(key,)).fetchone()
                            if existing: tag_id = existing[0]
                            else:
                                tag_id, created = self.org.create_tag_on_connection(conn,payload['name'])
                                if created: operations.append(created)
                        changed = self.org.edit_documents_on_connection(conn,[row['document_id']],add_tags=[tag_id])
                        effective = {'tag_id':tag_id}
                        if changed: operations.append(changed)
                    elif row['kind']=='folder':
                        if 'name' in payload:
                            _,key=_name(payload['name'])
                            from luojia.space_folders import SpaceFolders
                            owner=self.org.document_state(row['document_id'])['course_id'] if SpaceFolders(self.db).available() else None
                            existing=conn.execute('SELECT id FROM pkm_folders WHERE name_key=? AND parent_id IS ?'+(' AND course_id=?' if owner is not None else ''),(key,payload['parent_id'],owner) if owner is not None else (key,payload['parent_id'])).fetchone()
                            if existing:folder_id=existing[0]
                            else:
                                folder_id,created=self.org.create_folder_on_connection(conn,payload['name'],payload['parent_id'],course_id=owner);operations.append(created)
                            effective={'folder_id':folder_id}
                        changed = self.org.edit_documents_on_connection(conn,[row['document_id']],move=True,folder_id=effective['folder_id'])
                        if changed: operations.append(changed)
                status = {'accept':'accepted','modify_accept':'modified_accepted','reject':'rejected'}[decision]
                conn.execute('UPDATE ai_org_suggestions SET status=? WHERE suggestion_id=?',(status,row['suggestion_id']))
                if decision != 'reject':
                    conn.execute('UPDATE ai_org_suggestions SET review_context=? WHERE suggestion_id=?',
                        (canonical({'payload':effective,'target':self._target(row['kind'],effective)}),row['suggestion_id']))
                self._event(conn,row,request_key,status,payload if decision=='modify_accept' else None,operations,actor)
                result.append({'suggestion_id':row['suggestion_id'],'status':status,'operations':operations})
            # Recheck actual source bytes after organization writes as well. SQLite
            # cannot lock external editors, but detected changes roll back the batch.
            for task_id in {r['task_id'] for r,d,p in prepared if d!='reject'}:
                self._analysis(task_id)
            conn.execute('INSERT INTO ai_org_review_requests VALUES(?,?,?,?)',(request_key,digest,canonical(result),now()))
            return result

    def regenerate(self, parent_id, new_task_id, proposals):
        parent = self._row(parent_id)
        task = self.tasks.task(new_task_id)
        if task['document_id'] != parent['document_id'] or new_task_id == parent['task_id']:
            raise SuggestionError('regeneration_requires_new_task_same_document')
        with self.tasks.transaction() as conn:
            result = self.import_mock(new_task_id,proposals,_conn=conn)
            conn.execute('INSERT OR IGNORE INTO ai_org_regenerations VALUES(?,?,?)',(parent_id,new_task_id,now()))
        return result
