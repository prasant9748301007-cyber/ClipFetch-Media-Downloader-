// ========================================
// CLIPFETCH - FRONTEND / BACKEND INTEGRATION
// ========================================

const API_BASE_URL = (
    window.CLIPFETCH_CONFIG?.API_BASE_URL ||
    "http://127.0.0.1:8000"
).replace(/\/+$/, "");

// HTML elements
const form = document.getElementById("fetchForm");
const urlInput = document.getElementById("urlInput");
const fetchButton = document.getElementById("fetchBtn");

const statusMessage = document.getElementById("statusMessage");
const downloadStatus = document.getElementById("downloadStatus");

const resultCard = document.getElementById("mediaResult");
const mediaThumbnail = document.getElementById("thumbnail");
const mediaTitle = document.getElementById("mediaTitle");
const mediaDescription = document.getElementById("mediaDescription");

const mediaDuration = document.getElementById("mediaDuration");
const mediaResolution = document.getElementById("mediaResolution");
const mediaFormat = document.getElementById("mediaFormat");

const formatOptions = document.getElementById("formatOptions");
const downloadButton = document.getElementById("downloadBtn");
const downloadProgressFill = document.getElementById("downloadProgressFill");
const downloadBtnIcon = document.getElementById("downloadBtnIcon");
const downloadBtnLabel = document.getElementById("downloadBtnLabel");

// Current media information
let currentMediaURL = "";
let currentMedia = null;
let isDownloadActive = false;
let activeDownloadController = null;
let downloadResetTimer = null;


// ========================================
// STATUS MESSAGES
// ========================================

function showStatus(message, type = "") {
    statusMessage.textContent = message;
    statusMessage.className = "status-message";

    if (type) {
        statusMessage.classList.add(type);
    }

    statusMessage.hidden = false;
}

function hideStatus() {
    statusMessage.hidden = true;
    statusMessage.textContent = "";
}

function showDownloadStatus(message, type = "") {
    downloadStatus.textContent = message;
    downloadStatus.className = "status-message";

    if (type) {
        downloadStatus.classList.add(type);
    }

    downloadStatus.hidden = false;
}

function hideDownloadStatus() {
    downloadStatus.hidden = true;
    downloadStatus.textContent = "";
}


// ========================================
// LOADING STATE
// ========================================

function setFetching(isLoading) {
    fetchButton.disabled = isLoading;
    urlInput.disabled = isLoading;

    fetchButton.textContent = isLoading
        ? "Fetching Media..."
        : "⌕ Fetch Media";
}

function updateDownloadButtonState({
    mode = "idle",
    percent = null,
    indeterminate = false,
} = {}) {
    if (downloadResetTimer !== null) {
        window.clearTimeout(downloadResetTimer);
        downloadResetTimer = null;
    }

    downloadButton.classList.remove(
        "is-starting",
        "is-downloading",
        "is-indeterminate",
        "is-complete"
    );

    if (mode === "starting") {
        downloadButton.disabled = true;
        downloadButton.setAttribute("aria-busy", "true");
        downloadButton.classList.add("is-starting");
        if (downloadProgressFill) {
            downloadProgressFill.style.width = "0%";
        }
        if (downloadBtnIcon) {
            downloadBtnIcon.hidden = true;
        }
        if (downloadBtnLabel) {
            downloadBtnLabel.textContent = "Starting...";
        } else {
            downloadButton.textContent = "Starting...";
        }
        return;
    }

    if (mode === "downloading") {
        downloadButton.disabled = true;
        downloadButton.setAttribute("aria-busy", "true");
        downloadButton.classList.add("is-downloading");

        const hasPercent =
            !indeterminate &&
            typeof percent === "number" &&
            Number.isFinite(percent);

        if (downloadBtnIcon) {
            downloadBtnIcon.hidden = true;
        }

        if (hasPercent) {
            const clamped = Math.max(0, Math.min(100, Math.round(percent)));
            if (downloadProgressFill) {
                downloadProgressFill.style.width = `${clamped}%`;
            }
            if (downloadBtnLabel) {
                downloadBtnLabel.textContent = `Downloading... ${clamped}%`;
            } else {
                downloadButton.textContent = `Downloading... ${clamped}%`;
            }
        } else {
            downloadButton.classList.add("is-indeterminate");
            if (downloadProgressFill) {
                downloadProgressFill.style.width = "";
            }
            if (downloadBtnLabel) {
                downloadBtnLabel.textContent = "Downloading...";
            } else {
                downloadButton.textContent = "Downloading...";
            }
        }
        return;
    }

    if (mode === "complete") {
        downloadButton.disabled = false;
        downloadButton.removeAttribute("aria-busy");
        downloadButton.classList.add("is-complete");
        if (downloadProgressFill) {
            downloadProgressFill.style.width = "100%";
        }
        if (downloadBtnIcon) {
            downloadBtnIcon.textContent = "✓";
            downloadBtnIcon.hidden = false;
        }
        if (downloadBtnLabel) {
            downloadBtnLabel.textContent = "Downloaded";
        } else {
            downloadButton.textContent = "Downloaded";
        }
        return;
    }

    downloadButton.disabled = !currentMedia;
    downloadButton.removeAttribute("aria-busy");
    if (downloadProgressFill) {
        downloadProgressFill.style.width = "0%";
    }
    if (downloadBtnIcon) {
        downloadBtnIcon.textContent = "⇩";
        downloadBtnIcon.hidden = false;
    }
    if (downloadBtnLabel) {
        downloadBtnLabel.textContent = "Download";
    } else {
        downloadButton.textContent = "⇩ Download";
    }
}


