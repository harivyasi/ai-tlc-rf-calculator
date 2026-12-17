/*
 * Spot markers: a ring with a dot at the centre, plus the spot's number. The
 * same rules draw the image on screen (canvas.js) and the exported image
 * (tlc/results.py); this module holds the rules that need no canvas, so they
 * can be tested alone.
 *
 * The dot always marks the exact centre used for Rf. The ring is optional, and
 * collapses into the dot when it could not be read or would hide another spot.
 */

"use strict";

export const DOT_RADIUS_PX = 3; // the centre dot as drawn on screen, in displayed px
export const LEGIBLE_RATIO = 3; // a ring narrower than ~3 dot radii reads as a blob

// The default ring radius for a plate: about half of a typical spot box
// (measured on plate photos: a spot box is ~5.5 % of the image height).
const DEFAULT_FRACTION = 0.03;
const MIN_FRACTION = 0.005;
const MAX_FRACTION = 0.1;

export function defaultRadius(width, height) {
    return Math.max(2, Math.round(DEFAULT_FRACTION * Math.min(width, height)));
}

// The radius control's range, in working-image px.
export function radiusRange(width, height) {
    const side = Math.min(width, height);
    return { min: Math.max(1, Math.round(MIN_FRACTION * side)), max: Math.max(4, Math.round(MAX_FRACTION * side)) };
}

// The export's dot radius in working-image px (tlc/results.py draw_annotations:
// 3 px per 1000 px of the shorter side, at least 2). Python rounds halves to
// even, so this does too: the same spots collapse on screen and in the file.
export function exportDotRadius(shorterSide) {
    const x = 3 * Math.max(1, shorterSide / 1000);
    const floor = Math.floor(x);
    const diff = x - floor;
    const rounded = diff > 0.5 || (diff === 0.5 && floor % 2 === 1) ? floor + 1 : floor;
    return Math.max(2, rounded);
}

// Which spots keep their ring (image px throughout, so zoom does not matter and
// the screen agrees with the exported image). Collapsed when (1) the ring is
// narrower than LEGIBLE_RATIO of the export's dot radii, or (2) it would reach
// another spot's centre (so it never covers the centre of a neighbour). The dot
// itself is drawn when the "dots" switch is on, or when its ring collapsed (so
// the spot stays visible); the "circles" switch only affects the ring.
export function markerLayout(spots, radius, shorterSide) {
    const legible = radius >= LEGIBLE_RATIO * exportDotRadius(shorterSide);
    return spots.map((spot, i) => ({
        ring:
            legible &&
            !spots.some((other, j) => j !== i && Math.hypot(other.x - spot.x, other.y - spot.y) <= radius),
    }));
}

// What to draw for one spot of markerLayout, given state.markers: a ring, a
// centre dot, or both. A collapsed ring is drawn as its dot even when dots are
// off; with rings switched off there is nothing to collapse, so "dots" decides.
// Same rule as tlc/results.py draw_annotations.
export function spotParts(layoutEntry, markers) {
    return {
        ring: !!(markers.circles && layoutEntry.ring),
        dot: !!(markers.dots || (markers.circles && !layoutEntry.ring)),
    };
}
