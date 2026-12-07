
from pathlib import Path

import pytest

from app.services import download_service as service


class FakeYoutubeDL:
    """Simulate yt-dlp without downloading real media."""

    instances = []

    def __init__(self, options):
        self.options = options
        self.params = dict(options)
        self.extract_count = 0
        self.process_count = 0
        self.__class__.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def extract_info(self, url, download=False, process=True):
        self.extract_count += 1
        return {
            "_type": "video",
            "formats": [
                {
                    "format_id": "720p",
                    "vcodec": "h264",
                    "acodec": "none",
                }
            ],
        }

    def build_format_selector(self, format_selector):
        self.built_format_selector = format_selector
        return format_selector

    def process_ie_result(self, info, download=True):
        self.process_count += 1
        assert download is True
        assert self.params["format"] in {
            "bestaudio/best",
            (
                "bestvideo[vcodec~='^(avc1|h264)']"
                "+bestaudio[acodec~='^(mp4a|aac)']/"
                "best[vcodec~='^(avc1|h264)'][acodec~='^(mp4a|aac)']/"
                "bestvideo+bestaudio/best"
            ),
        }
        assert self.format_selector == self.params["format"]
        self._write_source_file()

    def download(self, urls):
        self._write_source_file()

    def _write_source_file(self):
        output_template = self.options["outtmpl"]
        source_path = Path(
            output_template.replace("%(ext)s", "webm")
        )
        source_path.write_bytes(b"fake source media")


def test_audio_download_creates_mp3(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "get_egress_proxy_options", lambda: {})
    monkeypatch.setattr(
        service,
        "validate_public_host",
        lambda url: None,
    )
    monkeypatch.setattr(
        service.yt_dlp,
        "YoutubeDL",
        FakeYoutubeDL,
    )

    def fake_mp3_conversion(input_path, output_path):
        output_path.write_bytes(b"fake mp3 audio")

    monkeypatch.setattr(
        service,
        "_convert_to_mp3",
        fake_mp3_conversion,
    )

    result = service._download_media(
        "https://www.tiktok.com/@user/video/123456",
        "audio_mp3",
        tmp_path,
    )

    assert result.name == "clipfetch_audio.mp3"
    assert result.is_file()
    assert result.read_bytes() == b"fake mp3 audio"

    fake_ydl = FakeYoutubeDL.instances[-1]
    assert fake_ydl.extract_count == 1
    assert fake_ydl.process_count == 1
    assert fake_ydl.format_selector == "bestaudio/best"


def test_video_download_creates_mp4(monkeypatch, tmp_path):
    monkeypatch.setattr(
        service.yt_dlp,
        "YoutubeDL",
        FakeYoutubeDL,
    )

    monkeypatch.setattr(
        service,
        "validate_public_host",
        lambda url: None,
    )
    monkeypatch.setattr(
        service,
        "get_egress_proxy_options",
        lambda: {},
    )

    def fake_mp4_conversion(input_path, output_path):
        output_path.write_bytes(b"fake mp4 video")

    monkeypatch.setattr(
        service,
        "_convert_to_mp4",
        fake_mp4_conversion,
    )

    result = service._download_media(
        "https://www.tiktok.com/@user/video/123456",
        "best",
        tmp_path,
    )

    assert result.name == "clipfetch_media.mp4"
    assert result.is_file()
    assert result.read_bytes() == b"fake mp4 video"

    # The video URL is extracted once, then the result is processed directly.
    fake_ydl = FakeYoutubeDL.instances[-1]
    assert fake_ydl.extract_count == 1
    assert fake_ydl.process_count == 1
    assert fake_ydl.format_selector == fake_ydl.built_format_selector
    assert fake_ydl.format_selector == fake_ydl.params["format"]


def test_download_fails_before_extraction_when_proxy_is_missing(monkeypatch, tmp_path):
    monkeypatch.delenv("CLIPFETCH_EGRESS_PROXY", raising=False)
    monkeypatch.delenv("CLIPFETCH_REQUIRE_EGRESS_PROXY", raising=False)
    monkeypatch.setattr(
        service, "validate_public_host", lambda url: pytest.fail("unexpected DNS check")
    )
    monkeypatch.setattr(
        service.yt_dlp, "YoutubeDL", lambda options: pytest.fail("unexpected extractor")
    )

    with pytest.raises(service.DownloadServiceError, match="proxy configuration"):
        service._download_media(
            "https://www.tiktok.com/@user/video/123456", "best", tmp_path
        )


