"""Playwright browser tests: the whole workflow in a real browser.

Run with::

    uv run pytest e2e -v
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from playwright.sync_api import Page

# Readiness: the page sets body.dataset.imageReady once the analysis shows an
# image. A loaded photo first shows the Image Optimisation screen; these tests
# are about the analysis, so the wait also clicks "Skip image optimisation"
# (the whole photo, as in version 1) while that screen is up.
_IMAGE_READY = """() => {
    const skip = document.getElementById('optimise-skip');
    if (skip && skip.offsetParent !== null && !skip.disabled) skip.click();
    return document.body.dataset.imageReady === '1';
}"""


def _stub_cdn(page: Page) -> None:
    """Answer requests to external CDN and font hosts locally, so the suite
    never touches the network (the page itself loads nothing external)."""

    def handle(route):
        route.fulfill(status=200, content_type="text/plain", body="")

    for pattern in (
        "**cdnjs.cloudflare.com/**",
        "**cdn.jsdelivr.net/**",
        "**fonts.googleapis.com/**",
    ):
        page.route(pattern, handle)


def _serve_stub(png: bytes):
    """A /serve-image/ route handler for a stubbed ELN image: answers requests for
    "stub.png" only. The working image a real /optimise-image/ call stored
    (a local upload's) is served by the real server."""

    def handle(route):
        if "stub.png" in route.request.url:
            route.fulfill(status=200, content_type="image/png", body=png)
        else:
            route.continue_()

    return handle


def _stub_optimise(page: Page) -> None:
    """Tests that stub the ELN image at the browser never reach a real server
    file, so the Image Optimisation request for it is answered here: the whole
    photo, as "Skip image optimisation" gives. Requests for any other image
    (a local upload) go on to the real server."""
    stub = json.dumps(
        {
            "imagePath": "stub.png",
            "width": 300,
            "height": 300,
            "optimisation": {
                "skip": True,
                "corners": [[0, 0], [300, 0], [300, 300], [0, 300]],
                "perspective": False,
                "margin": 0,
                "originalSha256": "0" * 64,
                "originalName": "stub.png",
            },
        }
    )

    def handle(route):
        if (route.request.post_data_json or {}).get("imageSrc") == "stub.png":
            route.fulfill(status=200, content_type="application/json", body=stub)
        else:
            route.continue_()

    page.route("**/optimise-image/**", handle)


# Results-table columns: # | Lane | Compound | Rf.
_COLUMNS = {"n": 0, "lane": 1, "compound": 2, "rf": 3}


def _cell(page: Page, column: str, row: int = 0) -> str:
    """Text of one results-table cell, by column name."""
    cells = page.locator("#values-table tbody tr").nth(row).locator("td")
    return cells.nth(_COLUMNS[column]).inner_text().strip()


_ROWS = "() => document.querySelectorAll('#values-table tbody tr').length"


def _wait_rows(page: Page, count: int) -> None:
    """Wait for the table to show ``count`` rows (the rows follow the marks by
    themselves, a moment after the last change)."""
    page.wait_for_function(
        f"() => document.querySelectorAll('#values-table tbody tr').length === {count}"
    )


def _wait_rf(page: Page, low: float, high: float) -> float:
    """Wait for the first row's Rf to be within [low, high]; return it."""
    page.wait_for_function(
        "([lo, hi]) => { const c = document.querySelector('#values-table tbody tr td.col-rf');"
        " return !!c && Number(c.textContent) >= lo && Number(c.textContent) <= hi; }",
        arg=[low, high],
        timeout=20000,
    )
    return float(_cell(page, "rf"))


def _load_local_image_and_calculate(page: Page, base_url: str, image_path: str) -> str:
    """Run the full local-upload flow; return the first RF value in the table
    (it appears by itself: there is no Calculate button).

    With scaleFactor == 1, clicks map 1:1 to image coordinates. min at y=250,
    max at y=50, spot at y=150 gives RF = (150-250)/(50-250) = 0.5. A constant
    canvas-border offset cancels in the ratio, so the value stays 0.5.
    """
    _stub_cdn(page)
    page.goto(base_url + "/")

    page.click("#local-source-btn")
    page.set_input_files("#local-image-input", image_path)

    page.wait_for_function(_IMAGE_READY)

    canvas = page.locator("#image-canvas")
    page.click("button:has-text('Min Line')")
    canvas.click(position={"x": 150, "y": 250})
    page.click("button:has-text('Max Line')")
    canvas.click(position={"x": 150, "y": 50})
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 150, "y": 150})

    page.wait_for_selector("#values-table tbody tr", timeout=20000)
    return _cell(page, "rf")


def test_local_upload_rf(page, servers, test_image_path):
    """The core flow: upload, place Min/Max and a spot, calculate: Rf 0.5."""
    rf = _load_local_image_and_calculate(page, servers["new"], test_image_path)
    assert float(rf) == 0.5, f"RF={rf!r}"


def test_new_frontend_makes_no_spurious_fetch_on_local_load(page, servers):
    """Loading the page for a local upload fetches no remote image."""
    calls: list[str] = []
    page.on("request", lambda r: "/fetch-image/" in r.url and calls.append(r.url))
    _stub_cdn(page)
    page.goto(servers["new"] + "/")
    page.wait_for_load_state("networkidle")
    assert calls == [], f"unexpected fetch-image calls: {calls}"


def test_vertical_label_flows_to_solvent_column(page, servers, test_image_path):
    """A V-Line label must reach the lane column.

    Exercises the rewritten line-capture + popup path and the backend's
    nearest-line matching end-to-end.
    """
    _stub_cdn(page)
    page.goto(servers["new"] + "/")
    page.click("#local-source-btn")
    page.set_input_files("#local-image-input", test_image_path)
    page.wait_for_function(_IMAGE_READY)

    canvas = page.locator("#image-canvas")
    page.click("button:has-text('Min Line')")
    canvas.click(position={"x": 200, "y": 250})
    page.click("button:has-text('Max Line')")
    canvas.click(position={"x": 200, "y": 50})

    # Add a labelled vertical line via the popup.
    page.click("button:has-text('V-Line')")
    canvas.click(position={"x": 100, "y": 150})
    page.fill("#line-label", "LaneA")
    page.click("#line-popup button:has-text('Submit')")

    # One spot in the V-line's lane, one far from it: the lane label goes to
    # the first only (without boxes a line reaches 4 % of the image's width or height).
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 106, "y": 150})
    canvas.click(position={"x": 260, "y": 120})

    page.wait_for_function(
        "() => document.querySelectorAll('#values-table tbody tr').length === 2",
        timeout=20000,
    )
    lanes = [_cell(page, "lane", row) for row in (0, 1)]
    assert lanes == ["LaneA", ""], f"lane column was {lanes!r}"


def _load_with_min_max(page, base_url, image_path):
    """Load a local image and place min (y=250) and max (y=50) lines."""
    _stub_cdn(page)
    page.goto(base_url + "/")
    page.click("#local-source-btn")
    page.set_input_files("#local-image-input", image_path)
    page.wait_for_function(_IMAGE_READY)
    canvas = page.locator("#image-canvas")
    page.click("button:has-text('Min Line')")
    canvas.click(position={"x": 150, "y": 250})
    page.click("button:has-text('Max Line')")
    canvas.click(position={"x": 150, "y": 50})
    return canvas


def test_drag_spot_changes_rf(page, servers, test_image_path):
    """Dragging a spot upward must raise its RF (0.5 -> ~0.75)."""
    canvas = _load_with_min_max(page, servers["new"], test_image_path)
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 150, "y": 150})  # RF 0.5 before drag

    box = canvas.bounding_box()
    page.mouse.move(box["x"] + 150, box["y"] + 150)
    page.mouse.down()
    page.mouse.move(box["x"] + 150, box["y"] + 100, steps=10)  # drag up ~50px
    page.mouse.up()

    rf = _wait_rf(page, 0.70, 0.80)  # follows the drag by itself
    assert 0.70 <= rf <= 0.80, f"RF after drag was {rf} (expected ~0.75)"


def test_double_click_deletes_spot(page, servers, test_image_path):
    """Double-clicking a spot removes it (two spots -> one row after delete)."""
    canvas = _load_with_min_max(page, servers["new"], test_image_path)
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 110, "y": 150})
    canvas.click(position={"x": 210, "y": 150})

    canvas.dblclick(position={"x": 110, "y": 150})  # delete the first spot

    _wait_rows(page, 1)
    page.wait_for_timeout(500)  # no late second answer
    rows = page.locator("#values-table tbody tr").count()
    assert rows == 1, f"expected 1 row after deleting one of two spots, got {rows}"


def test_result_row_highlight_and_delete(page, servers, test_image_path):
    """A result row highlights its spot on click and removes it on delete."""
    canvas = _load_with_min_max(page, servers["new"], test_image_path)
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 110, "y": 150})
    canvas.click(position={"x": 210, "y": 150})
    _wait_rows(page, 2)

    first = page.locator("#values-table tbody tr").first
    first.click()
    assert "active" in (first.get_attribute("class") or ""), "row did not highlight"

    first.locator(".row-del").click()
    page.wait_for_function("() => document.querySelectorAll('#values-table tbody tr').length === 1")


def test_spot_sources_reach_the_results(page, servers, test_image_path):
    """Each spot is recorded as manual, detected, or detected then moved."""
    canvas = _load_with_min_max(page, servers["new"], test_image_path)
    scale = page.evaluate("window.scaleFactor")
    candidates = [
        {"x": 150 * scale, "y": 150 * scale, "conf": 0.6},
        {"x": 80 * scale, "y": 120 * scale, "conf": 0.5},
    ]
    page.route(
        "**/detect-spots/",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"spots": candidates, "count": 2, "roi": [0, 0, 1, 1], "model": {}}),
        ),
    )
    with page.expect_response("**/detect-spots/"):
        page.click("#detect-spots-btn")
    page.wait_for_selector("text=Suggested 2 spot(s)")
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 220, "y": 180})  # manual

    box = canvas.bounding_box()
    page.mouse.move(box["x"] + 150, box["y"] + 150)
    page.mouse.down()
    page.mouse.move(box["x"] + 150, box["y"] + 110, steps=10)  # move a detected spot

    # The rows are calculated by themselves once the marks stop changing.
    with page.expect_response(
        lambda r: (
            r.url.endswith("/calculate_rf/")
            and any(s.get("moved") for s in r.request.post_data_json["spots"])
        )
    ) as response_info:
        page.mouse.up()
    rows = response_info.value.json()["rf_values"]
    assert sorted(row["source"] for row in rows) == ["detected", "detected, moved", "manual"]


def _tall_image(tmp_path):
    """A 3000x4000 px photo: the canvas (500 px tall) shows it 8 times smaller."""
    from PIL import Image

    path = tmp_path / "tall.png"
    Image.new("RGB", (3000, 4000), "white").save(path)
    return str(path)


def _route_spots(page: Page, candidates: list[dict]) -> None:
    body = {"spots": candidates, "count": len(candidates), "roi": [0, 0, 1, 1], "model": {}}
    page.route(
        "**/detect-spots/",
        lambda route: route.fulfill(
            status=200, content_type="application/json", body=json.dumps(body)
        ),
    )


def _detect_spots(page: Page, notice: str) -> None:
    with page.expect_response("**/detect-spots/"):
        page.click("#detect-spots-btn")
    page.wait_for_selector(f"text={notice}", timeout=5000)


# The spots on the plate, in image px: [x, y, detected].
_SPOTS = """async () => {
    const { state } = await import('/static/tlc/js/state.js');
    return state.spots.map((s) => [s.x, s.y, s.auto]);
}"""


def test_close_but_distinct_candidates_are_both_proposed(page, servers, tmp_path):
    """Two nearly touching spots in one lane (60 px boxes, centres 70 px apart)
    are both proposed, however small the photo is shown (here 8 times)."""
    _load_with_min_max(page, servers["new"], _tall_image(tmp_path))
    assert page.evaluate("window.scaleFactor") == 8
    _route_spots(
        page,
        [
            {"x": 1200, "y": 1000, "conf": 0.7, "w": 60, "h": 60},
            {"x": 1200, "y": 1070, "conf": 0.6, "w": 60, "h": 60},
        ],
    )
    _detect_spots(page, "Suggested 2 spot(s)")
    assert page.evaluate(_SPOTS) == [[1200, 1000, True], [1200, 1070, True]]


def test_detected_spots_send_their_box_and_manual_spots_do_not(page, servers, tmp_path):
    """The calculation gets each detected spot's box size (w, h; the server's
    reach of a label line is the median width or height); a spot placed by hand
    has none, and the box survives undo/redo."""
    bodies = _calc_bodies(page)
    canvas = _load_with_min_max(page, servers["new"], _tall_image(tmp_path))
    _route_spots(page, [{"x": 1200, "y": 1500, "conf": 0.7, "w": 60, "h": 80}])
    _detect_spots(page, "Suggested 1 spot(s)")
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 250, "y": 200})
    _wait_rows(page, 2)
    spots = {round(s["x"]): s for s in bodies[-1]["spots"]}
    assert (spots[1200]["w"], spots[1200]["h"]) == (60, 80)
    assert all("w" not in s for x, s in spots.items() if x != 1200)
    page.click("#undo-btn")
    page.click("#redo-btn")
    page.wait_for_function("() => document.querySelectorAll('#values-table tbody tr').length === 2")
    kept = page.evaluate(
        "async () => (await import('/static/tlc/js/state.js')).state.spots.map((s) => [s.w, s.h])"
    )
    assert [60, 80] in kept


def test_two_boxes_on_one_spot_become_the_more_confident(page, servers, tmp_path):
    """The model's second box on the same spot (each centre inside the other's
    box) is dropped; the more confident box is kept, whatever the order."""
    _load_with_min_max(page, servers["new"], _tall_image(tmp_path))
    _route_spots(
        page,
        [
            {"x": 1200, "y": 1000, "conf": 0.4, "w": 60, "h": 60},
            {"x": 1203, "y": 1020, "conf": 0.8, "w": 90, "h": 100},
            {"x": 1800, "y": 1500, "conf": 0.5, "w": 60, "h": 60},
        ],
    )
    _detect_spots(page, "Suggested 2 spot(s)")
    assert page.evaluate(_SPOTS) == [[1203, 1020, True], [1800, 1500, True]]


def test_detecting_again_adds_nothing(page, servers, tmp_path):
    """A candidate on a spot already there, placed by hand or by an earlier
    run, is not added again."""
    canvas = _load_with_min_max(page, servers["new"], _tall_image(tmp_path))
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 150, "y": 125})  # about (1200, 1000) in the image
    _route_spots(
        page,
        [
            {"x": 1204, "y": 1004, "conf": 0.7, "w": 80, "h": 80},
            {"x": 1200, "y": 1500, "conf": 0.6, "w": 80, "h": 80},
        ],
    )
    _detect_spots(page, "Suggested 1 spot(s)")
    after_first = page.evaluate(_SPOTS)
    assert len(after_first) == 2 and after_first[1] == [1200, 1500, True]
    _detect_spots(page, "No new spots found")
    assert page.evaluate(_SPOTS) == after_first


