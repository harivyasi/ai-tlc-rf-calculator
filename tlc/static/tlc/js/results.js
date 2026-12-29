/*
 * Server round-trips and results: building the image payload, the automatic Rf
 * calculation (rows only; the image and CSV are rendered when exported),
 * candidate line and spot detection, the results table (with row
 * highlight/delete), exports (downloads, one ZIP, the Rf summary) and sending
 * everything to the ELN.
 */

"use strict";

import { elnUrl, state } from "./state.js";
import { getCookie, hideOverlay, notify, showOverlay } from "./ui-kit.js";
import { hasImage, readinessHint, textScale, updateExportEnabled } from "./ui.js";
import { annotationsBlob, annotationsText, plateObject } from "./annotation-file.js";
import { addSpot } from "./annotations.js";
import { clamp } from "./geometry.js";
import { commitChange, redrawCanvas } from "./canvas.js";
import { missingFields } from "./plate-fields.js";

// --- Image payload (shared by calculate + detection) ----------------------
// Resolves to the image fields of a request. A local image is referred to by
// the name it was uploaded under (sources.js); only if that upload failed is
// the whole image sent inline, as before.
export function getImagePayload() {
    const extras = (payload) => {
        payload.textScale = textScale(); // label text-size multiplier for the saved image
        const full = document.getElementById("label-full");
        payload.labelMode = full && full.checked ? "full" : "numbers";
        // Recorded in the CSV's provenance block (how the result was made).
        payload.imageName = state.imageName || "";
        return payload;
    };
    if (state.isLocalImage) {
        return Promise.resolve(state.localImageUpload).then((stored) =>
            extras(
                stored
                    ? { imageSrc: stored, isLocalImage: true, imageData: null }
                    : {
                          imageSrc: state.imageName || "local_upload.png",
                          isLocalImage: true,
                          imageData: state.image.src,
                      },
            ),
        );
    }
    let payload;
    try {
        const parsed = new URL(state.image.src);
        const filePath = parsed.searchParams.get("file_path");
        payload = {
            imageSrc: decodeURIComponent(filePath).split("/").pop(),
            isLocalImage: false,
            imageData: null,
        };
    } catch (err) {
        payload = { imageSrc: "unknown_image.png", isLocalImage: false, imageData: null };
    }
    return Promise.resolve(extras(payload));
}

// --- Rf calculation ---------------------------------------------------------
// Rf is recalculated after every change: a moment after the last one (so a
// drag or typing is one request) the server is asked for the rows only
// ("render": false -- no image is drawn, no file written). Every request is
// numbered and only the latest one's reply is shown, so a slow reply never
// replaces a newer one. The annotated image and the CSV are rendered only when
// exported, so an export always matches the marks on screen.
export const CALC_DELAY_MS = 300;
let calcSeq = 0;
let calcTimer = null;
let calcInFlight = Promise.resolve();

function calculationPayload(render) {
    return getImagePayload().then((image) =>
        Object.assign(
            {
                lines: state.lines,
                spots: state.spots,
                render,
                plate: plateObject(),
                markers: { ...state.markers },
                optimisation: state.optimisation || undefined,
            },
            image,
        ),
    );
}

// The hint (or error) shown in place of the rows.
function setResultsHint(text) {
    const hint = document.getElementById("results-hint");
    if (!hint) return;
    hint.textContent = text;
    hint.classList.toggle("show", text !== "");
}

// No rows: forget the old ones and say what is missing. Also drops any
// calculation still on its way.
export function clearResults() {
    calcSeq += 1;
    clearTimeout(calcTimer);
    calcTimer = null;
    state.rows = [];
    state.rowOfSpot = new Map();
    state.hasResults = false;
    state.rfSummary = "";
    state.highlightedSpot = null;
    const tbody = document.querySelector("#values-table tbody");
    if (tbody) tbody.innerHTML = "";
    setResultsHint(readinessHint());
    updateExportEnabled();
}

// Show a reply's rows: the table, and the numbers beside the spots on the image.
// `sent` are the spots the reply was calculated for (the marks may have been
// moved since; a moved spot keeps its number until the next reply).
function applyRows(result, sent) {
    const rows = result.rf_values || [];
    state.rows = rows;
    state.rowOfSpot = new Map();
    sent.forEach((spot) => {
        const row = rows.find((r) => Math.abs(r.x - spot.x) <= 1 && Math.abs(r.y - spot.y) <= 1);
        if (row) state.rowOfSpot.set(spot.id, row);
    });
    state.rfSummary = result.details || "";
    state.hasResults = rows.length > 0;
    populateTable(rows);
    setResultsHint(rows.length ? "" : "No spot lies between Min and Max");
    updateExportEnabled();
    redrawCanvas();
}

