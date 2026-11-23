"""Read a result reported at its originating vehicle dialogue event."""
import json
import re

from limem.raw_data_parser.vehicle_protocol import flatten_and_validate


def pure_vehicle_report(record, reports):
    trigger = record.get("trigger") or {}
    if not reports or trigger.get("actor") not in {"agent", "system"}:
        return False
    detail = re.sub(r"^(?:车机|系统)(?:反馈|播报|回答|回应|提示|复述)?\s*[:：]\s*", "", trigger.get("detail", "")).strip()
    tts = record['device_tree']['cabin']['dialogue']['tts']
    return detail.strip('“”「」"。 ') == tts.strip('“”「」"。 ')


def current_tts_clauses(record):
    trigger = record.get("trigger") or {}
    if trigger.get("eventType") != "DialogueEvent":
        return []
    tts = record["device_tree"].get("cabin", {}).get("dialogue", {}).get("tts")
    if not tts:
        return []
    payload = flatten_and_validate(trigger.get("payload", {}), location="spoken feedback")
    if payload.get("cabin.dialogue.tts") != tts:
        return []
    if trigger.get("actor") not in {"agent", "system"}:
        quote = re.compile(r"(?:车机|系统)(?:反馈|回应|回答)?\s*[:：]\s*[“「\"]?\s*" + re.escape(tts))
        if not quote.search(trigger.get("detail", "")):
            return []
    return [s.strip() for s in re.split(r"[。；;]", tts) if s.strip()]


_NUMBER = re.compile(r"(?:\d+(?:\.\d+)?|[零一二两三四五六七八九十百]+)\s*(?:℃|度|[%％]|档|挡|公里|分钟|千瓦)")
_FAILURE = re.compile(r"失败|未成功|未能|无法(?:调节|调整|执行|完成|启动|打开|关闭|播放|接通|连接)|无人接听|未接通|执行中断")
_NONCURRENT = re.compile(r"如果|一旦|假如|可能|是否|[？?]|避免|未发生|没有失败|并未失败|上一次|此前|上次|已恢复正常|已重试成功")


def is_reported_failure(report):
    if _NONCURRENT.search(report):
        return False
    for match in _FAILURE.finditer(report):
        if match[0] == "未接通" and report[:match.start()].endswith(("尚", "还", "仍")):
            continue
        if re.match(r"的(?:呼叫|电话|通话)", report[match.end():]):
            continue
        return True
    return False


_COMPLETED = re.compile(r"已(?:经)?[^，,；;。]{0,12}?(?:启用|开启|打开|关闭|接通|切换|设为|设置为|调至|调到|调整|规划|恢复播放|暂停|锁定|解锁|启动|取消|停止)")
_ACTUAL = re.compile(r"(?:设为|到|至|为)\s*(" + _NUMBER.pattern + r")")


def completed_settings(report):
    if _NONCURRENT.search(report):
        return []
    clauses = [s.strip() for s in re.split(r"[，,]", report) if s.strip()]
    leading, claims = [], []
    for clause in clauses:
        if _COMPLETED.search(clause) and not re.search(r"已记录|已记下|未能|未成功|未接通|失败", clause):
            body = "，".join([*leading, clause])
            value = _ACTUAL.search(clause)
            claims.append((body, value[1] if value else None))
            leading = []
        elif claims and re.search(r"保持|仍然|不变", clause):
            body, value = claims[-1]
            claims[-1] = (body+"，"+clause, value)
        elif not claims and clause not in {"好的", "收到", "明白"}:
            leading.append(clause)
    return claims


def pure_report_parts(report):
    """Keep contiguous pieces of this source, including qualifications after a result."""
    known = completed_settings(report)
    if len(known) < 2:
        return [(report, known[0][1] if known else None)]
    anchors = [m.start() for m in re.finditer(r"[^，,]+", report) if completed_settings(m[0])]
    starts = [0, *anchors[1:]]
    ends = [*starts[1:], len(report)]
    return [(report[a:b].strip("，, "), value) for a, b, (_, value) in zip(starts, ends, known, strict=True)]


_STATE = ("读取当前车机的原话。启动、正在进行、实际完成或报告故障的具体操作可以记录。"
          "选择‘已发生’时，从原话逐字复制一段能单独说明实际操作的内容。"
          "提问、礼貌答复、只确认听懂、约定以后再做都选‘其他’，依据填空。")
