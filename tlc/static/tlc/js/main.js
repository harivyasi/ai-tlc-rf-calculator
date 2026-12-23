/*
 * TLC RF Calculator — annotation UI entry point.
 *
 * Wires the declarative `data-action` controls to their handlers, binds canvas
 * interaction, and initialises the page. The behaviour is split across sibling
 * ES modules (state, ui-kit, theme, ui, canvas, annotations, interaction,
 * results, sources); this module owns only the action dispatch table and init.
 *
 * Self-contained: no external libraries.
 */

"use strict";

import { pageUrl, state } from "./state.js";
import { preventDefaults } from "./ui-kit.js";
import { initTheme, toggleTheme } from "./theme.js";
import {
    applyContrast,
    refreshUI,
    resetContrast,
    initToolbarToggle,
    syncMarkerControls,
    toggleHelp,
    toggleImageSource,
    togglePlateDetails,
    updateExportButtons,
} from "./ui.js";
import { commitChange, redoEdit, redrawCanvas, resetCanvas, undoEdit } from "./canvas.js";
import {
    addHorizontalLine,
    addMaxLine,
    addMinLine,
    addSpots,
    addVerticalLine,
    cancelAnnotation,
    disableOtherActions,
    popupOpen,
    setLabelHidden,
    submitAnnotation,
} from "./annotations.js";
import {
    handleDoubleClick,
    handlePointerCancel,
    handlePointerDown,
    handlePointerMove,
    handlePointerUp,
} from "./interaction.js";
import {
    autoDetectLines,
    autoDetectSpots,
    copyRfSummary,
    fillInPlate,
    saveAll,
    saveCSV,
    saveImage,
    sendToEln,
    sendToElnAnyway,
} from "./results.js";
import { MAX_VISUALISATION_CHARS, cleanText } from "./annotation-file.js";
import {
    MOBILE_PHASES,
    STATIONARY_PHASES,
    VISUALISATIONS,
    fillDatalist,
    joinVisualisation,
    rememberEntry,
} from "./plate-fields.js";
import {
    discardDraft,
    discardPhotoDraft,
    handleAnnotationsFile,
    openAnnotations,
    restoreDraft,
    restorePhotoDraft,
    saveAnnotations,
} from "./annotations-io.js";
import { initOptimise } from "./optimise.js";
import { dismissElnHelp, handleLocalImageFile, handleLocalImageUpload, selectImageSource, triggerFileInput } from "./sources.js";

// Maps the `data-action` attribute on a control to its handler. Handlers that
// need the originating button receive the click event; those that take a value
// receive the element's `data-arg`.
const ACTIONS = {
    toggleTheme,
    toggleImageSource,
    toggleHelp,
    selectImageSource,
    dismissElnHelp,
    triggerFileInput,
    addSpots,
    autoDetectLines,
    autoDetectSpots,
    togglePlateDetails,
    resetContrast,
    restoreDraft,
    restorePhotoDraft,
    discardDraft,
    discardPhotoDraft,
    openAnnotations,
    saveAnnotations,
    addMinLine,
    addMaxLine,
    addHorizontalLine,
    addVerticalLine,
    resetCanvas,
    undoEdit,
    redoEdit,
    saveCSV,
    saveImage,
    saveAll,
    copyRfSummary,
    sendToEln,
    sendToElnAnyway,
    fillInPlate,
    submitAnnotation,
    cancelAnnotation,
};

function handleAction(event) {
    const el = event.currentTarget;
    const fn = ACTIONS[el.dataset.action];
    if (!fn) return;
    if (el.dataset.arg !== undefined) {
        fn(el.dataset.arg);
    } else {
        fn(event);
    }
}