// Ask for new rows soon; with Min, Max or spots missing there is nothing to
// ask, so the hint shows at once.
export function scheduleCalculation() {
    clearTimeout(calcTimer);
    calcTimer = null;
    calcSeq += 1; // whatever is on its way belongs to the marks before this change
    if (readinessHint()) {
        clearResults();
        return;
    }
    calcTimer = setTimeout(runCalculation, CALC_DELAY_MS);
}

export function runCalculation() {
    clearTimeout(calcTimer);
    calcTimer = null;
    if (readinessHint()) {
        clearResults();
        return Promise.resolve();
    }
    const seq = ++calcSeq;
    const sent = state.spots.map((s) => ({ id: s.id, x: s.x, y: s.y }));
    calcInFlight = calculationPayload(false)
        .then((payload) => postJson("/calculate_rf/", payload))
        .then((result) => {
            if (seq === calcSeq) applyRows(result, sent);
        })
        .catch((error) => {
            if (seq !== calcSeq) return;
            console.error("Error calculating RF:", error);
            clearResults();
            setResultsHint(error.message || "Rf could not be calculated.");
        });
    return calcInFlight;
}

// The newest rows: always asked for afresh (rows only, cheap), so an error or
// an export that superseded an earlier request can never leave stale ones.
// If a newer request started meanwhile, wait for that one too.
function currentRows() {
    const mine = runCalculation();
    return mine.then(() => (calcInFlight === mine ? undefined : calcInFlight));
}

// Render the image and the CSV for an export, from the marks as they are now.
// Resolves to the server's reply, or null (after telling the user why).
export function renderForExport() {
    const hint = readinessHint();
    if (hint) {
        notify(hint + " first.", "warning");
        return Promise.resolve(null);
    }
    clearTimeout(calcTimer);
    calcTimer = null;
    const seq = ++calcSeq;
    const sent = state.spots.map((s) => ({ id: s.id, x: s.x, y: s.y }));
    showOverlay("Preparing the files…");
    return calculationPayload(true)
        .then((payload) => postJson("/calculate_rf/", payload))
        .then((result) => {
            hideOverlay();
            if (!result.rf_values || result.rf_values.length === 0) {
                notify("No RF values calculated. Check your annotations.", "warning");
                return null;
            }
            state.resultsTime = new Date();
            if (seq === calcSeq) applyRows(result, sent);
            return result;
        })
        .catch((error) => {
            hideOverlay();
            console.error("Error preparing the files:", error);
            notify(error.message || "Failed to prepare the files.", "error");
            return null;
        });
}

// --- Candidate detection (TLC-SpotDet / TLC-LineDet) ---------------------
// POST JSON; on failure, reject with the server's user-facing ``error`` when
// it sent one (the 400s explain what to fix), else a generic HTTP status.
function postJson(url, payload) {
    return fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRFToken": getCookie("csrftoken") },
        body: JSON.stringify(payload),
    }).then((response) =>
        response
            .json()
            .catch(() => ({}))
            .then((body) => {
                // 400s carry a user-facing reason; anything else is generic.
                if (!response.ok) throw new Error(body.error || "HTTP " + response.status);
                return body;
            }),
    );
}

// TLC-SpotDet sometimes returns a second, larger or smaller box on the same
// spot (on 223 plates, 28 % of candidates were such a second box), while
// neighbouring spots lie about a box apart. Two candidates are the same spot
// when the centre of each lies inside the other's box. A spot already on the
// plate has no box (placed by hand, or from an earlier run), so there the
// candidate's box decides. Image px throughout, so the display size does not
// matter. Without a box (an older server), only an identical position counts.
export function sameSpot(a, b) {
    const w = Math.min(a.w ?? Infinity, b.w ?? Infinity);
    const h = Math.min(a.h ?? Infinity, b.h ?? Infinity);
    if (!Number.isFinite(w) || !Number.isFinite(h)) return a.x === b.x && a.y === b.y;
    return Math.abs(a.x - b.x) <= w / 2 && Math.abs(a.y - b.y) <= h / 2;
}

// The candidates to add, in the server's order: of two on the same spot the
// more confident, and none on a spot that is already there.
export function newCandidates(candidates, spots) {
    const kept = [];
    [...candidates]
        .sort((a, b) => (b.conf || 0) - (a.conf || 0))
        .forEach((c) => {
            if (!kept.some((k) => sameSpot(c, k)) && !spots.some((s) => sameSpot(c, s))) kept.push(c);
        });
    return candidates.filter((c) => kept.includes(c));
}

