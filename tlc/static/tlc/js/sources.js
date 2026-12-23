/*
 * Image sources: the ELN/local source toggle, local file upload (picker and
 * drag-and-drop), and fetching an image from the ELN.
 */

"use strict";

import { elnUrl, state } from "./state.js";
import { getCookie, notify } from "./ui-kit.js";
import { collapseImageSource, refreshUI, updateExportButtons } from "./ui.js";
import { resetForNewImage } from "./canvas.js";
import { beginImage, identifyImage } from "./annotations-io.js";
import { showOptimisation } from "./optimise.js";

export function triggerFileInput() {
    document.getElementById("local-image-input").click();
}

// Shows the chosen source's input. state.isLocalImage is left alone: it
// describes the loaded image and changes only when a new one starts its session.
export function selectImageSource(source) {
    // Without an ELN link there is nothing to load: explain instead.
    if (source === "eln" && !elnUrl) {
        const help = document.getElementById("eln-help");
        help.hidden = false;
        help.focus();
        return;
    }
    const eln = document.getElementById("eln-source-btn");
    const local = document.getElementById("local-source-btn");
    eln.classList.toggle("active", source === "eln");
    eln.classList.toggle("btn-lab-primary", source === "eln");
    eln.classList.toggle("btn-lab-outline", source !== "eln");
    local.classList.toggle("active", source === "local");
    local.classList.toggle("btn-lab-primary", source === "local");
    local.classList.toggle("btn-lab-outline", source !== "local");

    document.getElementById("local-upload-section").style.display =
        source === "local" ? "block" : "none";

    if (source === "eln") loadELNImage();
}

export function dismissElnHelp() {
    document.getElementById("eln-help").hidden = true;
    document.getElementById("eln-source-btn").focus();
}

export function handleLocalImageUpload(event) {
    const file = event.target.files[0];
    if (file) handleLocalImageFile(file);
}

export function handleLocalImageFile(file) {
    if (!file.type.startsWith("image/")) {
        notify("Please select a valid image file.", "error");
        return;
    }
    // The server's limit, passed in by the page so the two cannot disagree.
    const maxMb = Number(document.body.dataset.maxImageMb) || 25;
    if (file.size > maxMb * 1024 * 1024) {
        notify("The image must be smaller than " + maxMb + " MB.", "error");
        return;
    }
    const load = ++latestLoad;
    const reader = new FileReader();
    reader.onload = (e) => loadLocalImage(e.target.result, file.name, file, load);
    reader.readAsDataURL(file);
}

// Store the file on the server once. Resolves to its stored name, or null if
// the upload fails -- requests then fall back to sending the image inline.
function uploadLocalImage(file) {
    const form = new FormData();
    form.append("image", file, file.name);
    return fetch("/upload-image/", {
        method: "POST",
        headers: { "X-CSRFToken": getCookie("csrftoken") },
        body: form,
    })
        .then((response) => response.json().then((body) => (response.ok ? body.imagePath : null)))
        .catch(() => null);
}

// Counts image loads as they are requested. Only the latest may start a session,
// so an earlier pick that decodes later (and its upload) is dropped.
let latestLoad = 0;

// Switch to the working image and start a clean session on it: identity,
// marks, results and undo history all belong to the image before.
// Called only once the image has decoded, so a failed load changes nothing.
// `image` is the working image (see optimise.js); `optimisation` says how it
// was made from the photo. `keepPlate` keeps the plate description when the
// same photo is optimised again. Returns a promise that resolves once the image
// is hashed and its draft, if any, offered.
export function startImageSession(
    image,
    { name, label, isLocal, upload, bytes, optimisation, keepPlate = false },
) {
    const token = beginImage(name);
    state.isLocalImage = isLocal;
    state.localImageUpload = upload;
    // Marks, rows, markers, contrast and undo history all belong to the image
    // before (canvas.js).
    resetForNewImage(image, { keepPlate });
    state.optimisation = optimisation || null;
    updateExportButtons();
    collapseImageSource(label);
    refreshUI();
    return identifyImage(bytes, token); // then offer a saved draft, if any
}

function loadLocalImage(dataURL, fileName, file, load) {
    // Start the upload while the image is decoded; it is kept only if it decodes.
    const upload = file ? uploadLocalImage(file) : Promise.resolve(null);
    const image = new Image();
    image.onload = () => {
        if (load !== latestLoad) return; // superseded by a later pick
        collapseImageSource(fileName);
        const bytes = () => file.arrayBuffer();
        showOptimisation({ image, name: fileName, label: fileName, isLocal: true, upload, bytes });
        notify('Image "' + fileName + '" loaded.', "success");
    };
    image.onerror = () => notify("Failed to load image. Please try again.", "error");
    image.src = dataURL;
}

function loadELNImage() {
    if (!elnUrl) return;
    const load = ++latestLoad;
    fetch("/fetch-image/?url=" + encodeURIComponent(elnUrl))
        .then((response) => response.json())
        .then((data) => {
            if (!data.imagePath) {
                notify("ELN image not found.", "error");
                return;
            }
            const src = "/serve-image/?file_path=" + encodeURIComponent(data.imagePath);
            fetch(src).then((response) => {
                if (response.ok) {
                    const image = new Image();
                    image.onload = () => {
                        if (load !== latestLoad) return; // superseded by a later pick
                        collapseImageSource("ELN image");
                        const bytes = () => fetch(src).then((r) => (r.ok ? r.arrayBuffer() : null));
                        showOptimisation({ image, name: "", label: "ELN image", isLocal: false, upload: null, bytes });
                    };
                    image.onerror = () => notify("Error loading ELN image.", "error");
                    image.src = src;
                } else {
                    notify("Error loading ELN image.", "error");
                }
            });
        })
        .catch((error) => {
            console.error("Error fetching ELN image:", error);
            notify("Error loading ELN image.", "error");
        });
}
