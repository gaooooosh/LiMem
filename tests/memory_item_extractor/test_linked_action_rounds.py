from importlib import import_module

import pytest


def grouping():
    return import_module("limem.memory_item_extractor.action_rounds")


def test_shared_requests_keep_their_own_end_and_previous_pointer():
    state = grouping().RoundTable()
    state.apply(0, "request", [], [("调节温度", False), ("打开车窗", False)])
    state.apply(1, "execution", [("T0", True), ("T1", False)], [])
    assert [r.id for r in state.candidates(2)] == ["T0", "T1"]
    state.apply(2, "window-result", [("T1", True)], [])
    assert [(r.id, r.previous, r.members) for r in state.rounds] == [
        ("T0", None, ["request", "execution"]),
        ("T1", "T0", ["request", "execution", "window-result"]),
    ]
    assert [r.id for r in state.candidates(3)] == ["T1"]
    state.apply(4, "another-request", [], [("再次调节车窗", False)])
    assert state.rounds[-1].previous == "T1"


def test_waiting_action_crosses_unrelated_records_and_completed_action_cannot_reopen():
    state = grouping().RoundTable()
    state.apply(0, "first", [], [("主驾开窗", False)])
    assert [r.id for r in state.candidates(9)] == ["T0"]
    state.apply(9, "clarification", [("T0", False)], [])
    state.apply(28, "progress", [("T0", False)], [])
    state.apply(29, "finished", [("T0", True)], [])
    with pytest.raises(ValueError):
        state.apply(31, "after-gap", [("T0", False)], [])
    assert state.rounds[0].members == ["first", "clarification", "progress", "finished"]


def test_individual_device_results_share_the_execution_record():
    def row(rid, actor, text):
        return {
            "record_id": rid,
            "type": "trigger",
            "device_tree": {},
            "trigger": {"actor": actor, "eventType": "PhysicalEvent", "detail": text},
        }

    raw = {
        "records": [
            row("R1", "driver", "把主驾温度调到23度，同时打开主驾车窗。"),
            row("R2", "system", "主驾温度已经调完，主驾车窗还在打开过程中。"),
            row("R3", "system", "主驾车窗已经打开到30%。"),
        ]
    }

    def classify(stage, messages, schema):
        if "归属" in schema["properties"]:
            return {"归属": "新建", "阶段": "进行中"}
        pytest.fail("the two named controls and their reported outcomes are explicit")

    rounds = grouping().group_records(raw, {"R1"}, classify)
    assert [r.members for r in rounds] == [["R1", "R2"], ["R1", "R2", "R3"]]


def test_prior_records_include_unassigned_sources_and_exclude_future_and_other_sessions():
    module = import_module("limem.memory_item_extractor.round_history")
    state = grouping().RoundTable()
    state.apply(1, "phone", [], [("打电话", False)])
    state.apply(2, "navigate", [], [("导航", False)])
    state.apply(4, "phone-result", [("T0", True)], [])
    records = [
        {"record_id": rid, "trigger": {"detail": text}, "device_tree": {}}
        for rid, text in [
            ("screen", "日程显示城市论坛。"),
            ("phone", "打给这场的主持人。"),
            ("navigate", "去这位主持人的办公室。"),
            ("later", "目的地改为机场。"),
            ("phone-result", "电话已结束。"),
        ]
    ]
    archive = module.RoundHistory({"session_id": "S", "records": records}, state.rounds)
    sources = archive.sources_before("T1", "navigate")
    assert [(s.record_id, s.round_ids) for s in sources] == [("screen", ()), ("phone", ("T0",))]
    assert archive.sources_before("T0", "phone")[0].record_id == "screen"
    with pytest.raises((ValueError, KeyError)):
        archive.sources_before("T0", "foreign")