def test_a_second_click_on_a_spot_places_no_second_spot(page, servers, tmp_path):
    """Placing by hand keeps its guard: a click within 12 screen px of a spot
    (in x and y) adds nothing; one further away adds a spot."""
    canvas = _load_with_min_max(page, servers["new"], _tall_image(tmp_path))
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 150, "y": 150})
    page.wait_for_timeout(600)  # two separate clicks, not a double click
    # 9 px off in x and y: inside the guard, but beyond the 12 px radius at
    # which a press picks the spot up to drag it.
    canvas.click(position={"x": 159, "y": 159})
    page.wait_for_selector("text=Spot already exists here.", timeout=5000)
    assert len(page.evaluate(_SPOTS)) == 1
    canvas.click(position={"x": 150, "y": 200})
    assert len(page.evaluate(_SPOTS)) == 2


def test_auto_detect_populates_spots(page, servers, blob_image_path):
    """Detect Spots (TLC-SpotDet) finds the drawn spots between Min and Max, and
    they flow into the RF calculation."""
    _stub_cdn(page)
    page.goto(servers["new"] + "/")
    page.click("#local-source-btn")
    page.set_input_files("#local-image-input", blob_image_path)
    page.wait_for_function(_IMAGE_READY)

    canvas = page.locator("#image-canvas")
    page.click("button:has-text('Min Line')")
    canvas.click(position={"x": 200, "y": 280})
    page.click("button:has-text('Max Line')")
    canvas.click(position={"x": 200, "y": 40})

    page.click("button:has-text('Suggest Spots')")
    _wait_rows(page, 3)


def _dot_image(tmp_path, size=(400, 300), at=(300, 80)):
    from PIL import Image, ImageDraw

    image = Image.new("RGB", size, "white")
    x, y = at
    ImageDraw.Draw(image).ellipse((x - 6, y - 6, x + 6, y + 6), fill="black")
    path = tmp_path / "dot.png"
    image.save(path)
    return str(path)


def test_deleting_vline_closes_annotation_popup(page, servers, test_image_path):
    """Deleting a just-drawn V-Line must also dismiss its annotation popup."""
    _stub_cdn(page)
    page.goto(servers["new"] + "/")
    page.click("#local-source-btn")
    page.set_input_files("#local-image-input", test_image_path)
    page.wait_for_function(_IMAGE_READY)

    page.click("button:has-text('V-Line')")
    page.locator("#image-canvas").click(position={"x": 150, "y": 150})
    # The annotation popup opens for the new line.
    page.wait_for_selector("#line-popup", state="visible")

    # Delete the line via its delete icon; the popup must close.
    page.locator(".delete-icon").first.click()
    page.wait_for_selector("#line-popup", state="hidden")
    assert page.locator(".delete-icon").count() == 0


def test_theme_toggle_switches_and_persists(page, servers):
    """The theme button flips light/dark, overrides the OS default, and persists."""
    _stub_cdn(page)
    page.goto(servers["new"] + "/")
    page.wait_for_selector("#theme-toggle")

    page.click("#theme-toggle")
    first = page.evaluate("() => document.documentElement.getAttribute('data-theme')")
    assert first in ("light", "dark")

    page.click("#theme-toggle")
    second = page.evaluate("() => document.documentElement.getAttribute('data-theme')")
    assert second in ("light", "dark") and second != first, "toggle did not flip the theme"

    # Persisted across a reload.
    page.reload()
    page.wait_for_selector("#theme-toggle")
    after = page.evaluate("() => document.documentElement.getAttribute('data-theme')")
    assert after == second, f"theme not persisted: {after!r} != {second!r}"


def test_detect_spots_needs_min_and_max(page, servers, blob_image_path):
    """Version 1's workflow: spot inference is restricted to the Min/Max band, so
    Detect Spots is disabled until both lines exist, while Detect Lines is
    available as soon as an image is loaded."""
    _stub_cdn(page)
    page.goto(servers["new"] + "/")
    assert page.locator("#detect-lines-btn").is_disabled()  # no image yet
    page.click("#local-source-btn")
    page.set_input_files("#local-image-input", blob_image_path)
    page.wait_for_function(_IMAGE_READY)

    assert not page.locator("#detect-lines-btn").is_disabled()
    assert page.locator("#detect-spots-btn").is_disabled()
    canvas = page.locator("#image-canvas")
    page.click("button:has-text('Min Line')")
    canvas.click(position={"x": 200, "y": 280})
    assert page.locator("#detect-spots-btn").is_disabled(), "Max is still missing"
    page.click("button:has-text('Max Line')")
    canvas.click(position={"x": 200, "y": 40})
    page.wait_for_function("() => !document.getElementById('detect-spots-btn').disabled")

    # The request carries the band.
    with page.expect_request("**/detect-spots/") as request_info:
        page.click("button:has-text('Suggest Spots')")
    body = request_info.value.post_data_json
    assert body["minY"] > body["maxY"], body


def _route_detect_lines(page: Page, body: dict) -> None:
    """Answer /detect-lines/ with ``body``: the model needs a real plate photo
    to find lines, so the browser side is tested against a stubbed response."""
    import json

    page.route(
        "**/detect-lines/",
        lambda route: route.fulfill(
            status=200, content_type="application/json", body=json.dumps(body)
        ),
    )


def test_detect_lines_places_min_and_max(page, servers, blob_image_path):
    """Detect Lines places editable Min/Max lines (one undo step), after which
    Detect Spots and Calculate RF work as with hand-placed lines."""
    _stub_cdn(page)
    _route_detect_lines(page, {"minY": 280, "maxY": 40, "estimated": None, "model": {}})
    page.goto(servers["new"] + "/")
    page.click("#local-source-btn")
    page.set_input_files("#local-image-input", blob_image_path)
    page.wait_for_function(_IMAGE_READY)

    page.click("#detect-lines-btn")
    page.wait_for_selector("text=Placed Min and Max", timeout=10000)
    lines = page.evaluate(
        "() => import('/static/tlc/js/state.js').then(m => "
        "m.state.lines.map(l => [l.type, Math.round(l.y)]))"
    )
    assert sorted(lines) == [["max", 40], ["min", 280]], lines

    page.click("button:has-text('Suggest Spots')")
    page.wait_for_selector("text=/Suggested \\d+ spot/", timeout=20000)
    _wait_rows(page, 3)

    # Both lines came from one detection, so a single undo removes both.
    page.click("#undo-btn")
    page.click("#undo-btn")  # the spot batch, then the line pair
    remaining = page.evaluate(
        "() => import('/static/tlc/js/state.js').then(m => m.state.lines.length)"
    )
    assert remaining == 0, remaining


def test_detect_lines_warns_when_one_line_is_estimated(page, servers, blob_image_path):
    _stub_cdn(page)
    _route_detect_lines(page, {"minY": 270, "maxY": 30.0, "estimated": "max", "model": {}})
    page.goto(servers["new"] + "/")
    page.click("#local-source-btn")
    page.set_input_files("#local-image-input", blob_image_path)
    page.wait_for_function(_IMAGE_READY)

    page.click("#detect-lines-btn")
    page.wait_for_selector("text=is an estimate", timeout=10000)


def test_eln_load_fetches_the_image_once(page, servers, test_image_path):
    """Opening the tool from the ELN fetches the image exactly once.

    /fetch-image/ and /serve-image/ are stubbed so no real (SSRF-guarded)
    network request is made; only the number of fetch-image calls is compared.
    """
    png = Path(test_image_path).read_bytes()
    calls: list[str] = []

    page.route(
        "**/fetch-image/**",
        lambda route: (
            calls.append(route.request.url),
            route.fulfill(
                status=200, content_type="application/json", body='{"imagePath": "stub.png"}'
            ),
        )[1],
    )
    page.route(
        "**/serve-image/**",
        _serve_stub(png),
    )
    _stub_cdn(page)
    _stub_optimise(page)

    page.goto(servers["new"] + "/?url=http%3A%2F%2Feln.example%2Fplate.png")
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(500)
    assert len(calls) == 1, f"fetch-image calls={len(calls)}"


# --- Touch / pointer support ------------------------------------------------
# These use a touch-enabled browser context (the default `page` fixture has
# none). They exercise the Pointer Events path: a tap adds a spot, a touch drag
# moves one, and a double-tap deletes one.


def _touch_page(browser, servers, image_path):
    """A touch-enabled page loaded with an image and min/max lines."""
    context = browser.new_context(viewport={"width": 1600, "height": 1200}, has_touch=True)
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    canvas = _load_with_min_max(page, servers["new"], image_path)
    return context, page, canvas, errors


def test_touch_tap_adds_and_double_tap_deletes_spot(browser, servers, test_image_path):
    """Touch: two taps add two spots; a double-tap removes one (1 row remains)."""
    context, page, canvas, errors = _touch_page(browser, servers, test_image_path)
    try:
        box = canvas.bounding_box()
        page.click("button:has-text('Add Spots')")
        page.touchscreen.tap(box["x"] + 110, box["y"] + 150)  # add spot A
        page.touchscreen.tap(box["x"] + 210, box["y"] + 150)  # add spot B
        page.touchscreen.tap(box["x"] + 110, box["y"] + 150)  # 1st tap on A
        page.touchscreen.tap(box["x"] + 110, box["y"] + 150)  # 2nd tap -> delete A

        _wait_rows(page, 1)
        page.wait_for_timeout(500)
        rows = page.locator("#values-table tbody tr").count()
        assert rows == 1, f"expected 1 spot after tap-add x2 + double-tap delete, got {rows}"
        assert not errors, f"JS errors: {errors}"
    finally:
        context.close()


def test_touch_drag_moves_spot(browser, servers, test_image_path):
    """Touch drag (synthetic touch PointerEvents) raises a spot's RF 0.5 -> ~0.75."""
    context, page, canvas, errors = _touch_page(browser, servers, test_image_path)
    try:
        page.click("button:has-text('Add Spots')")
        page.touchscreen.tap(canvas.bounding_box()["x"] + 150, canvas.bounding_box()["y"] + 150)

        # A touch drag from y=150 up to y=100 via the pointer handlers directly.
        page.evaluate(
            """({y0, y1}) => {
                const c = document.getElementById('image-canvas');
                const r = c.getBoundingClientRect();
                const pe = (t, cy) => new PointerEvent(t, {
                    pointerId: 1, pointerType: 'touch', bubbles: true,
                    clientX: r.left + 150, clientY: r.top + cy,
                });
                c.dispatchEvent(pe('pointerdown', y0));
                c.dispatchEvent(pe('pointermove', (y0 + y1) / 2));
                c.dispatchEvent(pe('pointermove', y1));
                c.dispatchEvent(pe('pointerup', y1));
            }""",
            {"y0": 150, "y1": 100},
        )

        rf = _wait_rf(page, 0.70, 0.80)
        assert 0.70 <= rf <= 0.80, f"RF after touch drag was {rf} (expected ~0.75)"
        assert not errors, f"JS errors: {errors}"
    finally:
        context.close()


def test_text_scale_is_sent_in_payload_and_persists(page, servers, test_image_path):
    """The annotation text-size % flows into the calculate_rf payload (as a
    fraction) and the preference survives a reload."""
    sent: list[str | None] = []
    page.on(
        "request",
        lambda r: sent.append(r.post_data) if r.url.endswith("/calculate_rf/") else None,
    )
    canvas = _load_with_min_max(page, servers["new"], test_image_path)
    page.fill("#text-scale", "250")
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 150, "y": 150})
    page.wait_for_selector("#values-table tbody tr", timeout=20000)

    bodies = [b.replace(" ", "") for b in sent if b]
    assert any('"textScale":2.5' in b for b in bodies), f"textScale missing/wrong: {bodies}"

    page.reload()
    page.wait_for_selector("#text-scale")
    assert page.locator("#text-scale").input_value() == "250", "text-size preference not persisted"


# --- Additional UI-behaviour coverage --------------------------------------


def test_reset_clears_annotations_and_the_table(page, servers, test_image_path):
    """Reset empties the results table and says what it waits for again."""
    canvas = _load_with_min_max(page, servers["new"], test_image_path)
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 150, "y": 150})
    _wait_rows(page, 1)

    page.click("[data-action='resetCanvas']")
    _wait_rows(page, 0)
    assert page.inner_text("#results-hint") == "Place Min and Max"
    assert page.locator("#export-row [data-action='saveCSV']").is_disabled()


def test_horizontal_label_flows_to_compound_column(page, servers, test_image_path):
    """An H-Line label reaches the compound column (mirrors the V-Line path)."""
    _stub_cdn(page)
    page.goto(servers["new"] + "/")
    page.click("#local-source-btn")
    page.set_input_files("#local-image-input", test_image_path)
    page.wait_for_function(_IMAGE_READY)

    canvas = page.locator("#image-canvas")
    page.click("button:has-text('Min Line')")
    canvas.click(position={"x": 150, "y": 250})
    page.click("button:has-text('Max Line')")
    canvas.click(position={"x": 150, "y": 50})
    page.click("button:has-text('H-Line')")
    canvas.click(position={"x": 150, "y": 150})
    page.fill("#line-label", "CompoundZ")
    page.click("#line-popup button:has-text('Submit')")
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 150, "y": 160})  # within 4 % of the height of the H-line

    page.wait_for_selector("#values-table tbody tr", timeout=20000)
    compound = _cell(page, "compound")
    assert compound == "CompoundZ", f"compound column was {compound!r}"


def test_help_drawer_toggles_open_and_closed(page, servers, test_image_path):
    """The Help button opens and closes the help drawer via its visible close button."""
    _stub_cdn(page)
    page.goto(servers["new"] + "/")
    page.locator("[data-action='toggleHelp']").first.click()  # toolbar Help button
    page.wait_for_function(
        "() => document.getElementById('help-drawer').classList.contains('open')"
    )
    # The close button must be a visible control (regression: it was white-on-white,
    # so the user got stuck with no way out).
    close_btn = page.locator("#help-drawer .help-close")
    assert close_btn.is_visible(), "help drawer has no visible close button"
    close_btn.click()
    page.wait_for_function(
        "() => !document.getElementById('help-drawer').classList.contains('open')"
    )


def test_escape_closes_help_drawer(page, servers, test_image_path):
    """Pressing Escape closes the help drawer (it was previously inescapable)."""
    _stub_cdn(page)
    page.goto(servers["new"] + "/")
    page.locator("[data-action='toggleHelp']").first.click()
    page.wait_for_function(
        "() => document.getElementById('help-drawer').classList.contains('open')"
    )
    page.keyboard.press("Escape")
    page.wait_for_function(
        "() => !document.getElementById('help-drawer').classList.contains('open')"
    )


def test_escape_closes_line_popup(page, servers, test_image_path):
    """Pressing Escape hides the open line-label popup (keydown handler)."""
    canvas = _load_with_min_max(page, servers["new"], test_image_path)
    page.click("button:has-text('V-Line')")
    canvas.click(position={"x": 120, "y": 150})
    page.wait_for_selector("#line-popup", state="visible")
    page.keyboard.press("Escape")
    page.wait_for_selector("#line-popup", state="hidden")


def test_image_source_collapses_on_load_and_reexpands(page, servers, test_image_path):
    """The source card collapses once an image loads and re-expands on click."""
    _stub_cdn(page)
    page.goto(servers["new"] + "/")
    page.click("#local-source-btn")
    page.set_input_files("#local-image-input", test_image_path)
    page.wait_for_function(_IMAGE_READY)
    page.wait_for_function(
        "() => document.getElementById('source-body').classList.contains('hidden')"
    )

    page.click("#source-change")  # the "Change" button re-expands the source card
    page.wait_for_function(
        "() => !document.getElementById('source-body').classList.contains('hidden')"
    )


