"""Read the source seat and its explicit occupant identity; no name inference."""
SEATS={'seat.row1.left':'驾驶员','seat.row1.right':'副驾乘员',
       'seat.row2.left':'后排左座乘员','seat.row2.right':'后排右座乘员',
       'seat.row3.left':'三排左座乘员','seat.row3.middle':'三排中座乘员','seat.row3.right':'三排右座乘员'}

def read_speaker_source(record,user_ref):
    tree=record['device_tree'];d=tree.get('cabin',{}).get('dialogue',{})
    seat=d.get('speaker_seat')
    if seat=='seat.row1.left':
        return dict(role='用户 '+user_ref,seat=seat,source_ref=user_ref)
    node=tree
    for key in (seat or '').split('.'):
        node=node.get(key,{}) if isinstance(node,dict) else {}
    ref=node.get('person_id') if isinstance(node,dict) and node.get('occupied') is True else None
    return dict(role=SEATS.get(seat,'身份未知的说话人'),seat=seat,
                source_ref=ref if isinstance(ref,str) and ref.strip() else None)

def bind_query_subject(item,record,user_id):
    from limem.memory_item_extractor.models import SourceSubjectReference
    from limem.memory_item_extractor.source_speakers import read_speaker_source
    query=record['device_tree'].get('cabin',{}).get('dialogue',{}).get('query')
    if not query:raise ValueError('speaker binding requires an actual source utterance')
    source=read_speaker_source(record,user_id)
    if item.subject!=source['role']:raise ValueError('claim subject differs from the source speaker')
    if source['seat']=='seat.row1.left':return item
    if record['record_id'] not in item.raw_event_ids:raise ValueError('speaker source is missing from Evidence')
    return item.model_copy(update={'subject_binding':SourceSubjectReference(
        basis='speaker',raw_event_id=record['record_id'],source_ref=source['source_ref'],seat=source['seat'])})
