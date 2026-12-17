/*
 * The image and its marks. Two stacked canvases inside #canvas-container:
 *
 *  - #image-canvas holds the working image only (so the contrast filter, which
 *    is a CSS filter on this canvas, changes how the plate looks and nothing
 *    else);
 *  - #overlay-canvas draws the lines, spot markers and labels in screen (CSS)
 *    px, over the image and over a margin around it. Drawing in screen px is
 *    what keeps lines the same thickness whatever the image size or zoom, and
 *    lets a line run out into the margin, where its edit/delete buttons sit,
 *    never over the image.
 *
 * Also: mapping pointer events to coordinates, undo/redo and reset.
 */

"use strict";

import { state } from "./state.js";
import { notify } from "./ui-kit.js";
import {
    refreshUI,
    resetContrast,
    syncMarkerControls,
    syncPlateInfo,
    textScale,
} from "./ui.js";
import { deleteLine, editLine, isHorizontalLine, setActiveButton, setLabelHidden } from "./annotations.js";
import { labelOffset, labelShown, staggerRows } from "./labels.js";
import { deleteDraft, saveDraft } from "./drafts.js";
import { commitHistory, redoHistory, resetHistory, undoHistory } from "./history.js";
import { DOT_RADIUS_PX, defaultRadius, markerLayout, spotParts } from "./markers.js";
import { clearResults, scheduleCalculation } from "./results.js";

// The margin around the image, in screen px (it matches the container's
// padding in app.css): lines run out into it, their buttons sit in it.
export const MARGIN_PX = 40;
const ICON_NEAR = 11; // centre of the first button, from the image edge
const ICON_FAR = 31; // centre of the second (edit) button

// Line widths on screen, in px: constant whatever the image size or zoom.
const LINE_PX = 1.25;
const HALO_PX = 3.25;

export function fitAndDraw(img) {
    const maxHeight = 500;
    const naturalW = img.naturalWidth || img.width;
    const naturalH = img.naturalHeight || img.height;
    let dispW = naturalW;
    let dispH = naturalH;
    if (naturalH > maxHeight) {
        dispW = Math.round((maxHeight * naturalW) / naturalH);
        dispH = maxHeight;
    }
    state.canvas.width = dispW;
    state.canvas.height = dispH;
    window.scaleFactor = naturalH / dispH;
    redrawCanvas();
    document.body.dataset.imageReady = "1"; // readiness signal (used by tests)
}

// Colours per line type, as on the saved image (tlc/results.py). Min and Max
// are yellow and magenta on a dark outline: they differ from each other and
// show on white, dark and green fluorescent plates alike (a green baseline
// nearly vanished on F254 plates under UV). `icon` colours the delete cross,
// which sits on a white button where yellow does not read.
const LINE_STYLES = {
    min: { color: "#ffd600", halo: "#202020", icon: "#9a7b00" }, // baseline / origin
    max: { color: "#e600b4", halo: "#202020", icon: "#e600b4" }, // solvent front
    horizontal: { color: "#000000", halo: "#ffffff", icon: "#000000" }, // compound; purple read as grey
    vertical: { color: "#1565c0", halo: null, icon: "#1565c0" }, // lane
};

function lineStyle(line) {
    return LINE_STYLES[line.type] || LINE_STYLES.max;
}

// Label size on the canvas, by the saved image's rule (tlc/results.py,
// draw_annotations: Hershey scale 0.55 * s with s = max(1, min(h, w) / 1000);
// its capitals are ~20 px tall per unit scale, a sans-serif em of ~28 px), so
// the preview and the saved image look alike. Converted from image px to canvas
// px, and never below MIN_LABEL_PX, which stays readable on a 500 px canvas.
const MIN_LABEL_PX = 11;

export function plateFontPx(width, height, scaleFactor) {
    const s = Math.max(1, Math.min(width, height) / 1000);
    return Math.max(MIN_LABEL_PX, (0.55 * 28 * s) / (scaleFactor || 1));
}

