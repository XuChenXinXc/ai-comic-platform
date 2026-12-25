"""字幕服务

处理字幕生成、编辑、导出等功能。
"""

import logging
import re
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import delete, insert, select

from app.db import Database, db
from app.models.tables import shot, shot_audio, shot_subtitle
from app.services.errors import bad_request, not_found
from app.services.utils import json_dumps, json_loads, new_id, row_dict, utc_now

logger = logging.getLogger(__name__)


def effective_crossfade_seconds(
    durations: Sequence[float],
    crossfade_seconds: float,
) -> float:
    """实际使用的叠化时长：单段不叠化，且不超过最短素材的一半；极短镜头自动关闭。"""
    if len(durations) < 2:
        return 0.0
    min_duration = float(min(durations))
    if min_duration <= 0.2:
        return 0.0
    return min(max(0.1, float(crossfade_seconds)), min_duration / 2)


def shot_start_offsets(
    durations: Sequence[float],
    crossfade_seconds: float | None,
) -> list[float]:
    """按真实视频时长计算每段素材在成片时间轴上的起始时间。

    crossfade_seconds 为 None 表示无叠化（偏移即累计时长）；否则按
    xfade 重叠公式扣减叠化时长。与合成服务的配音音轨偏移公式一致。
    """
    fade = (
        effective_crossfade_seconds(durations, crossfade_seconds)
        if crossfade_seconds is not None
        else 0.0
    )
    offsets: list[float] = []
    cursor = 0.0
    for index, duration in enumerate(durations):
        offsets.append(cursor)
        cursor += duration - (fade if index < len(durations) - 1 else 0)
    return offsets


