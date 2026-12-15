"""Local, source-bound quizzes for completed study runs."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re

from . import curriculum
from .service import LearningService, _now


def _practice_questions(result):
    """Only use concepts with a traceable source in this analysis."""
    from luojia.domains.learning.practice import PracticeItem, KIND_BLANK, cloze_items
    quotes = {c['ref']: c['quote'] for c in result.get('citations', [])}
    seen = set()
    concepts = result.get('concepts') or []
    if not concepts:
        # Thin slides sometimes have a definition but no model-generated glossary.
        concepts = []
        for ref, quote in quotes.items():
            match = re.match(r'([一-鿿a-zA-Z0-9/]{2,14}?)(?:是指|指的是|是|负责|：|:)(.{4,})', quote.strip())
            if match:
                concepts.append(dict(term=match[1], definition=quote, refs=[ref]))
    for concept in concepts:
        term = concept['term'].strip()
        refs = [ref for ref in concept['refs'] if quotes.get(ref)]
        if not refs or not term or term.casefold() in seen:
            continue
        blanks = cloze_items([(term, quotes[r], None) for r in refs], limit=1)
        if blanks:
            stem = blanks[0].stem.replace(term, '____')
        else:
            clue = concept['definition'].replace(term, '____').strip()
            if not clue.replace('____', '').strip():
                continue
            stem = '根据定义写出概念 · ' + clue
        if term.casefold() in stem.casefold() or not stem.replace('填空：','').replace('____','').strip(' 。.'):
            continue
        seen.add(term.casefold())
        yield PracticeItem(len(seen), KIND_BLANK, stem, (), term, concept['definition'], term), refs



def choices(questions, item):
    pool = [q.answer for q, _ in questions if q.answer != item.answer and q.answer not in item.stem]
    if len(pool) < 2:
        return []
    rank = lambda text: hashlib.sha256((item.stem + text).encode()).digest()
    return sorted([item.answer] + sorted(pool, key=rank)[:3], key=rank)


class StudyPractice:
    def __init__(self, service, cid, run_id):
        self.service = service
        self.db = service.db
        self.cid = cid
        run = service.get(run_id)
        self.plan = run['plan']
        if run['state'] != 'completed' or self.plan['course_id'] != cid:
            raise ValueError('该分析不在当前空间或尚未完成。')
        self._check_scope()
        self.ref = 'study:v1:' + run_id
        self.result = service.excerpt_guide(run) if run['result'].get('insufficient') else run['result']
        self.run_id = run_id
        self.is_paper = self.plan['prompt_version']=='exam-v1'
        if self.is_paper:
            from .practice import build_items
            self.questions = [(item, [str(item.ordinal)]) for item in build_items(self.result['items'])]
        else:
            self.questions = list(_practice_questions(self.result))
        self.progress = {}
        self.version = 0
        rows = self.db.query("""SELECT i.ordinal, i.answer, i.stem, a.id, a.is_correct, a.created_at, a.user_answer
          FROM practice_sets s JOIN practice_items i ON i.set_id=s.id
          JOIN practice_attempts a ON a.item_id=i.id
          WHERE s.course_id=? AND s.source_ref=? ORDER BY a.id""", (cid, self.ref))
        for row in rows:
            n = row['ordinal']
            self.version = row['id']
            self._verify(n, row)
            entry = self.progress.setdefault(n, dict(history=[]))
            entry['history'].append(bool(row['is_correct']))
            entry['given'] = row['user_answer']
            entry['last'] = datetime.fromisoformat(row['created_at'])
        for n, entry in self.progress.items():
            mastery = curriculum.mastery(self.questions[n-1][0].concept, entry['history'])
            days = curriculum.review_interval_days(streak=mastery.streak, score=mastery.score)
            entry.update(score=mastery.score, due=entry['last']+timedelta(days=days))

    def _verify(self, n, row):
        if not 1 <= n <= len(self.questions):
            raise ValueError('练习版本有变化，请重新分析。')
        item = self.questions[n-1][0]
        if (item.answer, item.stem) != (row['answer'], row['stem']):
            raise ValueError('练习版本有变化，请重新分析。')

    def _check_scope(self):
        if self.plan.get('prompt_version')=='exam-v1':
            if not self.db.scalar('SELECT 1 FROM courses WHERE id=?',(self.cid,)):
                raise ValueError('试卷所属空间已移除。')
        self.service._check_documents([d['id'] for d in self.plan['documents']],self.cid,allow_empty=True)

    def select(self, mode):
        now = datetime.now(timezone.utc)
        def include(n):
            entry = self.progress.get(n)
            if mode == '未做': return entry is None
            if mode == '错题': return entry and not entry['history'][-1]
            if mode == '到期复习': return entry and entry['due'] <= now
            return True
        return [(q, refs) for q, refs in self.questions if include(q.ordinal)]

    def submit(self, answers, *, marks=None):
        """One atomic submission. Empty answers remain unattempted."""
        answers = {n: a.strip() for n,a in answers.items() if a and a.strip()}
        if not answers or any(type(n) is not int or not 1 <= n <= len(self.questions) for n in answers):
            raise ValueError('请至少作答一道题。')
        marks = marks or {}
        for n, response in answers.items():
            item = self.questions[n-1][0]
            if item.kind == 'short' and type(marks.get(n)) is not bool:
                raise ValueError('请核对每道主观题后再保存。')
            if item.options:
                valid = 'ABCDEF'[:len(item.options)]
                if (not all(c in valid for c in response) or len(set(response)) != len(response)
                        or (item.kind=='single' and len(response)!=1)):
                    raise ValueError('请检查选项。')
        learner = LearningService(self.db)
        verdicts = {}
        with self.db.transaction() as conn:
            conn.execute('BEGIN IMMEDIATE')
            self._check_scope()
            args = (self.cid, self.ref)
            latest = self.db.scalar("""SELECT COALESCE(MAX(a.id),0) FROM practice_sets s
                JOIN practice_items i ON i.set_id=s.id JOIN practice_attempts a ON a.item_id=i.id
                WHERE s.course_id=? AND s.source_ref=?""", args)
            if latest != self.version:
                raise ValueError('答题进度已更新，请刷新后再练。')
            sid = self.db.scalar('SELECT id FROM practice_sets WHERE course_id=? AND source_ref=?', args)
            if not sid:
                sid = conn.execute("""INSERT INTO practice_sets(course_id,source_ref,title,created_at)
                    VALUES (?,?,?,?)""", (*args, self.plan['title'], _now())).lastrowid
            for n, answer in answers.items():
                item = self.questions[n-1][0]
                conn.execute("""INSERT INTO practice_items(set_id,ordinal,kind,stem,answer,explanation,concept,options_json)
                    VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(set_id,ordinal) DO NOTHING""",
                    (sid,n,item.kind,item.stem,item.answer,item.explanation,item.concept,json.dumps(item.options,ensure_ascii=False)))
                row = self.db.query_one('SELECT * FROM practice_items WHERE set_id=? AND ordinal=?',(sid,n))
                self._verify(n, row)
                verdicts[n] = learner._attempt_locked(conn,course_ids=[self.cid],item_id=row['id'],user_answer=answer,
                                                      self_correct=marks.get(n))
            self.saved_version = self.db.scalar('SELECT MAX(id) FROM practice_attempts')
        return verdicts
