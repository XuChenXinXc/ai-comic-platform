from fastapi import APIRouter, Depends, File, HTTPException, Response, UploadFile, status
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

from app.api.schemas import AssetBatchRequest, GenerateRequest, MediaBatchRequest
from app.dependencies import get_media_service
from app.services.constants import MAX_IMAGE_SIZE, MAX_VIDEO_SIZE
from app.services.media_service import MediaService

router = APIRouter(tags=["media"])


def _read_upload(file: UploadFile, max_bytes: int) -> tuple[str, str, bytes]:
    # 同步读取（FastAPI 的 UploadFile.read 在事件循环外调用）：
    # 上传处理器用普通 def 由 FastAPI 线程池执行，避免阻塞事件循环。
    data = file.file.read(max_bytes + 1) if file.file is not None else b""
    if len(data) > max_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail="文件大小超过限制",
        )
    return file.filename or "upload", file.content_type or "", data


@router.get("/assets/{asset_id}/images")
def list_asset_images(
    asset_id: str,
    service: MediaService = Depends(get_media_service),
) -> list[dict]:
    return service.list_asset_images(asset_id)


@router.post("/assets/{asset_id}/images/generate", status_code=status.HTTP_202_ACCEPTED)
def generate_asset_image(
    asset_id: str,
    body: GenerateRequest,
    service: MediaService = Depends(get_media_service),
) -> dict:
    return service.queue_asset_image(asset_id, body.model_dump())


@router.post(
    "/projects/{project_id}/assets/images/batch",
    status_code=status.HTTP_202_ACCEPTED,
)
def generate_asset_images_batch(
    project_id: str,
    body: AssetBatchRequest,
    service: MediaService = Depends(get_media_service),
) -> dict:
    return service.queue_asset_image_batch(project_id, body.model_dump())


@router.post("/assets/{asset_id}/images/upload", status_code=status.HTTP_201_CREATED)
def upload_asset_image(
    asset_id: str,
    file: UploadFile = File(...),
    service: MediaService = Depends(get_media_service),
) -> dict:
    return service.upload_asset_image(asset_id, *_read_upload(file, MAX_IMAGE_SIZE))


@router.put("/asset-images/{image_id}/current")
def set_current_asset_image(
    image_id: str,
    service: MediaService = Depends(get_media_service),
) -> dict:
    return service.set_current("asset_image", image_id)


@router.delete("/asset-images/{image_id}/current")
def unset_current_asset_image(
    image_id: str,
    service: MediaService = Depends(get_media_service),
) -> dict:
    return service.unset_current("asset_image", image_id)