def test_yt_dlp_download_receives_configured_proxy(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "validate_public_host", lambda url: None)
    monkeypatch.setattr(
        service,
        "get_egress_proxy_options",
        lambda: {"proxy": "http://clipfetch-proxy-abc123:3128"},
    )
    monkeypatch.setattr(service.yt_dlp, "YoutubeDL", FakeYoutubeDL)
    monkeypatch.setattr(
        service,
        "_convert_to_mp4",
        lambda source, output: output.write_bytes(b"fake mp4"),
    )

    service._download_media(
        "https://www.tiktok.com/@user/video/123456", "best", tmp_path
    )

    assert FakeYoutubeDL.instances[-1].options["proxy"] == (
        "http://clipfetch-proxy-abc123:3128"
    )


def test_download_rejects_oversized_source(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "get_egress_proxy_options", lambda: {})
    monkeypatch.setattr(
        service,
        "validate_public_host",
        lambda url: None,
    )
    monkeypatch.setattr(
        service.yt_dlp,
        "YoutubeDL",
        FakeYoutubeDL,
    )

    monkeypatch.setattr(
        service,
        "MAX_FILE_SIZE",
        5,
    )

    with pytest.raises(
        service.DownloadServiceError,
        match="size limit",
    ):
        service._download_media(
            "https://www.tiktok.com/@user/video/123456",
            "audio_mp3",
            tmp_path,
        )


def test_audio_conversion_error_is_propagated(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setattr(service, "get_egress_proxy_options", lambda: {})
    monkeypatch.setattr(
        service,
        "validate_public_host",
        lambda url: None,
    )
    monkeypatch.setattr(
        service.yt_dlp,
        "YoutubeDL",
        FakeYoutubeDL,
    )

    def failed_conversion(input_path, output_path):
        raise service.DownloadServiceError(
            "Audio conversion failed."
        )

    monkeypatch.setattr(
        service,
        "_convert_to_mp3",
        failed_conversion,
    )

    with pytest.raises(
        service.DownloadServiceError,
        match="Audio conversion failed",
    ):
        service._download_media(
            "https://www.tiktok.com/@user/video/123456",
            "audio_mp3",
            tmp_path,
        )


def test_mp4_uses_stream_copy_for_h264_aac(monkeypatch, tmp_path):
    import json
    from types import SimpleNamespace

    input_path = tmp_path / "source.mp4"
    output_path = tmp_path / "output.mp4"
    input_path.write_bytes(b"fake source")

    monkeypatch.setattr(
        service.shutil,
        "which",
        lambda name: f"/usr/bin/{name}",
    )

    commands = []

    def fake_run(command, **kwargs):
        commands.append(command)

        if command[0].endswith("ffprobe"):
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({
                    "streams": [
                        {"codec_type": "video", "codec_name": "h264"},
                        {"codec_type": "audio", "codec_name": "aac"},
                    ]
                }),
                stderr="",
            )

        output_path.write_bytes(b"fake mp4")
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(service.subprocess, "run", fake_run)

    service._convert_to_mp4(input_path, output_path)

    assert output_path.is_file()
    assert output_path.read_bytes() == b"fake mp4"
    assert any("-c" in command and "copy" in command for command in commands)
    assert not any("libx264" in command for command in commands)


def test_mp4_falls_back_to_encoding_for_incompatible_codecs(
    monkeypatch,
    tmp_path,
):
    import json
    from types import SimpleNamespace

    input_path = tmp_path / "source.webm"
    output_path = tmp_path / "output.mp4"
    input_path.write_bytes(b"fake source")

    monkeypatch.setattr(
        service.shutil,
        "which",
        lambda name: f"/usr/bin/{name}",
    )

    commands = []

    def fake_run(command, **kwargs):
        commands.append(command)

        if command[0].endswith("ffprobe"):
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({
                    "streams": [
                        {"codec_type": "video", "codec_name": "vp9"},
                        {"codec_type": "audio", "codec_name": "opus"},
                    ]
                }),
                stderr="",
            )

        output_path.write_bytes(b"converted mp4")
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(service.subprocess, "run", fake_run)

    service._convert_to_mp4(input_path, output_path)

    assert output_path.is_file()
    assert output_path.read_bytes() == b"converted mp4"
    assert any("libx264" in command for command in commands)
    assert any("aac" in command for command in commands)