def test_line_buttons_sit_in_the_margin_at_the_lines_end(page, servers, wide_image_path):
    """Item 5: a line runs out into the margin around the image, and its
    edit/delete buttons sit there at the line's end -- never over the image --
    also when the canvas is CSS-scaled (a wide image on a narrow page)."""
    _stub_cdn(page)
    page.set_viewport_size({"width": 700, "height": 900})
    page.goto(servers["new"] + "/")
    page.click("#local-source-btn")
    page.set_input_files("#local-image-input", wide_image_path)
    page.wait_for_function(_IMAGE_READY)
    page.click("#toolbar-toggle")  # phones: the tools start folded

    canvas = page.locator("#image-canvas")
    scaled = page.evaluate(
        "() => { const c = document.getElementById('image-canvas');"
        " return c.clientWidth < c.width; }"
    )
    assert scaled, "canvas is not CSS-scaled here; the test would not exercise the scaled path"

    cb = canvas.bounding_box()
    page.click("button:has-text('Min Line')")
    canvas.click(position={"x": cb["width"] * 0.5, "y": cb["height"] * 0.92})  # low line
    page.click("button:has-text('H-Line')")
    canvas.click(position={"x": cb["width"] * 0.5, "y": cb["height"] * 0.4})
    page.click("#line-popup button:has-text('Submit')")
    page.click("button:has-text('V-Line')")
    canvas.click(position={"x": cb["width"] * 0.3, "y": cb["height"] * 0.5})
    page.click("#line-popup button:has-text('Submit')")

    cb = canvas.bounding_box()  # again: the hint above may have changed height
    icons = page.locator(".delete-icon")
    assert icons.count() == 5  # Min: cross; H and V: cross + pencil each
    for i in range(icons.count()):
        ib = icons.nth(i).bounding_box()
        overlaps = (
            ib["x"] < cb["x"] + cb["width"]
            and ib["x"] + ib["width"] > cb["x"]
            and ib["y"] < cb["y"] + cb["height"]
            and ib["y"] + ib["height"] > cb["y"]
        )
        assert not overlaps, f"button {i} is over the image: {ib} vs {cb}"

    # The Min line's cross: right of the image, level with the line.
    cross = page.locator(".delete-icon:not(.edit-icon)").first.bounding_box()
    assert cross["x"] >= cb["x"] + cb["width"], (cross, cb)
    assert abs(cross["y"] + cross["height"] / 2 - (cb["y"] + cb["height"] * 0.92)) < 4
    # A vertical line's buttons: above the image, over the line.
    vertical = page.locator(".delete-icon:not(.edit-icon)").nth(2).bounding_box()
    assert vertical["y"] + vertical["height"] <= cb["y"]
    assert abs(vertical["x"] + vertical["width"] / 2 - (cb["x"] + cb["width"] * 0.3)) < 4


# --- Undo / redo ------------------------------------------------------------


def test_undo_redo_spot_edits(page, servers, test_image_path):
    """Undo removes the last edit and redo re-applies it; recalculating reflects
    the current spots. Undo/redo buttons enable/disable correctly."""
    canvas = _load_with_min_max(page, servers["new"], test_image_path)
    # Placing Min + Max already produced undoable history.
    assert not page.locator("#undo-btn").is_disabled()
    assert page.locator("#redo-btn").is_disabled()

    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 130, "y": 150})
    canvas.click(position={"x": 210, "y": 150})
    page.wait_for_selector("#values-table tbody tr", timeout=20000)
    assert page.locator("#values-table tbody tr").count() == 2

    # Undo drops the second spot; recalculate -> 1 row.
    page.click("#undo-btn")
    assert not page.locator("#redo-btn").is_disabled()
    page.wait_for_function("() => document.querySelectorAll('#values-table tbody tr').length === 1")

    # Redo brings it back; recalculate -> 2 rows.
    page.click("#redo-btn")
    page.wait_for_function("() => document.querySelectorAll('#values-table tbody tr').length === 2")


def test_undo_keyboard_shortcut(page, servers, test_image_path):
    """Ctrl+Z undoes the last edit (a placed spot)."""
    canvas = _load_with_min_max(page, servers["new"], test_image_path)
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 130, "y": 150})
    canvas.click(position={"x": 210, "y": 150})
    page.keyboard.press("Control+z")  # undo the 2nd spot
    page.wait_for_selector("#values-table tbody tr", timeout=20000)
    assert page.locator("#values-table tbody tr").count() == 1


def test_unmarked_lane_blank_compound_unknown_in_table(page, servers, test_image_path):
    """With no V-Line/H-Line, the results table shows a blank lane (Mixture) and
    an "Unknown" compound (Substance) — the lane name is not invented."""
    canvas = _load_with_min_max(page, servers["new"], test_image_path)
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 150, "y": 150})
    page.wait_for_selector("#values-table tbody tr", timeout=20000)
    assert _cell(page, "lane") == "", "unmarked lane should be blank"
    assert _cell(page, "compound") == "Unknown"


# --- Export buttons: downloads vs ELN uploads --------------------------------

_EXPORT_VISIBLE = (
    "() => Array.from(document.querySelectorAll('#export-row .lab-btn'))"
    ".filter((b) => b.offsetParent !== null).length"
)


def test_min_above_max_is_explained_not_computed(page, servers, test_image_path):
    """SI Eq. 4: the baseline must lie below the solvent front. Swapped lines
    get the server's explanation instead of a generic failure."""
    _stub_cdn(page)
    page.goto(servers["new"] + "/")
    page.click("#local-source-btn")
    page.set_input_files("#local-image-input", test_image_path)
    page.wait_for_function(_IMAGE_READY)

    canvas = page.locator("#image-canvas")
    page.click("button:has-text('Min Line')")
    canvas.click(position={"x": 150, "y": 50})  # Min near the top: wrong
    page.click("button:has-text('Max Line')")
    canvas.click(position={"x": 150, "y": 250})
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 150, "y": 150})
    page.wait_for_selector("text=baseline below", timeout=10000)
    assert page.locator("#values-table tbody tr").count() == 0


# --- Labels, table and drawing -----------------------------------------------------

_LINES = (
    "() => import('/static/tlc/js/state.js').then(m => m.state.lines.map(l => [l.type, l.label]))"
)


def _add_marker(page, canvas, button, x, y, text=""):
    page.click(f"button:has-text('{button}')")
    canvas.click(position={"x": x, "y": y})
    page.fill("#line-label", text)
    page.click("#line-popup button:has-text('Submit')")


def test_min_max_buttons_hide_once_placed(page, servers, test_image_path):
    """Item 4: Min/Max are singletons, moved by dragging, so their buttons go
    away once placed and come back if the line is deleted (or undone)."""
    _stub_cdn(page)
    page.goto(servers["new"] + "/")
    page.click("#local-source-btn")
    page.set_input_files("#local-image-input", test_image_path)
    page.wait_for_function(_IMAGE_READY)
    canvas = page.locator("#image-canvas")

    page.click("#min-line-btn")
    canvas.click(position={"x": 150, "y": 250})
    assert page.locator("#min-line-btn").is_hidden()
    assert page.locator("#max-line-btn").is_visible()
    page.click("#max-line-btn")
    canvas.click(position={"x": 150, "y": 50})
    assert page.locator("#max-line-btn").is_hidden()

    page.locator(".delete-icon:not(.edit-icon)").first.click()  # the Min line's cross
    page.wait_for_selector("#min-line-btn", state="visible")
    page.click("#undo-btn")
    page.wait_for_selector("#min-line-btn", state="hidden")


def test_h_line_is_drawn_black(page, servers, test_image_path):
    """Item 5: the H-line was purple, which read as grey on green plates."""
    canvas = _load_with_min_max(page, servers["new"], test_image_path)
    _add_marker(page, canvas, "H-Line", 150, 150, "SM")
    # Darkest opaque pixel in a short column across the line (the click may land
    # a pixel off, and the line's edges are anti-aliased against its halo).
    column = _pixels(page, 200, 140, 1, 20)
    darkest = min(max(p[:3]) for p in column if p[3] > 200)
    assert darkest < 40, f"darkest H-line pixel is {darkest}, expected black"


def test_one_label_per_line_reaches_table_and_can_be_edited(page, servers, test_image_path):
    """Items 6 and 7: each line has one label (typed, or picked from the
    suggestions); it can be edited afterwards (pencil icon), and Cancel on an
    edit changes nothing."""
    canvas = _load_with_min_max(page, servers["new"], test_image_path)
    _add_marker(page, canvas, "H-Line", 150, 165, "SM-1")
    # The old type lists are now the suggestions of the one input, by line kind.
    page.click("button:has-text('V-Line')")
    canvas.click(position={"x": 100, "y": 150})
    assert page.locator("#line-popup select").count() == 0  # no separate type
    assert page.locator("#line-label-name").inner_text() == "Lane"
    assert page.get_attribute("#line-label", "list") == "line-label-list"
    options = page.locator("#line-label-list option").evaluate_all("o => o.map(e => e.value)")
    assert "product 2" in options and "expected product" not in options, options
    page.fill("#line-label", "R1")
    page.click("#line-popup button:has-text('Submit')")

    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 106, "y": 170})  # in the V-line's lane (within ~4 % of the width)
    page.wait_for_selector("#values-table tbody tr", timeout=20000)
    headers = page.locator("#values-table thead th").all_inner_texts()
    assert headers[:3] == ["#", "Lane", "Compound"], headers
    assert (_cell(page, "lane"), _cell(page, "compound")) == ("R1", "SM-1")

    # Edit the H-line: the popup opens pre-filled with a Compound field (whose
    # suggestions are the compound words); the table follows the new label.
    page.locator(".edit-icon").first.click()
    assert page.locator("#line-label-name").inner_text() == "Compound"
    assert page.input_value("#line-label") == "SM-1"
    options = page.locator("#line-label-list option").evaluate_all("o => o.map(e => e.value)")
    assert "expected product" in options and "product 2" not in options, options
    page.fill("#line-label", "confirmed product")
    page.click("#line-popup button:has-text('Submit')")
    page.wait_for_function(
        "() => document.querySelector('#values-table tbody tr td:nth-child(3)')"
        ".textContent === 'confirmed product'"
    )
    assert ["horizontal", "confirmed product"] in page.evaluate(_LINES)

    # Undo restores the previous label.
    page.click("#undo-btn")
    assert ["horizontal", "SM-1"] in page.evaluate(_LINES)

    # Cancel on an edit leaves the label as it was.
    page.locator(".edit-icon").first.click()
    page.fill("#line-label", "discarded")
    page.click("#line-popup button:has-text('Cancel')")
    assert ["horizontal", "SM-1"] in page.evaluate(_LINES)

    # Typed entries come back as suggestions next time (kept in this browser).
    page.locator(".edit-icon").first.click()
    options = page.locator("#line-label-list option").evaluate_all("o => o.map(e => e.value)")
    assert options[0] == "SM-1", options
    page.click("#line-popup button:has-text('Cancel')")


def test_table_is_numbered_by_position_and_compact(page, servers, test_image_path):
    """Item 9: rows by lane from left to right, whatever the labels, highest Rf
    first within a lane, numbered continuously across lanes, like the image;
    no Status column and no type columns; the table is as wide as its content."""
    canvas = _load_with_min_max(page, servers["new"], test_image_path)
    _add_marker(page, canvas, "V-Line", 250, 150, "Lane 1")
    _add_marker(page, canvas, "V-Line", 60, 150, "Lane 2")
    page.click("button:has-text('Add Spots')")
    for x, y in ((260, 150), (70, 100), (70, 200)):  # beside the V-lines, not on them
        canvas.click(position={"x": x, "y": y})
    page.wait_for_selector("#values-table tbody tr >> nth=2", timeout=20000)

    rows = [(_cell(page, "n", i), _cell(page, "lane", i), _cell(page, "rf", i)) for i in range(3)]
    assert rows == [("1", "Lane 2", "0.75"), ("2", "Lane 2", "0.25"), ("3", "Lane 1", "0.50")]
    headers = page.locator("#values-table thead th:visible").all_inner_texts()
    assert headers[:3] == ["#", "Lane", "Compound"], headers
    assert "Status" not in headers and "Lane type" not in headers, headers
    table_w = page.locator("#values-table").bounding_box()["width"]
    panel_w = page.locator(".table-scroll").bounding_box()["width"]
    assert table_w <= panel_w, (table_w, panel_w)


def test_csv_download_is_the_server_file(page, servers, test_image_path):
    """The CSV comes from the server, with the table's columns in the table's
    order, the CHMO header line, and labels properly quoted."""
    canvas = _load_with_min_max(page, servers["new"], test_image_path)
    _add_marker(page, canvas, "V-Line", 150, 150, "A, crude")
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 160, "y": 100})  # in the V-line's lane
    page.wait_for_selector("#values-table tbody tr", timeout=20000)

    with page.expect_download() as info:
        page.click("[data-action='saveCSV']")
    text = Path(info.value.path()).read_text(encoding="utf-8")
    lines = text.splitlines()
    # "#" metadata first, then one header row, the spot rows, the summary last.
    assert lines[0] == "# measurement: thin layer chromatography (TLC), CHMO:0001007"
    assert any(line.startswith("# working image sha256: ") for line in lines)
    assert lines[-1].startswith("# Rf summary: TLC (solvents), Rf (") and "0.75" in lines[-1]
    data = [line for line in lines if not line.startswith("#")]
    assert data == [
        "spot,lane,compound,Rf,source,x_px,y_px",
        '1,"A, crude",Unknown,0.75,manual,160.0,99.7',
    ], data


def test_full_labels_are_drawn_on_screen_and_asked_for_on_export(page, servers, test_image_path):
    """Item 8: numbers only by default; "full labels" adds Rf, compound and lane
    next to each number, on the image on screen and in the exported image
    (labelMode reaches the server with the export)."""
    canvas = _load_with_min_max(page, servers["new"], test_image_path)
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 150, "y": 150})
    _wait_rows(page, 1)
    with page.expect_request("**/calculate_rf/") as info:
        page.click("[data-action='saveCSV']")
    assert info.value.post_data_json["labelMode"] == "numbers"
    assert info.value.post_data_json["render"] is True

    assert [t for t in _texts(page) if t.startswith("Rf ")] == []
    page.check("#label-full")
    # On screen: the Rf and the compound under the number, not only the number.
    assert {"1", "Rf 0.50", "Unknown"} <= set(_texts(page))
    page.uncheck("#label-full")
    assert "Rf 0.50" not in _texts(page)
    page.check("#label-full")
    with page.expect_request("**/calculate_rf/") as info:
        page.click("[data-action='saveCSV']")
    assert info.value.post_data_json["labelMode"] == "full"


# --- Local image uploaded once -------------------------------------------------


