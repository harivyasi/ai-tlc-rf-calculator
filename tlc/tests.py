"""Tests for the RF calculation and the security-sensitive image endpoints."""

from __future__ import annotations

import base64
import csv
import glob
import io
import json
import os
import re
import shutil
import socket
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from typing import Any
from unittest import mock

import cv2
import numpy as np
import requests
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import Client, SimpleTestCase, override_settings
from django.urls import reverse
from PIL import ExifTags, Image

from config import __version__, build_info
from config.env import csrf_origins_from_hosts, env_bool, env_int, env_list, host_of
from tlc import admission, imagecache, media, results
from tlc.detection import agreed_lines, assign_lines
from tlc.views import (
    _decode_data_url,
    _fetch_following_safe_redirects,
    _is_safe_remote_url,
    _parse_region,
    _parse_text_scale,
    _resolve_within_media,
    rf_from_positions,
)


def _fake_response(
    status: int,
    headers: dict | None = None,
    body: bytes = b"",
    *,
    chunks: list[bytes] | None = None,
    error: Exception | None = None,
) -> mock.Mock:
    """Build a minimal stand-in for a streamed ``requests.Response``.

    The body arrives as ``chunks`` (default: ``body`` in one), then ``error``
    is raised if given, as when the connection drops mid-body.
    """
    parts = list(chunks if chunks is not None else [body] if body else [])

    def read() -> Any:
        yield from parts
        if error is not None:
            raise error
        while True:
            yield b""

    reader = read()
    response = mock.Mock()
    response.status_code = status
    response.headers = headers or {}
    response.raw.read1 = lambda amt=None, decode_content=None: next(reader)
    response.iter_content = lambda chunk_size=65536: iter(lambda: next(reader), b"")
    response.close = mock.Mock()
    return response


def _png_data_url(width: int = 300, height: int = 300) -> str:
    """Return a base64 ``data:`` URL for a small solid PNG image."""
    image = np.full((height, width, 3), 255, dtype=np.uint8)
    ok, buffer = cv2.imencode(".png", image)
    assert ok
    encoded = base64.b64encode(buffer.tobytes()).decode("ascii")
    return f"data:image/png;base64,{encoded}"


def _valid_payload() -> dict:
    """A well-formed calculate_rf payload whose single spot yields RF 0.5."""
    return {
        "isLocalImage": True,
        "imageData": _png_data_url(),
        "imageSrc": "sample.png",
        "lines": [
            {"type": "min", "y": 200, "text": "min"},
            {"type": "max", "y": 0, "text": "max"},
        ],
        "spots": [{"x": 150, "y": 100}],  # midway -> RF 0.5
    }