// The plate description: text with suggestions (the fixed lists plus the
// user's own recent entries). Typing updates the state at once (the ELN
// reminder and exports read it); leaving the field records the change for undo
// and the draft and asks for fresh Rf values (the summary line includes it).
function initPlateFields() {
    const lists = [
        ["mobile-phase", "mobile-phase-list", "mobilePhase", MOBILE_PHASES],
        ["stationary-phase", "stationary-phase-list", "stationaryPhase", STATIONARY_PHASES],
    ];
    lists.forEach(([id, listId, key, fixed]) => {
        fillDatalist(listId, key, fixed);
        const input = document.getElementById(id);
        if (!input) return;
        input.addEventListener("input", () => {
            state[key] = cleanText(input.value);
        });
        input.addEventListener("change", () => {
            state[key] = cleanText(input.value);
            input.value = state[key];
            rememberEntry(key, state[key], fixed);
            fillDatalist(listId, key, fixed);
            commitChange();
        });
    });

    // Visualisation: methods ticked from the list, plus free text, joined by "; ".
    const box = document.getElementById("visualisation-list");
    const free = document.getElementById("visualisation-free");
    if (!box || !free) return;
    VISUALISATIONS.forEach(({ label, value }) => {
        const row = document.createElement("label");
        row.className = "check-row";
        const input = document.createElement("input");
        input.type = "checkbox";
        input.value = value;
        row.append(input, " " + label);
        box.appendChild(row);
    });
    const read = () => {
        const ticked = Array.from(box.querySelectorAll("input:checked"), (i) => i.value);
        state.visualisation = cleanText(joinVisualisation(ticked, cleanText(free.value)), MAX_VISUALISATION_CHARS);
        const summary = document.getElementById("visualisation-summary");
        if (summary) summary.textContent = state.visualisation || "none";
    };
    fillDatalist("visualisation-recent", "visualisation", []);
    free.addEventListener("input", read);
    const commit = () => {
        read();
        rememberEntry("visualisation", cleanText(free.value));
        fillDatalist("visualisation-recent", "visualisation", []);
        commitChange();
    };
    free.addEventListener("change", commit);
    box.addEventListener("change", commit);
}

