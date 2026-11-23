"""Resolve a missing argument against earlier original Records of this Session."""

from dataclasses import asdict, dataclass
import json
import re

from .action_rounds import _object
from .vehicle_action_topics import compatible, topics
from .spoken_results import current_tts_clauses


@dataclass(frozen=True)
class Source:
    record_id: str
    round_ids: tuple[str, ...]
    detail: str
    actor: str


@dataclass(frozen=True)
class Citation:
    record_id: str
    path: str
    literal: str
    role: str


_CANCEL = re.compile(r"取消|撤销|撤掉|先不恢复")
_CANCEL_RESULT = re.compile(
    r"已(?:经)?(?:为.{1,12})?(?:取消|撤销|撤掉)|(?:取消|撤销|撤掉)(?:成功|完成|失败)|(?:无法|未能)(?:取消|撤销)"
)


def _cancel_command(text):
    if re.search(
        r"如果|假如|要是|(?:勿|别|不(?:要|用|必|能)|尚未|并未|没有)(?:再|去)?(?:取消|撤销|撤掉)", text
    ):
        return False
    return bool(_CANCEL.search(text)) and not re.search(r"(?:取消|撤销)(?:了[吗么]|过[吗么]|不了)", text)


def _same_cancel_target(feedback, instruction):
    named = set(re.findall(r"《([^》]+)》", feedback))
    ordered = set(re.findall(r"《([^》]+)》", instruction))
    return compatible(feedback, instruction) and not (named and ordered and named.isdisjoint(ordered))


def cancellation_report_record(item, records):
    """Identify the actual feedback when a memory includes a cancellation outcome."""
    if not _CANCEL_RESULT.search(item.statement):
        return None
    for rid in reversed(item.raw_event_ids):
        row = records[rid]
        trigger = row.get("trigger") or {}
        if trigger.get("actor") in {"agent", "system"}:
            if _CANCEL_RESULT.search(trigger.get("detail", "")):
                return rid
        elif any(_CANCEL_RESULT.search(text) for text in current_tts_clauses(row)):
            query = row["device_tree"].get("cabin", {}).get("dialogue", {}).get("query", "")
            # An instruction and its result on the same Record already share one citation.
            return None if _cancel_command(query) else rid
    return None


