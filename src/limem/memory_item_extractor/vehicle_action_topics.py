"""Match explicit vehicle controls to their own progress and result clauses."""

import re


_FIELDS = {
    "temperature": r"目标温度|调温|设温|温度|空调.{0,6}(?:\d|[一二三四五六七八九十]+)度|调到.{1,5}度|[主副]驾.{0,5}\d+(?:\.\d+)?度",
    "fan": r"风量|风速|风挡",
    "airflow_direction": r"出风|风向|风朝|对着吹|直吹|送风方向",
    "hvac_auto_off": r"空调.{0,6}自动关(?:闭|掉)?",
    "hvac_settings": r"空调设置(?!为|到|成)",
    "ventilation": r"通风",
    "heating": r"加热",
    "window": r"车窗|[前后左右]窗|开度|这扇窗",
    "volume": r"音量",
    "media": r"媒体|播客|播放|续播|这首|这集|这张专辑|节目|歌单",
    "navigation": r"导航|路线|目的地|终点",
    "phone": r"电话|通话|拨号|拨打|接听",
    "reminder": r"提醒|日程|定时",
}
_POSITION = {
    "driver": r"主驾|左前|前排左",
    "passenger": r"副驾|右前|前排右",
    "rear_left": r"左后|后排左",
    "rear_right": r"右后|后排右",
}
_LOCAL = {"temperature", "ventilation", "heating", "window", "airflow_direction", "hvac_auto_off"}
_PARTS = re.compile(
    r"[。；;，,]|(?:并且|同时|并|和)(?=(?:关闭|打开|开启|调节|调整|设置|启动|取消|降低|升高))"
)
_LIMIT = re.compile(r"不用(?:动|开|调|加热)?(?:了)?$|先不用|不要变|别动|保持原样")
_OPERATE = re.compile(
    r"调整|调到|调成|开|关|设|取消|播放|续播|导航|拨|打电话|收藏|提醒我|降|升|\d\s*(?:度|℃|档|挡|%)"
)
_PENDING = re.compile(
    r"尚未|还未|还没有.{0,5}(?:收到|执行|完成)|未检测到|正在|准备|处理中|过程中|还在|查询中|仍在查询|等待|需要的开度|可以告诉|要调到|请确认"
)
_ENDED = re.compile(
    r"失败|无法|未能|异常.{0,8}无法|已取消|(?:已|已经)(?:从|经|经调整|经调|经开)?[^，。；]{0,8}(?:调|降|升|开|关|设|恢复|取消|启动|执行|规划|完成|接通|结束|播放)|(?:调整|操作|打开|关闭|调节|调温|车窗|温度)(?:完成|完毕|成功|完了)|调完|已.{0,3}到|调到位"
)


def topics(text):
    found = {name for name, pattern in _FIELDS.items() if re.search(pattern, text)}
    if "volume" in found:
        found.difference_update({"media", "navigation"})
    return found


def _seats(text):
    return {key for key, p in _POSITION.items() if re.search(p, text)}


def compatible(action, text):
    first, second = topics(action), topics(text)
    if first and second and first.isdisjoint(second):
        return False
    a, b = _seats(action), _seats(text)
    return not (first & second & _LOCAL and a and b and a.isdisjoint(b))


def can_continue(action, text):
    if not compatible(action, text):
        return False
    a, b = topics(action), topics(text)
    if a & b:
        return True
    if re.search(r"^(?:我是|我叫)|大家也叫我|新调到", text):
        return False

    def pairs(value):
        return {
            word[i : i + 2]
            for word in re.findall(r"[\u3400-\u9fff]{2,}", value)
            for i in range(len(word) - 1)
        } - {"帮我", "给我", "我要", "一下", "把它", "先把", "可以", "好的"}

    if pairs(action) & pairs(text):
        return True
    return bool(
        re.search(
            r"^(?:对[，。]|是的|不是|刚才|刚刚|那先|等一下|明白|好[，。]|就那个|就是|再(?:开|调|高|低)|[零一二两三四五六七八九十\d]+[.度档成])",
            text.strip("“”「」 "),
        )
    )


def separate_controls(text):
    """Split named, separately operable controls; keep restrictions with the request."""
    fragments = [s.strip() for s in _PARTS.split(text) if s.strip()]
    distinct = set()
    parts = []
    for piece in fragments:
        fields = topics(piece)
        if (
            parts
            and fields
            and distinct
            and fields.isdisjoint(distinct)
            and _OPERATE.search(parts[-1])
            and _OPERATE.search(piece)
            and not _LIMIT.search(piece.strip("。 ”"))
        ):
            parts.append(piece)
            distinct = fields
        else:
            if parts:
                parts[-1] += "，" + piece
            else:
                parts.append(piece)
            distinct |= fields
    return parts if len(parts) > 1 else [text]


def feedback_phase(action, detail):
    """Return a decision only when a named control or status supplies it."""
    requested = topics(action)
    if not requested:
        return None
    fragments = [p.strip() for p in re.split(r"[。；;，,]", detail) if p.strip()]
    evidence = []
    for i, part in enumerate(fragments):
        if not (requested & topics(part)) or not compatible(action, part):
            continue
        following = fragments[i + 1] if i + 1 < len(fragments) and not topics(fragments[i + 1]) else ""
        evidence.append(part + "，" + following)
    if not evidence:
        return "无关" if topics(detail) else None
    if any(_PENDING.search(text) for text in evidence):
        return "进展"
    if any(_ENDED.search(text) for text in evidence):
        return "完成"
    if any(
        re.search(r"仍|保持|当前|显示|持续|处于|一直|稳在|等级为|现在为|开度为", text) for text in evidence
    ):
        return "无关"
    return None
