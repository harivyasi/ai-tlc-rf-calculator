/*
 * The annotation file: everything needed to redo or check a result -- the
 * working image's identity, how it was optimised, the plate description,
 * Min/Max, markers with their one label (and where it is moved to, or that it
 * is hidden), how spots are drawn, and each
 * spot with how it was placed (and, for a detected one, its box size) -- as one
 * versioned JSON.
 *
 * One format, three uses:
 *  - Export: downloaded or uploaded to the ELN next to the CSV;
 *  - Open: loaded back onto the same image to check or continue a result;
 *  - Drafts: kept in the browser after every change (drafts.js).
 *
 * The image itself is not in the file; its SHA-256 (of the working image, the
 * plate as optimised) ties the file to it, and `optimisation.originalSha256`
 * ties it to the photo, from which the working image can be made again.
 *
 * Optional fields (a file without them reads as before): `plate` {mobilePhase,
 * stationaryPhase, visualisation} (free text; older files had the first two at
 * the top level), `markers` {radius, circles, dots, numbers}, `optimisation` (what
 * the optimisation step made of the photo), and `estimated` on a Min or Max
 * line that Suggest Lines guessed and nobody has moved yet, a detected spot's
 * box size `w`, `h` (working-image px), and a marker's
 * `labelOffset` {dx, dy} (working-image px) and `labelHidden`. Older files gave
 * a marker a `text` and a type (`kind`); they open with one label. Rotation and the
 * Plate Area of earlier files are gone with the working image: a file made on a
 * rotated photo cannot be opened, as its coordinates are in a frame that is no
 * longer there.
 */

"use strict";

import { state } from "./state.js";
import { labelOffset, lineLabel } from "./labels.js";

export const FORMAT = "tlc-rf-annotations";
export const VERSION = 1;

const SOURCES = { manual: [false, false], detected: [true, false], "detected, moved": [true, true] };

function spotSource(spot) {
    if (!spot.auto) return "manual";
    return spot.moved ? "detected, moved" : "detected";
}

// Free text as one trimmed line, as the server cleans labels (clean_label).
export const MAX_TEXT_CHARS = 100;

export function cleanText(raw, max = MAX_TEXT_CHARS) {
    return typeof raw === "string" ? raw.split(/\s+/).filter(Boolean).join(" ").slice(0, max) : "";
}

// Several visualisation methods fit on one line.
export const MAX_VISUALISATION_CHARS = 250;

function round(value) {
    return Math.round(value * 100) / 100; // 0.01 px is far below what matters
}

// SHA-256 of the image bytes, as hex; null where the browser offers no
// crypto.subtle (plain http on a non-local host).
export async function sha256Hex(buffer) {
    if (!(window.crypto && window.crypto.subtle)) return null;
    const digest = await window.crypto.subtle.digest("SHA-256", buffer);
    return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, "0")).join("");
}

// What the plate was run in, as sent to the server and written to the file.
export function plateObject() {
    return {
        mobilePhase: state.mobilePhase,
        stationaryPhase: state.stationaryPhase,
        visualisation: state.visualisation,
    };
}

// The current annotations, as the file's object.
export function serialize() {
    const lines = state.lines.map((line) => {
        const out = { type: line.type };
        if (line.type === "vertical") out.x = round(line.x);
        else out.y = round(line.y);
        if (line.type === "horizontal" || line.type === "vertical") {
            out.label = line.label || "";
            const o = labelOffset(line);
            if (o.dx || o.dy) out.labelOffset = { dx: round(o.dx), dy: round(o.dy) };
            if (line.labelHidden) out.labelHidden = true;
        } else if (line.estimated) {
            out.estimated = true;
        }
        return out;
    });
    const markers = state.markers;
    return {
        format: FORMAT,
        version: VERSION,
        app: document.body.dataset.appVersion || "",
        saved: new Date().toISOString(),
        image: {
            name: state.imageName || "",
            sha256: state.imageSha256 || null,
            width: state.image ? state.image.naturalWidth : null,
            height: state.image ? state.image.naturalHeight : null,
        },
        optimisation: state.optimisation || null,
        plate: plateObject(),
        markers: { radius: markers.radius, circles: markers.circles, dots: markers.dots, numbers: markers.numbers },
        lines,
        spots: state.spots.map((s) => ({
            x: round(s.x),
            y: round(s.y),
            source: spotSource(s),
            // A detected spot's box: how near a label line must be depends on it.
            ...(s.w > 0 && s.h > 0 ? { w: s.w, h: s.h } : {}),
        })),
    };
}

const finite = (v) => typeof v === "number" && Number.isFinite(v);