// ========================================
// RESET MEDIA RESULT
// ========================================

function clearMediaResult() {
    if (activeDownloadController) {
        activeDownloadController.abort();
        activeDownloadController = null;
    }
    isDownloadActive = false;

    currentMediaURL = "";
    currentMedia = null;

    resultCard.hidden = true;

    mediaThumbnail.hidden = true;
    mediaThumbnail.removeAttribute("src");

    mediaTitle.textContent = "";
    mediaDescription.textContent = "";

    mediaDuration.textContent = "--";
    mediaResolution.textContent = "--";
    mediaFormat.textContent = "--";

    formatOptions.replaceChildren();

    updateDownloadButtonState({ mode: "idle" });

    hideDownloadStatus();
}


// ========================================
// FORMAT DURATION
// ========================================

function formatDuration(seconds) {
    if (
        typeof seconds !== "number" ||
        !Number.isFinite(seconds) ||
        seconds < 0
    ) {
        return "Not available";
    }

    const totalSeconds = Math.floor(seconds);

    const hours = Math.floor(totalSeconds / 3600);
    const minutes = Math.floor((totalSeconds % 3600) / 60);
    const remainingSeconds = totalSeconds % 60;

    if (hours > 0) {
        return `${hours}:${String(minutes).padStart(2, "0")}:${String(remainingSeconds).padStart(2, "0")}`;
    }

    return `${minutes}:${String(remainingSeconds).padStart(2, "0")}`;
}


// ========================================
// SAFE THUMBNAIL VALIDATION
// ========================================

function isSafeThumbnailURL(value) {
    if (typeof value !== "string") {
        return false;
    }

    try {
        const parsed = new URL(value);

        return parsed.protocol === "https:" &&
            Boolean(parsed.hostname);
    } catch {
        return false;
    }
}


// ========================================
// CREATE FORMAT OPTIONS
// ========================================

