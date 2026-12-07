
import asyncio
import logging
import socket
from urllib.parse import urlsplit

import yt_dlp
from yt_dlp.networking.exceptions import (
    CertificateVerifyError,
    HTTPError,
    ProxyError,
    RequestError,
    SSLError as YtDlpSSLError,
    TransportError,
)
from yt_dlp.networking.impersonate import ImpersonateTarget
from yt_dlp.utils import (
    GeoRestrictedError,
    UnavailableVideoError,
    UnsupportedError,
)

from app.services.platform_detector import detect_platform
from app.services.egress_proxy import get_egress_proxy_options
from app.services.network_security import (
    NetworkSecurityError,
    validate_public_host,
)
from app.services.retry_policy import get_retry_policy
logger = logging.getLogger(__name__)

# Metadata resource limits.
MAX_URL_LENGTH = 2048
METADATA_TIMEOUT = 60
SOCKET_TIMEOUT = 15
MAX_FORMATS = 20

MAX_CONCURRENT_METADATA = 3
METADATA_QUEUE_TIMEOUT = 5

_METADATA_SEMAPHORE = asyncio.Semaphore(
    MAX_CONCURRENT_METADATA
)


class MediaServiceError(Exception):
    """Raised when metadata cannot be retrieved safely."""


class _YtDlpMetadataLogger:
    """Capture yt-dlp diagnostic messages without writing directly to stderr."""

    def __init__(self) -> None:
        self.errors: list[str] = []

    def debug(self, msg: str) -> None:
        if msg and not msg.startswith("[debug] "):
            logger.debug("yt-dlp metadata: %s", msg)

    def warning(self, msg: str) -> None:
        if msg:
            logger.debug("yt-dlp metadata warning: %s", msg)

    def error(self, msg: str) -> None:
        if msg:
            self.errors.append(msg)


def _iter_exception_chain(exc: BaseException) -> list[BaseException]:
    """Collect an exception and its wrapped yt-dlp/standard causes without cycles."""
    chain: list[BaseException] = []
    seen: set[int] = set()
    queue: list[BaseException] = [exc]

    while queue:
        current = queue.pop(0)
        if id(current) in seen:
            continue
        seen.add(id(current))
        chain.append(current)

        exc_info = getattr(current, "exc_info", None)
        if isinstance(exc_info, tuple) and len(exc_info) >= 2:
            wrapped = exc_info[1]
            if isinstance(wrapped, BaseException):
                queue.append(wrapped)

        for attr in ("cause", "__cause__", "__context__"):
            nested = getattr(current, attr, None)
            if isinstance(nested, BaseException):
                queue.append(nested)

    return chain


