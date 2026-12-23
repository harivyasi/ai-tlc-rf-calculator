/*
 * Annotation tools: reference/label lines, spots, the line label popup (one
 * label per line, with suggestions), hiding and showing a label, and
 * the active-tool button highlight. Click handlers for placing
 * lines and spots are attached to / detached from the canvas on demand.
 */

"use strict";

import { state } from "./state.js";
import { notify } from "./ui-kit.js";
import { commitChange, pointerCanvas, redrawCanvas } from "./canvas.js";
import { cleanText } from "./annotation-file.js";
import { labelField } from "./labels.js";
import { flashHint, hasMinAndMax } from "./ui.js";
import { fillDatalist, rememberEntry } from "./plate-fields.js";

// --- Line-type predicate (was repeated inline throughout) -----------------
export function isHorizontalLine(line) {
    return line.type === "horizontal" || line.type === "min" || line.type === "max";
}

export function setActiveButton(button) {
    document.querySelectorAll(".lab-btn").forEach((b) => b.classList.remove("active"));
    if (button) button.classList.add("active");
}

export function disableOtherActions() {
    state.addingSpots = false;
    state.placingLine = false;
    state.canvas.removeEventListener("click", drawSpot);
    state.canvas.removeEventListener("click", drawLine);
}

function startLine(type, horizontal, event) {
    disableOtherActions();
    state.lineType = type;
    state.isHorizontal = horizontal;
    state.placingLine = true;
    state.canvas.addEventListener("click", drawLine);
    if (event && event.currentTarget) setActiveButton(event.currentTarget);
}

export function addMinLine(event) { startLine("min", true, event); }
export function addMaxLine(event) { startLine("max", true, event); }
export function addHorizontalLine(event) { startLine("horizontal", true, event); }
export function addVerticalLine(event) { startLine("vertical", false, event); }

export function drawLine(event) {
    const p = pointerCanvas(event);
    const ox = p.x * window.scaleFactor; // original-image coordinates
    const oy = p.y * window.scaleFactor;
    const isRef = state.lineType === "min" || state.lineType === "max";

    // Min/Max are singletons.
    if (isRef && state.lines.some((l) => l.type === state.lineType)) {
        notify('A "' + state.lineType + '" line already exists.', "warning");
        state.canvas.removeEventListener("click", drawLine);
        state.placingLine = false;
        return;
    }

    state.currentLine = state.isHorizontal
        ? { id: Date.now(), type: state.lineType, y: oy, label: "" }
        : { id: Date.now(), type: state.lineType, x: ox, label: "" };
    state.lines.push(state.currentLine);
    state.canvas.removeEventListener("click", drawLine);
    state.placingLine = false;

    if (isRef) {
        commitChange(); // no label popup -> commit the add now
    } else {
        showPopup(event.pageX, event.pageY, state.currentLine, false); // commit on submit/cancel
        redrawCanvas();
    }
}

// The popup labels a new H/V line or edits an existing one: one text field
// (Lane for a V-line, Compound for an H-line) with suggestions, and a switch
// for showing the text on the plate. For an edit, the previous values are kept
// so Cancel can restore them.
function showPopup(x, y, line, editing) {
    const popup = document.getElementById("line-popup");
    const input = document.getElementById("line-label");
    state.currentLine = line;
    state.popupEdit = editing ? { label: line.label || "", hidden: !!line.labelHidden } : null;

    const { name, field, fixed } = labelField(line);
    fillDatalist("line-label-list", field, fixed);
    input.value = line.label || "";
    input.placeholder = name + " (optional)";
    document.getElementById("line-label-name").textContent = name;
    document.getElementById("line-label-show").checked = !line.labelHidden;
    document.getElementById("line-popup-title").textContent =
        (editing ? "Edit " : "Label ") + (line.type === "vertical" ? "lane (V-Line)" : "compound (H-Line)");

    popup.style.left = x + "px";
    popup.style.top = y + "px";
    popup.style.display = "block";
    setTimeout(() => input.focus(), 50);
}

export function hidePopup() {
    const popup = document.getElementById("line-popup");
    if (popup) popup.style.display = "none";
    const input = document.getElementById("line-label");
    if (input) input.value = "";
    state.currentLine = null;
    state.popupEdit = null;
}

