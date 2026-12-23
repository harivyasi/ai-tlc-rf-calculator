/*
 * Image Optimisation: after an image is loaded, the user marks the four
 * corners of the plate; the server cuts out (and optionally straightens) the
 * plate and returns the working image, which every later step uses. The
 * preview here is a client-side approximation of what the server makes; the
 * server's image is the real one (tlc/optimise.py). Opening an annotation file
 * makes the working image again, from the settings recorded in it.
 */

"use strict";

import { state } from "./state.js";
import { getCookie } from "./ui-kit.js";
import { startImageSession } from "./sources.js";
import { sha256Hex } from "./annotation-file.js";
import { hidePhotoDraft, offerPhotoDraft } from "./annotations-io.js";

const INSET = 0.05; // handles start this far inside the photo's corners
const MAX_CANVAS_H = 520;
const SOURCE_SIDE = 1200; // the preview samples a copy of the photo this large
const PREVIEW_SIDE = 360;

// The image being optimised, and its settings (kept for "Back to image optimisation").
let orig = null; // {image, name, label, isLocal, upload, bytes, sha}
let corners = []; // [[x, y] x4] in photo px: top left, top right, bottom right, bottom left
let perspective = true;
let margin = 0; // 0..0.15
let busy = false;
let hasWorking = false; // a working image of `orig` is being analysed
let source = null; // {data, scale} pixels of the photo for the preview
let scale = 1; // canvas px per photo px
let dragging = -1;
let previewQueued = false;
let keepPlate = false; // optimising the same photo again: keep the plate fields

const el = (id) => document.getElementById(id);

// --- Geometry ---------------------------------------------------------------
const dist = (a, b) => Math.hypot(a[0] - b[0], a[1] - b[1]);

function polygonArea(p) {
    let a = 0;
    for (let i = 0; i < 4; i++) {
        const q = p[(i + 1) % 4];
        a += p[i][0] * q[1] - q[0] * p[i][1];
    }
    return Math.abs(a) / 2;
}

function isConvex(p) {
    let sign = 0;
    for (let i = 0; i < 4; i++) {
        const a = p[i];
        const b = p[(i + 1) % 4];
        const c = p[(i + 2) % 4];
        const cross = (b[0] - a[0]) * (c[1] - b[1]) - (b[1] - a[1]) * (c[0] - b[0]);
        if (Math.abs(cross) < 1e-9) continue;
        const s = cross > 0 ? 1 : -1;
        if (sign && s !== sign) return false;
        sign = s;
    }
    return sign !== 0;
}

// The quadrilateral grown outward along its own axes (as tlc/optimise.py),
// less where the photo ends. Returns {points, applied}.
export function expandCorners(c, width, height, m) {
    const mid = (a, b) => [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2];
    const ctr = [0, 1, 2, 3].reduce((s, i) => [s[0] + c[i][0] / 4, s[1] + c[i][1] / 4], [0, 0]);
    const l = mid(c[0], c[3]);
    const r = mid(c[1], c[2]);
    const t = mid(c[0], c[1]);
    const b = mid(c[3], c[2]);
    const qw = dist(l, r);
    const qh = dist(t, b);
    if (qw < 1 || qh < 1 || m <= 0) return { points: c.map((p) => p.slice()), applied: 0 };
    const h = [(r[0] - l[0]) / qw, (r[1] - l[1]) / qw];
    const v = [(b[0] - t[0]) / qh, (b[1] - t[1]) / qh];
    const sg = (x) => (x < 0 ? -1 : 1);
    const signs = c.map((p) => [
        sg((p[0] - ctr[0]) * h[0] + (p[1] - ctr[1]) * h[1]),
        sg((p[0] - ctr[0]) * v[0] + (p[1] - ctr[1]) * v[1]),
    ]);
    const grow = (k) =>
        c.map((p, i) => [
            p[0] + signs[i][0] * k * qw * h[0] + signs[i][1] * k * qh * v[0],
            p[1] + signs[i][0] * k * qw * h[1] + signs[i][1] * k * qh * v[1],
        ]);
    const inside = (pts) => pts.every((p) => p[0] >= 0 && p[0] <= width && p[1] >= 0 && p[1] <= height);
    if (inside(grow(m))) return { points: grow(m), applied: m };
    let lo = 0;
    let hi = m;
    for (let i = 0; i < 40; i++) {
        const k = (lo + hi) / 2;
        if (inside(grow(k))) lo = k;
        else hi = k;
    }
    return { points: grow(lo), applied: lo };
}

