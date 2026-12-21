/*
 * Contextual UI state: the collapsible top band (image source, plate fields),
 * the help drawer, the hint bar, the enabled/disabled state of the tools and
 * export buttons, the marker and contrast controls.
 *
 * Reads state and the DOM only -- no canvas imports, so it sits below canvas.js
 * in the dependency graph.
 */

"use strict";

import { elnUrl, state } from "./state.js";
import { canRedo, canUndo } from "./history.js";
import { radiusRange } from "./markers.js";
import { splitVisualisation } from "./plate-fields.js";

// Annotation text-size multiplier from the toolbar input, as a fraction
// (100% -> 1.0), clamped to [0.1, 5.0] to match the server-side clamp.
export function textScale() {
    const el = document.getElementById("text-scale");
    const pct = Number(el ? el.value : 100);
    // Empty / invalid / non-positive (e.g. a cleared field) -> default 100%.
    if (!Number.isFinite(pct) || pct <= 0) return 1;
    return Math.max(0.1, Math.min(5, pct / 100));
}

export function hasImage() {
    const img = state.image;
    return img && img.src && (img.complete ? img.naturalWidth > 0 : true);
}

export function toggleImageSource() {
    const body = document.getElementById("source-body");
    const change = document.getElementById("source-change");
    const collapsed = body.classList.toggle("hidden");
    if (change) change.setAttribute("aria-expanded", String(!collapsed));
}

export function collapseImageSource(name) {
    document.getElementById("source-body").classList.add("hidden");
    document.getElementById("source-summary").classList.add("shown");
    const change = document.getElementById("source-change");
    if (change) change.setAttribute("aria-expanded", "false");
    document.getElementById("source-name").textContent = name;
}

// The plate description row of the top band can be folded away, to give the
// image the room.
export function togglePlateDetails() {
    const info = document.getElementById("plate-info");
    const toggle = document.getElementById("plate-toggle");
    const folded = info.classList.toggle("folded");
    if (toggle) toggle.setAttribute("aria-expanded", String(!folded));
}

export function toggleHelp() {
    document.getElementById("help-drawer").classList.toggle("open");
}

// Why there are no Rf values yet, as a short hint for the table; "" when the
// plate is ready to be calculated.
export function readinessHint() {
    if (!hasImage()) return "Load an image";
    if (!hasMinAndMax()) return "Place Min and Max";
    if (state.spots.length === 0) return "Add spots";
    return "";
}

let hintTimer = null;

// Say something short in the hint bar for a few seconds (the next ordinary
// hint update replaces it sooner).
export function flashHint(text, ms = 4000) {
    const hint = document.getElementById("hint");
    if (!hint) return;
    clearTimeout(hintTimer);
    hint.textContent = text;
    hint.classList.add("show");
    hintTimer = setTimeout(updateHint, ms);
}

// Phones: the toolbar starts folded so the plate is in view; the toggle opens
// it (remembered). On wider screens the toggle is hidden and the toolbar open.
export function initToolbarToggle() {
    const toggle = document.getElementById("toolbar-toggle");
    const toolbar = document.getElementById("toolbar");
    if (!toggle || !toolbar) return;
    const show = (open) => {
        toolbar.classList.toggle("tools-collapsed", !open);
        toggle.setAttribute("aria-expanded", String(open));
    };
    try {
        show(localStorage.getItem("tlc-tools-open") === "1");
    } catch (err) {
        /* localStorage unavailable: stay folded */
    }
    toggle.addEventListener("click", () => {
        const open = toolbar.classList.contains("tools-collapsed");
        show(open);
        try {
            localStorage.setItem("tlc-tools-open", open ? "1" : "0");
        } catch (err) {
            /* localStorage unavailable */
        }
    });
}

export function updateHint() {
    hintTimer = null;
    const hint = document.getElementById("hint");
    if (!hint) return;
    let msg = "";
    if (!hasImage()) {
        msg = "";
    } else if (!hasMinAndMax()) {
        msg = "Start with Suggest Lines to place Min and Max (or place them yourself).";
    } else if (estimatedLine()) {
        const which = estimatedLine().type === "min" ? "Min (baseline)" : "Max (solvent front)";
        msg = which + " is an estimate (dashed): drag it onto the plate's line.";
    } else if (state.spots.length === 0) {
        msg = "Now click Suggest Spots — it searches between Min and Max (or Add Spots to place them yourself).";
    } else {
        // Always some text once an image is loaded: a hint that comes and goes
        // would shift the image under the user's finger.
        msg = "Rf values update by themselves as you change the marks.";
    }
    hint.textContent = msg;
    hint.classList.toggle("show", msg !== "");
}