// How a line is captioned: Min/Max as on the saved image, marked while they
// are only an estimate; markers by their one label (unless it is hidden).
function lineCaption(line) {
    if (line.type === "min" || line.type === "max") {
        const name = line.type === "min" ? "Min" : "Max";
        return line.estimated ? name + " (estimate)" : name;
    }
    return labelShown(line) ? line.label : "";
}

const LABEL_GAP_PX = 5; // between a V-line and its label, and between staggered labels

// Default rows of the V-line labels (so neighbours do not overlap), by line id.
// A label the user has moved keeps its default row, so moving one does not
// shift the others. Same rule as the saved image.
function labelRows(ctx, m) {
    const lanes = state.lines.filter((l) => l.type === "vertical" && labelShown(l));
    const items = lanes.map((l) => ({
        left: m.left + l.x * m.kx + LABEL_GAP_PX,
        width: ctx.measureText(l.label).width,
    }));
    const rows = staggerRows(items, LABEL_GAP_PX);
    return new Map(lanes.map((l, i) => [l.id, rows[i]]));
}

// Where the image sits in the container (screen px, relative to it) and how
// many screen px one image px is.
export function viewMetrics() {
    const canvas = state.canvas;
    const natW = state.image.naturalWidth || canvas.width;
    const natH = state.image.naturalHeight || canvas.height;
    const w = canvas.clientWidth;
    const h = canvas.clientHeight;
    return {
        left: canvas.offsetLeft + canvas.clientLeft,
        top: canvas.offsetTop + canvas.clientTop,
        w,
        h,
        kx: w / natW,
        ky: h / natH,
    };
}

function sizeOverlay() {
    const container = document.getElementById("canvas-container");
    const overlay = state.overlay;
    const dpr = window.devicePixelRatio || 1;
    const w = container.clientWidth;
    const h = container.clientHeight;
    if (overlay.width !== Math.round(w * dpr) || overlay.height !== Math.round(h * dpr)) {
        overlay.width = Math.round(w * dpr);
        overlay.height = Math.round(h * dpr);
        overlay.style.width = w + "px";
        overlay.style.height = h + "px";
    }
    const ctx = overlay.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    return ctx;
}

// Text with a contrasting outline, readable on any plate.
function outlinedText(ctx, text, x, y, fill, outline, outlinePx) {
    ctx.save();
    ctx.lineJoin = "round";
    ctx.strokeStyle = outline;
    ctx.lineWidth = outlinePx;
    ctx.strokeText(text, x, y);
    ctx.fillStyle = fill;
    ctx.fillText(text, x, y);
    ctx.restore();
}