class CalculateRfTests(SimpleTestCase):
    def setUp(self) -> None:
        self.client = Client()

    def tearDown(self) -> None:
        # Remove output files written into the real MEDIA_ROOT by the view.
        for pattern in ("annotated_*.png", "rf_values_*.csv"):
            for path in glob.glob(os.path.join(settings.MEDIA_ROOT, pattern)):
                os.remove(path)

    def test_rf_value_is_computed_correctly(self) -> None:
        response = self.client.post(
            reverse("calculate_rf"), data=_valid_payload(), content_type="application/json"
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(len(body["rf_values"]), 1)
        self.assertEqual(body["rf_values"][0]["rf"], 0.5)

    def test_lane_and_compound_come_from_nearest_lines(self) -> None:
        payload = {
            "isLocalImage": True,
            "imageData": _png_data_url(),
            "imageSrc": "sample.png",
            "lines": [
                {"type": "min", "y": 200, "text": "min"},
                {"type": "max", "y": 0, "text": "max"},
                {"type": "vertical", "x": 150, "label": "SolventB"},
                {"type": "horizontal", "y": 106, "label": "CompoundX"},
            ],
            "spots": [{"x": 150, "y": 100}],
        }
        response = self.client.post(
            reverse("calculate_rf"), data=payload, content_type="application/json"
        )
        self.assertEqual(response.status_code, 200)
        value = response.json()["rf_values"][0]
        self.assertEqual(value["lane"], "SolventB")
        self.assertEqual(value["compound"], "CompoundX")

    def test_unmarked_labels_default_lane_blank_compound_unknown(self) -> None:
        # No V-Line / H-Line: the lane label is blank (omitted) while the
        # compound defaults to "Unknown".
        response = self.client.post(
            reverse("calculate_rf"), data=_valid_payload(), content_type="application/json"
        )
        self.assertEqual(response.status_code, 200)
        value = response.json()["rf_values"][0]
        self.assertEqual(value["lane"], "")
        self.assertEqual(value["compound"], "Unknown")

    def _rows_for(self, markers: list[dict[str, Any]]) -> Any:
        payload = {
            **_valid_payload(),
            "render": False,
            "lines": [{"type": "min", "y": 200}, {"type": "max", "y": 0}, *markers],
            "spots": [{"x": 150, "y": 100}],
        }
        return self.client.post(
            reverse("calculate_rf"), data=payload, content_type="application/json"
        )

    def test_older_requests_with_a_text_and_a_type_still_label_the_lines(self) -> None:
        def row(*markers: dict[str, Any]) -> dict[str, Any]:
            response = self._rows_for(list(markers))
            self.assertEqual(response.status_code, 200)
            return response.json()["rf_values"][0]

        # The text is the label; the type is used only when there is no text.
        both = row(
            {"type": "vertical", "x": 150, "text": "R1", "kind": "product 1"},
            {"type": "horizontal", "y": 100, "text": "", "kind": "reagent"},
        )
        self.assertEqual((both["lane"], both["compound"]), ("R1", "reagent"))
        new = row(
            {"type": "vertical", "x": 150, "label": "R2", "text": "old"},
            {"type": "horizontal", "y": 100, "label": "SM"},
        )
        self.assertEqual((new["lane"], new["compound"]), ("R2", "SM"))
        self.assertFalse({"solvent", "solvent_type", "compound_type"} & set(new))

    def test_label_offset_and_hidden_are_validated(self) -> None:
        line = {"type": "vertical", "x": 150, "label": "R1"}
        good = self._rows_for([{**line, "labelOffset": {"dx": 4.5, "dy": -3}, "labelHidden": True}])
        self.assertEqual(good.status_code, 200)
        self.assertEqual(good.json()["rf_values"][0]["lane"], "R1")  # hiding keeps the value
        for bad in (
            {"labelOffset": "left"},
            {"labelOffset": [1, 2]},
            {"labelOffset": {"dx": 1}},
            {"labelOffset": {"dx": "1", "dy": 2}},
            {"labelOffset": {"dx": True, "dy": 2}},
            {"labelOffset": {"dx": float("inf"), "dy": 2}},
            {"labelHidden": "yes"},
            {"labelHidden": 1},
        ):
            with self.subTest(bad=bad):
                response = self._rows_for([{**line, **bad}])
                self.assertEqual(response.status_code, 400, bad)
                self.assertIn("label", response.json()["error"])

    def test_large_local_upload_is_accepted(self) -> None:
        # A multi-MB image (base64 body > Django's 2.5 MB default) must not be
        # rejected as RequestDataTooBig.
        big = np.random.randint(0, 255, (1200, 1200, 3), dtype=np.uint8)
        ok, buffer = cv2.imencode(".png", big)
        assert ok and len(buffer) > 2_621_440
        payload = {
            "isLocalImage": True,
            "imageData": "data:image/png;base64," + base64.b64encode(buffer.tobytes()).decode(),
            "imageSrc": "sample.png",
            "lines": [{"type": "min", "y": 1000}, {"type": "max", "y": 100}],
            "spots": [{"x": 600, "y": 550}],
        }
        response = self.client.post(
            reverse("calculate_rf"), data=payload, content_type="application/json"
        )
        self.assertEqual(response.status_code, 200)

    def test_saved_image_shows_lines_markers_and_spots(self) -> None:
        # SI 8.2: the saved image records the baseline, solvent front, markers
        # and retained spots the result was calculated from, at full resolution.
        payload = {
            "isLocalImage": True,
            "imageData": _png_data_url(width=400, height=600),
            "imageSrc": "sample.png",
            "lines": [
                {"type": "min", "y": 500, "text": "min"},
                {"type": "max", "y": 100, "text": "max"},
                {"type": "horizontal", "y": 300, "text": "SM"},
                {"type": "vertical", "x": 50, "text": "A"},
            ],
            "spots": [{"x": 200, "y": 300}],
        }
        response = self.client.post(
            reverse("calculate_rf"), data=payload, content_type="application/json"
        )
        self.assertEqual(response.status_code, 200)
        name = response.json()["annotated_image_url"].split("/")[-1]
        annotated = cv2.imread(os.path.join(settings.MEDIA_ROOT, name))
        assert annotated is not None
        self.assertEqual(annotated.shape[:2], (600, 400))  # full input resolution

        def row_is(y: int, bgr: tuple[int, int, int]) -> bool:
            return bool(np.all(annotated[y, 300:390] == bgr, axis=1).all())

        self.assertTrue(row_is(500, results._YELLOW), "baseline (Min) not drawn")
        self.assertTrue(row_is(100, results._MAGENTA), "solvent front (Max) not drawn")
        self.assertTrue(row_is(300, results._BLACK), "H-line not drawn in black")
        self.assertTrue(np.all(annotated[50:450, 50] == results._BLUE, axis=1).any(), "V-line")
        self.assertTrue(np.all(annotated == results._ORANGE, axis=2).any(), "spot ring")

    def test_old_rotation_and_plate_area_fields_are_ignored(self) -> None:
        # Sent by clients of earlier versions; any value must be harmless.
        for rotation, fine, region in (
            (90, 10, {"x": 1, "y": 2, "width": 3, "height": 4}),
            ("sideways", "x", "everywhere"),
            (None, [], {"x": "a"}),
        ):
            payload = {
                "isLocalImage": True,
                "imageData": _png_data_url(width=400, height=600),
                "rotation": rotation,
                "fineRotation": fine,
                "plateRegion": region,
                "lines": [{"type": "min", "y": 350}, {"type": "max", "y": 50}],
                "spots": [{"x": 300, "y": 200}],
            }
            response = _post_json(self.client, "calculate_rf", payload)
            self.assertEqual(response.status_code, 200, payload)
            body = response.json()
            self.assertEqual(body["rf_values"][0]["rf"], 0.5)
            name = body["annotated_image_url"].split("/")[-1]
            annotated = cv2.imread(os.path.join(settings.MEDIA_ROOT, name))
            assert annotated is not None
            self.assertEqual(annotated.shape[:2], (600, 400))  # not turned
            csv_name = body["csv_url"].split("/")[-1]
            with open(os.path.join(settings.MEDIA_ROOT, csv_name), encoding="utf-8") as fh:
                meta = _read_csv(fh.read())[0]
            self.assertFalse({"rotation", "plate area"} & set(meta), meta)

    def test_missing_min_max_lines_is_rejected(self) -> None:
        payload = {
            "isLocalImage": True,
            "imageData": _png_data_url(),
            "lines": [{"type": "vertical", "x": 10, "text": "a"}],
            "spots": [{"x": 5, "y": 5}],
        }
        response = self.client.post(
            reverse("calculate_rf"), data=payload, content_type="application/json"
        )
        self.assertEqual(response.status_code, 400)


class CsrfTests(SimpleTestCase):
    """Verify CSRF is enforced on calculate_rf and the token flow works.

    Django's default test client bypasses CSRF, so these use a client with
    ``enforce_csrf_checks=True`` to exercise the real browser behaviour.
    """

    def tearDown(self) -> None:
        for pattern in ("annotated_*.png", "rf_values_*.csv"):
            for path in glob.glob(os.path.join(settings.MEDIA_ROOT, pattern)):
                os.remove(path)

    def test_post_without_csrf_token_is_rejected(self) -> None:
        client = Client(enforce_csrf_checks=True)
        response = client.post(
            reverse("calculate_rf"), data=_valid_payload(), content_type="application/json"
        )
        self.assertEqual(response.status_code, 403)

    def test_post_with_csrf_token_is_accepted(self) -> None:
        client = Client(enforce_csrf_checks=True)
        client.get(reverse("upload_image"))  # @ensure_csrf_cookie sets the cookie
        token = client.cookies["csrftoken"].value
        response = client.post(
            reverse("calculate_rf"),
            data=_valid_payload(),
            content_type="application/json",
            HTTP_X_CSRFTOKEN=token,
        )
        self.assertEqual(response.status_code, 200)


def _blobs_data_url(centers: list[tuple[int, int]], size: int = 500) -> str:
    """A light image with dark filled circles at ``centers`` (for detection)."""
    image = np.full((size, size, 3), 245, dtype=np.uint8)
    for cx, cy in centers:
        cv2.circle(image, (cx, cy), 20, (40, 40, 40), -1)
    ok, buffer = cv2.imencode(".png", image)
    assert ok
    return "data:image/png;base64," + base64.b64encode(buffer.tobytes()).decode("ascii")


class HealthzTests(SimpleTestCase):
    def test_healthz_returns_ok_with_version(self) -> None:
        from config import __version__

        response = Client().get(reverse("healthz"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ok")
        self.assertEqual(response.json()["version"], __version__)
        self.assertEqual(set(response.json()["build"]), {"commit", "built"})


class BuildInfoTests(SimpleTestCase):
    COMMIT = "50eada0c8c58288a4e4b6be08d3ae6f985ea4a9a"

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.git = Path(folder.name) / "git"
        (self.git / "refs/heads").mkdir(parents=True)
        self.target = Path(folder.name) / "build.json"

    def test_commit_of_a_branch_a_packed_branch_and_a_detached_head(self) -> None:
        (self.git / "HEAD").write_text("ref: refs/heads/main\n")
        self.assertEqual(build_info.commit_from_git(self.git), "")
        (self.git / "packed-refs").write_text(
            f"# pack-refs with: peeled\n{'b' * 40} refs/heads/other\n{'a' * 40} refs/heads/main\n"
        )
        self.assertEqual(build_info.commit_from_git(self.git), "a" * 40)
        (self.git / "refs/heads/main").write_text(self.COMMIT + "\n")
        self.assertEqual(build_info.commit_from_git(self.git), self.COMMIT)
        (self.git / "HEAD").write_text("c" * 40 + "\n")
        self.assertEqual(build_info.commit_from_git(self.git), "c" * 40)

    def test_the_build_argument_wins_and_the_short_commit_is_read_back(self) -> None:
        (self.git / "HEAD").write_text("c" * 40)
        with mock.patch.dict(os.environ, {"BUILD_COMMIT": self.COMMIT}):
            build_info.write(self.git, self.target)
        info = build_info.read(self.target)
        self.assertEqual(info["commit"], "50eada0")
        self.assertRegex(info["built"], r"^\d{4}-\d\d-\d\d \d\d:\d\d UTC$")

    def test_a_missing_or_broken_file_is_an_unknown_build(self) -> None:
        self.assertEqual(build_info.read(self.target), {"commit": "", "built": ""})
        for text in ("not json", "[]", "{}"):
            self.target.write_text(text)
            self.assertEqual(build_info.read(self.target), {"commit": "", "built": ""})

    def test_the_build_is_in_the_tooltip_of_the_version(self) -> None:
        build = {"commit": "50eada0", "built": "2026-12-23 18:21 UTC"}
        with mock.patch("tlc.views.BUILD", build):
            page = Client().get(reverse("upload_image")).content.decode()
        tooltip = f"Version {__version__}, build 50eada0, built 2026-12-23 18:21 UTC"
        self.assertIn(f'title="{tooltip}">v{__version__}</span>', page)


class VersionTests(SimpleTestCase):
    def test_pyproject_and_package_versions_match(self) -> None:
        import tomllib
        from pathlib import Path

        from config import __version__

        pyproject = Path(settings.BASE_DIR) / "pyproject.toml"
        data = tomllib.loads(pyproject.read_text())
        self.assertEqual(data["project"]["version"], __version__)


class SecurityHeaderTests(SimpleTestCase):
    def test_csp_header_locks_scripts_without_unsafe_inline(self) -> None:
        response = Client().get(reverse("upload_image"))
        csp = response.headers.get("Content-Security-Policy", "")
        self.assertIn("default-src 'self'", csp)
        self.assertIn("script-src 'self'", csp)
        self.assertIn("connect-src 'self'", csp)
        self.assertNotIn("unsafe-inline", csp)
        self.assertNotIn("unsafe-eval", csp)


_BLOBS = [(120, 120), (360, 130), (240, 360)]


def _post_json(client: Client, name: str, payload: dict[str, Any]) -> Any:
    return client.post(reverse(name), data=payload, content_type="application/json")


class DetectSpotsTests(SimpleTestCase):
    """TLC-SpotDet through /detect-spots/ (loads the real model).

    The synthetic circles are not TLC spots, but the model reliably finds them
    (confidence ~0.95), which is enough to pin the band and region logic.
    """

    def setUp(self) -> None:
        self.client = Client()

    def _detect(self, centers: list[tuple[int, int]], **extra: Any) -> Any:
        payload = {"isLocalImage": True, "imageData": _blobs_data_url(centers), **extra}
        return _post_json(self.client, "detect_spots", payload)

    def test_finds_spots_between_min_and_max(self) -> None:
        response = self._detect(_BLOBS, minY=480, maxY=20)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["count"], len(_BLOBS))
        for spot in body["spots"]:
            self.assertTrue(
                any(abs(spot["x"] - cx) < 6 and abs(spot["y"] - cy) < 6 for cx, cy in _BLOBS),
                f"unexpected spot {spot}",
            )
            self.assertGreaterEqual(spot["conf"], 0.25)

    def test_only_the_band_between_the_lines_is_searched(self) -> None:
        # The blob at y=360 lies below the baseline at y=300.
        body = self._detect(_BLOBS, minY=300, maxY=50).json()
        self.assertEqual(sorted(round(s["y"], -1) for s in body["spots"]), [120, 130])
        self.assertEqual(body["roi"], [0, 50 - 12, 500, 300 + 12])  # TLC_BAND_MARGIN

    def test_each_spot_carries_its_box_size(self) -> None:
        # The circles have a 20 px radius; the browser judges duplicates by it.
        spots = self._detect(_BLOBS, minY=480, maxY=20).json()["spots"]
        for spot in spots:
            self.assertAlmostEqual(spot["w"], 40, delta=6)
            self.assertAlmostEqual(spot["h"], 40, delta=6)

    def test_every_candidate_is_returned_in_the_model_order(self) -> None:
        # Two boxes on one spot stay two candidates here, as in version 1
        # (tools/legacy_equivalence.py compares x, y and conf); the browser
        # decides which to propose.
        from tlc.inference import spot_model

        model, _ = spot_model()
        fake = [
            {"x1": 100.0, "y1": 200.0, "x2": 140.0, "y2": 240.0, "conf": 0.4, "cls": 0},
            {"x1": 90.0, "y1": 192.0, "x2": 150.0, "y2": 250.0, "conf": 0.8, "cls": 0},
        ]
        with mock.patch.object(model, "predict", return_value=fake):
            spots = self._detect([], minY=480, maxY=20).json()["spots"]
        self.assertEqual(
            spots,
            [  # y is offset by the strip's top, maxY - 12 = 8
                {"x": 120.0, "y": 8.0 + 220.0, "conf": 0.4, "w": 40.0, "h": 40.0},
                {"x": 120.0, "y": 8.0 + 221.0, "conf": 0.8, "w": 60.0, "h": 58.0},
            ],
        )

    def test_line_order_does_not_matter_for_the_band(self) -> None:
        a = self._detect(_BLOBS, minY=300, maxY=50).json()["spots"]
        b = self._detect(_BLOBS, minY=50, maxY=300).json()["spots"]
        self.assertEqual(a, b)

    def test_plate_area_limits_the_x_range(self) -> None:
        region = {"x": 0, "y": 0, "width": 300, "height": 500}  # excludes x=360
        body = self._detect(_BLOBS, minY=480, maxY=20, region=region).json()
        self.assertEqual(sorted(round(s["x"], -1) for s in body["spots"]), [120, 240])
        self.assertTrue(all(s["x"] < 300 for s in body["spots"]))

    def test_blank_image_yields_no_spots(self) -> None:
        response = self._detect([], minY=480, maxY=20)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["count"], 0)

    def test_min_and_max_are_required(self) -> None:
        for extra in ({}, {"minY": 400}, {"minY": "a", "maxY": 20}):
            response = self._detect(_BLOBS, **extra)
            self.assertEqual(response.status_code, 400, extra)
            self.assertIn("Min and Max", response.json()["error"])

    def test_a_band_outside_the_image_is_rejected(self) -> None:
        # Version 1's rule: the strip (band +/- margin, clipped to the image) must
        # be more than 2 px tall. Here it lies wholly above the image.
        response = self._detect(_BLOBS, minY=-50, maxY=-100)
        self.assertEqual(response.status_code, 400)

    def test_a_degenerate_band_still_searches_the_margin(self) -> None:
        # Min == Max still leaves a 24 px strip, as in version 1; calculate_rf
        # is what refuses coincident lines.
        body = self._detect(_BLOBS, minY=120, maxY=120).json()
        self.assertEqual(body["roi"], [0, 108, 500, 132])

    def test_response_identifies_the_model(self) -> None:
        model = self._detect([], minY=480, maxY=20).json()["model"]
        self.assertEqual(model["name"], "TLC-SpotDet")
        self.assertEqual(model["file"], "spot_best.onnx")
        self.assertEqual(model["sha256"], SPOT_SHA256)
        self.assertEqual(model["imgsz"], 1280)


SPOT_SHA256 = "cc0d979487ef228d5cb106c7e75d80787d94b41d67653b08ee70d60e028019c5"
LINE_SHA256 = "895bd9e1971ed74c58bbb03fe78a6ba84b6f46747775e88c20d8239dd38b3869"


def _det(cls: int, y: float, conf: float) -> dict[str, Any]:
    return {"x1": 0.0, "y1": y - 60, "x2": 100.0, "y2": y + 60, "conf": conf, "cls": cls}


class LineAssignmentTests(SimpleTestCase):
    """Version 1's baseline/front rules, without the model (tlc.detection.assign_lines)."""

    MIN, MAX = 1, 0  # the deployed model's ids (SI Table S2)

    def _assign(self, dets: list[dict[str, Any]], height: int = 1000) -> Any:
        return assign_lines(dets, height, min_cls=self.MIN, max_cls=self.MAX)

    def test_lower_line_is_the_baseline_whatever_its_class(self) -> None:
        # Classes swapped relative to position: position wins.
        result = self._assign([_det(self.MIN, 100, 0.9), _det(self.MAX, 800, 0.8)])
        self.assertEqual(result, {"minY": 800, "maxY": 100, "estimated": None})

    def test_most_confident_box_per_class_is_used(self) -> None:
        dets = [
            _det(self.MIN, 850, 0.3),
            _det(self.MIN, 820, 0.7),
            _det(self.MAX, 150, 0.6),
            _det(self.MAX, 90, 0.2),
        ]
        self.assertEqual(self._assign(dets), {"minY": 820, "maxY": 150, "estimated": None})

    def test_single_upper_line_is_the_front_and_baseline_is_estimated(self) -> None:
        result = self._assign([_det(self.MAX, 120, 0.9)])
        self.assertEqual(result, {"minY": 900.0, "maxY": 120, "estimated": "min"})

    def test_single_lower_line_is_the_baseline_and_front_is_estimated(self) -> None:
        result = self._assign([_det(self.MAX, 700, 0.9)])
        self.assertEqual(result, {"minY": 700, "maxY": 100.0, "estimated": "max"})

    def test_unknown_classes_and_no_detections_give_none(self) -> None:
        self.assertIsNone(self._assign([]))
        self.assertIsNone(self._assign([_det(7, 500, 0.9)]))


class AgreedLinesTests(SimpleTestCase):
    """One line per class from several passes (tlc.detection.agreed_lines)."""

    def _ys(self, passes: list[list[dict[str, Any]]], conf: float = 0.02) -> dict[int, float]:
        lines = agreed_lines(passes, 1000, conf)
        return {d["cls"]: round((d["y1"] + d["y2"]) / 2) for d in lines}

    def test_a_line_seen_in_both_passes_beats_a_stronger_box_seen_in_one(self) -> None:
        passes = [[_det(1, 555, 0.05), _det(1, 838, 0.03)], [_det(1, 842, 0.04)]]
        self.assertEqual(self._ys(passes), {1: 842})  # the more confident of the two boxes

    def test_a_box_seen_in_one_pass_needs_twice_the_threshold(self) -> None:
        self.assertEqual(self._ys([[_det(1, 555, 0.03)], []]), {})
        self.assertEqual(self._ys([[_det(1, 555, 0.05)], []]), {1: 555})

    def test_two_boxes_of_one_pass_count_once(self) -> None:
        self.assertEqual(self._ys([[_det(1, 555, 0.03), _det(1, 557, 0.03)], []]), {})

    def test_classes_are_kept_apart(self) -> None:
        passes = [[_det(0, 500, 0.03)], [_det(1, 500, 0.03)]]
        self.assertEqual(self._ys(passes), {})

    def test_a_single_pass_gives_the_best_box_of_each_class(self) -> None:
        dets = [_det(1, 700, 0.06), _det(1, 850, 0.2), _det(0, 100, 0.07), _det(0, 200, 0.01)]
        self.assertEqual(self._ys([dets], conf=0.05), {0: 100, 1: 850})

    def test_no_boxes_give_no_lines(self) -> None:
        self.assertEqual(agreed_lines([[], []], 1000, 0.02), [])


class DetectLinesTests(SimpleTestCase):
    """/detect-lines/ contract. The model needs a real plate to find lines, so
    the success path stubs inference; the class mapping is checked on the real
    session."""

    def setUp(self) -> None:
        self.client = Client()

    def test_real_model_declares_max_then_min(self) -> None:
        from tlc.inference import line_model

        model, info = line_model()
        self.assertEqual(model.names, {0: "max_line", 1: "min_line"})
        self.assertEqual((model.class_id("min_line"), model.class_id("max_line")), (1, 0))
        self.assertEqual(info.sha256, LINE_SHA256)
        self.assertEqual(info.imgsz, 1024)

    def test_blank_image_reports_no_lines(self) -> None:
        payload = {"isLocalImage": True, "imageData": _blobs_data_url([])}
        response = _post_json(self.client, "detect_lines", payload)
        self.assertEqual(response.status_code, 400)
        self.assertIn("No reference lines", response.json()["error"])

    def test_detected_lines_are_returned_in_image_coordinates(self) -> None:
        from tlc.inference import line_model

        model, _ = line_model()
        fake = [_det(1, 430, 0.8), _det(0, 60, 0.7)]
        with mock.patch.object(model, "predict", return_value=fake):
            payload = {"isLocalImage": True, "imageData": _blobs_data_url([])}
            body = _post_json(self.client, "detect_lines", payload).json()
        self.assertEqual((body["minY"], body["maxY"], body["estimated"]), (430, 60, None))
        self.assertEqual(body["model"]["name"], "TLC-LineDet")

    def test_the_model_sees_the_image_in_both_colourings(self) -> None:
        from tlc.inference import line_model

        model, _ = line_model()
        passes = [[_det(1, 280, 0.04), _det(0, 40, 0.09)], [_det(1, 420, 0.05), _det(0, 41, 0.08)]]
        with mock.patch.object(model, "predict", side_effect=passes) as predict:
            payload = {"isLocalImage": True, "imageData": _blobs_data_url([])}
            body = _post_json(self.client, "detect_lines", payload).json()
        self.assertEqual([c.kwargs["swap_red_blue"] for c in predict.call_args_list], [False, True])
        self.assertEqual([c.kwargs["conf"] for c in predict.call_args_list], [0.01, 0.01])
        self.assertEqual((body["minY"], body["maxY"], body["estimated"]), (420, 40, None))

    def test_swapping_red_and_blue_equals_a_swapped_image(self) -> None:
        from tlc.inference import line_model

        model, _ = line_model()
        image = np.random.default_rng(1).integers(0, 255, (300, 200, 3), np.uint8)
        swapped = model._preprocess(image, True)[0]
        np.testing.assert_array_equal(swapped, model._preprocess(image[:, :, ::-1], False)[0])

    def test_plate_area_crops_the_input_and_offsets_the_result(self) -> None:
        from tlc.inference import line_model

        model, _ = line_model()
        fake = [_det(1, 150, 0.8), _det(0, 20, 0.7)]  # in plate-box coordinates
        payload = {
            "isLocalImage": True,
            "imageData": _blobs_data_url([]),  # 500 x 500
            "region": {"x": 100, "y": 200, "width": 300, "height": 250},
        }
        with mock.patch.object(model, "predict", return_value=fake) as predict:
            body = _post_json(self.client, "detect_lines", payload).json()
        self.assertEqual(predict.call_args.args[0].shape[:2], (250, 300))
        self.assertEqual((body["minY"], body["maxY"]), (350, 220))

    def test_plate_area_estimate_refers_to_the_box(self) -> None:
        from tlc.inference import line_model

        model, _ = line_model()
        payload = {
            "isLocalImage": True,
            "imageData": _blobs_data_url([]),
            "region": {"x": 0, "y": 100, "width": 500, "height": 200},
        }
        with mock.patch.object(model, "predict", return_value=[_det(0, 30, 0.9)]):
            body = _post_json(self.client, "detect_lines", payload).json()
        # Upper half of the box -> the front; baseline estimated at 90 % of it.
        self.assertEqual((body["maxY"], body["minY"], body["estimated"]), (130, 280.0, "min"))

    def test_inference_failure_is_a_500_without_details(self) -> None:
        from tlc.inference import line_model

        model, _ = line_model()
        with mock.patch.object(model, "predict", side_effect=RuntimeError("secret detail")):
            payload = {"isLocalImage": True, "imageData": _blobs_data_url([])}
            with self.assertLogs("tlc.views", level="ERROR"):
                response = _post_json(self.client, "detect_lines", payload)
        self.assertEqual(response.status_code, 500)
        self.assertNotIn("secret", response.json()["error"])


class OnnxArenaTests(SimpleTestCase):
    def test_sessions_are_built_without_the_memory_arena(self) -> None:
        """The arena held ~500 MB per worker after a 50 MP plate."""
        from tlc import inference

        captured = []

        class Fake:
            imgsz = 640

            def __init__(self, path: str, sess_options: Any) -> None:
                captured.append(sess_options)
                self.sess = mock.Mock()
                self.sess.get_modelmeta.return_value.custom_metadata_map = {}

        with mock.patch.dict(inference._sessions, {}, clear=True):
            inference._load("x", "X", Path(settings.LINE_MODEL_PATH), Fake)
        self.assertFalse(captured[0].enable_cpu_mem_arena)


class ModelLoadingTests(SimpleTestCase):
    def test_concurrent_first_use_builds_one_session(self) -> None:
        import threading

        from tlc import inference

        built: list[str] = []

        class Fake:
            imgsz = 1

            def __init__(self, path: str, sess_options: object = None) -> None:
                built.append(path)
                time.sleep(0.05)  # widen the race window
                self.sess = mock.Mock()
                self.sess.get_modelmeta.return_value.custom_metadata_map = {}

        with mock.patch.dict(inference._sessions, clear=True):
            threads = [
                threading.Thread(
                    target=inference._load,
                    args=("k", "Fake", settings.SPOT_MODEL_PATH, Fake),
                )
                for _ in range(8)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(len(built), 1)


class ServeImageSecurityTests(SimpleTestCase):
    def setUp(self) -> None:
        self.client = Client()

    def test_path_traversal_is_rejected(self) -> None:
        response = self.client.get(reverse("serve_image"), {"file_path": "../../../../etc/passwd"})
        self.assertEqual(response.status_code, 404)

    def test_legitimate_media_file_is_served(self) -> None:
        os.makedirs(settings.MEDIA_ROOT, exist_ok=True)
        name = "unit_test_image.png"
        cv2.imwrite(os.path.join(settings.MEDIA_ROOT, name), np.zeros((4, 4, 3), np.uint8))
        try:
            response = self.client.get(reverse("serve_image"), {"file_path": name})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["Content-Type"], "image/png")
        finally:
            os.remove(os.path.join(settings.MEDIA_ROOT, name))


class FetchImageSecurityTests(SimpleTestCase):
    def setUp(self) -> None:
        self.client = Client()

    def test_missing_url_is_rejected(self) -> None:
        response = self.client.get(reverse("fetch_image"))
        self.assertEqual(response.status_code, 400)

    def test_loopback_url_is_rejected(self) -> None:
        response = self.client.get(reverse("fetch_image"), {"url": "http://127.0.0.1/x.png"})
        self.assertEqual(response.status_code, 400)

    def test_non_http_scheme_is_rejected(self) -> None:
        response = self.client.get(reverse("fetch_image"), {"url": "file:///etc/passwd"})
        self.assertEqual(response.status_code, 400)

    def test_redirect_to_private_ip_is_rejected(self) -> None:
        # A public URL that redirects to a private address must not be followed.
        with mock.patch("tlc.views._pinned_get") as mock_get:
            mock_get.return_value = _fake_response(302, {"Location": "http://10.0.0.1/x.png"})
            response = self.client.get(reverse("fetch_image"), {"url": "http://93.184.216.34/a"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(mock_get.call_count, 1)  # private target never fetched

    def test_public_redirect_is_followed(self) -> None:
        ok, buf = cv2.imencode(".png", np.zeros((8, 8, 3), np.uint8))
        assert ok
        with mock.patch("tlc.views._pinned_get") as mock_get:
            mock_get.side_effect = [
                _fake_response(302, {"Location": "http://93.184.216.34/final.png"}),
                _fake_response(200, body=buf.tobytes()),
            ]
            response = self.client.get(reverse("fetch_image"), {"url": "http://93.184.216.34/a"})
        self.assertEqual(response.status_code, 200)
        name = response.json()["imagePath"]
        os.remove(os.path.join(settings.MEDIA_ROOT, name))


class DecodeExifTests(SimpleTestCase):
    def test_exif_orientation_is_applied(self) -> None:
        # A 100x50 image tagged orientation=6 (rotate 90° CW on display) must
        # decode to 50 wide x 100 tall, matching what the browser shows.
        image = Image.new("RGB", (100, 50), (200, 30, 30))
        exif = image.getexif()
        exif[274] = 6  # EXIF Orientation tag
        buf = io.BytesIO()
        image.save(buf, format="JPEG", exif=exif)
        data_url = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()

        decoded = _decode_data_url(data_url)
        assert decoded is not None
        self.assertEqual(decoded.shape[0], 100)  # height
        self.assertEqual(decoded.shape[1], 50)  # width

    def test_both_image_sources_are_analysed_upright(self) -> None:
        """A sideways-stored phone photo (EXIF 6 and 8, JPEG and WebP) is
        analysed as the browser shows it, whether uploaded or from the ELN.
        Checked through calculate_rf: the saved annotated image is upright."""
        client = Client()
        os.makedirs(settings.MEDIA_ROOT, exist_ok=True)
        for fmt, orientation in (("JPEG", 6), ("JPEG", 8), ("WEBP", 6)):
            stored = Image.new("RGB", (300, 200), (230, 230, 230))  # landscape
            exif = stored.getexif()
            exif[274] = orientation
            buf = io.BytesIO()
            stored.save(buf, format=fmt, exif=exif)
            raw = buf.getvalue()
            name = f"exif_test_{orientation}.{fmt.lower()}"
            with open(os.path.join(settings.MEDIA_ROOT, name), "wb") as fh:
                fh.write(raw)
            mime = f"image/{fmt.lower()}"
            sources = {
                "upload": {
                    "isLocalImage": True,
                    "imageSrc": name,
                    "imageData": f"data:{mime};base64," + base64.b64encode(raw).decode(),
                },
                "eln": {"isLocalImage": False, "imageSrc": name},
            }
            try:
                for source, image in sources.items():
                    payload = image | {
                        "lines": [{"type": "min", "y": 250}, {"type": "max", "y": 50}],
                        "spots": [{"x": 100, "y": 150}],
                    }
                    response = client.post(
                        reverse("calculate_rf"), data=payload, content_type="application/json"
                    )
                    self.assertEqual(response.status_code, 200, (fmt, orientation, source))
                    out = response.json()["annotated_image_url"].split("/")[-1]
                    saved = cv2.imread(os.path.join(settings.MEDIA_ROOT, out))
                    assert saved is not None
                    os.remove(os.path.join(settings.MEDIA_ROOT, out))
                    os.remove(glob.glob(os.path.join(settings.MEDIA_ROOT, "rf_values_*.csv"))[0])
                    self.assertEqual(saved.shape[:2], (300, 200), (fmt, orientation, source))
            finally:
                os.remove(os.path.join(settings.MEDIA_ROOT, name))

    def test_invalid_payload_returns_none(self) -> None:
        self.assertIsNone(_decode_data_url("data:image/png;base64,not-valid-base64!!"))


class CleanupMediaCommandTests(SimpleTestCase):
    def test_removes_old_keeps_new_and_gitkeep(self) -> None:
        tmp = tempfile.mkdtemp()
        try:
            old = os.path.join(tmp, "annotated_old.png")
            new = os.path.join(tmp, "annotated_new.png")
            keep = os.path.join(tmp, ".gitkeep")
            for path in (old, new, keep):
                open(path, "w").close()
            stale = time.time() - 3 * 3600
            os.utime(old, (stale, stale))
            os.utime(keep, (stale, stale))  # protected despite being old

            with self.settings(MEDIA_ROOT=tmp):
                call_command("cleanup_media", "--hours", "1")

            self.assertFalse(os.path.exists(old))
            self.assertTrue(os.path.exists(new))
            self.assertTrue(os.path.exists(keep))
        finally:
            shutil.rmtree(tmp)

    def test_dry_run_deletes_nothing(self) -> None:
        tmp = tempfile.mkdtemp()
        try:
            old = os.path.join(tmp, "annotated_old.png")
            open(old, "w").close()
            stale = time.time() - 3 * 3600
            os.utime(old, (stale, stale))
            with self.settings(MEDIA_ROOT=tmp):
                call_command("cleanup_media", "--hours", "1", "--dry-run")
            self.assertTrue(os.path.exists(old))
        finally:
            shutil.rmtree(tmp)


class MediaSweepTests(SimpleTestCase):
    """Automatic pruning of MEDIA_ROOT (tlc/media.py)."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        media._last_sweep = 0.0
        self.addCleanup(setattr, media, "_last_sweep", 0.0)

    def _file(self, name: str, age_hours: float) -> str:
        path = os.path.join(self.tmp, name)
        open(path, "w").close()
        stamp = time.time() - age_hours * 3600
        os.utime(path, (stamp, stamp))
        return path

    def test_write_prunes_files_unused_for_the_max_age(self) -> None:
        old = self._file("old.png", 30)
        recent = self._file("recent.png", 2)
        keep = self._file(".gitkeep", 300)
        with self.settings(MEDIA_ROOT=self.tmp, MEDIA_MAX_AGE_HOURS=24):
            media.write("new.csv", "x")
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(recent))
        self.assertTrue(os.path.exists(keep))
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "new.csv")))

    def test_sweeps_at_most_once_per_interval(self) -> None:
        with self.settings(MEDIA_ROOT=self.tmp, MEDIA_MAX_AGE_HOURS=24, MEDIA_SWEEP_MINUTES=15):
            media.write("a.png", b"x")
            old = self._file("old.png", 30)
            media.write("b.png", b"x")
            self.assertTrue(os.path.exists(old))  # swept a moment ago
            media._last_sweep -= 16 * 60
            media.write("c.png", b"x")
            self.assertFalse(os.path.exists(old))

    def test_zero_max_age_turns_sweeps_off(self) -> None:
        old = self._file("old.png", 1000)
        with self.settings(MEDIA_ROOT=self.tmp, MEDIA_MAX_AGE_HOURS=0):
            media.write("a.png", b"x")
        self.assertTrue(os.path.exists(old))

    def test_an_image_in_use_is_kept(self) -> None:
        """Age counts from the last request that read the image."""
        name = "plate.png"
        path = os.path.join(self.tmp, name)
        cv2.imwrite(path, np.full((40, 40, 3), 255, np.uint8))
        stamp = time.time() - 30 * 3600
        os.utime(path, (stamp, stamp))
        with self.settings(MEDIA_ROOT=self.tmp, MEDIA_MAX_AGE_HOURS=24):
            _post_json(self.client, "detect_lines", {"imageSrc": name})
            media.write("other.csv", "x")
        self.assertTrue(os.path.exists(path))

    def test_a_pruned_image_asks_to_load_it_again(self) -> None:
        with self.settings(MEDIA_ROOT=self.tmp):
            response = _post_json(self.client, "detect_lines", {"imageSrc": "gone.png"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("load it again", response.json()["error"])

    def test_upload_endpoint_triggers_a_sweep(self) -> None:
        old = self._file("old.png", 30)
        buffer = io.BytesIO()
        Image.new("RGB", (8, 8)).save(buffer, "PNG")
        upload = SimpleUploadedFile("p.png", buffer.getvalue(), content_type="image/png")
        with self.settings(MEDIA_ROOT=self.tmp, MEDIA_MAX_AGE_HOURS=24):
            response = self.client.post(reverse("upload_image_file"), {"image": upload})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(os.path.exists(old))


class AdmissionTests(SimpleTestCase):
    """Image jobs start when the memory they need is free (tlc/admission.py)."""

    MB = 1024 * 1024

    def setUp(self) -> None:
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        self.claims_file = os.path.join(tmp, "claims.json")
        override = self.settings(IMAGE_JOB_CLAIMS_FILE=self.claims_file)
        override.enable()
        self.addCleanup(override.disable)
        # A large machine, so the reserve is the configured one everywhere.
        for name, value in (("_cgroup_limit", None), ("_meminfo_field", 64 * 1024 * self.MB)):
            patcher = mock.patch(f"tlc.admission.{name}", return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_another_workers_claim_counts(self) -> None:
        """Two workers checking at once must not both take the same memory."""
        with open(self.claims_file, "w") as fh:
            json.dump({str(os.getppid()): 1000 * self.MB}, fh)  # a live process
        with (
            mock.patch("tlc.admission.free_bytes", return_value=2000 * self.MB),
            self.settings(IMAGE_JOB_RESERVE_MB=300, IMAGE_JOB_WAIT_SECONDS=0),
            self.assertRaises(admission.Busy),
            admission.admit(1000 * self.MB),
        ):
            pass

    def test_a_dead_workers_claim_is_dropped(self) -> None:
        dead = 2**22 + 12345  # above Linux's pid_max default: never alive
        with open(self.claims_file, "w") as fh:
            json.dump({str(dead): 1000 * self.MB}, fh)
        with (
            mock.patch("tlc.admission.free_bytes", return_value=2000 * self.MB),
            self.settings(IMAGE_JOB_RESERVE_MB=300, IMAGE_JOB_WAIT_SECONDS=0),
            admission.admit(1000 * self.MB),
        ):
            with open(self.claims_file) as fh:
                self.assertEqual(json.load(fh), {str(os.getpid()): 1000 * self.MB})
        with open(self.claims_file) as fh:
            self.assertEqual(json.load(fh), {})

    def test_the_estimate_is_renewed_while_waiting(self) -> None:
        estimates = iter([1500 * self.MB, 500 * self.MB])
        with (
            mock.patch("tlc.admission.free_bytes", return_value=1000 * self.MB),
            self.settings(IMAGE_JOB_RESERVE_MB=300, IMAGE_JOB_WAIT_SECONDS=2),
            admission.admit(lambda: next(estimates)),
        ):
            pass

    def test_runs_when_it_fits(self) -> None:
        with (
            mock.patch("tlc.admission.free_bytes", return_value=2000 * self.MB),
            self.settings(IMAGE_JOB_RESERVE_MB=300, IMAGE_JOB_WAIT_SECONDS=0),
            admission.admit(1000 * self.MB),
        ):
            pass

    def test_busy_when_it_does_not_fit_in_time(self) -> None:
        with (
            mock.patch("tlc.admission.free_bytes", return_value=1200 * self.MB),
            self.settings(IMAGE_JOB_RESERVE_MB=300, IMAGE_JOB_WAIT_SECONDS=0),
            self.assertRaises(admission.Busy),
            admission.admit(1000 * self.MB),  # 1200 - 300 reserve < 1000
        ):
            pass

    def test_running_jobs_count_against_free_memory(self) -> None:
        with (
            mock.patch("tlc.admission.free_bytes", return_value=2000 * self.MB),
            self.settings(IMAGE_JOB_RESERVE_MB=300, IMAGE_JOB_WAIT_SECONDS=0),
            admission.admit(1000 * self.MB),
            self.assertRaises(admission.Busy),
            admission.admit(1000 * self.MB),  # 2000 - 300 - 1000 claimed < 1000
        ):
            pass

    def test_a_waiting_job_starts_when_one_finishes(self) -> None:
        started = threading.Event()
        release = threading.Event()

        def first() -> None:
            with admission.admit(1000 * self.MB):
                started.set()
                release.wait(5)

        with (
            mock.patch("tlc.admission.free_bytes", return_value=2000 * self.MB),
            self.settings(IMAGE_JOB_RESERVE_MB=300, IMAGE_JOB_WAIT_SECONDS=5),
        ):
            thread = threading.Thread(target=first)
            thread.start()
            started.wait(5)
            threading.Timer(0.2, release.set).start()
            with admission.admit(1000 * self.MB):
                self.assertTrue(release.is_set())
            thread.join()

    def test_job_bytes_follow_the_measurements(self) -> None:
        mp50 = 6120 * 8160
        self.assertEqual(admission.job_bytes(6120, 8160), 16 * mp50)
        self.assertEqual(admission.job_bytes(6120, 8160, cached=True), 7 * mp50)
        self.assertEqual(admission.job_bytes(6120, 8160, kind="lines", cached=True), 2 * mp50)
        self.assertEqual(admission.job_bytes(6120, 8160, kind="spots", cached=True), 5 * mp50)

    def test_reserve_is_at_most_a_tenth_of_the_total(self) -> None:
        mock.patch.stopall()  # this test sets the totals itself
        with (
            self.settings(IMAGE_JOB_RESERVE_MB=300),
            mock.patch("tlc.admission._cgroup_limit", return_value=1500 * self.MB),
            mock.patch("tlc.admission._meminfo_field", return_value=8000 * self.MB),
        ):
            self.assertEqual(admission.reserve_bytes(), 150 * self.MB)
        with (
            self.settings(IMAGE_JOB_RESERVE_MB=300),
            mock.patch("tlc.admission._cgroup_limit", return_value=None),
            mock.patch("tlc.admission._meminfo_field", return_value=8000 * self.MB),
        ):
            self.assertEqual(admission.reserve_bytes(), 300 * self.MB)
        self.assertEqual(
            admission.job_bytes(10, 10, load_models=True, extra=5),
            1600 + admission.MODEL_LOAD_BYTES + 5,
        )

    def test_cache_is_released_once_before_waiting(self) -> None:
        readings = iter([1000 * self.MB, 2000 * self.MB])
        release = mock.Mock()
        with (
            mock.patch("tlc.admission.free_bytes", side_effect=lambda: next(readings)),
            self.settings(IMAGE_JOB_RESERVE_MB=300, IMAGE_JOB_WAIT_SECONDS=0),
            admission.admit(1000 * self.MB, release=release),
        ):
            pass
        release.assert_called_once_with()

    def test_no_reading_admits(self) -> None:
        with (
            mock.patch("tlc.admission.free_bytes", return_value=None),
            self.settings(IMAGE_JOB_WAIT_SECONDS=0),
            admission.admit(10**15),
        ):
            pass

    def _cgroup(self, files: dict[str, str]) -> str:
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root)
        for name, text in files.items():
            path = os.path.join(root, name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as fh:
                fh.write(text)
        return root

    def test_cgroup_v2_counts_reclaimable_cache_as_free(self) -> None:
        from pathlib import Path

        root = self._cgroup(
            {
                "memory.max": "4000\n",
                "memory.current": "3000\n",
                "memory.stat": "anon 2000\ninactive_file 500\n",
            }
        )
        self.assertEqual(admission._cgroup_free(Path(root)), 1500)

    def test_cgroup_without_limit(self) -> None:
        from pathlib import Path

        root = self._cgroup({"memory.max": "max\n", "memory.current": "3000\n"})
        self.assertIsNone(admission._cgroup_free(Path(root)))

    def test_cgroup_v1(self) -> None:
        from pathlib import Path

        root = self._cgroup(
            {
                "memory/memory.limit_in_bytes": "4000\n",
                "memory/memory.usage_in_bytes": "3500\n",
                "memory/memory.stat": "total_inactive_file 100\n",
            }
        )
        self.assertEqual(admission._cgroup_free(Path(root)), 600)

    def test_busy_server_answers_503(self) -> None:
        with (
            mock.patch("tlc.admission.free_bytes", return_value=0),
            self.settings(IMAGE_JOB_WAIT_SECONDS=0),
        ):
            payload = {"isLocalImage": True, "imageData": _blobs_data_url([])}
            response = _post_json(self.client, "detect_lines", payload)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response["Retry-After"], "10")
        self.assertIn("busy", response.json()["error"])


class ImageCacheTests(SimpleTestCase):
    """Recently decoded images are kept per worker (tlc/imagecache.py)."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        imagecache.clear()
        self.addCleanup(imagecache.clear)
        self.path = os.path.join(self.tmp, "plate.png")
        cv2.imwrite(self.path, np.full((300, 200, 3), 200, np.uint8))

    def test_second_load_does_not_decode(self) -> None:
        from tlc.views import _decode_image_bytes

        decode = mock.Mock(side_effect=_decode_image_bytes)
        first = imagecache.load(self.path, decode)
        second = imagecache.load(self.path, decode)
        self.assertIs(first, second)
        self.assertEqual(decode.call_count, 1)

    def test_cached_image_is_read_only(self) -> None:
        from tlc.views import _decode_image_bytes

        image = imagecache.load(self.path, _decode_image_bytes)
        assert image is not None
        with self.assertRaises(ValueError):
            image[0, 0] = 0

    def test_a_replaced_file_is_decoded_again(self) -> None:
        from tlc.views import _decode_image_bytes

        imagecache.load(self.path, _decode_image_bytes)
        os.remove(self.path)
        cv2.imwrite(self.path, np.full((300, 200, 3), 10, np.uint8))
        stamp = time.time() + 5
        os.utime(self.path, (stamp, stamp))
        image = imagecache.load(self.path, _decode_image_bytes)
        assert image is not None
        self.assertEqual(int(image[0, 0, 0]), 10)

    def test_budget_drops_least_recently_used(self) -> None:
        from tlc.views import _decode_image_bytes

        other = os.path.join(self.tmp, "other.png")
        cv2.imwrite(other, np.full((300, 200, 3), 50, np.uint8))
        decode = mock.Mock(side_effect=_decode_image_bytes)
        with self.settings(IMAGE_CACHE_MB=0.2):  # room for one 300x200x3 image
            imagecache.load(self.path, decode)
            imagecache.load(other, decode)
            imagecache.load(self.path, decode)
        self.assertEqual(decode.call_count, 3)

    def test_contains_and_release_keep_the_one_in_use(self) -> None:
        from tlc.views import _decode_image_bytes

        other = os.path.join(self.tmp, "other.png")
        cv2.imwrite(other, np.full((30, 20, 3), 50, np.uint8))
        self.assertFalse(imagecache.contains(self.path))
        imagecache.load(self.path, _decode_image_bytes)
        imagecache.load(other, _decode_image_bytes)
        self.assertTrue(imagecache.contains(self.path))
        imagecache.release(keep=self.path)
        self.assertTrue(imagecache.contains(self.path))
        self.assertFalse(imagecache.contains(other))
        self.assertFalse(imagecache.contains(os.path.join(self.tmp, "missing.png")))

    def test_calculate_after_detect_draws_on_a_copy(self) -> None:
        """Detect Lines caches the image; Calculate RF must not draw on it."""
        payload = {
            "imageSrc": "plate.png",
            "lines": [{"type": "min", "y": 250}, {"type": "max", "y": 50}],
            "spots": [{"x": 100, "y": 150}],
        }
        with self.settings(MEDIA_ROOT=self.tmp):
            _post_json(self.client, "detect_lines", {"imageSrc": "plate.png"})
            response = _post_json(self.client, "calculate_rf", payload)
            self.assertEqual(response.status_code, 200)
            # From the cache (decoding again would raise), and still plain.
            cached = imagecache.load(self.path, mock.Mock(side_effect=AssertionError))
            assert cached is not None
            self.assertTrue((cached == 200).all())


class HeaderCheckTests(SimpleTestCase):
    """Size limits are checked from the header, before any decoding."""

    def test_oversized_image_is_refused_without_decoding(self) -> None:
        with (
            mock.patch("tlc.views.MAX_IMAGE_PIXELS", 1000),
            mock.patch("tlc.views._decode_image_bytes") as decode,
        ):
            payload = {"isLocalImage": True, "imageData": _blobs_data_url([])}
            response = _post_json(self.client, "detect_lines", payload)
        self.assertEqual(response.status_code, 400)
        self.assertIn("too large", response.json()["error"])
        decode.assert_not_called()

    def test_eln_image_is_stored_under_its_real_format(self) -> None:
        buffer = io.BytesIO()
        Image.new("RGB", (40, 30), (200, 200, 200)).save(buffer, "JPEG")
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        with (
            self.settings(MEDIA_ROOT=tmp),
            mock.patch("tlc.views._safe_address", return_value="93.184.216.34"),
            mock.patch(
                "tlc.views._fetch_following_safe_redirects",
                return_value=_fake_response(200, body=buffer.getvalue()),
            ),
        ):
            response = self.client.get(reverse("fetch_image"), {"url": "https://eln.example/a"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["imagePath"].endswith(".jpg"))

    def test_eln_resource_that_is_not_an_image_is_refused(self) -> None:
        with (
            mock.patch("tlc.views._safe_address", return_value="93.184.216.34"),
            mock.patch(
                "tlc.views._fetch_following_safe_redirects",
                return_value=_fake_response(200, body=b"<html>login</html>"),
            ),
        ):
            response = self.client.get(reverse("fetch_image"), {"url": "https://eln.example/a"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("not a valid image", response.json()["error"])


def _read_csv(text: str) -> tuple[dict[str, str], list[list[str]], str]:
    """Split a results CSV into its "#" metadata, table rows (header first)
    and the final Rf summary sentence."""
    meta: dict[str, str] = {}
    summary = ""
    table = []
    for line in text.splitlines():
        if line.startswith("# Rf summary: "):
            summary = line.removeprefix("# Rf summary: ")
        elif line.startswith("# "):
            key, _, value = line[2:].partition(": ")
            meta[key] = value
        else:
            table.append(line)
    return meta, list(csv.reader(table)), summary


class ProvenanceTests(SimpleTestCase):
    """The CSV records how each spot was placed and how the result was made."""

    def test_spot_source(self) -> None:
        self.assertEqual(results.spot_source({"x": 1, "y": 2}), "manual")
        self.assertEqual(results.spot_source({"auto": True}), "detected")
        self.assertEqual(results.spot_source({"auto": True, "moved": True}), "detected, moved")
        self.assertEqual(results.spot_source({"auto": "yes"}), "manual")  # booleans only

    def test_metadata_comes_first_and_summary_last(self) -> None:
        rows = results.build_rows([(0, 0, 0.5, "detected")], [], SIZE)
        text = results.csv_text(rows, [("app", "TLC RF Calculator 9"), ("image", "two\nlines")])
        lines = text.splitlines()
        self.assertEqual(lines[0], "# measurement: thin layer chromatography (TLC), CHMO:0001007")
        self.assertEqual(lines[1:3], ["# app: TLC RF Calculator 9", "# image: two lines"])
        self.assertTrue(lines[3].startswith("spot,lane,compound,Rf,source,x_px,y_px"))
        self.assertEqual(lines[4], "1,,Unknown,0.50,detected,0.0,0.0")
        self.assertTrue(lines[-1].startswith("# Rf summary: TLC (solvents), Rf ("))
        self.assertEqual(sum(not line.startswith("#") for line in lines), 2)  # header + 1 row

    def test_calculate_records_sources_and_provenance(self) -> None:
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        payload = {
            "isLocalImage": True,
            "imageData": _png_data_url(300, 300),
            "imageName": "plate 7.jpg",
            "lines": [{"type": "min", "y": 250}, {"type": "max", "y": 50}],
            "spots": [
                {"x": 100, "y": 150},
                {"x": 150, "y": 100, "auto": True},
                {"x": 200, "y": 200, "auto": True, "moved": True},
            ],
        }
        with self.settings(MEDIA_ROOT=tmp):
            body = _post_json(self.client, "calculate_rf", payload).json()
            name = body["csv_url"].rsplit("/", 1)[1]
            with open(os.path.join(tmp, name), encoding="utf-8") as fh:
                text = fh.read()
        self.assertEqual(
            sorted(row["source"] for row in body["rf_values"]),
            ["detected", "detected, moved", "manual"],
        )
        meta, table, summary = _read_csv(text)
        self.assertEqual(meta["working image"], "plate 7.jpg")
        self.assertEqual(meta["original image"], "plate 7.jpg")  # not optimised
        self.assertNotIn("rotation", meta)
        self.assertNotIn("plate area", meta)
        self.assertEqual(len(meta["working image sha256"]), 64)
        self.assertEqual(meta["original image sha256"], meta["working image sha256"])
        self.assertEqual(meta["optimisation"], "none")
        self.assertIn(SPOT_SHA256, meta["TLC-SpotDet"])
        self.assertIn(LINE_SHA256, meta["TLC-LineDet"])
        self.assertRegex(meta["date (UTC)"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertTrue(meta["app"].startswith("TLC RF Calculator "))
        self.assertEqual(meta["mobile phase"], "not given")
        self.assertEqual(meta["stationary phase"], "not given")
        self.assertEqual(meta["visualisation"], "not given")
        self.assertTrue(summary.startswith("TLC (solvents), Rf (UV-Vis in nm, staining) = "))
        self.assertEqual(table[0][-2:], ["x_px", "y_px"])
        self.assertEqual({row[5] for row in table[1:]}, {"100.0", "150.0", "200.0"})

    def test_estimated_reference_lines_are_recorded(self) -> None:
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        for flags, expected in (
            ((None, None), "Min (baseline) as set, Max (solvent front) as set"),
            ((False, True), "Min (baseline) as set, Max (solvent front) estimated"),
            ((True, False), "Min (baseline) estimated, Max (solvent front) as set"),
        ):
            payload = _valid_payload()
            for line, flag in zip(payload["lines"], flags, strict=True):
                if flag is not None:
                    line["estimated"] = flag
            with self.subTest(flags=flags), self.settings(MEDIA_ROOT=tmp):
                body = _post_json(self.client, "calculate_rf", payload).json()
                name = body["csv_url"].rsplit("/", 1)[1]
                with open(os.path.join(tmp, name), encoding="utf-8") as fh:
                    text = fh.read()
                self.assertIn(f"\n# reference lines: {expected}\n# optimisation: ", text)

    def test_estimated_must_be_a_boolean(self) -> None:
        for index in (0, 1):
            for bad in ("yes", 1, 0, None):
                payload = {**_valid_payload(), "render": False}
                payload["lines"][index]["estimated"] = bad
                with self.subTest(index=index, bad=bad):
                    response = _post_json(self.client, "calculate_rf", payload)
                    self.assertEqual(response.status_code, 400)
                    self.assertIn("estimated", response.json()["error"])

    def test_phases_and_visualisation_are_recorded(self) -> None:
        # Free text, cleaned like marker labels; the mobile phase and the
        # visualisation also fill the summary sentence.
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        payload = {
            **_valid_payload(),
            "mobilePhase": "  CH/EtOAc\n 4:1 ",
            "plate": {
                "stationaryPhase": "=silica gel 60 F254" + "x" * 200,
                "visualisation": "UV 254 nm",
            },
        }
        with self.settings(MEDIA_ROOT=tmp):
            body = _post_json(self.client, "calculate_rf", payload).json()
            name = body["csv_url"].rsplit("/", 1)[1]
            with open(os.path.join(tmp, name), encoding="utf-8") as fh:
                text = fh.read()
        meta, _, summary = _read_csv(text)
        self.assertEqual(meta["mobile phase"], "CH/EtOAc 4:1")
        self.assertEqual(meta["visualisation"], "UV 254 nm")
        self.assertTrue(meta["stationary phase"].startswith("=silica gel 60 F254"))
        self.assertEqual(len(meta["stationary phase"]), results.MAX_LABEL_CHARS)
        # A "#" line stays a comment; no separator is followed by a formula.
        details = "TLC (CH/EtOAc 4:1); Rf (UV 254 nm) = 0.50 (Unknown)[h1]."
        self.assertEqual(summary, details.replace(";", ","))
        self.assertEqual(body["details"], details)

    def test_optimisation_is_validated_and_recorded(self) -> None:
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        digest = "ab" * 32
        optimisation = {
            "skip": False,
            "perspective": True,
            "margin": 0.05,
            "corners": [[0, 0], [299, 0], [299, 299], [0, 299]],
            "originalSha256": digest,
            "originalName": "photo.jpg",
        }
        with self.settings(MEDIA_ROOT=tmp):
            body = _post_json(
                self.client, "calculate_rf", {**_valid_payload(), "optimisation": optimisation}
            ).json()
            name = body["csv_url"].rsplit("/", 1)[1]
            with open(os.path.join(tmp, name), encoding="utf-8") as fh:
                meta, _, _ = _read_csv(fh.read())
        self.assertEqual(meta["original image"], "photo.jpg")
        self.assertEqual(meta["original image sha256"], digest)
        self.assertNotEqual(meta["working image sha256"], digest)
        self.assertIn("perspective on, margin 0.05, corners (0.0, 0.0)", meta["optimisation"])

    def test_commas_and_formulas_in_comment_lines_are_neutralised(self) -> None:
        evil = "a, =HYPERLINK(x); +cmd"
        rows = results.build_rows(
            [(0, 0, 0.5)],
            [_marker("horizontal", 0, "SM, =EVIL()"), _marker("vertical", 0, "L")],
            SIZE,
        )
        text = results.csv_text(
            rows, [("mobile phase", evil), ("original image", evil)], mobile_phase=evil
        )
        comments = [line for line in text.splitlines() if line.startswith("#")]
        self.assertEqual(len(comments), 4)  # measurement, two metadata, summary
        for line in comments:
            for cell in re.split(r"[,;]", line)[1:]:
                self.assertTrue(cell[:1] in " '", (line, cell))
        self.assertIn("a, '=HYPERLINK(x), '+cmd", text)
        self.assertIn("SM, '=EVIL()", comments[-1])

    def test_the_file_holds_no_semicolon(self) -> None:
        # Spreadsheets that split at semicolons then keep every line in column A.
        rows = results.build_rows(
            [(0, 0, 0.5)],
            [_marker("horizontal", 0, "SM; crude"), _marker("vertical", 0, "A;B")],
            SIZE,
        )
        text = results.csv_text(rows, [("visualisation", "UV 254 nm; KMnO4")], "a;b", "UV; CAM")
        self.assertNotIn(";", text)
        _, table, _ = _read_csv(text)
        self.assertEqual(table[1][:4], ["1", "A,B", "SM, crude", "0.50"])

    def test_evil_values_reach_the_served_csv_safely(self) -> None:
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        payload = {
            **_valid_payload(),
            "mobilePhase": "a, =HYPERLINK(x)",
            "optimisation": {"originalName": "p,=cmd.jpg"},
        }
        with self.settings(MEDIA_ROOT=tmp):
            body = _post_json(self.client, "calculate_rf", payload).json()
            name = body["csv_url"].rsplit("/", 1)[1]
            with open(os.path.join(tmp, name), encoding="utf-8") as fh:
                text = fh.read()
        for line in text.splitlines():
            if line.startswith("#"):
                self.assertNotRegex(line, r"[,;]\s*[=+\-@]", line)
        self.assertIn("# original image: p, '=cmd.jpg", text)

    def test_spot_marker_settings_are_recorded_in_the_csv(self) -> None:
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)

        def metadata(markers: dict[str, Any] | None) -> str:
            payload = {**_valid_payload(), **({"markers": markers} if markers else {})}
            body = _post_json(self.client, "calculate_rf", payload).json()
            name = body["csv_url"].rsplit("/", 1)[1]
            with open(os.path.join(tmp, name), encoding="utf-8") as fh:
                return next(ln for ln in fh.read().splitlines() if "spot markers" in ln)

        with self.settings(MEDIA_ROOT=tmp):
            self.assertIn(
                "circles on, dots on, numbers on, radius auto", metadata(None)
            )  # missing: on
            self.assertIn(
                "circles on, dots off, numbers on, radius 12 px",
                metadata({"radius": 12, "dots": False}),
            )

    def test_extras_with_render_false_are_accepted(self) -> None:
        payload = {
            **_valid_payload(),
            "render": False,
            "optimisation": {"skip": True, "perspective": False, "margin": 0.05},
            "plate": {"mobilePhase": "x", "stationaryPhase": "y", "visualisation": "z"},
            "markers": {"radius": 12, "circles": True, "dots": False, "numbers": False},
        }
        response = _post_json(self.client, "calculate_rf", payload)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Rf (z)", response.json()["details"])

    def test_malformed_extras_are_rejected(self) -> None:
        bad: tuple[dict[str, Any], ...] = (
            {"optimisation": "yes"},
            {"optimisation": {"margin": 0.5}},
            {"optimisation": {"corners": [[0, 0]]}},
            {"optimisation": {"originalSha256": "zz"}},
            {"optimisation": {"skip": "no"}},
            {"plate": []},
            {"plate": {"mobilePhase": 3}},
            {"markers": {"radius": -1}},
            {"markers": {"radius": 0}},
            {"markers": {"radius": "big"}},
            {"markers": {"circles": "yes"}},
            {"markers": {"dots": "yes"}},
            {"markers": {"dots": None}},
            {"markers": []},
        )
        for extra in bad:
            response = _post_json(self.client, "calculate_rf", {**_valid_payload(), **extra})
            self.assertEqual(response.status_code, 400, extra)


class EnvHelperTests(SimpleTestCase):
    def test_env_bool(self) -> None:
        with mock.patch.dict(os.environ, {"TLC_X": "yes"}):
            self.assertTrue(env_bool("TLC_X"))
        with mock.patch.dict(os.environ, {"TLC_X": "0"}):
            self.assertFalse(env_bool("TLC_X"))
        self.assertTrue(env_bool("TLC_MISSING", True))

    def test_env_int(self) -> None:
        with mock.patch.dict(os.environ, {"TLC_N": "42"}):
            self.assertEqual(env_int("TLC_N", 1), 42)
        with mock.patch.dict(os.environ, {"TLC_N": "nope"}):
            self.assertEqual(env_int("TLC_N", 7), 7)
        self.assertEqual(env_int("TLC_MISSING", 5), 5)

    def test_env_list(self) -> None:
        with mock.patch.dict(os.environ, {"TLC_L": "a, b ,,c"}):
            self.assertEqual(env_list("TLC_L"), ["a", "b", "c"])
        self.assertEqual(env_list("TLC_MISSING"), [])

    def test_csrf_origins_from_hosts(self) -> None:
        # Real hosts -> https origins; local/wildcard hosts dropped.
        self.assertEqual(
            csrf_origins_from_hosts(["tlc.example.org", "localhost", "127.0.0.1", "*.foo"]),
            ["https://tlc.example.org"],
        )
        self.assertEqual(csrf_origins_from_hosts(["localhost", "127.0.0.1"]), [])

    def test_host_of(self) -> None:
        self.assertEqual(host_of("https://eln.example.org/api/v1"), "eln.example.org")
        self.assertIsNone(host_of(""))


class SettingsDerivationTests(SimpleTestCase):
    """A single ELN_ORIGIN drives both the CSP connect-src and the SSRF allowlist."""

    def test_eln_origin_populates_csp_and_allowlist(self) -> None:
        import subprocess
        import sys

        code = (
            "import django; django.setup(); from django.conf import settings; "
            "print('HOSTS', settings.ELN_ALLOWED_HOSTS); "
            "print('CSP', 'https://eln.example.org' in settings.CONTENT_SECURITY_POLICY); "
            "print('CSRF', settings.CSRF_TRUSTED_ORIGINS)"
        )
        env = {
            **os.environ,
            "DJANGO_SETTINGS_MODULE": "config.settings",
            "DEBUG": "False",
            "SECRET_KEY": "x" * 50,
            "ELN_ORIGIN": "https://eln.example.org",
            "ALLOWED_HOSTS": "tlc.example.org",
        }
        out = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, env=env, check=True
        ).stdout
        self.assertIn("HOSTS ['eln.example.org']", out)  # allowlist derived from ELN_ORIGIN
        self.assertIn("CSP True", out)  # connect-src includes the ELN origin
        self.assertIn("CSRF ['https://tlc.example.org']", out)  # derived from ALLOWED_HOSTS


class HealthzRedirectTests(SimpleTestCase):
    @override_settings(SECURE_SSL_REDIRECT=True)
    def test_health_check_answers_over_plain_http(self) -> None:
        """Probes use plain HTTP; everything else still goes to HTTPS."""
        self.assertEqual(self.client.get("/healthz").status_code, 200)
        self.assertEqual(self.client.get("/").status_code, 301)


class SpotThresholdTests(SimpleTestCase):
    def test_setting_states_the_cutoff_built_into_the_model(self) -> None:
        """spot_best.onnx returns no scores below 0.25, so a lower setting
        would claim a sensitivity it does not have."""
        self.assertEqual(settings.SPOT_CONF_DEFAULT, 0.25)


class SecretKeyTests(SimpleTestCase):
    """SECRET_KEY is optional while nothing signs data with it."""

    @staticmethod
    def _settings(extra_env: dict[str, str]) -> str:
        import subprocess
        import sys

        code = (
            "import django; django.setup(); from django.conf import settings; "
            "print(len(settings.SECRET_KEY), settings.SECRET_KEY_IS_RANDOM)"
        )
        env = {k: v for k, v in os.environ.items() if k != "SECRET_KEY"}
        env.update({"DJANGO_SETTINGS_MODULE": "config.settings", "DEBUG": "False"}, **extra_env)
        return subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, env=env, check=True
        ).stdout

    def test_production_starts_without_a_key(self) -> None:
        self.assertEqual(self._settings({}).split(), ["50", "True"])

    def test_a_set_key_is_used(self) -> None:
        self.assertEqual(self._settings({"SECRET_KEY": "k" * 60}).split(), ["60", "False"])

    def test_signing_apps_or_middleware_are_recognised(self) -> None:
        from config.env import signs_data

        self.assertFalse(signs_data(settings.INSTALLED_APPS, settings.MIDDLEWARE))
        self.assertTrue(signs_data(["django.contrib.sessions"], []))
        self.assertTrue(signs_data([], ["django.contrib.messages.middleware.MessageMiddleware"]))


class TextScaleTests(SimpleTestCase):
    """Annotation text-size multiplier: parsing/clamping and its effect."""

    def test_parse_text_scale_clamps_and_defaults(self) -> None:
        self.assertEqual(_parse_text_scale(None), 1.0)  # missing -> 100%
        self.assertEqual(_parse_text_scale("not a number"), 1.0)  # malformed -> 100%
        self.assertEqual(_parse_text_scale(2.5), 2.5)  # in range, passes through
        self.assertEqual(_parse_text_scale(100), 5.0)  # above cap -> clamped to 500%
        self.assertEqual(_parse_text_scale(-3), 0.1)  # below floor -> clamped to 10%

    def test_larger_text_scale_draws_more_label_pixels(self) -> None:
        row = {"n": 1, "x": 200, "y": 200, "rf": 0.5, "compound": "Aspirin", "lane": "EtOAc"}

        def ink(scale: float) -> int:
            img = np.full((400, 400, 3), 128, dtype=np.uint8)
            results.draw_annotations(
                img, [row], min_y=390, max_y=10, markers=[], text_scale=scale, full_labels=True
            )
            return int(np.any(img != 128, axis=2).sum())

        self.assertGreater(ink(3.0), ink(1.0))


def _marker(kind_: str, pos: float, label: str = "") -> dict[str, Any]:
    axis = "y" if kind_ == "horizontal" else "x"
    return {"type": kind_, axis: pos, "label": label}


SIZE = (1000, 1000)  # without boxes a line reaches 40 px (4 %)


def _lanes_of(rows: list[dict[str, Any]]) -> dict[float, str]:
    return {r["x"]: r["lane"] for r in rows}


class ResultRowsTests(SimpleTestCase):
    """Ordering, numbering and labelling of result rows (tlc.results)."""

    def test_lanes_are_numbered_left_to_right_whatever_their_labels(self) -> None:
        lanes = [
            _marker("vertical", 100, "Lane 10"),
            _marker("vertical", 200, "Lane 2"),
            _marker("vertical", 300, "lane 1"),
        ]
        spots: list[tuple[float, float, float]] = [
            (100, 0, 0.3),
            (200, 0, 0.7),
            (200, 0, 0.2),
            (300, 0, 0.5),
            (300, 0, 0.9),
            (999, 0, 0.8),  # far from every lane
        ]
        rows = results.build_rows(spots, lanes, SIZE)
        self.assertEqual(
            [(r["n"], r["lane"], r["rf"]) for r in rows],
            [
                (1, "Lane 10", 0.3),
                (2, "Lane 2", 0.7),
                (3, "Lane 2", 0.2),
                (4, "lane 1", 0.9),
                (5, "lane 1", 0.5),
                (6, "", 0.8),  # no lane: blank, in its place
            ],
        )

    # A plate of three lanes with three spots each, a few pixels out of line.
    PLATE = (
        (203, 300, 0.80), (198, 502, 0.50), (200, 701, 0.20),
        (400, 297, 0.805), (406, 498, 0.507), (399, 704, 0.194),
        (597, 303, 0.795), (600, 500, 0.503), (604, 699, 0.203),
    )  # fmt: skip

    def test_numbers_follow_the_plate_with_and_without_v_lines(self) -> None:
        cases: dict[str, list[dict[str, Any]]] = {
            "no V-lines": [],
            "one V-line": [_marker("vertical", 400, "co")],
            "unlabelled": [_marker("vertical", x) for x in (200, 400, 600)],
            "labelled": [
                _marker("vertical", x, label) for x, label in ((200, "SM"), (400, "co"), (600, "P"))
            ],
        }
        for name, lines in cases.items():
            for spots in (self.PLATE, self.PLATE[::-1]):
                with self.subTest(case=name, first=spots[0]):
                    rows = results.build_rows(list(spots), lines, SIZE)
                    self.assertEqual([(r["x"], r["y"], r["rf"]) for r in rows], list(self.PLATE))
                    self.assertEqual([r["n"] for r in rows], list(range(1, 10)))

    def test_a_lane_that_drifts_sideways_stays_one_group(self) -> None:
        # Box width 40: neighbours up to 24 px apart in x belong together.
        lane = [(100 + 20 * i, 100 + 100 * i, 0.9 - 0.2 * i) for i in range(4)]
        spots = [(x, y, rf, "detected", (40, 40)) for x, y, rf in [*lane, (184, 100, 0.95)]]
        self.assertEqual([r["x"] for r in results.build_rows(spots, [], SIZE)][:2], [184, 100])
        spots[-1] = (185, 100, 0.95, "detected", (40, 40))
        rows = results.build_rows(spots, [], SIZE)
        self.assertEqual([r["x"] for r in rows], [100, 120, 140, 160, 185])

    def test_without_boxes_the_lane_gap_is_3_percent_of_the_width(self) -> None:
        for x, first in ((130, 0.9), (131, 0.5)):  # image width 1000
            rows = results.build_rows([(100, 500, 0.5), (x, 100, 0.9)], [], (1000, 1000))
            self.assertEqual(rows[0]["rf"], first)

    def test_close_v_lines_keep_their_spots_apart(self) -> None:
        spots = [(x, y, rf, "detected", (40, 40)) for x, y, rf in (
            (100, 100, 0.8), (100, 300, 0.4), (120, 90, 0.9), (120, 310, 0.3))]  # fmt: skip
        lines = [_marker("vertical", 100, "A"), _marker("vertical", 120, "B")]
        rows = results.build_rows(spots, lines, SIZE)
        self.assertEqual([(r["lane"], r["rf"]) for r in rows],
                         [("A", 0.8), ("A", 0.4), ("B", 0.9), ("B", 0.3)])  # fmt: skip

    def test_a_spot_beyond_the_reach_of_its_v_line_stays_with_the_group(self) -> None:
        spots = [(x, y, rf, "detected", (40, 40)) for x, y, rf in (
            (130, 100, 0.8), (145, 300, 0.4), (300, 90, 0.9))]  # fmt: skip
        rows = results.build_rows(spots, [_marker("vertical", 100, "A")], SIZE)
        self.assertEqual([(r["lane"], r["rf"]) for r in rows], [("A", 0.8), ("", 0.4), ("", 0.9)])

    def test_unlabelled_lanes_keep_their_place(self) -> None:
        rows = results.build_rows(
            [(10, 0, 0.1), (500, 0, 0.2)],
            [_marker("vertical", 10, ""), _marker("vertical", 500, "B")],
            SIZE,
        )
        self.assertEqual([r["lane"] for r in rows], ["", "B"])

    def test_one_v_line_labels_only_spots_next_to_it(self) -> None:
        spots = [(x, 100 + x % 7, 0.5) for x in (100, 104, 300, 500, 700, 900)]
        lane = [_marker("vertical", 100, "co-spotting")]
        rows = results.build_rows(spots, lane, SIZE)
        self.assertEqual({r["x"] for r in rows if r["lane"]}, {100, 104})
        # With boxes, the reach is the median box width (here 200 px), not the height.
        boxed = [(x, y, rf, "detected", (200, 30)) for x, y, rf in spots]
        rows = results.build_rows(boxed, lane, SIZE)
        self.assertEqual({r["x"] for r in rows if r["lane"]}, {100, 104, 300})

    def test_one_h_line_at_a_high_spot_does_not_label_a_low_spot(self) -> None:
        rows = results.build_rows(
            [(5, 100, 0.9), (5, 800, 0.1)], [_marker("horizontal", 110, "SM")], SIZE
        )
        self.assertEqual({r["y"]: r["compound"] for r in rows}, {100: "SM", 800: "Unknown"})

    def test_v_lines_on_the_outer_lanes_leave_the_inner_ones_blank(self) -> None:
        spots = [(x, 0, 0.5, "detected", (40, 40)) for x in (100, 200, 300, 400, 500)]
        rows = results.build_rows(
            spots, [_marker("vertical", 100, "A"), _marker("vertical", 500, "E")], SIZE
        )
        self.assertEqual(_lanes_of(rows), {100: "A", 200: "", 300: "", 400: "", 500: "E"})

    def test_close_lines_split_at_half_the_gap(self) -> None:
        # Spot size 40, gap 60: less than two spot sizes, so the split is at 30.
        for kind, axis in (("vertical", "x"), ("horizontal", "y")):
            with self.subTest(kind=kind):
                lines = [_marker(kind, 100, "A"), _marker(kind, 160, "B"), _marker(kind, 160)]
                lines.append(_marker(kind, 100, "A"))  # same position: one line
                positions = (71, 129, 130, 131, 189, 190)
                spots = [
                    ((p, 0) if axis == "x" else (0, p)) + (0.5, "detected", (40, 40))
                    for p in positions
                ]
                rows = results.build_rows(spots, lines, SIZE)
                key = "lane" if axis == "x" else "compound"
                blank = "" if axis == "x" else "Unknown"
                got = {r[axis]: r[key] for r in rows}
                self.assertEqual(
                    got, {71: "A", 129: "A", 130: blank, 131: "B", 189: "B", 190: blank}
                )

    def test_a_distance_of_exactly_the_spot_size_labels(self) -> None:
        lines = [_marker("vertical", 100, "A"), _marker("horizontal", 100, "SM")]
        at, past = (
            results.build_rows([(x, y, 0.5, "detected", (30, 20))], lines, SIZE)[0]
            for x, y in ((130, 120), (131, 121))
        )
        self.assertEqual((at["lane"], at["compound"]), ("A", "SM"))
        self.assertEqual((past["lane"], past["compound"]), ("", "Unknown"))

    def test_without_boxes_the_reach_is_4_percent_of_width_or_height(self) -> None:
        lines = [_marker("vertical", 100, "A"), _marker("horizontal", 100, "SM")]
        size = (500, 2000)  # reach 20 px across, 80 px down
        at, past = (
            results.build_rows([(x, y, 0.5)], lines, size)[0] for x, y in ((120, 180), (121, 181))
        )
        self.assertEqual((at["lane"], at["compound"]), ("A", "SM"))
        self.assertEqual((past["lane"], past["compound"]), ("", "Unknown"))

    def test_one_label_per_line_and_unknown_compound(self) -> None:
        markers = [
            _marker("vertical", 0, "R1"),
            _marker("horizontal", 100, "starting material"),
            _marker("horizontal", 500, ""),
        ]
        rows = results.build_rows([(0, 110, 0.4), (0, 490, 0.1)], markers, SIZE)
        named, bare = sorted(rows, key=lambda r: -r["rf"])
        self.assertEqual((named["lane"], named["compound"]), ("R1", "starting material"))
        # A marker with an empty label is as good as none.
        self.assertEqual(bare["compound"], "Unknown")
        self.assertFalse({"solvent", "solvent_type", "lane_type", "compound_type"} & set(named))

    def test_a_hidden_or_moved_label_still_names_its_rows(self) -> None:
        marker = {**_marker("vertical", 0, "R1"), "label_hidden": True, "label_offset": (5, -5)}
        (row,) = results.build_rows([(0, 0, 0.5)], [marker], SIZE)
        self.assertEqual(row["lane"], "R1")

    def test_no_markers(self) -> None:
        (row,) = results.build_rows([(5, 5, 0.5)], [], SIZE)
        self.assertEqual((row["n"], row["lane"], row["compound"]), (1, "", "Unknown"))

    def test_labels_are_cleaned(self) -> None:
        self.assertEqual(results.clean_label("  a \n b  "), "a b")
        self.assertEqual(results.clean_label(42), "")
        self.assertEqual(len(results.clean_label("x" * 500)), results.MAX_LABEL_CHARS)


class ResultCsvTests(SimpleTestCase):
    def _rows(self) -> list[dict[str, Any]]:
        return results.build_rows(
            [(0, 0, 0.5), (300, 0, 0.25)],
            [
                _marker("vertical", 0, "A, crude"),
                _marker("vertical", 300, '=HYPERLINK("x")'),
                _marker("horizontal", 0, "SM"),
            ],
            SIZE,
        )

    def test_layout_is_metadata_header_rows_then_summary(self) -> None:
        text = results.csv_text(self._rows(), [("app", "x")])
        lines = text.split("\n")
        self.assertEqual(lines[0], "# measurement: thin layer chromatography (TLC), CHMO:0001007")
        self.assertEqual(lines[1], "# app: x")
        self.assertEqual(lines[2], "spot,lane,compound,Rf,source,x_px,y_px")
        self.assertTrue(lines[-2].startswith("# Rf summary: TLC (solvents), Rf (UV-Vis in nm"))
        self.assertEqual(lines[-1], "")

    def test_cells_are_quoted_and_formula_safe(self) -> None:
        _, table, _ = _read_csv(results.csv_text(self._rows()))
        header, *body = table
        self.assertEqual(len(header), 7)
        self.assertTrue(all(len(row) == 7 for row in body), body)
        by_lane = {row[1]: row for row in body}
        self.assertEqual(
            by_lane["A, crude"],
            [
                "1",
                "A, crude",
                "SM",
                "0.50",
                "manual",
                "0.0",
                "0.0",
            ],
        )
        self.assertIn("'=HYPERLINK", next(k for k in by_lane if "HYPERLINK" in k))

    def test_rf_is_written_with_two_decimals_as_in_the_table(self) -> None:
        rows = results.build_rows([(0, 0, 0.5), (100, 0, 1.0), (200, 0, 0.0)], [], SIZE)
        _, table, summary = _read_csv(results.csv_text(rows))
        self.assertEqual(sorted(row[3] for row in table[1:]), ["0.00", "0.50", "1.00"])
        self.assertIn("0.50 (Unknown)[h", summary)
        self.assertNotIn("0.5 (", summary)

    def test_served_csv_matches_the_response(self) -> None:
        payload = _valid_payload()
        response = Client().post(
            reverse("calculate_rf"), data=payload, content_type="application/json"
        )
        body = response.json()
        name = body["csv_url"].split("/")[-1]
        with open(os.path.join(settings.MEDIA_ROOT, name), encoding="utf-8") as fh:
            served = fh.read()
        os.remove(os.path.join(settings.MEDIA_ROOT, name))
        os.remove(os.path.join(settings.MEDIA_ROOT, body["annotated_image_url"].split("/")[-1]))
        meta, table, summary = _read_csv(served)
        self.assertEqual(len(table) - 1, len(body["rf_values"]))
        self.assertEqual(summary, body["details"].replace(";", ","))
        self.assertNotIn(";", served)
        self.assertTrue(meta["app"].startswith("TLC RF Calculator"))
        self.assertEqual(body["rf_values"][0]["n"], 1)


class RenderFalseTests(SimpleTestCase):
    """``render: false`` answers rows and the summary without drawing."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)

    def test_returns_rows_and_details_and_writes_nothing(self) -> None:
        payload = {**_valid_payload(), "render": False, "mobilePhase": "EtOAc"}
        with (
            self.settings(MEDIA_ROOT=self.tmp),
            mock.patch("tlc.views._decode_image_bytes") as decode,
        ):
            response = _post_json(Client(), "calculate_rf", payload)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(sorted(body), ["details", "rf_values"])
        self.assertEqual(body["rf_values"][0]["rf"], 0.5)
        self.assertNotIn("box", body["rf_values"][0])
        self.assertEqual(
            body["details"], "TLC (EtOAc); Rf (UV-Vis in nm, staining) = 0.50 (Unknown)[h1]."
        )
        self.assertEqual(os.listdir(self.tmp), [])
        decode.assert_not_called()  # the pixels are never decoded

    def test_rows_match_the_rendered_result(self) -> None:
        payload = {**_valid_payload(), "spots": [{"x": 10, "y": 100}, {"x": 20, "y": 50}]}
        with self.settings(MEDIA_ROOT=self.tmp):
            fast = _post_json(Client(), "calculate_rf", {**payload, "render": False}).json()
            full = _post_json(Client(), "calculate_rf", payload).json()
        self.assertEqual(fast["rf_values"], full["rf_values"])
        self.assertEqual(fast["details"], full["details"])
        self.assertIn("annotated_image_url", full)

    def test_rows_without_render_label_like_the_rendered_ones(self) -> None:
        payload = {
            **_valid_payload(),
            "lines": [
                {"type": "min", "y": 200},
                {"type": "max", "y": 0},
                {"type": "vertical", "x": 20, "text": "L"},
            ],
            "spots": [{"x": 25, "y": 100}, {"x": 200, "y": 100}],
        }
        with self.settings(MEDIA_ROOT=self.tmp):
            fast = _post_json(Client(), "calculate_rf", {**payload, "render": False}).json()
            full = _post_json(Client(), "calculate_rf", payload).json()
        self.assertEqual(fast["rf_values"], full["rf_values"])
        self.assertEqual({r["x"]: r["lane"] for r in fast["rf_values"]}, {25: "L", 200: ""})

    def test_a_missing_image_is_still_refused(self) -> None:
        payload = {**_valid_payload(), "render": False}
        del payload["isLocalImage"], payload["imageData"]
        payload["imageSrc"] = "gone.png"
        with self.settings(MEDIA_ROOT=self.tmp):
            response = _post_json(Client(), "calculate_rf", payload)
        self.assertEqual(response.status_code, 400)

    def test_both_render_modes_label_a_turned_photo_alike(self) -> None:
        # Stored 100 x 400 with EXIF orientation 6, so upright it is 400 x 100:
        # the reach is 16 px across and 4 px down.
        exif = Image.Exif()
        exif[ExifTags.Base.Orientation] = 6
        for image_format in ("JPEG", "PNG"):
            buffer = io.BytesIO()
            Image.new("RGB", (100, 400), "white").save(buffer, image_format, exif=exif)
            data = base64.b64encode(buffer.getvalue()).decode("ascii")
            payload = {
                **_valid_payload(),
                "imageData": f"data:image/{image_format.lower()};base64,{data}",
                "lines": [
                    {"type": "min", "y": 90},
                    {"type": "max", "y": 0},
                    {"type": "vertical", "x": 50, "label": "L"},
                    {"type": "horizontal", "y": 50, "label": "SM"},
                ],
                "spots": [{"x": 66, "y": 54}, {"x": 67, "y": 55}],
            }
            with self.subTest(image_format), self.settings(MEDIA_ROOT=self.tmp):
                fast = _post_json(Client(), "calculate_rf", {**payload, "render": False}).json()
                full = _post_json(Client(), "calculate_rf", payload).json()
                self.assertEqual(fast["rf_values"], full["rf_values"])
                self.assertEqual(
                    {r["x"]: (r["lane"], r["compound"]) for r in fast["rf_values"]},
                    {66: ("L", "SM"), 67: ("", "Unknown")},
                )

    def test_a_lone_v_line_reach_uses_the_working_image_width(self) -> None:
        # 400 px wide: the reach (4 % of the width) is 16 px.
        payload = {
            **_valid_payload(),
            "imageData": _png_data_url(400, 100),
            "render": False,
            "lines": [
                {"type": "min", "y": 90},
                {"type": "max", "y": 0},
                {"type": "vertical", "x": 50, "text": "L"},
            ],
            "spots": [{"x": 60, "y": 50}, {"x": 200, "y": 50}],
        }
        with self.settings(MEDIA_ROOT=self.tmp):
            rows = _post_json(Client(), "calculate_rf", payload).json()["rf_values"]
        self.assertEqual({r["x"]: r["lane"] for r in rows}, {60: "L", 200: ""})


class SpotMarkTests(SimpleTestCase):
    """Rings, dots and numbers, and when a ring collapses to its dot."""

    def _draw(self, rows: list[dict[str, Any]], **marks: Any) -> np.ndarray:
        img = np.full((1000, 1000, 3), 128, dtype=np.uint8)
        results.draw_annotations(img, rows, min_y=990, max_y=10, markers=[], spot_marks=marks)
        return img

    @staticmethod
    def _row(n: int, x: float, y: float, box: float | None = None) -> dict[str, Any]:
        return {"n": n, "x": x, "y": y, "rf": 0.5, "compound": "", "lane": "", "box": box}

    def test_ring_is_drawn_at_the_box_radius_with_a_centre_dot(self) -> None:
        img = self._draw([self._row(1, 500, 500, box=100)], numbers=False)
        orange = np.array(results._ORANGE)
        self.assertTrue(np.all(img[500, 450] == orange), img[500, 450])  # ring at r = 50
        self.assertTrue(np.all(img[500, 500] == orange))  # the dot
        self.assertTrue(np.all(img[500, 470] == 128))  # nothing between

    def test_default_radius_is_a_fraction_of_the_shorter_side(self) -> None:
        img = self._draw([self._row(1, 500, 500)], numbers=False)
        self.assertTrue(np.all(img[500, 485] == np.array(results._ORANGE)))  # 1.5 % of 1000

    def test_radius_setting_wins_over_the_box(self) -> None:
        img = self._draw([self._row(1, 500, 500, box=100)], radius=80, numbers=False)
        self.assertTrue(np.all(img[500, 420] == np.array(results._ORANGE)))

    def test_small_ring_collapses_to_the_dot(self) -> None:
        img = self._draw([self._row(1, 500, 500, box=10)], numbers=False)  # r 5 < 3 x dot
        self.assertTrue(np.all(img[500, 500] == np.array(results._ORANGE)))
        self.assertTrue(np.all(img[500, 495] == 128))

    def test_ring_reaching_another_spot_collapses(self) -> None:
        near = [self._row(1, 500, 500, box=100), self._row(2, 530, 500, box=100)]
        alone = [self._row(1, 500, 500, box=100), self._row(2, 800, 500, box=100)]
        self.assertTrue(np.all(self._draw(near, numbers=False)[500, 450] == 128))
        self.assertTrue(
            np.all(self._draw(alone, numbers=False)[500, 450] == np.array(results._ORANGE))
        )

    def test_circles_and_numbers_switch_independently(self) -> None:
        row = [self._row(1, 500, 500, box=100)]
        base = np.full((1000, 1000, 3), 128, dtype=np.uint8)

        def ink(img: np.ndarray) -> int:
            return int(np.any(img != base, axis=2).sum())

        both, circles, numbers, neither = (
            ink(self._draw(row, circles=c, numbers=n))
            for c, n in ((True, True), (True, False), (False, True), (False, False))
        )
        self.assertGreater(circles, neither)
        self.assertGreater(numbers, neither)
        self.assertGreater(both, max(circles, numbers))

    def test_the_centre_dot_stays_when_circles_are_off(self) -> None:
        row = [self._row(1, 500, 500, box=100)]
        orange = np.array(results._ORANGE)
        for numbers in (True, False):
            img = self._draw(row, circles=False, numbers=numbers)
            self.assertTrue(np.all(img[500, 500] == orange), numbers)  # dot
            self.assertTrue(np.all(img[500, 450] == 128), numbers)  # no ring

    def test_centre_dot_switch(self) -> None:
        orange = np.array(results._ORANGE)
        row = [self._row(1, 500, 500, box=100)]
        off = self._draw(row, dots=False, numbers=False)
        self.assertTrue(np.all(off[500, 500] == 128))  # no dot
        self.assertTrue(np.all(off[500, 450] == orange))  # the ring stays
        on = self._draw(row, dots=True, numbers=False)
        self.assertTrue(np.all(on[500, 500] == orange))
        self.assertTrue(np.all(self._draw(row, numbers=False)[500, 500] == orange))  # default
        # Neither ring nor dot: nothing but the number.
        bare = self._draw(row, circles=False, dots=False, numbers=False)
        self.assertTrue(np.all(bare[400:600, 400:600] == 128))

    def test_a_collapsed_ring_keeps_its_dot_when_dots_are_off(self) -> None:
        orange = np.array(results._ORANGE)
        small = self._draw([self._row(1, 500, 500, box=10)], dots=False, numbers=False)
        self.assertTrue(np.all(small[500, 500] == orange))
        near = [self._row(1, 500, 500, box=100), self._row(2, 530, 500, box=100)]
        img = self._draw(near, dots=False, numbers=False)
        self.assertTrue(np.all(img[500, 500] == orange))
        self.assertTrue(np.all(img[500, 530] == orange))

    def test_lines_are_one_pixel_per_thousand(self) -> None:
        img = np.full((2000, 3000, 3), 128, dtype=np.uint8)  # shorter side 2000: 2 px
        results.draw_annotations(img, [], min_y=1900, max_y=100, markers=[])
        thick = int(np.all(img[:, 1500] == np.array(results._YELLOW), axis=1).sum())
        small = np.full((500, 700, 3), 128, dtype=np.uint8)
        results.draw_annotations(small, [], min_y=450, max_y=50, markers=[])
        thin = int(np.all(small[:, 350] == np.array(results._YELLOW), axis=1).sum())
        self.assertEqual(thin, 1)
        self.assertGreater(thick, thin)

    def test_markers_reach_the_renderer_from_the_request(self) -> None:
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        payload = {**_valid_payload(), "markers": {"radius": 40, "circles": False}}
        with (
            self.settings(MEDIA_ROOT=tmp),
            mock.patch("tlc.views.results.draw_annotations") as draw,
        ):
            _post_json(Client(), "calculate_rf", payload)
        self.assertEqual(
            draw.call_args.kwargs["spot_marks"],
            {"radius": 40.0, "circles": False, "dots": True, "numbers": True},
        )


class ResultImageLabelTests(SimpleTestCase):
    def test_min_and_max_have_a_dark_outline(self) -> None:
        # Yellow and magenta on a dark outline show on white, dark and green
        # fluorescent plates alike; a white halo hid the yellow on white.
        img = np.full((400, 400, 3), 255, dtype=np.uint8)
        results.draw_annotations(img, [], min_y=300, max_y=100, markers=[])
        for y, color in ((300, results._YELLOW), (100, results._MAGENTA)):
            column = [tuple(int(v) for v in img[row, 300]) for row in range(y - 4, y + 5)]
            self.assertIn(color, column, y)
            self.assertIn(results._DARK, column, y)

    def test_full_labels_add_text_beyond_the_number(self) -> None:
        row = {"n": 7, "x": 100, "y": 200, "rf": 0.5, "compound": "SM", "lane": "A"}

        def ink(full: bool) -> int:
            img = np.full((400, 400, 3), 128, dtype=np.uint8)
            results.draw_annotations(img, [row], min_y=390, max_y=10, markers=[], full_labels=full)
            return int(np.any(img != 128, axis=2).sum())

        self.assertGreater(ink(True), ink(False))

    def test_text_has_a_white_halo(self) -> None:
        # On a green plate black text alone is hard to read. OpenCV 5 ignores
        # putText thickness, which once hid the halo entirely.
        img = np.full((60, 120, 3), (0, 200, 0), dtype=np.uint8)
        results._text(img, "10", (10, 45), 1.2, 3)
        self.assertGreater(int(np.all(img == 255, axis=2).sum()), 100, "no halo")
        self.assertGreater(int(np.all(img < 30, axis=2).sum()), 100, "no text")

    def test_text_at_the_image_edge_is_clipped_not_an_error(self) -> None:
        img = np.full((40, 40, 3), 128, dtype=np.uint8)
        results._text(img, "Lane 12 (starting material)", (30, 38), 1.0, 2)
        results._text(img, "x", (-500, -500), 1.0, 2)  # wholly outside

    def test_close_lane_captions_are_staggered(self) -> None:
        img = np.full((300, 300, 3), 128, dtype=np.uint8)
        markers = [
            {"type": "vertical", "x": 100, "label": "Lane one"},
            {"type": "vertical", "x": 110, "label": "Lane two"},
        ]
        results.draw_annotations(img, [], min_y=250, max_y=20, markers=markers)
        # Two caption rows means ink in both bottom bands right of the lines.
        bottom, second = img[275:295, 115:200], img[253:273, 115:200]
        self.assertTrue(np.any(bottom != 128) and np.any(second != 128))

    def _ink(self, marker: dict[str, Any]) -> np.ndarray:
        img = np.full((300, 300, 3), 128, dtype=np.uint8)
        results.draw_annotations(img, [], min_y=250, max_y=20, markers=[marker])
        return np.any(img != 128, axis=2)

    def test_hidden_label_draws_no_text_near_its_anchor(self) -> None:
        shown = {"type": "vertical", "x": 100, "label": "Lane one"}
        near = (slice(270, 300), slice(104, 200))  # right of the line, at the bottom
        self.assertTrue(self._ink(shown)[near].any())
        hidden = {**shown, "label_hidden": True}
        self.assertFalse(self._ink(hidden)[near].any())
        # the line itself is still there
        self.assertTrue(self._ink(hidden)[:, 100].all())

    def test_label_offset_moves_the_text(self) -> None:
        base = {"type": "horizontal", "y": 100, "label": "Crude"}
        plain = self._ink(base)
        moved = self._ink({**base, "label_offset": (60, 80)})
        window = (slice(0, 300), slice(0, 300))
        self.assertTrue(plain[window].any() and moved[window].any())
        above = (slice(85, 98), slice(0, 40))  # where the default label sits
        self.assertTrue(plain[above].any())
        self.assertFalse(moved[above].any())
        below = (slice(170, 185), slice(60, 110))
        self.assertTrue(moved[below].any())
        self.assertFalse(plain[below].any())

    def test_offset_label_stays_on_the_image(self) -> None:
        marker = {"type": "horizontal", "y": 100, "label": "Crude", "label_offset": (9e5, 9e5)}
        img = np.full((300, 300, 3), 128, dtype=np.uint8)
        results.draw_annotations(img, [], min_y=250, max_y=20, markers=[marker])


class RfEquationTests(SimpleTestCase):
    """SI section 7.3: Eq. 8 and the retention rule of Eq. 9."""

    def rf(self, spot: float, baseline: float = 900, front: float = 100) -> float | None:
        return rf_from_positions(y_baseline=baseline, y_front=front, y_spot=spot)

    def test_equation_8(self) -> None:
        # d_spot / d_front = (900 - 500) / (900 - 100)
        self.assertEqual(self.rf(500), 0.5)
        self.assertEqual(self.rf(700), 0.25)
        self.assertEqual(self.rf(260), 0.8)

    def test_retention_is_inclusive_and_tested_before_rounding(self) -> None:
        self.assertEqual(self.rf(900), 0.0)
        self.assertEqual(self.rf(100), 1.0)
        self.assertEqual(self.rf(103), 1.0)  # Rf 0.99625: kept, reported as 1.0
        self.assertIsNone(self.rf(900.5))  # just below the baseline
        self.assertIsNone(self.rf(99.5))  # just above the front

    def test_matches_version_1_inside_the_open_interval(self) -> None:
        # Version 1's rule (round, then keep 0 < Rf < 1) agrees everywhere it kept a spot.
        for spot in range(105, 896, 7):
            v1 = round((900 - spot) / (900 - 100), 2)
            if 0.0 < v1 < 1.0:
                self.assertEqual(self.rf(spot), v1, spot)


class CalculateRfValidationTests(SimpleTestCase):
    """Request-validation and image-loading error branches of calculate_rf."""

    def setUp(self) -> None:
        self.client = Client()

    def tearDown(self) -> None:
        for pattern in ("annotated_*.png", "rf_values_*.csv"):
            for path in glob.glob(os.path.join(settings.MEDIA_ROOT, pattern)):
                os.remove(path)

    def _post(self, payload: dict) -> Any:
        return self.client.post(
            reverse("calculate_rf"), data=payload, content_type="application/json"
        )

    def test_get_is_rejected(self) -> None:
        self.assertEqual(self.client.get(reverse("calculate_rf")).status_code, 405)

    def test_invalid_json_is_rejected(self) -> None:
        response = self.client.post(
            reverse("calculate_rf"), data="{not json", content_type="application/json"
        )
        self.assertEqual(response.status_code, 400)

    def test_missing_lines_is_rejected(self) -> None:
        self.assertEqual(self._post({"spots": [{"x": 1, "y": 2}]}).status_code, 400)

    def test_missing_spots_is_rejected(self) -> None:
        self.assertEqual(self._post({"lines": [{"type": "min", "y": 1}]}).status_code, 400)

    def test_equal_min_max_is_rejected(self) -> None:
        payload = _valid_payload()
        payload["lines"] = [{"type": "min", "y": 100}, {"type": "max", "y": 100}]
        self.assertEqual(self._post(payload).status_code, 400)

    def test_undecodable_local_image_is_rejected(self) -> None:
        payload = _valid_payload()
        payload["imageData"] = "data:image/png;base64,@@notbase64@@"
        self.assertEqual(self._post(payload).status_code, 400)

    def test_missing_eln_image_src_is_rejected(self) -> None:
        payload = _valid_payload()
        payload["isLocalImage"] = False
        payload.pop("imageSrc")
        payload.pop("imageData")
        self.assertEqual(self._post(payload).status_code, 400)

    def test_unknown_eln_image_is_rejected(self) -> None:
        payload = _valid_payload()
        payload["isLocalImage"] = False
        payload["imageSrc"] = "does_not_exist.png"
        payload.pop("imageData")
        self.assertEqual(self._post(payload).status_code, 400)

    def test_unreadable_media_file_is_rejected(self) -> None:
        # A file that exists under MEDIA_ROOT but isn't a decodable image.
        os.makedirs(settings.MEDIA_ROOT, exist_ok=True)
        junk = os.path.join(settings.MEDIA_ROOT, "not_an_image_test.png")
        with open(junk, "wb") as fh:
            fh.write(b"this is not a PNG")
        try:
            payload = _valid_payload()
            payload["isLocalImage"] = False
            payload["imageSrc"] = "not_an_image_test.png"
            payload.pop("imageData")
            self.assertEqual(self._post(payload).status_code, 400)
        finally:
            os.remove(junk)

    def test_oversized_image_is_rejected(self) -> None:
        with mock.patch("tlc.views.MAX_IMAGE_PIXELS", 1000):  # 300x300 exceeds this
            self.assertEqual(self._post(_valid_payload()).status_code, 400)

    def test_spots_outside_the_interval_are_skipped_but_its_ends_kept(self) -> None:
        # SI Eq. 9: 0 <= Rf <= 1 is kept. On the baseline is Rf 0 (the compound
        # did not move); on the front is Rf 1. Below/above them is excluded.
        payload = _valid_payload()
        payload["lines"] = [{"type": "min", "y": 200}, {"type": "max", "y": 0}]
        payload["spots"] = [
            {"x": 10, "y": 200},  # on the baseline -> 0.0
            {"x": 20, "y": 0},  # on the front -> 1.0
            {"x": 30, "y": 201},  # below the baseline -> excluded
            {"x": 40, "y": -1},  # above the front -> excluded
        ]
        response = self._post(payload)
        self.assertEqual(response.status_code, 200)
        # Two lanes, from left to right.
        self.assertEqual([v["rf"] for v in response.json()["rf_values"]], [0.0, 1.0])

    def test_min_above_max_is_rejected(self) -> None:
        # SI Eq. 4: the baseline must be below the solvent front.
        payload = _valid_payload()
        payload["lines"] = [{"type": "min", "y": 0}, {"type": "max", "y": 200}]
        response = self._post(payload)
        self.assertEqual(response.status_code, 400)
        self.assertIn("baseline below", response.json()["error"])

    def test_non_numeric_positions_are_rejected(self) -> None:
        for lines, spots in (
            ([{"type": "min", "y": "200"}, {"type": "max", "y": 0}], [{"x": 1, "y": 100}]),
            ([{"type": "min", "y": 200}, {"type": "max", "y": 0}], [{"x": 1}]),
            ([{"type": "min", "y": 200}, {"type": "max", "y": 0}], [{"x": True, "y": 100}]),
        ):
            payload = _valid_payload()
            payload["lines"], payload["spots"] = lines, spots
            self.assertEqual(self._post(payload).status_code, 400, (lines, spots))

    def test_eln_media_image_is_loaded_and_computed(self) -> None:
        # The ELN branch: a real image already under MEDIA_ROOT is read
        # and used for the RF calculation (not just e2e-tested).
        os.makedirs(settings.MEDIA_ROOT, exist_ok=True)
        name = "eln_source_test.png"
        path = os.path.join(settings.MEDIA_ROOT, name)
        cv2.imwrite(path, np.full((300, 300, 3), 255, dtype=np.uint8))
        try:
            payload = _valid_payload()
            payload["isLocalImage"] = False
            payload["imageSrc"] = name
            payload.pop("imageData")
            response = self._post(payload)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["rf_values"][0]["rf"], 0.5)
        finally:
            os.remove(path)


class DetectSpotsErrorTests(SimpleTestCase):
    def setUp(self) -> None:
        self.client = Client()

    def test_get_is_rejected(self) -> None:
        self.assertEqual(self.client.get(reverse("detect_spots")).status_code, 405)
        self.assertEqual(self.client.get(reverse("detect_lines")).status_code, 405)

    def test_invalid_json_is_rejected(self) -> None:
        response = self.client.post(
            reverse("detect_spots"), data="nope", content_type="application/json"
        )
        self.assertEqual(response.status_code, 400)

    def test_image_load_error_is_propagated(self) -> None:
        response = self.client.post(
            reverse("detect_spots"),
            data={"isLocalImage": False},  # no imageSrc
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)


class FetchImageErrorTests(SimpleTestCase):
    """Remote-fetch failure branches (SSRF is covered separately)."""

    def setUp(self) -> None:
        self.client = Client()

    def test_network_error_returns_400(self) -> None:
        with mock.patch("tlc.views._pinned_get", side_effect=requests.RequestException("boom")):
            response = self.client.get(reverse("fetch_image"), {"url": "http://93.184.216.34/a"})
        self.assertEqual(response.status_code, 400)

    def test_oversized_remote_image_is_rejected(self) -> None:
        with (
            mock.patch("tlc.views.MAX_IMAGE_BYTES", 4),
            mock.patch("tlc.views._pinned_get") as mock_get,
        ):
            mock_get.return_value = _fake_response(200, body=b"0123456789")  # 10 > 4
            response = self.client.get(reverse("fetch_image"), {"url": "http://93.184.216.34/a"})
        self.assertEqual(response.status_code, 400)

    def test_non_image_content_is_rejected(self) -> None:
        with mock.patch("tlc.views._pinned_get") as mock_get:
            mock_get.return_value = _fake_response(200, body=b"definitely not an image")
            response = self.client.get(reverse("fetch_image"), {"url": "http://93.184.216.34/a"})
        self.assertEqual(response.status_code, 400)


class ParseRegionTests(SimpleTestCase):
    def test_non_dict_is_none(self) -> None:
        self.assertIsNone(_parse_region(None))
        self.assertIsNone(_parse_region("x"))

    def test_missing_or_bad_keys_is_none(self) -> None:
        self.assertIsNone(_parse_region({"x": 1, "y": 2}))  # no width/height
        self.assertIsNone(_parse_region({"x": "a", "y": 2, "width": 3, "height": 4}))

    def test_non_positive_size_is_none(self) -> None:
        self.assertIsNone(_parse_region({"x": 0, "y": 0, "width": 0, "height": 5}))

    def test_valid_region_is_parsed(self) -> None:
        self.assertEqual(_parse_region({"x": 1, "y": 2, "width": 3, "height": 4}), (1, 2, 3, 4))


class DecodeDataUrlBranchTests(SimpleTestCase):
    def test_valid_base64_that_is_not_an_image_returns_none(self) -> None:
        payload = base64.b64encode(b"hello, not an image").decode()
        self.assertIsNone(_decode_data_url("data:image/png;base64," + payload))

    def test_payload_over_size_cap_returns_none(self) -> None:
        payload = base64.b64encode(b"0123456789").decode()  # 10 raw bytes
        with mock.patch("tlc.views.MAX_IMAGE_BYTES", 4):
            self.assertIsNone(_decode_data_url("data:image/png;base64," + payload))


class ResolveWithinMediaTests(SimpleTestCase):
    """Path confinement helper for serve-image."""

    def test_empty_or_dot_names_are_rejected(self) -> None:
        self.assertIsNone(_resolve_within_media(""))
        self.assertIsNone(_resolve_within_media("."))
        self.assertIsNone(_resolve_within_media(".."))

    def test_traversal_is_stripped_to_basename(self) -> None:
        # basename() drops the traversal; a bare name resolves inside MEDIA_ROOT.
        resolved = _resolve_within_media("../../etc/passwd")
        assert resolved is not None
        self.assertTrue(resolved.startswith(os.path.realpath(settings.MEDIA_ROOT)))
        self.assertTrue(resolved.endswith("passwd"))


class SafeRemoteUrlTests(SimpleTestCase):
    """SSRF URL validation branches beyond the endpoint-level tests."""

    @override_settings(ELN_ALLOWED_HOSTS=["eln.example.org"])
    def test_allowlist_rejects_unlisted_host(self) -> None:
        self.assertFalse(_is_safe_remote_url("http://93.184.216.34/x.png"))

    @override_settings(ELN_ALLOWED_HOSTS=["93.184.216.34"])
    def test_allowlist_accepts_listed_host_shape(self) -> None:
        # A listed public IP passes the allowlist and public-address checks.
        self.assertTrue(_is_safe_remote_url("http://93.184.216.34/x.png"))

    def test_unresolvable_host_is_rejected(self) -> None:
        with mock.patch("tlc.views.socket.getaddrinfo", side_effect=socket.gaierror):
            self.assertFalse(_is_safe_remote_url("http://host.example/x.png"))


class FetchRedirectTests(SimpleTestCase):
    """Redirect-following helper edge branches."""

    def test_redirect_without_location_returns_none(self) -> None:
        with mock.patch("tlc.views._pinned_get") as mock_get:
            mock_get.return_value = _fake_response(302, {})  # 302 but no Location
            self.assertIsNone(_fetch_following_safe_redirects("http://93.184.216.34/a"))

    def test_too_many_redirects_returns_none(self) -> None:
        # Always redirect to a valid public target -> exceeds MAX_REDIRECTS.
        with mock.patch("tlc.views._pinned_get") as mock_get:
            mock_get.return_value = _fake_response(302, {"Location": "http://93.184.216.34/next"})
            self.assertIsNone(_fetch_following_safe_redirects("http://93.184.216.34/a"))


class ImageLimitTests(SimpleTestCase):
    """Real plate photos reach 13 MB / 50 MP; the limits must admit them, and
    the browser must enforce the same file cap as the server."""

    def test_defaults_admit_a_50_megapixel_13_megabyte_photo(self) -> None:
        from tlc import views

        self.assertGreaterEqual(views.MAX_IMAGE_PIXELS, 6120 * 8160)
        self.assertGreaterEqual(views.MAX_IMAGE_BYTES, 13 * 1024 * 1024)

    def test_request_body_cap_fits_a_base64_encoded_maximum_image(self) -> None:
        encoded = -(-settings.MAX_IMAGE_MB * 1024 * 1024 // 3) * 4
        self.assertGreater(settings.DATA_UPLOAD_MAX_MEMORY_SIZE, encoded)

    def test_page_passes_the_file_cap_to_the_browser(self) -> None:
        html = Client().get(reverse("upload_image")).content.decode()
        self.assertIn(f'data-max-image-mb="{settings.MAX_IMAGE_MB}"', html)


class UploadImageTests(SimpleTestCase):
    """POST /upload-image/: a local image is stored once and used by name."""

    def setUp(self) -> None:
        self.client = Client()
        self.stored: list[str] = []

    def tearDown(self) -> None:
        for pattern in [*self.stored, "annotated_*.png", "rf_values_*.csv"]:
            for path in glob.glob(os.path.join(settings.MEDIA_ROOT, pattern)):
                os.remove(path)

    def _upload(self, raw: bytes, name: str = "plate.jpg") -> Any:
        response = self.client.post(
            reverse("upload_image_file"), {"image": SimpleUploadedFile(name, raw)}
        )
        if response.status_code == 200:
            self.stored.append(response.json()["imagePath"])
        return response

    @staticmethod
    def _jpeg(size: tuple[int, int] = (300, 200), orientation: int = 1) -> bytes:
        image = Image.new("RGB", size, (230, 230, 230))
        exif = image.getexif()
        exif[274] = orientation
        buf = io.BytesIO()
        image.save(buf, format="JPEG", exif=exif)
        return buf.getvalue()

    def test_stored_once_then_used_by_name_upright(self) -> None:
        # A sideways phone photo (EXIF 6): stored as uploaded, analysed upright.
        raw = self._jpeg(orientation=6)
        response = self._upload(raw, "../../etc/evil name.jpg")
        self.assertEqual(response.status_code, 200)
        name = response.json()["imagePath"]
        self.assertRegex(name, r"^[0-9a-f]{32}\.jpg$")  # client name is not used
        with open(os.path.join(settings.MEDIA_ROOT, name), "rb") as fh:
            self.assertEqual(fh.read(), raw)

        payload = {
            "isLocalImage": True,
            "imageSrc": name,
            "imageData": None,
            "lines": [{"type": "min", "y": 250}, {"type": "max", "y": 50}],
            "spots": [{"x": 100, "y": 150}],
        }
        result = self.client.post(
            reverse("calculate_rf"), data=payload, content_type="application/json"
        ).json()
        self.assertEqual(result["rf_values"][0]["rf"], 0.5)
        out = cv2.imread(
            os.path.join(settings.MEDIA_ROOT, result["annotated_image_url"].split("/")[-1])
        )
        assert out is not None
        self.assertEqual(out.shape[:2], (300, 200))

    def test_png_keeps_its_extension(self) -> None:
        buf = io.BytesIO()
        Image.new("RGB", (10, 10)).save(buf, format="PNG")
        self.assertTrue(self._upload(buf.getvalue(), "x.jpg").json()["imagePath"].endswith(".png"))

    def test_refusals(self) -> None:
        cases = {
            "not an image": b"<html><script>alert(1)</script></html>",
            "truncated": self._jpeg()[:200],
        }
        for label, raw in cases.items():
            self.assertEqual(self._upload(raw).status_code, 400, label)
        tiff = io.BytesIO()
        Image.new("RGB", (10, 10)).save(tiff, format="TIFF")  # browsers cannot show it
        self.assertEqual(self._upload(tiff.getvalue()).status_code, 400)
        with mock.patch("tlc.views.MAX_IMAGE_BYTES", 100):
            self.assertEqual(self._upload(self._jpeg()).status_code, 400)
        with mock.patch("tlc.views.MAX_IMAGE_PIXELS", 1000):
            self.assertEqual(self._upload(self._jpeg()).status_code, 400)
        self.assertEqual(self.client.post(reverse("upload_image_file")).status_code, 400)
        self.assertEqual(self.client.get(reverse("upload_image_file")).status_code, 405)
        self.assertEqual(self.stored, [])

    def test_csrf_is_enforced(self) -> None:
        from django.core.files.uploadedfile import SimpleUploadedFile

        client = Client(enforce_csrf_checks=True)
        response = client.post(
            reverse("upload_image_file"), {"image": SimpleUploadedFile("a.jpg", self._jpeg())}
        )
        self.assertEqual(response.status_code, 403)


class LaneLabelCharacterTests(SimpleTestCase):
    """Lane labels may hold any characters."""

    def test_calculate_rf_with_superscript_lane_labels(self) -> None:
        payload = _valid_payload()
        payload["lines"] += [
            {"type": "vertical", "x": 50 * (i + 1), "text": text}
            for i, text in enumerate(("1²", "²", "①"))
        ]
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        with self.settings(MEDIA_ROOT=tmp):
            response = _post_json(Client(), "calculate_rf", payload)
        self.assertEqual(response.status_code, 200)


class OutputNameTests(SimpleTestCase):
    """Output files are named by a random token, never by the client's name."""

    ANNOTATED = r"^/media/annotated_[0-9a-f]{32}\.png$"
    CSV = r"^/media/rf_values_[0-9a-f]{32}\.csv$"

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)

    def _check(self, response: Any) -> None:
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertRegex(body["annotated_image_url"], self.ANNOTATED)
        self.assertRegex(body["csv_url"], self.CSV)
        for key in ("annotated_image_url", "csv_url"):
            name = body[key].removeprefix(settings.MEDIA_URL)
            self.assertTrue(os.path.exists(os.path.join(self.tmp, name)))

    def test_inline_image_names_do_not_shape_urls(self) -> None:
        for name in ("plate #3 50%.jpg", "x" * 300 + ".jpg"):
            payload = {**_valid_payload(), "imageSrc": name}
            with self.settings(MEDIA_ROOT=self.tmp):
                self._check(_post_json(Client(), "calculate_rf", payload))

    def test_stored_image_outputs_are_named_the_same_way(self) -> None:
        stored = "0123456789abcdef0123456789abcdef.png"
        with open(os.path.join(self.tmp, stored), "wb") as fh:
            fh.write(base64.b64decode(_png_data_url().split(",", 1)[1]))
        payload = {**_valid_payload(), "imageData": None, "imageSrc": stored}
        with self.settings(MEDIA_ROOT=self.tmp):
            self._check(_post_json(Client(), "calculate_rf", payload))


class DownloadResultsTests(SimpleTestCase):
    """One ZIP with the CSV, annotated image and annotation file of a result."""

    ANNOTATIONS = json.dumps({"format": "tlc-rf-annotations", "version": 1, "spots": []})

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.override = self.settings(MEDIA_ROOT=self.tmp)
        self.override.enable()
        self.addCleanup(self.override.disable)
        self.result = _post_json(Client(), "calculate_rf", _valid_payload()).json()

    def _post(self, client: Client | None = None, **changes: Any) -> Any:
        payload = {
            "csv": self.result["csv_url"],
            "image": self.result["annotated_image_url"] + "?t=123",
            "annotations": self.ANNOTATIONS,
            "name": "plate 7_2026-11-16_14-32",
            **changes,
        }
        return (client or Client()).post(
            reverse("download_results"), data=payload, content_type="application/json"
        )

    def test_zip_holds_the_three_files_under_one_name(self) -> None:
        response = self._post()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/zip")
        self.assertIn('filename="plate_7_2026-11-16_14-32.zip"', response["Content-Disposition"])
        archive = zipfile.ZipFile(io.BytesIO(b"".join(response.streaming_content)))
        stem = "plate_7_2026-11-16_14-32"
        self.assertEqual(
            sorted(archive.namelist()),
            [f"{stem}_annotated.png", f"{stem}_annotations.json", f"{stem}_rf.csv"],
        )
        csv_name = self.result["csv_url"].rsplit("/", 1)[1]
        with open(os.path.join(self.tmp, csv_name), "rb") as fh:
            self.assertEqual(archive.read(f"{stem}_rf.csv"), fh.read())
        self.assertEqual(archive.read(f"{stem}_annotations.json").decode(), self.ANNOTATIONS)
        png = np.frombuffer(archive.read(f"{stem}_annotated.png"), np.uint8)
        self.assertIsNotNone(cv2.imdecode(png, cv2.IMREAD_COLOR))

    def test_only_the_two_files_of_one_result_can_be_read(self) -> None:
        other = _post_json(Client(), "calculate_rf", _valid_payload()).json()
        with open(os.path.join(self.tmp, "secret.csv"), "w") as fh:
            fh.write("x")
        for changes in (
            {"csv": other["csv_url"]},  # another calculation's CSV
            {"csv": "/media/secret.csv"},
            {"csv": "../../etc/passwd"},
            {"image": "/media/" + "0" * 32 + ".png"},  # an uploaded photo
            {"image": None},
        ):
            self.assertEqual(self._post(**changes).status_code, 400, changes)

    def test_annotations_must_be_an_annotation_file(self) -> None:
        for text in (None, "{", "[]", json.dumps({"format": "other"})):
            self.assertEqual(self._post(annotations=text).status_code, 400, text)

    def test_pruned_results_ask_to_calculate_again(self) -> None:
        os.remove(os.path.join(self.tmp, self.result["csv_url"].rsplit("/", 1)[1]))
        response = self._post()
        self.assertEqual(response.status_code, 404)
        self.assertIn("Calculate RF again", response.json()["error"])

    def test_names_are_made_safe(self) -> None:
        response = self._post(name='../"evil"\r\n')
        self.assertIn('filename="evil.zip"', response["Content-Disposition"])
        self.assertIn('filename="tlc_plate.zip"', self._post(name=None)["Content-Disposition"])

    def test_post_with_csrf_only(self) -> None:
        self.assertEqual(Client().get(reverse("download_results")).status_code, 405)
        response = self._post(client=Client(enforce_csrf_checks=True))
        self.assertEqual(response.status_code, 403)


class FetchBodyTests(SimpleTestCase):
    """Failures while reading a remote image's body, and the overall deadline."""

    URL = "http://93.184.216.34/a.png"

    def _png_chunks(self) -> list[bytes]:
        ok, buf = cv2.imencode(".png", np.zeros((8, 8, 3), np.uint8))
        assert ok
        raw = buf.tobytes()
        return [raw[:20], raw[20:40], raw[40:]]

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()  # nothing lands in the real MEDIA_ROOT
        self.addCleanup(shutil.rmtree, self.tmp)

    def _fetch(self, fake: mock.Mock) -> Any:
        with (
            self.settings(MEDIA_ROOT=self.tmp),
            mock.patch("tlc.views._pinned_get", return_value=fake),
        ):
            return Client().get(reverse("fetch_image"), {"url": self.URL})

    def test_connection_lost_mid_body_is_a_clean_400(self) -> None:
        from urllib3.exceptions import ProtocolError, ReadTimeoutError

        for error in (
            ProtocolError("Connection broken"),
            ReadTimeoutError(None, self.URL, "Read timed out."),  # type: ignore[arg-type]
            requests.exceptions.ChunkedEncodingError("broken"),
        ):
            fake = _fake_response(200, chunks=self._png_chunks()[:1], error=error)
            response = self._fetch(fake)
            self.assertEqual(response.status_code, 400, repr(error))
            self.assertEqual(response.json(), {"error": "Failed to fetch image"})
            fake.close.assert_called()

    def test_too_large_closes_the_response(self) -> None:
        fake = _fake_response(200, body=b"0123456789")
        with mock.patch("tlc.views.MAX_IMAGE_BYTES", 4):
            response = self._fetch(fake)
        self.assertEqual(response.json(), {"error": "Remote image is too large."})
        fake.close.assert_called()

    def test_non_200_closes_the_response(self) -> None:
        fake = _fake_response(404)
        self.assertEqual(self._fetch(fake).status_code, 400)
        fake.close.assert_called()

    def test_download_past_the_deadline_fails(self) -> None:
        # The clock reads 0 when the fetch starts, then far past the deadline.
        clock = iter([0.0])
        fake = _fake_response(200, chunks=self._png_chunks())
        with mock.patch("tlc.views.time.monotonic", side_effect=lambda: next(clock, 1e6)):
            response = self._fetch(fake)
        self.assertEqual(response.json(), {"error": "Failed to fetch image"})
        fake.close.assert_called()

    def test_download_within_the_deadline_succeeds(self) -> None:
        response = self._fetch(_fake_response(200, chunks=self._png_chunks()))
        self.assertEqual(response.status_code, 200)


class PinnedFetchTests(SimpleTestCase):
    """The fetch connects to the address that was validated (DNS rebinding)."""

    PUBLIC = "93.184.216.34"

    def test_an_ipv4_address_is_preferred(self) -> None:
        """Only one address is pinned, so pick the one any server can reach."""
        from tlc.views import _safe_address

        answers = [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2606:4700::6810:84e5", 443, 0, 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
        ]
        with mock.patch("tlc.views.socket.getaddrinfo", return_value=answers):
            self.assertEqual(_safe_address("https://eln.example/a"), "93.184.216.34")
        with mock.patch("tlc.views.socket.getaddrinfo", return_value=answers[:1]):
            self.assertEqual(_safe_address("https://eln.example/a"), "2606:4700::6810:84e5")

    def _resolver(self, rebinding: dict[str, list[str]]) -> Any:
        """getaddrinfo answering each name in ``rebinding`` with its next address."""
        real = socket.getaddrinfo

        def getaddrinfo(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
            if host in rebinding:
                answers = rebinding[host]
                ip = answers.pop(0) if len(answers) > 1 else answers[0]
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]
            return real(host, port, *args, **kwargs)  # IP literals: no network

        return getaddrinfo

    def test_rebinding_host_is_fetched_from_the_checked_address(self) -> None:
        connects: list[Any] = []
        sent: list[bytes] = []

        def sendall(sock: Any, data: bytes, *args: Any) -> None:
            sent.append(bytes(data))
            raise ConnectionResetError("test: no network")

        resolver = self._resolver({"rebind.example": [self.PUBLIC, "169.254.169.254"]})
        with (
            mock.patch("socket.getaddrinfo", side_effect=resolver),
            mock.patch.object(socket.socket, "connect", lambda s, addr: connects.append(addr)),
            mock.patch.object(socket.socket, "sendall", sendall),
        ):
            response = Client().get(reverse("fetch_image"), {"url": "http://rebind.example/a.png"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(connects, [(self.PUBLIC, 80)])
        self.assertIn(b"\r\nHost: rebind.example\r\n", b"".join(sent))

    def test_tls_still_verifies_the_hostname(self) -> None:
        from urllib3.connection import HTTPSConnection
        from urllib3.connectionpool import HTTPSConnectionPool

        from tlc.views import _PinnedAddressAdapter

        adapter = _PinnedAddressAdapter(self.PUBLIC)
        request = requests.Request("GET", "https://eln.example/a.png").prepare()
        pool = adapter.get_connection_with_tls_context(request, verify=True)
        assert isinstance(pool, HTTPSConnectionPool)
        self.assertEqual(pool.host, self.PUBLIC)
        self.assertEqual(pool.cert_reqs, "CERT_REQUIRED")
        conn = pool._new_conn()  # not connected yet
        assert isinstance(conn, HTTPSConnection)
        self.assertEqual(conn.host, self.PUBLIC)
        self.assertEqual(conn.server_hostname, "eln.example")  # SNI and verification
        self.assertIsNone(conn.assert_hostname)  # so the ssl module checks it

    def test_each_redirect_hop_is_pinned_to_its_checked_address(self) -> None:
        hops = [
            _fake_response(302, {"Location": "http://storage.example/final.png"}),
            _fake_response(404),
        ]
        resolver = self._resolver({"storage.example": ["93.184.216.35", "127.0.0.1"]})
        with (
            mock.patch("socket.getaddrinfo", side_effect=resolver),
            mock.patch("tlc.views._pinned_get", side_effect=hops) as get,
        ):
            _fetch_following_safe_redirects(f"http://{self.PUBLIC}/a")
        self.assertEqual(
            [c.args for c in get.call_args_list],
            [
                (f"http://{self.PUBLIC}/a", self.PUBLIC),
                ("http://storage.example/final.png", "93.184.216.35"),
            ],
        )

    def test_redirect_to_a_private_answer_is_refused(self) -> None:
        resolver = self._resolver({"storage.example": ["10.0.0.5"]})
        hop = _fake_response(302, {"Location": "http://storage.example/final.png"})
        with (
            mock.patch("socket.getaddrinfo", side_effect=resolver),
            mock.patch("tlc.views._pinned_get", return_value=hop) as get,
        ):
            self.assertIsNone(_fetch_following_safe_redirects(f"http://{self.PUBLIC}/a"))
        self.assertEqual(get.call_count, 1)
