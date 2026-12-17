/*
 * The label of a V-line (a lane) or an H-line (a compound): one free-text
 * value with suggestions, drawn on the plate, where it can be moved, edited
 * and hidden. Pure helpers, shared by the canvas, the annotation file and
 * the tests; the saved image follows the same rules (tlc/results.py).
 *
 * The suggestions are the types the label popup used to offer next to the
 * label: they are now just words to pick for the one label.
 */

"use strict";

export const LANE_SUGGESTIONS = ["starting material", "product 1", "product 2", "by-product", "reagent"];
export const COMPOUND_SUGGESTIONS = [
    "starting material",
    "expected product",
    "confirmed product",
    "by-product",
    "reagent",
];

// The suggestion list and the storage key of recent entries, by line type.
export function labelField(line) {
    return line.type === "vertical"
        ? { name: "Lane", field: "lane", fixed: LANE_SUGGESTIONS }
        : { name: "Compound", field: "compound", fixed: COMPOUND_SUGGESTIONS };
}

const oneLine = (raw) => (typeof raw === "string" ? raw.split(/\s+/).filter(Boolean).join(" ") : "");

// The one label of a stored line. Older files and drafts had a text and a type
// ("kind"): the text is the label, and the type only when there is no text.
export function lineLabel(raw) {
    return oneLine(raw.label) || oneLine(raw.text) || oneLine(raw.kind);
}

const finite = (v) => typeof v === "number" && Number.isFinite(v);

// A label's offset from its default place ({dx, dy}, working-image px).
export function labelOffset(line) {
    const o = line.labelOffset;
    return o && finite(o.dx) && finite(o.dy) ? { dx: o.dx, dy: o.dy } : { dx: 0, dy: 0 };
}

// Is the label drawn? (It needs text, and must not be hidden.)
export function labelShown(line) {
    return !!line.label && !line.labelHidden;
}

// The row (0 = the bottom) of each V-line label, so that neighbouring labels
// do not overlap: sorted left to right, a label that would start before the
// previous one in its row has ended moves up a row. `items` are
// `{left, width}` in any one unit; `gap` is the clear space wanted after a
// label. Returns the rows in the order of `items`.
export function staggerRows(items, gap) {
    const order = items.map((_, i) => i).sort((a, b) => items[a].left - items[b].left);
    const ends = [];
    const rows = new Array(items.length).fill(0);
    order.forEach((i) => {
        let row = ends.findIndex((end) => items[i].left > end);
        if (row === -1) {
            row = ends.length;
            ends.push(0);
        }
        ends[row] = items[i].left + items[i].width + gap;
        rows[i] = row;
    });
    return rows;
}