export function redrawCanvas() {
    const canvas = state.canvas;
    if (!state.overlay || !state.image || !state.image.naturalWidth) return;
    canvas.getContext("2d").drawImage(state.image, 0, 0, canvas.width, canvas.height);

    const ctx = sizeOverlay();
    const m = viewMetrics();
    const dsx = canvas.width ? m.w / canvas.width : 1; // CSS shrink of the bitmap
    const fontPx = plateFontPx(state.image.naturalWidth, state.image.naturalHeight, window.scaleFactor) * dsx * textScale();
    ctx.font = Math.round(fontPx) + "px sans-serif";

    // Lines run across the image and out into the margin; each type has its own
    // colour so Min and Max are told apart. An estimated Min or Max (Suggest
    // Lines found only the other) is dashed until it is moved.
    const rows = labelRows(ctx, m);
    const rowGap = fontPx * 1.25;
    state.labelBoxes = [];
    state.lines.forEach((line) => {
        const { color, halo } = lineStyle(line);
        const caption = lineCaption(line);
        let from, to, at;
        if (isHorizontalLine(line)) {
            const y = m.top + line.y * m.ky;
            [from, to, at] = [[m.left - MARGIN_PX, y], [m.left + m.w + MARGIN_PX, y], [m.left + 8, y - 5]];
        } else {
            // Label at the bottom (the buttons sit at the top end).
            const x = m.left + line.x * m.kx;
            const up = (rows.get(line.id) || 0) * rowGap;
            [from, to, at] = [
                [x, m.top - MARGIN_PX],
                [x, m.top + m.h + MARGIN_PX],
                [x + LABEL_GAP_PX, m.top + m.h - 6 - up],
            ];
        }
        if (line.type === "horizontal" || line.type === "vertical") {
            // The user's offset (image px) moves the label from its default place.
            const o = labelOffset(line);
            at = [at[0] + o.dx * m.kx, at[1] + o.dy * m.ky];
        }
        const stroke = (style, width, dash) => {
            ctx.save();
            ctx.strokeStyle = style;
            ctx.lineWidth = width;
            ctx.setLineDash(dash);
            ctx.beginPath();
            ctx.moveTo(...from);
            ctx.lineTo(...to);
            ctx.stroke();
            ctx.restore();
        };
        const dash = line.estimated ? [8, 6] : [];
        if (halo) stroke(halo, HALO_PX, dash);
        stroke(color, LINE_PX, dash);
        if (caption) {
            outlinedText(ctx, caption, at[0], at[1], color, halo || "rgba(255,255,255,0.85)", Math.max(3, fontPx / 5));
            if (line.type === "horizontal" || line.type === "vertical") {
                const box = { line, x: at[0], y: at[1] - fontPx, w: ctx.measureText(caption).width, h: fontPx * 1.25 };
                state.labelBoxes.push(box);
                if (state.selectedLabel === line.id) drawSelection(ctx, box);
            }
        }
    });

    drawSpots(ctx, m, fontPx);
    placeLineButtons(m);
    refreshUI();
}

// A dashed frame round the selected label.
function drawSelection(ctx, box) {
    ctx.save();
    ctx.strokeStyle = "#2f6fed";
    ctx.lineWidth = 1;
    ctx.setLineDash([4, 3]);
    ctx.strokeRect(box.x - 3, box.y - 2, box.w + 6, box.h + 2);
    ctx.restore();
}

// Each spot: a ring (optional, collapses to nothing when unreadable or when it
// would reach another spot's centre) with a dot at the exact centre, and the
// spot's number from the latest rows. Same rules as the saved image.
function drawSpots(ctx, m, fontPx) {
    const radius = state.markers.radius ?? defaultRadius(state.image.naturalWidth, state.image.naturalHeight);
    const layout = markerLayout(
        state.spots,
        radius,
        Math.min(state.image.naturalWidth, state.image.naturalHeight),
    );
    const full = document.getElementById("label-full");
    const fullLabels = !!(full && full.checked);
    const hl = state.highlightedSpot;
    state.spots.forEach((spot, i) => {
        const cx = m.left + spot.x * m.kx;
        const cy = m.top + spot.y * m.ky;
        const parts = spotParts(layout[i], state.markers);
        const ringR = parts.ring ? radius * m.kx : 0;
        if (ringR) {
            ctx.save();
            ctx.lineWidth = HALO_PX;
            ctx.strokeStyle = "#202020";
            ctx.beginPath();
            ctx.arc(cx, cy, ringR, 0, 2 * Math.PI);
            ctx.stroke();
            ctx.lineWidth = LINE_PX + 0.25;
            ctx.strokeStyle = "#ff9f1a";
            ctx.stroke();
            ctx.restore();
        }
        if (parts.dot) {
            ctx.save();
            ctx.beginPath();
            ctx.arc(cx, cy, DOT_RADIUS_PX, 0, 2 * Math.PI);
            ctx.fillStyle = "#ff9f1a";
            ctx.fill();
            ctx.lineWidth = 1;
            ctx.strokeStyle = "#202020";
            ctx.stroke();
            ctx.restore();
        }

        if (hl && Math.abs(hl.x - spot.x) < 2 && Math.abs(hl.y - spot.y) < 2) {
            ctx.save();
            ctx.strokeStyle = "#2f6fed";
            ctx.lineWidth = 3;
            ctx.beginPath();
            ctx.arc(cx, cy, Math.max(ringR, DOT_RADIUS_PX * 2) + 5, 0, 2 * Math.PI);
            ctx.stroke();
            ctx.restore();
        }

        const row = state.rowOfSpot.get(spot.id);
        if (row && state.markers.numbers) {
            const x = cx + Math.max(ringR, DOT_RADIUS_PX) + 4;
            let y = cy - Math.max(ringR, DOT_RADIUS_PX) * 0.5;
            ctx.save();
            ctx.font = "bold " + Math.round(fontPx * 1.2) + "px sans-serif";
            outlinedText(ctx, String(row.n), x, y, "#ff9f1a", "#202020", 3);
            ctx.restore();
            if (fullLabels) {
                const details = ["Rf " + Number(row.rf).toFixed(2), row.compound, row.lane].filter(Boolean);
                details.forEach((text) => {
                    y += fontPx * 1.1;
                    outlinedText(ctx, text, x, y, "#ffffff", "#202020", 3);
                });
            }
        }
    });
}