function createFormatOptions(formats) {
    formatOptions.replaceChildren();

    // Default best-quality option
    const bestOption = document.createElement("label");
    bestOption.className = "format-option";

    bestOption.innerHTML = `
        <input
            type="radio"
            name="format_id"
            value="best"
            checked
        >
        <span class="radio-circle"></span>
        <span class="format-info">
            <strong>Best Quality <small>(Recommended)</small></strong>
            <small>Best available quality</small>
        </span>
        <span class="quality-tag">HD</span>
    `;

    formatOptions.appendChild(bestOption);

        // Audio-only MP3 option
    const audioOption = document.createElement("label");
    audioOption.className = "format-option";

    audioOption.innerHTML = `
        <input
            type="radio"
            name="format_id"
            value="audio_mp3"
        >
        <span class="radio-circle"></span>
        <span class="format-info">
            <strong>Audio Only · MP3</strong>
            <small>MP3 · Audio only · 192 kbps</small>
        </span>
        <span class="quality-tag">MP3</span>
    `;

    formatOptions.appendChild(audioOption);

if (!Array.isArray(formats)) {
        return;
    }

    // Keep only valid video formats with known resolution
    const validFormats = formats.filter((format) => {
        return (
            format &&
            typeof format.format_id === "string" &&
            /^[A-Za-z0-9_.-]{1,40}$/.test(format.format_id) &&
            format.format_id !== "best" &&
            format.format_id !== "audio_mp3" &&
            format.has_video === true &&
            typeof format.resolution === "string" &&
            /^\d+x\d+$/.test(format.resolution)
        );
    });

    // Sort by quality/bitrate, highest first
    validFormats.sort((a, b) => {
        const bitrateA = Number(a.tbr) || 0;
        const bitrateB = Number(b.tbr) || 0;

        if (bitrateA !== bitrateB) {
            return bitrateB - bitrateA;
        }

        const sizeA = Number(a.filesize) || Number(a.filesize_approx) || 0;
        const sizeB = Number(b.filesize) || Number(b.filesize_approx) || 0;

        return sizeB - sizeA;
    });

    // Keep only one format for each resolution
    const uniqueFormats = new Map();

    validFormats.forEach((format) => {
        const resolution = format.resolution;

        if (!uniqueFormats.has(resolution)) {
            uniqueFormats.set(resolution, format);
        }
    });

    // Display highest resolution first
    const finalFormats = [...uniqueFormats.values()].sort((a, b) => {
        const [widthA, heightA] = a.resolution.split("x").map(Number);
        const [widthB, heightB] = b.resolution.split("x").map(Number);

        return (widthB * heightB) - (widthA * heightA);
    });

    finalFormats.forEach((format) => {
        const label = document.createElement("label");
        label.className = "format-option";

        const radio = document.createElement("input");
        radio.type = "radio";
        radio.name = "format_id";
        radio.value = format.format_id;

        const circle = document.createElement("span");
        circle.className = "radio-circle";

        const info = document.createElement("span");
        info.className = "format-info";

        const heading = document.createElement("strong");
        heading.textContent = `${format.resolution} · MP4`;

        const description = document.createElement("small");
        description.textContent = "MP4 · Video";

        info.appendChild(heading);
        info.appendChild(description);

        const tag = document.createElement("span");
        tag.className = "quality-tag";

        const [width, height] = format.resolution.split("x").map(Number);
        tag.textContent = `${Math.min(width, height)}p`;

        label.appendChild(radio);
        label.appendChild(circle);
        label.appendChild(info);
        label.appendChild(tag);

        formatOptions.appendChild(label);
    });
}


// ========================================
// DISPLAY MEDIA METADATA
// ========================================

function displayMetadata(media) {
    currentMedia = media;

    resultCard.hidden = false;

    mediaTitle.textContent =
        media.title || "Title not available";

    mediaDescription.textContent =
        `${media.platform || "Unknown platform"} · ${media.uploader || "Creator not available"}`;

    mediaDuration.textContent =
        formatDuration(media.duration);

    const formats = Array.isArray(media.formats)
        ? media.formats
        : [];

    const firstVideoFormat = formats.find(
        (format) => format.has_video
    );

    const firstFormat = firstVideoFormat || formats[0];

    mediaResolution.textContent =
        firstFormat?.resolution || "Not available";

    mediaFormat.textContent =
        firstFormat?.extension || "Not available";

    // Display thumbnail
    if (isSafeThumbnailURL(media.thumbnail)) {
        mediaThumbnail.src = media.thumbnail;

        mediaThumbnail.alt = media.title
            ? `Thumbnail for ${media.title}`
            : "Media thumbnail";

        mediaThumbnail.hidden = false;

        mediaThumbnail.onerror = () => {
            mediaThumbnail.hidden = true;
            mediaThumbnail.removeAttribute("src");
        };
    } else {
        mediaThumbnail.hidden = true;
    }

    // Display available download formats
    createFormatOptions(formats);

    updateDownloadButtonState({ mode: "idle" });

    resultCard.scrollIntoView({
        behavior: "smooth",
        block: "start"
    });

    showStatus("Media information retrieved successfully.", "success");
}


// Clear stale metadata if the user edits the source URL after fetching it.
urlInput.addEventListener("input", () => {
    if (currentMediaURL && urlInput.value.trim() !== currentMediaURL) {
        clearMediaResult();
        hideStatus();
    }
});


// ========================================
// FETCH MEDIA METADATA
// ========================================