def test_best_quality_prefers_h264_aac(monkeypatch):
    real_youtube_dl = service.yt_dlp.YoutubeDL

    monkeypatch.setattr(
        service,
        "validate_public_host",
        lambda url: None,
    )
    monkeypatch.setattr(
        service,
        "get_egress_proxy_options",
        lambda: {},
    )
    monkeypatch.setattr(
        service,
        "detect_platform",
        lambda url: {"platform": "Instagram"},
    )

    class FakeMetadataYoutubeDL:
        def __init__(self, options):
            self.options = options

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return False

        def extract_info(self, url, download=False):
            return {
                "formats": [
                    {
                        "format_id": "avc1",
                        "vcodec": "avc1.640028",
                        "acodec": "none",
                    },
                    {
                        "format_id": "aac",
                        "vcodec": "none",
                        "acodec": "mp4a.40.2",
                    },
                ]
            }

    monkeypatch.setattr(
        service.yt_dlp,
        "YoutubeDL",
        FakeMetadataYoutubeDL,
    )

    info = {
        "_type": "video",
        "formats": [
            {
                "format_id": "avc1",
                "vcodec": "avc1.640028",
                "acodec": "none",
            },
            {
                "format_id": "aac",
                "vcodec": "none",
                "acodec": "mp4a.40.2",
            },
        ],
    }

    selector = service._get_format_selector(info, "best")

    download_selector = service._get_format_selector(info, "download")
    assert download_selector == selector

    assert "bestvideo[vcodec~=" in selector
    assert "bestaudio[acodec~=" in selector
    assert "bestvideo+bestaudio/best" in selector

    with real_youtube_dl({"quiet": True}) as ydl:
        ydl.build_format_selector(selector)


def test_selected_video_format_is_validated_from_existing_info():
    info = {
        "_type": "video",
        "formats": [
            {
                "format_id": "720p",
                "vcodec": "avc1",
                "acodec": "none",
            },
            {
                "format_id": "audio",
                "vcodec": "none",
                "acodec": "mp4a",
            },
        ],
    }

    assert service._get_format_selector(info, "720p") == (
        "720p+bestaudio/best"
    )

    with pytest.raises(
        service.DownloadServiceError,
        match="does not contain a video",
    ):
        service._get_format_selector(info, "audio")

    with pytest.raises(
        service.DownloadServiceError,
        match="no longer available",
    ):
        service._get_format_selector(info, "missing")


def test_mp4_copies_h264_video_when_audio_needs_transcoding(
    monkeypatch,
    tmp_path,
):
    import json
    from types import SimpleNamespace

    input_path = tmp_path / "source.mkv"
    output_path = tmp_path / "output.mp4"
    input_path.write_bytes(b"fake source")

    monkeypatch.setattr(
        service.shutil,
        "which",
        lambda name: f"/usr/bin/{name}",
    )

    commands = []

    def fake_run(command, **kwargs):
        commands.append(command)

        if command[0].endswith("ffprobe"):
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({
                    "streams": [
                        {"codec_type": "video", "codec_name": "h264"},
                        {"codec_type": "audio", "codec_name": "opus"},
                    ]
                }),
                stderr="",
            )

        output_path.write_bytes(b"selectively converted mp4")
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(service.subprocess, "run", fake_run)

    service._convert_to_mp4(input_path, output_path)

    ffmpeg_command = next(
        command for command in commands
        if command[0].endswith("ffmpeg")
    )
    assert output_path.is_file()
    assert ffmpeg_command[ffmpeg_command.index("-c:v") + 1] == "copy"
    assert ffmpeg_command[ffmpeg_command.index("-c:a") + 1] == "aac"
    assert "libx264" not in ffmpeg_command


def test_download_removes_source_after_conversion(monkeypatch, tmp_path):
    monkeypatch.setattr(service.yt_dlp, "YoutubeDL", FakeYoutubeDL)
    monkeypatch.setattr(
        service,
        "validate_public_host",
        lambda url: None,
    )
    monkeypatch.setattr(
        service,
        "get_egress_proxy_options",
        lambda: {},
    )
    monkeypatch.setattr(
        service,
        "_convert_to_mp4",
        lambda source, output: output.write_bytes(b"fake mp4"),
    )

    result = service._download_media(
        "https://www.tiktok.com/@user/video/123456",
        "best",
        tmp_path,
    )

    assert result.is_file()
    assert not (tmp_path / "clipfetch_source.webm").exists()



