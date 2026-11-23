"""v6 G task messages; copied from the accepted, recorded experiment."""
import json

STRING_SCHEMA = {'type': 'object', 'properties': {'答案': {'type': 'string'}}, 'required': ['答案'], 'additionalProperties': False}

BOOL_SCHEMA = {'type': 'object', 'properties': {'答案': {'type': 'string', 'enum': ['有', '没有']}}, 'required': ['答案'], 'additionalProperties': False}

SYSTEM = '只根据提供的来源回答具体问题，不补造事实。只输出JSON。'

READ_SYSTEM = '根据提供的原文回答问题。只输出JSON。不要补充原文没有表达的内容。'

HUMAN = '这句话有没有明确写人做出的行为？查看、确认、手动调整、提出请求或取消都算。纯位置、独自在车内、车辆或设备状态不算。不能推测有人操作。\n只输出JSON，答案填写“有”或“没有”。\n原文：'

def reader_prompt(query, speaker):
    return f'将下面原话逐项改写成第三人称陈述，说明说话人提出了什么请求、取消了什么，或陈述了什么事实。用“{speaker}请求……”表达请求。每件事单独一项。\n说话人：{speaker}\n输出格式：{{"答案":"完整句子"}}\n原话：{query}'

def operation_prompt(trigger):
    return '来源已经明确发生了一次操作。根据事件说明和本次操作payload，用一句话写出实际做了什么。payload只是这次明确操作的配置值，不把其他状态推成动作。不生成原话请求。\n事件说明：' + trigger['detail'] + '\n动作码：' + trigger['relatedAction'] + '\n操作者：' + trigger['actor'] + '\n操作payload：' + json.dumps(trigger['payload'], ensure_ascii=False) + '\n输出JSON {"答案":"完整操作描述"}。'
KIND_SHAPE = {'type': 'object', 'properties': {'类别': {'type': 'array', 'minItems': 1, 'items': {'type': 'string', 'enum': ['人物', '地点路线', '媒体内容', '配置数值范围', '其他']}}}, 'required': ['类别'], 'additionalProperties': False}
KIND_SYSTEM = '判断“当前原话”要求处理的对象属于哪些类别。类别只能是：人物、地点路线、媒体内容、配置数值范围、其他。\n联系某人是人物；导航、路线与出行地点是地点路线；歌曲、节目和其他作品是媒体内容；温度、灯光、座椅、音量、车窗、充电等设备设置是配置数值范围。\n当前话中“刚才那个”等省略了对象时，用此前原话确定它在说哪类事情。不要因为此前有另一件事就重复那件事的类别。普通别称不改变类别。只输出JSON，字段“类别”为类别名称列表；当前涉及两类就都写出。'

KIND_EXAMPLES = [({'当前原话': '给吴楠打电话。', '此前原话': []}, ['人物']), ({'当前原话': '查去图书馆的路线。', '此前原话': []}, ['地点路线']), ({'当前原话': '恢复刚才暂停的那首歌。', '此前原话': []}, ['媒体内容']), ({'当前原话': '把后窗开到20%。', '此前原话': []}, ['配置数值范围']), ({'当前原话': '照明切到自动模式。', '此前原话': []}, ['配置数值范围']), ({'当前原话': '原来那个先撤回，改到现在选中的地方。', '此前原话': ['带我去河畔公园。']}, ['地点路线']), ({'当前原话': '先取消路线，再开启阅读灯。', '此前原话': ['查去图书馆的路。']}, ['地点路线', '配置数值范围']), ({'当前原话': '查一下下载的报告。', '此前原话': []}, ['其他'])]

def kind_messages(source):
    result = [{'role': 'system', 'content': KIND_SYSTEM}]
    for value, answer in KIND_EXAMPLES:
        result += [{'role': 'user', 'content': json.dumps(value, ensure_ascii=False)}, {'role': 'assistant', 'content': json.dumps({'类别': answer}, ensure_ascii=False)}]
    return result + [{'role': 'user', 'content': json.dumps(source, ensure_ascii=False)}]
SCREEN_SYSTEM = '判断屏幕片段正在展示哪类资料，不判断是否有人操作。只输出JSON，字段“类别”为类别名称列表。类别只有：人物、地点路线、媒体内容、配置数值范围、执行结果、其他。只有失败结果不算预设数值。'

SCREEN_EXAMPLES = [('联系人预览：吴楠', ['人物']), ('选中地点预览：河畔公园', ['地点路线']), ('歌曲：《长夜》。', ['媒体内容']), ('阅读灯预设：40%', ['配置数值范围']), ('控制结果：设备离线，设置失败', ['执行结果']), ('取消按钮可用。', ['其他'])]

SCREEN_SHAPE = {'type': 'object', 'properties': {'类别': {'type': 'array', 'minItems': 1, 'items': {'type': 'string', 'enum': ['人物', '地点路线', '媒体内容', '配置数值范围', '执行结果', '其他']}}}, 'required': ['类别'], 'additionalProperties': False}
VALUE_SYSTEM = '根据原话和资料回答这一个问题。只写资料明确支持的具体名字或数值，不能推断执行成功，不能补原话未指定的数值。不能唯一确定具体名字或数值就回答“未明确”。只输出JSON，格式为{"答案":"名字、数值或未明确"}。'

VALUE_SHAPE = {'type': 'object', 'properties': {'答案': {'type': 'string'}}, 'required': ['答案'], 'additionalProperties': False}

def question(kind, when):
    what = {'人物': '联系的那个人的姓名', '地点路线': '路线或导航的具体地点', '媒体内容': '播放或恢复的作品名', '配置数值范围': '设置的具体数值或档位', '其他': '动作涉及的具体名字或数值'}[kind]
    if when == 'current':
        return '这句原话现在新要求的' + what + '是什么？原话明确指向当前屏幕选中项、预设或新联系人时，从该资料读取。不是此前已撤回的旧目标。没有数值就不能拿观测值补。只写对应名字或数值。'
    return '这句原话如果取消、恢复或提到此前那个对象，被提到的先前' + what + '具体是什么？只用此前对应操作或原话的对象，不拿当前新选择替代。没有这种先前指向或无法确定就回答未明确。'
FAILURE_SYSTEM = '判断文字有没有报告某次操作没有成功或被取消。只看提供的文字，不推测。\n“命令执行失败”“无法完成操作”“呼叫无人接听”“操作被取消”属于失败或取消结果。\n设备仍处于暂停、关闭、未开启状态，不说明操作失败。会议结束、功能预设、请求暂停或关闭也不说明操作失败。\n只输出JSON。字段“答案”填“有”或“没有”。'

FAILURE_EXAMPLES = [('播放指令执行失败，解码器未就绪。', '有'), ('媒体目前暂停，空调仍然关闭。', '没有'), ('本次订单已由用户取消，未支付。', '有'), ('用户希望暂停音乐。', '没有'), ('呼叫结果：对方未接听，通话未建立。', '有')]

def failure_messages(text):
    result = [{'role': 'system', 'content': FAILURE_SYSTEM}]
    for source, answer in FAILURE_EXAMPLES:
        result += [{'role': 'user', 'content': source}, {'role': 'assistant', 'content': json.dumps({'答案': answer}, ensure_ascii=False)}]
    return result + [{'role': 'user', 'content': text}]