form.addEventListener("submit", async (event) => {
    event.preventDefault();

    const url = urlInput.value.trim();

    hideStatus();
    hideDownloadStatus();
    clearMediaResult();

    if (!url) {
        showStatus("Please enter a media URL.", "error");
        return;
    }

    let parsedURL;

    try {
        parsedURL = new URL(url);
    } catch {
        showStatus("Please enter a valid URL.", "error");
        return;
    }

    if (parsedURL.protocol !== "https:") {
        showStatus("Please enter an HTTPS URL.", "error");
        return;
    }

    setFetching(true);
    showStatus("Checking media availability...");

    try {
        const response = await fetch(
            `${API_BASE_URL}/api/metadata`,
            {
                method: "POST",
                headers: {
                    "Content-Type": "application/json"
                },
                body: JSON.stringify({ url })
            }
        );

        let data = null;

        try {
            data = await response.json();
        } catch {
            data = null;
        }

        if (!response.ok) {
            let message =
                response.status >= 500
                    ? "The server encountered an error while retrieving media information."
                    : "Unable to retrieve media information.";

            if (typeof data?.detail === "string" && data.detail.trim()) {
                message = data.detail;
            } else if (
                Array.isArray(data?.detail) &&
                typeof data.detail[0]?.msg === "string"
            ) {
                message = data.detail[0].msg;
            }

            throw new Error(message);
        }

        if (!data?.success || !data?.media) {
            throw new Error(
                "The server returned an unexpected response."
            );
        }

        currentMediaURL = url;

        displayMetadata(data.media);

    } catch (error) {
        console.error("ClipFetch metadata error:", error);

        const message =
            error instanceof TypeError
                ? "Unable to reach the ClipFetch API server. Please check that the backend is running."
                : (error.message || "Unable to retrieve media metadata.");

        showStatus(message, "error");

    } finally {
        setFetching(false);
    }
});


// ========================================
// DOWNLOAD MEDIA
// ========================================

function getDownloadFilename(readyEvent, isAudio) {
    const defaultName = isAudio
        ? "clipfetch_audio.mp3"
        : "clipfetch_media.mp4";
    const rawName = typeof readyEvent?.filename === "string"
        ? readyEvent.filename.trim()
        : "";

    let filename = rawName && !/[\\/]/.test(rawName)
        ? rawName
        : defaultName;

    const expectedExt = isAudio ? ".mp3" : ".mp4";
    if (!filename.toLowerCase().endsWith(expectedExt)) {
        filename = filename.replace(/\.[a-z0-9]{1,8}$/i, "") + expectedExt;
    }

    return filename;
}

function triggerNativeDownload(fileUrl, filename) {
    const link = document.createElement("a");
    link.href = fileUrl;
    link.download = filename;
    link.rel = "noopener";
    link.style.display = "none";

    document.body.appendChild(link);
    link.click();
    link.remove();
}

async function readJsonErrorMessage(response, fallback) {
    let message = fallback;
    try {
        const data = await response.json();
        if (typeof data?.detail === "string" && data.detail.trim()) {
            message = data.detail;
        }
    } catch {
        // Keep fallback error message.
    }
    return message;
}

async function consumeDownloadProgress(downloadId, signal, onEvent) {
    const progressResponse = await fetch(
        `${API_BASE_URL}/api/download/${encodeURIComponent(downloadId)}/progress`,
        {
            method: "GET",
            signal,
        }
    );

    if (!progressResponse.ok) {
        const message = await readJsonErrorMessage(
            progressResponse,
            "Unable to track download progress."
        );
        throw new Error(message);
    }

    if (!progressResponse.body || typeof progressResponse.body.getReader !== "function") {
        throw new Error("Streaming progress is not supported by this browser.");
    }

    const reader = progressResponse.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";
    let readyEvent = null;

    const processBlock = (block) => {
        const lines = block.split(/\r?\n/);
        for (const line of lines) {
            if (!line.startsWith("data:")) {
                continue;
            }
            const rawJson = line.slice(5).trim();
            if (!rawJson) {
                continue;
            }
            const event = JSON.parse(rawJson);
            onEvent(event);
            if (event.status === "error") {
                throw new Error(
                    event.detail || "Download failed. Please try again."
                );
            }
            if (event.status === "ready") {
                readyEvent = event;
            }
        }
    };

    try {
        while (true) {
            const { value, done } = await reader.read();
            if (done) {
                break;
            }
            buffer += decoder.decode(value, { stream: true });

            let separatorMatch;
            while ((separatorMatch = /\r?\n\r?\n/.exec(buffer)) !== null) {
                const block = buffer.slice(0, separatorMatch.index);
                buffer = buffer.slice(
                    separatorMatch.index + separatorMatch[0].length
                );
                processBlock(block);
                if (readyEvent) {
                    return readyEvent;
                }
            }
        }

        buffer += decoder.decode();
        if (buffer.trim()) {
            processBlock(buffer);
        }
    } finally {
        try {
            await reader.cancel();
        } catch {
            // Ignore stream cancellation errors on teardown.
        }
    }

    if (!readyEvent) {
        throw new Error("Download ended before the file was ready.");
    }

    return readyEvent;
}

