"""Turning validated annotations into results: rows, the annotated image, the CSV.

Pure functions, no request handling. The view validates the payload and
computes each spot's Rf (:func:`tlc.views.rf_from_positions`); this module

* labels a retained spot from the nearest lane marker (V-line, by |Δx|) and
  compound marker (H-line, by |Δy|) -- SI Eq. 10 and 11 -- only when that line
  is close enough to the spot (see :func:`_labelling_line`);
* orders the rows by lane label (natural order, unlabelled lanes last), then
  by Rf, highest first, and numbers them 1..n. The number is shown on the
  annotated image, in the table and in the CSV, so a crowded image stays
  readable;
* draws the annotated image: the baseline, solvent front and markers it was
  calculated from (SI 8.2), and each retained spot as a ring, a centre dot and
  its number (numbers and rings switchable; the dot stays), plus its Rf, compound and lane when full
  labels are requested;
* writes the CSV: "#" metadata lines recording how the results were made
  (SI 10.3 / 11.4), one header row and a row per spot, then the Rf summary
  sentence as a last "#" line.
"""

from __future__ import annotations

import csv
import io
import math
import re
import statistics
from typing import Any

import cv2
import numpy as np

MAX_LABEL_CHARS = 100

# BGR colours, matching the live canvas (tlc/static/tlc/js/canvas.js). Min
# and Max are yellow and magenta on a dark outline: the two differ clearly from
# each other and show on white, dark and green fluorescent plates alike (a
# green baseline nearly vanished on F254 plates under UV).
_YELLOW = (0, 214, 255)  # Min / baseline, #ffd600
_MAGENTA = (180, 0, 230)  # Max / solvent front, #e600b4
_DARK = (32, 32, 32)  # outline of Min and Max, #202020
_BLACK = (0, 0, 0)  # H-line / compound marker
_BLUE = (192, 101, 21)  # V-line / lane marker
_ORANGE = (0, 165, 255)  # spot ring
_WHITE = (255, 255, 255)


def clean_label(raw: Any) -> str:
    """A marker's label (or any text field) as a single trimmed line, or ``""``."""
    if not isinstance(raw, str):
        return ""
    return " ".join(raw.split())[:MAX_LABEL_CHARS]


# How a spot came to be, as recorded in the CSV.
SPOT_SOURCES = ("manual", "detected", "detected, moved")


def spot_source(spot: dict[str, Any]) -> str:
    """ "manual", "detected" (a Detect Spots candidate kept as proposed), or
    "detected, moved" (a candidate the user then dragged)."""
    if spot.get("auto") is True:
        return "detected, moved" if spot.get("moved") is True else "detected"
    return "manual"


def _labelling_line(
    lines: list[dict[str, Any]], axis: str, position: float, spot_size: float
) -> dict[str, Any] | None:
    """The line that labels a spot centred at ``position`` on ``axis``, or ``None``.

    ``lines`` are all of one kind. The nearest one labels the spot only if it
    is at most ``spot_size`` from the spot's centre and, where there are lines
    elsewhere, closer than half the gap to the nearest of them. Lines at the
    same position count as one.
    """
    line = min(lines, key=lambda m: abs(m[axis] - position), default=None)
    if line is None:
        return None
    distance = abs(line[axis] - position)
    gaps = [abs(other[axis] - line[axis]) for other in lines if other[axis] != line[axis]]
    if distance > spot_size or (gaps and distance >= min(gaps) / 2):
        return None
    return line


def _typical_spot_size(spots: list[tuple[Any, ...]], side: int, image_length: float) -> float:
    """The median detected box width (``side`` 0) or height (1) of ``spots``,
    else 4 % of the image's width or height."""
    sizes = [s[4][side] for s in spots if len(s) > 4 and s[4]]
    return statistics.median(sizes) if sizes else 0.04 * image_length


# Two neighbouring spots further apart in x than this belong to different lanes:
# a share of the median detected box width, or of the image width without boxes.
LANE_GAP = 0.6
LANE_GAP_WITHOUT_BOXES = 0.03