export function popupOpen() {
    const popup = document.getElementById("line-popup");
    return !!popup && popup.style.display === "block";
}

export function submitAnnotation() {
    const line = state.currentLine;
    if (line) {
        const { field, fixed } = labelField(line);
        line.label = cleanText(document.getElementById("line-label").value);
        line.labelHidden = !document.getElementById("line-label-show").checked;
        rememberEntry(field, line.label, fixed);
    }
    const edit = state.popupEdit;
    const changed = !edit || !line || edit.label !== line.label || edit.hidden !== line.labelHidden;
    hidePopup();
    if (changed) commitChange(); // a new line, or a changed label
    else redrawCanvas();
}

export function cancelAnnotation() {
    const edit = state.popupEdit;
    hidePopup();
    if (edit) {
        redrawCanvas(); // editing: nothing was changed
    } else {
        commitChange(); // new line: keep it unlabelled, but record it for undo
    }
}

// Reopen the popup for an existing H/V line (the pencil icon beside it).
export function editLine(id, x, y) {
    const line = state.lines.find((l) => l.id === id);
    if (!line || line.type === "min" || line.type === "max") return;
    disableOtherActions();
    showPopup(x, y, line, true);
}

export function deleteLine(id) {
    const index = state.lines.findIndex((l) => l.id === id);
    if (index === -1) return;
    if (state.lines[index].deleteIcon) state.lines[index].deleteIcon.remove();
    // If the annotation popup is open for this line, close it too.
    if (state.currentLine && state.currentLine.id === id) hidePopup();
    if (state.selectedLabel === id) state.selectedLabel = null;
    state.lines.splice(index, 1);
    commitChange();
}

// Hide or show a line's label text on the plate. The line and its label stay
// (table and CSV are unaffected); the edit popup has the switch to show it again.
export function setLabelHidden(id, hidden) {
    const line = state.lines.find((l) => l.id === id);
    if (!line || !!line.labelHidden === hidden) return;
    line.labelHidden = hidden;
    if (hidden && state.selectedLabel === id) state.selectedLabel = null;
    commitChange();
}

export function deleteSpot(id) {
    state.spots = state.spots.filter((s) => s.id !== id);
    commitChange();
}

export function addSpots(event) {
    disableOtherActions();
    state.addingSpots = true;
    state.canvas.addEventListener("click", drawSpot);
    if (event && event.currentTarget) setActiveButton(event.currentTarget);
}

// `box` ({w, h}, working-image px) is the detected box of a model candidate; the
// server uses its size to judge how near a label line must be. Manual spots
// have none.
export function addSpot(origX, origY, auto = false, box = null) {
    // A double click must not place two spots by hand. Detection candidates
    // are screened by their box size instead (results.js, newCandidates), so
    // that close but distinct spots are both kept.
    if (!auto) {
        const duplicate = state.spots.some(
            (s) => Math.abs(s.x - origX) < 12 * window.scaleFactor &&
                   Math.abs(s.y - origY) < 12 * window.scaleFactor
        );
        if (duplicate) return false;
    }
    // `auto` marks spots proposed by Detect Spots (model candidates, as opposed
    // to spots placed by hand). This is a plain mutator — callers commit at the
    // gesture boundary (a single history entry per click / per detection batch).
    const spot = { id: Date.now() + state.spotSeq++, x: origX, y: origY, auto };
    if (box && box.w > 0 && box.h > 0) Object.assign(spot, { w: box.w, h: box.h });
    state.spots.push(spot);
    return true;
}

export function drawSpot(event) {
    if (!state.addingSpots || state.isDragging || state.justDragged) return;
    const p = pointerCanvas(event);
    const ox = p.x * window.scaleFactor;
    const oy = p.y * window.scaleFactor;
    if (hasMinAndMax()) {
        const ys = state.lines.filter((l) => l.type === "min" || l.type === "max").map((l) => l.y);
        if (oy < Math.min(...ys) || oy > Math.max(...ys)) {
            flashHint("Spots must lie between the Min and Max lines.");
            return;
        }
    }
    if (!addSpot(ox, oy)) {
        notify("Spot already exists here.", "warning");
        return;
    }
    commitChange();
}
