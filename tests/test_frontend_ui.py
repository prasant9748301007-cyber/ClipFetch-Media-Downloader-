import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT_DIR = Path(__file__).resolve().parents[1]
FRONTEND_DIR = ROOT_DIR / "frontend"
NODE_BIN = shutil.which("node")


def test_frontend_html_contains_progress_button_and_url_input():
    html = (FRONTEND_DIR / "index.html").read_text(encoding="utf-8")

    assert 'class="url-input-wrap"' in html
    assert 'id="urlInput"' in html
    assert 'id="downloadBtn"' in html
    assert 'id="downloadProgressFill"' in html
    assert 'id="downloadBtnLabel"' in html
    assert 'id="downloadStatus"' in html


def test_dark_mode_url_input_styling_removes_inner_box_and_keeps_clean_focus():
    css = (FRONTEND_DIR / "css" / "style.css").read_text(encoding="utf-8")

    # Light mode styling remains intact.
    assert re.search(
        r"\.url-input-wrap\s*\{[^}]*background:\s*white;",
        css,
        re.DOTALL,
    )
    assert re.search(
        r"\.url-input-wrap\s*\{[^}]*border:\s*1px solid #e1e8f8;",
        css,
        re.DOTALL,
    )

    # Dark mode .url-input-wrap is no longer grouped with .url-form var(--surface).
    assert not re.search(
        r"body\.dark-theme\s+\.url-form,\s*body\.dark-theme\s+\.url-input-wrap\s*\{",
        css,
    )

    # Dark mode .url-input-wrap has dark input background/border, while inner <input> stays transparent without border/outline.
    assert re.search(
        r"body\.dark-theme\s+\.url-input-wrap\s*\{[^}]*background:\s*#17243a;[^}]*border-color:\s*#465773;",
        css,
        re.DOTALL,
    )
    assert re.search(
        r"body\.dark-theme\s+\.url-input-wrap input[^{]*\{[^}]*background:\s*transparent;[^}]*border:\s*0;[^}]*outline:\s*none;",
        css,
        re.DOTALL,
    )
    assert re.search(
        r"body\.dark-theme\s+\.url-input-wrap:focus-within\s*\{[^}]*border-color:\s*#8298ff;",
        css,
        re.DOTALL,
    )
    assert ".download-button.is-indeterminate .download-progress-fill" in css


