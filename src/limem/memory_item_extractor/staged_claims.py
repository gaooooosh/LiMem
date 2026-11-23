"""v6 G: separate source tasks, then assemble supported claims."""
import json
import re
from pathlib import Path
from limem.episode_builder import EpisodeInput
from limem.raw_data_parser.vehicle_protocol import FIELD_RULES, flatten_and_validate
from .models import LLMClaimItem, LLMClaimResult, bind_required_subject
from .source_actions import compile_session
from .spoken_results import confirmed_reports, current_tts_clauses, is_reported_failure, pure_report_parts, pure_vehicle_report, reports_user_outcome, result_choice
from .query_echo import human_detail_sources
from .utterance_parts import auto_setting_source, read_parts, shared_conditions
from .source_speakers import bind_query_subject
from .previous_objects import previous_messages, previous_selection, SHAPE as PREVIOUS_SHAPE
from .staged_prompts import (SYSTEM, READ_SYSTEM, HUMAN, BOOL_SCHEMA, STRING_SCHEMA, reader_prompt, operation_prompt, KIND_SHAPE, kind_messages, SCREEN_SYSTEM, SCREEN_EXAMPLES, SCREEN_SHAPE, VALUE_SYSTEM, VALUE_SHAPE, question, failure_messages)
SEAT = {'seat.row1.left': '驾驶员', 'seat.row1.right': '副驾乘员', 'seat.row2.left': '后排左座乘员', 'seat.row2.right': '后排右座乘员', 'seat.row2.center': '后排中座乘员'}
def source_sentences(text):
    return [(m.start(), m.end(), m.group(0)) for m in re.finditer('[^。！？；;]+[。！？；;]?', text)]


def retain_unfinished_report(source, speaker, generated):
    """Keep a first-person unfinished action when the reader changes it to a request."""
    if (re.search(r"我(?:还|仍|尚|一直)?(?:没|未).{0,8}(?:完|过|好)",source)
            and re.search(r"请求|要求",generated)
            and not re.search(r"请|帮我|麻烦|给我|能不能",source)):
        return speaker + "表示：“" + source.rstrip("。") + "”。"
    return generated

def feedback_origins(values):
    previous = None
    origin = None
    result = []
    for i, value in enumerate(values):
        if value is not None and value != previous:
            previous = value
            origin = i
        result.append(origin)
    return result

def bind_compiled(case, compiled):
    from limem.episode_builder import EpisodeInput
    from limem.memory_item_extractor.models import LLMClaimItem, bind_required_subject
    required = EpisodeInput.model_validate(case['episode']).required_actions
    return [bind_required_subject(LLMClaimItem.model_validate(item), action).model_dump(mode='json') for action in required for item in compiled.get(action.raw_event_id, [])]
def collect_names(case, primary_id, bank):
    words = set()
    for entity in bank['entities']:
        words.add(entity['name'])
        words.update(entity.get('aliases', []))
    for record in case['raw']['records']:
        leaves = flatten_and_validate(record['device_tree'], location='source names')
        for path, value in leaves.items():
            if isinstance(value, str) and value and any((word in FIELD_RULES[path].label for word in ['名称', '姓名', '标题', '目的地'])):
                words.add(value)
        if record['record_id'] == primary_id:
            break
    return words

def mentions_in(subject, body, condition, words):
    text = body + '\n' + (condition or '')
    found = [word for word in words if word and word != subject and (word in text)]
    return sorted(found, key=lambda word: (text.index(word), -len(word)))
def example_messages(system, examples, source, field):
    result = [{'role': 'system', 'content': system}]
    for value, answer in examples:
        result += [{'role': 'user', 'content': value}, {'role': 'assistant', 'content': json.dumps({field: answer}, ensure_ascii=False)}]
    return result + [{'role': 'user', 'content': source}]

def screen_parts(record):
    hmi = record['device_tree'].get('cabin', {}).get('screen', {}).get('hmi', {}).get('description', '')
    return [p.strip() for p in re.split('[；;]', hmi) if p.strip()]

def target_view(record, kind, screen_labels):
    tree = record['device_tree']
    cab = tree.get('cabin', {})
    value = {'原话': cab.get('dialogue', {}).get('query', ''), '屏幕文字': '；'.join((p for p in screen_parts(record) if kind in screen_labels[p]))}
    if kind == '人物':
        value['联系人姓名'] = tree.get('connectivity', {}).get('phone', {}).get('contact_name', '')
    if kind == '地点路线':
        value['导航目的地'] = tree.get('navigation', {}).get('destination', '')
    if kind == '媒体内容':
        value['作品名称'] = cab.get('media', {}).get('title', '')
        value['媒体动作说明'] = (record.get('trigger') or {}).get('detail', '')
    return value