def _classify_metadata_error(
    exc: BaseException,
    captured_errors: list[str] | None = None,
) -> tuple[str, str, str]:
    """Map an extraction exception to a safe user message and sanitized log detail."""
    chain = _iter_exception_chain(exc)
    text_parts = [str(item) for item in chain if str(item)]
    if captured_errors:
        text_parts.extend(captured_errors)

    combined_raw = " | ".join(dict.fromkeys(text_parts))
    sanitized_log = " ".join(combined_raw.split())[:800] or type(exc).__name__
    lowered = combined_raw.lower()

    if any(isinstance(item, ProxyError) for item in chain) or any(
        marker in lowered
        for marker in (
            "over proxy",
            "connect tunnel failed",
            "unable to connect to proxy",
            "proxy unavailable",
            "proxy error",
            "proxy connection",
        )
    ):
        return (
            "proxy_failure",
            "The required outbound proxy is unavailable or failed to connect to "
            "the platform. Please try again later.",
            sanitized_log,
        )

    if any(isinstance(item, (TimeoutError, socket.timeout)) for item in chain) or any(
        marker in lowered
        for marker in ("timed out", "timeout", "curl: (28)")
    ):
        return (
            "timeout",
            "The metadata request timed out while contacting the platform. "
            "Please try again later.",
            sanitized_log,
        )

    if any(isinstance(item, UnsupportedError) for item in chain) or (
        "unsupported url" in lowered
    ):
        return (
            "unsupported_url",
            "This URL is not a supported TikTok, Instagram, or Facebook media post.",
            sanitized_log,
        )

    http_statuses = {
        getattr(item, "status", None)
        for item in chain
        if isinstance(item, HTTPError)
    }

    if (
        any(isinstance(item, GeoRestrictedError) for item in chain)
        or bool(http_statuses & {401, 403, 429})
        or any(
            marker in lowered
            for marker in (
                "ip address is blocked",
                "blocked from accessing",
                "login",
                "logged-in",
                "log in",
                "cookies",
                "authentication",
                "sign in",
                "rate-limit",
                "rate limit",
                "too many requests",
                "not granting access",
                "empty media response",
                "private",
                "age-restricted",
                "age restricted",
                "geo-restricted",
                "not available in your country",
                "http error 401",
                "http error 403",
                "http error 429",
            )
        )
    ):
        return (
            "platform_restricted",
            "Access to this media was restricted by the platform "
            "(login required, private post, rate limit, or region block).",
            sanitized_log,
        )

    if (
        any(isinstance(item, UnavailableVideoError) for item in chain)
        or bool(http_statuses & {404, 410})
        or any(
            marker in lowered
            for marker in (
                "unavailable",
                "not found",
                "does not exist",
                "no longer available",
                "has been removed",
                "deleted",
                "http error 404",
                "http error 410",
                "cannot parse data",
                "unable to extract",
            )
        )
    ):
        return (
            "media_unavailable",
            "This media is unavailable, deleted, or could not be extracted "
            "from the platform.",
            sanitized_log,
        )

    if any(
        isinstance(item, (YtDlpSSLError, CertificateVerifyError))
        for item in chain
    ) or any(
        marker in lowered
        for marker in ("certificate verify", "ssl:", "tls ")
    ):
        return (
            "tls_error",
            "A secure TLS connection to the platform could not be established.",
            sanitized_log,
        )

    if any(
        isinstance(item, (TransportError, RequestError, OSError))
        for item in chain
    ):
        return (
            "network_error",
            "A network error occurred while contacting the platform. "
            "Please try again later.",
            sanitized_log,
        )

    return (
        "extraction_failed",
        "Metadata could not be retrieved. Please verify the URL is a public "
        "TikTok, Instagram, or Facebook post and try again.",
        sanitized_log,
    )


def _extract_metadata(url: str) -> dict:
    """
    Extract metadata without downloading the media.
    """

    yt_dlp_logger = _YtDlpMetadataLogger()
    options = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "hls_prefer_native": True,
        "socket_timeout": SOCKET_TIMEOUT,
        "logger": yt_dlp_logger,
        **get_retry_policy(
            retries=1,
            fragment_retries=0,
            extractor_retries=1,
            file_access_retries=0,
        ),
        "ignoreerrors": False,
    }

    try:
        # Require proxy configuration before any extractor request.
        try:
            options.update(get_egress_proxy_options())
        except NetworkSecurityError as exc:
            raise MediaServiceError(
                "The required outbound proxy is unavailable or misconfigured."
            ) from exc

        # TikTok requires browser impersonation.
        if detect_platform(url).get("platform") == "TikTok":
            options["impersonate"] = ImpersonateTarget.from_str(
                "chrome-136"
            )

        # Validate submitted hostname before metadata extraction.
        validate_public_host(url)

        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=False)

        if not info:
            raise MediaServiceError(
                "No media information was returned."
            )

        if info.get("_type") in {"playlist", "multi_video"}:
            raise MediaServiceError(
                "Playlist URLs are not supported."
            )

        if info.get("is_live"):
            raise MediaServiceError(
                "Live streams are not supported."
            )

        raw_formats = info.get("formats") or []
        if len(raw_formats) > MAX_FORMATS:
            video_formats = [
                item for item in raw_formats
                if item.get("vcodec") not in (None, "none")
            ]
            selected_formats = (
                video_formats[-MAX_FORMATS:]
                if video_formats
                else raw_formats[-MAX_FORMATS:]
            )
        else:
            selected_formats = raw_formats

        formats = []

        for item in selected_formats:
            resolution = item.get("resolution")
            if not resolution and item.get("width") and item.get("height"):
                resolution = f"{item['width']}x{item['height']}"

            formats.append({
                "format_id": item.get("format_id"),
                "extension": item.get("ext"),
                "resolution": resolution,
                "tbr": item.get("tbr"),
                "filesize": (
                    item.get("filesize")
                    or item.get("filesize_approx")
                ),
                "has_video": item.get("vcodec") not in (
                    None,
                    "none",
                ),
                "has_audio": item.get("acodec") not in (
                    None,
                    "none",
                ),
            })

        return {
            "title": info.get("title"),
            "thumbnail": info.get("thumbnail"),
            "duration": info.get("duration"),
            "uploader": info.get("uploader"),
            "formats": formats,
        }

    except MediaServiceError:
        raise

    except NetworkSecurityError as exc:
        parsed_host = urlsplit(url).hostname or "<unknown>"
        logger.warning(
            "Metadata request blocked by network security | host=%s | exc=%s | detail=%s",
            parsed_host,
            type(exc).__name__,
            str(exc),
        )
        if "resolve" in str(exc).lower():
            raise MediaServiceError(
                "Could not resolve the platform hostname. Please check the URL "
                "or try again later."
            ) from exc
        raise MediaServiceError(
            "This URL resolves to a non-public or unsafe network address."
        ) from exc

    except Exception as exc:
        parsed_host = urlsplit(url).hostname or "<unknown>"
        category, user_message, detail_for_log = _classify_metadata_error(
            exc,
            yt_dlp_logger.errors,
        )
        logger.warning(
            "Metadata extraction failed | category=%s | host=%s | exc=%s | detail=%s",
            category,
            parsed_host,
            type(exc).__name__,
            detail_for_log,
        )

        raise MediaServiceError(user_message) from exc