// Solve the 3x3 homography taking the unit rectangle's corners (out_w x out_h)
// to the four photo corners.
function homography(w, h, dst) {
    const src = [
        [0, 0],
        [w - 1, 0],
        [w - 1, h - 1],
        [0, h - 1],
    ];
    const A = [];
    for (let i = 0; i < 4; i++) {
        const [x, y] = src[i];
        const [u, v] = dst[i];
        A.push([x, y, 1, 0, 0, 0, -u * x, -u * y, u]);
        A.push([0, 0, 0, x, y, 1, -v * x, -v * y, v]);
    }
    for (let col = 0; col < 8; col++) {
        let piv = col;
        for (let r = col + 1; r < 8; r++) if (Math.abs(A[r][col]) > Math.abs(A[piv][col])) piv = r;
        [A[col], A[piv]] = [A[piv], A[col]];
        if (Math.abs(A[col][col]) < 1e-12) return null;
        for (let r = 0; r < 8; r++) {
            if (r === col) continue;
            const f = A[r][col] / A[col][col];
            for (let k = col; k < 9; k++) A[r][k] -= f * A[col][k];
        }
    }
    return A.map((row, i) => row[8] / row[i]).concat(1);
}

// What the server will make from these corners: its size and, for any output
// pixel, the photo point it comes from.
export function outputSpec(pts, usePerspective) {
    if (usePerspective) {
        const w = Math.max(2, Math.round(Math.max(dist(pts[0], pts[1]), dist(pts[3], pts[2]))));
        const h = Math.max(2, Math.round(Math.max(dist(pts[0], pts[3]), dist(pts[1], pts[2]))));
        const H = homography(w, h, pts);
        if (!H) return null;
        const map = (x, y) => {
            const d = H[6] * x + H[7] * y + 1;
            return [(H[0] * x + H[1] * y + H[2]) / d, (H[3] * x + H[4] * y + H[5]) / d];
        };
        return { w, h, map };
    }
    // Rotate so the top edge is level, then crop to the corners' bounding box.
    const a = Math.atan2(pts[1][1] - pts[0][1], pts[1][0] - pts[0][0]);
    const cos = Math.cos(a);
    const sin = Math.sin(a);
    const ctr = [0, 1, 2, 3].reduce((s, i) => [s[0] + pts[i][0] / 4, s[1] + pts[i][1] / 4], [0, 0]);
    const rot = pts.map((p) => [
        ctr[0] + cos * (p[0] - ctr[0]) + sin * (p[1] - ctr[1]),
        ctr[1] - sin * (p[0] - ctr[0]) + cos * (p[1] - ctr[1]),
    ]);
    const x0 = Math.floor(Math.min(...rot.map((p) => p[0])));
    const y0 = Math.floor(Math.min(...rot.map((p) => p[1])));
    const w = Math.max(2, Math.ceil(Math.max(...rot.map((p) => p[0]))) - x0);
    const h = Math.max(2, Math.ceil(Math.max(...rot.map((p) => p[1]))) - y0);
    const map = (x, y) => {
        const dx = x0 + x - ctr[0];
        const dy = y0 + y - ctr[1];
        return [ctr[0] + cos * dx - sin * dy, ctr[1] + sin * dx + cos * dy];
    };
    return { w, h, map };
}

// --- The screen -------------------------------------------------------------
function photoSize() {
    return [orig.image.naturalWidth, orig.image.naturalHeight];
}

function defaultCorners() {
    const [w, h] = photoSize();
    const x0 = w * INSET;
    const y0 = h * INSET;
    return [
        [x0, y0],
        [w - x0, y0],
        [w - x0, h - y0],
        [x0, h - y0],
    ];
}

// Called with a freshly decoded image (local or ELN): ask how to optimise it.
export function showOptimisation(info) {
    orig = info;
    corners = defaultCorners();
    perspective = true;
    margin = 0;
    hasWorking = false;
    keepPlate = false;
    el("opt-perspective").checked = true;
    el("opt-margin").value = "0";
    openScreen();
    offerPhotoDraft();
}

