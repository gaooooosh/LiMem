"""Partition an utterance at source offsets. Every selected span retains its wording."""
from dataclasses import dataclass
import json
import re


@dataclass(frozen=True)
class UtterancePart:
    start: int
    end: int
    text: str
    corrected: bool


# Separators inside quoted speech or a title belong to that literal.
_SEPARATOR = re.compile(r'“[^”]*”|「[^」]*」|《[^》]*》|"[^"]*"|[，。！？；、!?;]+|(?<!\d),|,(?!\d)')
_CODES = {"A": "另起一项", "B": "同一项", "C": "同一项的纠正"}
_VALUE = r"(?:\d+(?:\.\d+)?|[零一二两三四五六七八九十百]+)"
_SEAT = r"(?:主驾|副驾|后排|前排|左侧|右侧)"
_SET = r"(?:给我|给|设为|设到|调到|调成|开到|用)?"
_ENDING = r"(?:就行|就好|即可)?"
# The protocol distinguishes HVAC target temperature and fan speed. Each
# short phrase must name its setting (or seat and temperature unit) and value.
_HVAC_SETTINGS = {
    "temperature": re.compile(rf"(?:{_SEAT}(?:目标温度|温度|空调)?|(?:目标温度|温度|空调)){_SET}{_VALUE}(?:度|℃){_ENDING}"),
    "fan_speed": re.compile(rf"{_SEAT}?(?:风量|风速){_SET}{_VALUE}[档挡]{_ENDING}"),
}


def _named_setting(clause):
    compact = "".join(clause.split())
    return next((name for name, expr in _HVAC_SETTINGS.items() if expr.fullmatch(compact)), None)


_AUTO_POLICY = re.compile(r"(?:请)?(?:别|不要|禁止)(?:再|擅自)?自动(?:调高|调低|升高|降低)(?:了)?")


def auto_setting_source(text, part):
    if not part.start or not _AUTO_POLICY.fullmatch(part.text.strip('。 ')):
        return None
    previous = text[:part.start].rstrip(" ，,、")
    spans = _atoms(previous)
    if not spans:
        return None
    left, right = spans[-1]
    clause = previous[left:right]
    kind = _named_setting(clause)
    if not kind:
        return None
    if "空调" in previous:
        return "空调设置"
    return "风量" if kind == "fan_speed" else "目标温度"
_FIELDS = ("前段对象", "前段操作或取值", "后段对象", "后段操作或取值")
_SCHEMA = {"type": "object", "properties": {
    **{key: {"type": "string"} for key in _FIELDS},
    "选择": {"type": "string", "enum": list(_CODES)}},
    "required": [*_FIELDS, "选择"], "additionalProperties": False}
_TASK = (
    "判断前后两段是否各提出了一个可单独执行的要求。分别从每段逐字复制动作对象以及要求的操作或取值。"
    "缺少该项就填空字符串。给出理由、条件、解释或同义重复的一段不单独执行。"
    "A=两项独立要求，B=同一件事或补充说明，C=纠正先前的值或排除被误解的选项。"
    "不能从完整原话的另一段借词填入本段。"
)
_EXAMPLES = (
    ("把灯打开，门也锁好。", "把灯打开", "门也锁好", ("灯","打开","门","锁好"), "A"),
    ("我想看看表，把灯打开。", "我想看看表", "把灯打开", ("","","灯","打开"), "B"),
    ("去新的那座剧院，不是旧馆。", "去新的那座剧院", "不是旧馆", ("新的那座剧院","去","",""), "C"),
    ("把椅背立起来，坐垫升两级。", "把椅背立起来", "坐垫升两级", ("椅背","立起来","坐垫","升两级"), "A"),
    ("水壶烧好后，再提醒我。", "水壶烧好后", "再提醒我", ("","","我","提醒"), "B"),
    ("先保存文档，接着发送邮件。", "先保存文档", "接着发送邮件", ("文档","保存","邮件","发送"), "A"),
)


def _atoms(text):
    spans = []
    start = 0
    for m in _SEPARATOR.finditer(text):
        if m.group()[0] in '“「《"':
            continue
        if text[start:m.start()].strip():
            spans.append((start, m.start()))
        start = m.end()
    if text[start:].strip():
        spans.append((start, len(text)))
    return spans


def group_utterance(text, classify):
    spans = _atoms(text)
    if len(spans) <= 1:
        return [UtterancePart(0, len(text), text, False)]
    start, end = spans[0]
    corrected = False
    parts = []
    for next_start, next_end in spans[1:]:
        label = classify(text[start:end], text[next_start:next_end])
        if label == "另起一项":
            parts.append(UtterancePart(start, end, text[start:end], corrected))
            start, corrected = next_start, False
        elif label == "同一项的纠正":
            corrected = True
        elif label != "同一项":
            raise ValueError(f"unknown utterance boundary label: {label}")
        end = next_end
    if not parts:
        return [UtterancePart(0, len(text), text, corrected)]
    parts.append(UtterancePart(start, end, text[start:end], corrected))
    return parts


def _source(text, left, right):
    return json.dumps({"完整原话": text, "前一段": left, "后一段": right}, ensure_ascii=False)


_INITIAL_CONDITION = re.compile(r"^\s*((?:(?:如果|要是|只要|当)[^，,。！？；;]+|[^，,。！？；;]+(?:的时候|期间|时|的话)))\s*[,，]")


def shared_conditions(text, parts, speaker):
    head = _INITIAL_CONDITION.match(text)
    if len(parts) < 2 or not head:
        return [None] * len(parts)
    condition = re.sub(r"^((?:如果|要是|只要|当)?)我(?!们)", lambda m:m[1]+speaker, head[1])
    end = re.search(r"[。！？；;]|(?:如果|要是|只要|否则)", text[head.end():])
    stop = head.end()+end.start() if end else len(text)
    return [condition if part.start < stop and part.end > head.end() else None for part in parts]


def read_parts(call, stage, text):
    examples = [{"role": "system", "content": _TASK}]
    for full, left, right, evidence, label in _EXAMPLES:
        examples.extend([{"role": "user", "content": _source(full, left, right)},
                         {"role": "assistant", "content": json.dumps(
                             {**dict(zip(_FIELDS,evidence)), "选择": label}, ensure_ascii=False)}])
    boundary_no = 0
    def classify(left, right):
        nonlocal boundary_no
        boundary_no += 1
        start, end = _atoms(left)[-1]
        first = _named_setting(left[start:end])
        second = _named_setting(right)
        if first is not None and _AUTO_POLICY.fullmatch(right.strip()):
            return "另起一项"
        if first is not None and second is not None and first != second:
            return "另起一项"
        messages = [*examples, {"role": "user", "content": _source(text, left, right)}]
        answer = call(f"{stage}-boundary-{boundary_no}", messages, _SCHEMA)
        label = _CODES[answer["选择"]]
        if label == "另起一项":
            for key, source in zip(_FIELDS, (left,left,right,right)):
                value = answer[key].strip()
                if not value or value not in source:
                    return "同一项"
        return label
    return group_utterance(text, classify)
