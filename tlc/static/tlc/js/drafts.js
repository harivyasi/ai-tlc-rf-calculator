/*
 * Drafts: the annotations of each image are kept in this browser's local
 * storage after every change, keyed by the image's SHA-256, so a reload or a
 * closed tab does not lose the work. Loading the same image again offers the
 * draft in a banner -- it is never restored by itself. Reset and Discard
 * delete it. Only the newest MAX_DRAFTS are kept.
 *
 * A hand-set crop can hardly be repeated to the pixel, so a draft of an
 * optimised image is also found by its photo (`optimisation.originalSha256`)
 * and offered on the Image Optimisation screen. An offer that is ignored
 * loses nothing: another crop has another hash, so its work is saved beside
 * the old draft (never over it), and the old one is offered again, after any
 * newer one, the next time the photo is loaded.
 *
 * Storage can be missing or full (private windows, quotas); every access is
 * guarded and failure only means no draft.
 */

"use strict";

import { state } from "./state.js";
import { canRemake, serialize, validate } from "./annotation-file.js";

const PREFIX = "tlc-draft:";
const INDEX = "tlc-draft-index"; // [{ sha, saved }], newest last
const MAX_DRAFTS = 20;

function readIndex() {
    try {
        const index = JSON.parse(localStorage.getItem(INDEX) || "[]");
        return Array.isArray(index) ? index : [];
    } catch (err) {
        return [];
    }
}

function writeIndex(index) {
    try {
        localStorage.setItem(INDEX, JSON.stringify(index));
    } catch (err) {
        /* storage unavailable */
    }
}

function forget(sha) {
    try {
        localStorage.removeItem(PREFIX + sha);
    } catch (err) {
        /* storage unavailable */
    }
    writeIndex(readIndex().filter((entry) => entry.sha !== sha));
}

function hasAnnotations() {
    return (
        state.lines.length > 0 ||
        state.spots.length > 0 ||
        !!state.mobilePhase ||
        !!state.stationaryPhase ||
        !!state.visualisation
    );
}

// Save (or, with nothing annotated, delete) the current image's draft.
export function saveDraft() {
    const sha = state.imageSha256;
    if (!sha || state.draftOffered) return; // don't overwrite a draft still on offer
    if (!hasAnnotations()) {
        forget(sha);
        return;
    }
    const saved = new Date().toISOString();
    try {
        localStorage.setItem(PREFIX + sha, JSON.stringify(serialize()));
    } catch (err) {
        return; // full or unavailable: no draft
    }
    const index = readIndex().filter((entry) => entry.sha !== sha);
    index.push({ sha, saved });
    while (index.length > MAX_DRAFTS) {
        const old = index.shift();
        try {
            localStorage.removeItem(PREFIX + old.sha);
        } catch (err) {
            /* storage unavailable */
        }
    }
    writeIndex(index);
}

// The saved draft under a hash, validated, or null.
function readDraft(sha) {
    let data;
    try {
        data = JSON.parse(localStorage.getItem(PREFIX + sha) || "null");
    } catch (err) {
        return null;
    }
    if (!data) return null;
    const checked = validate(data);
    if (checked.error) {
        forget(sha);
        return null;
    }
    return checked.data;
}

// The saved draft for the current image, or null.
export function findDraft() {
    return state.imageSha256 ? readDraft(state.imageSha256) : null;
}

// The drafts whose working image can be made again from this photo, newest
// first, as [{sha, data}]. Skipped optimisation is left to findDraft: the same
// photo gives the same working image again.
export function findPhotoDrafts(photoSha) {
    if (!photoSha) return [];
    return readIndex()
        .reverse()
        .map((entry) => ({ sha: entry.sha, data: readDraft(entry.sha) }))
        .filter(({ data }) => {
            const record = data && data.optimisation;
            return canRemake(record) && !record.skip && record.originalSha256 === photoSha;
        });
}

export function deleteDraft(sha = state.imageSha256) {
    if (sha) forget(sha);
}
