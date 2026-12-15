"""Bounded multi-document theme discovery, reusing audited bilateral AI calls."""
from dataclasses import asdict
from decimal import Decimal,ROUND_DOWN
import asyncio,json,re,sqlite3,threading
from uuid import uuid4
from luojia.ai_task_store import now
from luojia.cloud_authorization import recent
from luojia.organization import _transaction
from luojia.pair_analysis import PairAnalysis
from luojia.saved_searches import canonical,digest
from luojia.s6_preflight import PriceSnapshot,decimal_value
from luojia.db import backup_connection


class ThemeAnalysis:
    MAX_DOCUMENTS=20
    MAX_PAIRS=20

    def __init__(self,db,*,pair=None):
        self.db=db;self.pair=pair or PairAnalysis(db);self._workers={}

    def available(self):return self.db.get_setting('theme_analysis_version')=='1'

    def enable(self,*,confirmed=False):
        if confirmed is not True:raise ValueError('请确认启用多资料主题关联。')
        self.pair.repo._require()
        if self.db.get_setting('theme_analysis_version') not in ('','1'):raise ValueError('主题关联版本不兼容。')
        if self.available():return self.db.get_setting('theme_analysis_backup')
        backup=self.db.path.parent/'backups'/('before-theme-analysis-'+uuid4().hex+'.sqlite');backup.parent.mkdir(exist_ok=True)
        if self.db.conn.in_transaction:raise ValueError('请等待数据库操作完成。')
        with backup_connection(backup) as c:self.db.conn.backup(c)
        self.pair.enable(confirmed=True)
        with _transaction(self.db) as c:
            c.execute('''CREATE TABLE IF NOT EXISTS theme_analysis_groups(seq INTEGER PRIMARY KEY AUTOINCREMENT,
                group_id TEXT UNIQUE NOT NULL,request_key TEXT UNIQUE NOT NULL,plan_json TEXT NOT NULL,plan_hash TEXT NOT NULL,
                created_at TEXT NOT NULL,state TEXT NOT NULL,runs_json TEXT)''')
            c.execute("CREATE TRIGGER IF NOT EXISTS theme_plan_immutable BEFORE UPDATE OF group_id,request_key,plan_json,plan_hash,created_at ON theme_analysis_groups BEGIN SELECT RAISE(ABORT,'immutable theme plan'); END")
            c.execute("CREATE TRIGGER IF NOT EXISTS theme_runs_immutable BEFORE UPDATE OF runs_json ON theme_analysis_groups WHEN OLD.runs_json IS NOT NULL BEGIN SELECT RAISE(ABORT,'immutable theme runs'); END")
            c.execute("CREATE TRIGGER IF NOT EXISTS theme_no_delete BEFORE DELETE ON theme_analysis_groups BEGIN SELECT RAISE(ABORT,'immutable theme history'); END")
            for k,v in [('theme_analysis_version','1'),('theme_analysis_backup',str(backup))]:c.execute('INSERT OR REPLACE INTO app_settings VALUES(?,?,?)',(k,v,now()))
        return str(backup)

    def _require(self):
        if not self.available():raise ValueError('请先启用多资料主题关联。')

    def discover(self,document_ids,theme,*,automatic=False):
        self._require()
        if type(document_ids) is not list or not (2 if automatic else 3)<=len(document_ids)<=(500 if automatic else self.MAX_DOCUMENTS) or any(type(i) is not int or i<=0 for i in document_ids) or len(set(document_ids))!=len(document_ids):raise ValueError('可用资料数量不符合本次分析范围。')
        if not isinstance(theme,str) or not theme.strip() or len(theme)>200:raise ValueError('主题关键词为1至200字，以空格分开。')
        terms=list(dict.fromkeys(t for t in re.split(r'[\s,，;；、]+',theme.strip()) if t))
        if len(terms)>8 or any(len(t)>(200 if automatic else 40) for t in terms):raise ValueError('最多8个主题关键词；可选择一个概念或短句。')
        sources=[];skipped=[];catalogs={}
        for did in document_ids:
            try:
                if automatic:
                    document,blocks=self.pair.repo._source(did)
                    catalog=dict(document=document,blocks=[asdict(b) for b in blocks],truncated=False)
                else:catalog=self.pair.repo.catalog(did)
            except (ValueError,OSError):skipped.append(dict(document_id=did,reason='原文不可读或版本变化'));continue
            if automatic:catalogs[did]=catalog
            matches=[]
            for block in catalog['blocks']:
                text=block['text_snapshot'];hits=[t for t in terms if t in text]
                if not hits:continue
                first=min(text.find(t) for t in hits);start=max(0,first-300);quote=text[start:start+1500]
                inside=[t for t in terms if t in quote]
                matches.append((len(inside),block,quote,inside))
            if not matches:skipped.append(dict(document_id=did,reason='没有逐字匹配主题关键词' if automatic else '前200个段落内没有逐字匹配主题关键词'));continue
            _,b,quote,hits=max(matches,key=lambda x:x[0])
            sources.append(dict(document=catalog['document'],spec=dict(document_id=did,block_id=b['source_block_id'],quote=quote),terms=hits,truncated=catalog['truncated']))
        expanded=[]
        if automatic and len(sources)>=2:
            from luojia.concepts import extract_concepts
            expanded=[x['term'] for x in extract_concepts([dict(ref=str(x['document']['id']),excerpt=x['spec']['quote']) for x in sources],limit=12) if x['term'] not in terms]
            # Shared literal concepts extend discovery to passages which do not
            # repeat the input term. Co-occurrence is a clue, never a relation.
            for item in list(skipped):
                if item['reason']!='没有逐字匹配主题关键词':continue
                catalog=catalogs.get(item['document_id']);matches=[]
                if not catalog:continue
                for block in catalog['blocks']:
                    text=block['text_snapshot'];hits=[t for t in expanded if t in text]
                    if hits:
                        start=max(0,min(text.find(t) for t in hits)-300);quote=text[start:start+1500]
                        matches.append((len(hits),block,quote,[t for t in hits if t in quote]))
                if matches:
                    _,b,quote,hits=max(matches,key=lambda x:x[0])
                    sources.append(dict(document=catalog['document'],spec=dict(document_id=item['document_id'],block_id=b['source_block_id'],quote=quote),terms=hits,truncated=False))
                    skipped.remove(item)
            terms+=expanded
        edges=[]
        for n,left in enumerate(sources):
            for right in sources[n+1:]:
                common=[t for t in terms if t in left['terms'] and t in right['terms']]
                edges.append(dict(left=left['spec'],right=right['spec'],common_terms=common,score=len(common)*100+len(left['terms'])+len(right['terms'])))
        # Prefer coverage before filling remaining slots by shared literal terms.
        edges.sort(key=lambda e:(-e['score'],e['left']['document_id'],e['right']['document_id']))
        chosen=[];covered=set()
        for edge in edges:
            endpoints={edge['left']['document_id'],edge['right']['document_id']}
            if endpoints-covered:chosen.append(edge);covered.update(endpoints)
        for edge in edges:
            if len(chosen)>=self.MAX_PAIRS:break
            if edge not in chosen:chosen.append(edge)
        result=dict(theme=theme.strip(),document_ids=document_ids,sources=sources,skipped=skipped,pairs=chosen[:self.MAX_PAIRS],possible_pairs=len(edges),created_at=now())
        if automatic:result['expanded_terms']=expanded
        result['discovery_hash']=digest(canonical(result));return result

    def discover_course(self,course_id,theme):
        """Local, course-bound evidence selection, without a remote vector request."""
        self._require()
        if type(course_id) is not int or not self.db.scalar('SELECT COUNT(*) FROM courses WHERE id=?',(course_id,)):raise ValueError('请选择一个现有知识库。')
        rows=self.db.query('''SELECT d.id,d.filename,d.status,COUNT(c.id) AS records
            FROM documents d LEFT JOIN chunks c ON c.document_id=d.id AND c.course_id=d.course_id
            WHERE d.course_id=? GROUP BY d.id ORDER BY d.id''',(course_id,))
        eligible=[r['id'] for r in rows if r['status']=='indexed' and r['records']>0]
        skipped=[dict(document_id=r['id'],reason='尚未建立索引，未纳入本次发现') for r in rows if r['id'] not in eligible]
        scanned=eligible[:500]
        skipped += [dict(document_id=i,reason='超过本次500份资料的扫描范围，未纳入') for i in eligible[500:]]
        if len(scanned)<2:raise ValueError('当前知识库至少需要两份已建立索引的资料。')
        result=self.discover(scanned,theme,automatic=True)
        result.update(course_id=course_id,automatic=True,scope_document_ids=[r['id'] for r in rows],
                      skipped=[*skipped,*result['skipped']],retrieval='本机逐字关键词搜索；不进行云端向量检索')
        result['discovery_hash']=digest(canonical({k:v for k,v in result.items() if k!='discovery_hash'}));return result

    def prepare(self,discovery,indices,*,price,budget,price_confirmed=False):
        self._require();recent(discovery['created_at'])
        if digest(canonical({k:v for k,v in discovery.items() if k!='discovery_hash'}))!=discovery.get('discovery_hash'):raise ValueError('主题筛选内容已变化，请重新读取。')
        if type(indices) is not list or not 1<=len(indices)<=self.MAX_PAIRS or len(set(indices))!=len(indices) or any(type(i) is not int or not 0<=i<len(discovery['pairs']) for i in indices):raise ValueError('请选择1至20组待分析联系。')
        amount=decimal_value(budget)
        if not 0<amount<=100:raise ValueError('主题队列预算需大于0且不超过100元。')
        share=str((amount/len(indices)).quantize(Decimal('0.000001'),rounding=ROUND_DOWN))
        if discovery.get('automatic'):
            current=[r[0] for r in self.db.query('SELECT id FROM documents WHERE course_id=? ORDER BY id',(discovery['course_id'],))]
            if current!=discovery['scope_document_ids']:raise ValueError('知识库资料范围已变化，请重新发现。')
        plans=[self.pair.prepare(discovery['pairs'][i]['left'],discovery['pairs'][i]['right'],price=price,budget=share,price_confirmed=price_confirmed,**(dict(concept_theme=discovery['theme']) if discovery.get('automatic') else {})) for i in indices]
        plan=dict(theme=discovery['theme'],document_ids=discovery['document_ids'],discovery_hash=discovery['discovery_hash'],indices=indices,
                  plans=plans,budget=str(amount),price=asdict(price),created_at=now(),reservation=str(sum((Decimal(p['reservation']) for p in plans),Decimal(0))))
        plan['plan_hash']=digest(canonical(plan))
        if len(canonical(plan).encode('utf8'))>8*1024*1024:raise ValueError('主题分析快照超过8MiB，请减少选择。')
        return plan

    def _check_plan(self,plan):
        if digest(canonical({k:v for k,v in plan.items() if k!='plan_hash'}))!=plan.get('plan_hash'):raise ValueError('主题分析计划校验失败。')
        amount=decimal_value(plan['budget'])
        if not 0<amount<=100 or not 1<=len(plan['plans'])<=self.MAX_PAIRS or len(plan['indices'])!=len(plan['plans']):raise ValueError('主题队列范围无效。')
        if sum((decimal_value(p['budget']) for p in plan['plans']),Decimal(0))>amount:raise ValueError('分项预算超过主题总预算。')
        seen=set()
        for p in plan['plans']:
            ids=[s['document_id'] for s in p['specs']];key=tuple(sorted(ids))
            if len(set(ids))!=2 or key in seen or any(i not in plan['document_ids'] for i in ids):raise ValueError('主题资料配对范围无效。')
            seen.add(key)

    def authorize(self,plan,*,request_key,confirmed=False):
        self._require();self._check_plan(plan)
        if confirmed is not True:raise ValueError('请明确确认主题分析的发送范围与总预算。')
        if not isinstance(request_key,str) or not 1<=len(request_key)<=100:raise ValueError('请求编号无效。')
        recent(plan['created_at'])
        for p in plan['plans']:self.pair._current(p)
        with _transaction(self.db) as c:
            old=c.execute('SELECT group_id,plan_hash FROM theme_analysis_groups WHERE request_key=?',(request_key,)).fetchone()
            if old:
                if old['plan_hash']!=plan['plan_hash']:raise ValueError('同一请求的主题分析内容已变化。')
                return old['group_id']
            gid=uuid4().hex
            c.execute('INSERT INTO theme_analysis_groups(group_id,request_key,plan_json,plan_hash,created_at,state) VALUES(?,?,?,?,?,?)',(gid,request_key,canonical(plan),plan['plan_hash'],now(),'preparing'))
        runs=[]
        try:
            for n,p in enumerate(plan['plans']):
                if self.get(gid)['state']!='preparing':raise ValueError('主题队列准备已停止。')
                runs.append(self.pair.authorize(p,request_key='theme-'+gid+'-'+str(n),confirmed=True))
            with _transaction(self.db) as c:
                if c.execute("UPDATE theme_analysis_groups SET state='authorized',runs_json=? WHERE group_id=? AND state='preparing'",(canonical(runs),gid)).rowcount!=1:raise ValueError('主题队列准备已停止。')
        except Exception:
            for rid in runs:self.pair.cancel(rid)
            with _transaction(self.db) as c:c.execute("UPDATE theme_analysis_groups SET state=CASE WHEN state='cancelled' THEN state ELSE 'interrupted' END,runs_json=? WHERE group_id=? AND runs_json IS NULL",(canonical(runs),gid))
            raise
        return gid

    def get(self,gid):
        self._require();row=self.db.query_one('SELECT * FROM theme_analysis_groups WHERE group_id=?',(gid,))
        if row is None:raise ValueError('主题分析队列不存在。')
        plan=json.loads(row['plan_json']);self._check_plan(plan)
        if row['plan_hash']!=plan['plan_hash']:raise ValueError('主题计划摘要不一致。')
        runs=json.loads(row['runs_json']) if row['runs_json'] else [r[0] for r in self.db.query('SELECT run_id FROM pair_analysis_runs WHERE request_key LIKE ? ORDER BY seq',('theme-'+gid+'-%',))]
        for n,rid in enumerate(runs):
            if self.pair.get(rid)['plan_hash']!=plan['plans'][n]['plan_hash']:raise ValueError('主题任务与发送计划不一致。')
        return dict(row)|dict(plan=plan,runs=runs)

    def recent(self):
        if not self.available():return []
        return [dict(r) for r in self.db.query('SELECT group_id,created_at,state FROM theme_analysis_groups ORDER BY seq DESC LIMIT 20')]

    def running(self,gid):return bool(self._workers.get(gid) and self._workers[gid].is_alive())

    def start(self,gid):
        group=self.get(gid)
        if group['state']!='authorized' or len(group['runs'])!=len(group['plan']['plans']):raise ValueError('此主题队列已启动或未完整授权。')
        with _transaction(self.db) as c:
            if c.execute("UPDATE theme_analysis_groups SET state='running' WHERE group_id=? AND state='authorized'",(gid,)).rowcount!=1:raise ValueError('此主题队列已启动。')
        def work():
            try:asyncio.run(self._run(gid))
            finally:self.db.conn.close()
        worker=threading.Thread(target=work,name='theme-analysis',daemon=False);self._workers[gid]=worker;worker.start()

    async def _run(self,gid):
        try:
            for rid in self.get(gid)['runs']:
                if self.get(gid)['state']!='running':break
                # 一组失败不再中止整批。原先这里是 ``if result['state']!='completed':break``，
                # 结果是一组模型把引用改写了（provider_quote_not_in_sent_excerpt），
                # 剩下 18 组全被 cancel，用户只看到「1/20 组已完成」。
                # 单次超时、单次协议不合格只影响这一组，其余组照常跑。
                await self.pair.execute(rid)
            with _transaction(self.db) as c:c.execute("UPDATE theme_analysis_groups SET state='finished' WHERE group_id=? AND state='running'",(gid,))
        except Exception:
            with _transaction(self.db) as c:c.execute("UPDATE theme_analysis_groups SET state='interrupted' WHERE group_id=? AND state='running'",(gid,))
        finally:
            for rid in self.get(gid)['runs']:self.pair.cancel(rid)

    def cancel(self,gid):
        group=self.get(gid)
        with _transaction(self.db) as c:c.execute("UPDATE theme_analysis_groups SET state='cancelled' WHERE group_id=? AND state IN ('authorized','running','preparing')",(gid,))
        for rid in group['runs']:self.pair.cancel(rid)

    def wait(self,gid,timeout=20):
        if gid in self._workers:self._workers[gid].join(timeout)
        return self.get(gid)