// The edit/delete buttons of every line: in the margin, at the line's end (a
// horizontal line's at its right end, a vertical line's at its top end), so
// they never cover the image.
function placeLineButtons(m) {
    document.querySelectorAll(".delete-icon").forEach((el) => el.remove());
    const canvas = state.canvas;
    const right = canvas.offsetLeft + canvas.offsetWidth;
    const top = canvas.offsetTop;
    state.lines.forEach((line) => {
        const color = lineStyle(line).icon;
        const selected = state.labelBoxes.find((b) => b.line === line && state.selectedLabel === line.id);
        if (selected) addHideLabelIcon(line, selected);
        const editable = line.type === "horizontal" || line.type === "vertical";
        if (isHorizontalLine(line)) {
            const y = m.top + line.y * m.ky;
            addDeleteIcon(line, right + ICON_NEAR, y, color);
            if (editable) addEditIcon(line, right + ICON_FAR, y);
        } else {
            const x = m.left + line.x * m.kx;
            addDeleteIcon(line, x, top - ICON_NEAR, color);
            if (editable) addEditIcon(line, x, top - ICON_FAR);
        }
    });
}

export function addDeleteIcon(line, x, y, color) {
    const icon = document.createElement("span");
    icon.className = "delete-icon";
    icon.innerHTML = "&times;";
    icon.style.left = x + "px";
    icon.style.top = y + "px";
    icon.title = "Delete this line";
    if (color) {
        icon.style.color = color;
        icon.style.borderColor = color;
    }
    icon.onclick = () => deleteLine(line.id);
    document.getElementById("canvas-container").appendChild(icon);
    line.deleteIcon = icon;
}

// The small cross on the selected label: hides its text (the line and the
// label value stay; the edit popup shows it again).
function addHideLabelIcon(line, box) {
    const icon = document.createElement("span");
    icon.className = "delete-icon label-hide-icon";
    icon.innerHTML = "&times;";
    icon.style.left = box.x + box.w + 11 + "px";
    icon.style.top = box.y + "px";
    icon.title = "Hide this label text";
    icon.setAttribute("role", "button");
    icon.setAttribute("aria-label", "Hide label text");
    icon.onclick = (e) => {
        e.stopPropagation();
        setLabelHidden(line.id, true);
    };
    document.getElementById("canvas-container").appendChild(icon);
}

// Pencil next to an H/V line's cross: reopens its label popup.
function addEditIcon(line, x, y) {
    const icon = document.createElement("span");
    // Shares .delete-icon so redrawCanvas removes and repositions it too.
    icon.className = "delete-icon edit-icon";
    icon.textContent = "✎";
    icon.title = "Edit label";
    icon.setAttribute("role", "button");
    icon.setAttribute("aria-label", "Edit label");
    icon.style.left = x + "px";
    icon.style.top = y + "px";
    icon.onclick = (e) => {
        const r = icon.getBoundingClientRect();
        editLine(line.id, r.left + window.scrollX + 12, r.bottom + window.scrollY + 4);
        e.stopPropagation();
    };
    document.getElementById("canvas-container").appendChild(icon);
}