def test_empty_temp_directory_setting_uses_system_temp(monkeypatch):
    monkeypatch.setenv("CLIPFETCH_TEMP_DIR", "")

    assert service._get_download_dir() == (
        Path(service.tempfile.gettempdir()) / "clipfetch-downloads"
    )


def test_temp_directory_setting_must_be_absolute():
    with pytest.raises(ValueError, match="absolute path"):
        service._get_download_dir("relative/temp")


def test_download_resolves_url_redirect_before_format_selection(monkeypatch, tmp_path):
    class RedirectYoutubeDL(FakeYoutubeDL):
        def extract_info(self, url, download=False, process=True):
            self.extract_count += 1
            return {
                "_type": "url",
                "url": "https://www.tiktok.com/@user/video/123456",
            }

        def process_ie_result(self, info, download=True):
            if not download:
                return {
                    "_type": "video",
                    "formats": [
                        {
                            "format_id": "720p",
                            "vcodec": "h264",
                            "acodec": "aac",
                        }
                    ],
                }
            self.process_count += 1
            assert self.params["format"] == "720p"
            self._write_source_file()

    monkeypatch.setattr(service, "get_egress_proxy_options", lambda: {})
    monkeypatch.setattr(service, "validate_public_host", lambda url: None)
    monkeypatch.setattr(service.yt_dlp, "YoutubeDL", RedirectYoutubeDL)
    monkeypatch.setattr(
        service,
        "_convert_to_mp4",
        lambda source, output: output.write_bytes(b"fake mp4"),
    )

    result = service._download_media(
        "https://vm.tiktok.com/ZM123456/",
        "720p",
        tmp_path,
    )
    assert result.name == "clipfetch_media.mp4"
    assert RedirectYoutubeDL.instances[-1].options["hls_prefer_native"] is True


def test_download_rejects_live_streams_and_invalid_format_id(monkeypatch, tmp_path):
    import asyncio

    class LiveYoutubeDL(FakeYoutubeDL):
        def extract_info(self, url, download=False, process=True):
            return {"_type": "video", "is_live": True, "formats": []}

    monkeypatch.setattr(service, "get_egress_proxy_options", lambda: {})
    monkeypatch.setattr(service, "validate_public_host", lambda url: None)
    monkeypatch.setattr(service.yt_dlp, "YoutubeDL", LiveYoutubeDL)

    with pytest.raises(service.DownloadServiceError, match="Live streams"):
        service._download_media(
            "https://www.tiktok.com/@user/video/123456",
            "best",
            tmp_path,
        )

    with pytest.raises(service.DownloadServiceError, match="Invalid format"):
        asyncio.run(
            service.download_authorized_media(
                "https://www.tiktok.com/@user/video/123456",
                "best/worst",
            )
        )


def test_yt_dlp_download_uses_speed_and_buffering_options(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "validate_public_host", lambda url: None)
    monkeypatch.setattr(
        service,
        "get_egress_proxy_options",
        lambda: {"proxy": "http://127.0.0.1:3129"},
    )
    monkeypatch.setattr(service.yt_dlp, "YoutubeDL", FakeYoutubeDL)
    monkeypatch.setattr(
        service,
        "_convert_to_mp4",
        lambda source, output: output.write_bytes(b"fake mp4"),
    )
    monkeypatch.setattr(
        service,
        "_convert_to_mp3",
        lambda source, output: output.write_bytes(b"fake mp3"),
    )

    service._download_media(
        "https://www.tiktok.com/@user/video/123456",
        "best",
        tmp_path,
    )
    mp4_opts = FakeYoutubeDL.instances[-1].options
    assert mp4_opts["proxy"] == "http://127.0.0.1:3129"
    assert mp4_opts["buffersize"] == 65536
    assert mp4_opts["concurrent_fragment_downloads"] == 4
    assert mp4_opts["socket_timeout"] == 15
    assert mp4_opts["merge_output_format"] == "mp4"

    service._download_media(
        "https://www.tiktok.com/@user/video/123456",
        "audio_mp3",
        tmp_path,
    )
    mp3_opts = FakeYoutubeDL.instances[-1].options
    assert mp3_opts["buffersize"] == 65536
    assert mp3_opts["concurrent_fragment_downloads"] == 4
    assert "merge_output_format" not in mp3_opts


