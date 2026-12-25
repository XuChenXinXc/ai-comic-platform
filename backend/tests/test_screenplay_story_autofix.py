from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.db import Database
from app.prompts import load_prompt
from app.schemas import ScreenplayOutput, StoryReviewOutput
from app.services.chapter_service import ChapterService
from app.services.errors import ServiceError
from app.services.file_service import FileService
from app.services.project_service import ProjectService
from app.services.writing_service import WritingService

SOURCE_TEXT = (
    "顾珩站在门外，手里拎着两瓶酒。苏棠一眼认出他是顾家二少，这些年她一直躲着顾家的人，"
    "不敢和顾家有任何牵扯。她握着门把手，指节发白，脚步下意识往后挪了半步，视线飘向走廊尽头，"
    "想找个借口把人打发走。楼道里的声控灯忽明忽暗，映得他手里的酒瓶泛着冷光。苏棠深吸一口气，"
    "侧身让开一条缝，心里盘算着说完两句就关门。她这些年改了手机号，搬了三次家，就是为了避开顾家的人，"
    "可他还是找上门来了。门外的风灌进来，吹得她衣角翻飞，她把衣领拢了拢，没有请人进屋的意思。"
    "他说上次在楼下碰见只是顺路，苏棠当时没信。\n\n"
    "门锁是苏棠自己出钱换的，上次修锁师傅问她锁好不好用，她说好用。师傅还叮嘱她出门记得反锁，"
    "老小区的门锁容易被撬。苏棠谢过师傅，把新钥匙收进贴身的口袋。上周门锁松动，是顾珩顺路过来帮她修好的，"
    "她当时问他你为什么帮我，他说因为顺路。苏棠回他不用还了，自己能应付。她把话说得干脆，"
    "不想在钱上再欠顾家半分人情，可想起上周修门锁的事，现在有点信他真的是顺路。走廊里有人经过，"
    "她下意识压低了声音，不想让邻居听见顾家的事。顾珩把酒递过来，她没有接，只说东西拿回去，心意领了。"
    "她转身把门带上半扇，隔着门缝说改天再联系，不想在门口多作停留。"
)

FIRST_ISSUES = [
    "P001 顾家二少身份认定缺失：原文写明苏棠认出顾珩是顾家二少且一直躲着顾家的人，"
    "剧本只写侧身让进门，未在旁白或动作中落实身份认定与持续躲避。",
    "P002 门锁归属与修锁回忆问答缺失：门锁是苏棠自己出钱换的，且有修锁师傅回访问答，"
    "剧本未写；“不用还”对白归属错误：顾珩的问句与苏棠的回应并入同一条对白，须拆分并归属到正确说话人。",
]


def _conflict_screenplay_content() -> dict[str, Any]:
    """复核问题未落实的剧本：无身份认定/门锁旁白，对白问答并入一条归属错误。"""
    return {
        "title": "测试剧本",
        "logline": "一句话梗概",
        "scenes": [
            {
                "scene_no": 1,
                "scene_name": "苏棠公寓门口",
                "time_weather": "傍晚 / 阴",
                "characters": ["苏棠", "顾珩"],
                "objective": "门口相见",
                "action": "顾珩站在门外，手里拎着两瓶酒。苏棠侧身让他进屋。",
                "dialogue": [
                    {"speaker": "顾珩", "text": "最近可好？不用还也没关系，不用还了自己能应付。"}
                ],
                "narration": [],
                "emotion": "平静",
                "transition_to_next": "两人进屋",
                "source_refs": ["P001", "P002"],
            }
        ],
    }


def _repaired_screenplay_content() -> dict[str, Any]:
    """修复后：身份认定与门锁归属落到旁白，对白拆分并归属到正确说话人。"""
    return {
        "title": "测试剧本",
        "logline": "一句话梗概",
        "scenes": [
            {
                "scene_no": 1,
                "scene_name": "苏棠公寓门口",
                "time_weather": "傍晚 / 阴",
                "characters": ["苏棠", "顾珩"],
                "objective": "门口相见",
                "action": "顾珩站在门外，手里拎着两瓶酒。苏棠侧身让他进屋，视线一直避开顾家的人。",
                "dialogue": [
                    {"speaker": "顾珩", "text": "最近可好？"},
                    {"speaker": "顾珩", "text": "欠的钱不用还也没关系。"},
                    {"speaker": "苏棠", "text": "不用还了，自己能应付。"},
                ],
                "narration": [
                    "苏棠一眼认出他是顾家二少，这些年她一直躲着顾家的人。",
                    "门锁是苏棠自己出钱换的，上次修锁师傅问她锁好不好用，她说好用。",
                ],
                "emotion": "平静",
                "transition_to_next": "两人进屋",
                "source_refs": ["P001", "P002"],
            }
        ],
    }