// Where a pointer is, in overlay px (the labels' space), and the label there.
export function labelAt(e) {
    const rect = state.overlay.getBoundingClientRect();
    const x = e.clientX - rect.left;
    const y = e.clientY - rect.top;
    const slack = 3; // a little hit room round the text
    // The last drawn is on top.
    for (let i = state.labelBoxes.length - 1; i >= 0; i--) {
        const b = state.labelBoxes[i];
        if (x >= b.x - slack && x <= b.x + b.w + slack && y >= b.y - slack && y <= b.y + b.h + slack) {
            return { box: b, x, y };
        }
    }
    return null;
}

// Map a pointer event to canvas *bitmap* coordinates. Using the rendered rect
// (not event.offsetX) keeps clicks aligned with the image even when the canvas
// is CSS-scaled by max-width -- the cause of the fresh-load misalignment. The
// content box is used, so the canvas border does not shift the mapping.
export function pointerCanvas(e) {
    const canvas = state.canvas;
    const rect = canvas.getBoundingClientRect();
    const sx = canvas.clientWidth ? canvas.width / canvas.clientWidth : 1;
    const sy = canvas.clientHeight ? canvas.height / canvas.clientHeight : 1;
    return { x: (e.clientX - rect.left - canvas.clientLeft) * sx, y: (e.clientY - rect.top - canvas.clientTop) * sy };
}

// Marker settings for a newly loaded image: the default ring radius for its
// size (the ring and number switches stay as the user left them).
export function resetMarkers(image) {
    state.markers.radius = defaultRadius(image.naturalWidth, image.naturalHeight);
}

// Switch the analysis to a newly loaded working image: nothing from the image
// before stays (marks, rows, history, contrast); the plate description goes
// too unless `keepPlate` (another photo may be another plate).
export function resetForNewImage(image, { keepPlate = false } = {}) {
    state.image = image;
    state.lines = [];
    state.spots = [];
    state.selectedLabel = null;
    state.highlightedSpot = null;
    if (!keepPlate) {
        state.mobilePhase = "";
        state.stationaryPhase = "";
        state.visualisation = "";
    }
    document.querySelectorAll(".delete-icon").forEach((el) => el.remove());
    resetMarkers(image);
    syncPlateInfo();
    syncMarkerControls();
    resetContrast();
    clearResults();
    fitAndDraw(image);
    resetHistory(); // fresh image = undo baseline
}

export function resetCanvas() {
    state.selectedLabel = null;
    state.lines = [];
    state.spots = [];
    state.highlightedSpot = null;
    document.querySelectorAll(".delete-icon").forEach((el) => el.remove());
    clearResults();
    setActiveButton(null);
    // The plate description stays: Reset clears the marks and results, not
    // what the plate was run in.
    resetHistory(); // clean slate becomes the undo baseline
    deleteDraft(); // the draft goes with the annotations
    redrawCanvas();
    notify("Canvas reset.", "info");
}

// --- Edit commit + undo/redo ----------------------------------------------
// Shared tail for any annotation-state change: save the draft, ask for new Rf
// values (a moment later, so a drag or typing is one request) and repaint.
// This is the one place the "single funnel" lives.
function afterAnnotationChange() {
    saveDraft();
    scheduleCalculation();
    redrawCanvas();
}

// Record a completed edit for undo/redo, then run the shared tail.
export function commitChange() {
    commitHistory();
    afterAnnotationChange();
}

function afterHistoryChange() {
    state.highlightedSpot = null; // may point at a spot that no longer exists
    syncPlateInfo();
    syncMarkerControls();
    afterAnnotationChange();
}

export function undoEdit() {
    if (undoHistory()) afterHistoryChange();
}

export function redoEdit() {
    if (redoHistory()) afterHistoryChange();
}
