from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.db import Database
from app.schemas import ScreenplayOutput, StoryReviewOutput
from app.services.chapter_service import ChapterService
from app.services.errors import ServiceError
from app.services.file_service import FileService
from app.services.project_service import ProjectService
from app.services.writing_service import WritingService, screenplay_spatial_issues


def _conflict_screenplay_content() -> dict[str, Any]:
    """生成一个包含客厅与厨房空间冲突的剧本结构。"""
    return {
        "title": "测试剧本",
        "logline": "一句话梗概",
        "scenes": [
            {
                "scene_no": 1,
                "scene_name": "苏棠公寓厨房",
                "time_weather": "傍晚 / 阴",
                "characters": ["苏棠"],
                "objective": "准备晚餐并去客厅",
                "action": "苏棠在厨房里炒菜装盘，端着菜盘走进客厅放在茶几上。",
                "dialogue": [],
                "narration": [],
                "emotion": "平静",
                "transition_to_next": "坐在沙发上休息",
                "source_refs": ["P001"],
            }
        ],
    }


def _repaired_screenplay_content() -> dict[str, Any]:
    """模拟修复后拆分为两个合规视觉空间的剧本结构。"""
    return {
        "title": "测试剧本",
        "logline": "一句话梗概",
        "scenes": [
            {
                "scene_no": 1,
                "scene_name": "苏棠公寓厨房",
                "time_weather": "傍晚 / 阴",
                "characters": ["苏棠"],
                "objective": "准备晚餐",
                "action": "苏棠在厨房里炒菜装盘，关掉炉火。",
                "dialogue": [],
                "narration": [],
                "emotion": "平静",
                "transition_to_next": "端着菜盘转身离开厨房走向客厅",
                "source_refs": ["P001"],
            },
            {
                "scene_no": 2,
                "scene_name": "苏棠公寓客厅",
                "time_weather": "傍晚 / 阴",
                "characters": ["苏棠"],
                "objective": "将菜放在茶几上",
                "action": "苏棠来到客厅，将菜盘平稳放在茶几上，坐在沙发上。",
                "dialogue": [],
                "narration": [],
                "emotion": "放松",
                "transition_to_next": "低头准备用餐",
                "source_refs": ["P001"],
            },
        ],
    }


class MockRepairTextProvider:
    def __init__(self, repair_success: bool = True) -> None:
        self.calls: list[dict[str, Any]] = []
        self.repair_success = repair_success

    async def generate_json(self, **values: Any) -> Any:
        if values["schema"] is StoryReviewOutput:
            return StoryReviewOutput.model_validate({
                "checked_refs": [x["ref"] for x in json.loads(values["user_prompt"])["items"]],
                "issues": [],
            })
        self.calls.append(values)
        if self.repair_success:
            return ScreenplayOutput.model_validate(_repaired_screenplay_content())
        return ScreenplayOutput.model_validate(_conflict_screenplay_content())


@pytest.fixture
def writing_env(tmp_path: Path):
    database = Database(f"sqlite:///{(tmp_path / 'spatial.db').as_posix()}")
    database.initialize(seed_mock_providers=True)
    project = ProjectService(database, FileService(tmp_path)).create({"name": "空间测试项目"})
    chapter = ChapterService(database, FileService(tmp_path)).create(
        project["id"],
        {"title": "第一章", "source_text": "苏棠在厨房里做饭，然后端到客厅。"},
    )
    service = WritingService(database)
    yield database, service, project, chapter
    database.dispose()


def test_screenplay_spatial_issues_detection():
    """验证空间问题检测能够精准发现同场内的多空间冲突。"""
    conflict_content = _conflict_screenplay_content()
    issues = screenplay_spatial_issues(conflict_content)
    assert len(issues) == 1
    assert "同时出现“客厅”与“厨房”" in issues[0]
    assert "场次 1「苏棠公寓厨房」疑似跨越多个视觉空间" in issues[0]

    repaired_content = _repaired_screenplay_content()
    no_issues = screenplay_spatial_issues(repaired_content)
    assert len(no_issues) == 0


