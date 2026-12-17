/*
 * Small pure geometry helpers for keeping annotations on the image. Leaf
 * module: imports nothing. All coordinates are image pixels, the same units
 * as line.y|x / spot.x|y.
 */

"use strict";

export function clamp(value, lo, hi) {
    return Math.max(lo, Math.min(hi, value));
}
