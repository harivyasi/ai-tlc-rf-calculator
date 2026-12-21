/*
 * Shared mutable state for the annotation UI.
 *
 * ES modules make imported bindings read-only in the importer, so all mutable
 * state lives as properties of a single exported object: every module reads and
 * writes `state.foo` rather than re-binding a top-level `let`. `canvas`/`ctx`
 * are assigned in init() (see main.js) — never captured at import time.
 */

"use strict";

export const pageUrl = new URL(window.location.href);

const encodedUrl = pageUrl.searchParams.get("url");
// Chemotion passes one signed URL (via ?url=) that serves the source image on
// GET and accepts the annotated results on POST — the same endpoint for both.
export const elnUrl = encodedUrl ? decodeURIComponent(encodedUrl) : null;

export const state = {
    image: new Image(),
    canvas: null,
    ctx: null,

    lines: [],
    spots: [],
    spotSeq: 0,
    lineSeq: 0,
    imageName: "", // the loaded image's file name ("" for ELN images)
    imageSha256: null, // its SHA-256 once hashed: ties drafts and annotation files to it
    imageToken: 0, // bumped per image load, so a late hash is not applied to the next image
    draftOffered: false, // a saved draft is on offer (banner shown)

    currentLine: null, // the H/V line the label popup is open for
    popupEdit: null, // {label, hidden} before an edit, so Cancel can restore it
    selectedLabel: null, // id of the line whose label text is selected on the plate
    labelBoxes: [], // where each shown label is, {line, x, y, w, h}, canvas display px
    draggingLabel: null, // {line, startDx, startDy, px, py} while a label is dragged
    isHorizontal: true,
    lineType: "",
    addingSpots: false,
    placingLine: false, // a line tool is armed: the next click places a line

    isLocalImage: false,
    // A local image is uploaded once; later requests send only its name.
    localImageUpload: null, // Promise<string|null> for the current image's stored name

    // Drag state.
    draggingSpot: null,
    draggingLine: null,
    isDragging: false,
    dragOffsetX: 0,
    dragOffsetY: 0,
    lineDragOffsetX: 0,
    lineStart: 0, // a dragged line's position at the press
    lineDragOffsetY: 0,
    justDragged: false,

    highlightedSpot: null, // {x, y} of a result row highlighted on the canvas

    // What the plate was run in: free text, part of the annotations (saved in
    // drafts and annotation files, recorded in the CSV).
    mobilePhase: "",
    stationaryPhase: "",
    visualisation: "", // "UV light, 254 nm; potassium permanganate"

    // How spots are drawn, on screen and on the exported image (one set of
    // rules): a ring (`circles`) with a dot at the centre, and its number
    // (`numbers`). `radius` is in working-image px; null until an image is
    // loaded (resetMarkers in canvas.js gives it the default for that image).
    markers: { radius: null, circles: true, dots: true, numbers: true },

    // The optimisation (step before the analysis) that made the working image:
    // set by the optimisation screen, kept in drafts and annotation files.
    optimisation: null,

    // The latest rows from the server (numbers, Rf, labels), shown in the table
    // and used to number the spots on the image. Rf is recalculated after every
    // change (results.js).
    rows: [],
    rowOfSpot: new Map(), // spot id -> its row, as of the calculation that made `rows`
    hasResults: false, // the rows are current (nothing changed since they were made)
    rfSummary: "", // the CSV's Details sentence, for "Copy Rf summary"
    resultsTime: null, // when the last export was rendered: stamps the export names
};
