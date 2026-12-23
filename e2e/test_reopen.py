"""Playwright tests: opening an annotation file on the photo it came from."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import cv2
import numpy as np
import pytest
from playwright.sync_api import Page

from .test_regression import (
    _cell,
    _detect_spots,
    _load_with_min_max,
    _route_spots,
    _stub_cdn,
    _tall_image,
    _wait_rows,
)

_IMAGE_READY = "() => document.body.dataset.imageReady === '1'"
_IDENTIFIED = "() => document.body.dataset.imageIdentified === '1'"
_MARKS = """async () => {
    const { state } = await import('/static/tlc/js/state.js');
    return {
        size: [state.image.naturalWidth, state.image.naturalHeight],
        lines: state.lines.map((l) => [l.type, l.x ?? null, l.y ?? null]),
        spots: state.spots.map((s) => [s.x, s.y]),
    };
}"""
_COUNT = """async () => {
    const { state } = await import('/static/tlc/js/state.js');
    return state.lines.length + state.spots.length;
}"""


@pytest.fixture(scope="module")
def photos(tmp_path_factory: pytest.TempPathFactory) -> tuple[str, str]:
    """A 400x300 photo with a tilted light plate, and an unrelated one."""
    folder = tmp_path_factory.mktemp("reopen")
    photo = np.full((300, 400, 3), 60, dtype=np.uint8)
    plate = np.array([[70, 40], [330, 55], [320, 270], [60, 255]])
    cv2.fillPoly(photo, [plate], (235, 235, 235))
    cv2.imwrite(str(folder / "plate_photo.png"), photo)
    cv2.imwrite(str(folder / "other.png"), np.full((300, 400, 3), 200, dtype=np.uint8))
    return str(folder / "plate_photo.png"), str(folder / "other.png")


def _choose(page: Page, base_url: str, image: str) -> None:
    """Reload the page and pick a photo; it stops at the optimisation screen."""
    _stub_cdn(page)
    page.goto(base_url + "/")
    page.evaluate("() => localStorage.clear()")
    page.click("#local-source-btn")
    page.set_input_files("#local-image-input", image)
    page.wait_for_selector("#optimise-screen", state="visible")


def _drag(page: Page, start: tuple[float, float], end: tuple[float, float]) -> None:
    box = page.locator("#opt-canvas").bounding_box()
    assert box is not None
    page.mouse.move(box["x"] + start[0], box["y"] + start[1])
    page.mouse.down()
    page.mouse.move(box["x"] + end[0], box["y"] + end[1], steps=4)
    page.mouse.up()


def _annotate_crop(page: Page, base_url: str, photo: str, folder: Path) -> tuple[str, str, dict]:
    """Hand-optimise, mark and export. Returns the annotation file, the working
    image (saved as a file) and what was on the plate."""
    _choose(page, base_url, photo)
    # From the handles' starting places onto the plate's corners, off the pixel grid.
    _drag(page, (20, 15), (70.3, 40.7))
    _drag(page, (380, 15), (330.6, 55.2))
    _drag(page, (380, 285), (320.4, 270.9))
    _drag(page, (20, 285), (60.8, 255.1))
    page.locator("#opt-margin").fill("7")
    page.click("#optimise-proceed")
    page.wait_for_function(_IMAGE_READY)
    page.wait_for_function(_IDENTIFIED)
    canvas = page.locator("#image-canvas")
    for button, y in (("Min Line", 200), ("Max Line", 30)):
        page.click(f"button:has-text('{button}')")
        canvas.click(position={"x": 100, "y": y})
    page.click("button:has-text('Add Spots')")
    canvas.click(position={"x": 90, "y": 80})
    canvas.click(position={"x": 150, "y": 140})
    _wait_rows(page, 2)
    marks = page.evaluate(_MARKS)
    marks["rf"] = [_cell(page, "rf", row) for row in range(2)]
    with page.expect_download() as download:
        page.click("[data-action='saveAnnotations']")
    annotations = folder / "annotations.json"
    download.value.save_as(annotations)
    src = page.evaluate("async () => (await import('/static/tlc/js/state.js')).state.image.src")
    working = folder / "working.png"
    working.write_bytes(base64.b64decode(src.split(",", 1)[1]))
    return str(annotations), str(working), marks


def _assert_restored(page: Page, marks: dict) -> None:
    page.wait_for_selector("text=Annotations opened.")
    _wait_rows(page, 2)
    restored = page.evaluate(_MARKS)
    assert restored["size"] == marks["size"]
    assert [line[0] for line in restored["lines"]] == ["min", "max"]
    for got, want in zip(restored["lines"], marks["lines"], strict=True):
        assert got[2] == pytest.approx(want[2], abs=0.01)
    for got, want in zip(restored["spots"], marks["spots"], strict=True):
        assert got == pytest.approx(want, abs=0.01)
    assert [_cell(page, "rf", row) for row in range(2)] == marks["rf"]


def test_reopen_after_a_hand_optimised_crop(page, servers, photos, tmp_path):
    photo, _ = photos
    annotations, _, marks = _annotate_crop(page, servers["new"], photo, tmp_path)
    saved = json.loads(Path(annotations).read_text())

    # On the optimisation screen: the photo is optimised again without it.
    _choose(page, servers["new"], photo)
    page.set_input_files("#annotations-input", annotations)
    _assert_restored(page, marks)
    assert page.locator("#optimise-screen").is_hidden()
    sha = page.evaluate("async () => (await import('/static/tlc/js/state.js')).state.imageSha256")
    assert sha == saved["image"]["sha256"]  # the very same working image

    # In the analysis of the same photo, cut differently (skipped).
    _choose(page, servers["new"], photo)
    page.click("#optimise-skip")
    page.wait_for_function(_IMAGE_READY)
    page.wait_for_function(_IDENTIFIED)
    page.set_input_files("#annotations-input", annotations)
    _assert_restored(page, marks)


def test_reopen_with_the_working_image(page, servers, photos, tmp_path):
    annotations, working, marks = _annotate_crop(page, servers["new"], photos[0], tmp_path)
    _choose(page, servers["new"], working)
    page.set_input_files("#annotations-input", annotations)
    _assert_restored(page, marks)
    assert page.locator("#opt-back").is_hidden()  # there is no photo to go back to


def test_reopen_with_another_image_applies_nothing(page, servers, photos, tmp_path):
    photo, other = photos
    annotations, _, _ = _annotate_crop(page, servers["new"], photo, tmp_path)
    message = 'text=belong to a different image ("plate_photo.png")'

    _choose(page, servers["new"], other)
    page.set_input_files("#annotations-input", annotations)
    page.wait_for_selector(message)
    assert page.locator("#optimise-screen").is_visible()
    assert page.evaluate(_COUNT) == 0

    page.click("#optimise-skip")
    page.wait_for_function(_IMAGE_READY)
    page.wait_for_function(_IDENTIFIED)
    # Only a message from this second attempt counts.
    page.evaluate("() => document.getElementById('toast-container').replaceChildren()")
    page.set_input_files("#annotations-input", annotations)
    page.wait_for_selector(message)
    assert page.evaluate(_COUNT) == 0


def test_reopened_detected_spots_keep_their_lanes(page, servers, tmp_path):
    """A V-line reaches as far as the median box width: it takes the boxes to
    give the same lanes again."""
    image = _tall_image(tmp_path)
    canvas = _load_with_min_max(page, servers["new"], image)
    page.click("button:has-text('V-Line')")
    canvas.click(position={"x": 150, "y": 125})  # about x = 1200
    page.fill("#line-label", "L")
    page.click("button:has-text('Submit')")
    # 30 px from the line is within the 80 px box width. 88 px is not, but is
    # within the 96 px (4 % of the image) used when no spot has a box.
    _route_spots(
        page,
        [
            {"x": 1230, "y": 1000, "conf": 0.7, "w": 80, "h": 80},
            {"x": 1288, "y": 1500, "conf": 0.7, "w": 80, "h": 80},
        ],
    )
    _detect_spots(page, "Suggested 2 spot(s)")
    _wait_rows(page, 2)
    lanes = [_cell(page, "lane", row) for row in range(2)]
    assert sorted(lanes) == ["", "L"]
    with page.expect_download() as download:
        page.click("[data-action='saveAnnotations']")
    path = tmp_path / "boxes.json"
    download.value.save_as(path)
    assert [(s["w"], s["h"]) for s in json.loads(path.read_text())["spots"]] == [(80, 80)] * 2

    page.click("[data-action='resetCanvas']")
    page.set_input_files("#annotations-input", str(path))
    page.wait_for_selector("text=Annotations opened.")
    _wait_rows(page, 2)
    assert [_cell(page, "lane", row) for row in range(2)] == lanes