formatOptions.addEventListener("change", () => {
    if (!isDownloadActive && currentMedia) {
        updateDownloadButtonState({ mode: "idle" });
    }
});

downloadButton.addEventListener("click", async () => {
    if (isDownloadActive) {
        return;
    }

    const url = currentMediaURL;

    const selectedFormat = document.querySelector(
        'input[name="format_id"]:checked'
    );

    const formatId = selectedFormat?.value || "best";

    if (!url || !currentMedia) {
        showDownloadStatus(
            "Please fetch media information first.",
            "error"
        );
        return;
    }

    isDownloadActive = true;
    updateDownloadButtonState({ mode: "starting" });
    showDownloadStatus("Starting your download...");

    let completed = false;
    let hasStarted = false;

    try {
        const isAudio = formatId === "audio_mp3";

        const controller = new AbortController();
        activeDownloadController = controller;

        const startResponse = await fetch(
            `${API_BASE_URL}/api/download/start`,
            {
                method: "POST",
                headers: {
                    "Content-Type": "application/json"
                },
                body: JSON.stringify({
                    url: url,
                    format_id: formatId
                }),
                signal: controller.signal,
            }
        );

        if (!startResponse.ok) {
            const message = await readJsonErrorMessage(
                startResponse,
                "Download failed. Please try again."
            );
            throw new Error(message);
        }

        const startData = await startResponse.json();
        const downloadId = startData?.download_id;
        if (!downloadId) {
            throw new Error("The server did not start a download session.");
        }

        const markStarted = () => {
            if (!hasStarted) {
                hasStarted = true;
                showDownloadStatus(
                    "Your download has started successfully.",
                    "success"
                );
            }
        };

        const readyEvent = await consumeDownloadProgress(
            downloadId,
            controller.signal,
            (event) => {
                if (event.status === "started") {
                    markStarted();
                    updateDownloadButtonState({
                        mode: "downloading",
                        indeterminate: true,
                    });
                } else if (
                    event.status === "downloading" ||
                    event.status === "converting"
                ) {
                    markStarted();
                    updateDownloadButtonState({
                        mode: "downloading",
                        percent: event.percent,
                        indeterminate: Boolean(event.indeterminate),
                    });
                }
            }
        );

        if (controller.signal.aborted) {
            return;
        }

        const fileUrl = `${API_BASE_URL}/api/download/${encodeURIComponent(downloadId)}/file`;
        const filename = getDownloadFilename(readyEvent, isAudio);
        triggerNativeDownload(fileUrl, filename);

        completed = true;
        isDownloadActive = false;
        updateDownloadButtonState({ mode: "complete" });
        showDownloadStatus(
            "Your browser download has started.",
            "success"
        );
        downloadResetTimer = window.setTimeout(() => {
            if (!isDownloadActive) {
                updateDownloadButtonState({ mode: "idle" });
            }
        }, 2000);

    } catch (error) {
        if (error?.name === "AbortError") {
            return;
        }
        console.error("ClipFetch download error:", error);

        const message =
            error instanceof TypeError
                ? "Unable to reach the ClipFetch API server. Please check that the backend is running."
                : (error.message || "Unable to download media.");

        showDownloadStatus(message, "error");

    } finally {
        activeDownloadController = null;
        isDownloadActive = false;
        if (!completed) {
            updateDownloadButtonState({ mode: "idle" });
        }
    }
});


// ========================================
// INITIAL PAGE STATE
// ========================================

clearMediaResult();
hideStatus();
hideDownloadStatus();

// ========================================
// DARK / LIGHT THEME TOGGLE
// ========================================

const themeToggle = document.getElementById("themeToggle");

// Load previously saved theme
const savedTheme = localStorage.getItem("clipfetch-theme");

if (savedTheme === "dark") {
    document.body.classList.add("dark-theme");
}

// Update theme button icon
function updateThemeIcon() {
    const isDark = document.body.classList.contains("dark-theme");

    themeToggle.textContent = isDark ? "☀" : "☾";

    themeToggle.setAttribute("aria-pressed", String(isDark));
}

// Toggle theme on button click
themeToggle.addEventListener("click", () => {
    const isDark = document.body.classList.toggle("dark-theme");

    localStorage.setItem(
        "clipfetch-theme",
        isDark ? "dark" : "light"
    );

    updateThemeIcon();
});

// Set correct icon when page loads
updateThemeIcon();
