import asyncio
import json
import sys
from copy import deepcopy
from types import SimpleNamespace

import pytest
from test_extraction_integrity import _confirm, _scene, _shot
from test_screenplay_review_pipeline import _content
from test_writing_concurrency import _analysis_content

from app.jobs.repository import JobRepository
from app.providers.base import ProviderError
from app.schemas import NovelAnalysisOutput, StoryReviewFinding, StoryReviewOutput
from app.services.errors import ServiceError
from app.services.job_service import JobService
from app.services.shot_service import ShotService
from app.services.shot_visibility import is_visible_mention
from app.services.utils import json_dumps


@pytest.mark.parametrize(
    ("text", "label", "visible"),
    [
        ("手机屏幕群聊中显示顾工发送的文字", "顾工", False),
        ("苏棠低声念出顾珩的名字", "顾珩", False),
        ("苏棠低声念出顾工二字", "顾工", False),
        ("顾珩的群聊消息显示在手机上", "顾珩", False),
        ("顾珩未入画", "顾珩", False),
        ("顾珩发来一条群聊消息", "顾珩", False),
        ("苏棠知道甲方顾珩要求下周开会", "顾珩", False),
        ("苏棠提到顾珩", "顾珩", False),
        ("顾珩站在苏棠旁边", "顾珩", True),
        ("手机视频通话画面里顾珩抬头", "顾珩", True),
        ("照片中的顾珩站在树下", "顾珩", True),
    ],
)
def test_人物可见性_区分实际人像与文字提及(text, label, visible):
    start = text.index(label)
    assert is_visible_mention(text, start, start + len(label), character=True) is visible


@pytest.mark.parametrize(
    ("screenplay_quote", "should_pass"),
    [("小明看向门口。", True), ("小明手持密信。", False)],
)
def test_分镜复核警告_只接受可核对的原文和镜头引句(screenplay_quote, should_pass):
    scene = _scene(action="小明看向门口。")
    current = _shot(scene_no=1, action="小明看向门口。")
    issue = "镜头是否看清门口人物无法从当前素材判定。"

    class Provider:
        async def generate_json(self, **_values):
            return StoryReviewOutput(
                checked_refs=["shot:1"],
                issues=[issue],
                findings=[StoryReviewFinding(
                    issue=issue,
                    ref="shot:1",
                    scene_no=1,
                    kind="uncertain",
                    severity="warning",
                    source_quote="小明看向门口。",
                    screenplay_quote=screenplay_quote,
                )],
            )

    review = ShotService.__new__(ShotService)
    if should_pass:
        warnings = asyncio.run(review._review_extracted_story(
            Provider(), {"params": {}}, {}, scene, [current],
        ))
        assert warnings[0]["message"].startswith("分镜连续性提示：")
    else:
        with pytest.raises(ServiceError, match="复核未完成"):
            asyncio.run(review._review_extracted_story(
                Provider(), {"params": {}}, {}, scene, [current],
            ))


@pytest.mark.parametrize("screen_message", [False, True])
def test_群聊角色_移除错误入画绑定但保留对白(extraction_chain_services, screen_message):
    s = extraction_chain_services
    sutang = s["assets"].create(
        s["project"]["id"],
        {
            "asset_type": "character",
            "name": "苏棠",
        },
    )
    guheng = s["assets"].create(
        s["project"]["id"],
        {
            "asset_type": "character",
            "name": "顾珩",
            "profile": {"aliases": ["顾工"]},
        },
    )
    current = _shot(
        character_names=["苏棠", "顾珩"],
        character_asset_ids=[sutang["id"], guheng["id"]],
        start_state="苏棠坐在桌前。",
        end_state="苏棠收紧手机。",
        action="苏棠看着手机，群聊发送者顾工的消息显示在屏幕上。"
        if screen_message
        else ("苏棠低声念出顾工二字。"),
        dialogue=[{"speaker": "顾珩" if screen_message else "苏棠", "text": "明早开会。"}],
        positions=[{"character": "顾珩", "position": "画外"}],
        frame_description="苏棠坐在桌前。",
    )
    dialogue = deepcopy(current["dialogue"])
    s["shots"]._synchronize_shot_character_names([current])
    s["shots"]._synchronize_named_asset_mentions(
        [current],
        s["shots"]._asset_lookup(s["project"]["id"]),
    )
    assert current["character_names"] == ["苏棠"]
    assert current["character_asset_ids"] == [sutang["id"]]
    assert current["dialogue"] == dialogue
    assert current["positions"] == []
    s["shots"]._validate_scene_named_assets(
        _scene(
            characters=["苏棠", "顾珩"],
            action=current["action"],
            dialogue=dialogue,
        ),
        [current],
        s["project"]["id"],
    )


