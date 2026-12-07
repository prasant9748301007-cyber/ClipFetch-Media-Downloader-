import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
import logging
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import yt_dlp

from yt_dlp.networking.impersonate import ImpersonateTarget
from app.services.platform_detector import detect_platform
from app.services.egress_proxy import get_egress_proxy_options
from app.services.network_security import (
    NetworkSecurityError,
    validate_public_host,
)
from app.services.retry_policy import get_retry_policy
logger = logging.getLogger(__name__)

DOWNLOAD_TIMEOUT = 180
FFMPEG_TIMEOUT = 90
MAX_URL_LENGTH = 2048
MAX_FILE_SIZE = 100 * 1024 * 1024  # 100 MB
MAX_CONCURRENT_DOWNLOADS = 2
DOWNLOAD_QUEUE_TIMEOUT = 5

_DOWNLOAD_SEMAPHORE = asyncio.Semaphore(
    MAX_CONCURRENT_DOWNLOADS
)

def _get_download_dir(configured: str | None = None) -> Path:
    """Return an absolute, configured temporary-file parent directory."""

    raw_path = (
        os.getenv("CLIPFETCH_TEMP_DIR", "")
        if configured is None
        else configured
    ).strip()
    directory = (
        Path(raw_path).expanduser()
        if raw_path
        else Path(tempfile.gettempdir()) / "clipfetch-downloads"
    )

    if not directory.is_absolute():
        raise ValueError("CLIPFETCH_TEMP_DIR must be an absolute path.")

    return directory


DOWNLOAD_DIR = _get_download_dir()


class DownloadServiceError(Exception):
    """Raised when a media download or conversion fails."""


def _validate_url(url: str) -> None:
    """Validate supported HTTPS media URLs."""

    if not isinstance(url, str) or not url.strip():
        raise DownloadServiceError("Please provide a media URL.")

    if len(url) > MAX_URL_LENGTH:
        raise DownloadServiceError("The URL is too long.")

    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        raise DownloadServiceError("Invalid media URL.") from exc

    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 443)
    ):
        raise DownloadServiceError("This URL is not permitted.")

    result = detect_platform(url)

    if not result.get("valid"):
        raise DownloadServiceError(
            "This media URL is not supported."
        )

def _get_format_selector(
    info: dict,
    format_id: str,
) -> str:
    """Select a format from metadata already extracted by the download worker."""

    if not info or info.get("_type") in {"playlist", "multi_video"}:
        raise DownloadServiceError(
            "This media is unavailable or playlist URLs are not supported."
        )

    if info.get("is_live"):
        raise DownloadServiceError(
            "Live streams are not supported."
        )

    if format_id in {"best", "download"}:
        return (
            "bestvideo[vcodec~='^(avc1|h264)']"
            "+bestaudio[acodec~='^(mp4a|aac)']/"
            "best[vcodec~='^(avc1|h264)'][acodec~='^(mp4a|aac)']/"
            "bestvideo+bestaudio/best"
        )

    selected = next(
        (
            item
            for item in info.get("formats", [])
            if str(item.get("format_id")) == format_id
        ),
        None,
    )

    if not selected:
        raise DownloadServiceError(
            "The selected video quality is no longer available. "
            "Please fetch the media again."
        )

    has_video = selected.get("vcodec") not in (None, "none")
    has_audio = selected.get("acodec") not in (None, "none")

    if not has_video:
        raise DownloadServiceError(
            "The selected format does not contain a video stream."
        )

    if has_audio:
        return format_id

    return f"{format_id}+bestaudio/best"