def test_cancel_feedback_links_only_the_confirmed_command_for_the_same_operation():
    from limem.memory_item_extractor.round_history import RoundHistory

    def record(key, actor, detail):
        return {
            "record_id": key,
            "type": "trigger",
            "trigger": {"actor": actor, "detail": detail},
            "device_tree": {},
        }

    raw = {
        "session_id": "S",
        "records": [
            record("nav", "driver", "取消导航。"),
            record("play", "driver", "媒体先不恢复了，取消吧。"),
            record("negative", "driver", "不要取消刚才的播放。"),
            record("result", "system", "已取消媒体恢复请求。"),
            record("later", "driver", "取消音乐播放。"),
        ],
    }
    table = grouping().RoundTable()
    table.apply(0, "nav", [], [("取消导航", False)])
    table.apply(1, "play", [], [("取消媒体恢复", False)])
    table.apply(3, "result", [("T1", True)], [])
    archive = RoundHistory(raw, table.rounds)
    sources, steps = archive.resolve(
        "T1", "result", "对应的取消指令", lambda *args: pytest.fail("unique command")
    )
    assert [s.record_id for s in sources] == ["play"]
    assert sources[0].role == "取消指令"
    assert steps[-1]["before"] == "result"
    raw["records"][1]["trigger"]["detail"] = "取消播放《春雨》。"
    raw["records"][3]["trigger"]["detail"] = "已取消播放《北风》。"
    sources, _ = archive.resolve(
        "T1", "result", "对应的取消指令", lambda *args: pytest.fail("different programs")
    )
    assert sources == []


def test_explicit_later_identity_adds_both_original_sources():
    from limem.episode_builder.models import EpisodeInput, EpisodeEventInput
    from limem.memory_item_extractor.models import L2Result, ExtractionItem
    from limem.memory_item_extractor import person_references
    from limem.memory_item_extractor.evidence import build_evidence_context

    ids = ["earlier", "introduction", "clarification"]
    texts = [
        "阿哲的报告我还没看完。",
        "我是陈哲，大家也叫我阿哲。",
        "我之前认识的阿哲是周明哲，你们不是一个人吧？",
    ]
    raw = {
        "records": [
            {
                "record_id": rid,
                "trigger": {"actor": actor, "detail": text},
                "device_tree": {"cabin": {"dialogue": {"query": text, "speaker_seat": seat}}},
            }
            for rid, text, actor, seat in zip(
                ids,
                texts,
                ["driver", "passenger", "driver"],
                ["seat.row1.left", "seat.row1.right", "seat.row1.left"],
            )
        ]
    }
    episode = EpisodeInput(
        episode_id="s", events=[EpisodeEventInput(raw_event_id=r, context=t) for r, t in zip(ids, texts)]
    )
    claim = ExtractionItem(
        subject="驾驶员",
        statement="驾驶员还没看完阿哲的报告。",
        relations=[{"predicate": "还没看完阿哲的报告", "target": "阿哲"}],
        entity_mentions=["阿哲"],
        raw_event_ids=[ids[0]],
        context=texts[0],
    )
    same_name = claim.model_copy(update={"statement": "陈哲也叫阿哲。", "raw_event_ids": [ids[1]]})
    result = person_references.apply_later_clarifications(L2Result(items=[claim, same_name]), raw, episode)
    assert result.items[0].raw_event_ids == ["earlier", "clarification"]
    assert result.items[0].statement == "驾驶员还没看完周明哲的报告。"
    assert result.items[0].relations[0].target == "周明哲"
    assert result.items[0].context == build_evidence_context(episode.events, result.items[0].raw_event_ids)
    assert result.items[1] == same_name
    for uncertain in (
        "我刚才说的阿哲是周明哲吗？",
        "如果我之前认识的阿哲是周明哲，就请他来。",
        "我之前认识的阿哲是周明哲，对吗？",
    ):
        raw["records"][-1]["trigger"]["detail"] = uncertain
        raw["records"][-1]["device_tree"]["cabin"]["dialogue"]["query"] = uncertain
        held = person_references.apply_later_clarifications(L2Result(items=[claim]), raw, episode)
        assert held.items == [claim]


def test_unfinished_first_person_action_is_not_rewritten_as_a_new_request():
    from limem.memory_item_extractor import staged_claims

    fixed = staged_claims.retain_unfinished_report(
        "小陈发的材料，我还没看完。", "驾驶员", "驾驶员请求小陈提供材料。"
    )
    assert "我还没看完" in fixed and "请求" not in fixed
    assert (
        staged_claims.retain_unfinished_report("我还没看完，帮我打开它。", "驾驶员", "驾驶员请求打开材料。")
        == "驾驶员请求打开材料。"
    )


