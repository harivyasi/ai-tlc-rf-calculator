/*
 * The plate description: mobile phase, stationary phase and visualisation.
 * Optional text with suggestions: a fixed list plus the user's own recent
 * entries, which are kept in this browser's local storage. Visualisation may
 * hold several methods (ticked from the list, plus free text), written joined
 * by "; ".
 *
 * Storage can be missing or full (private windows, quotas); every access is
 * guarded and failure only means no recent entries.
 */

"use strict";

export const MOBILE_PHASES = [
    "cyclohexane/ethyl acetate 4:1 (v/v)",
    "dichloromethane/methanol 10:1 (v/v)",
    "water/acetonitrile 9:1 (v/v)",
];

export const STATIONARY_PHASES = [
    "silica gel 60 F254",
    "RP-18 silica gel 60 F254 (reversed phase)",
    "aluminium oxide 60 F254, basic",
];

// `label` is shown; `value` is what is written to the result (the part of the
// name before any explanation in brackets).
export const VISUALISATIONS = [
    { label: "UV light, 254 nm (fluorescence quenching)", value: "UV light, 254 nm" },
    { label: "UV light, 366 nm (fluorescence)", value: "UV light, 366 nm" },
    { label: "Seebach's reagent (phosphomolybdic acid/cerium(IV) sulfate)", value: "Seebach's reagent" },
    { label: "ceric ammonium molybdate (CAM, Hanessian's stain)", value: "ceric ammonium molybdate" },
    { label: "ninhydrin", value: "ninhydrin" },
    { label: "vanillin/sulfuric acid", value: "vanillin/sulfuric acid" },
    { label: "potassium permanganate (KMnO4)", value: "potassium permanganate" },
    { label: "iodine vapour", value: "iodine vapour" },
    { label: "2,4-dinitrophenylhydrazine (2,4-DNP)", value: "2,4-dinitrophenylhydrazine" },
    { label: "p-anisaldehyde/sulfuric acid", value: "p-anisaldehyde/sulfuric acid" },
];

export const SEPARATOR = "; ";
const RECENT_PREFIX = "tlc-recent:";
const MAX_RECENT = 8;

// The checked methods (in list order) and the free text, as one string.
export function joinVisualisation(values, free) {
    return [...values, ...(free ? [free.trim()] : [])].filter(Boolean).join(SEPARATOR);
}

// The other way: which listed methods a stored string contains, and what is
// left over as free text.
export function splitVisualisation(text) {
    const known = VISUALISATIONS.map((v) => v.value);
    const parts = String(text || "")
        .split(";")
        .map((p) => p.trim())
        .filter(Boolean);
    return {
        values: known.filter((v) => parts.includes(v)),
        free: parts.filter((p) => !known.includes(p)).join(SEPARATOR),
    };
}

// The user's recent entries for a field ("mobilePhase", ...), newest first.
export function recentEntries(field) {
    try {
        const list = JSON.parse(localStorage.getItem(RECENT_PREFIX + field) || "[]");
        return Array.isArray(list) ? list.filter((v) => typeof v === "string").slice(0, MAX_RECENT) : [];
    } catch (err) {
        return [];
    }
}

// Remember an entry the user typed (not one from the fixed list).
export function rememberEntry(field, value, fixed = []) {
    const text = String(value || "").trim();
    if (!text || fixed.includes(text)) return;
    const list = [text, ...recentEntries(field).filter((v) => v !== text)].slice(0, MAX_RECENT);
    try {
        localStorage.setItem(RECENT_PREFIX + field, JSON.stringify(list));
    } catch (err) {
        /* storage unavailable: no recent entries */
    }
}

// Recent entries first, then the fixed list, without repeats.
export function suggestions(field, fixed) {
    const recent = recentEntries(field);
    return [...recent, ...fixed.filter((v) => !recent.includes(v))];
}

// Fill a <datalist> with the suggestions for a field.
export function fillDatalist(listId, field, fixed) {
    const list = document.getElementById(listId);
    if (!list) return;
    list.innerHTML = "";
    suggestions(field, fixed).forEach((text) => {
        const option = document.createElement("option");
        option.value = text;
        list.appendChild(option);
    });
}

// Which plate fields are still empty, by their names on the page.
export function missingFields(plate) {
    const names = { mobilePhase: "mobile phase", stationaryPhase: "stationary phase", visualisation: "visualisation" };
    return Object.keys(names)
        .filter((key) => !String(plate[key] || "").trim())
        .map((key) => names[key]);
}