def _convert_to_mp4(input_path: Path, output_path: Path) -> None:
    """Create a compatible MP4, copying compatible streams when possible."""

    ffmpeg_path = shutil.which("ffmpeg")
    ffprobe_path = shutil.which("ffprobe")

    if not ffmpeg_path:
        raise DownloadServiceError(
            "FFmpeg is not installed or is not available in PATH."
        )

    def valid_output() -> bool:
        return output_path.is_file() and output_path.stat().st_size > 0

    copy_video = False
    copy_audio = False

    if ffprobe_path:
        probe_command = [
            ffprobe_path,
            "-v", "error",
            "-show_entries", "stream=codec_type,codec_name",
            "-of", "json",
            str(input_path),
        ]

        try:
            probe = subprocess.run(
                probe_command,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )

            if probe.returncode == 0:
                import json

                streams = json.loads(probe.stdout).get("streams", [])
                video_codecs = [
                    stream.get("codec_name")
                    for stream in streams
                    if stream.get("codec_type") == "video"
                ]
                audio_codecs = [
                    stream.get("codec_name")
                    for stream in streams
                    if stream.get("codec_type") == "audio"
                ]

                copy_video = bool(video_codecs) and all(
                    codec == "h264" for codec in video_codecs
                )
                # An absent audio stream is compatible with the optional map.
                copy_audio = all(codec == "aac" for codec in audio_codecs)

                logger.info(
                    "ClipFetch codec diagnostic | video=%s | audio=%s "
                    "| stream_copy_video=%s | stream_copy_audio=%s",
                    video_codecs,
                    audio_codecs,
                    copy_video,
                    copy_audio,
                )

        except (
            subprocess.TimeoutExpired,
            OSError,
            ValueError,
            TypeError,
        ):
            logger.warning(
                "Could not inspect source codecs; using H.264/AAC conversion."
            )

    # Remux already-compatible streams without decoding them.
    if copy_video and copy_audio:
        copy_command = [
            ffmpeg_path,
            "-nostdin",
            "-hide_banner",
            "-loglevel", "error",
            "-y",
            "-i", str(input_path),
            "-map", "0:v:0",
            "-map", "0:a:0?",
            "-c", "copy",
            "-movflags", "+faststart",
            "-fs", str(MAX_FILE_SIZE),
            "-f", "mp4",
            str(output_path),
        ]

        try:
            result = subprocess.run(
                copy_command,
                capture_output=True,
                text=True,
                timeout=FFMPEG_TIMEOUT,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            logger.warning(
                "FFmpeg remux timeout after %s seconds.",
                FFMPEG_TIMEOUT,
            )
            output_path.unlink(missing_ok=True)
            raise DownloadServiceError(
                "Video remuxing took too long. Please try again."
            ) from exc

        if result.returncode == 0 and valid_output():
            logger.info("MP4 created using fast stream-copy.")
            return

        logger.warning(
            "MP4 stream-copy failed; falling back to encoding: %s",
            result.stderr[-1500:],
        )
        output_path.unlink(missing_ok=True)
        # A failed remux can indicate a container/bitstream issue; force the
        # compatibility path rather than repeating the same copy operation.
        copy_video = False
        copy_audio = False

    def build_encode_command(
        copy_video_stream: bool,
        copy_audio_stream: bool,
    ) -> list[str]:
        command = [
            ffmpeg_path,
            "-nostdin",
            "-hide_banner",
            "-loglevel", "error",
            "-y",
            "-i", str(input_path),
            "-map", "0:v:0",
            "-map", "0:a:0?",
        ]

        if copy_video_stream:
            command.extend(["-c:v", "copy"])
        else:
            command.extend([
                "-threads:v", "1",
                "-c:v", "libx264",
                "-preset", "veryfast",
                "-crf", "23",
                "-pix_fmt", "yuv420p",
                "-profile:v", "main",
            ])

        if copy_audio_stream:
            command.extend(["-c:a", "copy"])
        else:
            command.extend([
                "-threads:a", "1",
                "-c:a", "aac",
                "-b:a", "128k",
            ])

        command.extend([
            "-movflags", "+faststart",
            "-max_muxing_queue_size", "1024",
            "-fs", str(MAX_FILE_SIZE),
            str(output_path),
        ])
        return command

    def run_encoding(
        copy_video_stream: bool,
        copy_audio_stream: bool,
    ):
        try:
            return subprocess.run(
                build_encode_command(
                    copy_video_stream,
                    copy_audio_stream,
                ),
                capture_output=True,
                text=True,
                timeout=FFMPEG_TIMEOUT,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            stderr = exc.stderr or ""
            if isinstance(stderr, bytes):
                stderr = stderr.decode("utf-8", errors="replace")

            logger.warning(
                "FFmpeg encoding timeout | timeout=%s seconds | "
                "copy_video=%s | copy_audio=%s | source_size=%s bytes | "
                "stderr=%s",
                FFMPEG_TIMEOUT,
                copy_video_stream,
                copy_audio_stream,
                input_path.stat().st_size if input_path.exists() else 0,
                stderr[-1500:],
            )

            output_path.unlink(missing_ok=True)
            raise DownloadServiceError(
                "Video conversion took too long. Please try again."
            ) from exc

    result = run_encoding(copy_video, copy_audio)

    # If a selective copy fails, retry once with fully compatible codecs.
    if result.returncode != 0 and (copy_video or copy_audio):
        logger.warning(
            "Selective MP4 stream processing failed; retrying with full encoding."
        )
        output_path.unlink(missing_ok=True)
        result = run_encoding(False, False)

    if result.returncode != 0:
        logger.warning(
            "FFmpeg conversion failed: %s",
            result.stderr[-1500:],
        )
        output_path.unlink(missing_ok=True)
        raise DownloadServiceError(
            "Video conversion failed. The source may not contain "
            "a supported video stream."
        )

    if not valid_output():
        raise DownloadServiceError(
            "FFmpeg did not produce a valid MP4 file."
        )

def _convert_to_mp3(input_path: Path, output_path: Path) -> None:
    """Convert an audio stream to MP3."""

    ffmpeg_path = shutil.which("ffmpeg")

    if not ffmpeg_path:
        raise DownloadServiceError(
            "FFmpeg is not installed or is not available in PATH."
        )

    command = [
        ffmpeg_path,
        "-nostdin",
        "-hide_banner",
        "-loglevel", "error",
        "-y",
        "-i", str(input_path),
        "-threads:a", "1",
        "-vn",
        "-c:a", "libmp3lame",
        "-b:a", "192k",
        "-ar", "44100",
        "-fs", str(MAX_FILE_SIZE),
        str(output_path),
    ]

    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=FFMPEG_TIMEOUT,
            check=False,
        )

        if result.returncode != 0:
            output_path.unlink(missing_ok=True)
            logger.warning(
                "FFmpeg MP3 conversion failed: %s",
                result.stderr[-1500:],
            )
            raise DownloadServiceError(
                "Audio conversion failed. The source may not contain audio."
            )

        if not output_path.is_file() or output_path.stat().st_size == 0:
            raise DownloadServiceError(
                "FFmpeg did not produce a valid MP3 file."
            )

    except subprocess.TimeoutExpired as exc:
        output_path.unlink(missing_ok=True)
        raise DownloadServiceError(
            "Audio conversion took too long. Please try again."
        ) from exc
def _check_download_size(progress, output_dir: Path) -> None:
    """Stop downloads when their combined on-disk size exceeds 100 MB."""

    if progress.get("status") != "downloading":
        return

    downloaded_bytes = progress.get("downloaded_bytes", 0)

    if downloaded_bytes and downloaded_bytes > MAX_FILE_SIZE:
        raise DownloadServiceError(
            "The download exceeds the 100 MB size limit."
        )

    total_bytes = (
        progress.get("total_bytes")
        or progress.get("total_bytes_estimate")
    )

    if total_bytes and total_bytes > MAX_FILE_SIZE:
        raise DownloadServiceError(
            "The estimated download exceeds the 100 MB size limit."
        )

    current_size = sum(
        item.stat().st_size
        for item in output_dir.rglob("*")
        if item.is_file()
    )

    if current_size > MAX_FILE_SIZE:
        raise DownloadServiceError(
            "The combined download size exceeds the 100 MB limit."
        )


class _DownloadProgressTracker:
    """Thread-safe tracker converting yt-dlp progress hooks into normalized events."""

    def __init__(
        self,
        callback: Callable[[dict], None] | None = None,
    ) -> None:
        self._callback = callback
        self._lock = threading.Lock()
        self.started_emitted = False
        self.last_percent: int | None = None
        self.last_indeterminate: bool | None = None
        self.last_emit_time = 0.0
        self.completed_bytes = 0
        self.seen_finished_keys: set[str] = set()

    def _emit(self, payload: dict) -> None:
        if self._callback is not None:
            self._callback(payload)

    def handle_hook(self, progress: dict) -> None:
        status = progress.get("status")
        if status not in {"downloading", "finished"}:
            return

        info_dict = progress.get("info_dict") or {}
        stream_key = (
            progress.get("filename")
            or progress.get("tmpfilename")
            or str(info_dict.get("format_id") or "default")
        )

        with self._lock:
            if status == "finished":
                if stream_key not in self.seen_finished_keys:
                    self.seen_finished_keys.add(stream_key)
                    stream_bytes = (
                        progress.get("total_bytes")
                        or progress.get("downloaded_bytes")
                        or 0
                    )
                    if stream_bytes > 0:
                        self.completed_bytes += int(stream_bytes)
                return

            if not self.started_emitted:
                self.started_emitted = True
                self._emit({"status": "started"})

            downloaded = max(0, int(progress.get("downloaded_bytes") or 0))
            requested_formats = info_dict.get("requested_formats")
            percent: int | None = None

            if isinstance(requested_formats, list) and len(requested_formats) > 1:
                fmt_sizes = [
                    fmt.get("filesize") or fmt.get("filesize_approx")
                    for fmt in requested_formats
                ]
                if all(
                    isinstance(size, (int, float)) and size > 0
                    for size in fmt_sizes
                ):
                    combined_total = sum(int(size) for size in fmt_sizes)
                    total_downloaded = self.completed_bytes + downloaded
                    percent = min(
                        95,
                        max(0, int((total_downloaded * 95) / combined_total)),
                    )
                else:
                    total = (
                        progress.get("total_bytes")
                        or progress.get("total_bytes_estimate")
                    )
                    if isinstance(total, (int, float)) and total > 0:
                        stream_count = len(requested_formats)
                        stream_index = min(
                            len(self.seen_finished_keys),
                            stream_count - 1,
                        )
                        stream_fraction = min(1.0, downloaded / float(total))
                        overall = (stream_index + stream_fraction) / stream_count
                        percent = min(95, max(0, int(overall * 95)))
            else:
                total = (
                    progress.get("total_bytes")
                    or progress.get("total_bytes_estimate")
                )
                if isinstance(total, (int, float)) and total > 0:
                    percent = min(95, max(0, int((downloaded * 95) / float(total))))

            indeterminate = percent is None
            if not indeterminate:
                if self.last_percent is not None:
                    percent = max(self.last_percent, percent)
            else:
                percent = None

            now = time.monotonic()
            should_emit = (
                self.last_indeterminate is None
                or indeterminate != self.last_indeterminate
                or (not indeterminate and percent != self.last_percent)
                or (indeterminate and (now - self.last_emit_time) >= 0.5)
            )
            if not should_emit:
                return

            self.last_percent = percent
            self.last_indeterminate = indeterminate
            self.last_emit_time = now
            self._emit({
                "status": "downloading",
                "percent": percent,
                "indeterminate": indeterminate,
            })

    def emit_converting(self) -> None:
        with self._lock:
            if not self.started_emitted:
                self.started_emitted = True
                self._emit({"status": "started"})
            indeterminate = (
                True
                if self.last_indeterminate is None
                else self.last_indeterminate
            )
            self._emit({
                "status": "converting",
                "percent": None if indeterminate else self.last_percent,
                "indeterminate": indeterminate,
            })


def _download_media(
    url: str,
    format_id: str,
    output_dir: Path,
    progress_callback: Callable[[dict], None] | None = None,
) -> Path:
    """Download selected media and convert it to MP4 or MP3."""

    is_audio = format_id == "audio_mp3"
    tracker = _DownloadProgressTracker(progress_callback)

    def _on_yt_dlp_progress(progress: dict) -> None:
        _check_download_size(progress, output_dir)
        tracker.handle_hook(progress)

    options = {
        "format": "bestaudio/best" if is_audio else "best",
        "outtmpl": str(output_dir / "clipfetch_source.%(ext)s"),
        "noplaylist": True,
        "hls_prefer_native": True,
        "concurrent_fragment_downloads": 4,
        "buffersize": 65536,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 15,
        **get_retry_policy(
            retries=2,
            fragment_retries=1,
            extractor_retries=1,
            file_access_retries=1,
        ),
        "max_filesize": MAX_FILE_SIZE,
        "progress_hooks": [_on_yt_dlp_progress],
        "overwrites": True,
    }
    if not is_audio:
        options["merge_output_format"] = "mp4"

    if detect_platform(url).get("platform") == "TikTok":
        options["impersonate"] = ImpersonateTarget.from_str(
            "chrome-136"
        )

    try:
        # Configure outbound proxy.
        try:
            options.update(get_egress_proxy_options())
        except NetworkSecurityError as exc:
            raise DownloadServiceError(
                "Outbound proxy configuration is invalid."
            ) from exc

        # Recheck the submitted hostname before the actual download.
        validate_public_host(url)

        with yt_dlp.YoutubeDL(options) as ydl:
            metadata_started = time.perf_counter()
            info = ydl.extract_info(
                url,
                download=False,
                process=False,
            )
            hops = 0
            while (
                info
                and info.get("_type") in {"url", "url_transparent"}
                and hops < 3
            ):
                info = ydl.process_ie_result(info, download=False)
                hops += 1

            logger.info(
                "ClipFetch timing | stage=metadata_extraction "
                "| duration_seconds=%.3f",
                time.perf_counter() - metadata_started,
            )

            if not info or info.get("_type") in {
                "playlist",
                "multi_video",
            }:
                raise DownloadServiceError(
                    "This media is unavailable or playlist URLs "
                    "are not supported."
                )

            if info.get("is_live"):
                raise DownloadServiceError(
                    "Live streams are not supported."
                )

            if is_audio:
                format_selector = "bestaudio/best"
            else:
                # Reuse the extracted result instead of asking yt-dlp to
                # extract the same URL again during the download.
                format_selector = _get_format_selector(
                    info,
                    format_id,
                )

            ydl.params["format"] = format_selector
            ydl.format_selector = ydl.build_format_selector(
                format_selector
            )

            download_started = time.perf_counter()
            ydl.process_ie_result(info, download=True)

        logger.info(
            "ClipFetch timing | stage=media_transfer "
            "| duration_seconds=%.3f",
            time.perf_counter() - download_started,
        )

        candidates = [
            item
            for item in output_dir.iterdir()
            if item.is_file()
            and item.name.startswith("clipfetch_source.")
            and item.suffix not in {".part", ".ytdl"}
        ]
        if len(candidates) != 1:
            raise DownloadServiceError(
                "The download did not produce one complete media file."
            )

        source_path = candidates[0]

        if source_path.stat().st_size > MAX_FILE_SIZE:
            raise DownloadServiceError(
                "The downloaded file exceeds the size limit."
            )

        conversion_started = time.perf_counter()
        tracker.emit_converting()

        if is_audio:
            final_path = output_dir / "clipfetch_audio.mp3"
            converted_path = output_dir / "clipfetch_converted.mp3"

            _convert_to_mp3(source_path, converted_path)

            if converted_path.stat().st_size > MAX_FILE_SIZE:
                raise DownloadServiceError(
                    "The converted audio exceeds the 100 MB size limit."
                )

            converted_path.replace(final_path)

        else:
            final_path = output_dir / "clipfetch_media.mp4"
            converted_path = output_dir / "clipfetch_converted.mp4"

            _convert_to_mp4(source_path, converted_path)

            if converted_path.stat().st_size > MAX_FILE_SIZE:
                raise DownloadServiceError(
                    "The converted video exceeds the 100 MB size limit."
                )

            converted_path.replace(final_path)

        source_size = source_path.stat().st_size
        output_size = final_path.stat().st_size

        # Keep only the final response file while it is streamed to the user.
        try:
            source_path.unlink(missing_ok=True)
        except OSError:
            logger.warning("Could not remove temporary media source file.")

        logger.info(
            "ClipFetch timing | stage=media_conversion "
            "| duration_seconds=%.3f | source_bytes=%d | output_bytes=%d",
            time.perf_counter() - conversion_started,
            source_size,
            output_size,
        )

        return final_path

    except DownloadServiceError:
        raise

    except NetworkSecurityError as exc:
        logger.warning(
            "Download blocked by network security (%s).",
            type(exc).__name__,
        )
        raise DownloadServiceError(
            "This URL resolves to a non-public or unsafe network address."
        ) from exc

    except Exception as exc:
        logger.warning(
            "Media download failed: %s",
            type(exc).__name__,
        )
        raise DownloadServiceError(
            "Download failed. The media may be unavailable, "
            "unsupported, or restricted."
        ) from exc
def _create_download_worker(
    url,
    format_id,
    output_dir,
    progress_callback: Callable[[dict], None] | None = None,
):
    """Create the background download worker safely."""

    if progress_callback is None:
        worker_coroutine = asyncio.to_thread(
            _download_media,
            url,
            format_id,
            output_dir,
        )
    else:
        worker_coroutine = asyncio.to_thread(
            _download_media,
            url,
            format_id,
            output_dir,
            progress_callback,
        )

    try:
        return asyncio.create_task(worker_coroutine)
    except BaseException:
        worker_coroutine.close()
        raise


def _create_temporary_directory():
    """Create an isolated temporary directory for a download."""

    DOWNLOAD_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    return TemporaryDirectory(
        prefix="clipfetch_",
        dir=DOWNLOAD_DIR,
    )


def _validate_download_request(url: str, format_id: str) -> str:
    """Validate and normalize URL and format selection for a download."""

    if isinstance(url, str):
        url = url.strip()

    _validate_url(url)

    if (
        not isinstance(format_id, str)
        or not re.fullmatch(r"[A-Za-z0-9_.-]{1,40}", format_id)
    ):
        raise DownloadServiceError("Invalid format selection.")

    return url


async def download_authorized_media(
    url: str,
    format_id: str,
):
    """Validate and download authorized media with resource limits."""

    url = _validate_download_request(url, format_id)

    try:
        await asyncio.wait_for(
            _DOWNLOAD_SEMAPHORE.acquire(),
            timeout=DOWNLOAD_QUEUE_TIMEOUT,
        )
    except asyncio.TimeoutError as exc:
        raise DownloadServiceError(
            "The server is busy. Please try again in a moment."
        ) from exc

    temporary_directory = None

    try:
        # Setup resources after acquiring the semaphore.
        temporary_directory = _create_temporary_directory()

        output_dir = Path(temporary_directory.name)

        worker = _create_download_worker(
            url,
            format_id,
            output_dir,
        )

    except BaseException:
        try:
            if temporary_directory is not None:
                temporary_directory.cleanup()
        finally:
            _DOWNLOAD_SEMAPHORE.release()

        raise

    def cleanup_after_worker(finished_task):
        """Cleanup only after the background worker finishes."""

        try:
            finished_task.result()
        except BaseException:
            pass
        finally:
            try:
                temporary_directory.cleanup()
            finally:
                _DOWNLOAD_SEMAPHORE.release()

    try:
        file_path = await asyncio.wait_for(
            asyncio.shield(worker),
            timeout=DOWNLOAD_TIMEOUT,
        )

        _DOWNLOAD_SEMAPHORE.release()

        return file_path, temporary_directory

    except asyncio.TimeoutError as exc:
        worker.add_done_callback(cleanup_after_worker)

        raise DownloadServiceError(
            "Download timed out. Please try again later."
        ) from exc

    except asyncio.CancelledError:
        worker.add_done_callback(cleanup_after_worker)
        raise

    except Exception:
        try:
            temporary_directory.cleanup()
        finally:
            _DOWNLOAD_SEMAPHORE.release()

        raise


JOB_FILE_TTL_SECONDS = 120.0
JOB_ERROR_TTL_SECONDS = 30.0
MAX_TRACKED_JOBS = 20
_JOB_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{16,64}$")


@dataclass
class DownloadJob:
    """Track a background media download and its progress stream."""

    download_id: str
    is_audio: bool
    loop: asyncio.AbstractEventLoop
    temporary_directory: TemporaryDirectory
    notify_event: asyncio.Event = field(default_factory=asyncio.Event)
    events: list[dict] = field(default_factory=list)
    file_path: Path | None = None
    terminal: bool = False
    claimed: bool = False
    created_at: float = field(default_factory=time.monotonic)
    expires_at: float | None = None
    expiry_task: asyncio.Task | None = None


_DOWNLOAD_JOBS: dict[str, DownloadJob] = {}


def _push_job_event(job: DownloadJob, event: dict) -> None:
    """Append an event on the event loop thread and wake progress listeners."""

    if job.terminal:
        return
    job.events.append(event)
    if event.get("status") in {"ready", "error"}:
        job.terminal = True
    current_waiter = job.notify_event
    job.notify_event = asyncio.Event()
    current_waiter.set()


def _remove_job(download_id: str, *, cleanup_dir: bool) -> None:
    job = _DOWNLOAD_JOBS.pop(download_id, None)
    if job is None:
        return
    if job.expiry_task is not None and not job.expiry_task.done():
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        if job.expiry_task is not current:
            job.expiry_task.cancel()
    if cleanup_dir and not job.claimed:
        try:
            job.temporary_directory.cleanup()
        except OSError:
            logger.warning("Failed to clean up expired download directory.")


def _schedule_job_expiry(
    job: DownloadJob,
    *,
    delay: float,
    cleanup_dir: bool,
) -> None:
    job.expires_at = time.monotonic() + delay

    async def _expire() -> None:
        try:
            await asyncio.sleep(delay)
            _remove_job(job.download_id, cleanup_dir=cleanup_dir)
        except asyncio.CancelledError:
            pass

    job.expiry_task = asyncio.create_task(_expire())


def _prune_expired_jobs() -> None:
    now = time.monotonic()
    expired_ids = [
        job_id
        for job_id, job in _DOWNLOAD_JOBS.items()
        if job.expires_at is not None and now >= job.expires_at
    ]
    for job_id in expired_ids:
        _remove_job(job_id, cleanup_dir=True)


def get_download_job(download_id: str) -> DownloadJob | None:
    """Return an active or recently finished download job if valid."""

    _prune_expired_jobs()
    if not isinstance(download_id, str) or not _JOB_ID_PATTERN.fullmatch(download_id):
        return None
    return _DOWNLOAD_JOBS.get(download_id)


async def _monitor_download_job(job: DownloadJob, worker: asyncio.Task) -> None:
    """Wait for a job worker, release concurrency slot, and publish terminal state."""

    def cleanup_after_late_worker(finished_task: asyncio.Task) -> None:
        try:
            finished_task.result()
        except BaseException:
            pass
        finally:
            try:
                job.temporary_directory.cleanup()
            finally:
                _DOWNLOAD_SEMAPHORE.release()

    try:
        file_path = await asyncio.wait_for(
            asyncio.shield(worker),
            timeout=DOWNLOAD_TIMEOUT,
        )
    except asyncio.TimeoutError:
        worker.add_done_callback(cleanup_after_late_worker)
        _push_job_event(
            job,
            {
                "status": "error",
                "detail": "Download timed out. Please try again later.",
            },
        )
        _schedule_job_expiry(job, delay=JOB_ERROR_TTL_SECONDS, cleanup_dir=False)
        return
    except asyncio.CancelledError:
        worker.add_done_callback(cleanup_after_late_worker)
        _push_job_event(
            job,
            {
                "status": "error",
                "detail": "Download was cancelled.",
            },
        )
        _schedule_job_expiry(job, delay=5.0, cleanup_dir=False)
        raise
    except DownloadServiceError as exc:
        _DOWNLOAD_SEMAPHORE.release()
        job.temporary_directory.cleanup()
        _push_job_event(
            job,
            {
                "status": "error",
                "detail": str(exc),
            },
        )
        _schedule_job_expiry(job, delay=JOB_ERROR_TTL_SECONDS, cleanup_dir=False)
        return
    except Exception:
        _DOWNLOAD_SEMAPHORE.release()
        job.temporary_directory.cleanup()
        _push_job_event(
            job,
            {
                "status": "error",
                "detail": (
                    "Download failed. The media may be unavailable, "
                    "unsupported, or restricted."
                ),
            },
        )
        _schedule_job_expiry(job, delay=JOB_ERROR_TTL_SECONDS, cleanup_dir=False)
        return

    _DOWNLOAD_SEMAPHORE.release()
    job.file_path = file_path

    last_percent = next(
        (
            ev.get("percent")
            for ev in reversed(job.events)
            if ev.get("status") in {"downloading", "converting"}
        ),
        None,
    )
    last_indeterminate = next(
        (
            ev.get("indeterminate")
            for ev in reversed(job.events)
            if ev.get("status") in {"downloading", "converting"}
        ),
        False,
    )
    if not any(ev.get("status") == "started" for ev in job.events):
        _push_job_event(job, {"status": "started"})
    ready_percent = None if last_indeterminate else max(last_percent or 0, 96)
    file_size = file_path.stat().st_size if file_path.is_file() else 0

    expected_filename = (
        "clipfetch_audio.mp3" if job.is_audio else "clipfetch_media.mp4"
    )
    _push_job_event(
        job,
        {
            "status": "ready",
            "percent": ready_percent,
            "indeterminate": bool(last_indeterminate),
            "file_size": file_size,
            "filename": expected_filename,
        },
    )
    _schedule_job_expiry(job, delay=JOB_FILE_TTL_SECONDS, cleanup_dir=True)


async def start_download_job(url: str, format_id: str) -> str:
    """Validate request, acquire concurrency slot, and start tracked download job."""

    url = _validate_download_request(url, format_id)
    _prune_expired_jobs()

    if len(_DOWNLOAD_JOBS) >= MAX_TRACKED_JOBS:
        raise DownloadServiceError(
            "The server is busy. Please try again in a moment."
        )

    try:
        await asyncio.wait_for(
            _DOWNLOAD_SEMAPHORE.acquire(),
            timeout=DOWNLOAD_QUEUE_TIMEOUT,
        )
    except asyncio.TimeoutError as exc:
        raise DownloadServiceError(
            "The server is busy. Please try again in a moment."
        ) from exc

    temporary_directory = None
    download_id = secrets.token_urlsafe(18)

    try:
        temporary_directory = _create_temporary_directory()
        output_dir = Path(temporary_directory.name)
        loop = asyncio.get_running_loop()
        job = DownloadJob(
            download_id=download_id,
            is_audio=(format_id == "audio_mp3"),
            loop=loop,
            temporary_directory=temporary_directory,
        )
        _DOWNLOAD_JOBS[download_id] = job

        def on_progress(event: dict) -> None:
            try:
                loop.call_soon_threadsafe(_push_job_event, job, event)
            except RuntimeError:
                pass

        worker = _create_download_worker(
            url,
            format_id,
            output_dir,
            on_progress,
        )
        asyncio.create_task(_monitor_download_job(job, worker))
        return download_id
    except BaseException:
        _DOWNLOAD_JOBS.pop(download_id, None)
        try:
            if temporary_directory is not None:
                temporary_directory.cleanup()
        finally:
            _DOWNLOAD_SEMAPHORE.release()
        raise


async def iter_download_progress(
    download_id: str,
    heartbeat_interval: float = 15.0,
) -> AsyncIterator[dict | None]:
    """Yield progress events for a download job until a terminal event occurs."""

    job = get_download_job(download_id)
    if job is None:
        raise DownloadServiceError("Download session not found or expired.")

    index = 0
    while True:
        while index < len(job.events):
            event = job.events[index]
            index += 1
            yield event
            if event.get("status") in {"ready", "error"}:
                return

        if job.terminal:
            return

        waiter = job.notify_event
        try:
            await asyncio.wait_for(waiter.wait(), timeout=heartbeat_interval)
        except asyncio.TimeoutError:
            yield None


def claim_download_file(
    download_id: str,
) -> tuple[Path, TemporaryDirectory, bool]:
    """Claim the finished file and temporary directory for streaming once."""

    job = get_download_job(download_id)
    if (
        job is None
        or job.claimed
        or job.file_path is None
        or not job.file_path.is_file()
    ):
        raise DownloadServiceError(
            "Download file is not available, has expired, or has already been used."
        )

    temp_dir_name = getattr(job.temporary_directory, "name", None)
    if temp_dir_name is not None:
        temp_root = Path(temp_dir_name).resolve()
        if not job.file_path.resolve().is_relative_to(temp_root):
            raise DownloadServiceError(
                "Download file is not available, has expired, or has already been used."
            )

    job.claimed = True
    _remove_job(download_id, cleanup_dir=False)
    return job.file_path, job.temporary_directory, job.is_audio
