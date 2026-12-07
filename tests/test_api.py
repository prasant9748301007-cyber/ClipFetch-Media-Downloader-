
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.api import routes


client = TestClient(app)


def test_health_endpoint():
    response = client.get("/api/health")

    assert response.status_code == 200
    assert response.json()["status"] == "healthy"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["cache-control"] == "no-store"


def test_root_endpoint_and_cors_preflight():
    root_response = client.get("/")
    assert root_response.status_code == 200
    assert root_response.json()["health"] == "/api/health"

    preflight = client.options(
        "/api/metadata",
        headers={
            "Origin": "http://127.0.0.1:5500",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "Content-Type",
        },
    )
    assert preflight.status_code == 200
    assert (
        preflight.headers["access-control-allow-origin"]
        == "http://127.0.0.1:5500"
    )


def test_validate_tiktok_url():
    response = client.post(
        "/api/validate-url",
        json={
            "url": "https://www.tiktok.com/@user/video/123456"
        },
    )

    assert response.status_code == 200

    data = response.json()

    assert data["valid"] is True
    assert data["platform"] == "TikTok"


def test_validate_unsupported_url():
    response = client.post(
        "/api/validate-url",
        json={"url": "https://example.com/video"},
    )

    assert response.status_code == 200
    assert response.json()["valid"] is False


def test_validate_empty_url():
    response = client.post(
        "/api/validate-url",
        json={"url": ""},
    )

    assert response.status_code == 422


def test_metadata_success(monkeypatch):
    async def fake_metadata(url):
        return {
            "platform": "TikTok",
            "title": "Test Video",
            "thumbnail": None,
            "duration": 30,
            "uploader": "Test User",
            "formats": [],
        }

    monkeypatch.setattr(
        routes,
        "get_media_metadata",
        fake_metadata,
    )

    response = client.post(
        "/api/metadata",
        json={
            "url": "https://www.tiktok.com/@user/video/123456"
        },
    )

    assert response.status_code == 200

    data = response.json()

    assert data["success"] is True
    assert data["media"]["title"] == "Test Video"