def _create_metadata_worker(url):
    """Create the background metadata worker safely."""

    worker_coroutine = asyncio.to_thread(
        _extract_metadata,
        url,
    )

    try:
        return asyncio.create_task(worker_coroutine)
    except BaseException:
        worker_coroutine.close()
        raise

async def get_media_metadata(url: str) -> dict:
    """
    Validate URL and retrieve metadata with resource limits.
    """

    if not isinstance(url, str) or not url.strip():
        raise MediaServiceError("Please provide a URL.")

    url = url.strip()

    if len(url) > MAX_URL_LENGTH:
        raise MediaServiceError("URL is too long.")

    detection = detect_platform(url)

    if not detection["valid"]:
        raise MediaServiceError(detection["message"])

    parsed = urlsplit(url)

    if parsed.scheme != "https" or not parsed.hostname:
        raise MediaServiceError("Only valid HTTPS URLs are supported.")

    if parsed.username is not None or parsed.password is not None:
        raise MediaServiceError(
            "URLs containing credentials are not allowed."
        )

    try:
        port = parsed.port
    except ValueError as exc:
        raise MediaServiceError("Invalid URL port.") from exc

    if port not in (None, 443):
        raise MediaServiceError("Custom URL ports are not supported.")

    try:
        await asyncio.wait_for(
            _METADATA_SEMAPHORE.acquire(),
            timeout=METADATA_QUEUE_TIMEOUT,
        )
    except asyncio.TimeoutError as exc:
        raise MediaServiceError(
            "The metadata service is busy. Please try again shortly."
        ) from exc

    try:
        worker = _create_metadata_worker(url)
    except BaseException:
        _METADATA_SEMAPHORE.release()
        raise

    def release_after_worker(finished_task):
        try:
            finished_task.result()
        except BaseException:
            pass
        finally:
            _METADATA_SEMAPHORE.release()

    try:
        metadata = await asyncio.wait_for(
            asyncio.shield(worker),
            timeout=METADATA_TIMEOUT,
        )
        _METADATA_SEMAPHORE.release()

    except asyncio.TimeoutError as exc:
        worker.add_done_callback(release_after_worker)
        raise MediaServiceError(
            "The metadata request timed out. Please try again later."
        ) from exc

    except asyncio.CancelledError:
        worker.add_done_callback(release_after_worker)
        raise

    except Exception:
        _METADATA_SEMAPHORE.release()
        raise

    return {
        "platform": detection["platform"],
        **metadata,
    }
