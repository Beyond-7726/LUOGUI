"""Bounded view of existing candidate/review/relationship data, no extra asset store."""
from luojia.pair_analysis import RELATIONSHIPS


def entries(service,group_id=None,*,course_id=None,theme=''):
    result=[];confirmed=set()
    if group_id:
        for rid in service.get(group_id)['runs']:
            run=service.pair.get(rid)
            if course_id and any(x['document']['course_id']!=course_id for x in run['plan']['sides']):continue
            for i,c in enumerate((run['result'] or {}).get('candidates',[])):
                review=service.db.query_one('SELECT * FROM pair_analysis_reviews WHERE run_id=? AND candidate_index=?',(rid,i))
                state='已确认' if review and review['decision']=='accepted' else '已拒绝' if review else '候选'
                if review and review['relation_id']:confirmed.add(review['relation_id'])
                result.append(dict(id='candidate:'+rid+':'+str(i),run_id=rid,index=i,state=state,
                    title=c['title'],description=c['description'],relationship=c.get('relationship',c['kind']),
                    concepts=[c.get('left_concept',theme),c.get('right_concept',theme)],reliability=c.get('reliability','关系结论仍需人工核对'),
                    sides=[{**s,'quote':q} for s,q in zip(run['plan']['sides'],[c['left_quote'],c['right_quote']])]))
                if review and review['decision']=='accepted':
                    saved=service.pair.repo.get(review['relation_id'])['payload']
                    result[-1].update(title=saved['title'],description=saved['description'],sides=saved['sides'],
                        relationship=saved.get('relationship',saved['relation_type']),
                        concepts=[f['text'] for f in saved['focus']] if saved.get('focus') else result[-1]['concepts'],
                        state='已确认' if saved['status']=='active' else '已确认（已归档）')
    if course_id and not group_id:
        # Query scope before LIMIT; old relations cannot leak in from another course.
        rows=service.db.query('''SELECT r.* FROM knowledge_relation_versions r WHERE
            r.revision=(SELECT MAX(x.revision) FROM knowledge_relation_versions x WHERE x.relation_id=r.relation_id)
            AND json_extract(r.payload_json,'$.status')='active'
            AND json_extract(r.payload_json,'$.sides[0].document.course_id')=?
            AND json_extract(r.payload_json,'$.sides[1].document.course_id')=? ORDER BY seq DESC LIMIT 100''',(course_id,course_id))
        for row in rows:
            if row['relation_id'] in confirmed:continue
            p=service.pair.repo._decode(row)['payload'];focus=[f['text'] for f in p.get('focus',[])]
            if theme and theme not in ' '.join([p['title'],p['description'],*focus,*[s['quote'] for s in p['sides']]]):continue
            result.append(dict(id='saved:'+row['relation_id'],state='已确认',title=p['title'],description=p['description'],
                relationship=p.get('relationship',p['relation_type']),concepts=focus or [p['title'],p['title']],
                reliability='用户确认的关系，原文可再次核验',sides=p['sides']))
            if len(result)>=MAX_BRANCHES:break
    if course_id:result=[item for item in result if all(service.db.scalar('SELECT course_id FROM documents WHERE id=?',(side['document']['id'],),None)==course_id for side in item['sides'])]
    return result[:MAX_BRANCHES]


#: 图上最多画多少条联系。超过这个数人要靠在图上找，不如让他先筛。
MAX_BRANCHES = 100


