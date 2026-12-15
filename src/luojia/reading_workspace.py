"""Bounded question sessions for the simple reading page."""
import hashlib
import json
from luojia.chat_store import ChatStore
from luojia.scoped_workspace import new_scoped_chat,session_scope,is_local_text_chat
from luojia.retrieval import CourseScope,SCOPE_SUBSET
from luojia.local_text import LocalText,LocalTextRetriever
from luojia.rag import RagPipeline,RagError


def model_binding(config):
    return hashlib.sha256(json.dumps([config.id,config.updated_at,config.base_url,config.model_id,config.protocol,config.secret_ref,config.provider_key,config.max_tokens,config.temperature],ensure_ascii=False).encode()).hexdigest()


class ReadingWorkspace:
    def __init__(self,db):self.db=db

    def new_chat(self,filters,*,expected_bindings=None):
        return new_scoped_chat(self.db,filters,retrieval='local_text',expected_bindings=expected_bindings)

    def scope(self,sid):
        session=ChatStore(self.db).sessions.get(sid)
        if session is None or not is_local_text_chat(self.db,sid):raise ValueError('资料问答记录不存在，请重新选择资料。')
        return session_scope(self.db,sid,CourseScope(mode=SCOPE_SUBSET,course_ids=session.course_ids))

    def ask(self,sid,question,*,confirmed=False,expected_model=None):
        if not confirmed:raise ValueError('请先同意发送本次问题和相关资料片段。')
        if not isinstance(question,str) or not question.strip() or len(question)>4000:raise ValueError('请输入1至4000字的问题。')
        from luojia.model_configs import LLMConfigRepository
        config=LLMConfigRepository(self.db).get_active()
        if config is None:raise ValueError('请先配置一个对话模型。')
        if expected_model!=model_binding(config):raise ValueError('对话模型配置已变化，请重新确认发送。')
        scope=self.scope(sid)
        if not scope.searchable:raise ValueError('所选资料已移除或归属有变化，请重新选择。')
        store=ChatStore(self.db);store.add_question(sid,question.strip())
        try:
            pipeline=RagPipeline(db=self.db,retriever=LocalTextRetriever(self.db))
            pipeline._resolve_llm=lambda:config
            # Each question uses only its current verified sources; prior answers
            # cannot carry content from a document subsequently removed from scope.
            answer=pipeline.answer(question.strip(),scope=scope,history=[])
            if not answer.found:answer.no_result_message='所选资料中没有找到可用于回答的原文。请使用资料中的关键词重新提问，或补充相关资料。'
            store.add_answer(sid,answer)
            return answer
        except (RagError,ValueError) as exc:
            store.add_answer(sid,None,error=str(exc));raise
