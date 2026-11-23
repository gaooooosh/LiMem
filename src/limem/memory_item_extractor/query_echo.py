"""Keep a current spoken query out of the human-operation reader's source."""
import re

from limem.raw_data_parser.vehicle_protocol import flatten_and_validate


REPORTING_MARK = re.compile(r'(?:(?:又|接着)?(?:说道?|问道?|回应|回答))?\s*[:：]\s*([“‘「『"]?)\s*$')
CLOSE_QUOTE = {"“": "”", "‘": "’", "「": "」", "『": "』", '"': '"'}
SENTENCE_END = "。！？!?；;\n"


def repeated_query_span(trigger, query):
    detail = trigger.get("detail", "")
    if not query or trigger.get("eventType") != "DialogueEvent" or trigger.get("actor") not in {"driver", "passenger", "rear"}:
        return None
    if detail.count(query) != 1:
        return None
    payload = flatten_and_validate(trigger.get("payload", {}), location="dialogue trigger")
    if payload.get("cabin.dialogue.query") != query or query in (payload.get("cabin.dialogue.tts") or ""):
        return None
    pos = detail.index(query)
    before = detail[:pos]
    mark = REPORTING_MARK.search(before)
    if not mark:
        return None
    attribution = re.split(r"[。！？；;，,\n]", before[:mark.start()])[-1].strip()
    if not attribution or attribution.startswith(("车机", "系统")):
        return None
    end = pos + len(query)
    if query[-1] not in SENTENCE_END and end < len(detail) and detail[end] in SENTENCE_END:
        end += 1
    if mark[1]:
        if not detail.startswith(CLOSE_QUOTE[mark[1]], end):
            return None
        end += 1
    elif query[-1] not in SENTENCE_END and end == pos + len(query) and detail[end:].strip():
        return None
    return mark.start(), end


def human_detail_sources(trigger, query, split, *, tts="", speaker_names=()):
    detail = trigger.get("detail", "")
    span = repeated_query_span(trigger, query)
    removed = []
    if span:
        start, end = span
        # Remove a bare speaker label. A phrase describing an action is retained.
        label = re.search(r"[^，,。！？；;“”「」\n]*$", detail[:start])
        if label and label[0].strip() in speaker_names:
            start = label.start()
        removed.append((start, end))
    if tts and trigger.get("eventType") == "DialogueEvent" and trigger.get("actor") in {"driver", "passenger", "rear"}:
        payload = flatten_and_validate(trigger.get("payload", {}), location="spoken exchange")
        if payload.get("cabin.dialogue.tts") == tts and detail.count(tts) == 1:
            reporting = re.search(r"(?:车机|系统)(?:反馈|回应|回答|问|说|播报)?\s*[:：]\s*([“「\"]?)\s*" + re.escape(tts), detail)
            if reporting:
                end = reporting.end()
                close = CLOSE_QUOTE.get(reporting[1])
                if not close or detail.startswith(close, end):
                    removed.append((reporting.start(), end + len(close or "")))
    if not removed:
        return split(detail), detail

    parts, context = [], []
    pos = 0
    for start, end in [*sorted(removed), (len(detail), len(detail))]:
        remainder = detail[pos:start]
        if remainder.strip():
            context.append(remainder)
            parts.extend((pos+a, pos+b, value) for a,b,value in split(remainder))
        pos = max(pos, end)
    return parts, "\n".join(context)