class MockStoryTextProvider:
    """按轮次返回复核 issues，修复调用按轮次返回预设修复稿。"""

    def __init__(
        self,
        *,
        review_issues_by_call: list[list[str]],
        repaired_contents: list[dict[str, Any]] | dict[str, Any],
    ) -> None:
        self.review_issues_by_call = review_issues_by_call
        if isinstance(repaired_contents, dict):
            self.repaired_contents = [repaired_contents]
        else:
            self.repaired_contents = repaired_contents
        self.review_calls = 0
        self.repair_calls: list[dict[str, Any]] = []

    async def generate_json(self, **values: Any) -> Any:
        if values["schema"] is StoryReviewOutput:
            self.review_calls += 1
            refs = [x["ref"] for x in json.loads(values["user_prompt"])["items"]]
            index = min(self.review_calls - 1, len(self.review_issues_by_call) - 1)
            return StoryReviewOutput.model_validate(
                {"checked_refs": refs, "issues": self.review_issues_by_call[index]}
            )
        self.repair_calls.append(values)
        index = min(len(self.repair_calls) - 1, len(self.repaired_contents) - 1)
        return ScreenplayOutput.model_validate(self.repaired_contents[index])


def _mock_provider(
    *,
    first_issues: list[str],
    second_issues: list[str],
    repaired_content: dict[str, Any],
) -> MockStoryTextProvider:
    """兼容旧单轮用法的快捷构造：首轮复核 issues + 二轮及以后复核结果。"""
    return MockStoryTextProvider(
        review_issues_by_call=[first_issues, second_issues],
        repaired_contents=repaired_content,
    )


@pytest.fixture
def writing_env(tmp_path: Path):
    database = Database(f"sqlite:///{(tmp_path / 'story_autofix.db').as_posix()}")
    database.initialize(seed_mock_providers=True)
    project = ProjectService(database, FileService(tmp_path)).create({"name": "剧情测试项目"})
    chapter = ChapterService(database, FileService(tmp_path)).create(
        project["id"],
        {"title": "第一章", "source_text": SOURCE_TEXT},
    )
    service = WritingService(database)
    yield database, service, project, chapter
    database.dispose()


def _patch_provider(service: WritingService, monkeypatch, provider) -> None:
    monkeypatch.setattr(
        service,
        "_provider",
        lambda *args, **kwargs: (provider, {"id": "mock-text", "params": {}}),
    )


def test_update_screenplay_auto_repairs_story_issues_on_confirm(writing_env, monkeypatch):
    """确认时首次复核有 issues 则自动修复一次，二次复核通过后保存修复稿。"""
    database, service, project, chapter = writing_env
    mock_provider = _mock_provider(
        first_issues=FIRST_ISSUES,
        second_issues=[],
        repaired_content=_repaired_screenplay_content(),
    )
    _patch_provider(service, monkeypatch, mock_provider)

    repair_spy_calls: list[Any] = []
    original_repair = service._repair_story_issues

    async def _spied_repair(*args: Any, **kwargs: Any) -> Any:
        repair_spy_calls.append(kwargs.get("issues"))
        return await original_repair(*args, **kwargs)

    monkeypatch.setattr(service, "_repair_story_issues", _spied_repair)

    saved_ready = service.update_screenplay(
        chapter["id"], {"content": _conflict_screenplay_content(), "status": "ready"}
    )
    assert saved_ready["status"] == "ready"

    saved_confirmed = service.update_screenplay(
        chapter["id"],
        {"content": _conflict_screenplay_content(), "status": "confirmed"},
    )
    assert saved_confirmed["status"] == "confirmed"
    # 修复函数被调用一次，且收到的是首次复核的 issues
    assert len(repair_spy_calls) == 1
    assert repair_spy_calls[0] == FIRST_ISSUES
    assert mock_provider.review_calls == 2
    assert len(mock_provider.repair_calls) == 1
    # 修复走专用的剧情修复模板，输入包含复核问题与待修复剧本
    repair_call = mock_provider.repair_calls[0]
    assert repair_call["system_prompt"] == load_prompt("screenplay_story_repair")
    assert "【剧情复核问题】" in repair_call["user_prompt"]
    assert "【待修复的当前剧本】" in repair_call["user_prompt"]

    scene = saved_confirmed["content"]["scenes"][0]
    # 身份认定与门锁归属落实到旁白
    assert any("顾家二少" in item for item in scene["narration"])
    assert any("门锁是苏棠自己出钱换的" in item for item in scene["narration"])
    # “不用还”问答拆分并归属到正确说话人，回应不可并入问句
    assert scene["dialogue"] == [
        {"speaker": "顾珩", "text": "最近可好？"},
        {"speaker": "顾珩", "text": "欠的钱不用还也没关系。"},
        {"speaker": "苏棠", "text": "不用还了，自己能应付。"},
    ]