@router.delete("/asset-images/{image_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_asset_image(
    image_id: str,
    service: MediaService = Depends(get_media_service),
) -> Response:
    service.delete_version("asset_image", image_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/shots/{shot_id}/keyframes")
def list_keyframes(
    shot_id: str,
    service: MediaService = Depends(get_media_service),
) -> list[dict]:
    return service.list_keyframes(shot_id)


@router.post("/shots/{shot_id}/keyframes/generate", status_code=status.HTTP_202_ACCEPTED)
def generate_keyframe(
    shot_id: str,
    body: GenerateRequest,
    service: MediaService = Depends(get_media_service),
) -> dict:
    return service.queue_keyframe(shot_id, body.model_dump())


@router.post(
    "/projects/{project_id}/keyframes/batch",
    status_code=status.HTTP_202_ACCEPTED,
)
def generate_keyframes_batch(
    project_id: str,
    body: MediaBatchRequest,
    service: MediaService = Depends(get_media_service),
) -> dict:
    return service.queue_keyframe_batch(project_id, body.model_dump())


@router.post(
    "/chapters/{chapter_id}/keyframes/batch",
    status_code=status.HTTP_202_ACCEPTED,
)
def generate_keyframes_batch_chapter(
    chapter_id: str,
    body: MediaBatchRequest,
    service: MediaService = Depends(get_media_service),
) -> dict:
    return service.queue_keyframe_batch_chapter(chapter_id, body.model_dump())


@router.post("/shots/{shot_id}/keyframes/upload", status_code=status.HTTP_201_CREATED)
def upload_keyframe(
    shot_id: str,
    file: UploadFile = File(...),
    service: MediaService = Depends(get_media_service),
) -> dict:
    return service.upload_keyframe(shot_id, *_read_upload(file, MAX_IMAGE_SIZE))


@router.put("/keyframes/{keyframe_id}/current")
def set_current_keyframe(
    keyframe_id: str,
    service: MediaService = Depends(get_media_service),
) -> dict:
    return service.set_current("keyframe", keyframe_id)


@router.delete("/keyframes/{keyframe_id}/current")
def unset_current_keyframe(
    keyframe_id: str,
    service: MediaService = Depends(get_media_service),
) -> dict:
    return service.unset_current("keyframe", keyframe_id)


@router.delete("/keyframes/{keyframe_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_keyframe(
    keyframe_id: str,
    service: MediaService = Depends(get_media_service),
) -> Response:
    service.delete_version("keyframe", keyframe_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/shots/{shot_id}/videos")
def list_videos(
    shot_id: str,
    service: MediaService = Depends(get_media_service),
) -> list[dict]:
    return service.list_videos(shot_id)


@router.post("/shots/{shot_id}/videos/generate", status_code=status.HTTP_202_ACCEPTED)
def generate_video(
    shot_id: str,
    body: GenerateRequest,
    service: MediaService = Depends(get_media_service),
) -> dict:
    return service.queue_video(shot_id, body.model_dump())


@router.post(
    "/projects/{project_id}/videos/batch",
    status_code=status.HTTP_202_ACCEPTED,
)
def generate_videos_batch(
    project_id: str,
    body: MediaBatchRequest,
    service: MediaService = Depends(get_media_service),
) -> dict:
    return service.queue_video_batch(project_id, body.model_dump())


@router.post(
    "/chapters/{chapter_id}/videos/batch",
    status_code=status.HTTP_202_ACCEPTED,
)
def generate_videos_batch_chapter(
    chapter_id: str,
    body: MediaBatchRequest,
    service: MediaService = Depends(get_media_service),
) -> dict:
    return service.queue_video_batch_chapter(chapter_id, body.model_dump())


@router.post("/shots/{shot_id}/videos/upload", status_code=status.HTTP_201_CREATED)
def upload_video(
    shot_id: str,
    file: UploadFile = File(...),
    service: MediaService = Depends(get_media_service),
) -> dict:
    # 普通同步路由由 FastAPI 放入线程池执行：其中的 ffprobe/ffmpeg
    # 校验不会阻塞事件循环（与素材图/关键帧上传保持同一路由形态）。
    return service.upload_video(shot_id, *_read_upload(file, MAX_VIDEO_SIZE))


@router.put("/videos/{video_id}/current")
def set_current_video(
    video_id: str,
    service: MediaService = Depends(get_media_service),
) -> dict:
    return service.set_current("video", video_id)


@router.delete("/videos/{video_id}/current")
def unset_current_video(
    video_id: str,
    service: MediaService = Depends(get_media_service),
) -> dict:
    return service.unset_current("video", video_id)


@router.delete("/videos/{video_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_video(
    video_id: str,
    service: MediaService = Depends(get_media_service),
) -> Response:
    service.delete_version("video", video_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/videos/{video_id}/download", response_class=FileResponse)
def download_video(
    video_id: str,
    service: MediaService = Depends(get_media_service),
) -> FileResponse:
    path = service.resolve_video_download(video_id)
    media_type_map = {
        ".mp4": "video/mp4",
        ".webm": "video/webm",
        ".mov": "video/quicktime",
    }
    media_type = media_type_map.get(path.suffix.lower(), "application/octet-stream")
    return FileResponse(path, media_type=media_type, filename=path.name)


@router.get("/projects/{project_id}/videos/export", response_class=FileResponse)
def export_current_videos(
    project_id: str,
    service: MediaService = Depends(get_media_service),
) -> FileResponse:
    path = service.export_current_videos(project_id)
    return FileResponse(
        path,
        media_type="application/zip",
        filename=path.name,
        background=BackgroundTask(path.unlink, missing_ok=True),
    )