def test_local_image_is_uploaded_once_then_referenced(page, servers, test_image_path):
    """The image travels once; detection and calculation send only its name."""
    uploads, bodies = [], []
    page.on("request", lambda r: "/upload-image/" in r.url and uploads.append(r))
    page.on(
        "request",
        lambda r: (
            any(p in r.url for p in ("/calculate_rf/", "/detect-"))
            and bodies.append(r.post_data_json)
        ),
    )
    canvas = _load_with_min_max(page, servers["new"], test_image_path)
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 150, "y": 150})
    page.click("button:has-text('Suggest Spots')")
    page.wait_for_selector("text=/Suggested \\d+ spot|No new spots/", timeout=20000)
    page.wait_for_selector("#values-table tbody tr", timeout=20000)

    assert len(uploads) == 1
    assert len(bodies) >= 2  # the detection, and the rows that follow the spot
    for body in bodies:
        assert body["imageData"] is None and body["imageSrc"].endswith(".png"), body
    assert float(_cell(page, "rf")) == 0.5


def test_failed_upload_falls_back_to_sending_the_image(page, servers, test_image_path):
    page.route("**/upload-image/", lambda route: route.fulfill(status=500, body="{}"))
    bodies = []
    optimise_bodies = []
    page.on(
        "request",
        lambda r: "/optimise-image/" in r.url and optimise_bodies.append(r.post_data_json),
    )
    page.on("request", lambda r: "/calculate_rf/" in r.url and bodies.append(r.post_data_json))
    canvas = _load_with_min_max(page, servers["new"], test_image_path)
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 150, "y": 150})
    page.wait_for_selector("#values-table tbody tr", timeout=20000)
    # The photo goes inline once, with the optimisation request; that stores the
    # working image, which the calculation then refers to by name.
    assert optimise_bodies[0]["imageData"].startswith("data:image/"), (
        "fallback did not send the image"
    )
    assert bodies[0]["imageData"] is None and bodies[0]["imageSrc"].endswith(".png")
    assert float(_cell(page, "rf")) == 0.5


def test_placing_a_line_across_another_does_not_move_it(page, servers, test_image_path):
    """With a line tool armed, clicking where it crosses an existing line places
    the new line only. It used to start a drag of the existing line too (nudging
    it) and the post-drag guard then swallowed the next click."""
    canvas = _load_with_min_max(page, servers["new"], test_image_path)
    _add_marker(page, canvas, "H-Line", 150, 150, "SM")
    before = page.evaluate(_LINES.replace("[l.type, l.label]", "[l.type, l.y]"))
    _add_marker(page, canvas, "V-Line", 100, 150, "R1")  # right on the H-line
    after = page.evaluate(_LINES.replace("[l.type, l.label]", "[l.type, l.y]"))
    assert after[:3] == before, (before, after)
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 115, "y": 170})  # immediately: must not be swallowed
    assert (
        page.evaluate("() => import('/static/tlc/js/state.js').then(m => m.state.spots.length)")
        == 1
    )


# --- Annotation files and drafts ---------------------------------------------


def _annotate_and_calculate(page, canvas):
    page.click("button:has-text('Min Line')")
    canvas.click(position={"x": 150, "y": 250})
    page.click("button:has-text('Max Line')")
    canvas.click(position={"x": 150, "y": 50})
    _add_marker(page, canvas, "V-Line", 120, 150, text="Lane A")
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 126, "y": 150})  # in the V-line's lane
    canvas.click(position={"x": 126, "y": 100})
    _wait_rows(page, 2)


def _load_local(page, servers, image_path):
    _stub_cdn(page)
    page.goto(servers["new"] + "/")
    page.click("#local-source-btn")
    page.set_input_files("#local-image-input", image_path)
    page.wait_for_function(_IMAGE_READY)
    page.wait_for_function("() => document.body.dataset.imageIdentified === '1'")
    return page.locator("#image-canvas")


def test_annotations_export_and_reopen(page, servers, test_image_path, tmp_path):
    """Downloaded annotations reopen onto the same image and give the same Rf."""
    canvas = _load_local(page, servers, test_image_path)
    _annotate_and_calculate(page, canvas)
    before = [_cell(page, "rf", row) for row in range(2)]

    with page.expect_download() as download_info:
        page.click("[data-action='saveAnnotations']")
    path = tmp_path / "annotations.json"
    download_info.value.save_as(path)
    data = json.loads(path.read_text())
    assert data["format"] == "tlc-rf-annotations" and data["version"] == 1
    assert len(data["image"]["sha256"]) == 64
    assert [line["type"] for line in data["lines"]] == ["min", "max", "vertical"]
    assert data["lines"][2]["label"] == "Lane A"
    assert not {"text", "kind"} & set(data["lines"][2])
    assert [spot["source"] for spot in data["spots"]] == ["manual", "manual"]

    page.click("[data-action='resetCanvas']")
    page.set_input_files("#annotations-input", str(path))
    page.wait_for_selector("text=Annotations opened.")
    _wait_rows(page, 2)  # the rows come back by themselves
    assert [_cell(page, "rf", row) for row in range(2)] == before
    assert _cell(page, "lane") == "Lane A"


def test_annotations_for_another_image_are_refused(page, servers, test_image_path, tmp_path):
    canvas = _load_local(page, servers, test_image_path)  # hashed: the check is real
    other = {
        "format": "tlc-rf-annotations",
        "version": 1,
        "image": {"name": "other.jpg", "sha256": "0" * 64},
        "rotation": 0,
        "fineRotation": 0,
        "plateRegion": None,
        "lines": [{"type": "min", "y": 250}],
        "spots": [],
    }
    path = tmp_path / "other.json"
    path.write_text(json.dumps(other))
    page.set_input_files("#annotations-input", str(path))
    page.wait_for_selector('text=belong to a different image ("other.jpg")')
    assert canvas.is_visible()
    assert page.evaluate("() => document.querySelectorAll('#values-table tbody tr').length") == 0


def test_invalid_annotation_file_is_explained(page, servers, test_image_path, tmp_path):
    _load_local(page, servers, test_image_path)
    path = tmp_path / "notes.json"
    path.write_text('{"hello": 1}')
    page.set_input_files("#annotations-input", str(path))
    page.wait_for_selector("text=This is not a TLC annotation file.")


def test_draft_is_offered_after_reload_and_restores(page, servers, test_image_path):
    """Work survives a reload: loading the same image offers the draft; it is
    never restored by itself."""
    canvas = _load_local(page, servers, test_image_path)
    _annotate_and_calculate(page, canvas)
    page.reload()
    canvas = _load_local(page, servers, test_image_path)
    page.wait_for_selector("#draft-banner:not([hidden])")
    assert "2 spots" in page.inner_text("#draft-text")
    assert page.evaluate("() => document.querySelectorAll('#values-table tbody tr').length") == 0
    page.click("[data-action='restoreDraft']")
    page.wait_for_selector("text=Annotations restored.")
    assert page.locator("#draft-banner").is_hidden()
    _wait_rows(page, 2)


def test_reset_and_discard_delete_the_draft(page, servers, test_image_path):
    canvas = _load_local(page, servers, test_image_path)
    _annotate_and_calculate(page, canvas)
    page.click("[data-action='resetCanvas']")
    page.reload()
    _load_local(page, servers, test_image_path)  # hashed: a draft would be offered now
    assert page.locator("#draft-banner").is_hidden()

    canvas = page.locator("#image-canvas")
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 150, "y": 150})
    page.reload()
    _load_local(page, servers, test_image_path)
    page.wait_for_selector("#draft-banner:not([hidden])")
    page.click("[data-action='discardDraft']")
    page.reload()
    _load_local(page, servers, test_image_path)
    assert page.locator("#draft-banner").is_hidden()


def test_phone_width_fits_and_taps_land_where_shown(browser, servers, tmp_path):
    """At 360 px nothing scrolls sideways; the canvas is scaled down to fit and
    a tap still lands on the image point shown under it."""
    page = browser.new_page(viewport={"width": 360, "height": 800})
    _stub_cdn(page)
    page.goto(servers["new"] + "/")
    page.click("#local-source-btn")
    page.set_input_files("#local-image-input", _dot_image(tmp_path, size=(600, 400), at=(300, 200)))
    page.wait_for_function(_IMAGE_READY)
    assert page.evaluate("document.documentElement.scrollWidth - window.innerWidth") == 0
    page.click("#toolbar-toggle")  # phones: the tools start folded

    canvas = page.locator("#image-canvas")
    box = canvas.bounding_box()
    assert box["width"] < 360  # scaled down from its 600 px
    h = box["height"]
    page.click("button:has-text('Min Line')")
    canvas.click(position={"x": box["width"] / 2, "y": h * 0.8})
    page.click("button:has-text('Max Line')")
    canvas.click(position={"x": box["width"] / 2, "y": h * 0.2})
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": box["width"] * 0.3, "y": h * 0.5})
    page.wait_for_selector("#values-table tbody tr")
    assert float(_cell(page, "rf")) == 0.5
    assert page.evaluate("document.documentElement.scrollWidth - window.innerWidth") == 0
    # Item 2: the toolbar is a strip above the image, not a column beside it.
    toolbar = page.locator("#toolbar").bounding_box()
    assert toolbar["y"] + toolbar["height"] <= canvas.bounding_box()["y"]
    assert toolbar["width"] <= 360
    page.close()


# --- Review fixes: image loads --------------------------------------------------


def _min_max_spot(page, canvas):
    page.click("button:has-text('Min Line')")
    canvas.click(position={"x": 150, "y": 250})
    page.click("button:has-text('Max Line')")
    canvas.click(position={"x": 150, "y": 50})
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 150, "y": 150})


def test_an_image_that_cannot_be_decoded_leaves_the_session_alone(page, servers, blob_image_path):
    """A file the browser cannot decode changes nothing: the plate, its marks
    and its upload stay as they were."""
    canvas = _load_local(page, servers, blob_image_path)
    _min_max_spot(page, canvas)
    page.wait_for_selector("#values-table tbody tr", timeout=20000)

    page.set_input_files(
        "#local-image-input",
        {"name": "x.png", "mimeType": "image/png", "buffer": b"not an image at all"},
    )
    page.wait_for_selector("text=Failed to load image")
    body = _calculation_request(page, lambda: canvas.click(position={"x": 200, "y": 100}))
    assert body["imageName"] == "blobs.png" and len(body["spots"]) == 2
    assert body["imageData"] is None and body["imageSrc"].endswith(".png")


def _stub_eln_image(page, image_path):
    png = Path(image_path).read_bytes()
    page.route(
        "**/fetch-image/**",
        lambda route: route.fulfill(
            status=200, content_type="application/json", body='{"imagePath": "stub.png"}'
        ),
    )
    page.route(
        "**/serve-image/**",
        _serve_stub(png),
    )
    _stub_optimise(page)


def _wait_identified(page):
    page.wait_for_function(
        """() => {
            const skip = document.getElementById('optimise-skip');
            if (skip && skip.offsetParent !== null && !skip.disabled) skip.click();
            return document.body.dataset.imageIdentified === '1';
        }"""
    )


def test_switching_to_the_eln_image_starts_a_clean_session(
    page, servers, test_image_path, blob_image_path
):
    """Marks made on a local plate do not follow onto the ELN image."""
    _stub_eln_image(page, test_image_path)
    _stub_cdn(page)
    _stub_optimise(page)
    page.goto(servers["new"] + "/?url=http%3A%2F%2Feln.example%2Fplate.png")
    _wait_identified(page)

    page.click("#source-change")  # re-expand the collapsed source card
    page.click("#local-source-btn")
    page.set_input_files("#local-image-input", blob_image_path)
    page.wait_for_selector('text=Image "blobs.png" loaded.')
    _wait_identified(page)
    canvas = page.locator("#image-canvas")
    _min_max_spot(page, canvas)
    page.wait_for_selector("#values-table tbody tr", timeout=20000)

    page.click("#source-change")
    page.click("#eln-source-btn")
    page.wait_for_selector("#optimise-screen", state="visible")
    _wait_identified(page)
    assert page.locator("#undo-btn").is_disabled()
    assert page.evaluate(_ROWS) == 0
    assert page.inner_text("#results-hint") == "Place Min and Max"


def _calculation_request(page, action):
    """Run ``action`` and return the body of the calculation it causes; the
    server is not reached."""
    page.route("**/calculate_rf/**", lambda route: route.abort())
    with page.expect_request("**/calculate_rf/**") as request_info:
        action()
    return request_info.value.post_data_json


def test_choosing_local_without_a_file_keeps_the_eln_session(page, servers, test_image_path):
    """Clicking "Upload local" only shows the file input: until a file loads,
    the ELN image stays an ELN image (uploads offered, sent by reference)."""
    _stub_cdn(page)
    page.goto(servers["new"] + "/")  # without ?url= there is no ELN to upload to
    assert not page.locator("#export-row .export-eln").first.is_visible()

    _stub_eln_image(page, test_image_path)
    page.goto(servers["new"] + "/?url=http%3A%2F%2Feln.example%2Fplate.png")
    _wait_identified(page)
    page.click("#source-change")
    page.click("#local-source-btn")  # ... but no file is picked
    assert page.locator("#export-row .export-eln").is_visible()

    canvas = page.locator("#image-canvas")
    body = _calculation_request(page, lambda: _min_max_spot(page, canvas))
    # The working image is a stored file, referred to by its name.
    assert body["imageSrc"] == "stub.png" and body["imageData"] is None, body


def test_only_the_latest_image_load_starts_a_session(
    page, servers, test_image_path, blob_image_path
):
    """An image that finishes loading after a later pick is dropped. The ELN
    image is held back at the server stub until a local file has loaded, so
    the earlier request is certain to decode last."""
    held = []
    png = Path(test_image_path).read_bytes()

    def serve(route):
        if "stub.png" not in route.request.url:
            route.continue_()  # a working image made by the real server
        elif not held:
            held.append(route)  # the ELN fetch: answered below
        else:
            route.fulfill(status=200, content_type="image/png", body=png)

    page.route(
        "**/fetch-image/**",
        lambda route: route.fulfill(
            status=200, content_type="application/json", body='{"imagePath": "stub.png"}'
        ),
    )
    page.route("**/serve-image/**", serve)
    _stub_cdn(page)
    _stub_optimise(page)
    with page.expect_request("**/serve-image/**"):
        page.goto(servers["new"] + "/?url=http%3A%2F%2Feln.example%2Fplate.png")

    page.click("#local-source-btn")
    page.set_input_files("#local-image-input", blob_image_path)
    page.wait_for_selector('text=Image "blobs.png" loaded.')
    _wait_identified(page)

    # Release the ELN image; once its <img> request is done, give it time to decode.
    with page.expect_request_finished(
        lambda r: "/serve-image/" in r.url and r.resource_type == "image"
    ):
        held[0].fulfill(status=200, content_type="image/png", body=png)
    page.wait_for_timeout(500)

    assert page.inner_text("#source-name") == "blobs.png"
    assert page.evaluate("() => document.getElementById('image-canvas').width") == 400
    canvas = page.locator("#image-canvas")
    body = _calculation_request(page, lambda: _min_max_spot(page, canvas))
    assert body["isLocalImage"] is True and body["imageName"] == "blobs.png", body
    assert body["imageData"] is None and body["imageSrc"].endswith(".png"), body


# Export names: image stem, time of the result, what the file holds.
_STAMPED = r"{}_\d{{4}}-\d\d-\d\d_\d\d-\d\d_{}"


