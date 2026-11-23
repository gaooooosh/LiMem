"""Group original vehicle Records by the action that started, continued or ended."""

from dataclasses import asdict, dataclass
import json
import re

from .utterance_parts import auto_setting_source, read_parts
from .spoken_results import current_tts_clauses
from .vehicle_action_topics import can_continue, compatible, feedback_phase, separate_controls, topics


def uses_action_rounds(record_count: int) -> bool:
    return record_count > 10


@dataclass
class ActionRound:
    id: str
    previous: str | None
    action: str
    members: list[str]
    ended_at: int | None = None  # Position in the original records array.


class RoundTable:
    def __init__(self):
        self.rounds: list[ActionRound] = []

    def candidates(self, position):
        return [r for r in self.rounds if r.ended_at is None or position == r.ended_at + 1]

    def apply(self, position, record_id, joins, starts):
        available = {r.id: r for r in self.candidates(position)}
        for key, ended in joins:
            if key not in available:
                raise ValueError(f"unavailable round at {record_id}: {key}")
            r = available.pop(key)
            r.members.append(record_id)
            if ended and r.ended_at is None:
                r.ended_at = position
        for action, ended in starts:
            if not action.strip():
                raise ValueError(f"empty action at {record_id}")
            prev = self.rounds[-1].id if self.rounds else None
            self.rounds.append(
                ActionRound(
                    f"T{len(self.rounds)}", prev, action.strip(), [record_id], position if ended else None
                )
            )


def _object(properties):
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


_MANUAL = re.compile(
    r"(?:驾驶员|车主|乘员|乘客|主驾|副驾|后排).{0,16}(?:手动|按下|触控|点击|点开|拨动|拿起|放下|下车|上车)"
)
_OBSERVE = """判断最新一条车机或车辆原文是否描述指定动作的进展或本次结果。输出一个类别。
进展：正在执行、询问参数、等待、反馈尚未执行。完成：本次明确成功、失败或取消。无关：其他动作、背景、持续保持的静态读数或已经报告过的结果。
同一句可以报告几个动作，只判断给出的那一项。设备、座位和具体操作需要对应。"""
_OBS_EXAMPLES = [
    ({"动作": "播放歌曲", "本条": "系统正在打开天窗。"}, "无关"),
    ({"动作": "打开天窗", "本条": "系统正在打开天窗和遮阳帘。"}, "进展"),
    ({"动作": "降低音量", "本条": "音量调整失败，保持原音量。"}, "完成"),
    ({"动作": "打开天窗", "本条": "天窗开度仍是零，尚未执行。"}, "进展"),
    ({"动作": "打开天窗", "本条": "车门关闭，天窗开度长期保持零。"}, "无关"),
    ({"动作": "打开天窗", "本条": "天窗已打开到50%。"}, "完成"),
]
_PLACE = """判断这段人物原话或操作延续已有的哪一次动作。延续必须是同一操作的澄清、补充或执行。
另一个独立请求、操作、更新目标或首次表达选择“新建”。不同设备分别处理。与动作无关的客套话可跳过。
只取一个选项。请求、等待或正在操作的阶段填进行中，明确已执行、已失败、已取消填完成。"""
_STATUS = {"type": "string", "enum": ["进行中", "完成"]}


def _messages(task, data, examples=()):
    messages = [{"role": "system", "content": task}]
    for question, answer in examples:
        messages.extend(
            [
                {"role": "user", "content": json.dumps(question, ensure_ascii=False)},
                {"role": "assistant", "content": json.dumps({"判断": answer}, ensure_ascii=False)},
            ]
        )
    return [*messages, {"role": "user", "content": json.dumps(data, ensure_ascii=False)}]


def _human_parts(call, stage, text):
    controls = separate_controls(text)
    if len(controls) > 1:
        yield from controls
        return
    for clause in re.split(r"(?:并且|同时|并)(?=(?:关闭|打开|开启|设置|拨打|取消|启动|调整|修改))", text):
        if clause.strip():
            for part in read_parts(call, stage, clause):
                if part.text.strip():
                    setting = auto_setting_source(clause, part)
                    yield part.text.rstrip("。 ") + setting if setting else part.text


_DIRECT_ANSWER = re.compile(
    r"^(?:不(?:用|需要|要)(?:调|改|开|关|了)|不用[，。]|不要[，。]|无需|可以[，。]|好的|是的|对[，。]|就(?:开|调|设)|(?:开|调|设)到|[零一二两三四五六七八九十\d]+(?:度|档|成|%))"
)
_DECLINE = re.compile(r"^(?:不用|不需要|不要|无需)")