def _lane_groups(spots: list[tuple[float, float | None]], max_gap: float) -> list[int]:
    """The lane group of each spot, counted from the left.

    ``spots`` are ``(x, lane)``, where ``lane`` is the position of the V-line
    that labels the spot, or ``None``. Spots of one V-line are one group, spots
    of two V-lines never are; otherwise a gap of more than ``max_gap``
    between neighbours starts the next group.
    """
    groups = [0] * len(spots)
    group = 0
    group_lane: float | None = None
    previous: float | None = None
    for i in sorted(range(len(spots)), key=lambda i: spots[i][0]):
        x, lane = spots[i]
        if lane is not None and group_lane is not None:
            starts = lane != group_lane
        else:
            starts = previous is not None and x - previous > max_gap
        if starts:
            group += 1
            group_lane = None
        if lane is not None:
            group_lane = lane
        groups[i] = group
        previous = x
    return groups


def build_rows(
    spots: list[tuple[Any, ...]],
    markers: list[dict[str, Any]],
    image_size: tuple[float, float],
) -> list[dict[str, Any]]:
    """Assign context to each retained spot, sort, and number the rows.

    Rows follow the plate: lane groups from left to right, and from top to
    bottom (highest Rf first) within a group.

    Args:
        spots: ``(x, y, rf)``, ``(x, y, rf, source)`` or ``(x, y, rf, source,
            box)`` per retained spot, working-image px; the source defaults
            to "manual", ``box`` is the detected box's ``(width, height)`` or
            ``None``.
        markers: Validated H/V lines, each ``{"type", "x"|"y", "label"}``
            (and optionally ``"label_offset"`` and ``"label_hidden"``).
        image_size: Working image ``(width, height)``, px; 4 % of it stands in
            for the spot size when no spot has a box.

    Returns:
        Rows ``{"n", "x", "y", "rf", "lane", "compound", "source", "box"}``;
        ``lane`` is blank for an unlabelled lane or a spot no V-line labels. A
        spot no H-line labels, or one whose label is empty, is "Unknown"
        (decision D6). ``box`` is the box's mean side, or ``None``; the view
        drops it from responses.
    """
    lanes = [m for m in markers if m["type"] == "vertical"]
    compounds = [m for m in markers if m["type"] == "horizontal"]

    spot_width = _typical_spot_size(spots, 0, image_size[0])
    spot_height = _typical_spot_size(spots, 1, image_size[1])

    spot_lanes = [_labelling_line(lanes, "x", spot[0], spot_width) for spot in spots]
    has_boxes = any(len(spot) > 4 and spot[4] for spot in spots)
    groups = _lane_groups(
        [
            (spot[0], lane["x"] if lane else None)
            for spot, lane in zip(spots, spot_lanes, strict=True)
        ],
        LANE_GAP * spot_width if has_boxes else LANE_GAP_WITHOUT_BOXES * image_size[0],
    )

    rows: list[dict[str, Any]] = []
    for (x, y, rf, *rest), lane in zip(spots, spot_lanes, strict=True):
        compound = _labelling_line(compounds, "y", y, spot_height)
        box = rest[1] if len(rest) > 1 and rest[1] else None
        rows.append(
            {
                "x": x,
                "y": y,
                "rf": rf,
                "lane": lane["label"] if lane else "",
                "compound": (compound["label"] if compound else "") or "Unknown",
                "source": rest[0] if rest else "manual",
                "box": (box[0] + box[1]) / 2 if box else None,
            }
        )

    order = sorted(range(len(rows)), key=lambda i: (groups[i], -rows[i]["rf"], rows[i]["x"]))
    for n, i in enumerate(order, start=1):
        rows[i]["n"] = n
    return [rows[i] for i in order]


# ---------------------------------------------------------------------------
# Annotated image
# ---------------------------------------------------------------------------