def test_complete_local_request_does_not_query_a_previous_device_reading():
    from types import SimpleNamespace
    from limem.memory_item_extractor.round_workflow import _missing

    def unexpected(*args):
        pytest.fail("a self-contained request was sent to history")

    item = SimpleNamespace(source_query=object(), relations=[], statement="请求保持风量 2 档。")
    assert _missing(item, "我自己开的时候，空调22.5度、风量2档就行，别自动调高。", unexpected) is None
    assert _missing(item, "豆豆的水杯落在后排左侧了，别挪。", unexpected) is None
    assert _missing(item, "媒体先不恢复了，取消吧。", unexpected) == "原先请求播放的节目"


def test_passenger_airflow_request_and_reply_to_the_cars_offer_share_one_round():
    def dialogue(index, actor, query, reply):
        return {
            "record_id": f"r{index:02}",
            "trigger": {
                "actor": actor,
                "eventType": "DialogueEvent",
                "detail": query + "车机：" + reply,
                "payload": {"cabin": {"dialogue": {"tts": reply}}},
            },
            "device_tree": {"cabin": {"dialogue": {"query": query, "tts": reply}}},
        }

    by_position = {
        3: dialogue(3, "driver", "把副驾温度设为24度。", "已把副驾温度设为24℃。"),
        18: dialogue(18, "passenger", "副驾别对着吹。", "需要我把副驾温度调高吗？"),
        19: {"record_id": "r19", "trigger": {"actor": "system", "detail": "副驾安全带已系。"},
             "device_tree": {}},
        20: dialogue(20, "driver", "不用调，24度可以。", "保持副驾24℃。"),
    }
    sample = {
        "records": [
            by_position.get(index, {"record_id": f"r{index:02}", "trigger": None})
            for index in range(1, 21)
        ]
    }

    def call(stage, messages, schema):
        properties = schema["properties"]
        if "归属" in properties:
            return {"归属": "新建", "阶段": "进行中"}
        if "判断" in properties:
            return {"判断": "无关"}
        return {name: ("B" if name == "选择" else "") for name in properties}

    result = grouping().group_records(sample, {"r03", "r18", "r20"}, call)
    assert [r.members for r in result] == [["r03"], ["r18", "r20"]]
    assert result[0].ended_at == 2


def test_report_in_the_same_record_completes_rear_airflow_setting():
    from limem.memory_item_extractor.action_rounds import _reply_state

    state, question = _reply_state(
        "后排空调别自动关，风朝脚下", ["已关闭后排空调自动关闭，后排出风设为脚部"], False
    )
    assert (state, question) == (True, None)


def test_setting_omitted_from_short_clause_uses_the_object_in_the_same_utterance(monkeypatch):
    from limem.memory_item_extractor.action_rounds import _human_parts, _reply_state
    from limem.memory_item_extractor.utterance_parts import UtterancePart

    text = "我自己开的时候，空调22.5度、风量2档就行，别自动调高。"
    start = text.index("别自动调高")
    monkeypatch.setattr(
        grouping(),
        "read_parts",
        lambda *args: [
            UtterancePart(0, start - 1, text[: start - 1], False),
            UtterancePart(start, len(text) - 1, text[start:-1], False),
        ],
    )
    action = list(_human_parts(None, "part", text))[-1]
    assert "空调设置" in action
    assert _reply_state(action, ["已记录你的常用空调设置"], False) == (True, None)


@pytest.mark.parametrize("size, expected", [(10, "whole"), (11, "rounds")])
def test_workflow_selects_entry_by_original_record_count(tmp_path, monkeypatch, size, expected):
    from types import SimpleNamespace
    from limem.memory_item_extractor import workflow

    extractor = workflow.Workflow1Extractor(None, tmp_path, admission=object())
    monkeypatch.setattr(workflow, "SourceClaimGenerator", lambda *args, **kwargs: object())
    monkeypatch.setattr(extractor, "_extract_episode", lambda *args: "whole")
    monkeypatch.setattr(workflow, "group_records", lambda raw, required, classify: [])
    monkeypatch.setattr(workflow, "extract_rounds", lambda *args: "rounds")
    monkeypatch.setattr(workflow, "_validate_required_action_coverage", lambda *args: None)
    result = extractor.extract(
        SimpleNamespace(required_actions=[]), raw_session={"records": [{} for _ in range(size)]}
    )
    assert result == expected
