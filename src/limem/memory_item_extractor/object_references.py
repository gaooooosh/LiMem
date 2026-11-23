"""Resolve a source request's object using separately checked current and historical facts."""
from dataclasses import dataclass
import json
from pathlib import Path
from uuid import uuid4
from typing import Literal
from pydantic import BaseModel, ConfigDict
from limem.episode_builder import EpisodeInput
from .source_speakers import SEATS
from .contact_references import ReferenceHistory, PathDecision, _candidates, _save
from .evidence import build_evidence_context
from .models import L2Result

@dataclass(frozen=True)
class ObjectReferenceInput:
    raw_session: dict
    episode: EpisodeInput
    result: L2Result
    history: ReferenceHistory

TYPE={'人物':'Person','地点路线':'Place','媒体内容':'Media'}
ANCHOR_PROMPT='只判断原请求是否指向当前信息确认的这个人或地点，不查询他负责的项目，也不回答最终动作目标。明确说“后面这位”等位置称谓，可以结合当前该位置识别的人；“另一个同名者”“刚认识的人”不能沿用当前已知者。共享昵称不能独自证明身份。当前地点的一场活动可以作为查找该活动负责人的依据。输出decision，supported表示当前指代有依据，insufficient表示没有依据或无法确定。'
EXAMPLES=[
    ({'原请求':'问后排这位小吴负责的展览在哪里。','当前信息':'后排左座当前识别为吴桐，别称：小吴。'},'supported'),
    ({'原请求':'问另一个小吴负责的展览在哪里。','当前信息':'后排左座当前识别为吴桐，别称：小吴。'},'insufficient'),
    ({'原请求':'问前排小吴负责的展览在哪里。','当前信息':'后排左座当前识别为吴桐，别称：小吴。'},'insufficient'),
    ({'原请求':'联系这场培训的组织者。','当前信息':'车辆当前位置：南湖会馆。'},'supported'),
    ({'原请求':'联系另一个会馆的组织者。','当前信息':'车辆当前位置：南湖会馆。'},'insufficient'),
]
PATH_PROMPT='判断候选路径的终点是否就是当前请求真正需要找的对象。requested_type说明这次要找哪类对象。必须区分请求中用于找到对象的人或项目，与请求实际要找的对象。当前明确识别的人不能代表另一个同昵称的人。只输出JSON，decision为supported或insufficient。\nsupported：当前来源中的锚点与历史的明确关系连接起来，路径终点确实回答了本请求要找的对象。可以做这类有依据的关系推理，不要求原话再次说出姓名。必须完整核对关系和目标类型。\ninsufficient：路径终点类型不对、只是共现或同场的人、只是相关项目/地点而非请求的目标、关系缺关键连接，或仅共享昵称无法确定。比如请求找一个人时，不能用地点或项目名作答案。当前说新认识同名者时不能套用历史旧人。\n候选路径只是检索结果，不能因连通就判定支持；需要读facts和当前query。不要把导航保留的旧目的地当当前位置。也不要因为做了有明确关系依据的指代消解，就一概认为是在无依据猜测。'

def anchor_text(path):
    identity=path['anchor_identity'];field=path['anchor']['field']
    if field=='sensing.location.poi_name':return '车辆当前位置：'+identity['name']+'。'
    aliases=[a for a in identity['aliases'] if not a.startswith('person-')]
    return SEATS[field.removesuffix('.person_id')]+'当前识别为'+identity['name']+'；已有称呼：'+'、'.join(aliases)+'。'