function init() {
    state.canvas = document.getElementById("image-canvas");
    state.ctx = state.canvas.getContext("2d");
    state.overlay = document.getElementById("overlay-canvas");

    // Bind all declarative controls (replaces inline onclick handlers).
    document.querySelectorAll("[data-action]").forEach((el) => {
        el.addEventListener("click", handleAction);
    });

    initTheme();
    initToolbarToggle();
    initOptimise();

    // Text size and "full labels" shape the labels on the image: a change
    // repaints it (the Rf values are not affected). Both are remembered.
    const remember = (key, value) => {
        try {
            localStorage.setItem(key, value);
        } catch (err) {
            /* localStorage unavailable */
        }
    };
    const fullLabels = document.getElementById("label-full");
    if (fullLabels) {
        try {
            fullLabels.checked = localStorage.getItem("tlc-label-full") === "1";
        } catch (err) {
            /* localStorage unavailable */
        }
        fullLabels.addEventListener("change", () => {
            remember("tlc-label-full", fullLabels.checked ? "1" : "0");
            redrawCanvas();
        });
    }
    const textScaleInput = document.getElementById("text-scale");
    if (textScaleInput) {
        try {
            const saved = localStorage.getItem("tlc-text-scale");
            if (saved) textScaleInput.value = saved;
        } catch (err) {
            /* localStorage unavailable */
        }
        textScaleInput.addEventListener("input", () => {
            remember("tlc-text-scale", textScaleInput.value);
            redrawCanvas();
        });
    }

    // Spot markers: ring, centre dot and number can each be switched off, one radius for
    // all. They are recorded with the result, so a change is an edit (undo,
    // draft); the radius is committed when the slider is released.
    const circles = document.getElementById("marker-circles");
    const numbers = document.getElementById("marker-numbers");
    const radius = document.getElementById("marker-radius");
    if (circles) {
        circles.addEventListener("change", () => {
            state.markers.circles = circles.checked;
            syncMarkerControls();
            commitChange();
        });
    }
    const dots = document.getElementById("marker-dots");
    if (dots) {
        dots.addEventListener("change", () => {
            state.markers.dots = dots.checked;
            commitChange();
        });
    }
    if (numbers) {
        numbers.addEventListener("change", () => {
            state.markers.numbers = numbers.checked;
            commitChange();
        });
    }
    if (radius) {
        radius.addEventListener("input", () => {
            state.markers.radius = Number(radius.value);
            syncMarkerControls();
            redrawCanvas();
        });
        radius.addEventListener("change", () => commitChange());
    }

    // Contrast: view only (a CSS filter on the displayed image).
    const contrast = document.getElementById("contrast");
    if (contrast) contrast.addEventListener("input", applyContrast);

    initPlateFields();

    // The overlay (lines, markers) follows the size of its container.
    if (window.ResizeObserver) {
        new ResizeObserver(() => redrawCanvas()).observe(document.getElementById("canvas-container"));
    }
    window.addEventListener("resize", redrawCanvas);

    refreshUI();

    const fileInput = document.getElementById("local-image-input");
    if (fileInput) fileInput.addEventListener("change", handleLocalImageUpload);
    const annotationsInput = document.getElementById("annotations-input");
    if (annotationsInput) annotationsInput.addEventListener("change", handleAnnotationsFile);

    const uploadArea = document.querySelector(".upload-area");
    if (uploadArea) {
        ["dragenter", "dragover", "dragleave", "drop"].forEach((evt) =>
            uploadArea.addEventListener(evt, preventDefaults, false)
        );
        ["dragenter", "dragover"].forEach((evt) =>
            uploadArea.addEventListener(evt, () => uploadArea.classList.add("dragover"))
        );
        ["dragleave", "drop"].forEach((evt) =>
            uploadArea.addEventListener(evt, () => uploadArea.classList.remove("dragover"))
        );
        uploadArea.addEventListener("drop", (e) => {
            if (e.dataTransfer.files.length > 0) handleLocalImageFile(e.dataTransfer.files[0]);
        });
    }

    state.canvas.addEventListener("pointerdown", handlePointerDown);
    state.canvas.addEventListener("pointermove", handlePointerMove);
    state.canvas.addEventListener("pointerup", handlePointerUp);
    state.canvas.addEventListener("pointercancel", handlePointerCancel);
    state.canvas.addEventListener("dblclick", handleDoubleClick);

    // Enter in the label popup submits it.
    document.getElementById("line-popup").addEventListener("keydown", (e) => {
        if (e.key === "Enter") {
            e.preventDefault();
            submitAnnotation();
        }
    });

    document.addEventListener("keydown", (e) => {
        if (e.key === "Escape") {
            // Escape closes the help drawer first if it's open (it's a modal).
            const drawer = document.getElementById("help-drawer");
            if (drawer && drawer.classList.contains("open")) {
                drawer.classList.remove("open");
                return;
            }
            disableOtherActions();
            if (popupOpen()) cancelAnnotation(); // a new line stays, unlabelled
            if (state.selectedLabel !== null) {
                state.selectedLabel = null;
                redrawCanvas();
            }
            return;
        }
        // Delete hides the selected label's text (the line and label stay).
        if ((e.key === "Delete" || e.key === "Backspace") && state.selectedLabel !== null) {
            const tag = e.target.tagName;
            if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
            e.preventDefault();
            setLabelHidden(state.selectedLabel, true);
            return;
        }
        // Undo / redo (ignore while typing in the line-label input).
        if (!(e.ctrlKey || e.metaKey) || e.target.tagName === "INPUT") return;
        const key = e.key.toLowerCase();
        if (key === "z" && !e.shiftKey) {
            e.preventDefault();
            undoEdit();
        } else if (key === "y" || (key === "z" && e.shiftKey)) {
            e.preventDefault();
            redoEdit();
        }
    });

    // Default to ELN when a url param is present, otherwise local upload.
    updateExportButtons(); // without ?url= there is no ELN to upload to
    selectImageSource(pageUrl.searchParams.get("url") ? "eln" : "local");
}

if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
} else {
    init();
}