def test_metadata_service_error(monkeypatch):
    async def fake_metadata(url):
        raise routes.MediaServiceError("Test metadata error")

    monkeypatch.setattr(
        routes,
        "get_media_metadata",
        fake_metadata,
    )

    response = client.post(
        "/api/metadata",
        json={
            "url": "https://www.tiktok.com/@user/video/123456"
        },
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Test metadata error"
def test_download_mp3_success(monkeypatch, tmp_path):
    class FakeTemporaryDirectory:
        def cleanup(self):
            pass

    audio_file = tmp_path / "clipfetch_audio.mp3"
    audio_file.write_bytes(b"fake mp3 audio")

    async def fake_download(url, format_id):
        return audio_file, FakeTemporaryDirectory()

    monkeypatch.setattr(
        routes,
        "download_authorized_media",
        fake_download,
    )

    response = client.post(
        "/api/download",
        json={
            "url": "https://www.tiktok.com/@user/video/123456",
            "format_id": "audio_mp3",
        },
    )

    assert response.status_code == 200
    assert response.headers["content-type"] == "audio/mpeg"
    assert "clipfetch_audio.mp3" in response.headers["content-disposition"]
    assert response.content == b"fake mp3 audio"


def test_download_mp4_success(monkeypatch, tmp_path):
    class FakeTemporaryDirectory:
        def cleanup(self):
            pass

    video_file = tmp_path / "clipfetch_media.mp4"
    video_file.write_bytes(b"fake mp4 video")

    async def fake_download(url, format_id):
        return video_file, FakeTemporaryDirectory()

    monkeypatch.setattr(
        routes,
        "download_authorized_media",
        fake_download,
    )

    response = client.post(
        "/api/download",
        json={
            "url": "https://www.tiktok.com/@user/video/123456",
            "format_id": "best",
        },
    )

    assert response.status_code == 200
    assert response.headers["content-type"] == "video/mp4"
    assert "clipfetch_media.mp4" in response.headers["content-disposition"]
    assert response.content == b"fake mp4 video"


def test_download_service_error(monkeypatch):
    async def fake_download(url, format_id):
        raise routes.DownloadServiceError("Test download error")

    monkeypatch.setattr(
        routes,
        "download_authorized_media",
        fake_download,
    )

    response = client.post(
        "/api/download",
        json={
            "url": "https://www.tiktok.com/@user/video/123456",
            "format_id": "audio_mp3",
        },
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Test download error"


def _parse_sse_events(raw_text: str) -> list[dict]:
    import json

    events = []
    for block in raw_text.strip().split("\n\n"):
        for line in block.splitlines():
            if line.startswith("data:"):
                events.append(json.loads(line[5:].strip()))
    return events


@pytest.mark.parametrize("format_id,expected_type,expected_name", [
    ("best", "video/mp4", "clipfetch_media.mp4"),
    ("audio_mp3", "audio/mpeg", "clipfetch_audio.mp3"),
])
def test_tracked_download_sse_progress_and_single_use_file(
    monkeypatch, format_id, expected_type, expected_name
):
    from pathlib import Path
    from app.services import download_service as dl

    monkeypatch.setattr(dl, "_validate_url", lambda url: None)
    dl._DOWNLOAD_JOBS.clear()

    def fake_download_with_progress(url, fmt, output_dir, progress_callback=None):
        assert progress_callback is not None
        progress_callback({"status": "started"})
        progress_callback({"status": "downloading", "percent": 25, "indeterminate": False})
        progress_callback({"status": "downloading", "percent": 75, "indeterminate": False})
        progress_callback({"status": "converting", "percent": 95, "indeterminate": False})
        target = Path(output_dir) / expected_name
        target.write_bytes(b"streamed media bytes")
        return target

    monkeypatch.setattr(dl, "_download_media", fake_download_with_progress)

    with TestClient(app) as local_client:
        start_res = local_client.post(
            "/api/download/start",
            json={
                "url": "https://www.tiktok.com/@user/video/123456",
                "format_id": format_id,
            },
        )
        assert start_res.status_code == 200
        download_id = start_res.json()["download_id"]

        progress_res = local_client.get(f"/api/download/{download_id}/progress")
        assert progress_res.status_code == 200
        assert progress_res.headers["content-type"].startswith("text/event-stream")
        events = _parse_sse_events(progress_res.text)
        statuses = [ev["status"] for ev in events]
        assert statuses == ["started", "downloading", "downloading", "converting", "ready"]
        assert events[1]["percent"] == 25
        assert events[2]["percent"] == 75
        assert events[-1]["file_size"] == len(b"streamed media bytes")
        assert events[-1]["filename"] == expected_name

        file_res = local_client.get(f"/api/download/{download_id}/file")
        assert file_res.status_code == 200
        assert file_res.headers["content-type"] == expected_type
        assert file_res.headers["content-disposition"].startswith("attachment;")
        assert expected_name in file_res.headers["content-disposition"]
        assert file_res.headers["content-length"] == str(len(b"streamed media bytes"))
        assert file_res.headers["accept-ranges"] == "none"
        assert file_res.headers["cache-control"] == "no-store"
        assert file_res.content == b"streamed media bytes"

        # Single-use token: second fetch returns 404 with clear error and no path leaks.
        second_res = local_client.get(f"/api/download/{download_id}/file")
        assert second_res.status_code == 404
        second_detail = second_res.json()["detail"].lower()
        assert "expired" in second_detail or "used" in second_detail
        assert "/" not in second_detail and "\\" not in second_detail


def test_tracked_download_unknown_length_emits_indeterminate(monkeypatch):
    from pathlib import Path
    from app.services import download_service as dl

    monkeypatch.setattr(dl, "_validate_url", lambda url: None)
    dl._DOWNLOAD_JOBS.clear()

    def fake_unknown_size(url, fmt, output_dir, progress_callback=None):
        progress_callback({"status": "started"})
        progress_callback({"status": "downloading", "percent": None, "indeterminate": True})
        target = Path(output_dir) / "clipfetch_media.mp4"
        target.write_bytes(b"unknown length bytes")
        return target

    monkeypatch.setattr(dl, "_download_media", fake_unknown_size)

    with TestClient(app) as local_client:
        start_res = local_client.post(
            "/api/download/start",
            json={"url": "https://www.tiktok.com/@user/video/123456", "format_id": "best"},
        )
        download_id = start_res.json()["download_id"]
        events = _parse_sse_events(local_client.get(f"/api/download/{download_id}/progress").text)
        assert events[1] == {"status": "downloading", "percent": None, "indeterminate": True}
        assert events[-1]["status"] == "ready"
        assert events[-1]["indeterminate"] is True
        assert events[-1]["percent"] is None

        file_res = local_client.get(f"/api/download/{download_id}/file")
        assert file_res.status_code == 200


def test_tracked_download_failure_emits_error_without_started(monkeypatch):
    from app.services import download_service as dl

    monkeypatch.setattr(dl, "_validate_url", lambda url: None)
    dl._DOWNLOAD_JOBS.clear()

    def fake_failing_download(url, fmt, output_dir, progress_callback=None):
        raise dl.DownloadServiceError("Media is restricted.")

    monkeypatch.setattr(dl, "_download_media", fake_failing_download)

    with TestClient(app) as local_client:
        start_res = local_client.post(
            "/api/download/start",
            json={"url": "https://www.tiktok.com/@user/video/123456", "format_id": "best"},
        )
        assert start_res.status_code == 200
        download_id = start_res.json()["download_id"]

        events = _parse_sse_events(local_client.get(f"/api/download/{download_id}/progress").text)
        assert events == [{"status": "error", "detail": "Media is restricted."}]
        assert local_client.get(f"/api/download/{download_id}/file").status_code == 404


def test_tracked_download_unknown_id_returns_404():
    assert client.get("/api/download/invalid-id/progress").status_code == 404
    assert client.get("/api/download/missing_session_id_123456/progress").status_code == 404
    missing_file_res = client.get("/api/download/missing_session_id_123456/file")
    assert missing_file_res.status_code == 404
    assert "expired" in missing_file_res.json()["detail"].lower()
    assert client.get("/api/download/..%2F..%2Fetc%2Fpasswd/file").status_code == 404


def test_tracked_download_expired_id_returns_404_and_cleans_up(monkeypatch):
    import time
    from pathlib import Path
    from app.services import download_service as dl

    monkeypatch.setattr(dl, "_validate_url", lambda url: None)
    monkeypatch.setattr(dl, "JOB_FILE_TTL_SECONDS", 0.05)
    dl._DOWNLOAD_JOBS.clear()

    created_dirs = []

    def fake_download(url, fmt, output_dir, progress_callback=None):
        created_dirs.append(Path(output_dir))
        target = Path(output_dir) / "clipfetch_media.mp4"
        target.write_bytes(b"expiring media")
        return target

    monkeypatch.setattr(dl, "_download_media", fake_download)

    with TestClient(app) as local_client:
        start_res = local_client.post(
            "/api/download/start",
            json={"url": "https://www.tiktok.com/@user/video/123456", "format_id": "best"},
        )
        assert start_res.status_code == 200
        download_id = start_res.json()["download_id"]

        events = _parse_sse_events(local_client.get(f"/api/download/{download_id}/progress").text)
        assert events[-1]["status"] == "ready"

        time.sleep(0.08)

        expired_res = local_client.get(f"/api/download/{download_id}/file")
        assert expired_res.status_code == 404
        assert "expired" in expired_res.json()["detail"].lower()
        assert len(created_dirs) == 1
        assert not created_dirs[0].exists()