// A Min or Max line Suggest Lines guessed (only the other was found), until
// the user moves it.
export function estimatedLine() {
    return state.lines.find((l) => l.estimated) || null;
}

export function hasMinAndMax() {
    return state.lines.some((l) => l.type === "min") && state.lines.some((l) => l.type === "max");
}

// Min and Max are singletons that are moved by dragging, so their buttons
// disappear once the line exists and return if it is deleted or undone.
export function updateReferenceButtons() {
    for (const type of ["min", "max"]) {
        const btn = document.getElementById(type + "-line-btn");
        if (btn) btn.hidden = state.lines.some((l) => l.type === type);
    }
}

// Suggest Lines needs only an image; Suggest Spots also needs Min and Max,
// because spot inference is restricted to the band between them.
export function updateDetectEnabled() {
    const lines = document.getElementById("detect-lines-btn");
    if (lines) lines.disabled = !hasImage();
    const spots = document.getElementById("detect-spots-btn");
    if (spots) spots.disabled = !(hasImage() && hasMinAndMax());
}

// Whether anything has been marked: going back to optimise the image would
// clear it (the marks are coordinates on the working image).
export function hasAnnotations() {
    return state.spots.length > 0 || state.lines.length > 0;
}

// Export needs something to export: Min, Max and a spot. The files are rendered
// from the current marks when asked for, so there is nothing "stale" to guard.
export function updateExportEnabled() {
    const disabled = !(hasImage() && readinessHint() === "");
    document.querySelectorAll("#export-row .lab-btn").forEach((b) => {
        b.disabled = disabled;
    });
}

// "Send to ELN" only makes sense with an ELN link (?url=); without one only
// the download buttons are shown.
export function updateExportButtons() {
    document.querySelectorAll("#export-row .export-eln").forEach((b) => {
        b.classList.toggle("hidden", !elnUrl);
    });
}

// Show the plate description held in state (after undo, a draft or a file).
export function syncPlateInfo() {
    const set = (id, value) => {
        const el = document.getElementById(id);
        if (el) el.value = value;
    };
    set("mobile-phase", state.mobilePhase);
    set("stationary-phase", state.stationaryPhase);
    const { values, free } = splitVisualisation(state.visualisation);
    document.querySelectorAll("#visualisation-list input[type=checkbox]").forEach((box) => {
        box.checked = values.includes(box.value);
    });
    set("visualisation-free", free);
    const summary = document.getElementById("visualisation-summary");
    if (summary) summary.textContent = state.visualisation || "none";
}

// Show the marker settings held in state, with the radius range of this image.
export function syncMarkerControls() {
    const circles = document.getElementById("marker-circles");
    const numbers = document.getElementById("marker-numbers");
    if (circles) circles.checked = state.markers.circles;
    const dots = document.getElementById("marker-dots");
    if (dots) dots.checked = state.markers.dots;
    if (numbers) numbers.checked = state.markers.numbers;
    const slider = document.getElementById("marker-radius");
    if (slider && state.image && state.image.naturalWidth) {
        const { min, max } = radiusRange(state.image.naturalWidth, state.image.naturalHeight);
        slider.min = String(min);
        slider.max = String(max);
        if (state.markers.radius !== null) slider.value = String(state.markers.radius);
    }
    const value = document.getElementById("marker-radius-value");
    if (value) value.textContent = state.markers.radius === null ? "" : state.markers.radius + " px";
    if (slider) slider.disabled = !state.markers.circles;
}

// Contrast: a way to see faint spots. A CSS filter on the displayed image
// only -- the image that is measured, detected or saved is not touched.
export function applyContrast() {
    const slider = document.getElementById("contrast");
    const canvas = state.canvas;
    if (!slider || !canvas) return;
    const percent = Number(slider.value) || 100;
    canvas.style.filter = percent === 100 ? "" : "contrast(" + percent / 100 + ")";
    const value = document.getElementById("contrast-value");
    if (value) value.textContent = percent + "%";
}

export function resetContrast() {
    const slider = document.getElementById("contrast");
    if (slider) slider.value = "100";
    applyContrast();
}

function refreshUndoRedo() {
    const undo = document.getElementById("undo-btn");
    const redo = document.getElementById("redo-btn");
    if (undo) undo.disabled = !canUndo();
    if (redo) redo.disabled = !canRedo();
}

// Refresh contextual UI after any annotation change.
export function refreshUI() {
    updateHint();
    updateDetectEnabled();
    updateReferenceButtons();
    updateExportEnabled();
    refreshUndoRedo();
}