@pytest.mark.skipif(not NODE_BIN, reason="Node.js is required for JS verification.")
def test_frontend_js_syntax_is_valid():
    for rel_path in ("js/config.js", "js/app.js"):
        result = subprocess.run(
            [NODE_BIN, "--check", str(FRONTEND_DIR / rel_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr


@pytest.mark.skipif(not NODE_BIN, reason="Node.js is required for JS behavior tests.")
def test_frontend_download_progress_notifications_and_duplicate_prevention():
    script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

class ClassList {
    constructor(el) {
        this.el = el;
    }
    _parts() {
        return new Set(this.el.className.split(/\s+/).filter(Boolean));
    }
    _sync(set) {
        this.el.className = Array.from(set).join(" ");
    }
    add(...names) {
        const set = this._parts();
        names.forEach((n) => set.add(n));
        this._sync(set);
    }
    remove(...names) {
        const set = this._parts();
        names.forEach((n) => set.delete(n));
        this._sync(set);
    }
    contains(name) {
        return this._parts().has(name);
    }
    toggle(name) {
        const set = this._parts();
        let added;
        if (set.has(name)) {
            set.delete(name);
            added = false;
        } else {
            set.add(name);
            added = true;
        }
        this._sync(set);
        return added;
    }
}

class FakeElement {
    constructor(id = "") {
        this.id = id;
        this.listeners = new Map();
        this.children = [];
        this.style = {};
        this.attributes = {};
        this.classList = new ClassList(this);
        this.className = "";
        this.textContent = "";
        this.value = "";
        this.disabled = false;
        this.hidden = false;
        this.checked = false;
        this.innerHTML = "";
    }
    addEventListener(type, fn) {
        if (!this.listeners.has(type)) this.listeners.set(type, []);
        this.listeners.get(type).push(fn);
    }
    async dispatchEvent(type, event = {}) {
        const list = this.listeners.get(type) || [];
        for (const fn of list) {
            await fn({ preventDefault() {}, ...event });
        }
    }
    setAttribute(k, v) { this.attributes[k] = String(v); }
    removeAttribute(k) { delete this.attributes[k]; }
    appendChild(child) { this.children.push(child); return child; }
    replaceChildren() { this.children = []; }
    remove() { this.removed = true; }
    click() { this.clicked = true; }
    scrollIntoView() {}
}

const elements = {
    fetchForm: new FakeElement("fetchForm"),
    urlInput: new FakeElement("urlInput"),
    fetchBtn: new FakeElement("fetchBtn"),
    statusMessage: new FakeElement("statusMessage"),
    downloadStatus: new FakeElement("downloadStatus"),
    mediaResult: new FakeElement("mediaResult"),
    thumbnail: new FakeElement("thumbnail"),
    mediaTitle: new FakeElement("mediaTitle"),
    mediaDescription: new FakeElement("mediaDescription"),
    mediaDuration: new FakeElement("mediaDuration"),
    mediaResolution: new FakeElement("mediaResolution"),
    mediaFormat: new FakeElement("mediaFormat"),
    formatOptions: new FakeElement("formatOptions"),
    downloadBtn: new FakeElement("downloadBtn"),
    downloadProgressFill: new FakeElement("downloadProgressFill"),
    downloadBtnIcon: new FakeElement("downloadBtnIcon"),
    downloadBtnLabel: new FakeElement("downloadBtnLabel"),
    themeToggle: new FakeElement("themeToggle"),
};

let selectedFormatValue = "best";
const createdAnchors = [];
const document = {
    body: new FakeElement("body"),
    getElementById(id) { return elements[id] || new FakeElement(id); },
    createElement(tag) {
        const el = new FakeElement(tag);
        if (tag === "a") createdAnchors.push(el);
        return el;
    },
    querySelector(sel) {
        if (sel === 'input[name="format_id"]:checked') {
            return { value: selectedFormatValue };
        }
        return null;
    },
};

const scheduledTimers = [];
let timerId = 1;
const windowObj = {
    CLIPFETCH_CONFIG: { API_BASE_URL: "http://127.0.0.1:8001" },
    setTimeout(fn, ms) {
        const id = timerId++;
        scheduledTimers.push({ id, fn, ms, cleared: false });
        return id;
    },
    clearTimeout(id) {
        const item = scheduledTimers.find((t) => t.id === id);
        if (item) item.cleared = true;
    },
};

const encoder = new TextEncoder();
function makeSseStream(events) {
    let idx = 0;
    return {
        getReader() {
            return {
                async read() {
                    if (idx < events.length) {
                        const chunk = events[idx++];
                        return { value: encoder.encode(chunk), done: false };
                    }
                    return { value: undefined, done: true };
                },
                async cancel() {},
            };
        },
    };
}

let scenario = null;
let startCallCount = 0;
let createObjectURLCalls = 0;

const context = {
    window: windowObj,
    document,
    localStorage: { getItem: () => null, setItem: () => {} },
    URL: class extends URL {
        static createObjectURL() {
            createObjectURLCalls += 1;
            return "blob:fake";
        }
        static revokeObjectURL() {}
    },
    TextDecoder,
    AbortController,
    setTimeout: windowObj.setTimeout,
    clearTimeout: windowObj.clearTimeout,
    console: { error() {}, log() {}, warn() {} },
    fetch: async (url, opts) => scenario(url, opts),
};
context.globalThis = context;
vm.createContext(context);

const code = fs.readFileSync(process.argv[1], "utf8");
vm.runInContext(code, context);

(async () => {
    // 1. Fetch metadata first
    scenario = async (url) => {
        if (url.endsWith("/api/metadata")) {
            return {
                ok: true,
                status: 200,
                json: async () => ({
                    success: true,
                    media: {
                        platform: "TikTok",
                        title: "Clip",
                        duration: 10,
                        uploader: "user",
                        formats: [],
                    },
                }),
            };
        }
        throw new Error("Unexpected URL: " + url);
    };

    elements.urlInput.value = "https://www.tiktok.com/@user/video/123456";
    await elements.fetchForm.dispatchEvent("submit");
    assert.strictEqual(elements.downloadBtnLabel.textContent, "Download");
    assert.strictEqual(elements.downloadBtn.disabled, false);

    // 2. Successful MP4 download: immediate Starting..., start notification on backend confirmation,
    // continuous progress, duplicate click prevention, and completion message.
    const observedStates = [];
    let releaseProgressResolve;
    const progressGate = new Promise((r) => { releaseProgressResolve = r; });

    startCallCount = 0;
    scenario = async (url, opts) => {
        if (url.endsWith("/api/download/start")) {
            startCallCount += 1;
            const body = JSON.parse(opts.body);
            assert.strictEqual(body.format_id, "best");
            // While awaiting start, button must already be Starting... and start message must NOT be shown.
            assert.strictEqual(elements.downloadBtnLabel.textContent, "Starting...");
            assert.strictEqual(elements.downloadBtn.disabled, true);
            assert.notStrictEqual(
                elements.downloadStatus.textContent,
                "Your download has started successfully."
            );
            return {
                ok: true,
                status: 200,
                json: async () => ({ download_id: "job_mp4_1234567890" }),
            };
        }
        if (url.endsWith("/api/download/job_mp4_1234567890/progress")) {
            let step = 0;
            const chunks = [
                'data: {"status":"started"}\n\n',
                'data: {"status":"downloading","percent":15,"indeterminate":false}\n\n',
                'data: {"status":"downloading","percent":50,"indeterminate":false}\n\n',
                'data: {"status":"downloading","percent":90,"indeterminate":false}\n\n',
                'data: {"status":"ready","percent":96,"indeterminate":false,"file_size":10,"filename":"clipfetch_media.mp4"}\n\n',
            ];
            return {
                ok: true,
                status: 200,
                body: {
                    getReader() {
                        return {
                            async read() {
                                if (step === 1) {
                                    // After "started" arrived, verify start message appeared immediately BEFORE download completes.
                                    observedStates.push({
                                        status: elements.downloadStatus.textContent,
                                        statusClass: elements.downloadStatus.className,
                                        label: elements.downloadBtnLabel.textContent,
                                    });
                                    await progressGate;
                                }
                                if (step > 1 && step <= 4) {
                                    observedStates.push({
                                        status: elements.downloadStatus.textContent,
                                        label: elements.downloadBtnLabel.textContent,
                                        width: elements.downloadProgressFill.style.width,
                                    });
                                }
                                if (step < chunks.length) {
                                    return { value: encoder.encode(chunks[step++]), done: false };
                                }
                                return { value: undefined, done: true };
                            },
                            async cancel() {},
                        };
                    },
                },
            };
        }
        if (url.endsWith("/api/download/job_mp4_1234567890/file")) {
            throw new Error("Frontend must trigger native anchor download instead of fetch() for /file");
        }
        throw new Error("Unexpected URL: " + url);
    };

    const firstClickPromise = elements.downloadBtn.dispatchEvent("click");
    // Attempt duplicate click immediately while download is active!
    await elements.downloadBtn.dispatchEvent("click");
    releaseProgressResolve();
    await firstClickPromise;

    assert.strictEqual(startCallCount, 1, "Duplicate click must be ignored");
    assert.strictEqual(createObjectURLCalls, 0, "Must not use blob URLs");
    assert.strictEqual(observedStates[0].status, "Your download has started successfully.");
    assert.ok(observedStates[0].statusClass.includes("success"));
    assert.strictEqual(observedStates[1].label, "Downloading... 15%");
    assert.strictEqual(observedStates[1].width, "15%");
    assert.strictEqual(observedStates[2].label, "Downloading... 50%");
    assert.strictEqual(observedStates[3].label, "Downloading... 90%");
    assert.strictEqual(elements.downloadBtnLabel.textContent, "Downloaded");
    assert.strictEqual(elements.downloadProgressFill.style.width, "100%");
    assert.ok(elements.downloadStatus.textContent.includes("browser download has started"));
    assert.strictEqual(createdAnchors.length, 1);
    assert.strictEqual(createdAnchors[0].href, "http://127.0.0.1:8001/api/download/job_mp4_1234567890/file");
    assert.strictEqual(createdAnchors[0].download, "clipfetch_media.mp4");
    assert.strictEqual(createdAnchors[0].rel, "noopener");
    assert.strictEqual(createdAnchors[0].target, undefined);
    assert.strictEqual(createdAnchors[0].clicked, true);
    assert.strictEqual(createdAnchors[0].removed, true);

    // 3. Unknown content length & MP3 format
    selectedFormatValue = "audio_mp3";
    scenario = async (url, opts) => {
        if (url.endsWith("/api/download/start")) {
            assert.strictEqual(JSON.parse(opts.body).format_id, "audio_mp3");
            return {
                ok: true,
                status: 200,
                json: async () => ({ download_id: "job_mp3_unknown_123" }),
            };
        }
        if (url.endsWith("/api/download/job_mp3_unknown_123/progress")) {
            let idx = 0;
            const chunks = [
                'data: {"status":"started"}\n\n',
                'data: {"status":"downloading","percent":null,"indeterminate":true}\n\n',
                'data: {"status":"ready","percent":null,"indeterminate":true,"file_size":8,"filename":"clipfetch_audio.mp3"}\n\n',
            ];
            return {
                ok: true,
                status: 200,
                body: {
                    getReader() {
                        return {
                            async read() {
                                if (idx === 2) {
                                    assert.ok(elements.downloadBtn.classList.contains("is-indeterminate"));
                                    assert.strictEqual(elements.downloadBtnLabel.textContent, "Downloading...");
                                }
                                if (idx < chunks.length) {
                                    return { value: encoder.encode(chunks[idx++]), done: false };
                                }
                                return { value: undefined, done: true };
                            },
                            async cancel() {},
                        };
                    },
                },
            };
        }
        if (url.endsWith("/api/download/job_mp3_unknown_123/file")) {
            throw new Error("Frontend must trigger native anchor download instead of fetch() for /file");
        }
        throw new Error("Unexpected URL: " + url);
    };

    await elements.downloadBtn.dispatchEvent("click");
    assert.strictEqual(elements.downloadBtnLabel.textContent, "Downloaded");
    assert.ok(elements.downloadStatus.textContent.includes("browser download has started"));
    assert.strictEqual(createdAnchors.length, 2);
    assert.strictEqual(createdAnchors[1].href, "http://127.0.0.1:8001/api/download/job_mp3_unknown_123/file");
    assert.strictEqual(createdAnchors[1].download, "clipfetch_audio.mp3");
    assert.strictEqual(createdAnchors[1].clicked, true);
    assert.strictEqual(createObjectURLCalls, 0);

    // 4. Failure before start must NOT show start success message and must restore button
    scenario = async (url) => {
        if (url.endsWith("/api/download/start")) {
            return {
                ok: true,
                status: 200,
                json: async () => ({ download_id: "job_fail_12345678" }),
            };
        }
        if (url.endsWith("/api/download/job_fail_12345678/progress")) {
            return {
                ok: true,
                status: 200,
                body: makeSseStream([
                    'data: {"status":"error","detail":"Media is restricted."}\n\n',
                ]),
            };
        }
        throw new Error("Unexpected URL: " + url);
    };

    await elements.downloadBtn.dispatchEvent("click");
    assert.strictEqual(elements.downloadStatus.textContent, "Media is restricted.");
    assert.ok(elements.downloadStatus.className.includes("error"));
    assert.strictEqual(elements.downloadBtnLabel.textContent, "Download");
    assert.strictEqual(elements.downloadBtn.disabled, false);

    process.stdout.write(JSON.stringify({ ok: true }));
})().catch((err) => {
    console.error(err);
    process.exit(1);
});
"""
    result = subprocess.run(
        [NODE_BIN, "-e", script, str(FRONTEND_DIR / "js" / "app.js")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"
    assert json.loads(result.stdout) == {"ok": True}