def test_saved_image_is_named_png_after_the_current_image(page, servers, test_image_path, tmp_path):
    """The server renders PNG, so the download is <stem>_<time>_annotated.png;
    an ELN image (no file name) gets a neutral name, not the last local file's."""
    import cv2
    import numpy as np

    photo = tmp_path / "photo.jpg"
    cv2.imwrite(str(photo), np.full((300, 260, 3), 240, dtype=np.uint8))  # unlike the ELN image
    _stub_eln_image(page, test_image_path)
    _stub_cdn(page)
    page.goto(servers["new"] + "/?url=http%3A%2F%2Feln.example%2Fplate.png")
    _wait_identified(page)

    page.click("#source-change")  # re-expand the collapsed source card
    page.click("#local-source-btn")
    page.set_input_files("#local-image-input", str(photo))
    page.wait_for_selector('text=Image "photo.jpg" loaded.')
    _wait_identified(page)
    canvas = page.locator("#image-canvas")
    _min_max_spot(page, canvas)
    page.wait_for_selector("#values-table tbody tr", timeout=20000)
    with page.expect_download() as download_info:
        page.click("[data-action='saveImage']")
    name = download_info.value.suggested_filename
    assert re.fullmatch(_STAMPED.format("photo", "annotated.png"), name), name

    # The ELN image: calculation stubbed (the stub image is not on the server).
    png = Path(test_image_path).read_bytes()
    result = {
        "rf_values": [
            {
                "n": 1,
                "x": 150,
                "y": 150,
                "rf": 0.5,
                "lane": "",
                "compound": "Unknown",
            }
        ],
        "annotated_image_url": "/media/stub-annotated.png",
        "csv_url": "/media/stub.csv",
    }
    page.route(
        "**/calculate_rf/**",
        lambda route: route.fulfill(
            status=200, content_type="application/json", body=json.dumps(result)
        ),
    )
    _stub_optimise(page)
    page.route(
        "**/media/stub-annotated.png*",  # ?t=cache-buster
        lambda route: route.fulfill(status=200, content_type="image/png", body=png),
    )
    page.click("#source-change")
    page.click("#eln-source-btn")
    page.wait_for_selector("#optimise-screen", state="visible")
    _wait_identified(page)
    page.wait_for_function("() => document.getElementById('image-canvas').width === 300")
    page.click("[data-action='resetCanvas']")  # (the fix makes this a no-op)
    _min_max_spot(page, canvas)
    page.wait_for_selector("#values-table tbody tr")
    with page.expect_download() as download_info:
        page.click("[data-action='saveImage']")
    name = download_info.value.suggested_filename
    assert re.fullmatch(_STAMPED.format("tlc_plate", "annotated.png"), name), name


# --- Plate panel, line colours and estimates, plate description, exports -----


def _state(page: Page, expr: str):
    """Evaluate the JS expression ``expr`` with the app's ``state`` in scope
    (as an arrow function: the page's CSP forbids eval)."""
    return page.evaluate(
        "() => import('/static/tlc/js/state.js').then((m) => { const state = m.state;"
        f" return {expr}; }})"
    )


def _pixels(page: Page, x: int, y: int, w: int, h: int) -> list[list[int]]:
    """RGB of a block of the overlay canvas (lines and markers are drawn there),
    given in image px of a plate shown at its own size; row by row."""
    return page.evaluate(
        """async ([x, y, w, h]) => {
            const { viewMetrics } = await import('/static/tlc/js/canvas.js');
            const m = viewMetrics();
            const d = document.getElementById('overlay-canvas').getContext('2d')
                .getImageData(Math.round(m.left + x * m.kx), Math.round(m.top + y * m.ky),
                              w, h).data;
            const out = [];
            for (let i = 0; i < d.length; i += 4) out.push([d[i], d[i + 1], d[i + 2], d[i + 3]]);
            return out;
        }""",
        [x, y, w, h],
    )


def _is_yellow(p: list[int]) -> bool:
    return p[0] > 200 and p[1] > 170 and p[2] < 90


def test_min_is_yellow_on_a_dark_outline(page, servers, test_image_path):
    """Green Min nearly vanished on green fluorescent plates: it is yellow with
    a dark outline now (as on the saved image), Max magenta."""
    _load_with_min_max(page, servers["new"], test_image_path)
    y = round(_state(page, "state.lines.find((l) => l.type === 'min').y"))
    column = _pixels(page, 200, y - 4, 1, 9)
    assert any(_is_yellow(p) for p in column), column
    # The dark outline: dark, opaque pixels beside the yellow (anti-aliased).
    assert any(p[3] > 100 and max(p[:3]) < 150 and max(p[:3]) - min(p[:3]) < 10 for p in column), (
        column
    )
    y = round(_state(page, "state.lines.find((l) => l.type === 'max').y"))
    column = _pixels(page, 200, y - 4, 1, 9)
    assert any(p[0] > 200 and p[1] < 60 and p[2] > 140 for p in column), column


def test_an_estimated_line_is_dashed_until_moved(page, servers, blob_image_path):
    """With only one line found, the other is drawn dashed and captioned as an
    estimate, and the hint says so, until the user drags it."""
    _stub_cdn(page)
    _route_detect_lines(page, {"minY": 270, "maxY": 30.0, "estimated": "max", "model": {}})
    page.goto(servers["new"] + "/")
    page.click("#local-source-btn")
    page.set_input_files("#local-image-input", blob_image_path)
    page.wait_for_function(_IMAGE_READY)
    assert page.inner_text("#detect-lines-btn").strip() == "Suggest Lines"
    assert page.inner_text("#detect-spots-btn").strip() == "Suggest Spots"

    page.click("#detect-lines-btn")
    page.wait_for_selector("text=is an estimate (dashed)")
    estimated = "state.lines.map((l) => [l.type, !!l.estimated])"
    assert sorted(_state(page, estimated)) == [["max", True], ["min", False]]
    assert "Max (solvent front) is an estimate" in page.inner_text("#hint")

    def gaps(y: int) -> int:  # pixels along the line's row where it is not drawn
        return sum(1 for p in _pixels(page, 100, y, 200, 1) if p[3] < 50)

    assert gaps(30) > 20, "estimated line is not dashed"
    assert gaps(270) == 0, "detected line should be solid"

    box = page.locator("#image-canvas").bounding_box()
    page.mouse.move(box["x"] + 200, box["y"] + 30)
    page.mouse.down()
    page.mouse.move(box["x"] + 200, box["y"] + 40, steps=5)
    page.mouse.up()
    assert sorted(_state(page, estimated)) == [["max", False], ["min", False]]
    assert gaps(40) == 0, "a moved line is solid"
    page.click("#undo-btn")  # the estimate comes back with the position
    assert sorted(_state(page, estimated)) == [["max", True], ["min", False]]


def test_the_csv_says_whether_min_and_max_are_estimated(page, servers, blob_image_path):
    _stub_cdn(page)
    _route_detect_lines(page, {"minY": 270, "maxY": 30.0, "estimated": "max", "model": {}})
    page.goto(servers["new"] + "/")
    page.click("#local-source-btn")
    page.set_input_files("#local-image-input", blob_image_path)
    page.wait_for_function(_IMAGE_READY)
    page.click("#detect-lines-btn")
    page.wait_for_selector("text=is an estimate (dashed)")
    page.click("button:has-text('Add Spots')")
    canvas = page.locator("#image-canvas")
    canvas.click(position={"x": 200, "y": 150})
    _wait_rows(page, 1)

    def reference_lines() -> str:
        with page.expect_download() as info:
            page.click("[data-action='saveCSV']")
        text = Path(info.value.path()).read_text(encoding="utf-8")
        return next(x for x in text.splitlines() if x.startswith("# reference lines: "))

    assert reference_lines() == (
        "# reference lines: Min (baseline) as set, Max (solvent front) estimated"
    )
    box = canvas.bounding_box()
    page.mouse.move(box["x"] + 300, box["y"] + 30)
    page.mouse.down()
    page.mouse.move(box["x"] + 300, box["y"] + 40, steps=5)
    page.mouse.up()
    page.wait_for_timeout(300)  # past the guard that follows a drag
    assert reference_lines() == (
        "# reference lines: Min (baseline) as set, Max (solvent front) as set"
    )


def _calculate_simple(page: Page, base_url: str, image_path: str):
    canvas = _load_with_min_max(page, base_url, image_path)
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 150, "y": 150})
    page.wait_for_selector("#values-table tbody tr", timeout=20000)
    return canvas


def test_download_all_is_one_zip_with_the_three_files(page, servers, test_image_path):
    import io
    import zipfile

    _calculate_simple(page, servers["new"], test_image_path)
    with page.expect_download() as info:
        page.click("[data-action='saveAll']")
    name = info.value.suggested_filename
    assert re.fullmatch(r"tlc_plate_\d{4}-\d\d-\d\d_\d\d-\d\d\.zip", name), name
    archive = zipfile.ZipFile(io.BytesIO(Path(info.value.path()).read_bytes()))
    stem = name.removesuffix(".zip")
    assert sorted(archive.namelist()) == [
        f"{stem}_annotated.png",
        f"{stem}_annotations.json",
        f"{stem}_rf.csv",
    ]
    assert json.loads(archive.read(f"{stem}_annotations.json"))["format"] == "tlc-rf-annotations"
    assert b"CHMO:0001007" in archive.read(f"{stem}_rf.csv")


def test_copy_rf_summary(page, servers, test_image_path):
    """The CSV's Details sentence, as the server wrote it, goes to the clipboard."""
    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    _calculate_simple(page, servers["new"], test_image_path)
    page.click("[data-action='copyRfSummary']")
    page.wait_for_selector("text=Rf summary copied.")
    copied = page.evaluate("() => navigator.clipboard.readText()")
    assert copied == "TLC (solvents); Rf (UV-Vis in nm, staining) = 0.50 (Unknown)[h1].", copied


def test_results_hint_asks_for_an_image_before_one_is_loaded(page, servers):
    _stub_cdn(page)
    page.goto(servers["new"] + "/")
    assert page.inner_text("#results-hint") == "Load an image"


def test_copy_rf_summary_uses_the_marks_as_they_are_now(page, servers, test_image_path):
    """Copy asks for fresh rows: after a spot is added it copies both."""
    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    canvas = _calculate_simple(page, servers["new"], test_image_path)
    canvas.click(position={"x": 200, "y": 100})  # still adding spots
    page.click("[data-action='copyRfSummary']")  # before the automatic update has run
    page.wait_for_selector("text=Rf summary copied.")
    copied = page.evaluate("() => navigator.clipboard.readText()")
    assert copied.count("(Unknown)") == 2, copied


def test_copy_rf_summary_without_a_clipboard_shows_it(page, servers, test_image_path):
    page.add_init_script("Object.defineProperty(navigator, 'clipboard', { value: undefined })")
    _calculate_simple(page, servers["new"], test_image_path)
    page.click("[data-action='copyRfSummary']")
    page.wait_for_selector("text=Could not copy. Rf summary: TLC (solvents); Rf")


# --- One image, automatic Rf (items 1 and 3) -----------------------------------


def _calc_bodies(page: Page) -> list[dict]:
    """The bodies of the /calculate_rf/ requests, as they are sent."""
    bodies: list[dict] = []
    page.on(
        "request",
        lambda r: bodies.append(r.post_data_json) if r.url.endswith("/calculate_rf/") else None,
    )
    return bodies


def test_there_is_one_image_and_no_removed_controls(page, servers, test_image_path):
    """Item 1: what the user works on is the annotated image. The separate
    result image, the Plate Area, the crop view and the rotation controls are
    gone, and there is no Calculate button (item 3)."""
    _calculate_simple(page, servers["new"], test_image_path)
    body = page.inner_text("body")
    for gone in ("Plate Area", "crop view", "Calculate RF", "Rotate", "out of date"):
        assert gone not in body, gone
    for selector in (
        "#annotated-image",
        "#annotated-ring",
        "#stale-banner",
        "#calculate-btn",
        "#crop-plate",
        "#rotation-preset",
        "#rotation-fine",
    ):
        assert page.locator(selector).count() == 0, selector
    assert page.locator("#image-canvas").count() == 1
    assert page.locator(".panel-canvas").count() == 1


def test_rf_follows_every_change_without_a_calculate_button(page, servers, test_image_path):
    """Item 3: after a change the rows come by themselves, asked for without an
    image (render false); several quick changes are one request; exports ask
    for the image and the CSV (render true); incomplete states give a hint."""
    bodies = _calc_bodies(page)
    _stub_cdn(page)
    page.goto(servers["new"] + "/")
    page.click("#local-source-btn")
    page.set_input_files("#local-image-input", test_image_path)
    page.wait_for_function(_IMAGE_READY)
    canvas = page.locator("#image-canvas")
    assert page.inner_text("#results-hint") == "Place Min and Max"
    page.click("button:has-text('Min Line')")
    canvas.click(position={"x": 150, "y": 250})
    page.click("button:has-text('Max Line')")
    canvas.click(position={"x": 150, "y": 50})
    assert page.inner_text("#results-hint") == "Add spots"
    page.wait_for_timeout(500)
    assert bodies == [], "nothing to calculate yet, so no request"

    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 150, "y": 150})
    _wait_rows(page, 1)
    assert [b["render"] for b in bodies] == [False]
    assert page.locator("#results-hint").is_hidden()

    # Several changes in one go: one request, for the last state.
    page.evaluate(
        """async () => {
            const a = await import('/static/tlc/js/annotations.js');
            const c = await import('/static/tlc/js/canvas.js');
            for (const y of [100, 120, 140]) { a.addSpot(200, y); c.commitChange(); }
        }"""
    )
    _wait_rows(page, 4)
    page.wait_for_timeout(600)
    assert [b["render"] for b in bodies] == [False, False]
    assert len(bodies[-1]["spots"]) == 4

    # An export renders the image and the CSV first.
    with page.expect_request(lambda r: r.url.endswith("/calculate_rf/")) as info:
        page.click("[data-action='saveCSV']")
    assert info.value.post_data_json["render"] is True

    # Back to an incomplete state: the table empties and says what it waits for.
    page.click("[data-action='resetCanvas']")
    _wait_rows(page, 0)
    assert page.inner_text("#results-hint") == "Place Min and Max"


def test_only_the_latest_answer_is_shown(page, servers, test_image_path):
    """A slow answer for an earlier state must not replace a newer one."""
    held = []

    def handler(route):
        if len(route.request.post_data_json["spots"]) == 1:
            held.append(route)  # the answer for one spot arrives late
        else:
            route.continue_()

    page.route("**/calculate_rf/", handler)
    canvas = _load_with_min_max(page, servers["new"], test_image_path)
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 150, "y": 150})
    page.wait_for_function("() => true")
    while not held:
        page.wait_for_timeout(50)
    canvas.click(position={"x": 220, "y": 150})
    _wait_rows(page, 2)
    held[0].continue_()  # the old answer, now
    page.wait_for_timeout(600)
    assert page.locator("#values-table tbody tr").count() == 2


def test_export_buttons_need_something_to_export(page, servers, test_image_path):
    canvas = _load_with_min_max(page, servers["new"], test_image_path)
    assert page.locator("#export-row [data-action='saveCSV']").is_disabled()
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 150, "y": 150})
    page.wait_for_function(
        "() => !document.querySelector(\"#export-row [data-action='saveCSV']\").disabled"
    )