function openScreen() {
    el("opt-back-warning").hidden = true;
    el("optimise-screen").hidden = false;
    document.body.classList.add("optimising");
    delete document.body.dataset.imageReady; // the analysis is not showing
    delete document.body.dataset.imageIdentified;
    document.body.dataset.optimising = "1";
    el("opt-message").textContent = "";
    el("opt-perspective").checked = perspective;
    el("opt-margin").value = String(Math.round(margin * 100));
    el("opt-margin-value").textContent = Math.round(margin * 100) + " %";
    updateBackButton();
    buildSource();
    layout();
    el("optimise-proceed").focus({ preventScroll: true });
}

function closeScreen() {
    el("optimise-screen").hidden = true;
    document.body.classList.remove("optimising");
    delete document.body.dataset.optimising;
    source = null;
}

function isOpen() {
    return !el("optimise-screen").hidden;
}

export const isOptimising = isOpen;

// SHA-256 of the loaded photo; null where it cannot be computed.
export async function photoSha256() {
    if (!orig) return null;
    const mine = orig;
    if (!mine.sha) {
        mine.sha = await mine
            .bytes()
            .then((buffer) => (buffer ? sha256Hex(buffer) : null))
            .catch(() => null);
    }
    return mine.sha;
}

function buildSource() {
    const [w, h] = photoSize();
    const s = Math.min(1, SOURCE_SIDE / Math.max(w, h));
    const c = document.createElement("canvas");
    c.width = Math.max(1, Math.round(w * s));
    c.height = Math.max(1, Math.round(h * s));
    c.getContext("2d").drawImage(orig.image, 0, 0, c.width, c.height);
    source = { data: c.getContext("2d").getImageData(0, 0, c.width, c.height), scale: s };
}

function layout() {
    if (!isOpen() || !orig) return;
    const [w, h] = photoSize();
    const canvas = el("opt-canvas");
    const room = Math.max(160, (canvas.parentElement.clientWidth || 600) - 4);
    scale = Math.min(1, room / w, MAX_CANVAS_H / h);
    canvas.width = Math.max(1, Math.round(w * scale));
    canvas.height = Math.max(1, Math.round(h * scale));
    redraw();
}

function toCanvas(p) {
    return [p[0] * scale, p[1] * scale];
}

function redraw() {
    const canvas = el("opt-canvas");
    const ctx = canvas.getContext("2d");
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    ctx.drawImage(orig.image, 0, 0, canvas.width, canvas.height);
    const pts = corners.map(toCanvas);
    const path = () => {
        ctx.beginPath();
        pts.forEach((p, i) => (i ? ctx.lineTo(p[0], p[1]) : ctx.moveTo(p[0], p[1])));
        ctx.closePath();
    };
    // The plate stands out: the photo outside it is dimmed.
    ctx.save();
    ctx.fillStyle = "rgba(0, 0, 0, 0.35)";
    ctx.beginPath();
    ctx.rect(0, 0, canvas.width, canvas.height);
    pts.forEach((p, i) => (i ? ctx.lineTo(p[0], p[1]) : ctx.moveTo(p[0], p[1])));
    ctx.closePath();
    ctx.fill("evenodd");
    ctx.restore();
    ctx.lineJoin = "round";
    for (const [width, colour] of [
        [4, "#000000"],
        [2, "#ffd600"],
    ]) {
        ctx.lineWidth = width;
        ctx.strokeStyle = colour;
        path();
        ctx.stroke();
    }
    // The top edge, thicker: it becomes the top of the working image.
    ctx.lineWidth = 5;
    ctx.strokeStyle = "#e600b4";
    ctx.beginPath();
    ctx.moveTo(pts[0][0], pts[0][1]);
    ctx.lineTo(pts[1][0], pts[1][1]);
    ctx.stroke();
    ctx.font = "bold 13px system-ui, sans-serif";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    pts.forEach((p, i) => {
        ctx.beginPath();
        ctx.arc(p[0], p[1], 10, 0, Math.PI * 2);
        ctx.fillStyle = i === dragging ? "#ffd600" : "#ffffff";
        ctx.fill();
        ctx.lineWidth = 2;
        ctx.strokeStyle = "#000000";
        ctx.stroke();
        ctx.fillStyle = "#000000";
        ctx.fillText(String(i + 1), p[0], p[1] + 0.5);
    });
    schedulePreview();
}