@pytest.mark.parametrize(("scene_name", "action"), [
    ("苏棠公寓厨房", "顾珩靠在厨房门框，身后透来客厅的暖光。"),
    ("苏棠公寓客厅", "苏棠从厨房端着菜盘走进客厅，将菜盘放在桌上。"),
])
def test_相邻空间仅作背景或入场来源_不误判为同场跨空间(scene_name, action):
    assert screenplay_spatial_issues(_spatial_scene(scene_name, action)) == []


def test_update_screenplay_auto_repairs_spatial_issues_on_confirm(writing_env, monkeypatch):
    """验证确认剧本时如果存在空间冲突，系统自动调用文字模型修复并完成确认。"""
    database, service, project, chapter = writing_env
    mock_provider = MockRepairTextProvider(repair_success=True)
    monkeypatch.setattr(
        service,
        "_provider",
        lambda *args, **kwargs: (mock_provider, {"id": "mock-text", "params": {}}),
    )

    conflict_content = _conflict_screenplay_content()
    # 先保存为 ready
    saved_ready = service.update_screenplay(
        chapter["id"], {"content": conflict_content, "status": "ready"}
    )
    assert saved_ready["status"] == "ready"

    # 点击确认：触发自动修复
    saved_confirmed = service.update_screenplay(
        chapter["id"],
        {"content": conflict_content, "status": "confirmed"},
    )
    assert saved_confirmed["status"] == "confirmed"
    assert len(mock_provider.calls) == 1
    # 确认后的剧本已被拆分成两个场次
    assert len(saved_confirmed["content"]["scenes"]) == 2
    assert saved_confirmed["content"]["scenes"][0]["scene_name"] == "苏棠公寓厨房"
    assert saved_confirmed["content"]["scenes"][1]["scene_name"] == "苏棠公寓客厅"


def test_update_screenplay_fails_when_spatial_repair_unsuccessful(writing_env, monkeypatch):
    """验证当文字模型未能解决空间冲突时，如期抛出不能确认的错误。"""
    database, service, project, chapter = writing_env
    mock_provider = MockRepairTextProvider(repair_success=False)
    monkeypatch.setattr(
        service,
        "_provider",
        lambda *args, **kwargs: (mock_provider, {"id": "mock-text", "params": {}}),
    )

    conflict_content = _conflict_screenplay_content()
    with pytest.raises(ServiceError) as exc_info:
        service.update_screenplay(
            chapter["id"],
            {"content": conflict_content, "status": "confirmed"},
        )
    assert "剧本不能确认" in str(exc_info.value.detail)
    assert "同时出现“客厅”与“厨房”" in str(exc_info.value.detail)