def test_人物既被提及又真实入画_保留角色(extraction_chain_services):
    s = extraction_chain_services
    s["assets"].create(s["project"]["id"], {"asset_type": "character", "name": "顾珩"})
    current = _shot(
        character_names=["顾珩"],
        start_state="顾珩坐在桌前。",
        action="苏棠念出顾珩的名字。顾珩抬头回应。",
        end_state="顾珩保持坐姿。",
        frame_description="顾珩的正面近景。",
    )
    s["shots"]._synchronize_named_asset_mentions(
        [current],
        s["shots"]._asset_lookup(s["project"]["id"]),
    )
    assert current["character_names"] == ["顾珩"]


def test_角色姓名包含关系_只绑定最长匹配的角色(extraction_chain_services):
    s = extraction_chain_services
    cheng = s["assets"].create(s["project"]["id"], {"asset_type": "character", "name": "陈林海"})
    s["assets"].create(s["project"]["id"], {"asset_type": "character", "name": "林海"})
    current = _shot(
        character_names=["陈林海"],
        start_state="陈林海站在门口。",
        action="陈林海走进旧屋。",
        end_state="陈林海站在桌旁。",
        frame_description="陈林海站在桌旁。",
    )

    s["shots"]._synchronize_named_asset_mentions(
        [current], s["shots"]._asset_lookup(s["project"]["id"]),
    )
    lookup = s["shots"]._asset_lookup(s["project"]["id"])["character"]
    ids, *_ = s["shots"]._resolve_asset_ids(
        lookup, provided_ids=[], names=current["character_names"],
    )

    assert current["character_names"] == ["陈林海"]
    assert ids == [cheng["id"]]


class _ExtractionProvider:
    def __init__(self, service):
        self.service = service
        self.generated = []
        self.reviewed = []
        self.fail_scene = None

    async def generate_json(self, **values):
        if values["schema"] is StoryReviewOutput:
            payload = json.loads(values["user_prompt"])
            source = payload["screenplay"]
            self.reviewed.append([item["scene_no"] for item in source.get("scenes", [source])])
            return StoryReviewOutput(
                checked_refs=[item["ref"] for item in payload["items"]],
                issues=[],
            )
        source, _ = json.JSONDecoder().raw_decode(values["user_prompt"].split("来源内容：\n")[1])
        scene = source["scene"]
        scene_no = scene["scene_no"]
        self.generated.append(scene_no)
        if scene_no == self.fail_scene:
            raise ProviderError("模拟接口连接中断")
        refs = [item["ref"] for item in self.service._scene_coverage_items(scene)]
        return values["schema"].model_validate(
            {
                "shots": [
                    _shot(
                        scene_no=scene_no,
                        action=scene["action"],
                        coverage_refs=refs,
                        start_state="小明站在旧屋内。",
                        end_state="小明保持站姿。",
                        frame_description="小明站在旧屋内。",
                    )
                ]
            }
        )


def _scenes(count):
    return [
        _scene(
            scene_no=index,
            action=f"小明在旧屋核对第{index}处记号。",
            objective="核对记号",
            transition_to_next="继续核对下一处记号。",
        )
        for index in range(1, count + 1)
    ]