// Spots are searched only between the baseline and the solvent front (SI §4),
// so both lines must exist first.
export function autoDetectSpots() {
    if (!hasImage()) {
        notify("Load an image first.", "warning");
        return;
    }
    const minLine = state.lines.find((l) => l.type === "min");
    const maxLine = state.lines.find((l) => l.type === "max");
    if (!minLine || !maxLine) {
        notify("Place the Min and Max lines first (or click Suggest Lines).", "warning");
        return;
    }
    showOverlay("Finding candidate spots…");
    getImagePayload()
        .then((payload) => {
            payload.minY = minLine.y;
            payload.maxY = maxLine.y;
            return postJson("/detect-spots/", payload);
        })
        .then((result) => {
            hideOverlay();
            const fresh = newCandidates(result.spots || [], state.spots);
            fresh.forEach((s) => addSpot(s.x, s.y, true, s));
            const added = fresh.length;
            if (added > 0) {
                commitChange(); // one undo entry for the whole detection batch
                notify("Suggested " + added + " spot(s). Review and adjust as needed.", "success");
            } else {
                redrawCanvas();
                notify("No new spots found — add them manually.", "info");
            }
        })
        .catch((error) => {
            hideOverlay();
            console.error("Error detecting spots:", error);
            notify(error.message || "Spot detection failed.", "error");
        });
}

// Place (or move) the Min and Max lines where TLC-LineDet puts them. The server
// assigns them by position — lower = baseline — and estimates one line at
// 10 % / 90 % of the height when only the other was found. That line is marked
// `estimated` (drawn dashed) until the user moves it.
export function autoDetectLines() {
    if (!hasImage()) {
        notify("Load an image first.", "warning");
        return;
    }
    showOverlay("Finding the baseline and solvent front…");
    getImagePayload()
        .then((payload) => postJson("/detect-lines/", payload))
        .then((result) => {
            hideOverlay();
            const place = (type, y) => {
                const yy = clamp(y, 0, state.image.naturalHeight);
                const estimated = result.estimated === type;
                const existing = state.lines.find((l) => l.type === type);
                if (existing) Object.assign(existing, { y: yy, estimated });
                else state.lines.push({ id: Date.now() + state.lineSeq++, type, y: yy, estimated });
            };
            place("min", result.minY);
            place("max", result.maxY);
            commitChange(); // both lines are one undo step
            if (result.estimated) {
                const which = result.estimated === "min" ? "Min (baseline)" : "Max (solvent front)";
                notify(
                    "Only one line was found; " + which + " is an estimate (dashed) — drag it into place.",
                    "warning",
                );
            } else {
                notify("Placed Min and Max lines. Review and drag to adjust.", "success");
            }
        })
        .catch((error) => {
            hideOverlay();
            console.error("Error detecting lines:", error);
            notify(error.message || "Line detection failed.", "error");
        });
}

// Rows arrive sorted and numbered by the server (lanes from left to right,
// highest Rf first within a lane); the number matches the one beside the spot
// on the image and in the CSV.
export function populateTable(rfValues) {
    const table = document.getElementById("values-table");
    const tbody = table.getElementsByTagName("tbody")[0];
    tbody.innerHTML = "";
    state.highlightedSpot = null;
    rfValues.forEach((value, index) => {
        const row = tbody.insertRow();
        if (typeof value.x === "number" && typeof value.y === "number") {
            row.dataset.x = value.x;
            row.dataset.y = value.y;
            row.classList.add("clickable");
            row.addEventListener("click", () => highlightSpotFromRow(row));
        }
        const cells = [
            ["col-n", value.n ?? index + 1],
            ["", value.lane || ""], // an unmarked lane is blank
            ["", value.compound || ""], // "Unknown" from the server when unmarked
            ["col-rf", typeof value.rf === "number" ? value.rf.toFixed(2) : ""],
        ];
        cells.forEach(([cls, text]) => {
            const cell = row.insertCell();
            if (cls) cell.className = cls;
            cell.textContent = text;
        });
        const actions = row.insertCell();
        const del = document.createElement("button");
        del.type = "button";
        del.className = "row-del";
        del.setAttribute("aria-label", "Delete spot " + (value.n ?? index + 1));
        del.innerHTML = '<svg class="icon" aria-hidden="true"><use href="#i-close"/></svg>';
        del.addEventListener("click", (e) => {
            e.stopPropagation();
            deleteResultRow(row);
        });
        actions.appendChild(del);
    });
}