def _reply_state(action, replies, single_part):
    """Read the car's confirmed reply on the same Record as the speaker's request."""
    relevant = [
        reply
        for reply in replies
        if single_part or (topics(action) & topics(reply) and compatible(action, reply))
    ]
    question = next((reply for reply in relevant if reply.endswith(("？", "?"))), None)
    if question:
        return False, question
    for reply in relevant:
        if feedback_phase(action, reply) == "完成":
            return True, None
        if re.search(r"记下了|已(?:经)?(?:记下|记录)|已经?把.{1,16}(?:设为|调到|关闭|打开)", reply):
            return True, None
        if action.endswith(("？", "?")) and not re.search(r"正在|还在|查询中|请稍|等一下", reply):
            return True, None
    return None, None


def group_records(raw, required_ids, call):
    state = RoundTable()
    seen = set()
    open_questions = {}
    for position, record in enumerate(raw["records"]):
        tr = record.get("trigger")
        if not tr or record.get("type") in {"SessionStart", "SessionEnd"}:
            continue
        actor = tr.get("actor")
        rid = record["record_id"]
        natural = tr.get("detail") or ""
        if not natural:
            natural = json.dumps(tr.get("payload") or {}, ensure_ascii=False)
        dialogue = record["device_tree"].get("cabin", {}).get("dialogue", {})
        query = dialogue.get("query") or ""
        identity = (query, dialogue.get("request_time"))
        fresh = bool(
            query
            and identity not in seen
            and tr.get("eventType") == "DialogueEvent"
            and actor not in {None, "system", "agent"}
        )
        if query:
            seen.add(identity)
        human = (
            actor not in {None, "system", "agent"} or rid in required_ids or bool(_MANUAL.search(natural))
        )
        stage = f"record-{position + 1:03}"
        candidates = state.candidates(position)
        joins, starts = {}, []
        if human:
            parts = list(_human_parts(call, stage, query if fresh else natural))
            replies = current_tts_clauses(record)
            for n, text in enumerate(parts):
                answers = [
                    r
                    for r in candidates
                    if r.ended_at is None
                    and r.id in open_questions
                    and _DIRECT_ANSWER.search(text)
                    and compatible(open_questions[r.id], text)
                ]
                if len(answers) == 1:
                    r = answers[0]
                    closed, followup = _reply_state(text, replies, len(parts) == 1)
                    joins[r.id] = bool(closed or (_DECLINE.search(text) and not followup))
                    del open_questions[r.id]
                    if followup:
                        open_questions[r.id] = followup
                    continue
                relevant = [r for r in candidates if r.ended_at is None and can_continue(r.action, text)]
                for r in answers:
                    if r not in relevant:
                        relevant.append(r)
                options = ["新建", *(r.id for r in relevant)]
                if rid not in required_ids:
                    options.append("跳过")
                shape = _object({"归属": {"type": "string", "enum": options}, "阶段": _STATUS})
                context = {"本段原文": text, "已有动作": {r.id: r.action for r in relevant}}
                if answers:
                    context["待回答的车机追问"] = {r.id: open_questions[r.id] for r in answers}
                result = call(f"{stage}-part-{n}", _messages(_PLACE, context), shape)
                target = result["归属"]
                # A spoken request or clarification cannot supply its own execution result.
                ended = result["阶段"] == "完成" and (
                    not fresh or bool(re.search(r"已经|刚刚.{1,10}了|已完成|已取消", text))
                )
                closed, followup = _reply_state(text, replies, len(parts) == 1)
                if closed is not None:
                    ended = closed
                if target == "新建":
                    key = f"T{len(state.rounds) + len(starts)}"
                    starts.append((text, ended))
                elif target != "跳过":
                    key = target
                    joins[target] = joins.get(target, False) or ended
                else:
                    continue
                if followup:
                    open_questions[key] = followup
                elif ended or target in {r.id for r in answers}:
                    open_questions.pop(key, None)
        else:
            for r in candidates:
                question = {"动作": r.action, "本条": natural}
                schema = _object({"判断": {"type": "string", "enum": ["无关", "进展", "完成"]}})
                result = feedback_phase(r.action, natural)
                if result is None:
                    result = call(f"{stage}-{r.id}", _messages(_OBSERVE, question, _OBS_EXAMPLES), schema)[
                        "判断"
                    ]
                if result != "无关":
                    joins[r.id] = result == "完成"
        state.apply(position, rid, joins.items(), starts)
    return state.rounds


def describe_rounds(rounds):
    return [asdict(r) for r in rounds]
