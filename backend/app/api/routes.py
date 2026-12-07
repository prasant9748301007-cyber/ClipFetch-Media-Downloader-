import json
import logging

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from starlette.background import BackgroundTask

from app.services.download_service import (
    claim_download_file,
    download_authorized_media,
    DownloadServiceError,
    get_download_job,
    iter_download_progress,
    start_download_job,
)

from pydantic import BaseModel, Field

from app.services.platform_detector import detect_platform
from app.services.media_service import (
    get_media_metadata,
    MediaServiceError,
)

logger = logging.getLogger(__name__)


router = APIRouter(prefix="/api", tags=["Media"])


class URLRequest(BaseModel):
    url: str = Field(
        ...,
        min_length=1,
        max_length=2048,
        description="The media URL to validate.",
    )
class DownloadRequest(BaseModel):
    url: str = Field(
        ...,
        min_length=1,
        max_length=2048,
        description="The authorized media URL.",
    )

    format_id: str = Field(
        default="best",
        min_length=1,
        max_length=40,
        description="A format identifier returned for this media.",
    )


@router.post("/validate-url")
async def validate_url(request: URLRequest):
    """Validate a URL and identify its platform."""

    return detect_platform(request.url)


@router.post("/metadata")
async def get_metadata(request: URLRequest):
    """Retrieve metadata for supported, accessible media."""

    try:
        metadata = await get_media_metadata(request.url)

        return {
            "success": True,
            "message": "Media metadata retrieved successfully.",
            "media": metadata,
        }

    except MediaServiceError as exc:
        logger.warning("Metadata request failed: %s", str(exc))
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        ) from exc

    except Exception as exc:
        logger.exception("Unexpected metadata endpoint error.")
        raise HTTPException(
            status_code=500,
            detail="An unexpected server error occurred.",
        ) from exc
def _build_media_file_response(
    file_path,
    temporary_directory,
    is_audio: bool,
    *,
    allow_ranges: bool = True,
) -> FileResponse:
    """Create a streaming FileResponse that cleans up its temp dir afterward."""

    headers = None if allow_ranges else {"Accept-Ranges": "none"}

    return FileResponse(
        path=file_path,
        filename=(
            "clipfetch_audio.mp3"
            if is_audio
            else "clipfetch_media.mp4"
        ),
        media_type=(
            "audio/mpeg"
            if is_audio
            else "video/mp4"
        ),
        headers=headers,
        background=BackgroundTask(
            temporary_directory.cleanup
        ),
    )


@router.post("/download")
async def download_media_endpoint(request: DownloadRequest):
    """Download media and return it as an MP4 or MP3 file."""

    temporary_directory = None

    try:
        file_path, temporary_directory = (
            await download_authorized_media(
                request.url,
                request.format_id,
            )
        )

        return _build_media_file_response(
            file_path,
            temporary_directory,
            request.format_id == "audio_mp3",
        )

    except DownloadServiceError as exc:
        logger.warning("Download request failed: %s", str(exc))
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        ) from exc

    except Exception as exc:
        if temporary_directory is not None:
            temporary_directory.cleanup()

        logger.exception("Unexpected download endpoint error.")

        raise HTTPException(
            status_code=500,
            detail="An unexpected download error occurred.",
        ) from exc


@router.post("/download/start")
async def start_download_endpoint(request: DownloadRequest):
    """Start a tracked media download and return its progress token."""

    try:
        download_id = await start_download_job(
            request.url,
            request.format_id,
        )
        return {
            "download_id": download_id,
            "status": "starting",
        }
    except DownloadServiceError as exc:
        logger.warning("Download start failed: %s", str(exc))
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        ) from exc
    except Exception as exc:
        logger.exception("Unexpected download start error.")
        raise HTTPException(
            status_code=500,
            detail="An unexpected download error occurred.",
        ) from exc


@router.get("/download/{download_id}/progress")
async def stream_download_progress(download_id: str):
    """Stream real-time Server-Sent Events for an active download job."""

    if get_download_job(download_id) is None:
        raise HTTPException(
            status_code=404,
            detail="Download session not found or expired.",
        )

    async def event_stream():
        try:
            async for event in iter_download_progress(download_id):
                if event is None:
                    yield ": keepalive\n\n"
                else:
                    yield f"data: {json.dumps(event)}\n\n"
        except DownloadServiceError as exc:
            yield f"data: {json.dumps({'status': 'error', 'detail': str(exc)})}\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/download/{download_id}/file")
async def download_job_file(download_id: str):
    """Stream the completed media file for a tracked download job."""

    temporary_directory = None

    try:
        file_path, temporary_directory, is_audio = claim_download_file(download_id)
        return _build_media_file_response(
            file_path,
            temporary_directory,
            is_audio,
            allow_ranges=False,
        )
    except DownloadServiceError as exc:
        raise HTTPException(
            status_code=404,
            detail=str(exc),
        ) from exc
    except Exception as exc:
        if temporary_directory is not None:
            temporary_directory.cleanup()
        logger.exception("Unexpected download file error.")
        raise HTTPException(
            status_code=500,
            detail="An unexpected download error occurred.",
        ) from exc
