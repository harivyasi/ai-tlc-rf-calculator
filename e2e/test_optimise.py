"""Playwright tests: the Image Optimisation step between loading and analysis."""

from __future__ import annotations

import cv2
import numpy as np
import pytest

from .test_regression import _stub_cdn

_IMAGE_READY = "() => document.body.dataset.imageReady === '1'"
_SCREEN = "#optimise-screen"


@pytest.fixture(scope="module")
def plate_photo(tmp_path_factory: pytest.TempPathFactory) -> str:
    """A 400x300 photo: dark plate block on a white background."""
    path = tmp_path_factory.mktemp("opt") / "plate_photo.png"
    image = np.full((300, 400, 3), 255, dtype=np.uint8)
    cv2.rectangle(image, (60, 45), (340, 255), (40, 40, 40), -1)
    cv2.imwrite(str(path), image)
    return str(path)


def _load(page, base_url: str, image_path: str) -> None:
    _stub_cdn(page)
    page.goto(base_url + "/")
    page.click("#local-source-btn")
    page.set_input_files("#local-image-input", image_path)
    page.wait_for_selector(_SCREEN, state="visible")


def _canvas_point(page, x: float, y: float) -> tuple[float, float]:
    """Page position of photo point (x, y); the photo is shown 1:1 up to 500 px high."""
    box = page.locator("#opt-canvas").bounding_box()
    assert box is not None
    return box["x"] + x, box["y"] + y


def _working_size(page) -> list[int]:
    return page.evaluate(
        """async () => {
            const { state } = await import('/static/tlc/js/state.js');
            return [state.image.naturalWidth, state.image.naturalHeight];
        }"""
    )


def test_screen_shows_instead_of_analysis(page, servers, plate_photo):
    _load(page, servers["new"], plate_photo)
    assert page.locator("#toolbar").is_hidden()
    assert page.locator("#work-area").is_hidden()
    assert page.locator("#opt-perspective").is_checked()
    assert page.locator("#opt-margin").input_value() == "0"
    # Handles start at the photo corners inset by 5 %: 20x15 to 380x285.
    assert page.evaluate("() => document.body.dataset.optSize") == "360x270"


def test_drag_corner_then_proceed_makes_the_expected_image(page, servers, plate_photo):
    _load(page, servers["new"], plate_photo)
    sx, sy = _canvas_point(page, 20, 15)
    page.mouse.move(sx, sy)
    page.mouse.down()
    page.mouse.move(*_canvas_point(page, 40, 30), steps=3)
    page.mouse.move(*_canvas_point(page, 60, 45), steps=3)
    page.mouse.up()
    # Corners (60,45) (380,15) (380,285) (20,285): width max(320, 360), height max(240, 270).
    page.wait_for_function("() => document.body.dataset.optSize === '360x270'")
    page.click("#optimise-proceed")
    page.wait_for_function(_IMAGE_READY)
    assert page.locator(_SCREEN).is_hidden()
    assert page.locator("#toolbar").is_visible()
    assert _working_size(page) == [360, 270]
    opt = page.evaluate(
        """async () => (await import('/static/tlc/js/state.js')).state.optimisation"""
    )
    assert opt["skip"] is False
    assert opt["perspective"] is True
    assert [round(v) for v in opt["corners"][0]] == [60, 45]
    assert len(opt["originalSha256"]) == 64
    assert opt["originalName"] == "plate_photo.png"
    # The preview and the server agree, and the image shown is the working image.
    shown = page.evaluate(
        """async () => {
            const { state } = await import('/static/tlc/js/state.js');
            const img = state.image;
            return [img.src.slice(0, 16), img.naturalWidth, img.naturalHeight];
        }"""
    )
    assert shown == ["data:image/png;b", 360, 270]  # the working image, fetched once


def test_margin_and_perspective_options_reach_the_server(page, servers, plate_photo):
    _load(page, servers["new"], plate_photo)
    page.locator("#opt-margin").fill("10")
    # 360x270 grown by 10 % each way along each axis would leave the photo, so it is reduced.
    page.wait_for_function("() => document.body.dataset.optSize !== '360x270'")
    page.locator("#opt-perspective").uncheck()
    page.click("#optimise-proceed")
    page.wait_for_function(_IMAGE_READY)
    opt = page.evaluate("async () => (await import('/static/tlc/js/state.js')).state.optimisation")
    assert opt["perspective"] is False
    assert 0 < opt["margin"] <= 0.1


def test_skip_uses_the_whole_photo_and_enter_proceeds(page, servers, plate_photo, tmp_path):
    _load(page, servers["new"], plate_photo)
    page.click("#optimise-skip")
    page.wait_for_function(_IMAGE_READY)
    assert _working_size(page) == [400, 300]
    opt = page.evaluate("async () => (await import('/static/tlc/js/state.js')).state.optimisation")
    assert opt["skip"] is True

    # Enter proceeds (a new image, nothing focused on a button).
    second = str(tmp_path / "second.png")
    cv2.imwrite(second, cv2.imread(plate_photo))
    page.set_input_files("#local-image-input", second)
    page.wait_for_selector(_SCREEN, state="visible")
    page.locator("#opt-canvas").focus()
    page.keyboard.press("Enter")
    page.wait_for_function(_IMAGE_READY)
    assert _working_size(page) == [360, 270]