function schedulePreview() {
    if (previewQueued) return;
    previewQueued = true;
    requestAnimationFrame(() => {
        previewQueued = false;
        if (isOpen()) renderPreview();
    });
}

function validity() {
    const [w, h] = photoSize();
    if (!isConvex(corners)) return "The four corners must form a four-sided shape with no crossing sides.";
    if (polygonArea(corners) < 0.01 * w * h) return "The corners enclose too little of the photo.";
    return "";
}

function renderPreview() {
    const [w, h] = photoSize();
    const preview = el("opt-preview");
    const size = el("opt-size");
    const problem = validity();
    el("optimise-proceed").disabled = busy || problem !== "";
    el("opt-message").textContent = problem;
    if (problem) {
        size.textContent = "";
        return;
    }
    const grown = expandCorners(corners, w, h, margin);
    const spec = outputSpec(grown.points, perspective);
    if (!spec) return;
    document.body.dataset.optSize = spec.w + "x" + spec.h;
    size.textContent =
        "Result: " + spec.w + " × " + spec.h + " px" + (perspective ? "" : " (about)") +
        (margin > 0 && grown.applied < margin - 1e-6
            ? "; margin reduced to " + Math.round(grown.applied * 100) + " % where the photo ends"
            : "");
    const ps = Math.min(1, PREVIEW_SIDE / spec.w, PREVIEW_SIDE / spec.h);
    const pw = Math.max(1, Math.round(spec.w * ps));
    const ph = Math.max(1, Math.round(spec.h * ps));
    preview.width = pw;
    preview.height = ph;
    const ctx = preview.getContext("2d");
    const out = ctx.createImageData(pw, ph);
    const { data: sd, scale: ss } = source;
    const sw = sd.width;
    const sh = sd.height;
    const px = sd.data;
    for (let j = 0; j < ph; j++) {
        for (let i = 0; i < pw; i++) {
            const [x, y] = spec.map(i / ps, j / ps);
            const fx = x * ss - 0.5;
            const fy = y * ss - 0.5;
            const o = (j * pw + i) * 4;
            if (fx < -0.5 || fy < -0.5 || fx > sw - 0.5 || fy > sh - 0.5) {
                out.data[o] = out.data[o + 1] = out.data[o + 2] = out.data[o + 3] = 255; // white, as the server
                continue;
            }
            const x0 = Math.max(0, Math.min(sw - 2, Math.floor(fx)));
            const y0 = Math.max(0, Math.min(sh - 2, Math.floor(fy)));
            const tx = Math.max(0, Math.min(1, fx - x0));
            const ty = Math.max(0, Math.min(1, fy - y0));
            const a = (y0 * sw + x0) * 4;
            const b = a + 4;
            const c = a + sw * 4;
            const d = c + 4;
            for (let k = 0; k < 3; k++) {
                const top = px[a + k] * (1 - tx) + px[b + k] * tx;
                const bottom = px[c + k] * (1 - tx) + px[d + k] * tx;
                out.data[o + k] = top * (1 - ty) + bottom * ty;
            }
            out.data[o + 3] = 255;
        }
    }
    ctx.putImageData(out, 0, 0);
}

// --- Handles (Pointer Events: mouse, touch and pen) -------------------------
function pointerPhoto(event) {
    const canvas = el("opt-canvas");
    const rect = canvas.getBoundingClientRect();
    const cx = ((event.clientX - rect.left) * canvas.width) / rect.width;
    const cy = ((event.clientY - rect.top) * canvas.height) / rect.height;
    return { cx, cy, k: canvas.width / rect.width };
}

// The corner a press would grab (index) or -1; the hover cursor asks the same.
function cornerAt(event) {
    const { cx, cy, k } = pointerPhoto(event);
    // A finger needs a larger target than a mouse pointer.
    const reach = (event.pointerType === "mouse" ? 16 : 28) * k;
    let best = -1;
    let bestDist = reach;
    corners.forEach((p, i) => {
        const d = Math.hypot(p[0] * scale - cx, p[1] * scale - cy);
        if (d <= bestDist) {
            best = i;
            bestDist = d;
        }
    });
    return best;
}

function setCursor(cursor) {
    const style = el("opt-canvas").style;
    if (style.cursor !== cursor) style.cursor = cursor;
}