def _text(
    image: np.ndarray,
    text: str,
    org: tuple[int, int],
    scale: float,
    thickness: int,
    color: tuple[int, int, int] = _BLACK,
    halo_color: tuple[int, int, int] = _WHITE,
) -> None:
    """Draw ``text`` with a halo (white by default), so it reads on light and dark plates.

    The halo is a dilation of the glyph mask, not a second, thicker
    ``putText``: OpenCV 5 draws text at the same weight whatever the
    thickness, so a thick white copy was painted over completely. Work is
    confined to a window around the text, which matters on 50 MP plates.
    """
    font = cv2.FONT_HERSHEY_SIMPLEX
    (width, height), baseline = cv2.getTextSize(text, font, scale, thickness)
    halo = max(2, thickness)
    x0, y0 = org[0] - 2 * halo, org[1] - height - 2 * halo
    x1, y1 = org[0] + width + 2 * halo, org[1] + baseline + 2 * halo
    ih, iw = image.shape[:2]
    cx0, cy0, cx1, cy1 = max(0, x0), max(0, y0), min(iw, x1), min(ih, y1)
    if cx1 <= cx0 or cy1 <= cy0:
        return
    mask = np.zeros((y1 - y0, x1 - x0), dtype=np.uint8)
    cv2.putText(mask, text, (org[0] - x0, org[1] - y0), font, scale, 255, thickness, cv2.LINE_AA)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * halo + 1, 2 * halo + 1))
    outline = cv2.dilate(mask, kernel)
    window = (slice(cy0 - y0, cy1 - y0), slice(cx0 - x0, cx1 - x0))
    region = image[cy0:cy1, cx0:cx1]
    region[outline[window] > 0] = halo_color
    alpha = (mask[window].astype(np.float32) / 255.0)[..., None]
    region[:] = (region * (1 - alpha) + np.array(color, np.float32) * alpha).astype(np.uint8)


def _line(
    image: np.ndarray,
    p1: tuple[int, int],
    p2: tuple[int, int],
    color: tuple[int, int, int],
    thickness: int,
    halo_color: tuple[int, int, int] = _WHITE,
) -> None:
    """A line on a thin halo (white by default), so it shows on any plate."""
    cv2.line(image, p1, p2, halo_color, thickness + 2)
    cv2.line(image, p1, p2, color, thickness)


def label_offset(marker: dict[str, Any]) -> tuple[int, int]:
    """A marker label's offset ``(dx, dy)`` from its default place, whole px."""
    dx, dy = marker.get("label_offset") or (0, 0)
    return round(dx), round(dy)


def _label_org(
    marker: dict[str, Any], org: tuple[int, int], size: tuple[int, int]
) -> tuple[int, int]:
    """Where a marker's label is drawn: its default ``org`` moved by its
    offset, kept on the image (``size`` is width, height)."""
    dx, dy = label_offset(marker)
    return (
        min(max(org[0] + dx, 0), size[0]),
        min(max(org[1] + dy, 0), size[1]),
    )


