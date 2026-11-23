"""Use current contact evidence to resolve already extracted person targets."""

import re

from limem.memory_store.models import Entity
from limem.raw_data_parser.models import SessionInput

from .evidence import build_evidence_context
from .models import ExtractionItem, L2Result, ResolvedTargetReference


def _contact_sources(item: ExtractionItem, events):
    for event_id in item.raw_event_ids:
        payload = events[event_id].raw_payload
        tree = payload["device_tree"]
        cabin = tree.get("cabin", {})
        query = payload["trigger"]["payload"].get("cabin.dialogue", {}).get("query")
        if query and cabin.get("dialogue", {}).get("query") == query:
            yield (event_id, query, cabin.get("screen", {}).get("hmi", {}),
                   tree.get("connectivity", {}).get("phone", {}))


def _resolve_item(item: ExtractionItem, sources, people: list[Entity]) -> ExtractionItem:
    bindings = list(item.target_bindings)
    bound = {binding.relation_index for binding in bindings}
    local = dict(item.local_person_aliases)
    for index, relation in enumerate(item.relations):
        target = relation.target
        if index in bound or not target or target not in item.entity_mentions:
            continue
        candidates = [person for person in people if target in (person.name, *person.aliases)]
        matches = [source for source in sources if source[1].count(target) == 1]
        if not candidates or len(matches) != 1:
            continue
        [(event_id, _, screen, phone)] = matches
        description = screen.get("description", "")
        label, _, filter_value = description.partition("：")
        screen_filter = (filter_value.strip() if screen.get("app") == "通讯录"
                         and label == "联系人筛选" else "")
        supported = [
            person for person in candidates
            if screen_filter in (person.name, *person.aliases)
            or (phone.get("call_status") == "dialing"
                and phone.get("contact_name") == target == person.name)
        ]
        if len(supported) == 1:
            bindings.append(ResolvedTargetReference(
                relation_index=index, entity_id=supported[0].id,
                raw_event_ids=[event_id], history_memory_ids=[],
            ))
        elif len(candidates) > 1 and not description and not phone.get("contact_name"):
            local[target] = None

    relations = item.relations
    mentions = item.entity_mentions
    if len(relations) == 2 and not bindings:
        first, second = relations
        if (first.predicate == second.predicate and first.target and second.target
                and first.target != second.target
                and {first.target, second.target} <= set(mentions)):
            matches = []
            for _, query, screen, phone in sources:
                if (screen.get("app") != "通讯录" or screen.get("description") != "新建联系人预览"
                        or phone.get("call_status") != "idle"):
                    continue
                name = phone.get("contact_name")
                if name in (first.target, second.target):
                    kept, duplicate = (first, second) if name == first.target else (second, first)
                    if query.count(duplicate.target) == 1 and name not in query:
                        matches.append((kept, duplicate.target))
            if len(matches) == 1:
                [(kept, alias)] = matches
                relations = [kept]
                mentions = [mention for mention in mentions if mention != alias]
                local.pop(alias, None)
                local[kept.target] = [alias]

    return item.model_copy(update={
        "target_bindings": bindings, "local_person_aliases": local,
        "relations": relations, "entity_mentions": mentions,
    })


def resolve_person_references(
    result: L2Result, session: SessionInput, entities: list[Entity], user_id: str,
) -> L2Result:
    people = [entity for entity in entities
              if entity.id == entity.canonical_entity_id and "Person" in entity.types
              and entity.external_ref != user_id]
    events = {event.raw_event_id: event for event in session.raw_events}
    return L2Result(items=[
        _resolve_item(item, list(_contact_sources(item, events)), people) for item in result.items
    ])

_RETROSPECTIVE_NAME = re.compile(
    r"(?:我(?:刚才|之前|原来|先前|方才)?(?:认识|说|提到|指|讲)的)"
    r"[“「‘]?(?P<alias>[\u3400-\u9fff]{1,8}?)[”」’]?(?:指的是|就是|是)"
    r"[“「‘]?(?P<name>[\u3400-\u9fff]{2,5})[”」’]?(?=[，。！？、；,?\s]|$)"
)


def _explicit_names(text):
    for match in _RETROSPECTIVE_NAME.finditer(text):
        prefix = re.split(r"[。！？；，,]", text[:match.start()])[-1]
        suffix = text[match.end():]
        if re.search(r"如果|假如|假设|不确定|不知道|可能|也许", prefix):
            continue
        if (match["name"].endswith(("吗", "吧", "呢", "么")) or suffix.startswith(("？", "?"))
                or re.match(r"[，,]\s*(?:对吗|是吗|是不是|我也不确定)", suffix)):
            continue
        yield match["alias"], match["name"]


def apply_later_clarifications(result, raw, episode):
    records = raw["records"]
    positions = {r["record_id"]:i for i,r in enumerate(records)}
    items = list(result.items)
    for pos, row in enumerate(records):
        tr = row.get("trigger") or {}
        if tr.get("actor") in {None,"agent","system"}:
            continue
        dialogue = row["device_tree"].get("cabin",{}).get("dialogue",{})
        # A retained dialogue snapshot is not a new statement by its recorded speaker.
        detail = tr.get("detail","")
        query = dialogue.get("query")
        text = query if query and query in detail else re.split(r"(?:车机|系统)(?:回答|回应|反馈)?\s*[:：]", detail)[0]
        seat = dialogue.get("speaker_seat")
        for alias, name in _explicit_names(text):
            for j, item in enumerate(items):
                if not item.raw_event_ids or max(positions[r] for r in item.raw_event_ids) >= pos:
                    continue
                if alias not in item.statement or alias == name:
                    continue
                earlier = records[positions[item.source_query.raw_event_id if item.source_query else item.raw_event_ids[-1]]]
                origin = earlier.get("trigger") or {}
                original = origin.get("detail","")
                same_seat = earlier["device_tree"].get("cabin",{}).get("dialogue",{}).get("speaker_seat") == seat
                if (origin.get("actor") != tr["actor"] or not same_seat or (not seat and tr["actor"] != "driver")
                        or alias not in original
                        or re.search(r"(?:我也叫|大家也叫我|不是|不要找)" + re.escape(alias), original)):
                    continue
                ids = [*item.raw_event_ids,row["record_id"]]
                def resolved_text(value):
                    if any(alias in q for q in re.findall(r"“([^”]+)”",value)):
                        return value.rstrip("。")+f"。其中“{alias}”指{name}。"
                    return value.replace(alias,name)
                relations = [r.model_copy(update={"predicate":resolved_text(r.predicate),
                              "target":r.target.replace(alias,name) if r.target else r.target}) for r in item.relations]
                items[j] = item.model_copy(update={
                    "subject":name if item.subject==alias else item.subject,
                    "statement":resolved_text(item.statement),"relations":relations,
                    "condition":item.condition.replace(alias,name) if item.condition else item.condition,
                    "entity_mentions":list(dict.fromkeys([*(name if m==alias else m for m in item.entity_mentions),name])),
                    "raw_event_ids":ids,"context":build_evidence_context(episode.events,ids),
                })
    return L2Result(items=items)