def test_quarter_turn_changes_the_result_orientation(page, servers, plate_photo):
    _load(page, servers["new"], plate_photo)
    page.click("#opt-turn-cw")
    page.wait_for_function("() => document.body.dataset.optSize === '270x360'")
    page.click("#opt-turn-ccw")
    page.wait_for_function("() => document.body.dataset.optSize === '360x270'")


def test_crossed_corners_disable_proceed(page, servers, plate_photo):
    _load(page, servers["new"], plate_photo)
    # Drag corner 1 to the opposite corner's place: the shape crosses itself.
    page.mouse.move(*_canvas_point(page, 20, 15))
    page.mouse.down()
    page.mouse.move(*_canvas_point(page, 390, 290), steps=4)
    page.mouse.up()
    assert page.locator("#optimise-proceed").is_disabled()
    assert page.locator("#opt-message").inner_text() != ""


def test_back_warns_then_returns_with_previous_settings(page, servers, plate_photo):
    _load(page, servers["new"], plate_photo)
    page.locator("#opt-perspective").uncheck()
    page.click("#optimise-proceed")
    page.wait_for_function(_IMAGE_READY)
    # Mark something, so there is something to lose.
    page.click("button:has-text('Add Spots')")
    page.locator("#image-canvas").click(position={"x": 100, "y": 100})
    assert (
        page.evaluate("async () => (await import('/static/tlc/js/state.js')).state.spots.length")
        == 1
    )

    page.click("#opt-back")
    assert page.locator("#opt-back-warning").is_visible()
    assert "clears" in page.locator("#opt-back-text").inner_text()
    page.click("#opt-back-cancel")
    assert page.locator("#opt-back-warning").is_hidden()
    assert page.locator(_SCREEN).is_hidden()  # nothing changed
    assert (
        page.evaluate("async () => (await import('/static/tlc/js/state.js')).state.spots.length")
        == 1
    )

    page.click("#opt-back")
    page.click("#opt-back-confirm")
    page.wait_for_selector(_SCREEN, state="visible")
    assert not page.locator("#opt-perspective").is_checked()  # the previous settings
    page.click("#optimise-proceed")
    page.wait_for_function(_IMAGE_READY)
    assert (
        page.evaluate("async () => (await import('/static/tlc/js/state.js')).state.spots.length")
        == 0
    )


def test_phone_width_corner_drag_with_touch_pointer(browser, servers, plate_photo):
    context = browser.new_context(viewport={"width": 390, "height": 800}, has_touch=True)
    page = context.new_page()
    try:
        _load(page, servers["new"], plate_photo)
        assert page.locator("#opt-canvas").bounding_box()["width"] <= 390
        # Pointer Events: a touch-type pointer drags a handle.
        box = page.locator("#opt-canvas").bounding_box()
        k = box["width"] / 400
        page.evaluate(
            """([x0, y0, x1, y1]) => {
                const c = document.getElementById('opt-canvas');
                const ev = (type, x, y) => c.dispatchEvent(new PointerEvent(type, {
                    pointerId: 7, pointerType: 'touch', isPrimary: true, bubbles: true,
                    clientX: x, clientY: y,
                }));
                ev('pointerdown', x0, y0);
                ev('pointermove', x1, y1);
                ev('pointerup', x1, y1);
            }""",
            [box["x"] + 20 * k, box["y"] + 15 * k, box["x"] + 60 * k, box["y"] + 45 * k],
        )
        page.wait_for_function("() => document.body.dataset.optSize === '360x270'")
        page.click("#optimise-proceed")
        page.wait_for_function(_IMAGE_READY)
        assert _working_size(page) == [360, 270]
    finally:
        context.close()


def test_corner_shows_hand_cursor_and_grabbing_while_dragged(page, servers, plate_photo):
    _load(page, servers["new"], plate_photo)

    def cursor() -> str:
        return page.evaluate("() => getComputedStyle(document.getElementById('opt-canvas')).cursor")

    page.mouse.move(*_canvas_point(page, 200, 150))
    assert cursor() == "crosshair"  # the screen's own cursor away from the handles
    page.mouse.move(*_canvas_point(page, 20, 15))
    assert cursor() == "grab"
    page.mouse.down()
    page.mouse.move(*_canvas_point(page, 40, 30), steps=3)
    assert cursor() == "grabbing"
    page.mouse.up()
    page.mouse.move(*_canvas_point(page, 200, 150))
    assert cursor() == "crosshair"