# --- Layout (item 2) -------------------------------------------------------------


def test_toolbar_is_a_column_beside_the_image_and_the_band_holds_the_plate_fields(
    page, servers, test_image_path
):
    """Item 2: the tools stand in a vertical toolbar beside the image; the top
    band holds the image source and the plate description."""
    _load_with_min_max(page, servers["new"], test_image_path)
    toolbar = page.locator("#toolbar").bounding_box()
    canvas = page.locator("#image-canvas").bounding_box()
    assert toolbar["x"] + toolbar["width"] <= canvas["x"]
    assert toolbar["height"] > toolbar["width"]
    for selector in (
        "[data-action='autoDetectLines']",
        "[data-action='autoDetectSpots']",
        "#min-line-btn, #max-line-btn",
        "[data-action='addHorizontalLine']",
        "[data-action='addVerticalLine']",
        "[data-action='addSpots']",
        "[data-action='undoEdit']",
        "#marker-circles",
        "#marker-dots",
        "#marker-numbers",
        "#marker-radius",
        "#label-full",
        "#text-scale",
        "#contrast",
        "[data-action='saveCSV']",
        "[data-action='saveAll']",
    ):
        assert page.locator(f"#toolbar {selector}").count() >= 1, selector
    band = page.locator("#source-card")
    for selector in ("#mobile-phase", "#stationary-phase", "#visualisation-field", "#source-body"):
        assert band.locator(selector).count() == 1, selector
    # The plate fields can be folded away with the band's own button.
    page.click("#plate-toggle")
    assert page.locator("#plate-info").is_hidden()
    page.click("#plate-toggle")
    assert page.locator("#plate-info").is_visible()


# --- Spot markers (item 4) ---------------------------------------------------------


def _set_slider(page: Page, selector: str, value: int) -> None:
    """Move a range input the way the user does: input events while dragging,
    then a change event on release."""
    page.evaluate(
        """([selector, value]) => {
            const el = document.querySelector(selector);
            el.value = String(value);
            el.dispatchEvent(new Event('input', { bubbles: true }));
            el.dispatchEvent(new Event('change', { bubbles: true }));
        }""",
        [selector, value],
    )


def _ring_and_dot(page: Page, index: int = 0) -> dict:
    """Whether the overlay shows a ring and a dot at the spot's place (the ring
    is looked for on the left, where no number and no neighbour above or below
    is drawn)."""
    return page.evaluate(
        """async (index) => {
            const { state } = await import('/static/tlc/js/state.js');
            const { viewMetrics } = await import('/static/tlc/js/canvas.js');
            const m = viewMetrics();
            const spot = state.spots[index];
            const cx = m.left + spot.x * m.kx;
            const cy = m.top + spot.y * m.ky;
            const r = state.markers.radius * m.kx;
            const ctx = document.getElementById('overlay-canvas').getContext('2d');
            const opaque = (x, y) =>
                ctx.getImageData(Math.round(x), Math.round(y), 1, 1).data[3] > 100;
            let ring = false;
            for (let a = 150; a <= 210; a += 15) {
                const t = (a * Math.PI) / 180;
                ring = ring || opaque(cx + r * Math.cos(t), cy + r * Math.sin(t));
            }
            return { ring, dot: opaque(cx, cy), radiusPx: r };
        }""",
        index,
    )


def _drawn_texts(page: Page) -> list[list]:
    """The texts the overlay draws (spot numbers and labels, line captions) with
    their places, by repainting it."""
    return page.evaluate(
        """async () => {
            const { redrawCanvas } = await import('/static/tlc/js/canvas.js');
            const texts = [];
            const proto = CanvasRenderingContext2D.prototype;
            const strokeText = proto.strokeText;
            proto.strokeText = function (t, x, y) {
                texts.push([String(t), x, y]);
                return strokeText.call(this, t, x, y);
            };
            redrawCanvas();
            proto.strokeText = strokeText;
            return texts;
        }"""
    )


def _texts(page: Page) -> list[str]:
    return [t[0] for t in _drawn_texts(page)]


def test_spot_markers_are_ring_dot_and_number_with_the_collapse_rule(page, servers, tmp_path):
    """Item 4: ring + centre dot + number, each switchable, one radius for all.
    The ring collapses into the dot when its radius is below 3 dot radii of the
    exported image (9 px per 3000 px of the shorter side, so 27 px here), or
    would reach another spot's centre: image px, so the screen and the exported
    image agree whatever the zoom."""
    canvas = _load_with_min_max(
        page, servers["new"], _tall_image(tmp_path)
    )  # shown 8 times smaller
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 150, "y": 150})
    _wait_rows(page, 1)
    marks = _ring_and_dot(page)
    assert marks["dot"] and marks["ring"], marks  # default radius: 90 px -> 11 px shown
    assert "1" in _texts(page), "the spot's number"

    # Each part can be switched off; the dot stays.
    page.uncheck("#marker-numbers")
    page.uncheck("#marker-circles")
    marks = _ring_and_dot(page)
    assert marks["dot"] and not marks["ring"]
    assert "1" not in _texts(page)
    page.check("#marker-circles")
    page.check("#marker-numbers")
    assert _ring_and_dot(page)["ring"] and "1" in _texts(page)

    # The centre dot has its own switch; the ring stays.
    page.uncheck("#marker-dots")
    marks = _ring_and_dot(page)
    assert marks["ring"] and not marks["dot"], marks
    page.check("#marker-dots")
    assert _ring_and_dot(page)["dot"]

    # A radius below 3 export dot radii (27 px here) leaves the dot only; at
    # that size the ring is drawn, however small it shows on screen.
    # (A ring this small lies under the dot on screen, so the layout is asked.)
    layout = """async () => {
        const { state } = await import('/static/tlc/js/state.js');
        const m = await import('/static/tlc/js/markers.js');
        const side = Math.min(state.image.naturalWidth, state.image.naturalHeight);
        return m.markerLayout(state.spots, state.markers.radius, side).map((l) => l.ring);
    }"""
    _set_slider(page, "#marker-radius", 20)
    assert page.evaluate(layout) == [False]
    assert _ring_and_dot(page)["dot"]
    page.uncheck("#marker-dots")  # a collapsed ring keeps its dot
    assert _ring_and_dot(page)["dot"]
    page.check("#marker-dots")
    _set_slider(page, "#marker-radius", 28)
    assert page.evaluate(layout) == [True]
    _set_slider(page, "#marker-radius", 120)  # 15 px shown
    assert _ring_and_dot(page)["ring"]

    # A ring that would reach a neighbour's centre collapses (both rings).
    canvas.click(position={"x": 150, "y": 163})  # 104 image px from the first, radius 120
    assert len(page.evaluate(_SPOTS)) == 2
    assert not _ring_and_dot(page, 0)["ring"] and not _ring_and_dot(page, 1)["ring"]
    assert _ring_and_dot(page, 0)["dot"] and _ring_and_dot(page, 1)["dot"]
    _set_slider(page, "#marker-radius", 90)  # now clear of each other
    assert _ring_and_dot(page, 0)["ring"] and _ring_and_dot(page, 1)["ring"]


def test_marker_settings_are_sent_stored_and_undoable(page, servers, test_image_path, tmp_path):
    """The settings go with the calculation, into the annotation file and the
    draft, and a change can be undone."""
    bodies = _calc_bodies(page)
    canvas = _load_local(page, servers, test_image_path)
    _min_max_spot(page, canvas)
    _wait_rows(page, 1)
    assert bodies[-1]["markers"] == {"radius": 9, "circles": True, "dots": True, "numbers": True}

    _set_slider(page, "#marker-radius", 20)
    page.uncheck("#marker-numbers")
    page.uncheck("#marker-circles")
    page.uncheck("#marker-dots")
    with page.expect_download() as download_info:
        page.click("[data-action='saveAnnotations']")
    path = tmp_path / "markers.json"
    download_info.value.save_as(path)
    data = json.loads(path.read_text())
    assert data["markers"] == {"radius": 20, "circles": False, "dots": False, "numbers": False}
    assert bodies[-1]["markers"] == data["markers"]  # the export's own render

    draft = page.evaluate(
        "() => JSON.parse(localStorage.getItem("
        "Object.keys(localStorage).find((k) => k.startsWith('tlc-draft:'))))"
    )
    assert draft["markers"] == data["markers"]

    page.click("#undo-btn")  # the dots come back
    assert _state(page, "state.markers.dots") is True
    assert page.locator("#marker-dots").is_checked()
    assert _state(page, "state.markers.circles") is False
    page.click("#undo-btn")  # the rings come back
    assert _state(page, "state.markers.circles") is True
    assert page.locator("#marker-circles").is_checked()
    assert _state(page, "state.markers.numbers") is False

    # A file's settings come back with it.
    page.click("[data-action='resetCanvas']")
    page.set_input_files("#annotations-input", str(path))
    page.wait_for_selector("text=Annotations opened.")
    assert _state(page, "state.markers") == data["markers"]
    assert not page.locator("#marker-numbers").is_checked()
    assert page.input_value("#marker-radius") == "20"


# --- Lines (item 5) ------------------------------------------------------------------


def _line_thickness(page: Page, line: str) -> int:
    """How many opaque overlay pixels a vertical run across a line holds."""
    return page.evaluate(
        """async (type) => {
            const { state } = await import('/static/tlc/js/state.js');
            const { viewMetrics } = await import('/static/tlc/js/canvas.js');
            const m = viewMetrics();
            const y = m.top + state.lines.find((l) => l.type === type).y * m.ky;
            const x = Math.round(m.left + m.w / 2) + 30;
            const d = document.getElementById('overlay-canvas').getContext('2d')
                .getImageData(x, Math.round(y) - 12, 1, 25).data;
            let n = 0;
            for (let i = 3; i < d.length; i += 4) if (d[i] > 128) n++;
            return n;
        }""",
        line,
    )


def test_lines_are_thin_and_as_thick_on_screen_whatever_the_image_size(
    page, servers, test_image_path, tmp_path
):
    """Item 5: a line is about 1 px wide plus its outline on screen, for a 300 px
    plate shown at its own size and a 4000 px photo shown 8 times smaller."""
    _load_with_min_max(page, servers["new"], test_image_path)
    small = _line_thickness(page, "min")
    _load_with_min_max(page, servers["new"], _tall_image(tmp_path))
    large = _line_thickness(page, "min")
    assert 2 <= small <= 5, small  # the yellow line and its dark outline
    assert abs(small - large) <= 1, (small, large)


def test_lines_run_out_into_the_margin(page, servers, test_image_path):
    """The Min line is drawn left and right of the image too, in the margin."""
    _load_with_min_max(page, servers["new"], test_image_path)
    y = round(_state(page, "state.lines.find((l) => l.type === 'min').y"))
    inside = _pixels(page, 150, y, 1, 1)[0]
    left = _pixels(page, -20, y, 1, 1)[0]
    right = _pixels(page, 320, y, 1, 1)[0]
    beyond = _pixels(page, -60, y, 1, 1)[0]  # past the margin: nothing
    assert inside[3] > 100 and left[3] > 100 and right[3] > 100, (inside, left, right)
    assert beyond[3] == 0, beyond


# --- Contrast (item 6) -----------------------------------------------------------------

_CONTRAST_TIP = (
    "Viewing only: changes how the plate is shown, not the image that is measured, "
    "detected or saved."
)


def test_contrast_is_a_view_setting_only(page, servers, test_image_path, tmp_path):
    """Item 6: the slider changes the displayed image (a CSS filter) and nothing
    else: not the marks, not the requests, not the files, not the drafts. It has
    the exact tooltip and a reset."""
    bodies = _calc_bodies(page)
    canvas = _load_local(page, servers, test_image_path)
    assert page.get_attribute("#contrast", "title") == _CONTRAST_TIP
    assert page.get_attribute("label[for='contrast']", "title") == _CONTRAST_TIP
    assert page.locator("#image-canvas").evaluate("(c) => c.style.filter") == ""

    _set_slider(page, "#contrast", 200)
    assert page.locator("#image-canvas").evaluate("(c) => c.style.filter") == "contrast(2)"
    assert (
        page.locator("#overlay-canvas").evaluate("(c) => c.style.filter") == ""
    )  # marks are not filtered

    _min_max_spot(page, canvas)
    _wait_rows(page, 1)
    assert "contrast" not in json.dumps(bodies)
    with page.expect_download() as download_info:
        page.click("[data-action='saveAnnotations']")
    path = tmp_path / "a.json"
    download_info.value.save_as(path)
    assert "contrast" not in path.read_text().lower()
    draft = page.evaluate(
        "() => localStorage.getItem("
        "Object.keys(localStorage).find((k) => k.startsWith('tlc-draft:')))"
    )
    assert "contrast" not in draft.lower()

    page.click("#contrast-reset")
    assert page.input_value("#contrast") == "100"
    assert page.locator("#image-canvas").evaluate("(c) => c.style.filter") == ""

    _set_slider(page, "#contrast", 150)
    page.reload()  # not stored
    page.wait_for_selector("#contrast")
    assert page.input_value("#contrast") == "100"


# --- Plate fields (item 7) -----------------------------------------------------------


def test_plate_fields_offer_suggestions_and_join_the_visualisation(page, servers, test_image_path):
    """Item 7: text fields with the fixed suggestions in a datalist; the
    visualisation is ticked from a list plus free text, joined with "; "; all
    three go with the calculation as `plate`."""
    bodies = _calc_bodies(page)
    _stub_cdn(page)
    page.goto(servers["new"] + "/")
    mobile = page.locator("#mobile-phase-list option").evaluate_all("(o) => o.map((e) => e.value)")
    assert mobile == [
        "cyclohexane/ethyl acetate 4:1 (v/v)",
        "dichloromethane/methanol 10:1 (v/v)",
        "water/acetonitrile 9:1 (v/v)",
    ]
    stationary = page.locator("#stationary-phase-list option").evaluate_all(
        "(o) => o.map((e) => e.value)"
    )
    assert stationary == [
        "silica gel 60 F254",
        "RP-18 silica gel 60 F254 (reversed phase)",
        "aluminium oxide 60 F254, basic",
    ]
    assert page.locator("#visualisation-list input[type=checkbox]").count() == 10
    assert page.get_attribute("#mobile-phase", "list") == "mobile-phase-list"

    canvas = _load_with_min_max(page, servers["new"], test_image_path)
    page.fill("#mobile-phase", "cyclohexane/ethyl acetate 4:1 (v/v)")
    page.fill("#stationary-phase", "silica gel 60 F254")
    page.locator("#visualisation-field summary").click()
    page.check("#visualisation-list input[value='UV light, 254 nm']")
    page.check("#visualisation-list input[value='potassium permanganate']")
    page.fill("#visualisation-free", "my own stain")
    page.locator("#visualisation-free").blur()
    assert page.inner_text("#visualisation-summary") == (
        "UV light, 254 nm; potassium permanganate; my own stain"
    )
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 150, "y": 150})
    _wait_rows(page, 1)
    assert bodies[-1]["plate"] == {
        "mobilePhase": "cyclohexane/ethyl acetate 4:1 (v/v)",
        "stationaryPhase": "silica gel 60 F254",
        "visualisation": "UV light, 254 nm; potassium permanganate; my own stain",
    }

    # Undo takes the description back too.
    page.click("#undo-btn")
    page.click("#undo-btn")
    assert (
        _state(page, "state.visualisation")
        != "UV light, 254 nm; potassium permanganate; my own stain"
    )