class RoundHistory:
    def __init__(self, raw, rounds):
        self.session_id = raw["session_id"]
        self.records = {r["record_id"]: r for r in raw["records"]}
        self.positions = {key: i for i, key in enumerate(self.records)}
        self.rounds = {r.id: r for r in rounds}

    def sources_before(self, round_id, anchor, *, local=False):
        current = self.rounds[round_id]
        cutoff = self.positions[anchor]
        owners = {}
        earlier = current.previous
        while earlier is not None:
            previous = self.rounds[earlier]
            for rid in previous.members:
                owners.setdefault(rid, []).append(previous.id)
            earlier = previous.previous
        result = []
        for rid, row in self.records.items():
            if self.positions[rid] >= cutoff:
                break
            if not local and rid in current.members:
                continue
            tr = row.get("trigger") or {}
            if tr.get("detail"):
                result.append(Source(rid, tuple(owners.get(rid, ())), tr["detail"], tr.get("actor", "")))
        return result

    def _media_fields(self, round_id, anchor):
        rows = self.sources_before(round_id, anchor, local=True)
        record = self.records[anchor]
        current = record.get("device_tree", {}).get("cabin", {}).get("media", {})
        keys = {"title": "作品名", "artist": "歌手", "album": "专辑"}
        citations = {}
        title = current.get("title")
        for src in reversed(rows):
            base = self.records[src.record_id]["trigger"].get("payload") or {}
            media = base.get("cabin.media", base.get("cabin", {}).get("media", {}))
            if not media:
                continue
            if not title:
                title = media.get("title")
            if not title or media.get("title") != title:
                continue
            for field, role in keys.items():
                value = media.get(field)
                if role not in citations and isinstance(value, str) and value and value in src.detail:
                    if current.get(field) and current[field] != value:
                        continue
                    prefix = (
                        "/trigger/payload/cabin.media/"
                        if "cabin.media" in base
                        else "/trigger/payload/cabin/media/"
                    )
                    citations[role] = Citation(src.record_id, prefix + field, value, role)
        return list(citations.values())

    def resolve(self, round_id, anchor, question, call):
        """Each follow-up opens an older source. The current round's members stay fixed."""
        found, trace = [], []
        before = anchor
        for_what = question
        while for_what:
            sources = self.sources_before(round_id, before, local=True)
            if not sources:
                break
            if for_what == "当前作品资料":
                media = self._media_fields(round_id, before)
                found.extend(media)
                trace.append(
                    {"before": before, "question": for_what, "returned": [asdict(c) for c in media]}
                )
                break
            if for_what == "对应的取消指令":
                feedback = self.records[before]["trigger"]["detail"]
                candidates = [
                    s
                    for s in sources
                    if s.actor not in {"agent", "system"}
                    and _cancel_command(s.detail)
                    and _same_cancel_target(feedback, s.detail)
                ]
                local = [s for s in candidates if s.record_id in self.rounds[round_id].members]
                candidates = local or [s for s in candidates if topics(feedback) & topics(s.detail)]
                if len(local) == 1:
                    selected = Citation(local[0].record_id, "/trigger/detail", local[0].detail, "取消指令")
                else:
                    selected = _read_one(call, for_what, self.records[before], candidates)
            else:
                candidates = _candidates(sources, for_what)
                selected = _read_one(call, for_what, self.records[before], candidates)
            trace.append(
                {
                    "before": before,
                    "question": for_what,
                    "candidates": [
                        {"record_id": s.record_id, "round_ids": s.round_ids} for s in candidates
                    ],
                    "returned": asdict(selected) if selected else None,
                }
            )
            if selected is None:
                break
            found.append(selected)
            if selected.role != "来源原文":
                break
            before = selected.record_id
            old_text = self.records[before]["trigger"]["detail"]
            for_what = earlier_question(old_text)
        return found, trace


_REFERENCE = re.compile(
    r"刚才|刚刚|之前|此前|先前|原来|原先|原来的|当时|原设置|上次|那(?:个|位|份|项|条|张|首|场|次)|这(?:位|场|份|首)|取消|撤销|撤掉|先不恢复"
)


def earlier_question(text):
    if re.search(r"(?:当前|现在|正播|这|那).{0,4}(?:首|单曲)|整张.{0,3}专辑", text):
        return "当前作品资料"
    if re.search(
        r"日程.{0,10}(?:这场|那场|活动|会议).{0,12}主持|(?:这场|那场)(?:活动|会议).{0,5}主持", text
    ):
        return "日程卡上的活动名称"
    if re.search(r"(?:这位|那位|刚才.{0,3})(?:主持人|负责人|联系人)", text):
        return "此前提到这位人物的请求"
    if re.search(r"取消|撤销|撤掉|先不恢复", text):
        if re.search(r"媒体|播[放客]|续播|音乐|歌曲|恢复", text):
            return "原先请求播放的节目"
        if re.search(r"导航|路线", text):
            return "原先请求导航的地点"
        return "此前发起的、现在要取消的请求"
    return "前文指代的对象或原值" if _REFERENCE.search(text) else None