def test_update_screenplay_conflict_when_story_repair_returns_none(
    writing_env, monkeypatch
):
    """修复返回 None 时回退到原报错，带上首次复核的问题。"""
    database, service, project, chapter = writing_env
    mock_provider = _mock_provider(
        first_issues=FIRST_ISSUES,
        second_issues=[],
        repaired_content=_repaired_screenplay_content(),
    )
    _patch_provider(service, monkeypatch, mock_provider)

    async def _none_repair(*args: Any, **kwargs: Any) -> Any:
        return None

    monkeypatch.setattr(service, "_repair_story_issues", _none_repair)

    with pytest.raises(ServiceError) as exc_info:
        service.update_screenplay(
            chapter["id"],
            {"content": _conflict_screenplay_content(), "status": "confirmed"},
        )
    assert "剧本剧情复核未通过" in str(exc_info.value.detail)
    assert "P001" in str(exc_info.value.detail)


def test_update_screenplay_conflict_when_story_issues_remain_after_repair(
    writing_env, monkeypatch
):
    """3 轮仍有 issues 时抛 conflict：最后一版修复稿以 ready 落库，带剩余问题。"""
    database, service, project, chapter = writing_env
    remaining = ["P002 门锁归属仍未落实到旁白或动作中，自动修复后仍存在。"]
    mock_provider = MockStoryTextProvider(
        review_issues_by_call=[FIRST_ISSUES, remaining, remaining, remaining],
        repaired_contents=_repaired_screenplay_content(),
    )
    _patch_provider(service, monkeypatch, mock_provider)

    with pytest.raises(ServiceError) as exc_info:
        service.update_screenplay(
            chapter["id"],
            {"content": _conflict_screenplay_content(), "status": "confirmed"},
        )
    assert "自动修复后仍存在" in str(exc_info.value.detail)
    assert "门锁归属仍未落实" in str(exc_info.value.detail)
    # 相同修复稿沿用原复核；不会通过反复抽样把同一份问题稿放行。
    assert mock_provider.review_calls == 2
    assert len(mock_provider.repair_calls) == 3
    # 最后一版修复稿已以 ready 落库（revision+1），人工可继续改
    progressed = service.get_screenplay(chapter["id"])
    assert progressed["status"] == "ready"
    assert progressed["revision"] == 1
    scene = progressed["content"]["scenes"][0]
    assert any("门锁是苏棠自己出钱换的" in item for item in scene["narration"])


def test_update_screenplay_no_repair_when_mock_review_passes(writing_env):
    """Mock Provider 复核返回空 issues 时不触发修复分支，直接确认。"""
    database, service, project, chapter = writing_env
    saved_confirmed = service.update_screenplay(
        chapter["id"],
        {"content": _repaired_screenplay_content(), "status": "confirmed"},
    )
    assert saved_confirmed["status"] == "confirmed"
    assert len(saved_confirmed["content"]["scenes"]) == 1


def _lock_recall_conflict_content() -> dict[str, Any]:
    """门锁错归属＋走廊回忆问答缺失的剧本：错写成他那扇门，无问答三件套。"""
    return {
        "title": "测试剧本",
        "logline": "一句话梗概",
        "scenes": [
            {
                "scene_no": 1,
                "scene_name": "苏棠公寓门口",
                "time_weather": "傍晚 / 阴",
                "characters": ["苏棠", "顾珩"],
                "objective": "门口相见",
                "action": "顾珩站在门外。苏棠看了一眼他那扇门上松动的门锁。",
                "dialogue": [
                    {"speaker": "顾珩", "text": "最近可好？不用还也没关系。"}
                ],
                "narration": [],
                "emotion": "平静",
                "transition_to_next": "两人进屋",
                "source_refs": ["P001", "P002"],
            }
        ],
    }


def _lock_recall_repaired_content() -> dict[str, Any]:
    """修复后：门锁归属写对＋回忆问答三件套齐全＋顺路呼应两处保留。"""
    return {
        "title": "测试剧本",
        "logline": "一句话梗概",
        "scenes": [
            {
                "scene_no": 1,
                "scene_name": "苏棠公寓门口",
                "time_weather": "傍晚 / 阴",
                "characters": ["苏棠", "顾珩"],
                "objective": "门口相见",
                "action": (
                    "顾珩站在门外。苏棠想起上周门锁松动，顾珩顺路过来帮她修好苏棠家的门锁。"
                    "上次在楼下碰见他说只是顺路。"
                ),
                "dialogue": [
                    {"speaker": "顾珩", "text": "最近可好？"},
                    {"speaker": "苏棠", "text": "不用还了，自己能应付。"},
                ],
                "narration": [
                    "门锁是苏棠自己出钱换的苏棠家门锁，上周松动后已修好。",
                    "她想起上周问顾珩‘你为什么帮我？’，顾珩答‘因为顺路。’",
                    "苏棠当时没信他是顺路，想起上周修门锁的事，现在有点信了。",
                ],
                "emotion": "平静",
                "transition_to_next": "两人进屋",
                "source_refs": ["P001", "P002"],
            }
        ],
    }