_STATE_SHAPE = {"type": "object", "properties": {
    "类别":{"type":"string","enum":["已发生","其他"]}, "依据":{"type":"string"}},
    "required": ["类别","依据"], "additionalProperties":False}
_STATE_EXAMPLES = (
    ("风扇已调到三档，灯保持关闭。", "风扇已调到三档"),
    ("好的，先记着，等你确认再做。", ""),
    ("星期五的取件提醒已经建立。", "取件提醒已经建立"),
    ("说的是李诚还是李晨？", ""),
    ("已向客服发起呼叫，正在响铃。", "已向客服发起呼叫"),
    ("收到，是后排右侧。", ""),
    ("下载没有成功，网络已断开。", "下载没有成功"),
    ("刚才那次没接听的电话，我不会自动重拨。", ""),
    ("路径已生成，尚未开始语音引导。", "路径已生成"),
)
_DEFERRED = re.compile(r"(?:先不|暂时不|暂不|暂未|尚未|还没|还未)(?:执行|操作|启动|调节|调整)")
_ACTUAL_PROGRESS = re.compile(r"已|完成|开始|正在|成功|保存了|建立了|创建了")


def reports_user_outcome(call, stage, report, _full_tts, _earlier_requests):
    source = report
    if source.endswith(("？", "?")):
        # A final question can follow a separate assertion in one spoken sentence.
        source = "，".join(re.split(r"[，,]",source)[:-1])
    if _DEFERRED.search(source):
        clauses = re.split(r"[，,]", source)
        source = "，".join(clause for clause in clauses
                          if not _DEFERRED.search(clause) and _ACTUAL_PROGRESS.search(clause))
    if not source:
        return False
    if is_reported_failure(source):
        return True
    messages = [{"role":"system","content":_STATE}]
    for utterance, span in _STATE_EXAMPLES:
        label = {"类别":"已发生" if span else "其他","依据":span}
        messages.extend([{"role":"user","content":utterance},
                         {"role":"assistant","content":json.dumps(label,ensure_ascii=False)}])
    messages.append({"role":"user","content":source})
    answer = call(stage, messages, _STATE_SHAPE)
    span = answer["依据"].strip()
    return answer["类别"] == "已发生" and bool(span) and span in source


def confirmed_reports(record, reports):
    if not reports:
        return []
    trigger = record["trigger"]
    detail = trigger.get("detail", "")
    # A vehicle feedback field can also state the old value before the change.
    introduction = re.match(r"^(?:系统|车机)(?:反馈|播报)\s*[:：]\s*[“\"]?", detail)
    if trigger.get("actor") in {"agent", "system"} and introduction:
        body = detail[introduction.end():].strip("。 ”\"")
        reports = [s for s in re.split(r"[。；;]", body) if s]
    return [entry for report in reports for entry in completed_settings(report)]

_PAIR = (
    "先逐项比较之前提出的请求与车机反馈。只能选择明确符合反馈中设备、位置或内容的那一项。"
    "出现不同设备时选择零。仅有一项也要核对。请求中的设定值和实际结果允许不同。"
    "填写请求编号，有歧义或没有相应请求填0。实际值只选取本条播报明确报告的结果，"
    "例如“开到50%失败，仍为12%”选择12%。内容、失败原因或未执行均可没有数值，填无。"
)


def result_choice(call, stage, report, requests):
    choices = list(dict.fromkeys(m[0] for m in _NUMBER.finditer(report)))
    fields = {"请求":{"type":"string","enum":[str(i) for i in range(len(requests) + 1)]},
              "实际值":{"type":"string","enum":["无", *choices]}}
    schema = {"type":"object","properties":fields,"required":list(fields),"additionalProperties":False}
    data = {"车机反馈": report, "此前请求": {str(i):text for i,text in enumerate(requests,1)}}
    answer = call(stage, [{"role":"system","content":_PAIR},
                          {"role":"user","content":json.dumps(data, ensure_ascii=False)}], schema)
    index = int(answer["请求"])
    return (index - 1 if index else None), (None if answer["实际值"] == "无" else answer["实际值"])
