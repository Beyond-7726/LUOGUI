"""Document context only; no organization mutation or review side effects."""
from copy import deepcopy


def _remember_library(state):
    saved = deepcopy(state.get('library_return_context', {}))
    # These are plain navigation state, not temporary widget values. Removing
    # them means the user closed the document; don't resurrect an old detail.
    for key in ('pkm_view','pkm_preview'):
        if key not in state:saved.pop(key,None)
    keys = {'pkm_query','pkm_scope','pkm_filter_tags','pkm_type','pkm_course',
            'pkm_descendants','pkm_page','pkm_view','pkm_preview','pkm_selection_context'}
    saved.update(deepcopy({k:v for k,v in state.items() if k in keys or k.startswith(('pkm_select_', 'pkm_choose_'))}))
    state['library_return_context'] = saved


def show_suggestions(state, document_id):
    if type(document_id) is not int or document_id <= 0:
        raise ValueError('positive_document_id_required')
    _remember_library(state)
    state['aic_doc'] = document_id
    state.pop('aic_detail', None)
    state['page'] = 'suggestions'


def show_original(state, document_id):
    if type(document_id) is not int or document_id <= 0:
        raise ValueError('positive_document_id_required')
    for key, value in state.get('library_return_context', {}).items():
        state[key] = deepcopy(value)
    for key in ('pkm_import_open','kb_course_browser','kb_course_id'):state.pop(key,None)
    state['pkm_view'] = document_id
    state['pkm_preview'] = document_id
    state['page'] = 'organization'


def show_status(state, document_id):
    if type(document_id) is not int or document_id <= 0:
        raise ValueError('positive_document_id_required')
    _remember_library(state)
    state['health_doc'] = document_id
    state['page'] = 'library_status'


def show_content_search(state):
    _remember_library(state)
    state.pop('ls_restrict_documents',None);state.pop('ls_document_ids',None)
    scope=state.get('pkm_scope',-1)
    state['library_search_filters'] = dict(query=state.get('pkm_query',''),
        folder_id=scope if scope>0 else None,unfiled=scope==0,
        tag_ids=list(state.get('pkm_filter_tags',[])),file_type=state.get('pkm_type',''),
        course_id=state.get('pkm_course') or None,include_descendants=state.get('pkm_descendants',True))
    state.pop('library_search_result',None)
    state['page']='library_search'


def show_course_chat(state, db, document_id):
    from luojia.chat_store import ChatStore
    if type(document_id) is not int or document_id<=0:raise ValueError('positive_document_id_required')
    row=db.query_one('SELECT id,course_id FROM documents WHERE id=?',(document_id,))
    if row is None:raise ValueError('资料已不存在，请刷新。')
    _remember_library(state)
    session=ChatStore(db).new_session([row['course_id']])
    origins=dict(state.get('library_chat_origins',{}))
    origins[session.id]=dict(document_id=document_id,return_context=deepcopy(state.get('library_return_context',{})))
    while len(origins)>50:origins.pop(next(iter(origins)))
    state['library_chat_origins']=origins
    state['chat_session_id']=session.id
    state['page']='chat'


def chat_origin(state, db, session_id):
    entry=state.get('library_chat_origins',{}).get(session_id)
    if not entry:return None
    identifier=entry['document_id']
    row=db.query_one('SELECT id,filename FROM documents WHERE id=?',(identifier,))
    return {**dict(row),'return_context':deepcopy(entry['return_context'])} if row else None


def return_to_library(state):
    for key,value in state.get('library_return_context',{}).items():
        state[key]=deepcopy(value)
    for key in ('pkm_import_open','kb_course_browser','kb_course_id'):state.pop(key,None)
    state['page']='organization'


def show_library_folder(state,db,folder_id,*,document_ids=None):
    """Open a completed folder in its knowledge base; mixed libraries use all-files."""
    if type(folder_id) is not int or folder_id<=0:raise ValueError('文件夹无效。')
    params=[folder_id];where='o.folder_id=?'
    if document_ids is not None:
        if not isinstance(document_ids,(list,tuple)) or len(document_ids)>500 or any(type(i) is not int or i<=0 for i in document_ids):raise ValueError('资料范围无效。')
        ids=list(dict.fromkeys(document_ids))
        where+=' AND d.id IN ('+(','.join('?' for _ in ids) if ids else 'NULL')+')';params.extend(ids)
    courses=[r[0] for r in db.query('SELECT DISTINCT d.course_id FROM documents d JOIN pkm_document_organization o ON o.document_id=d.id WHERE '+where,params)]
    for key in ('pkm_view','pkm_preview','pkm_import_open','kb_course_browser'):state.pop(key,None)
    if len(courses)==1:
        state['kb_course_id']=courses[0];state['kb_folder_'+str(courses[0])]=folder_id;state['page']='kb'
        saved=dict(state.get('kb_selected_folders',{}));saved[courses[0]]=folder_id;state['kb_selected_folders']=saved
    else:
        for key,value in dict(pkm_scope=folder_id,pkm_course=0,pkm_query='',pkm_filter_tags=[],pkm_type='',pkm_descendants=True,pkm_page=1).items():state[key]=value
        _remember_library(state);state['page']='organization'


def show_ai_organization(state,document_ids):
    if type(document_ids) not in (list,tuple) or not 1<=len(document_ids)<=50 or any(type(i) is not int or i<=0 for i in document_ids):raise ValueError('请选择1至50份有效资料。')
    _remember_library(state)
    for key in ('daily_resume','daily_retry_source','daily_retry_notice','daily_preview'):
        state.pop(key,None)
    state['daily_handoff']=list(dict.fromkeys(document_ids))
    state['daily_tab_target']='开始整理'
    state['page']='suggestions'


def show_reading(state,*,folder_id=None,document_ids=None,filters=None):
    if folder_id is not None and (type(folder_id) is not int or folder_id<=0):raise ValueError('文件夹无效。')
    if document_ids is not None and (not isinstance(document_ids,(list,tuple)) or not 1<=len(document_ids)<=50 or any(type(i) is not int or i<=0 for i in document_ids)):raise ValueError('请选择1至50份资料。')
    _remember_library(state)
    scope=deepcopy(filters or {})
    if folder_id is not None:scope.update(folder_id=folder_id,include_descendants=True)
    if document_ids is not None:scope['document_ids']=list(dict.fromkeys(document_ids))
    state['reading_filters']=scope
    for key in list(state):
        if key.startswith('reading_') and key!='reading_filters':state.pop(key,None)
    state['page']='reading'
