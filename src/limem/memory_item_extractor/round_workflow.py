"""Run the explicit extractor per action and attach only verified earlier sources."""

from dataclasses import asdict
import json

from limem.episode_builder import EpisodeBuilder
from limem.raw_data_parser import VehicleRawDataParser
from limem.raw_data_parser.vehicle_state_pool import build_vehicle_claim_episode
from .action_rounds import _object, describe_rounds
from .evidence import build_evidence_context
from .models import L2Result
from .person_references import apply_later_clarifications
from .round_history import RoundHistory, cancellation_report_record, earlier_question
from .vehicle_action_topics import compatible, topics


def _save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf8")


def _classify(call, task, data, choices):
    return call(
        [
            {"role": "system", "content": task},
            {"role": "user", "content": json.dumps(data, ensure_ascii=False)},
        ],
        _object({"判断": {"type": "string", "enum": choices}}),
    )["判断"]


def _in_scope(item, focus, others, call):
    if not others:
        return True
    if not compatible(focus, item.statement):
        return False
    same = topics(item.statement) & topics(focus)
    if same and all(not same.intersection(topics(s)) for s in others):
        return True
    return (
        _classify(
            call,
            "判断这条记忆写的是哪项动作。只在它直接描述当前动作、实施条件或结果时选择当前。",
            {"当前动作": focus, "同一来源的其他动作": others, "记忆": item.statement},
            ["当前", "其他"],
        )
        == "当前"
    )


def _missing(item, original, call):
    question = earlier_question(original)
    if question and question != "前文指代的对象或原值":
        return question
    if not question:
        return None
    missing = _classify(
        call,
        "本条是否明确指向一个此前出现、而本文没有给出名称或原值的对象？"
        "完整的新要求、独立事实、普通数量和未知身份不需要查询。只判断实际有前指的请求。",
        {"当前原文": original, "已提取": item.statement},
        ["本条完整", "需要查前文"],
    )
    return "前文指代的对象或原值" if missing == "需要查前文" else None


def _attach(item, citations, history, episode):
    ids = sorted(
        set(item.raw_event_ids).union(c.record_id for c in citations), key=history.positions.__getitem__
    )
    added = {}
    for c in citations:
        if c.role not in {"来源原文", "取消指令"} and c.literal not in item.statement:
            added[c.role] = c.literal
    suffix = "（" + "，".join(f"{role}为{val}" for role, val in added.items()) + "）" if added else ""
    statement = item.statement.rstrip("。") + suffix + "。" if suffix else item.statement
    relations = list(item.relations)
    if suffix and len(relations) == 1:
        r = relations[0]
        target = r.target or added.get("作品名") or added.get("节目")
        relations = [
            r.model_copy(update={"predicate": r.predicate.rstrip("。") + suffix, "target": target})
        ]
    return item.model_copy(
        update={
            "statement": statement,
            "relations": relations,
            "entity_mentions": list(dict.fromkeys([*item.entity_mentions, *added.values()])),
            "raw_event_ids": ids,
            "context": build_evidence_context(episode.events, ids),
        }
    )


def _originating_queries(raw):
    seen, allowed = set(), set()
    for row in raw["records"]:
        tr = row.get("trigger") or {}
        d = row["device_tree"].get("cabin", {}).get("dialogue", {})
        query = d.get("query")
        identity = (query, d.get("request_time"))
        if not query or identity in seen:
            continue
        seen.add(identity)
        if tr.get("actor") not in {None, "system", "agent"} or query in tr.get("detail", ""):
            allowed.add(row["record_id"])
    return allowed


def extract_rounds(
    extractor, raw, episode, rounds, directory, user_ref, entities, *, lookup=True, clarify=True
):
    archive = RoundHistory(raw, rounds)
    _save(directory / "rounds.json", describe_rounds(rounds))
    owners = {}
    for r in rounds:
        for rid in r.members:
            owners.setdefault(rid, []).append(r)
    allowed_queries = _originating_queries(raw)
    items, unique = [], set()
    for r in rounds:
        path = directory / r.id
        path.mkdir(parents=True)
        view = {**raw, "records": [archive.records[rid] for rid in r.members]}
        session = VehicleRawDataParser().parse(view)
        [local] = EpisodeBuilder().build(session)
        claim = build_vehicle_claim_episode(session, local)
        local_result = extractor.extract_episode(
            local, claim, user_ref, view, entities, path, originating_queries=allowed_queries
        )
        members = set(r.members)
        first_external = next(
            (pos for rid, pos in archive.positions.items() if rid not in members), len(archive.positions)
        )
        cache, decisions = {}, []
        call_count = 0

        def call(messages, schema):
            nonlocal call_count
            call_count += 1
            return extractor.client.complete_schema_messages(
                messages, schema, trace_dir=path / "lookup" / f"{call_count:04}"
            )

        for item in local_result.items:
            anchor = item.source_query.raw_event_id if item.source_query else item.raw_event_ids[-1]
            others = [other.action for other in owners[anchor] if other.id != r.id]
            if not _in_scope(item, r.action, others, call):
                continue
            original = archive.records[anchor]["trigger"]["detail"]
            if others and anchor == r.members[0]:
                original = r.action
            queries = []
            if lookup and first_external < archive.positions[anchor]:
                question = _missing(item, original, call)
                if question:
                    queries.append((anchor, question))
            if lookup:
                feedback = cancellation_report_record(item, archive.records)
                if feedback:
                    queries.append((feedback, "对应的取消指令"))
            citations = []
            for source_record, question in queries:
                key = (source_record, question)
                if key not in cache:
                    cache[key] = archive.resolve(r.id, source_record, question, call)
                returned, steps = cache[key]
                citations.extend(returned)
                decisions.append(
                    {
                        "current": source_record,
                        "question": question,
                        "steps": steps,
                        "sources": [asdict(c) for c in returned],
                    }
                )
            completed = _attach(item, citations, archive, episode)
            identity = completed.model_dump_json(exclude={"context"})
            if identity not in unique:
                items.append(completed)
                unique.add(identity)
        _save(path / "source-decisions.json", decisions)
    combined = L2Result(items=items)
    if clarify:
        combined = apply_later_clarifications(combined, raw, episode)
    _save(directory / "result.json", combined.model_dump(mode="json"))
    return combined