def draw_annotations(
    image: np.ndarray,
    rows: list[dict[str, Any]],
    *,
    min_y: float,
    max_y: float,
    markers: list[dict[str, Any]],
    text_scale: float = 1.0,
    full_labels: bool = False,
    spot_marks: dict[str, Any] | None = None,
) -> None:
    """Draw the analysis onto ``image`` (in place, full resolution).

    Reference lines and markers come first, so spot labels sit on top.
    Sizes scale with the image so a 3 MP and a 50 MP plate look alike;
    ``text_scale`` (the user's text-size setting) scales the text only.
    ``spot_marks`` is ``{"radius", "circles", "dots", "numbers"}`` (defaults:
    auto radius, all three on); see :func:`spot_ring_radius`.
    """
    marks = {"radius": None, "circles": True, "dots": True, "numbers": True, **(spot_marks or {})}
    text_scale = max(0.1, min(5.0, text_scale))
    height, width = image.shape[:2]
    s = max(1.0, min(height, width) / 1000.0)
    # Thin lines: 1 px per 1000 px of the shorter side, never below 1 px.
    line_t = max(1, round(min(height, width) / 1000.0))
    dot_r = max(2, round(3 * s))
    font_scale = 0.55 * s * text_scale
    text_t = max(1, round(1.5 * s * text_scale))
    pad = round(6 * s)
    row_gap = round(22 * s * text_scale)

    for y, color, name in ((min_y, _YELLOW, "Min"), (max_y, _MAGENTA, "Max")):
        _line(image, (0, int(y)), (width, int(y)), color, line_t, _DARK)
        _text(image, name, (pad, int(y) - pad), font_scale, text_t, color, _DARK)

    # V-line labels sit along the bottom; neighbouring lanes are often closer
    # than a label is wide, so a label that would overlap the previous one in
    # its row moves up a row (tlc/static/tlc/js/labels.js does the same). A
    # moved label keeps its default row, so moving one does not shift the
    # others; a hidden label is not drawn and takes no room.
    row_ends: list[int] = []
    for marker in sorted(markers, key=lambda m: (m["type"], m.get("x", 0), m.get("y", 0))):
        label = marker.get("label", "")
        shown = bool(label) and not marker.get("label_hidden")
        if marker["type"] == "horizontal":
            y = int(marker["y"])
            _line(image, (0, y), (width, y), _BLACK, line_t)
            if shown:
                org = _label_org(marker, (pad, y - pad), (width, height))
                _text(image, label, org, font_scale, text_t)
            continue
        x = int(marker["x"])
        _line(image, (x, 0), (x, height), _BLUE, line_t)
        if not shown:
            continue
        label_w = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, font_scale, text_t)[0][0]
        level = next((i for i, end in enumerate(row_ends) if x + pad > end), len(row_ends))
        if level == len(row_ends):
            row_ends.append(0)
        row_ends[level] = x + pad + label_w + pad
        org = _label_org(marker, (x + pad, height - pad - level * row_gap), (width, height))
        _text(image, label, org, font_scale, text_t, _BLUE)

    for row in rows:
        x, y = int(row["x"]), int(row["y"])
        ring = spot_ring_radius(row, marks["radius"], min(height, width))
        # A ring too small to tell from its dot, or reaching a neighbour's
        # centre, would mislead: draw the dot alone.
        collapsed = ring < 3 * dot_r or any(
            other is not row and math.hypot(other["x"] - row["x"], other["y"] - row["y"]) <= ring
            for other in rows
        )
        reach = dot_r
        # "circles" switches the ring, "dots" the centre dot. A ring that
        # collapses is drawn as its dot even when dots are off, so the spot
        # stays visible (screen: markers.js spotParts). With the ring switched
        # off by the user there is nothing to collapse, so "dots" decides.
        if marks["circles"] and not collapsed:
            cv2.circle(image, (x, y), round(ring), _ORANGE, line_t)
            reach = round(ring)
        if marks["dots"] or (marks["circles"] and collapsed):
            cv2.circle(image, (x, y), dot_r, _WHITE, -1)
            cv2.circle(image, (x, y), max(1, dot_r - 1), _ORANGE, -1)
        left = x + reach + pad
        # The number is the key into the table and CSV, so it is a little
        # larger than the other text.
        if marks["numbers"]:
            _text(image, str(row["n"]), (left, y - pad), font_scale * 1.3, text_t + 1)
        if full_labels:
            details = [f"Rf {row['rf']:.2f}", row["compound"], row["lane"]]
            for i, text in enumerate((t for t in details if t), start=1):
                _text(image, text, (left, y - pad + i * row_gap), font_scale, text_t)


def spot_ring_radius(
    row: dict[str, Any],
    requested: float | None,
    shorter_side: float,
) -> float:
    """Ring radius, working-image px: the requested one, else half the spot's
    detected box size, else 1.5 % of the image's shorter side."""
    if requested:
        return float(requested)
    box = row.get("box")
    return box / 2 if box else 0.015 * shorter_side