class PersonReference(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    mention: str | None
    name: str | None
    seat: Literal['驾驶位','副驾驶位','前排','后排','后排左座','后排右座','第三排','第三排左座','第三排右座'] | None
    scope: Literal['当前乘员','其他人','未说明']


PERSON_PROMPT = '阅读原请求，找出其中提到的那个人。只整理原话，不查询历史，也不回答项目或目的地。mention抄出指代此人的原文；name只抄姓名或昵称；seat填写原话说明的座位，后面对应后排；scope填写当前乘员、其他人或未说明。“这位”是当前乘员，“另一个”“新认识的”是其他人。没有提到人时mention、name、seat均为null，scope为未说明。位置没有说明时seat为null。只输出JSON。'
PERSON_EXAMPLES = [
    ('帮后排这位小吴查去会场的路线。', dict(mention='后排这位小吴', name='小吴', seat='后排', scope='当前乘员')),
    ('联系前排的小吴。', dict(mention='前排的小吴', name='小吴', seat='前排', scope='当前乘员')),
    ('查另一个小吴负责的展览在哪里。', dict(mention='另一个小吴', name='小吴', seat=None, scope='其他人')),
    ('查小吴负责的展览在哪里。', dict(mention='小吴', name='小吴', seat=None, scope='未说明')),
    ('联系吴桐。', dict(mention='吴桐', name='吴桐', seat=None, scope='未说明')),
    ('查去展馆的路线。', dict(mention=None, name=None, seat=None, scope='未说明')),
]
SEAT_PATHS = {
    '驾驶位': {'seat.row1.left'}, '副驾驶位': {'seat.row1.right'},
    '前排': {'seat.row1.left','seat.row1.right'},
    '后排': {'seat.row2.left','seat.row2.right','seat.row3.left','seat.row3.right'},
    '后排左座': {'seat.row2.left'}, '后排右座': {'seat.row2.right'},
    '第三排': {'seat.row3.left','seat.row3.right'},
    '第三排左座': {'seat.row3.left'}, '第三排右座': {'seat.row3.right'},
}


def person_matches(reference, path):
    identity = path['anchor_identity']
    if reference['mention'] is None or reference['scope'] == '其他人': return False
    if reference['seat'] is not None:
        if path['anchor']['field'].removesuffix('.person_id') not in SEAT_PATHS[reference['seat']]: return False
        return reference['name'] is None or reference['name'] in [identity['name'], *identity['aliases']]
    # A shared nickname without a seat does not identify one current occupant.
    return reference['name'] == identity['name']


def bind_named_places(result, entities):
    """Bind selected full Place names with one canonical name match.

    Current-source exclusions such as a different same-name place are not yet
    resolved here; the accepted revision records this as a known limitation.
    """
    by_name = {}
    for entity in entities:
        if entity.canonical_entity_id == entity.id:
            by_name.setdefault(entity.name, []).append(entity)
    data = result.model_dump(mode='json')
    decisions = []
    for item_index, item in enumerate(result.items):
        bound = {r.relation_index for r in item.target_bindings}
        bound_mentions = {r.text for r in item.mention_bindings}
        for name in item.entity_mentions:
            candidates = by_name.get(name, [])
            if len(candidates) != 1 or 'Place' not in candidates[0].types:
                continue
            entity = candidates[0]
            indexes = [i for i,r in enumerate(item.relations) if r.target == name]
            output = data['items'][item_index]
            for index in indexes:
                if index in bound:
                    continue
                output['target_bindings'].append(dict(relation_index=index,entity_id=entity.id,
                    raw_event_ids=list(item.raw_event_ids),history_memory_ids=[]))
                decisions.append(dict(item_index=item_index,relation_index=index,
                    name=name,entity_id=entity.id,method='unique_complete_place_name'))
            if not indexes and name not in bound_mentions:
                output.setdefault('mention_bindings',[]).append(dict(text=name,entity_id=entity.id,
                    raw_event_ids=list(item.raw_event_ids)))
                decisions.append(dict(item_index=item_index,mention=name,
                    entity_id=entity.id,method='unique_complete_place_name'))
    return L2Result.model_validate(data), decisions

class ObjectReferenceResolver:
    def __init__(self,client,trace_root:Path):
        self.client=client;self.trace_root=trace_root

    def resolve(self,value:ObjectReferenceInput)->L2Result:
        bank={'entities':[e.model_dump(mode='json') for e in value.history.entities],
              'memory_items':[m.model_dump(mode='json') for m in value.history.memory_items]}
        queries,context=_candidates(value.raw_session,bank)
        directory=self.trace_root/uuid4().hex
        positions={e.raw_event_id:i for i,e in enumerate(value.episode.events)}
        data=value.result.model_dump(mode='json');resolutions=[]
        for i,item in enumerate(value.result.items):
            source=item.source_query
            if source is None or len(source.kinds)!=1 or len(item.relations)!=1:continue
            wanted=TYPE.get(source.kinds[0])
            if wanted is None:continue
            query=queries['source_'+str(positions[source.raw_event_id])]
            paths=[p for p in query['paths'] if wanted in p['endpoint_types']]
            if not paths:continue
            _save(directory/f'item-{i}'/'input.json',{'query':query,'current_sources':context,'item':item.model_dump(mode='json')})
            anchors={};accepted=[];person_reference=None
            for path in paths:
                key=(path['anchor']['field'],path['anchor']['value'])
                if key not in anchors:
                    if path['anchor']['field'].startswith('seat.'):
                        if person_reference is None:
                            messages=[{'role':'system','content':PERSON_PROMPT}]
                            for query_example,answer in PERSON_EXAMPLES:
                                messages += [{'role':'user','content':query_example}, {'role':'assistant','content':json.dumps(answer,ensure_ascii=False)}]
                            messages.append({'role':'user','content':query['text']})
                            person_reference=self.client.complete_schema_messages(messages,PersonReference.model_json_schema(),trace_dir=directory/f'item-{i}'/'person-reference')
                            if person_reference['mention'] is not None and person_reference['mention'] not in query['text']:
                                raise ValueError('person reference must be a literal span of the current query')
                        anchors[key]='supported' if person_matches(person_reference,path) else 'insufficient'
                    else:
                        messages=[{'role':'system','content':ANCHOR_PROMPT}]
                        for inp,answer in EXAMPLES:
                            messages += [{'role':'user','content':json.dumps(inp,ensure_ascii=False)},
                                         {'role':'assistant','content':json.dumps({'decision':answer})}]
                        messages.append({'role':'user','content':json.dumps({'原请求':query['text'],'当前信息':anchor_text(path)},ensure_ascii=False)})
                        decision=self.client.complete_schema_messages(messages,PathDecision.model_json_schema(),
                            trace_dir=directory/f'item-{i}'/f'anchor-{len(anchors)}')
                        anchors[key]=decision['decision']
                if anchors[key]!='supported':continue
                payload={'query':query['text'],'requested_type':path['endpoint_types'],
                    'current_sources':[c for c in context if c['source_index'] in path['current_source_indices']],
                    'candidate_path':path}
                decision,_=self.client.complete_json(PATH_PROMPT,json.dumps(payload,ensure_ascii=False),PathDecision,
                    trace_dir=directory/f'item-{i}'/f'path-{path["path_index"]}')
                if decision.decision=='supported':accepted.append(path)
            if person_reference is not None and person_reference['name'] in item.entity_mentions:
                name=person_reference['name']
                current_paths=[p for p in paths if p['anchor']['field'].startswith('seat.')
                    and anchors[(p['anchor']['field'],p['anchor']['value'])]=='supported']
                identities={e['id'] for p in current_paths for e in bank['entities']
                    if e['canonical_entity_id']==e['id'] and 'Person' in e['types']
                    and p['anchor']['value'] in [e['name'],*e['aliases']]}
                if len(identities)==1 and item.statement.count(name)==1:
                    required=sorted({value.episode.events[k].raw_event_id for p in current_paths
                        for k in p['current_source_indices']},key=positions.__getitem__)
                    data['items'][i]['mention_bindings']=[dict(text=name,entity_id=next(iter(identities)),raw_event_ids=required)]
                    data['items'][i]['raw_event_ids']=sorted(set(item.raw_event_ids)|set(required),key=positions.__getitem__)
                    data['items'][i]['context']=build_evidence_context(value.episode.events,data['items'][i]['raw_event_ids'])
            if len({p['endpoint_entity_id'] for p in accepted})!=1:continue
            chosen=min(accepted,key=lambda p:(len(p['current_source_indices']),len(p['history_memory_ids']),p['path_index']))
            required=[value.episode.events[k].raw_event_id for k in chosen['current_source_indices']]
            target=data['items'][i]
            # The selected object becomes the relation target; source wording stays visible.
            old_target=target['relations'][0]['target']
            # Store already normalizes confirmed Person targets and their source wording.
            # Other objects need the actual target name here; a project phrase is not a site.
            if 'Person' not in chosen['endpoint_types'] or old_target is None:
                target['relations'][0]['target']=chosen['endpoint_name']
            target['entity_mentions']=[m for m in target['entity_mentions'] if m!=old_target]
            target['target_bindings']=[dict(relation_index=0,entity_id=chosen['endpoint_entity_id'],raw_event_ids=required,history_memory_ids=chosen['history_memory_ids'])]
            target['raw_event_ids']=sorted(set(target['raw_event_ids'])|set(required),key=positions.__getitem__)
            target['context']=build_evidence_context(value.episode.events,target['raw_event_ids'])
            resolutions.append(dict(item_index=i,previous_target=old_target,path=chosen))
        output,named_places=bind_named_places(L2Result.model_validate(data),value.history.entities)
        _save(directory/'resolutions.json',resolutions)
        _save(directory/'named-places.json',named_places)
        _save(directory/'output.json',output.model_dump(mode='json'))
        return output