def literal_sources(value, views, record_ids):

    def contains(node):
        if isinstance(node, str):
            return value in node
        if isinstance(node, dict):
            return any((contains(v) for v in node.values()))
        if isinstance(node, list):
            return any((contains(v) for v in node))
        return False
    found = [rid for rid, view in zip(record_ids, views) if contains(view)]
    if not found:
        raise ValueError('目标没有出现在该步骤读取的来源中：' + value)
    if len(found) != 1:
        raise ValueError('目标对应多个此前来源，尚未确定使用哪条：' + value)
    return found

def generate(case, bank, call, save, *, originating_queries=None):
    event_ids = [e['raw_event_id'] for e in case['claim_episode']['events']]
    record_map = {r['record_id']: r for r in case['raw']['records']}
    records = [record_map[rid] for rid in event_ids]
    required_models = {a.raw_event_id: a for a in EpisodeInput.model_validate(case['episode']).required_actions}
    required = {rid: a.model_dump(mode='json') for rid, a in required_models.items()}
    compiled = compile_session(
        case['raw'], {rid: a['subject'] for rid, a in required.items()}, cite_prior_operations=True,
    )
    items = bind_compiled(case, compiled)
    save('compiled.json', compiled)
    screen_labels = {}
    drafts = []
    queries = []
    seen_queries = set()
    user = '用户 ' + case['raw']['user_id']
    speaker_names = {'用户', '驾驶员', '乘员', '乘客', *SEAT.values()}
    for entity in bank['entities']:
        if 'Person' in entity.get('types', []):
            speaker_names.update([entity['name'], *entity.get('aliases', [])])
    origins = feedback_origins([r['device_tree'].get('cabin', {}).get('screen', {}).get('hmi', {}).get('description') for r in records])

    def ask(stage, system, user_text, shape):
        return call(stage, [{'role': 'system', 'content': system}, {'role': 'user', 'content': user_text}], shape)

    def pack(subject, statement, refs, target=None, action=None, condition=None):
        if subject == '驾驶员':
            subject = user
        statement = statement.replace('驾驶员', user)
        if condition:
            condition = condition.replace('驾驶员', user)
        body = statement.removeprefix(subject).strip()
        names = mentions_in(subject, body, condition, collect_names(case, event_ids[max((event_ids.index(rid) for rid in refs))], bank))
        value = {'subject': subject, 'statement': statement, 'relations': [{'predicate': body, 'target': target}], 'condition': condition, 'entity_mentions': names, 'raw_event_ids': [rid for rid in event_ids if rid in refs]}
        model = LLMClaimItem.model_validate(value)
        if action is not None:
            model = bind_required_subject(model, action)
        result = model.model_dump(mode='json')
        items.append(result)
        return result

    def describe(i, q, natural, previous_queries, stage):
        record = records[i]
        rid = record['record_id']
        kinds = list(dict.fromkeys(call(f'{stage}-kind', kind_messages({'当前原话': q, '此前原话': previous_queries}), KIND_SHAPE)['类别']))
        answers = []
        refs = {rid}
        current_values = []
        old_values = []
        for prior in records[:i + 1]:
            for part in screen_parts(prior):
                if part not in screen_labels:
                    screen_labels[part] = call(f'{stage}-screen-{len(screen_labels)}', example_messages(SCREEN_SYSTEM, SCREEN_EXAMPLES, part, '类别'), SCREEN_SHAPE)['类别']
        for kind in kinds:
            current = target_view(record, kind, screen_labels)
            current['原话'] = q
            previous = [target_view(r, kind, screen_labels) for r in records[:i]]
            for when in ['current', 'previous']:
                values = [current] if when == 'current' else previous
                data = {'原话': q, '当前资料': current if when == 'current' else {'原话': q}, '此前资料': previous if when == 'previous' else [], '问题': question(kind, when)}
                if when == 'previous':
                    what = {'人物': '联系的具体姓名（称呼或角色不足以确认姓名）', '地点路线': '路线或导航的具体地点', '媒体内容': '播放或恢复的作品名', '配置数值范围': '此前设置的具体数值或档位', '其他': '动作涉及的具体对象或数值'}[kind]
                    messages, options = previous_messages(q, what, previous, event_ids[:i])
                    if options:
                        selection = call(f'{stage}-value-{kind}-{when}', messages, PREVIOUS_SHAPE)
                        answer, owners = previous_selection(selection, options)
                    else:
                        answer, owners = '未明确', []
                else:
                    answer = ask(f'{stage}-value-{kind}-{when}', VALUE_SYSTEM, json.dumps(data, ensure_ascii=False), VALUE_SHAPE)['答案']
                    owners = literal_sources(answer, values, [rid]) if answer != '未明确' else []
                answer_row = {'kind': kind, 'when': when, 'answer': answer}
                if answer != '未明确':
                    refs.update(owners)
                    answer_row['raw_event_ids'] = owners
                    (current_values if when == 'current' else old_values).append(answer)
                answers.append(answer_row)
        current_values = list(dict.fromkeys(current_values))
        old_values = list(dict.fromkeys(old_values))
        notes = []
        for value in current_values:
            if value not in natural:
                notes.append('本次新目标为' + value)
        for value in old_values:
            if value not in natural:
                notes.append('此前所指对象为' + value)
        statement = natural.rstrip('。') + ('（' + '；'.join(notes) + '）' if notes else '') + '。'
        target = current_values[0] if len(current_values) == 1 else None
        return statement, target, refs, kinds, answers

    for i, record in enumerate(records):
        rid = record['record_id']
        tr = record.get('trigger') or {}
        cab = record['device_tree'].get('cabin', {})
        d = cab.get('dialogue', {})
        h = cab.get('screen', {}).get('hmi', {})
        q = d.get('query', '')
        speaker = SEAT.get(d.get('speaker_seat'), '身份未知的说话人')
        query_identity = (q, d.get('request_time'))
        if q and query_identity not in seen_queries and (originating_queries is None or rid in originating_queries):
            seen_queries.add(query_identity)
            previous_queries = [entry['query'] for entry in queries]
            parts = read_parts(call, str(i), q)
            conditions = shared_conditions(q, parts, speaker)
            utterance = {'index': i, 'raw_event_id': rid, 'speaker': speaker, 'query': q}
            for no, part in enumerate(parts):
                stage = str(i) if len(parts) == 1 else f'{i}-part-{no+1}'
                policy_scope = auto_setting_source(q, part)
                if policy_scope:
                    natural = speaker+'要求车机'+part.text.rstrip('。')+policy_scope
                elif part.corrected:
                    natural = speaker + '表示：“' + part.text.rstrip('。') + '”'
                else:
                    natural = ask(f'{stage}-read', READ_SYSTEM, reader_prompt(part.text, speaker), STRING_SCHEMA)['答案']
                    if originating_queries is not None:
                        natural = retain_unfinished_report(part.text,speaker,natural)
                statement, target, refs, kinds, answers = describe(i, part.text, natural, previous_queries, stage)
                result = pack(speaker, statement, refs, target, condition=conditions[no])
                result['source_query'] = {'raw_event_id': rid, 'kinds': kinds}
                drafts.append({'kind': 'query', 'primary': rid, 'source_span': [part.start, part.end],
                               'natural': natural, 'goal_answers': answers, 'output': result})
                if len(parts) == 1:
                    utterance.update(statement=statement, target=target, refs=list(refs))
            queries.append(utterance)
        reports = current_tts_clauses(record)
        pure = pure_vehicle_report(record, reports)
        if rid in required and rid not in compiled:
            text = ask(f'{i}-operation', SYSTEM, operation_prompt(tr), STRING_SCHEMA)['答案']
            result = pack(required[rid]['subject'], text, {rid}, action=required_models[rid])
            drafts.append({'kind': 'operation', 'primary': rid, 'output': result})
        elif rid not in compiled and not pure:
            detail_parts, human_context = human_detail_sources(tr, q, source_sentences, tts=d.get('tts'), speaker_names=speaker_names)
            for n, (start, end, text) in enumerate(detail_parts):
                if q and (text.rstrip('。') == q.rstrip('。') or text.rstrip('。') == ('驾驶员说：' + q).rstrip('。')):
                    continue
                selected = ask(f'{i}-human-select-{n}', '按原文作判断，只输出指定JSON。', HUMAN + text, BOOL_SCHEMA)['答案']
                if selected == '有':
                    prompt = '将原文片段中明确发生的人物行为写成一句完整中文，只写人的行为，不写位置和设备背景。结合本条说明补全所指对象或数值，不得编造。主体不明就保持来源角色。\n本条完整说明：' + human_context + '\n输出JSON，答案写完整陈述。\n待表达片段：' + text
                    statement = ask(f'{i}-human-express-{n}', SYSTEM, prompt, STRING_SCHEMA)['答案']
                    result = pack('驾驶员', statement, {rid})
                    drafts.append({'kind': 'human', 'primary': rid, 'source_span': [start, end], 'output': result})
        feedback = h.get('description', '')
        if feedback and origins[i] == i:
            selected = call(f'{i}-failure-select', failure_messages(feedback), BOOL_SCHEMA)['答案']
            if selected == '有':
                related = queries[-1] if queries else None
                if related and 'statement' not in related:
                    pos = related['index']
                    original = related['query']
                    natural = ask(f'{pos}-feedback-read', READ_SYSTEM, reader_prompt(original, related['speaker']), STRING_SCHEMA)['答案']
                    statement, target, refs, _, _ = describe(pos, original, natural, [q['query'] for q in queries[:-1]], f'{pos}-feedback')
                    related = {**related, 'statement': statement, 'target': target, 'refs': list(refs)}
                quoted = related['statement'] if related else '来源未确定的操作'
                text = '关于“' + quoted + '”，界面反馈为“' + feedback + '”。'
                subject = related['speaker'] if related else '身份未确认的人'
                refs = {rid, *(related['refs'] if related else [])}
                result = pack(subject, subject + ' ' + text, refs, related['target'] if related else None)
                drafts.append({'kind': 'failure', 'primary': rid, 'related_query': related, 'output': result})
        if rid not in required and rid not in compiled and not pure:
            for confirmed, actual in confirmed_reports(record, reports):
                result = pack(user, user+'的车机确认“'+confirmed+'”。', {rid}, actual)
                drafts.append({'kind':'vehicle-result', 'primary':rid, 'original_report':confirmed, 'output':result})
        pure_results = []
        for part_number, report in enumerate(reports):
            if pure and rid not in required and rid not in compiled:
                if not reports_user_outcome(call, f'{i}-spoken-{part_number}-state', report, d['tts'],
                                            [entry['query'] for entry in queries]):
                    continue
                pure_results.append(report)
            if report == feedback.strip('。；; '):
                continue
            candidates = [draft for draft in drafts if draft['kind'] == 'query']
            if not candidates:
                continue
            stage = f'{i}-spoken-{part_number}'
            if not is_reported_failure(report):
                continue
            originals = []
            for draft in candidates:
                dialogue = record_map[draft['primary']]['device_tree']['cabin']['dialogue']
                a, b = draft['source_span']
                originals.append(dialogue['query'][a:b])
            selected, actual = result_choice(call, stage+'-request', report, originals)
            if selected is None:
                continue
            origin = candidates[selected]
            subject = origin['output']['subject']
            statement = subject+'提出“'+originals[selected].rstrip('。')+'”，车机反馈“'+report+'”。'
            result = pack(subject, statement, {origin['primary'], rid}, actual)
            drafts.append({'kind':'failure', 'primary':rid, 'related_query':{'raw_event_id':origin['primary']},
                           'original_report':report, 'output':result})
        for report in pure_results:
            already_linked = any(
                draft['kind'] == 'failure' and draft['primary'] == rid
                and draft.get('original_report', feedback.strip('。；; ')) == report for draft in drafts
            )
            if already_linked:
                continue
            for body, actual in pure_report_parts(report):
                result = pack(user, user+'的车机播报“'+body+'”。', {rid}, actual)
                drafts.append({'kind':'vehicle-result', 'primary':rid, 'original_report':body, 'output':result})
        save('drafts.json', drafts)
        save('screen-labels.json', screen_labels)
    return LLMClaimResult.model_validate({'items': items}).model_dump(mode='json')


