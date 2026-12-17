/*
 * Undo/redo of annotation state: reference/label lines, spots, the plate
 * description and how spots are drawn.
 *
 * A stack of deep-copied snapshots with a cursor: `commit()` records the state
 * after a completed edit (dropping any redo tail), `undo()`/`redo()` move the
 * cursor and restore. Leaf module — imports state only. Snapshots deliberately
 * omit the transient `deleteIcon` DOM refs (redrawCanvas rebuilds them).
 */

"use strict";

import { state } from "./state.js";

let stack = [];
let cursor = -1;

function snapshot() {
    return {
        lines: state.lines.map((l) => ({
            id: l.id,
            type: l.type,
            x: l.x,
            y: l.y,
            label: l.label || "",
            labelOffset: l.labelOffset ? { ...l.labelOffset } : undefined,
            labelHidden: !!l.labelHidden,
            estimated: !!l.estimated,
        })),
        spots: state.spots.map((s) => ({
            id: s.id,
            x: s.x,
            y: s.y,
            auto: s.auto,
            moved: !!s.moved,
            w: s.w,
            h: s.h,
        })),
        mobilePhase: state.mobilePhase,
        stationaryPhase: state.stationaryPhase,
        visualisation: state.visualisation,
        markers: { ...state.markers },
    };
}

function restore(snap) {
    state.lines = snap.lines.map((l) => ({ ...l }));
    state.spots = snap.spots.map((s) => ({ ...s }));
    state.mobilePhase = snap.mobilePhase;
    state.stationaryPhase = snap.stationaryPhase;
    state.visualisation = snap.visualisation;
    state.markers = { ...snap.markers };
}

// Baseline the history at the current state (call on load / reset / init).
export function resetHistory() {
    stack = [snapshot()];
    cursor = 0;
}

// Record the state after a completed edit; drops any redo tail.
export function commitHistory() {
    if (cursor < 0) {
        resetHistory();
        return;
    }
    stack = stack.slice(0, cursor + 1);
    stack.push(snapshot());
    cursor = stack.length - 1;
}

export function canUndo() {
    return cursor > 0;
}

export function canRedo() {
    return cursor >= 0 && cursor < stack.length - 1;
}

export function undoHistory() {
    if (!canUndo()) return false;
    cursor -= 1;
    restore(stack[cursor]);
    return true;
}

export function redoHistory() {
    if (!canRedo()) return false;
    cursor += 1;
    restore(stack[cursor]);
    return true;
}