def _candidates(sources, question):
    # A display can establish an activity or a value; an original request has a human speaker.
    if question == "日程卡上的活动名称":
        return [s for s in sources if re.search(r"日程|会议|活动|展览|课程", s.detail)]
    if question in {
        "原先请求播放的节目",
        "原先请求导航的地点",
        "此前提到这位人物的请求",
        "此前发起的、现在要取消的请求",
    }:
        choices = [
            s
            for s in sources
            if s.actor not in {"system", "agent"} and not re.search(r"取消|撤销|撤掉", s.detail)
        ]
        if question == "原先请求播放的节目":
            return [s for s in choices if re.search(r"播放|续播|节目|歌曲|音乐|媒体", s.detail)]
        if question == "原先请求导航的地点":
            return [s for s in choices if re.search(r"导航|路线|带我去|怎么走", s.detail)]
        if question == "此前提到这位人物的请求":
            return [s for s in choices if re.search(r"主持|负责|联系|他|她", s.detail)]
        return choices
    return sources


def _read_one(call, question, anchor, candidates):
    if not candidates:
        return None
    text = anchor["trigger"]["detail"]
    if question == "原先请求播放的节目":
        matches = [
            s for s in candidates if re.search(r"(?:播放|续播|播一下|接着播).{0,12}《[^》]+》", s.detail)
        ]
    elif question == "原先请求导航的地点":
        matches = [
            s
            for s in candidates
            if re.search(r"(?:去|到|前往|导航至).{1,40}(?:导航|路线)|导航到.{1,25}", s.detail)
        ]
    elif question == "此前提到这位人物的请求":
        role = re.search(r"(主持人|负责人|联系人)", text)
        matches = [s for s in candidates if role and role[0] in s.detail]
    elif question == "日程卡上的活动名称":
        matches = [
            s for s in candidates if re.search(r"(?:日程卡|日程栏|日程页|活动名).{0,12}[“《]", s.detail)
        ]
    else:
        matches = []
    if len(matches) == 1:
        return _citation(call, question, matches[0])
    if matches:
        candidates = matches
    # Page by source time so an arbitrary long Session never enters a single prompt.
    newest_first = list(reversed(candidates))
    for offset in range(0, len(newest_first), 12):
        page = newest_first[offset : offset + 12]
        data = {
            "所问": question,
            "当前原文": anchor["trigger"]["detail"],
            "选项": {str(i): s.detail for i, s in enumerate(page, 1)},
        }
        choices = ["0", *data["选项"]]
        schema = _object({"选择": {"type": "string", "enum": choices}})
        messages = [
            {
                "role": "system",
                "content": "选能直接回答所问的原始记录。选的是原请求或实际显示的对象。已排除的对象不能选；没有依据选0。",
            },
            {"role": "user", "content": json.dumps(data, ensure_ascii=False)},
        ]
        number = int(call(messages, schema)["选择"])
        if not number:
            continue
        return _citation(call, question, page[number - 1])
    return None


def _citation(call, question, src):
    if question == "对应的取消指令":
        return Citation(src.record_id, "/trigger/detail", src.detail, "取消指令")
    quoted = re.findall(r"《[^》]+》|(?<=“)[^”]+(?=”)", src.detail)
    if "节目" in question:
        quoted = [q for q in quoted if q.startswith("《")]
    if len(quoted) == 1 and question in {"日程卡上的活动名称", "原先请求播放的节目"}:
        return Citation(
            src.record_id, "/trigger/detail", quoted[0], "所指活动" if "活动" in question else "节目"
        )
    if question == "前文指代的对象或原值" or (
        question == "原先请求导航的地点" and not earlier_question(src.detail)
    ):
        schema = _object({"摘录": {"type": "string"}})
        messages = [
            {
                "role": "system",
                "content": "从给出的单条原文逐字摘录所指的具体名称或数值。无法确定填空字符串。",
            },
            {
                "role": "user",
                "content": json.dumps({"所问": question, "原文": src.detail}, ensure_ascii=False),
            },
        ]
        value = call(messages, schema)["摘录"].strip()
        if not value or value not in src.detail or value in {"他", "她", "那个", "这里", "原来的", "当前"}:
            return None
        return Citation(src.record_id, "/trigger/detail", value, "此前所指")
    return Citation(src.record_id, "/trigger/detail", src.detail, "来源原文")