_LOCK_RECALL_ISSUES = [
    "P001/P002 门锁归属错误：苏棠家门锁被写成顾珩的门，且与门锁已被修好矛盾。",
    "PO07 走廊回忆问答缺失：上周修门锁/你为什么帮我/因为顺路/当时没信现在有点信缺失，"
    "且与 PO02 顺路呼应，要求两处同时保留顺路关键词。",
]


def test_update_screenplay_converges_in_multiple_rounds(writing_env, monkeypatch):
    """多轮收敛：首轮修复后仍剩 1 条，次轮修复后清空，最终 confirmed。"""
    database, service, project, chapter = writing_env
    leftover = ["P002 门锁归属仍需补心理转折。"]
    partially_fixed = _conflict_screenplay_content()
    partially_fixed["scenes"][0]["narration"] = ["苏棠认出顾珩是顾家二少。"]
    mock_provider = MockStoryTextProvider(
        review_issues_by_call=[FIRST_ISSUES, leftover, []],
        repaired_contents=[
            partially_fixed,
            _repaired_screenplay_content(),
        ],
    )
    _patch_provider(service, monkeypatch, mock_provider)

    saved_confirmed = service.update_screenplay(
        chapter["id"],
        {"content": _conflict_screenplay_content(), "status": "confirmed"},
    )
    assert saved_confirmed["status"] == "confirmed"
    assert mock_provider.review_calls == 3
    assert len(mock_provider.repair_calls) == 2
    scene = saved_confirmed["content"]["scenes"][0]
    assert any("门锁是苏棠自己出钱换的" in item for item in scene["narration"])


def test_story_repair_prompt_and_content_cover_lock_recall(writing_env, monkeypatch):
    """门锁归属＋问答三件套：修复 prompt 含硬约束关键词，修复稿三处齐全。"""
    database, service, project, chapter = writing_env
    mock_provider = MockStoryTextProvider(
        review_issues_by_call=[_LOCK_RECALL_ISSUES, []],
        repaired_contents=_lock_recall_repaired_content(),
    )
    _patch_provider(service, monkeypatch, mock_provider)

    saved_confirmed = service.update_screenplay(
        chapter["id"],
        {"content": _lock_recall_conflict_content(), "status": "confirmed"},
    )
    assert saved_confirmed["status"] == "confirmed"
    repair_call = mock_provider.repair_calls[0]
    assert repair_call["system_prompt"] == load_prompt("screenplay_story_repair")
    system_prompt = repair_call["system_prompt"]
    # 修复模板包含本次失败模式的通用硬约束关键词，且不含测试小说硬编码
    assert "先删错归属句再写对归属句" in system_prompt
    assert "三件套" in system_prompt
    assert "同时保留两处关键词" in system_prompt
    assert "不得混入当下 dialogue" in system_prompt
    assert "苏棠" not in system_prompt
    assert "顾珩" not in system_prompt
    assert "PO07" not in system_prompt

    scene = saved_confirmed["content"]["scenes"][0]
    # 门锁归属写对：苏棠家门锁已修好，不得再写成他那扇门
    assert "他那扇门" not in scene["action"]
    assert "苏棠家" in scene["action"] or any("苏棠家" in item for item in scene["narration"])
    assert "修好" in scene["action"] or any("修好" in item for item in scene["narration"])
    # 回忆问答三件套：action 想起上周＋具体事件
    assert "想起上周" in scene["action"]
    # 回忆问答在旁白标注过去，不混入当下 dialogue。
    speakers = [(item["speaker"], item["text"]) for item in scene["dialogue"]]
    assert not any("你为什么帮我" in text or "因为顺路" in text for _, text in speakers)
    assert any(
        "上周" in item and "你为什么帮我" in item
        and "顾珩答" in item and "因为顺路" in item
        for item in scene["narration"]
    )
    # 心理转折：当时没信／现在有点信
    assert any("当时没信" in item and "现在有点信" in item for item in scene["narration"])
    # 顺路呼应两处保留
    assert scene["action"].count("顺路") + sum(
        item.count("顺路") for item in scene["narration"]
    ) + sum(text.count("顺路") for _, text in speakers) >= 2