def test_recent_entries_are_offered_again_and_storage_failures_are_harmless(
    page, servers, test_image_path
):
    """The user's own entries come back as suggestions (kept in the browser),
    ahead of the fixed list; without usable storage nothing breaks."""
    _load_with_min_max(page, servers["new"], test_image_path)
    page.fill("#mobile-phase", "hexane/acetone 3:1")
    page.locator("#mobile-phase").blur()
    page.locator("#visualisation-field summary").click()
    page.fill("#visualisation-free", "cerium stain")
    page.locator("#visualisation-free").blur()
    page.reload()
    values = page.locator("#mobile-phase-list option").evaluate_all("(o) => o.map((e) => e.value)")
    assert values[0] == "hexane/acetone 3:1" and len(values) == 4, values
    recent = page.locator("#visualisation-recent option").evaluate_all(
        "(o) => o.map((e) => e.value)"
    )
    assert recent == ["cerium stain"]

    # Storage that throws on every access (some private windows): no errors.
    page.add_init_script(
        "Object.defineProperty(window, 'localStorage', { get() { throw new Error('blocked'); } })"
    )
    canvas = _load_with_min_max(page, servers["new"], test_image_path)
    page.fill("#mobile-phase", "x")
    page.locator("#mobile-phase").blur()
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 150, "y": 150})
    _wait_rows(page, 1)
    assert _state(page, "state.mobilePhase") == "x"
    assert page.locator("#mobile-phase-list option").count() == 3


def test_plate_fields_are_stored_in_the_file_and_the_draft(
    page, servers, test_image_path, tmp_path
):
    canvas = _load_local(page, servers, test_image_path)
    _min_max_spot(page, canvas)
    page.fill("#mobile-phase", "water/acetonitrile 9:1 (v/v)")
    page.fill("#stationary-phase", "silica gel 60 F254")
    page.locator("#visualisation-field summary").click()
    page.check("#visualisation-list input[value='ninhydrin']")
    page.fill("#visualisation-free", "iodine on silica")
    page.locator("#visualisation-free").blur()
    plate = {
        "mobilePhase": "water/acetonitrile 9:1 (v/v)",
        "stationaryPhase": "silica gel 60 F254",
        "visualisation": "ninhydrin; iodine on silica",
    }
    with page.expect_download() as download_info:
        page.click("[data-action='saveAnnotations']")
    path = tmp_path / "plate.json"
    download_info.value.save_as(path)
    assert json.loads(path.read_text())["plate"] == plate

    page.reload()
    _load_local(page, servers, test_image_path)
    page.click("[data-action='restoreDraft']")
    assert (
        _state(
            page,
            "({mobilePhase: state.mobilePhase, stationaryPhase: state.stationaryPhase,"
            " visualisation: state.visualisation})",
        )
        == plate
    )
    assert page.locator("#visualisation-list input[value='ninhydrin']").is_checked()
    assert page.input_value("#visualisation-free") == "iodine on silica"

    # A file from before the description had its own block still opens, and
    # an older file's top-level phases are read.
    old = json.loads(path.read_text())
    del old["plate"], old["markers"], old["optimisation"]
    old["mobilePhase"] = "old mobile"
    old["stationaryPhase"] = "old stationary"
    old["rotation"] = 0
    old["fineRotation"] = 0
    old["plateRegion"] = None
    path.write_text(json.dumps(old))
    page.set_input_files("#annotations-input", str(path))
    page.wait_for_selector("text=Annotations opened.")
    assert _state(page, "[state.mobilePhase, state.stationaryPhase, state.visualisation]") == [
        "old mobile",
        "old stationary",
        "",
    ]


# --- Send to ELN (item 8) ------------------------------------------------------------


_ELN_ROWS = {
    "rf_values": [
        {
            "n": 1,
            "x": 150,
            "y": 150,
            "rf": 0.5,
            "lane": "",
            "compound": "Unknown",
        }
    ],
    "details": "TLC (solvents); Rf (UV-Vis in nm, staining) = 0.50 (Unknown)[h1].",
    "annotated_image_url": "/media/stub-annotated.png",
    "csv_url": "/media/stub.csv",
}


def _eln_page(page, servers, image_path, status=lambda n: 200, answer="{}"):
    """An ELN-opened page with everything the server and the ELN do stubbed;
    returns (uploads, calculation bodies). ``status(n)`` is the ELN's answer to
    its n-th upload, ``answer`` the body."""
    png = Path(image_path).read_bytes()
    _stub_eln_image(page, image_path)
    page.route(
        "**/calculate_rf/**",
        lambda route: route.fulfill(
            status=200, content_type="application/json", body=json.dumps(_ELN_ROWS)
        ),
    )
    page.route(
        "**/media/stub.csv",
        lambda r: r.fulfill(status=200, content_type="text/csv", body="spot\n1\n"),
    )
    page.route(
        "**/media/stub-annotated.png",
        lambda r: r.fulfill(status=200, content_type="image/png", body=png),
    )
    uploads: list = []

    def eln(route):
        uploads.append(route.request)
        route.fulfill(
            status=status(len(uploads)),
            content_type="application/json",
            headers={"Access-Control-Allow-Origin": "*"},
            body=answer,
        )

    page.route("http://eln.example/**", eln)
    bodies = _calc_bodies(page)
    _stub_cdn(page)
    page.goto(servers["new"] + "/?url=http%3A%2F%2Feln.example%2Fplate.png")
    page.wait_for_function(_IMAGE_READY)
    _min_max_spot(page, page.locator("#image-canvas"))
    _wait_rows(page, 1)
    return uploads, bodies


def test_send_to_eln_is_one_button_shown_only_with_an_eln_link(page, servers, test_image_path):
    _load_with_min_max(page, servers["new"], test_image_path)  # no ?url=
    assert not page.locator("[data-action='sendToEln']").is_visible()
    for gone in ("csvToEln", "imageToEln", "annotationsToEln"):
        assert page.locator(f"[data-action='{gone}']").count() == 0
    _eln_page(page, servers, test_image_path)
    buttons = page.locator("#export-row .export-eln")
    assert buttons.count() == 1 and buttons.first.is_visible()
    assert buttons.first.inner_text().strip() == "Send to ELN"


def test_send_to_eln_uploads_the_three_files_in_turn_with_one_message(
    page, servers, test_image_path
):
    uploads, bodies = _eln_page(page, servers, test_image_path)
    page.fill("#mobile-phase", "cyclohexane/ethyl acetate 4:1 (v/v)")
    page.fill("#stationary-phase", "silica gel 60 F254")
    page.locator("#visualisation-field summary").click()
    page.fill("#visualisation-free", "UV")
    page.locator("#visualisation-free").blur()
    page.click("[data-action='sendToEln']")  # complete description: no reminder
    page.wait_for_selector("text=Sent to the ELN")
    assert page.locator("#eln-reminder").is_hidden()
    assert bodies[-1]["render"] is True  # rendered for the export first
    assert len(uploads) == 3
    names = [
        re.search(
            r'name="attachmentName"\r\n\r\n([^\r]+)', u.post_data_buffer.decode("utf-8", "replace")
        ).group(1)
        for u in uploads
    ]
    stamp = r"tlc_plate_\d{4}-\d\d-\d\d_\d\d-\d\d"
    assert re.fullmatch(stamp + "_rf.csv", names[0]), names
    assert re.fullmatch(stamp + "_annotated.png", names[1]), names
    assert re.fullmatch(stamp + "_annotations.json", names[2]), names
    assert "x-csrftoken" not in {k.lower() for k in uploads[0].headers}
    # The annotation file is pretty-printed JSON.
    body = uploads[2].post_data_buffer.decode("utf-8", "replace")
    assert '{\n  "format": "tlc-rf-annotations"' in body, body[:300]
    assert page.locator(".toast-success").count() == 1  # one message for all three


def test_send_to_eln_reminds_when_the_plate_description_is_empty(page, servers, test_image_path):
    uploads, _ = _eln_page(page, servers, test_image_path)
    page.click("[data-action='sendToEln']")
    page.wait_for_selector("#eln-reminder:not([hidden])")
    assert "mobile phase" in page.inner_text("#eln-reminder-text")
    # In view, right below the button that was clicked.
    button = page.locator("[data-action='sendToEln']").bounding_box()
    reminder = page.locator("#eln-reminder").bounding_box()
    assert 0 <= reminder["y"] - (button["y"] + button["height"]) < 40
    assert reminder["y"] + reminder["height"] <= page.evaluate("() => window.innerHeight") + 1
    page.wait_for_timeout(300)
    assert uploads == []

    page.click("[data-action='fillInPlate']")  # back to the fields
    assert page.locator("#eln-reminder").is_hidden()
    assert page.evaluate("() => document.activeElement.id") == "mobile-phase"
    assert uploads == []

    page.click("[data-action='sendToEln']")
    page.click("[data-action='sendToElnAnyway']")
    page.wait_for_selector("text=Sent to the ELN")
    assert len(uploads) == 3
    assert page.locator("#eln-reminder").is_hidden()


def test_the_eln_reminder_goes_once_the_fields_are_filled_and_sent(page, servers, test_image_path):
    uploads, _ = _eln_page(page, servers, test_image_path)
    page.click("[data-action='sendToEln']")
    page.wait_for_selector("#eln-reminder:not([hidden])")
    page.fill("#mobile-phase", "EtOAc")  # without "Fill in"
    page.fill("#stationary-phase", "silica gel 60 F254")
    page.locator("#visualisation-field summary").click()
    page.fill("#visualisation-free", "UV")
    page.locator("#visualisation-free").blur()
    page.click("[data-action='sendToEln']")
    page.wait_for_selector("text=Sent to the ELN")
    assert len(uploads) == 3
    assert page.locator("#eln-reminder").is_hidden()


def test_send_to_eln_failure_says_where_it_stopped(page, servers, test_image_path):
    uploads, _ = _eln_page(page, servers, test_image_path, status=lambda n: 403 if n == 2 else 200)
    page.click("[data-action='sendToEln']")
    page.click("[data-action='sendToElnAnyway']")
    page.wait_for_selector("text=Sending to the ELN failed at the annotated image (sent: CSV)")
    assert len(uploads) == 2  # the third was not tried


@pytest.mark.parametrize(
    ("status", "answer", "reason"),
    [
        (403, '{"error": "Invalid token"}', "probably because the image was opened again"),
        (403, '{"error": "Token upload permission expired"}', "reached its limit of files"),
        (403, '{"error": "No write access to attachment"}', "not allowed to change this entry"),
        (500, "<html>error</html>", "HTTP 500"),
    ],
)
def test_send_to_eln_failure_gives_the_reason(
    page, servers, test_image_path, status, answer, reason
):
    _eln_page(page, servers, test_image_path, status=lambda n: status, answer=answer)
    page.click("[data-action='sendToEln']")
    page.click("[data-action='sendToElnAnyway']")
    toast = page.wait_for_selector(".toast-error").inner_text()
    assert toast.startswith("Sending to the ELN failed at the CSV. ")
    assert reason in toast


def test_send_to_eln_says_when_the_eln_is_unreachable(page, servers, test_image_path):
    _eln_page(page, servers, test_image_path)
    page.route("http://eln.example/**", lambda route: route.abort())
    page.click("[data-action='sendToEln']")
    page.click("[data-action='sendToElnAnyway']")
    toast = page.wait_for_selector(".toast-error").inner_text()
    assert "The ELN could not be reached." in toast


# --- Numbering follows the server (item 9) -------------------------------------------


def test_numbering_follows_the_server_in_the_table_and_on_the_image(page, servers, test_image_path):
    """The numbers (and their order) come from the server's rows: the table
    shows them as sent, and the number beside a spot is its row's."""
    rows = [
        {
            "n": 7,
            "x": 150,
            "y": 100,
            "rf": 0.75,
            "lane": "A",
            "compound": "Unknown",
        },
        {
            "n": 3,
            "x": 150,
            "y": 200,
            "rf": 0.25,
            "lane": "A",
            "compound": "Unknown",
        },
    ]
    page.route(
        "**/calculate_rf/",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"rf_values": rows, "details": ""}),
        ),
    )
    canvas = _load_with_min_max(page, servers["new"], test_image_path)
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 150, "y": 100})
    canvas.click(position={"x": 150, "y": 200})
    _wait_rows(page, 2)
    assert [_cell(page, "n", i) for i in range(2)] == ["7", "3"]
    texts = {t[0]: t for t in _drawn_texts(page) if t[0] in ("7", "3")}
    assert texts["7"][2] < texts["3"][2], texts  # "7" belongs to the upper spot


# --- Drafts and files carry the optimisation (item 10) --------------------------------

_OPTIMISATION = {
    "skip": False,
    "corners": [[10, 10], [290, 12], [288, 295], [8, 290]],
    "perspective": True,
    "margin": 0.02,
    "originalSha256": "ab" * 32,
    "originalName": "photo.jpg",
}


def test_the_optimisation_travels_with_requests_drafts_and_files(
    page, servers, test_image_path, tmp_path
):
    bodies = _calc_bodies(page)
    canvas = _load_local(page, servers, test_image_path)
    page.evaluate(
        """async (o) => { (await import('/static/tlc/js/state.js')).state.optimisation = o; }""",
        _OPTIMISATION,
    )
    _min_max_spot(page, canvas)
    _wait_rows(page, 1)
    assert bodies[-1]["optimisation"] == _OPTIMISATION

    draft = page.evaluate(
        "() => JSON.parse(localStorage.getItem("
        "Object.keys(localStorage).find((k) => k.startsWith('tlc-draft:'))))"
    )
    assert draft["optimisation"] == _OPTIMISATION
    with page.expect_download() as download_info:
        page.click("[data-action='saveAnnotations']")
    path = tmp_path / "optimised.json"
    download_info.value.save_as(path)
    assert json.loads(path.read_text())["optimisation"] == _OPTIMISATION

    # Reopened on the working image, the file brings it back.
    page.evaluate(
        "async () => { (await import('/static/tlc/js/state.js')).state.optimisation = null; }"
    )
    page.set_input_files("#annotations-input", str(path))
    page.wait_for_selector("text=Annotations opened.")
    assert _state(page, "state.optimisation") == _OPTIMISATION

    # A draft restores the optimisation, markers and visualisation too: reload,
    # load the same photo (the same working image, so the same draft), restore.
    page.uncheck("#marker-circles")
    _set_slider(page, "#marker-radius", 17)
    page.locator("#visualisation-field summary").click()
    page.fill("#visualisation-free", "ninhydrin")
    page.locator("#visualisation-free").blur()
    page.evaluate(
        """async () => { (await import('/static/tlc/js/state.js')).state.optimisation = null; }"""
    )
    saved = page.evaluate(
        "() => JSON.parse(localStorage.getItem("
        "Object.keys(localStorage).find((k) => k.startsWith('tlc-draft:'))))"
    )
    assert saved["optimisation"] == _OPTIMISATION, "the draft keeps the optimisation"
    assert saved["markers"] == {"radius": 17, "circles": False, "dots": True, "numbers": True}
    assert saved["plate"]["visualisation"] == "ninhydrin"
    page.reload()
    _load_local(page, servers, test_image_path)
    page.click("[data-action='restoreDraft']")
    assert _state(page, "state.optimisation.originalName") == _OPTIMISATION["originalName"]
    assert _state(page, "state.markers") == {
        "radius": 17,
        "circles": False,
        "dots": True,
        "numbers": True,
    }
    assert _state(page, "state.visualisation") == "ninhydrin"

    # A file made on a rotated photo cannot be opened (its frame is gone).
    old = json.loads(path.read_text())
    old["rotation"] = 90
    old["fineRotation"] = 0
    path.write_text(json.dumps(old))
    page.set_input_files("#annotations-input", str(path))
    page.wait_for_selector("text=made on a rotated photo")


