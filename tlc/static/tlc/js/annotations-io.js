/*
 * Annotation files in the page: identifying the loaded image, offering a
 * saved draft, opening an annotation file, and exporting one (download or
 * ELN). The format itself is in annotation-file.js; storage in drafts.js.
 */

"use strict";

import { state } from "./state.js";
import { notify } from "./ui-kit.js";
import { annotationsBlob, applyAnnotations, canRemake, imageMatch, sha256Hex, validate } from "./annotation-file.js";
import { isOptimising, photoSha256, remakeWorkingImage, useAsWorkingImage } from "./optimise.js";
import { deleteDraft, findDraft } from "./drafts.js";
import { commitChange } from "./canvas.js";
import { syncMarkerControls, syncPlateInfo } from "./ui.js";
import { downloadBlob, exportName, renderForExport } from "./results.js";

// --- The loaded image's identity --------------------------------------------
// Called when an image starts loading: forget the previous identity and hide
// any banner that belonged to it. Returns a token for identifyImage.
export function beginImage(name) {
    state.imageToken = (state.imageToken || 0) + 1;
    state.imageSha256 = null;
    state.imageName = name || "";
    delete document.body.dataset.imageIdentified; // readiness signal (used by tests)
    hideDraftBanner();
    return state.imageToken;
}

// Once the image's bytes are hashed: record the SHA-256 and offer its draft.
// `bytes` resolves to an ArrayBuffer; a stale token (another image loaded
// meanwhile) is ignored.
export function identifyImage(bytes, token) {
    return Promise.resolve(bytes)
        .then((buffer) => (buffer ? sha256Hex(buffer) : null))
        .then((sha) => {
            if (token !== state.imageToken) return;
            state.imageSha256 = sha;
            offerDraft();
            document.body.dataset.imageIdentified = "1";
        })
        .catch(() => {
            /* no hash: no drafts, and opened files cannot be checked */
        });
}

// --- Draft banner -----------------------------------------------------------
function hideDraftBanner() {
    state.draftOffered = false;
    const banner = document.getElementById("draft-banner");
    if (banner) banner.hidden = true;
}

function offerDraft() {
    const draft = findDraft();
    if (!draft) return;
    const banner = document.getElementById("draft-banner");
    if (!banner) return;
    const when = new Date(draft.saved);
    const text = Number.isNaN(when.getTime())
        ? "earlier"
        : when.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
    const count = draft.spots.length;
    document.getElementById("draft-text").textContent =
        "Unsaved annotations for this image from " + text + " (" + count + " spot" + (count === 1 ? "" : "s") + ").";
    state.draftOffered = true;
    banner.hidden = false;
}

function replaceAnnotations(data) {
    document.querySelectorAll(".delete-icon").forEach((el) => el.remove());
    applyAnnotations(data);
    syncPlateInfo();
    syncMarkerControls();
    commitChange(); // undoable, recalculates, saves the draft
}

export function restoreDraft() {
    const draft = findDraft();
    hideDraftBanner();
    if (!draft) return;
    replaceAnnotations(draft);
    notify("Annotations restored.", "success");
}

export function discardDraft() {
    hideDraftBanner();
    deleteDraft();
    if (state.lines.length || state.spots.length || state.mobilePhase || state.stationaryPhase || state.visualisation) {
        commitChange(); // re-save current work
    }
}

// --- Open an annotation file --------------------------------------------------
// The file is opened on the loaded photo (on the optimisation screen) or on the
// working image made from it (in the analysis).
export function openAnnotations() {
    if (!isOptimising() && !state.image.naturalWidth) {
        notify("Load the image first, then open its annotations.", "warning");
        return;
    }
    document.getElementById("annotations-input").click();
}

export function handleAnnotationsFile(event) {
    const input = event.target;
    const file = input.files && input.files[0];
    input.value = ""; // the same file can be chosen again
    if (!file) return;
    file.text()
        .then((text) => {
            let parsed;
            try {
                parsed = JSON.parse(text);
            } catch (err) {
                notify("This is not a TLC annotation file.", "error");
                return;
            }
            const checked = validate(parsed);
            if (checked.error) {
                notify(checked.error, "error");
                return;
            }
            return openChecked(checked.data).catch((error) =>
                notify(error.message || "The annotations could not be opened.", "error"),
            );
        })
        .catch(() => notify("Could not read the file.", "error"));
}

// Apply a file only to the working image it was made on: the loaded one, or
// one made again from the loaded photo as the file records.
async function openChecked(data) {
    const record = data.optimisation || null;
    const working = data.image && data.image.sha256;
    if (isOptimising()) {
        const photo = await photoSha256();
        if (photo && photo === working) {
            // The chosen photo is the working image itself.
            await openOnNewSession(await useAsWorkingImage(record), data);
        } else if (canRemake(record) && (!photo || photo === record.originalSha256)) {
            await openOnNewSession(await remakeWorkingImage(record), data);
        } else if (photo && (working || (record && record.originalSha256))) {
            refuse(data);
        } else {
            notify("Choose Proceed or Skip image optimisation first, then open the annotations.", "warning");
        }
        return;
    }
    const match = imageMatch(data);
    if (match !== "same" && canRemake(record) && !record.skip) {
        if ((await photoSha256()) === record.originalSha256) {
            await openOnNewSession(await remakeWorkingImage(record), data);
        } else {
            refuse(data);
        }
    } else if (match === "different") {
        refuse(data);
    } else if (match === "same") {
        apply(data, "Annotations opened.", "success");
    } else {
        apply(data, "Annotations opened. The image could not be checked against them.", "warning");
    }
}

// `session` is null if nothing was started (busy, or another photo was loaded).
async function openOnNewSession(session, data) {
    if (!session) return;
    await session.identified;
    if (session.token === state.imageToken) apply(data, "Annotations opened.", "success");
}

function apply(data, message, kind) {
    hideDraftBanner();
    replaceAnnotations(data);
    notify(message, kind);
}

function refuse(data) {
    const record = data.optimisation;
    let name = (record && record.originalName) || (data.image && data.image.name) || "";
    if (/^[0-9a-f]{32}\.\w+$/.test(name)) name = ""; // an ELN image's stored name
    notify(
        "These annotations belong to a different image" + (name ? ' ("' + name + '")' : "") +
            ". Load that image and open them again.",
        "error",
    );
}

// --- Export -----------------------------------------------------------------
// The image and CSV are rendered first, so that the three files of one export
// come from the same state and carry the same time stamp.
export function saveAnnotations() {
    renderForExport().then((result) => {
        if (!result) return;
        downloadBlob(annotationsBlob(), exportName("annotations"));
        notify("Annotations downloaded.", "success");
    });
}