// Check a parsed file. Returns { data } or { error } (a user-facing reason).
export function validate(data) {
    if (!data || typeof data !== "object" || data.format !== FORMAT) {
        return { error: "This is not a TLC annotation file." };
    }
    if (data.version !== VERSION) {
        return { error: "This annotation file is from a newer version of the app." };
    }
    // Earlier versions kept the turn of the photo here; marks made on a turned
    // photo no longer fit the (optimised) image.
    if (data.rotation || data.fineRotation) {
        return { error: "This annotation file was made on a rotated photo and cannot be opened in this version." };
    }
    if (!Array.isArray(data.lines) || !Array.isArray(data.spots)) {
        return { error: "The annotation file has no lines or spots." };
    }
    const types = ["min", "max", "horizontal", "vertical"];
    for (const line of data.lines) {
        const axis = line && line.type === "vertical" ? "x" : "y";
        if (!line || !types.includes(line.type) || !finite(line[axis])) {
            return { error: "The annotation file has an invalid line." };
        }
        const o = line.labelOffset;
        if (
            (o !== undefined && !(o && typeof o === "object" && finite(o.dx) && finite(o.dy))) ||
            (line.labelHidden !== undefined && typeof line.labelHidden !== "boolean")
        ) {
            return { error: "The annotation file has an invalid label position." };
        }
    }
    if (data.lines.filter((l) => l.type === "min").length > 1 || data.lines.filter((l) => l.type === "max").length > 1) {
        return { error: "The annotation file has more than one Min or Max line." };
    }
    for (const spot of data.spots) {
        if (!spot || !finite(spot.x) || !finite(spot.y) || !(spot.source in SOURCES)) {
            return { error: "The annotation file has an invalid spot." };
        }
        if ([spot.w, spot.h].some((v) => v !== undefined && !(finite(v) && v > 0))) {
            return { error: "The annotation file has an invalid spot." };
        }
    }
    const plate = data.plate === undefined || data.plate === null ? data : data.plate;
    if (typeof plate !== "object" || Array.isArray(plate)) {
        return { error: "The annotation file has an invalid plate description." };
    }
    for (const key of ["mobilePhase", "stationaryPhase", "visualisation"]) {
        if (plate[key] !== undefined && typeof plate[key] !== "string") {
            return { error: "The annotation file has an invalid plate description." };
        }
    }
    const m = data.markers;
    if (
        m !== undefined &&
        m !== null &&
        !(
            typeof m === "object" &&
            (m.radius === null || (finite(m.radius) && m.radius > 0)) &&
            typeof m.circles === "boolean" &&
            (m.dots === undefined || typeof m.dots === "boolean") &&
            typeof m.numbers === "boolean"
        )
    ) {
        return { error: "The annotation file has invalid marker settings." };
    }
    const o = data.optimisation;
    if (o !== undefined && o !== null && (typeof o !== "object" || Array.isArray(o))) {
        return { error: "The annotation file has invalid optimisation settings." };
    }
    return { data };
}

// Whether a file's record says enough to make its working image from the photo.
export function canRemake(record) {
    if (!record || typeof record.originalSha256 !== "string") return false;
    if (record.skip === true) return true;
    const c = record.corners;
    return (
        Array.isArray(c) &&
        c.length === 4 &&
        c.every((p) => Array.isArray(p) && p.length === 2 && p.every(finite))
    );
}

// Whether a file belongs to the loaded image: "same", "different", or
// "unknown" (a hash is missing on either side).
export function imageMatch(data) {
    const theirs = data.image && data.image.sha256;
    if (!theirs || !state.imageSha256) return "unknown";
    return theirs === state.imageSha256 ? "same" : "different";
}

// Replace the current annotations with a validated file's. The caller redraws
// and commits (so the change can be undone).
export function applyAnnotations(data) {
    let id = Date.now();
    state.lines = data.lines.map((line) => {
        const out = { id: id++, type: line.type };
        if (line.type === "vertical") out.x = line.x;
        else out.y = line.y;
        if (line.type === "min" || line.type === "max") {
            out.estimated = line.estimated === true;
        } else {
            // One label; files that kept a text and a type read as before.
            out.label = lineLabel(line);
            if (line.labelOffset) out.labelOffset = labelOffset(line);
            if (line.labelHidden === true) out.labelHidden = true;
        }
        return out;
    });
    state.spots = data.spots.map((spot) => {
        const [auto, moved] = SOURCES[spot.source];
        const out = { id: id++, x: spot.x, y: spot.y, auto, moved };
        if (spot.w && spot.h) Object.assign(out, { w: spot.w, h: spot.h });
        return out;
    });
    const plate = data.plate || data; // older files kept the phases at the top level
    state.mobilePhase = cleanText(plate.mobilePhase);
    state.stationaryPhase = cleanText(plate.stationaryPhase);
    state.visualisation = cleanText(plate.visualisation, MAX_VISUALISATION_CHARS);
    // A file without marker settings keeps the ones in use.
    if (data.markers) {
        state.markers = { radius: data.markers.radius ?? state.markers.radius, circles: data.markers.circles, dots: data.markers.dots !== false, numbers: data.markers.numbers };
    }
    // Same image, so the same optimisation: a file or draft that carries it
    // says how the working image was made.
    if (data.optimisation) state.optimisation = data.optimisation;
}

// The file's text, as exported (download, ELN, or inside "Download all").
export function annotationsText() {
    return JSON.stringify(serialize(), null, 2) + "\n";
}

export function annotationsBlob() {
    return new Blob([annotationsText()], { type: "application/json" });
}