# --- Label text: one input, movable, editable, hideable ---------------------

_LABEL_BOX = """(id) => import('/static/tlc/js/state.js').then(({ state }) => {
    const box = state.labelBoxes.find((b) => b.line.label === id);
    if (!box) return null;
    const r = state.overlay.getBoundingClientRect();
    return { x: r.left + box.x, y: r.top + box.y, w: box.w, h: box.h };
})"""
_LINE_STATE = """() => import('/static/tlc/js/state.js').then(({ state }) => ({
    lines: state.lines.filter((l) => l.type === 'vertical' || l.type === 'horizontal').map((l) => ({
        label: l.label, x: l.x, y: l.y, offset: l.labelOffset || null, hidden: !!l.labelHidden })),
    spots: state.spots.length,
}))"""


def _label_centre(page, text):
    box = page.evaluate(_LABEL_BOX, text)
    assert box is not None, f"no label {text!r} on the plate"
    return box["x"] + box["w"] / 2, box["y"] + box["h"] / 2


def test_lane_is_one_input_with_suggestions_and_one_column_each(page, servers, test_image_path):
    canvas = _load_with_min_max(page, servers["new"], test_image_path)
    page.click("button:has-text('V-Line')")
    canvas.click(position={"x": 100, "y": 150})
    # The Lane input is a plain text field with a drop-down of suggestions.
    assert page.locator("#line-popup select").count() == 0
    assert page.get_by_label("Lane", exact=True).get_attribute("id") == "line-label"
    suggestions = page.locator("#line-label-list option").evaluate_all("o => o.map(e => e.value)")
    assert suggestions == ["starting material", "product 1", "product 2", "by-product", "reagent"]
    page.fill("#line-label", "co-spot")
    page.click("#line-popup button:has-text('Submit')")
    page.click("button:has-text('H-Line')")
    canvas.click(position={"x": 200, "y": 165})
    page.fill("#line-label", "Crude")
    page.press("#line-label", "Enter")
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 106, "y": 170})
    page.wait_for_selector("#values-table tbody tr", timeout=20000)
    headers = page.locator("#values-table thead th").all_inner_texts()
    assert headers[:4] == ["#", "Lane", "Compound", "Rf"], headers
    assert (_cell(page, "lane"), _cell(page, "compound")) == ("co-spot", "Crude")
    # The typed entry is offered next time.
    page.locator(".edit-icon").last.click()
    page.wait_for_selector("#line-popup", state="visible")
    assert page.input_value("#line-label") == "Crude"
    assert page.locator("#line-label-list option").first.get_attribute("value") == "Crude"


def test_dragging_a_label_moves_only_the_label(page, servers, test_image_path):
    canvas = _load_with_min_max(page, servers["new"], test_image_path)
    _add_marker(page, canvas, "V-Line", 100, 150, "Lane A")
    before = page.evaluate(_LINE_STATE)
    x, y = _label_centre(page, "Lane A")
    page.click("button:has-text('Add Spots')")  # a spot tool must not turn the drag into a spot
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + 40, y - 60, steps=6)
    page.mouse.up()
    after = page.evaluate(_LINE_STATE)
    assert after["spots"] == 0
    assert after["lines"][0]["x"] == before["lines"][0]["x"]  # the line stays put
    offset = after["lines"][0]["offset"]
    assert offset and offset["dx"] > 30 and offset["dy"] < -45, offset
    nx, ny = _label_centre(page, "Lane A")
    assert abs((nx - x) - 40) < 3 and abs((ny - y) + 60) < 3

    # Undo puts it back, redo moves it again; a tap alone moves nothing.
    page.click("#undo-btn")
    assert page.evaluate(_LINE_STATE)["lines"][0]["offset"] in (None, {"dx": 0, "dy": 0})
    page.click("#redo-btn")
    assert page.evaluate(_LINE_STATE)["lines"][0]["offset"] == offset
    page.mouse.click(nx, ny)
    assert page.evaluate(_LINE_STATE)["lines"][0]["offset"] == offset
    assert page.evaluate(_LINE_STATE)["spots"] == 0


def test_double_click_edits_a_label_and_delete_hides_it(page, servers, test_image_path):
    canvas = _load_with_min_max(page, servers["new"], test_image_path)
    _add_marker(page, canvas, "H-Line", 150, 150, "SM")
    _add_marker(page, canvas, "V-Line", 100, 150, "R1")
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 106, "y": 170})
    page.wait_for_selector("#values-table tbody tr", timeout=20000)

    x, y = _label_centre(page, "R1")
    page.mouse.dblclick(x, y)
    page.wait_for_selector("#line-popup", state="visible")
    assert page.input_value("#line-label") == "R1"
    page.fill("#line-label", "R2")
    page.click("#line-popup button:has-text('Submit')")
    page.wait_for_function(
        "() => document.querySelector('#values-table tbody tr td:nth-child(2)')"
        ".textContent === 'R2'"
    )
    assert page.evaluate(_LINE_STATE)["spots"] == 1  # the double click placed nothing

    # Select the label (a tap), then Delete: the text goes, the line and value stay.
    x, y = _label_centre(page, "R2")
    page.mouse.click(x, y)
    assert page.locator(".label-hide-icon").count() == 1
    page.keyboard.press("Delete")
    state = page.evaluate(_LINE_STATE)
    assert state["lines"][1]["hidden"] and state["lines"][1]["label"] == "R2"
    assert page.evaluate(_LABEL_BOX, "R2") is None
    assert _cell(page, "lane") == "R2"  # table and CSV unaffected

    # The edit popup shows it again; undo of that returns it to hidden.
    page.locator(".edit-icon").last.click()
    assert not page.is_checked("#line-label-show")
    page.check("#line-label-show")
    page.click("#line-popup button:has-text('Submit')")
    assert page.evaluate(_LABEL_BOX, "R2") is not None
    page.click("#undo-btn")
    assert page.evaluate(_LABEL_BOX, "R2") is None

    # The small cross hides a label too.
    page.click("#undo-btn")  # back to shown
    x, y = _label_centre(page, "SM")
    page.mouse.click(x, y)
    page.locator(".label-hide-icon").click()
    assert page.evaluate(_LABEL_BOX, "SM") is None


def test_lane_labels_are_staggered_out_of_the_box(page, servers, test_image_path):
    canvas = _load_with_min_max(page, servers["new"], test_image_path)
    _add_marker(page, canvas, "V-Line", 100, 150, "A long lane name")
    _add_marker(page, canvas, "V-Line", 120, 150, "Another long name")
    a = page.evaluate(_LABEL_BOX, "A long lane name")
    b = page.evaluate(_LABEL_BOX, "Another long name")
    assert a["y"] > b["y"] + a["h"] * 0.9, (a, b)  # the second sits a row higher


def test_exported_image_follows_label_offset_and_hidden(page, servers, test_image_path):
    """What the saved image draws is decided on the server from the same
    fields: the request carries them for every H/V line."""
    canvas = _load_with_min_max(page, servers["new"], test_image_path)
    _add_marker(page, canvas, "H-Line", 150, 150, "SM")
    x, y = _label_centre(page, "SM")
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + 30, y + 30, steps=5)
    page.mouse.up()
    page.mouse.click(*_label_centre(page, "SM"))
    page.keyboard.press("Delete")
    page.wait_for_timeout(300)  # past the short guard that stops a tap placing a spot
    bodies = []
    page.on(
        "request", lambda r: bodies.append(r.post_data_json) if "calculate_rf" in r.url else None
    )
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 250, "y": 100})
    page.wait_for_selector("#values-table tbody tr", timeout=20000)
    line = next(b for b in bodies if b)["lines"][2]
    assert line["labelHidden"] is True and line["labelOffset"]["dx"] > 20
    assert line["label"] == "SM" and "kind" not in line and "text" not in line


def test_old_annotation_file_with_text_and_type_opens_with_one_label(
    page, servers, test_image_path, tmp_path
):
    canvas = _load_local(page, servers, test_image_path)
    old = {
        "format": "tlc-rf-annotations",
        "version": 1,
        "lines": [
            {"type": "min", "y": 250},
            {"type": "max", "y": 50},
            {"type": "vertical", "x": 120, "text": "", "kind": "product 1"},
            {"type": "horizontal", "y": 150, "text": "SM", "kind": "starting material"},
        ],
        "spots": [{"x": 126, "y": 150, "source": "manual"}],
    }
    path = tmp_path / "old.json"
    path.write_text(json.dumps(old))
    page.set_input_files("#annotations-input", str(path))
    page.wait_for_selector("text=Annotations opened.")
    _wait_rows(page, 1)
    assert (_cell(page, "lane"), _cell(page, "compound")) == ("product 1", "SM")
    assert page.evaluate(_LABEL_BOX, "product 1") is not None
    assert canvas.is_visible()


def _cursor(page, selector: str = "#image-canvas") -> str:
    return page.evaluate("s => getComputedStyle(document.querySelector(s)).cursor", selector)


def test_hand_cursor_over_draggable_things_only(page, servers, test_image_path):
    """Lines and labels show `grab` on hover and `grabbing` in a drag; else the mode cursor."""
    canvas = _load_with_min_max(page, servers["new"], test_image_path)
    _add_marker(page, canvas, "V-Line", 100, 150, "Lane A")
    box = canvas.bounding_box()
    page.mouse.move(box["x"] + 300, box["y"] + 200)
    assert _cursor(page) == "default"

    lx, ly = _label_centre(page, "Lane A")
    page.mouse.move(lx, ly)
    assert _cursor(page) == "grab"
    page.mouse.move(box["x"] + 300, box["y"] + 200)
    assert _cursor(page) == "default"

    page.mouse.move(box["x"] + 100, box["y"] + 200)  # on the vertical line
    assert _cursor(page) == "grab"
    page.mouse.down()
    page.mouse.move(box["x"] + 120, box["y"] + 200, steps=4)
    assert _cursor(page) == "grabbing"
    page.mouse.up()
    assert _cursor(page) == "default"

    # While a line tool is armed a press places a line, so nothing shows as draggable.
    page.click("button:has-text('V-Line')")
    page.mouse.move(box["x"] + 119, box["y"] + 200)
    page.mouse.move(box["x"] + 120, box["y"] + 200)
    assert _cursor(page) == "crosshair"


def test_from_eln_without_an_eln_link_shows_instructions(page, servers):
    """Without ?url= the "From ELN" button explains the ELN setup (in the page,
    no request to an ELN) and can be dismissed."""
    _stub_cdn(page)
    requests = []
    page.on("request", lambda r: requests.append(r.url))
    page.goto(servers["new"] + "/")
    help_box = page.locator("#eln-help")
    assert not help_box.is_visible()
    page.click("#eln-source-btn")
    assert help_box.is_visible()
    assert "third-party app" in help_box.inner_text()
    assert "Send to ELN" in help_box.inner_text()
    assert not any("/fetch-image/" in u or "eln.example" in u for u in requests)
    page.click("#eln-help button")
    assert not help_box.is_visible()


def test_from_eln_with_an_eln_link_still_loads_the_image(page, servers, test_image_path):
    """With the ELN context the button loads the image and shows no instructions."""
    _stub_cdn(page)
    _stub_eln_image(page, test_image_path)
    page.goto(servers["new"] + "/?url=http%3A%2F%2Feln.example%2Fplate.png")
    _wait_identified(page)
    assert not page.locator("#eln-help").is_visible()


def _spot_count(page) -> int:
    return page.evaluate("async () => (await import('/static/tlc/js/state.js')).state.spots.length")


def _line_y(page, kind: str) -> float:
    return page.evaluate(
        "async (k) => (await import('/static/tlc/js/state.js'))"
        ".state.lines.find((l) => l.type === k).y",
        kind,
    )


def test_click_on_a_line_with_add_spots_places_a_spot_and_keeps_the_line(
    page, servers, test_image_path
):
    canvas = _load_with_min_max(page, servers["new"], test_image_path)
    box = canvas.bounding_box()
    before = _line_y(page, "max")
    page.click("button:has-text('Add Spots')")
    page.mouse.move(box["x"] + 150, box["y"] + before + 2)  # on the Max line
    page.mouse.down()
    page.mouse.move(box["x"] + 151, box["y"] + before + 3)  # below the drag threshold
    page.mouse.up()
    assert _spot_count(page) == 1
    assert _line_y(page, "max") == before
    _wait_rows(page, 1)


def test_drag_on_a_line_with_add_spots_armed_still_moves_it(page, servers, test_image_path):
    canvas = _load_with_min_max(page, servers["new"], test_image_path)
    box = canvas.bounding_box()
    before = _line_y(page, "min")
    page.click("button:has-text('Add Spots')")
    page.mouse.move(box["x"] + 150, box["y"] + before)
    page.mouse.down()
    page.mouse.move(box["x"] + 150, box["y"] + before + 30, steps=6)
    page.mouse.up()
    assert _spot_count(page) == 0
    assert _line_y(page, "min") > before + 20


def test_spot_outside_min_max_shows_a_hint_and_places_nothing(page, servers, test_image_path):
    canvas = _load_with_min_max(page, servers["new"], test_image_path)
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 150, "y": 20})  # above Max (y=50)
    assert _spot_count(page) == 0
    assert "between the Min and Max" in page.locator("#hint").inner_text()
    canvas.click(position={"x": 150, "y": 280})  # below Min (y=250)
    assert _spot_count(page) == 0
    canvas.click(position={"x": 150, "y": 150})
    assert _spot_count(page) == 1


def test_phone_toolbar_starts_folded_and_the_toggle_opens_it(browser, servers, test_image_path):
    page = browser.new_page(viewport={"width": 390, "height": 844})
    _stub_cdn(page)
    page.goto(servers["new"] + "/")
    page.click("#local-source-btn")
    page.set_input_files("#local-image-input", test_image_path)
    page.wait_for_function(_IMAGE_READY)
    toggle = page.locator("#toolbar-toggle")
    assert toggle.get_attribute("aria-expanded") == "false"
    assert page.locator("#toolbar").is_hidden()
    assert page.locator("#image-canvas").bounding_box()["y"] < 844
    toggle.click()
    assert toggle.get_attribute("aria-expanded") == "true"
    assert page.locator("#toolbar").is_visible()
    toggle.click()
    assert page.locator("#toolbar").is_hidden()
    page.close()


def test_wide_layout_has_no_toolbar_toggle(page, servers, test_image_path):
    _load_with_min_max(page, servers["new"], test_image_path)
    assert page.locator("#toolbar-toggle").is_hidden()
    assert page.locator("#toolbar").is_visible()