def concept_map(theme, items):
    """Merge repeated concept/file pairs, retaining a real evidence link per leaf."""
    from luojia.domains.discovery.layout import Edge, Node, layout_graph
    topics = {}
    for item in items[:MAX_BRANCHES]:
        for term, side in zip(item['concepts'], item['sides']):
            term = term.strip() or item['title']
            doc = side['document']
            files = topics.setdefault(term, {})
            if doc['id'] not in files or item['state']=='已确认':
                files[doc['id']] = (item, doc)
    title = theme or '知识联系'
    nodes = [Node('center', title, 'topic', 0)]
    edges = []
    for term, files in sorted(topics.items(), key=lambda t: -len(t[1])):
        first = next(iter(files.values()))[0]
        index = next(i for i,c in enumerate(first['concepts']) if (c.strip() or first['title'])==term)
        branch = f"{first['id']}:c{index}"
        nodes.append(Node(branch, term, 'concept', 1))
        edges.append(Edge('center', branch))
        for item, doc in files.values():
            leaf = f"source:{doc['id']}:{item['id']}"
            prefix = 'AI 推测 · ' if item['state']=='候选' else ''
            nodes.append(Node(leaf, prefix+doc['filename'], 'source', 2, ref={'document_id':doc['id']}))
            edges.append(Edge(branch, leaf))
    graph = layout_graph(nodes, edges)
    return dict(layout=graph.to_dict(), center=title, node_count=len(nodes), overlaps=graph.overlaps())


def graph_data(theme, items):
    """把候选/已确认联系排成图。

    Phase 5.2 G3 起，**坐标在 Python 侧算好**（``domains/discovery/layout.py``），
    返回 ``{"layout": {...}}``：节点不重叠、标签按像素折行、一个字都不截，
    这三件事因此都能在回归里断言，而不是靠截图看着顺眼。

    节点 id 保持与旧版兼容，界面上的点击分支不用改：
    中心 ``center`` / 分支 ``<item id>`` / 概念 ``<item id>:c<n>`` /
    资料 ``source:<document id>:<item id>``。
    """
    from luojia.domains.discovery.layout import Edge, Node, layout_graph

    text = theme or "知识联系"
    nodes = [Node("center", text, "topic", 0)]
    edges: list = []
    for item in list(items)[:MAX_BRANCHES]:
        item_id = str(item["id"])
        relation = item.get("relationship")
        label = RELATIONSHIPS.get(relation, (relation,))[0] if relation else "联系"
        if item.get('state') == '候选':
            label = 'AI 推测 · ' + label
        nodes.append(
            Node(item_id, f"{label} · {item['title']}", "relation", 1, ref={"item_id": item_id})
        )
        edges.append(Edge("center", item_id))
        concepts = list(item.get("concepts") or [])[:2]
        for index, concept in enumerate(concepts):
            concept_id = f"{item_id}:c{index}"
            nodes.append(Node(concept_id, str(concept), "concept", 2))
            edges.append(Edge(item_id, concept_id))
        for side_index, side in enumerate(list(item.get("sides") or [])[:2]):
            document_id = side["document"]["id"]
            source_id = f"source:{document_id}:{item_id}"
            nodes.append(
                Node(
                    source_id,
                    str(side["document"]["filename"]),
                    "source",
                    3,
                    ref={"document_id": document_id},
                )
            )
            parent = f"{item_id}:c{side_index}" if side_index < len(concepts) else item_id
            edges.append(Edge(parent, source_id))

    layout = layout_graph(nodes, edges)
    return {
        "layout": layout.to_dict(),
        "center": text,
        "node_count": len(layout.nodes),
        "overlaps": layout.overlaps(),
    }


def discovery_maps(service, cid):
    # Filter by original AND current ownership before exposing even the theme.
    return {row['group_id']: row['theme'] + ' · ' + row['created_at'][:19].replace('T',' ')
            for row in service.db.query('''
        SELECT g.group_id, g.created_at, json_extract(g.plan_json,'$.theme') AS theme
        FROM theme_analysis_groups g
        WHERE NOT EXISTS (
            SELECT 1 FROM json_each(g.plan_json,'$.document_ids') ids
            LEFT JOIN documents d ON d.id=ids.value WHERE d.course_id IS NOT ?)
        AND EXISTS (
            SELECT 1 FROM json_each(g.runs_json) ids JOIN pair_analysis_runs r ON r.run_id=ids.value
            WHERE r.state='completed' AND json_array_length(r.result_json,'$.candidates')>0
            AND json_extract(r.plan_json,'$.sides[0].document.course_id')=?
            AND json_extract(r.plan_json,'$.sides[1].document.course_id')=?)
        ORDER BY g.seq DESC''', (cid, cid, cid))}