class SubtitleService:
    def __init__(self, database: Database | None = None) -> None:
        self.database = database or db

    def generate_subtitle_from_audio(
        self, shot_id: str, *, dialogue_line_id: str | None = None
    ) -> list[dict[str, Any]]:
        """根据配音自动生成字幕时间轴。

        - 显式传入 dialogue_line_id 时只生成该行字幕（并累加前置行时长避免重叠）；
        - 未传 dialogue_line_id 时优先按所有行级当前配音依次生成连续字幕，
          无行级配音时回退 legacy 单镜槽。
        """
        with self.database.engine.connect() as connection:
            if dialogue_line_id is not None:
                line_records = connection.execute(
                    select(shot_audio)
                    .where(
                        shot_audio.c.shot_id == shot_id,
                        shot_audio.c.is_current == 1,
                        shot_audio.c.status == "completed",
                        shot_audio.c.dialogue_line_id.is_not(None),
                    )
                    .order_by(shot_audio.c.line_order, shot_audio.c.version_no.desc())
                ).fetchall()
                offset = 0.0
                target_dict: dict[str, Any] | None = None
                for rec in line_records:
                    rec_dict = row_dict(rec)
                    if rec_dict is None:
                        continue
                    if rec_dict.get("dialogue_line_id") == dialogue_line_id:
                        target_dict = rec_dict
                        break
                    offset += max(0.0, float(rec_dict.get("duration_sec") or 0.0))
                if target_dict is None:
                    raise not_found(f"分镜未生成该对白行配音：{shot_id}")
                duration_sec = float(target_dict.get("duration_sec") or 0.0)
                if duration_sec <= 0:
                    raise bad_request("配音时长无效，无法生成字幕")
                return [
                    {
                        "text": target_dict["dialogue_text"],
                        "start_time": round(offset, 3),
                        "end_time": round(offset + duration_sec, 3),
                        "style_preset": "default",
                        "dialogue_line_id": dialogue_line_id,
                        "audio_id": target_dict["id"],
                    }
                ]

            line_records = connection.execute(
                select(shot_audio)
                .where(
                    shot_audio.c.shot_id == shot_id,
                    shot_audio.c.is_current == 1,
                    shot_audio.c.status == "completed",
                    shot_audio.c.dialogue_line_id.is_not(None),
                )
                .order_by(shot_audio.c.line_order, shot_audio.c.version_no.desc())
            ).fetchall()
            if line_records:
                subtitle_data: list[dict[str, Any]] = []
                cursor = 0.0
                for rec in line_records:
                    rec_dict = row_dict(rec)
                    if rec_dict is None:
                        continue
                    duration_sec = float(rec_dict.get("duration_sec") or 0.0)
                    if duration_sec <= 0:
                        continue
                    text = str(rec_dict.get("dialogue_text") or "").strip()
                    if text:
                        subtitle_data.append(
                            {
                                "text": text,
                                "start_time": round(cursor, 3),
                                "end_time": round(cursor + duration_sec, 3),
                                "style_preset": "default",
                                "dialogue_line_id": rec_dict.get("dialogue_line_id"),
                                "audio_id": rec_dict.get("id"),
                            }
                        )
                    cursor += duration_sec
                if not subtitle_data:
                    raise bad_request("配音时长无效，无法生成字幕")
                return subtitle_data

            audio_record = connection.execute(
                select(shot_audio).where(
                    shot_audio.c.shot_id == shot_id,
                    shot_audio.c.is_current == 1,
                    shot_audio.c.status == "completed",
                    shot_audio.c.dialogue_line_id.is_(None),
                )
            ).first()
            if audio_record is None:
                raise not_found(f"分镜未生成配音：{shot_id}")
            audio_dict = row_dict(audio_record)
            dialogue_text = audio_dict["dialogue_text"]
            duration_sec = float(audio_dict.get("duration_sec") or 0.0)
            if duration_sec <= 0:
                raise bad_request("配音时长无效，无法生成字幕")
            return [
                {
                    "text": dialogue_text,
                    "start_time": 0.0,
                    "end_time": duration_sec,
                    "style_preset": "default",
                }
            ]

    def save_subtitles(
        self,
        shot_id: str,
        subtitles: list[dict[str, Any]],
        dialogue_line_id: str | None = None,
        audio_id: str | None = None,
        provenance: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """保存分镜字幕（兼容两参调用；按行 upsert）。

        无行 ID 时保持旧行为：删除整镜旧字幕后全量写入。
        有行 ID（顶层参数或单条目内 dialogue_line_id）时只删除该行旧字幕，
        并写入 dialogue_line_id + audio_id + provenance_json，不触碰其他行。
        """
        normalized_items = [
            item.model_dump() if hasattr(item, "model_dump") else dict(item)
            for item in subtitles
        ]
        with self.database.engine.begin() as connection:
            # 检查分镜是否存在
            shot_record = connection.execute(
                select(shot.c.id).where(shot.c.id == shot_id)
            ).first()
            if shot_record is None:
                raise not_found(f"分镜不存在：{shot_id}")

            line_scoped = dialogue_line_id is not None or any(
                bool(item.get("dialogue_line_id")) for item in normalized_items
            )
            if not line_scoped:
                # 旧行为：删除旧字幕
                connection.execute(delete(shot_subtitle).where(shot_subtitle.c.shot_id == shot_id))
            else:
                # 按行删除：只删本次涉及的行槽旧字幕（混合含 NULL 槽时一并清理）
                line_ids: list[str] = []
                has_null_line = False
                if dialogue_line_id is not None:
                    line_ids.append(dialogue_line_id)
                for item in normalized_items:
                    lid = item.get("dialogue_line_id") or dialogue_line_id
                    if lid:
                        if str(lid) not in line_ids:
                            line_ids.append(str(lid))
                    else:
                        has_null_line = True
                for lid in line_ids:
                    connection.execute(
                        delete(shot_subtitle).where(
                            shot_subtitle.c.shot_id == shot_id,
                            shot_subtitle.c.dialogue_line_id == lid,
                        )
                    )
                if has_null_line:
                    connection.execute(
                        delete(shot_subtitle).where(
                            shot_subtitle.c.shot_id == shot_id,
                            shot_subtitle.c.dialogue_line_id.is_(None),
                        )
                    )

            # 插入新字幕
            now = utc_now()
            for subtitle_item in normalized_items:
                subtitle_id = new_id("subtitle")
                item_line_id = subtitle_item.get("dialogue_line_id") or dialogue_line_id
                item_audio_id = subtitle_item.get("audio_id") or audio_id
                item_provenance = subtitle_item.get("provenance")
                if item_provenance is None:
                    raw_prov = subtitle_item.get("provenance_json")
                    if isinstance(raw_prov, str):
                        item_provenance = json_loads(raw_prov, {})
                    else:
                        item_provenance = raw_prov
                if item_provenance is None:
                    item_provenance = provenance
                values: dict[str, Any] = {
                    "id": subtitle_id,
                    "shot_id": shot_id,
                    "text": subtitle_item["text"],
                    "start_time": subtitle_item["start_time"],
                    "end_time": subtitle_item["end_time"],
                    "style_preset": subtitle_item.get("style_preset", "default"),
                    "created_at": now,
                }
                if line_scoped:
                    values["dialogue_line_id"] = item_line_id
                    values["audio_id"] = item_audio_id
                    values["provenance_json"] = json_dumps(item_provenance or {})
                connection.execute(
                    insert(shot_subtitle).values(**values)
                )

            # 返回保存后的字幕
            records = connection.execute(
                select(shot_subtitle)
                .where(shot_subtitle.c.shot_id == shot_id)
                .order_by(shot_subtitle.c.start_time)
            ).fetchall()

        return [row_dict(r) for r in records]

    def get_shot_subtitles(self, shot_id: str) -> list[dict[str, Any]]:
        """获取分镜字幕"""
        with self.database.engine.connect() as connection:
            records = connection.execute(
                select(shot_subtitle)
                .where(shot_subtitle.c.shot_id == shot_id)
                .order_by(shot_subtitle.c.start_time)
            ).fetchall()

        return [row_dict(r) for r in records]

    def export_chapter_srt(
        self,
        chapter_id: str,
        *,
        shot_video_durations: Mapping[str, float] | None = None,
        crossfade_seconds: float | None = None,
    ) -> str:
        """导出章节的 SRT 格式字幕文件

        Args:
            chapter_id: 章节 ID。
            shot_video_durations: 分镜 ID 到「当前完成视频实际时长」的映射。
                提供时，只有映射中的分镜参与时间轴累计（与合成视频轨跳过
                无视频分镜的行为一致），偏移按真实时长 + xfade 叠化计算，
                与配音音轨公式一致；映射外分镜的字幕不导出。
                未提供时保持旧行为：全部分镜按计划时长 duration_sec 累计。
            crossfade_seconds: 叠化时长；None 表示无叠化。
        """
        with self.database.engine.connect() as connection:
            # 获取章节所有分镜
            shot_records = connection.execute(
                select(shot.c.id, shot.c.shot_no, shot.c.duration_sec)
                .where(shot.c.chapter_id == chapter_id)
                .order_by(shot.c.shot_order)
            ).fetchall()

            if not shot_records:
                raise not_found(f"章节无分镜：{chapter_id}")

            # 确定参与时间轴的分镜及其时长来源
            if shot_video_durations is None:
                # 旧行为：全部分镜按计划时长累计
                participants = [
                    (shot_record, float(shot_record.duration_sec or 6.0))
                    for shot_record in shot_records
                ]
                fade_seconds = None
            else:
                # 新行为：只累计有当前视频的分镜的真实时长
                participants = [
                    (shot_record, float(shot_video_durations[shot_record.id]))
                    for shot_record in shot_records
                    if shot_record.id in shot_video_durations
                ]
                fade_seconds = crossfade_seconds
            offsets = shot_start_offsets(
                [duration for _, duration in participants],
                fade_seconds,
            )

            srt_content = []
            subtitle_index = 1

            for (shot_record, shot_duration), shot_offset in zip(
                participants, offsets, strict=True
            ):
                # 获取该分镜的字幕（按起始时间 + id 稳定排序）
                subtitle_records = connection.execute(
                    select(shot_subtitle)
                    .where(shot_subtitle.c.shot_id == shot_record.id)
                    .order_by(shot_subtitle.c.start_time, shot_subtitle.c.id)
                ).fetchall()
                window_end = shot_offset + max(0.0, float(shot_duration))

                for subtitle_record in subtitle_records:
                    subtitle_dict = row_dict(subtitle_record)
                    raw_start = shot_offset + float(subtitle_dict["start_time"] or 0.0)
                    raw_end = shot_offset + float(subtitle_dict["end_time"] or 0.0)
                    if shot_offset >= 0 and window_end > shot_offset and raw_start >= window_end:
                        continue
                    start = max(0.0, raw_start)
                    end = max(start, raw_end)
                    if shot_offset >= 0 and window_end > shot_offset:
                        end = min(end, window_end)
                    text = re.sub(
                        r"\n{2,}",
                        "\n",
                        str(subtitle_dict["text"] or "")
                        .replace("\r\n", "\n")
                        .replace("\r", "\n")
                        .strip(),
                    )
                    if not text:
                        continue

                    # SRT 格式
                    srt_content.append(str(subtitle_index))
                    srt_content.append(
                        f"{self._format_srt_time(start)} --> {self._format_srt_time(end)}"
                    )
                    srt_content.append(text)
                    srt_content.append("")  # 空行

                    subtitle_index += 1

        return "\n".join(srt_content)

    @staticmethod
    def _format_srt_time(seconds: float) -> str:
        """格式化 SRT 时间戳：00:00:00,000（整毫秒规避浮点精度漂移）"""
        total_ms = max(0, round(float(seconds) * 1000))
        total_secs, millis = divmod(total_ms, 1000)
        hours, remainder = divmod(total_secs, 3600)
        minutes, secs = divmod(remainder, 60)
        return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"

    def get_subtitle_styles(self) -> dict[str, dict[str, str]]:
        """获取预设字幕样式"""
        return {
            "default": {
                "name": "默认",
                "position": "bottom",
                "font": "Microsoft YaHei",
                "font_size": "24",
                "color": "white",
                "outline": "2",
                "outline_color": "black",
            },
            "top": {
                "name": "顶部",
                "position": "top",
                "font": "Microsoft YaHei",
                "font_size": "24",
                "color": "white",
                "outline": "2",
                "outline_color": "black",
            },
            "floating": {
                "name": "悬浮",
                "position": "middle",
                "font": "Microsoft YaHei",
                "font_size": "28",
                "color": "yellow",
                "outline": "3",
                "outline_color": "black",
            },
        }