def _run_payload(s, provider, scenes, input_data):
    content = {"title": "核对记号", "logline": "小明核对记号", "scenes": scenes}
    return asyncio.run(
        s["shots"]._extract_shots_payload(
            job={"chapter_id": s["chapter"]["id"]},
            current_project=s["project"],
            source_type="screenplay",
            input_data=input_data,
            screenplay_content=content,
            scenes=scenes,
            content_raw=json_dumps(content),
        )
    )


def test_分镜逐场生成与分批复核_七场仅需十次模型调用(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    provider = _ExtractionProvider(s["shots"])
    monkeypatch.setattr(s["shots"].providers, "resolve", lambda **_: (provider, {"params": {}}))
    shots, _ = _run_payload(s, provider, _scenes(7), {"scope": "all", "params": {}})
    assert len(shots) == 7
    assert provider.generated == [1, 2, 3, 4, 5, 6, 7]
    assert provider.reviewed == [[1, 2, 3], [4, 5, 6], [7]]


def test_中途失败重试_复用已通过场次并重新检查变更来源(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    provider = _ExtractionProvider(s["shots"])
    monkeypatch.setattr(s["shots"].providers, "resolve", lambda **_: (provider, {"params": {}}))
    scenes = _scenes(7)
    inputs = {"scope": "all", "params": {}}
    provider.fail_scene = 4
    with pytest.raises(RuntimeError, match="模拟接口连接中断"):
        _run_payload(s, provider, scenes, inputs)
    assert set(inputs["_scene_checkpoints"]) == {"1", "2", "3"}
    provider.fail_scene = None
    shots, _ = _run_payload(s, provider, scenes, inputs)
    assert len(shots) == 7
    assert provider.generated == [1, 2, 3, 4, 4, 5, 6, 7]
    assert provider.reviewed == [[1, 2, 3], [4, 5, 6], [7]]
    scenes[0]["action"] = "小明在旧屋重新检查第一处记号。"
    _run_payload(s, provider, scenes, inputs)
    assert provider.generated[-7:] == [1, 2, 3, 4, 5, 6, 7]


def test_复核修正前镜状态后_后续检查点使用新前镜(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    issue = "shot:1 前镜结束站位应为桌子左侧。"

    class Provider(_ExtractionProvider):
        reject_once = True

        async def generate_json(self, **values):
            output = await super().generate_json(**values)
            if values["schema"] is StoryReviewOutput and self.reject_once:
                self.reject_once = False
                output.issues = [issue]
                output.findings = [StoryReviewFinding.model_validate({
                    "issue": issue,
                    "ref": "shot:1",
                    "scene_no": 1,
                    "kind": "continuity",
                    "severity": "error",
                    "source_quote": "小明在旧屋核对第1处记号。",
                    "screenplay_quote": "小明保持站姿。",
                })]
            elif (
                values["schema"] is not StoryReviewOutput
                and "【本批剧情复核问题】" in values["user_prompt"]
            ):
                source, _ = json.JSONDecoder().raw_decode(
                    values["user_prompt"].split("来源内容：\n")[1]
                )
                if source["scene"]["scene_no"] == 1:
                    output.shots[0].end_state = "小明站在桌子左侧。"
            return output

    provider = Provider(s["shots"])
    monkeypatch.setattr(
        s["shots"].providers, "resolve", lambda **_: (provider, {"params": {}}),
    )
    scenes = _scenes(4)
    inputs = {"scope": "all", "params": {}}
    provider.fail_scene = 4
    with pytest.raises(RuntimeError, match="模拟接口连接中断"):
        _run_payload(s, provider, scenes, inputs)

    provider.generated.clear()
    provider.reviewed.clear()
    provider.fail_scene = None
    _run_payload(s, provider, scenes, inputs)

    assert provider.generated == [4]
    assert provider.reviewed == [[4]]


def test_分镜失败后跨服务实例重试_检查点持久化且不暴露到任务接口(
    extraction_chain_services,
    monkeypatch,
):
    s = extraction_chain_services
    scenes = _scenes(7)
    s["writing"].update_screenplay(
        s["chapter"]["id"],
        {
            "content": {"title": "核对", "logline": "核对记号", "scenes": scenes},
            "status": "confirmed",
        },
    )
    repository = JobRepository(s["database"])
    jobs = JobService(
        s["database"],
        repository=repository,
        runner=SimpleNamespace(enqueue=lambda _: None),
    )
    service = ShotService(s["database"], jobs)
    provider = _ExtractionProvider(service)
    provider.fail_scene = 4
    monkeypatch.setattr(service.providers, "resolve", lambda **_: (provider, {"params": {}}))
    queued = service.queue_extract(
        s["chapter"]["id"],
        {"source_type": "screenplay", "scope": "all"},
    )
    with pytest.raises(RuntimeError, match="模拟接口连接中断"):
        asyncio.run(service.handle_extract(repository.require(queued["id"])))
    repository.fail(queued["id"], "模拟接口连接中断")
    checkpoint = repository.require(queued["id"])["result_data"]["_scene_checkpoints"]
    assert set(checkpoint) == {"1", "2", "3"}
    assert "_scene_checkpoints" not in jobs.get(queued["id"])["result_json"]
    jobs.retry(queued["id"])
    resumed = ShotService(s["database"], jobs)
    provider.fail_scene = None
    monkeypatch.setattr(resumed.providers, "resolve", lambda **_: (provider, {"params": {}}))
    result = asyncio.run(resumed.handle_extract(repository.require(queued["id"])))
    assert result["count"] == 7
    assert provider.generated == [1, 2, 3, 4, 4, 5, 6, 7]
    repository.complete(queued["id"], result)
    assert "_scene_checkpoints" not in repository.require(queued["id"])["result_data"]


@pytest.mark.parametrize("bad_coverage", [False, True])
def test_分镜复核服务异常或覆盖不足_不得当作通过(extraction_chain_services, bad_coverage):
    s = extraction_chain_services

    class Provider:
        async def generate_json(self, **_values):
            if not bad_coverage:
                raise ProviderError("复核接口离线")
            return StoryReviewOutput(checked_refs=["shot:1"], issues=[])

    with pytest.raises(ServiceError, match="未覆盖全部镜头" if bad_coverage else "复核接口离线"):
        asyncio.run(
            s["shots"]._review_extracted_story(
                Provider(),
                {"params": {}},
                {},
                _scene(),
                [_shot(), _shot(shot_no=2)],
            )
        )


def test_提取剧本复用有效小说分析_不额外调用或改变分析状态(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    analysis = _analysis_content("小明处理密信")
    analysis["key_props"] = []
    saved_analysis = s["writing"].update_analysis(s["chapter"]["id"], {"content": analysis})
    _, config = s["writing"]._provider(None)
    calls = []

    class Provider:
        async def generate_json(self, **values):
            calls.append(values["schema"])
            assert values["schema"] is not NovelAnalysisOutput
            if values["schema"] is StoryReviewOutput:
                payload = json.loads(values["user_prompt"])
                return StoryReviewOutput(checked_refs=payload["target_refs"], issues=[])
            return values["schema"].model_validate(_content())

    monkeypatch.setattr(s["writing"], "_provider", lambda _: (Provider(), config))
    queued = s["writing"].queue_screenplay(s["chapter"]["id"], {})
    assert s["writing"].get_analysis(s["chapter"]["id"])["status"] == "ready"
    queued["input_json"] = queued["input_data"]
    asyncio.run(s["writing"].handle_screenplay(queued))
    assert s["writing"].get_analysis(s["chapter"]["id"])["revision"] == saved_analysis["revision"]
    assert NovelAnalysisOutput not in calls
    assert len(calls) == 2


@pytest.mark.parametrize("repair_succeeds", [False, True])
def test_连续性校验失败_只重生成当前场且保留校验(
    repair_succeeds, extraction_chain_services, monkeypatch
):
    s = extraction_chain_services
    calls = []
    reviews = []

    class Provider:
        async def generate_json(self, **values):
            if values["schema"] is StoryReviewOutput:
                payload = json.loads(values["user_prompt"])
                reviews.append(payload)
                return StoryReviewOutput(
                    checked_refs=[item["ref"] for item in payload["items"]], issues=[]
                )
            calls.append(values["user_prompt"])
            first = _shot(
                action="小明走到桌旁。",
                start_state="小明站在旧屋。",
                end_state="小明站在桌旁。",
                coverage_refs=["S1:O01", "S1:A01"],
                duration_sec=15,
            )
            second = _shot(
                shot_no=2,
                action="小明停在桌边。",
                duration_sec=15,
                start_state=first["end_state"]
                if repair_succeeds and len(calls) == 2
                else "小明坐在椅子上。",
                end_state="小明保持站姿。",
                transition_from_prev="continuous",
                coverage_refs=["S1:A02", "S1:T01"],
            )
            return values["schema"].model_validate({"shots": [first, second]})

    provider = Provider()
    monkeypatch.setattr(s["shots"].providers, "resolve", lambda **_: (provider, {"params": {}}))
    scenes = [_scene(action="小明走到桌旁。小明停在桌边。")]
    if repair_succeeds:
        shots, _ = _run_payload(s, provider, scenes, {"scope": "all", "params": {}})
        assert shots[1]["start_state"] == shots[0]["end_state"]
        assert len(reviews) == 1
    else:
        with pytest.raises(ServiceError, match="start_state 未逐字承接"):
            _run_payload(s, provider, scenes, {"scope": "all", "params": {}})
        assert reviews == []
    assert len(calls) == 2
    assert "必须修正的具体校验错误" in calls[1]
    assert "start_state 未逐字承接" in calls[1]


def test_取消后的迟到检查点_不能覆盖终态或旧结果(extraction_chain_services):
    s = extraction_chain_services
    repository = JobRepository(s["database"])
    jobs = JobService(
        s["database"], repository=repository, runner=SimpleNamespace(enqueue=lambda _: None)
    )
    queued = jobs.create(
        project_id=s["project"]["id"],
        chapter_id=s["chapter"]["id"],
        job_type="extract_shots",
        provider_kind="text",
    )
    repository.save_checkpoint(queued["id"], {"1": {"key": "旧检查点"}})
    jobs.cancel(queued["id"])
    repository.save_checkpoint(queued["id"], {"1": {"key": "迟到的新检查点"}})
    saved = repository.require(queued["id"])
    assert saved["status"] == "cancelled"
    assert saved["result_data"]["_scene_checkpoints"]["1"]["key"] == "旧检查点"


def test_保存事务发现任务已取消_不写入分镜(extraction_chain_services):
    s = extraction_chain_services
    _confirm(s, _scene())
    repository = JobRepository(s["database"])
    jobs = JobService(
        s["database"], repository=repository,
        runner=SimpleNamespace(enqueue=lambda _: None),
    )
    s["shots"].jobs = jobs
    queued = s["shots"].queue_extract(s["chapter"]["id"], {})
    repository.set_status(queued["id"], "running")
    provider = _ExtractionProvider(s["shots"])
    s["shots"].providers = SimpleNamespace(resolve=lambda **_: (provider, {"params": {}}))
    original_lookup = s["shots"]._asset_lookup
    cancelled = False

    def cancel_before_save(project_id):
        nonlocal cancelled
        if (
            sys._getframe(1).f_code.co_name == "_save_extracted"
            and not cancelled
        ):
            cancelled = True
            jobs.cancel(queued["id"])
        return original_lookup(project_id)

    s["shots"]._asset_lookup = cancel_before_save
    result = asyncio.run(s["shots"].handle_extract(repository.require(queued["id"])))

    assert repository.require(queued["id"])["status"] == "cancelled"
    assert result["status"] == "cancelled"
    assert s["shots"].list(s["chapter"]["id"]) == []


def test_对白引用恢复_原文逐字完整且每片段不超过动作镜承载上限():
    text = "这是需要完整保留的群聊消息，明早请带上第七版设计方案到公司会议室。"
    scene = _scene(dialogue=[{"speaker": "顾珩", "text": text}])
    fragments = ShotService._scene_dialogue_fragments(scene)
    assert len(fragments) == 2
    assert all(sum(len(line["text"]) for line in item["lines"]) <= 24 for item in fragments)
    shots = [
        _shot(dialogue_refs=[item["ref"]], dialogue=[], coverage_refs=[item["ref"]])
        for item in fragments
    ]
    ShotService._restore_dialogue_refs(scene, shots)
    assert "".join(line["text"] for current in shots for line in current["dialogue"]) == text
    assert [line["speaker"] for current in shots for line in current["dialogue"]] == [
        "顾珩",
        "顾珩",
    ]
    assert all(current["coverage_refs"] == ["S1:D01"] for current in shots)


@pytest.mark.parametrize("refs", [["S1:B99"], ["S1:B01", "S1:B01"], []])
def test_对白引用漏项重复或越界_不能冒充完整覆盖(refs):
    scene = _scene(dialogue=[{"speaker": "小明", "text": "一段完整的对白。"}])
    shots = [_shot(dialogue_refs=refs or ["S1:B02"], dialogue=[])]
    with pytest.raises(ServiceError, match="完整覆盖且每段仅用一次"):
        ShotService._restore_dialogue_refs(scene, shots)
    assert shots[0]["dialogue"] == []


def test_反应镜不出现消息发送者姓名_不能从说话人补出镜角色(extraction_chain_services):
    s = extraction_chain_services
    s["assets"].create(s["project"]["id"], {"asset_type": "character", "name": "甲"})
    s["assets"].create(s["project"]["id"], {"asset_type": "character", "name": "乙"})
    current = _shot(
        character_names=["甲"],
        action="甲把手机摔在沙发上。",
        start_state="甲坐在沙发上。",
        end_state="甲保持坐姿，手机落在坐垫上。",
        frame_description="甲的面部反应近景。",
        dialogue=[{"speaker": "乙", "text": "明早交稿。"}],
    )
    s["shots"]._synchronize_shot_character_names([current])
    s["shots"]._synchronize_named_asset_mentions(
        [current],
        s["shots"]._asset_lookup(s["project"]["id"]),
    )
    assert current["character_names"] == ["甲"]
    assert current["dialogue"] == [{"speaker": "乙", "text": "明早交稿。"}]


def test_缺素材声明的可见道具_按标准字段同步本镜登记(extraction_chain_services):
    s = extraction_chain_services
    current = _shot(
        action="小明握着手机查看消息。",
        prop_names=[],
        missing_assets=[{"asset_type": "prop", "suggested_name": "手机"}],
    )
    s["shots"]._synchronize_named_asset_mentions(
        [current],
        s["shots"]._asset_lookup(s["project"]["id"]),
    )
    assert current["prop_names"] == ["手机"]


def test_短问答打包_保留多个说话人而不按句数增加镜头():
    scene = _scene(
        dialogue=[
            {"speaker": "甲", "text": "烧掉吗？"},
            {"speaker": "乙", "text": "烧掉。"},
        ]
    )
    bundles = ShotService._scene_dialogue_fragments(scene)
    assert len(bundles) == 1
    current = _shot(dialogue=[], dialogue_refs=[bundles[0]["ref"]], coverage_refs=[])
    ShotService._restore_dialogue_refs(scene, [current])
    assert current["dialogue"] == scene["dialogue"]
    assert current["coverage_refs"] == ["S1:D01", "S1:D02"]
    assert "dialogue_refs" not in current