def test_handle_screenplay_auto_repairs_spatial_issues(writing_env, monkeypatch):
    """验证初次生成剧本时若模型输出存在空间问题，Job 内部自动触发修复重构。"""
    import asyncio
    database, service, project, chapter = writing_env

    # 模拟文字 Provider：第一次生成有冲突，第二次修复生成无冲突
    class StepwiseTextProvider:
        def __init__(self) -> None:
            self.step = 0

        async def generate_json(self, **values: Any) -> Any:
            if values["schema"] is StoryReviewOutput:
                items = json.loads(values["user_prompt"])["items"]
                return StoryReviewOutput(checked_refs=[item["ref"] for item in items], issues=[])
            if values["schema"] is ScreenplayOutput:
                self.step += 1
                if self.step == 1:
                    return ScreenplayOutput.model_validate(_conflict_screenplay_content())
                return ScreenplayOutput.model_validate(_repaired_screenplay_content())
            from app.schemas import NovelAnalysisOutput
            if values["schema"] is NovelAnalysisOutput:
                return NovelAnalysisOutput.model_validate({
                    "summary": "概括",
                    "genre": "都市",
                    "time_period": "现代",
                    "locations": ["公寓"],
                    "worldview": "现实",
                    "main_characters": ["苏棠"],
                    "character_relations": [],
                    "core_conflict": "生活",
                    "plot_structure": {"beginning": "起", "middle": "承", "end": "合"},
                    "emotion_curve": [],
                    "foreshadowing": [],
                    "visualizable_content": [],
                    "hard_to_visualize": [],
                    "production_risks": [],
                })
            raise AssertionError(f"未预期的 Schema: {values['schema']}")

    provider = StepwiseTextProvider()
    # 本测试手动执行处理器，禁止后台线程同时消费同一任务。
    monkeypatch.setattr(service.jobs.runner, "enqueue", lambda _job_id: None)
    monkeypatch.setattr(
        service,
        "_provider",
        lambda *args, **kwargs: (provider, {"id": "mock-text", "params": {}}),
    )

    queued = service.queue_screenplay(chapter["id"], {})
    job_record = service.jobs.repository.require(queued["id"])
    result = asyncio.run(service.handle_screenplay(job_record))
    assert "content" in result
    # 验证修复后包含 2 个场次，没有空间警告
    assert len(result["content"]["scenes"]) == 2
    assert provider.step == 2
    assert result["repair_rounds"] == 1
    assert not any("疑似跨越多个视觉空间" in w for w in result["warnings"])


def _spatial_scene(scene_name: str, action: str) -> dict[str, Any]:
    return {"scenes": [{"scene_no": 1, "scene_name": scene_name, "action": action}]}


@pytest.mark.parametrize(
    ("scene_name", "action", "label"),
    [
        (
            "苏棠的公寓玄关",
            "苏棠拉开门，顾珩站在门外，手里拎着两瓶酒。她侧身让开。"
            "他走进来，脚步在玄关停了一下——鞋柜上放着那只马克杯。"
            "苏棠顺着他的目光看过去，转身往厨房走。",
            "开门迎客后落点仍在玄关",
        ),
        ("苏棠的公寓玄关", "她推开门，让他走进玄关，两人站着说话。", "进入的就是本场空间"),
        ("苏棠公寓客厅", "她推开门，端着菜走进客厅坐下。", "进入的就是本场空间"),
        ("烧烤店", "他拉开店门走进店内，找了个位置坐下。", "店内与烧烤店同一空间"),
        ("办公楼大堂", "保安推开门，人群涌入大堂内。", "大堂内与办公楼大堂同一空间"),
    ],
)
def test_spatial_issues_allows_entering_own_scene_space(
    scene_name: str, action: str, label: str
) -> None:
    """进入本场自身空间不算跨空间，不得阻断剧本确认。

    回归：玄关场次里写「他走进来」被判为跨越多个视觉空间，剧本永远无法确认。
    """
    assert screenplay_spatial_issues(_spatial_scene(scene_name, action)) == [], label


@pytest.mark.parametrize(
    ("scene_name", "action", "label"),
    [
        ("苏棠公寓客厅", "她拉开门，转身走进厨房倒水。", "客厅走进厨房"),
        ("公寓公共走廊", "她拉开门，屋里一片漆黑，她探头看了一眼。", "走廊场次描述屋内"),
        ("烧烤店门口", "他推开门走进店内，门在身后合上。", "店门口走进店内"),
        ("写字楼外", "保安推开门，人群涌入大堂内。", "楼外进入大堂内"),
    ],
)
def test_spatial_issues_still_flags_real_space_crossing(
    scene_name: str, action: str, label: str
) -> None:
    """真正跨到另一个视觉空间仍必须拦截。

    「店门口走进店内」同时回归门匹配的贪婪缺陷：句尾再出现一次「门」时，
    贪婪量词会把关键文本整段跳过，导致真实跨空间漏检。
    """
    issues = screenplay_spatial_issues(_spatial_scene(scene_name, action))
    assert len(issues) == 1, label
    assert "开门或开锁后进入了另一视觉空间" in issues[0]
