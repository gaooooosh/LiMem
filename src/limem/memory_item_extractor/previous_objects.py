"""Select a prior source explicitly, then validate its literal object."""
import json
SYSTEM = '判断当前话是否提到了此前的对象。只从选项中选择真正对应的此前对象，并原样摘出具体对象名或数值。当前话只提新要求时选0。姓名有歧义、资料没有答案时也选0。不能把被排除的人或地点作为答案。0的对象填空字符串。只输出JSON。'
SHAPE = {'type': 'object', 'properties': {'选项': {'type': 'integer', 'minimum': 0}, '对象': {'type': 'string'}}, 'required': ['选项', '对象'], 'additionalProperties': False}
EXAMPLES = [({'当前话': '把刚才那份打印任务取消。', '所问对象': '此前的任务', '选项': [{'编号': 1, '内容': '打印合同附件，双面。'}, {'编号': 2, '内容': '天气晴。'}]}, {'选项': 1, '对象': '合同附件'}), ({'当前话': '音量设成十。', '所问对象': '此前的数值', '选项': [{'编号': 1, '内容': '音量设成五。'}]}, {'选项': 0, '对象': ''}), ({'当前话': '恢复刚才暂停的节目。', '所问对象': '此前的作品名', '选项': [{'编号': 1, '内容': '《河岸漫谈》'}, {'编号': 2, '内容': '屏幕亮度为30%。'}]}, {'选项': 1, '对象': '河岸漫谈'}), ({'当前话': '给另一个小赵打电话，不是赵启。', '所问对象': '此前联系人的全名', '选项': [{'编号': 1, '内容': '赵启'}, {'编号': 2, '内容': '小赵的全名尚未确认。'}]}, {'选项': 0, '对象': ''})]

def previous_messages(query, what, views, record_ids):
    options=[]
    for rid, view in zip(record_ids,views,strict=True):
        for field,value in view.items():
            if value:
                options.append({'编号':len(options)+1,'字段':field,'内容':value,'record_id':rid})
    payload={'当前话':query,'所问对象':what,'选项':[{k:v for k,v in o.items() if k!='record_id'} for o in options]}
    messages=[{'role':'system','content':SYSTEM}]
    for question,answer in EXAMPLES:
        messages.extend([{'role':'user','content':json.dumps(question,ensure_ascii=False)},
                         {'role':'assistant','content':json.dumps(answer,ensure_ascii=False)}])
    messages.append({'role':'user','content':json.dumps(payload,ensure_ascii=False)})
    return messages,options

def previous_selection(answer, options):
    index,value=answer['选项'],answer['对象']
    if index==0:
        if value!='':
            raise ValueError('未选择此前来源时不能携带对象')
        return '未明确',[]
    if not 1<=index<=len(options):
        raise ValueError('此前来源编号越界')
    selected=options[index-1]
    if not value or value not in selected['内容']:
        raise ValueError('此前对象不是所选来源的连续片段：'+value)
    return value,[selected['record_id']]