function onPointerDown(event) {
    if (busy || (event.pointerType === "mouse" && event.button !== 0)) return;
    const best = cornerAt(event);
    if (best < 0) return;
    dragging = best;
    setCursor("grabbing");
    el("opt-canvas").setPointerCapture(event.pointerId);
    event.preventDefault();
    redraw();
}

function onPointerMove(event) {
    if (dragging < 0) {
        if (event.pointerType === "mouse") setCursor(!busy && cornerAt(event) >= 0 ? "grab" : "");
        return;
    }
    const { cx, cy } = pointerPhoto(event);
    const [w, h] = photoSize();
    corners[dragging] = [Math.max(0, Math.min(w, cx / scale)), Math.max(0, Math.min(h, cy / scale))];
    redraw();
}

function onPointerEnd() {
    if (dragging < 0) return;
    dragging = -1;
    setCursor("");
    redraw();
}

// Turn the plate a quarter turn: the corners keep their places, but a different
// one becomes "top left", so the result is turned (clockwise: the old left edge
// becomes the top).
function turn(clockwise) {
    if (busy) return;
    corners = clockwise ? [3, 0, 1, 2].map((i) => corners[i]) : [1, 2, 3, 0].map((i) => corners[i]);
    redraw();
}

// --- Proceed / skip ---------------------------------------------------------
// How the server finds the photo: its stored name, or (if the upload failed)
// the photo inline.
async function originalReference() {
    if (orig.isLocal) {
        const stored = await orig.upload;
        if (stored) return { imageSrc: stored, isLocalImage: true, imageData: null };
        return { imageSrc: orig.name || "local_upload.png", isLocalImage: true, imageData: orig.image.src };
    }
    const filePath = new URL(orig.image.src, window.location.href).searchParams.get("file_path");
    return { imageSrc: decodeURIComponent(filePath || "").split("/").pop(), isLocalImage: false, imageData: null };
}

function setBusy(on) {
    busy = on;
    ["optimise-skip", "optimise-proceed", "opt-turn-cw", "opt-turn-ccw", "opt-perspective", "opt-margin", "opt-draft-restore", "opt-draft-discard"].forEach(
        (id) => (el(id).disabled = on),
    );
    el("optimise-proceed").textContent = on ? "Working…" : "Proceed with TLC Analysis";
    if (!on && isOpen()) renderPreview();
}

function toDataUrl(blob) {
    return new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(reader.result);
        reader.onerror = () => reject(new Error("The working image could not be shown."));
        reader.readAsDataURL(blob);
    });
}

function loadImage(src) {
    return new Promise((resolve, reject) => {
        const image = new Image();
        image.onload = () => resolve(image);
        image.onerror = () => reject(new Error("The working image could not be shown."));
        image.src = src;
    });
}

// Ask the server for the working image and start its session. Resolves to
// {token, identified} of that session, or null if nothing was started (busy, or
// another photo was loaded meanwhile). `expectedSha` refuses a different photo.
async function makeWorking(settings, expectedSha) {
    if (busy || !orig) return null;
    const mine = orig;
    setBusy(true);
    el("opt-message").textContent = "";
    try {
        const body = { ...(await originalReference()), imageName: mine.name || "", ...settings };
        const response = await fetch("/optimise-image/", {
            method: "POST",
            headers: { "Content-Type": "application/json", "X-CSRFToken": getCookie("csrftoken") },
            body: JSON.stringify(body),
        });
        const result = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(result.error || "The image could not be optimised.");
        if (expectedSha && result.optimisation.originalSha256 !== expectedSha) {
            throw new Error("These annotations belong to a different image.");
        }
        // Fetched once: its bytes give the image's SHA-256, and the same bytes
        // (as a data URL) are what the page shows.
        const src = "/serve-image/?file_path=" + encodeURIComponent(result.imagePath);
        const bytes = await fetch(src).then((r) => {
            if (!r.ok) throw new Error("The working image could not be loaded.");
            return r.arrayBuffer();
        });
        // A data URL, not a blob URL: the CSP allows data: images only.
        const url = await toDataUrl(new Blob([bytes], { type: "image/png" }));
        const image = await loadImage(url);
        if (orig !== mine) return null; // another image was loaded meanwhile
        closeScreen();
        hasWorking = true;
        mine.sha = result.optimisation.originalSha256;
        const identified = startImageSession(image, {
            name: mine.name,
            label: mine.label,
            // The working image is a stored file for ELN photos too: later
            // requests refer to it by name, never to the photo.
            isLocal: true,
            upload: Promise.resolve(result.imagePath),
            bytes,
            optimisation: result.optimisation,
            keepPlate: keepPlate,
        });
        updateBackButton();
        return { token: state.imageToken, identified };
    } finally {
        setBusy(false);
    }
}