@pytest.mark.parametrize("format_id,expected_name", [
    ("best", "clipfetch_media.mp4"),
    ("audio_mp3", "clipfetch_audio.mp3"),
])
def test_download_reports_real_time_progress_for_mp4_and_mp3(
    monkeypatch, tmp_path, format_id, expected_name
):
    class ProgressYoutubeDL(FakeYoutubeDL):
        def process_ie_result(self, info, download=True):
            assert download is True
            for hook in self.options["progress_hooks"]:
                hook({"status": "downloading", "downloaded_bytes": 250, "total_bytes": 1000})
                hook({"status": "downloading", "downloaded_bytes": 500, "total_bytes": 1000})
                hook({"status": "downloading", "downloaded_bytes": 1000, "total_bytes": 1000})
                hook({"status": "finished", "downloaded_bytes": 1000, "total_bytes": 1000})
            self._write_source_file()

    monkeypatch.setattr(service, "get_egress_proxy_options", lambda: {})
    monkeypatch.setattr(service, "validate_public_host", lambda url: None)
    monkeypatch.setattr(service.yt_dlp, "YoutubeDL", ProgressYoutubeDL)
    monkeypatch.setattr(
        service,
        "_convert_to_mp4",
        lambda source, output: output.write_bytes(b"fake mp4"),
    )
    monkeypatch.setattr(
        service,
        "_convert_to_mp3",
        lambda source, output: output.write_bytes(b"fake mp3"),
    )

    events = []
    result = service._download_media(
        "https://www.tiktok.com/@user/video/123456",
        format_id,
        tmp_path,
        progress_callback=events.append,
    )

    assert result.name == expected_name
    assert events[0] == {"status": "started"}
    downloading = [ev for ev in events if ev["status"] == "downloading"]
    percentages = [ev["percent"] for ev in downloading]
    assert percentages == sorted(percentages)
    assert percentages[-1] == 95
    assert all(ev["indeterminate"] is False for ev in downloading)
    assert events[-1]["status"] == "converting"


def test_progress_tracker_handles_unknown_content_length_without_fake_percent():
    events = []
    tracker = service._DownloadProgressTracker(events.append)

    tracker.handle_hook({"status": "downloading", "downloaded_bytes": 1024, "total_bytes": None})
    tracker.handle_hook({"status": "downloading", "downloaded_bytes": 4096, "total_bytes": 0})
    tracker.emit_converting()

    assert events[0] == {"status": "started"}
    downloading = [ev for ev in events if ev["status"] == "downloading"]
    assert downloading
    assert all(ev["indeterminate"] is True and ev["percent"] is None for ev in downloading)
    assert events[-1] == {"status": "converting", "percent": None, "indeterminate": True}


def test_progress_tracker_handles_multistream_formats_monotonically():
    events = []
    tracker = service._DownloadProgressTracker(events.append)
    requested = [
        {"format_id": "v1", "filesize": 800},
        {"format_id": "a1", "filesize": 200},
    ]

    tracker.handle_hook({
        "status": "downloading",
        "downloaded_bytes": 400,
        "total_bytes": 800,
        "filename": "video.f1.mp4",
        "info_dict": {"format_id": "v1", "requested_formats": requested},
    })
    tracker.handle_hook({
        "status": "finished",
        "downloaded_bytes": 800,
        "total_bytes": 800,
        "filename": "video.f1.mp4",
        "info_dict": {"format_id": "v1", "requested_formats": requested},
    })
    tracker.handle_hook({
        "status": "downloading",
        "downloaded_bytes": 100,
        "total_bytes": 200,
        "filename": "audio.f2.m4a",
        "info_dict": {"format_id": "a1", "requested_formats": requested},
    })

    percentages = [ev["percent"] for ev in events if ev["status"] == "downloading"]
    assert percentages == [38, 85]


def test_download_failure_before_first_byte_never_emits_started(monkeypatch, tmp_path):
    class FailingBeforeTransferYoutubeDL(FakeYoutubeDL):
        def process_ie_result(self, info, download=True):
            raise RuntimeError("Upstream CDN rejected transfer")

    monkeypatch.setattr(service, "get_egress_proxy_options", lambda: {})
    monkeypatch.setattr(service, "validate_public_host", lambda url: None)
    monkeypatch.setattr(service.yt_dlp, "YoutubeDL", FailingBeforeTransferYoutubeDL)

    events = []
    with pytest.raises(service.DownloadServiceError, match="Download failed"):
        service._download_media(
            "https://www.tiktok.com/@user/video/123456",
            "best",
            tmp_path,
            progress_callback=events.append,
        )

    assert events == []