class StagedClaimGenerator:
    def __init__(self, client, trace_root, *, raw_session, known_entities, originating_queries=None):
        self.client = client
        self.trace_root = Path(trace_root)
        self.raw = raw_session
        self.known_entities = known_entities
        self.originating_queries = originating_queries

    def generate(self, episode, *, user_ref):
        if self.raw['user_id'] != user_ref:
            raise ValueError('Session user differs from source user')
        case = {'raw': self.raw, 'episode': episode.model_dump(mode='json'),
                'claim_episode': episode.model_dump(mode='json')}
        counter = 0
        saved = {}

        def save(name, value):
            path = self.trace_root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(value, ensure_ascii=False, indent=2)+'\n', encoding='utf8')
            saved[name] = value

        def call(stage, messages, schema):
            nonlocal counter
            folder = self.trace_root/'calls'/f'{counter:03d}-{stage}'
            counter += 1
            return self.client.complete_schema_messages(messages, schema, trace_dir=folder)

        value = generate(case, {'entities': self.known_entities}, call, save, originating_queries=self.originating_queries)
        links = {}
        def key(item):
            return json.dumps({k:item[k] for k in ['subject','statement','relations','raw_event_ids']},ensure_ascii=False,sort_keys=True)
        for draft in saved.get('drafts.json', []):
            if draft['kind'] == 'query':links[key(draft['output'])] = draft['primary']
            elif draft['kind'] == 'failure' and draft['related_query'] is not None:
                links[key(draft['output'])] = draft['related_query']['raw_event_id']
        records = {r['record_id']:r for r in self.raw['records']}
        for index,item in enumerate(value['items']):
            if key(item) in links:
                value['items'][index] = bind_query_subject(LLMClaimItem.model_validate(item),records[links[key(item)]],user_ref).model_dump(mode='json')
        result = LLMClaimResult.model_validate(value)
        save('output.json', result.model_dump(mode='json'))
        return result