# ---------------------------------------------------------------------------
# CSV
# ---------------------------------------------------------------------------

# One "#" block of metadata, one header row, a row per spot, and the Rf
# summary as a last "#" line: readable by a person, and by pandas
# (``comment="#"``) or any CSV reader that skips "#" lines. Chemotion stores an
# uploaded CSV as a plain attachment and parses nothing in it (checked in
# chemotion_ELN: upload_attachment_from_third_party_app), so the layout is
# chosen for people. The summary sentence matches how Rf values are written in
# Chemotion's free-text field, e.g. "0.53 (A), 0.50 (B)", so Rf has two
# decimals there and in the column, as in the table.
CSV_HEADER = [
    "spot",
    "lane",
    "compound",
    "Rf",
    "source",
    "x_px",
    "y_px",
]
MEASUREMENT = "thin layer chromatography (TLC), CHMO:0001007"
DEFAULT_VISUALISATION = "UV-Vis in nm, staining"


def _cell(value: Any) -> str:
    """A CSV cell that spreadsheets will not evaluate as a formula.

    A semicolon is written as a comma (see ``_comment``).
    """
    text = str(value).replace(";", ",")
    if text and text[0] in "=+-@\t\r":
        return "'" + text
    return text


def details_sentence(
    rows: list[dict[str, Any]], mobile_phase: str = "", visualisation: str = ""
) -> str:
    """The Rf values as one sentence in the style of Chemotion's TLC free text.

    ``TLC (<mobile phase>); Rf (<visualisation>) = 0.53 (A)[h1], ...``;
    without a mobile phase, version 1's placeholder "solvents" stays, and
    without a visualisation "UV-Vis in nm, staining".
    """
    inline = ", ".join(f"{row['rf']:.2f} ({row['compound']})[h{row['n']}]" for row in rows)
    return (
        f"TLC ({mobile_phase or 'solvents'}); "
        f"Rf ({visualisation or DEFAULT_VISUALISATION}) = {inline}."
    )


def _comment(text: Any) -> str:
    """Text for a "#" line that a spreadsheet will not split into cells or evaluate.

    The line must stay a plain "#" comment for CSV readers, so it cannot be one
    quoted cell. Instead every separator is a comma followed by a space (a
    spreadsheet that splits at semicolons, as with German settings, then keeps
    each line of the file in its first column), a quote mark after one is a
    leading apostrophe-guard, and a quote character becomes an apostrophe. A
    cell cut at a separator then starts with a space or an apostrophe, never
    with ``= + - @``.
    """
    one_line = " ".join(str(text).split()).replace('"', "'")
    return re.sub(
        r"[,;]\s*([=+\-@]?)",
        lambda m: f", {'' if not m[1] else chr(39) + m[1]}",
        one_line,
    )


def csv_text(
    rows: list[dict[str, Any]],
    metadata: list[tuple[str, str]] | None = None,
    mobile_phase: str = "",
    visualisation: str = "",
) -> str:
    """The results CSV, as text.

    ``metadata`` is written first as ``# key: value`` lines, after the
    measurement line. ``mobile_phase`` and ``visualisation`` fill the summary.
    """
    out = io.StringIO()
    out.write(f"# measurement: {MEASUREMENT}\n")
    for key, value in metadata or []:
        out.write(f"# {_comment(key)}: {_comment(value)}\n")
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(CSV_HEADER)
    for row in rows:
        writer.writerow(
            [
                row["n"],
                _cell(row["lane"]),
                _cell(row["compound"]),
                f"{row['rf']:.2f}",  # as in the table: 0.50, not 0.5
                row.get("source", "manual"),
                f"{row['x']:.1f}",
                f"{row['y']:.1f}",
            ]
        )
    summary = details_sentence(rows, mobile_phase, visualisation)
    out.write(f"# Rf summary: {_comment(summary)}\n")
    return out.getvalue()
