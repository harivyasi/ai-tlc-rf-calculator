"""Playwright tests: a photo's saved draft, offered on the optimisation screen."""

from __future__ import annotations

import base64
from pathlib import Path

import pytest
from playwright.sync_api import Page

from .test_regression import _cell, _stub_cdn, _wait_rows
from .test_reopen import (
    _COUNT,
    _IDENTIFIED,
    _IMAGE_READY,
    _MARKS,
    _annotate_crop,
    _choose,
    photos,  # noqa: F401 - fixture
)

_CHECKED = "() => document.body.dataset.photoChecked === '1'"
_BANNER = "#opt-draft-banner"


def _reload(page: Page, base_url: str, image: str) -> None:
    """Like _choose, but the browser keeps its drafts."""
    _stub_cdn(page)
    page.goto(base_url + "/")
    page.click("#local-source-btn")
    page.set_input_files("#local-image-input", image)
    page.wait_for_selector("#optimise-screen", state="visible")
    page.wait_for_function(_CHECKED)


def _proceed(page: Page, button: str = "#optimise-proceed") -> None:
    page.click(button)
    page.wait_for_function(_IMAGE_READY)
    page.wait_for_function(_IDENTIFIED)


def test_hand_set_crop_is_restored_from_the_draft(page, servers, photos, tmp_path):  # noqa: F811
    photo, other = photos
    _, _, marks = _annotate_crop(page, servers["new"], photo, tmp_path)

    _reload(page, servers["new"], other)
    assert page.locator(_BANNER).is_hidden()

    _reload(page, servers["new"], photo)
    assert page.locator(_BANNER).is_visible()
    assert "2 spots" in page.inner_text("#opt-draft-text")
    page.click("[data-action='restorePhotoDraft']")
    page.wait_for_selector("text=Annotations restored.")
    _wait_rows(page, 2)
    restored = page.evaluate(_MARKS)
    assert restored["size"] == marks["size"]
    for key in ("lines", "spots"):
        for got, want in zip(restored[key], marks[key], strict=True):
            assert got[-1] == pytest.approx(want[-1], abs=0.01)
            assert got[-2] == pytest.approx(want[-2], abs=0.01)
    assert [_cell(page, "rf", row) for row in range(2)] == marks["rf"]
    assert page.locator("#draft-banner").is_hidden()

    # Back to the optimisation screen: the work just left is not offered.
    page.click("#opt-back")
    page.click("#opt-back-confirm")
    assert page.locator("#optimise-screen").is_visible()
    assert page.locator(_BANNER).is_hidden()


def test_ignored_offer_keeps_the_draft_and_discard_deletes_it(page, servers, photos, tmp_path):  # noqa: F811
    photo, _ = photos
    _annotate_crop(page, servers["new"], photo, tmp_path)

    # Ignored: another crop, annotated, is saved beside the old draft.
    _reload(page, servers["new"], photo)
    _proceed(page)
    page.click("button:has-text('Add Spots')")
    page.locator("#image-canvas").click(position={"x": 100, "y": 100})
    page.wait_for_function("async () => (await (" + _COUNT + ")()) === 1")

    _reload(page, servers["new"], photo)
    text = page.inner_text("#opt-draft-text")
    assert "(1 spot)" in text and "Older drafts kept: 1" in text
    page.click("[data-action='discardPhotoDraft']")
    page.wait_for_selector("#opt-draft-text:has-text('(2 spots)')")
    assert page.locator("#optimise-screen").is_visible()
    page.click("[data-action='discardPhotoDraft']")
    page.wait_for_selector(_BANNER, state="hidden")
    assert page.locator("#optimise-screen").is_visible()

    _reload(page, servers["new"], photo)
    assert page.locator(_BANNER).is_hidden()


def test_skipped_optimisation_offers_the_draft_after_skipping(page, servers, photos):  # noqa: F811
    photo, _ = photos
    _choose(page, servers["new"], photo)
    _proceed(page, "#optimise-skip")
    page.click("button:has-text('Add Spots')")
    page.locator("#image-canvas").click(position={"x": 100, "y": 100})

    _reload(page, servers["new"], photo)
    assert page.locator(_BANNER).is_hidden()
    _proceed(page, "#optimise-skip")
    page.click("[data-action='restoreDraft']")
    page.wait_for_selector("text=Annotations restored.")
    assert page.evaluate(_COUNT) == 1


def test_eln_photo_offers_and_restores_its_draft(page, servers, photos, tmp_path):  # noqa: F811
    """The same photo from the ELN as from a file: the draft is offered."""
    photo, _ = photos
    _, _, marks = _annotate_crop(page, servers["new"], photo, tmp_path)
    # Stored on the server, as /fetch-image/ would leave the ELN's attachment.
    stored = page.evaluate(
        """async (b64) => {
            const form = new FormData();
            const bytes = Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
            form.append('image', new File([bytes], 'plate.png', { type: 'image/png' }));
            const token = document.cookie.match(/csrftoken=([^;]+)/)[1];
            const r = await fetch('/upload-image/', {
                method: 'POST', headers: { 'X-CSRFToken': token }, body: form });
            return (await r.json()).imagePath;
        }""",
        base64.b64encode(Path(photo).read_bytes()).decode(),
    )
    page.route("**/fetch-image/**", lambda r: r.fulfill(json={"imagePath": stored}))
    page.goto(servers["new"] + "/?url=http%3A%2F%2Feln.example%2Fplate.png")
    page.wait_for_selector("#optimise-screen", state="visible")
    page.wait_for_function(_CHECKED)
    page.click("[data-action='restorePhotoDraft']")
    page.wait_for_selector("text=Annotations restored.")
    assert page.evaluate(_MARKS)["size"] == marks["size"]