function highlightSpotFromRow(row) {
    if (row.dataset.x === undefined) return;
    state.highlightedSpot = { x: Number(row.dataset.x), y: Number(row.dataset.y) };
    document
        .querySelectorAll("#values-table tbody tr.active")
        .forEach((r) => r.classList.remove("active"));
    row.classList.add("active");
    redrawCanvas();
}

// Deleting a row deletes its spot: an undoable edit, after which the rows are
// calculated again.
function deleteResultRow(row) {
    if (row.dataset.x === undefined) return; // a hint row: nothing to delete, no undo step
    const rx = Number(row.dataset.x);
    const ry = Number(row.dataset.y);
    state.spots = state.spots.filter((s) => Math.abs(s.x - rx) > 1 || Math.abs(s.y - ry) > 1);
    state.highlightedSpot = null;
    commitChange();
}

// --- Export names -----------------------------------------------------------
// Every exported file -- download, ELN upload, or inside the ZIP -- is named
// after the image (its name without the extension; "tlc_plate" for an ELN
// image), the time of the export, and what it holds, e.g.
// "plate7_2026-11-16_14-32_rf.csv". The three files of one export share the
// stem, so they sort together.
const EXPORT_SUFFIX = { csv: "_rf.csv", image: "_annotated.png", annotations: "_annotations.json" };

export function exportBase(date = state.resultsTime || new Date()) {
    const pad = (n) => String(n).padStart(2, "0");
    const stamp =
        date.getFullYear() + "-" + pad(date.getMonth() + 1) + "-" + pad(date.getDate()) +
        "_" + pad(date.getHours()) + "-" + pad(date.getMinutes());
    const stem = (state.imageName || "").replace(/\.[^.]*$/, "") || "tlc_plate";
    return stem + "_" + stamp;
}

export function exportName(kind, date) {
    return exportBase(date) + EXPORT_SUFFIX[kind];
}

