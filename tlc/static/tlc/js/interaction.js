/*
 * Canvas pointer interaction: dragging spots and lines, and deleting a spot. Uses Pointer Events so mouse, touch, and pen
 * all work through one code path; the canvas sets `touch-action: none` so touch
 * drags aren't stolen by the browser's scroll/zoom gestures.
 */

"use strict";

import { state } from "./state.js";
import { notify } from "./ui-kit.js";
import { clamp } from "./geometry.js";
import { commitChange, labelAt, pointerCanvas, redrawCanvas, viewMetrics } from "./canvas.js";
import { deleteSpot, editLine, isHorizontalLine } from "./annotations.js";
import { labelOffset } from "./labels.js";

// Tap/drag tracking (module-local; not shared state).
let downX = 0;
let downY = 0;
let downActive = false; // a pointer is currently pressed
let downMoved = false; // it has moved far enough to count as a drag
let lastTap = null; // {t, x, y} of the previous touch tap (for double-tap delete)
const TAP_MOVE_PX = 8; // touch: movement below this is a tap, not a drag
const MOUSE_TAP_MOVE_PX = 4; // the same for a mouse
const DOUBLE_TAP_MS = 300;
let downThreshold = TAP_MOVE_PX; // the threshold of the pointer that is pressed

function captureCanvas(e) {
    try {
        state.canvas.setPointerCapture(e.pointerId);
    } catch (err) {
        /* synthetic/untrusted events have no real pointerId — drag still works */
    }
}

function releaseCanvas(e) {
    try {
        if (state.canvas.hasPointerCapture(e.pointerId)) {
            state.canvas.releasePointerCapture(e.pointerId);
        }
    } catch (err) {
        /* ignore */
    }
}

// Delete the spot under a display-coordinate point, if any. Returns true if one
// was removed. Shared by mouse double-click and touch double-tap.
function deleteSpotAt(px, py) {
    for (const spot of state.spots) {
        const dx = px - spot.x / window.scaleFactor;
        const dy = py - spot.y / window.scaleFactor;
        if (Math.sqrt(dx * dx + dy * dy) < 12) {
            deleteSpot(spot.id);
            notify("Spot deleted.", "info");
            return true;
        }
    }
    return false;
}

export function handlePointerDown(e) {
    if (e.target.classList.contains("delete-icon")) return;
    const p = pointerCanvas(e);
    downX = p.x;
    downY = p.y;
    downActive = true;
    downMoved = false;
    downThreshold = e.pointerType === "mouse" ? MOUSE_TAP_MOVE_PX : TAP_MOVE_PX;

    // While a line tool is armed, the click places the new line. Starting a
    // drag here as well used to nudge any line under the pointer and swallow
    // the next click (the post-drag guard).
    if (state.placingLine) return;

    const hit = dragTargetAt(e, p);
    if (hit && hit.kind === "spot") {
        state.draggingSpot = hit.spot;
        state.isDragging = true;
        state.dragOffsetX = hit.dx;
        state.dragOffsetY = hit.dy;
        setCursor("grabbing");
        captureCanvas(e);
        return;
    }
    // A label is dragged on its own: the line stays, and no spot is placed.
    if (hit && hit.kind === "label") {
        const line = hit.box.line;
        state.selectedLabel = line.id;
        state.draggingLabel = { line, start: labelOffset(line), px: e.clientX, py: e.clientY, box: hit.box };
        state.isDragging = true;
        setCursor("grabbing");
        captureCanvas(e);
        redrawCanvas();
        return;
    }
    if (state.selectedLabel !== null) {
        state.selectedLabel = null;
        redrawCanvas();
    }
    if (hit && hit.kind === "line") {
        state.draggingLine = hit.line;
        state.lineStart = hit.horizontal ? hit.line.y : hit.line.x;
        state.isDragging = true;
        if (hit.horizontal) state.lineDragOffsetY = hit.offset;
        else state.lineDragOffsetX = hit.offset;
        setCursor("grabbing");
        captureCanvas(e);
    }
}

// What a press at this point would start dragging: a spot, a label or a line,
// in that order (or null). The press and the hover cursor both ask this, so they
// can never disagree.
function dragTargetAt(e, p) {
    for (const spot of state.spots) {
        const dx = p.x - spot.x / window.scaleFactor;
        const dy = p.y - spot.y / window.scaleFactor;
        if (Math.sqrt(dx * dx + dy * dy) < 12) return { kind: "spot", spot, dx, dy };
    }
    const label = labelAt(e);
    if (label) return { kind: "label", box: label.box };
    for (const line of state.lines) {
        if (isHorizontalLine(line)) {
            const offset = p.y - line.y / window.scaleFactor;
            if (Math.abs(offset) < 6) return { kind: "line", line, horizontal: true, offset };
        } else {
            const offset = p.x - line.x / window.scaleFactor;
            if (Math.abs(offset) < 6) return { kind: "line", line, horizontal: false, offset };
        }
    }
    return null;
}

// The canvas cursor: "grab"/"grabbing" over or while dragging something, else
// the mode's own (crosshair while a line tool is armed). Written only on change.
function setCursor(kind) {
    const cursor = kind || (state.placingLine ? "crosshair" : "default");
    if (state.canvas.style.cursor !== cursor) state.canvas.style.cursor = cursor;
}