function finish(skip) {
    if (!skip && orig && validity()) return;
    makeWorking({ skip, corners, perspective, margin }).catch((error) => {
        el("opt-message").textContent = error.message || "The image could not be optimised.";
    });
}

// Make the working image again from the loaded photo, as an annotation file
// records it (no screen). Its settings become the ones "Back" shows.
export async function remakeWorkingImage(record) {
    const settings = record.skip
        ? { skip: true, corners: defaultCorners(), perspective: true, margin: 0 }
        : {
              skip: false,
              corners: record.corners.map((p) => p.slice()),
              perspective: record.perspective !== false,
              margin: Number(record.margin) || 0,
          };
    keepPlate = false;
    const session = await makeWorking(settings, record.originalSha256);
    if (session) ({ corners, perspective, margin } = settings);
    return session;
}

// The loaded file is itself the working image: analyse it as it is. There is
// no photo behind it, so there is no way "Back" to optimisation.
export async function useAsWorkingImage(record) {
    if (busy || !orig) return null;
    const mine = orig;
    const bytes = await mine.bytes();
    const reference = await originalReference();
    if (orig !== mine) return null;
    closeScreen();
    hasWorking = false;
    const identified = startImageSession(mine.image, {
        name: mine.name,
        label: mine.label,
        isLocal: true,
        upload: Promise.resolve(reference.imageData ? null : reference.imageSrc),
        bytes,
        optimisation: record,
    });
    updateBackButton();
    return { token: state.imageToken, identified };
}

// --- Back to image optimisation ---------------------------------------------
function updateBackButton() {
    const back = el("opt-back");
    if (back) back.hidden = !(hasWorking && !isOpen());
}

function askBack() {
    el("opt-back-warning").hidden = false;
    el("opt-back-confirm").focus({ preventScroll: true });
}

function goBack() {
    if (!orig) return;
    hasWorking = false;
    keepPlate = true;
    hidePhotoDraft(); // offered when a photo is loaded, not for the work just left
    openScreen(); // with the settings used last
}

export function initOptimise() {
    // The button sits in the top band's actions, before "Change".
    const actions = document.querySelector("#source-summary .source-summary-actions");
    if (actions && !el("opt-back")) {
        const back = document.createElement("button");
        back.type = "button";
        back.id = "opt-back";
        back.className = "source-summary-change";
        back.hidden = true;
        back.textContent = "Back to image optimisation";
        back.title = "Change the plate corners, straightening or margin (clears the annotations).";
        back.addEventListener("click", askBack);
        actions.insertBefore(back, el("source-change"));
    }
    el("opt-back-confirm").addEventListener("click", goBack);
    el("opt-back-cancel").addEventListener("click", () => (el("opt-back-warning").hidden = true));

    const canvas = el("opt-canvas");
    canvas.addEventListener("pointerdown", onPointerDown);
    canvas.addEventListener("pointermove", onPointerMove);
    canvas.addEventListener("pointerup", onPointerEnd);
    canvas.addEventListener("pointercancel", onPointerEnd);
    el("opt-turn-cw").addEventListener("click", () => turn(true));
    el("opt-turn-ccw").addEventListener("click", () => turn(false));
    el("opt-perspective").addEventListener("change", (e) => {
        perspective = e.target.checked;
        schedulePreview();
    });
    el("opt-margin").addEventListener("input", (e) => {
        margin = Number(e.target.value) / 100;
        el("opt-margin-value").textContent = e.target.value + " %";
        schedulePreview();
    });
    el("optimise-skip").addEventListener("click", () => finish(true));
    el("optimise-proceed").addEventListener("click", () => finish(false));
    window.addEventListener("resize", layout);
    // Enter proceeds, unless it is already doing something on a focused control.
    document.addEventListener("keydown", (e) => {
        if (e.key !== "Enter" || !isOpen() || e.defaultPrevented) return;
        if (["BUTTON", "A", "SELECT", "TEXTAREA"].includes(e.target.tagName)) return;
        e.preventDefault();
        finish(false);
    });
}