// Save a blob under a name. A blob URL is used because a server response may
// name the file itself (Content-Disposition), which browsers prefer to `download`.
export function downloadBlob(blob, name) {
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = name;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function fetchBlob(url) {
    return fetch(url).then((response) => {
        if (!response.ok) throw new Error("HTTP " + response.status);
        return response.blob();
    });
}

// --- Downloads --------------------------------------------------------------
// The CSV and the annotated image are written by the server when asked for
// (tlc/results.py), so they always match the marks on screen.
export function saveCSV() {
    renderForExport().then((result) => {
        if (!result) return;
        const link = document.createElement("a");
        link.href = result.csv_url;
        link.download = exportName("csv");
        document.body.appendChild(link);
        link.click();
        link.remove();
        notify("CSV downloaded.", "success");
    });
}

// Download the annotated image (the server always renders PNG).
export function saveImage() {
    renderForExport().then((result) => {
        if (!result) return;
        fetchBlob(result.annotated_image_url)
            .then((blob) => {
                downloadBlob(blob, exportName("image"));
                notify("Annotated image downloaded.", "success");
            })
            .catch(() => notify("Failed to load the annotated image.", "error"));
    });
}

// Download all three files as one ZIP, built by the server from the stored CSV
// and image plus the annotation file, which lives here.
export function saveAll() {
    renderForExport().then((result) => {
        if (!result) return;
        const base = exportBase();
        fetch("/download-results/", {
            method: "POST",
            headers: { "Content-Type": "application/json", "X-CSRFToken": getCookie("csrftoken") },
            body: JSON.stringify({
                csv: result.csv_url,
                image: result.annotated_image_url,
                annotations: annotationsText(),
                name: base,
            }),
        })
            .then((response) => {
                if (response.ok) return response.blob();
                return response
                    .json()
                    .catch(() => ({}))
                    .then((body) => {
                        throw new Error(body.error || "HTTP " + response.status);
                    });
            })
            .then((blob) => {
                downloadBlob(blob, base + ".zip");
                notify("Results downloaded (ZIP).", "success");
            })
            .catch((error) => {
                console.error("Error downloading the results:", error);
                notify(error.message || "Download failed.", "error");
            });
    });
}

// Copy the CSV's Details sentence -- Rf values in the style of Chemotion's TLC
// free text -- to paste into the ELN. The server writes it (one source for
// the CSV and here); where the clipboard is unavailable (plain http, or
// permission refused), it is shown to copy by hand.
export function copyRfSummary() {
    currentRows().then(() => {
        const text = state.rfSummary;
        if (!state.hasResults || !text) {
            notify((readinessHint() || "No Rf values yet") + " first.", "warning");
            return;
        }
        const fallback = () => notify("Could not copy. Rf summary: " + text, "warning", 15000);
        if (!(navigator.clipboard && navigator.clipboard.writeText)) {
            fallback();
            return;
        }
        navigator.clipboard.writeText(text).then(() => notify("Rf summary copied.", "success"), fallback);
    });
}

// --- Send to the ELN ----------------------------------------------------------
// Chemotion uses `attachmentName` as the file's name; without it, it names
// the file "<app name>-<upload name>".
// Sent cross-origin to the ELN's token URL. No CSRF header: the token is ours,
// means nothing to the ELN, and a custom header would force a CORS preflight.
export function postToEln(blob, name) {
    const formData = new FormData();
    formData.append("file", blob, name);
    formData.append("attachmentName", name);
    return fetch(elnUrl, { method: "POST", body: formData }).then(
        async (response) => {
            if (response.ok) return;
            const answer = await response.json().catch(() => null);
            throw elnError(elnRefusal(response.status, String((answer && answer.error) || "")));
        },
        () => {
            throw elnError("The ELN could not be reached. Check your connection and try again.");
        },
    );
}

function elnError(reason) {
    const error = new Error(reason);
    error.reason = reason;
    return error;
}

// Why the ELN refused a file and what to do about it. Chemotion's links work
// for 48 hours and a limited number of files, and opening the image again from
// the ELN ends the link of the tab opened before.
export function elnRefusal(status, answer) {
    const reopen = " Save your work with Annotations, open the image again from the ELN, load the file with Open annotations and send from there.";
    if (/invalid token/i.test(answer)) {
        return "This page's link to the ELN is no longer valid, probably because the image was opened again from the ELN." + reopen;
    }
    if (/permission expired/i.test(answer)) {
        return "This page's link to the ELN has reached its limit of files." + reopen;
    }
    if (/no (read|write) access/i.test(answer)) {
        return "Your ELN account is not allowed to change this entry.";
    }
    if (status === 404) return "The image or its entry was not found in the ELN.";
    if (status === 413) return "The file is too large for the ELN.";
    return "The ELN answered with an error (HTTP " + status + "). The link may be older than 48 hours." + reopen;
}

function hideElnReminder() {
    const reminder = document.getElementById("eln-reminder");
    if (reminder) reminder.hidden = true;
}

// One button sends the CSV, the annotated image and the annotation file, in
// that order, with one message. If the plate description is incomplete, a
// gentle reminder comes first, right below the button: fill it in, or send
// anyway.
export function sendToEln() {
    if (!elnUrl) {
        notify("No ELN target configured.", "warning");
        return;
    }
    hideElnReminder(); // of an earlier click
    const missing = missingFields(plateObject());
    const reminder = document.getElementById("eln-reminder");
    if (missing.length && reminder) {
        document.getElementById("eln-reminder-text").textContent =
            "Not sent yet. The plate description lacks: " + missing.join(", ") + ".";
        reminder.hidden = false;
        reminder.scrollIntoView({ block: "nearest" });
        return;
    }
    uploadToEln();
}

export function sendToElnAnyway() {
    hideElnReminder();
    uploadToEln();
}

export function fillInPlate() {
    hideElnReminder();
    const first = ["mobile-phase", "stationary-phase", "visualisation-free"]
        .map((id) => document.getElementById(id))
        .find((el) => el && !el.value.trim());
    const target = first || document.getElementById("mobile-phase");
    if (target) {
        const info = document.getElementById("plate-info");
        if (info) info.classList.remove("folded");
        target.focus();
    }
}

async function uploadToEln() {
    const result = await renderForExport();
    if (!result) return;
    const steps = [
        ["CSV", () => fetchBlob(result.csv_url), exportName("csv")],
        ["annotated image", () => fetchBlob(result.annotated_image_url), exportName("image")],
        ["annotations", () => Promise.resolve(annotationsBlob()), exportName("annotations")],
    ];
    showOverlay("Sending to the ELN…");
    const sent = [];
    for (const [label, getBlob, name] of steps) {
        try {
            await postToEln(await getBlob(), name);
            sent.push(label);
        } catch (error) {
            hideOverlay();
            console.error("Error saving to ELN:", error);
            notify(
                "Sending to the ELN failed at the " + label + (sent.length ? " (sent: " + sent.join(", ") + ")" : "") + "." +
                    (error.reason ? " " + error.reason : ""),
                "error",
                20000,
            );
            return;
        }
    }
    hideOverlay();
    notify("Sent to the ELN: CSV, annotated image and annotations.", "success");
}