export function handlePointerMove(e) {
    const p = pointerCanvas(e);
    if (downActive && (Math.abs(p.x - downX) > downThreshold || Math.abs(p.y - downY) > downThreshold)) {
        downMoved = true;
    }
    if (!state.isDragging) {
        // Hover feedback only makes sense for a mouse (touch/pen have no hover).
        if (e.pointerType !== "mouse") return;
        // While a line tool is armed a press places a line, so nothing is draggable.
        setCursor(!state.placingLine && dragTargetAt(e, p) ? "grab" : "");
        return;
    }
    // Marks stay on the image: the pointer may leave it during a drag.
    const maxX = state.image.naturalWidth;
    const maxY = state.image.naturalHeight;
    if (state.draggingLabel) {
        moveLabel(e);
    } else if (state.draggingSpot) {
        state.draggingSpot.x = clamp((p.x - state.dragOffsetX) * window.scaleFactor, 0, maxX);
        state.draggingSpot.y = clamp((p.y - state.dragOffsetY) * window.scaleFactor, 0, maxY);
    } else if (state.draggingLine) {
        if (isHorizontalLine(state.draggingLine)) {
            state.draggingLine.y = clamp((p.y - state.lineDragOffsetY) * window.scaleFactor, 0, maxY);
        } else {
            state.draggingLine.x = clamp((p.x - state.lineDragOffsetX) * window.scaleFactor, 0, maxX);
        }
    }
    redrawCanvas();
}

// Drag a label: its offset (image px) follows the pointer, and the label's
// text stays on the image.
function moveLabel(e) {
    const drag = state.draggingLabel;
    const rect = state.canvas.getBoundingClientRect();
    const kx = state.canvas.clientWidth / state.image.naturalWidth;
    const ky = state.canvas.clientHeight / state.image.naturalHeight;
    let ddx = e.clientX - drag.px;
    let ddy = e.clientY - drag.py;
    // Keep the label's box over the image (screen px, relative to the canvas).
    const m = viewMetrics();
    const left = drag.box.x - m.left + ddx;
    const top = drag.box.y - m.top + ddy;
    ddx += clamp(left, 0, Math.max(0, rect.width - drag.box.w)) - left;
    ddy += clamp(top, 0, Math.max(0, rect.height - drag.box.h)) - top;
    drag.line.labelOffset = { dx: drag.start.dx + ddx / kx, dy: drag.start.dy + ddy / ky };
}

export function handlePointerUp(e) {
    releaseCanvas(e);
    const isTouch = e.pointerType !== "mouse";
    const wasDrag = downMoved;
    downActive = false;

    if (state.isDragging) {
        const moved = wasDrag && (state.draggingSpot || state.draggingLine || state.draggingLabel);
        // A detected spot the user moved is recorded as such in the CSV.
        if (wasDrag && state.draggingSpot && state.draggingSpot.auto) state.draggingSpot.moved = true;
        // Moving an estimated Min/Max puts it where the user sees the line.
        // A tap only selects the label: a nudge below the drag threshold is undone.
        if (!wasDrag && state.draggingLabel) state.draggingLabel.line.labelOffset = state.draggingLabel.start;
        if (wasDrag && state.draggingLine) delete state.draggingLine.estimated;
        // With Add Spots armed, a press on a line that did not move is a click
        // for a spot: the line stays where it was and the click goes through.
        const lineTap = !wasDrag && state.draggingLine && state.addingSpots;
        if (lineTap) {
            if (isHorizontalLine(state.draggingLine)) state.draggingLine.y = state.lineStart;
            else state.draggingLine.x = state.lineStart;
        }
        state.isDragging = false;
        state.draggingSpot = null;
        state.draggingLine = null;
        state.draggingLabel = null;
        setCursor("");
        if (!lineTap) justDraggedGuard();
        if (lineTap) redrawCanvas();
        if (moved) commitChange(); // a moved spot/line is an undoable edit
    }

    // Touch double-tap to delete a spot (mouse keeps its native dblclick).
    if (isTouch && !wasDrag) {
        const now = Date.now();
        if (
            lastTap &&
            now - lastTap.t < DOUBLE_TAP_MS &&
            Math.abs(downX - lastTap.x) < 12 &&
            Math.abs(downY - lastTap.y) < 12
        ) {
            lastTap = null;
            if (editLabelAt(e)) {
                justDraggedGuard();
            } else if (deleteSpotAt(downX, downY)) {
                // Suppress the tap's trailing `click` so drawSpot doesn't
                // immediately re-add a spot at the just-cleared location.
                justDraggedGuard();
            }
        } else {
            lastTap = { t: now, x: downX, y: downY };
        }
    }
}

export function handlePointerCancel(e) {
    releaseCanvas(e);
    downActive = false;
    if (state.isDragging) {
        state.isDragging = false;
        state.draggingSpot = null;
        state.draggingLine = null;
        state.draggingLabel = null;
        setCursor("");
    }
    redrawCanvas();
}

// Open the editor for the label under the pointer, if any.
function editLabelAt(e) {
    const hit = labelAt(e);
    if (!hit) return false;
    editLine(hit.box.line.id, e.pageX, e.pageY);
    return true;
}

export function handleDoubleClick(e) {
    if (editLabelAt(e)) return;
    const p = pointerCanvas(e);
    deleteSpotAt(p.x, p.y);
}

// After a real drag, briefly suppress the trailing click so it doesn't place a
// new spot / line (mirrors the original mouseup behaviour).
function justDraggedGuard() {
    state.justDragged = true;
    setTimeout(() => { state.justDragged = false; }, 200);
}
