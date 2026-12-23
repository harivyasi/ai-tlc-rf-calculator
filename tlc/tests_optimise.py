"""Tests for tlc.optimise — synthetic images only, no files on disk."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os

import cv2
import numpy as np
from django.conf import settings
from django.http import HttpResponse
from django.test import Client, SimpleTestCase
from django.urls import reverse

from tlc.optimise import OptimiseError, expand, optimise, parse_corners


class ParseCornersTests(SimpleTestCase):
    """Validation tests for parse_corners."""

    def test_valid_corners(self) -> None:
        raw = [[50, 50], [350, 50], [350, 350], [50, 350]]
        result = parse_corners(raw, 400, 400)
        self.assertEqual(result.shape, (4, 2))
        self.assertEqual(result.dtype, np.float32)

    def test_rejects_three_points(self) -> None:
        raw = [[50, 50], [350, 50], [200, 350]]
        with self.assertRaises(OptimiseError):
            parse_corners(raw, 400, 400)

    def test_rejects_non_numeric(self) -> None:
        raw = [["a", "b"], [350, 50], [350, 350], [50, 350]]
        with self.assertRaises(OptimiseError):
            parse_corners(raw, 400, 400)

    def test_rejects_outside_image(self) -> None:
        raw = [[-50, 50], [350, 50], [350, 350], [50, 350]]
        with self.assertRaises(OptimiseError):
            parse_corners(raw, 400, 400)

    def test_rejects_bow_tie(self) -> None:
        # Order creates self-intersecting quadrilateral.
        raw = [[50, 50], [350, 350], [350, 50], [50, 350]]
        with self.assertRaises(OptimiseError):
            parse_corners(raw, 400, 400)

    def test_rejects_tiny_area(self) -> None:
        raw = [[199, 199], [201, 199], [201, 201], [199, 201]]
        with self.assertRaises(OptimiseError):
            parse_corners(raw, 400, 400)


class ExpandTests(SimpleTestCase):
    """Tests for expand."""

    def test_centred_10_percent(self) -> None:
        corners = np.array(
            [[150, 150], [250, 150], [250, 250], [150, 250]],
            dtype=np.float32,
        )
        expanded, applied = expand(corners, 400, 400, 0.10)
        self.assertAlmostEqual(applied, 0.10, places=3)
        # TL corner should have moved left and up.
        self.assertLess(expanded[0, 0], 150.0)
        self.assertLess(expanded[0, 1], 150.0)
        # BR corner should have moved right and down.
        self.assertGreater(expanded[2, 0], 250.0)
        self.assertGreater(expanded[2, 1], 250.0)

    def test_clamps_at_border(self) -> None:
        # Plate touching the left border — cannot expand that side.
        corners = np.array(
            [[0, 100], [100, 100], [100, 200], [0, 200]],
            dtype=np.float32,
        )
        expanded, applied = expand(corners, 400, 400, 0.10)
        self.assertLess(applied, 0.10)
        self.assertGreaterEqual(expanded[:, 0].min(), 0.0)
        self.assertGreaterEqual(expanded[:, 1].min(), 0.0)
        self.assertLessEqual(expanded[:, 0].max(), 400.0)
        self.assertLessEqual(expanded[:, 1].max(), 400.0)


class OptimisePerspectiveTests(SimpleTestCase):
    """Test optimise with perspective=True."""

    def test_correct_size_and_corner_colors(self) -> None:
        size = 400
        canvas = np.full((size, size, 3), 255, dtype=np.uint8)

        # Draw a filled dark rectangle.
        cv2.rectangle(canvas, (100, 100), (300, 300), (40, 40, 40), -1)

        # Distinct coloured filled squares at the four corners.
        dot_size = 12
        colors: dict[str, tuple[int, int, int]] = {
            "TL": (255, 0, 0),
            "TR": (0, 255, 0),
            "BR": (0, 0, 255),
            "BL": (0, 255, 255),
        }
        orig_pts = np.array(
            [[100, 100], [300, 100], [300, 300], [100, 300]],
            dtype=np.float32,
        )
        keys = ["TL", "TR", "BR", "BL"]
        for i, key in enumerate(keys):
            cx, cy = int(orig_pts[i, 0]), int(orig_pts[i, 1])
            cv2.rectangle(
                canvas,
                (cx - dot_size, cy - dot_size),
                (cx + dot_size, cy + dot_size),
                colors[key],
                -1,
            )

        # Apply a known perspective warp.
        src = orig_pts.copy()
        dst = np.array(
            [[70, 60], [330, 55], [340, 340], [60, 330]],
            dtype=np.float32,
        )
        M = cv2.getPerspectiveTransform(src, dst)
        warped = cv2.warpPerspective(canvas, M, (size, size))

        # Compute warped corner positions.
        corners_warped = cv2.perspectiveTransform(orig_pts.reshape(1, -1, 2), M)[0]

        result = optimise(
            warped,
            corners_warped.astype(np.float32),
            perspective=True,
        )

        # Check output size (within 2 px tolerance).
        tl, tr, br, bl = corners_warped
        exp_w = round(
            max(
                float(np.linalg.norm(tr - tl)),
                float(np.linalg.norm(br - bl)),
            )
        )
        exp_h = round(
            max(
                float(np.linalg.norm(bl - tl)),
                float(np.linalg.norm(br - tr)),
            )
        )
        self.assertGreaterEqual(result.shape[1], exp_w - 2)
        self.assertLessEqual(result.shape[1], exp_w + 2)
        self.assertGreaterEqual(result.shape[0], exp_h - 2)
        self.assertLessEqual(result.shape[0], exp_h + 2)

        # Check corner colours in small regions.
        rh, rw = result.shape[:2]
        margin = 10
        for key in keys:
            expected = np.array(colors[key], dtype=np.float64)
            if key == "TL":
                region = result[margin - 4 : margin + 4, margin - 4 : margin + 4]
            elif key == "TR":
                region = result[margin - 4 : margin + 4, rw - margin - 4 : rw - margin + 4]
            elif key == "BR":
                region = result[
                    rh - margin - 4 : rh - margin + 4, rw - margin - 4 : rw - margin + 4
                ]
            else:  # BL
                region = result[rh - margin - 4 : rh - margin + 4, margin - 4 : margin + 4]
            mean_col = region.reshape(-1, 3).mean(axis=0)
            self.assertLess(
                np.abs(mean_col - expected).max(),
                100,
                msg=f"{key} corner color mismatch",
            )


class OptimiseRotateCropTests(SimpleTestCase):
    """Test optimise with perspective=False."""

    def test_upright_crop_top_edge_horizontal(self) -> None:
        size = 400
        canvas = np.full((size, size, 3), 255, dtype=np.uint8)
        cv2.rectangle(canvas, (100, 100), (300, 300), (30, 30, 30), -1)

        # Rotate by a known angle.
        rot_angle = 17.0
        centre = (size / 2.0, size / 2.0)
        M = cv2.getRotationMatrix2D(centre, rot_angle, 1.0)
        cos_a = abs(M[0, 0])
        sin_a = abs(M[0, 1])
        new_w = int(math.ceil(size * sin_a + size * cos_a))
        new_h = int(math.ceil(size * cos_a + size * sin_a))
        M[0, 2] += (new_w - size) / 2.0
        M[1, 2] += (new_h - size) / 2.0
        rotated_img = cv2.warpAffine(
            canvas,
            M,
            (new_w, new_h),
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=(255, 255, 255),
        )

        # Compute where the rectangle corners ended up.
        rect_pts = np.array(
            [[100, 100], [300, 100], [300, 300], [100, 300]],
            dtype=np.float64,
        )
        ones = np.ones((4, 1), dtype=np.float64)
        homog = np.hstack([rect_pts, ones])
        rot_corners = (homog @ M.T).astype(np.float32)

        result = optimise(rotated_img, rot_corners, perspective=False)

        # The topmost dark row should span most of the width,
        # confirming the top edge is horizontal.
        gray = cv2.cvtColor(result, cv2.COLOR_BGR2GRAY)
        dark_mask = gray < 100
        rows_with_dark = np.where(dark_mask.any(axis=1))[0]
        self.assertGreater(
            len(rows_with_dark),
            0,
            msg="No dark pixels found in result.",
        )
        top_row = rows_with_dark[0]
        top_cols = np.where(dark_mask[top_row])[0]
        span = int(top_cols.max()) - int(top_cols.min())
        self.assertGreater(
            span,
            int(result.shape[1] * 0.5),
            msg="Top edge is not sufficiently horizontal.",
        )

    def test_off_centre_tilted_plate_is_kept_whole(self) -> None:
        # A steeply tilted plate near a corner of a larger photo: rotating about
        # the plate's centre must not push part of it off the output canvas
        # (a canvas sized for the photo's centre lost about a quarter of it).
        img = np.full((600, 900, 3), 255, dtype=np.uint8)
        base = np.array([[0, 0], [230, 0], [230, 150], [0, 150]], dtype=np.float64) - [115, 75]
        angle = math.radians(80)
        rot = np.array([[math.cos(angle), -math.sin(angle)], [math.sin(angle), math.cos(angle)]])
        plate = (base @ rot.T + [135, 135]).astype(np.float32)
        cv2.fillConvexPoly(img, plate.astype(np.int32), (30, 30, 30))
        result = optimise(img, plate, perspective=False)
        dark = float((cv2.cvtColor(result, cv2.COLOR_BGR2GRAY) < 100).sum())
        self.assertGreater(dark, 0.97 * cv2.contourArea(plate))
        self.assertLess(result.shape[0], 260)  # the plate's box, not the photo's
        self.assertLess(result.shape[1], 260)

    def test_small_plate_in_large_photo_keeps_its_pixels(self) -> None:
        # The output is the plate at its own scale, and the warp flags used are
        # ones OpenCV really supports.
        img = np.full((2000, 3000, 3), 255, dtype=np.uint8)
        cv2.rectangle(img, (1000, 800), (1060, 850), (30, 30, 30), -1)
        corners = np.array([[1000, 800], [1060, 800], [1060, 850], [1000, 850]], np.float32)
        for perspective in (True, False):
            with self.subTest(perspective=perspective):
                result = optimise(img, corners, perspective=perspective)
                self.assertAlmostEqual(result.shape[1], 60, delta=2)
                self.assertAlmostEqual(result.shape[0], 50, delta=2)
                self.assertLess(int(result[5:-5, 5:-5].max()), 60)


def _photo_bytes(width: int = 400, height: int = 300) -> bytes:
    """A PNG: white with a dark block, so a crop is recognisable."""
    image = np.full((height, width, 3), 255, dtype=np.uint8)
    cv2.rectangle(image, (100, 80), (300, 220), (30, 30, 30), -1)
    ok, buffer = cv2.imencode(".png", image)
    assert ok
    return buffer.tobytes()


class OptimiseEndpointTests(SimpleTestCase):
    """POST /optimise-image/."""

    def setUp(self) -> None:
        self.photo = _photo_bytes()
        self.written: list[str] = []

    def tearDown(self) -> None:
        for name in self.written:
            path = os.path.join(settings.MEDIA_ROOT, name)
            if os.path.exists(path):
                os.remove(path)

    def _payload(self, **extra: object) -> dict[str, object]:
        data_url = "data:image/png;base64," + base64.b64encode(self.photo).decode("ascii")
        return {
            "isLocalImage": True,
            "imageData": data_url,
            "imageName": "plate.png",
            **extra,
        }

    def _post(self, payload: dict[str, object], client: Client | None = None) -> HttpResponse:
        response = (client or Client()).post(
            reverse("optimise_image"), data=json.dumps(payload), content_type="application/json"
        )
        if response.status_code == 200:
            self.written.append(response.json()["imagePath"])
        return response

    def _working(self, body: dict[str, object]) -> np.ndarray:
        image = cv2.imread(os.path.join(settings.MEDIA_ROOT, str(body["imagePath"])))
        assert image is not None
        return image

    def test_skip_returns_the_whole_photo(self) -> None:
        response = self._post(self._payload(skip=True))
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual((body["width"], body["height"]), (400, 300))
        opt = body["optimisation"]
        self.assertTrue(opt["skip"])
        self.assertEqual(opt["margin"], 0)
        self.assertEqual(opt["corners"], [[0, 0], [400, 0], [400, 300], [0, 300]])
        self.assertEqual(opt["originalSha256"], hashlib.sha256(self.photo).hexdigest())
        self.assertEqual(opt["originalName"], "plate.png")
        self.assertEqual(self._working(body).shape, (300, 400, 3))

    def test_perspective_cuts_out_the_plate(self) -> None:
        corners = [[100, 80], [300, 80], [300, 220], [100, 220]]
        body = self._post(self._payload(corners=corners, perspective=True, margin=0)).json()
        self.assertEqual((body["width"], body["height"]), (200, 140))
        self.assertTrue(self._working(body).max(axis=2).max() < 60)  # all dark block
        self.assertFalse(body["optimisation"]["skip"])
        self.assertTrue(body["optimisation"]["perspective"])

    def test_perspective_off_rotates_and_crops(self) -> None:
        corners = [[100, 80], [300, 80], [300, 220], [100, 220]]
        body = self._post(self._payload(corners=corners, perspective=False)).json()
        self.assertAlmostEqual(body["width"], 200, delta=2)
        self.assertAlmostEqual(body["height"], 140, delta=2)
        self.assertFalse(body["optimisation"]["perspective"])

    def test_margin_adds_a_border_and_is_clamped(self) -> None:
        corners = [[100, 80], [300, 80], [300, 220], [100, 220]]
        body = self._post(self._payload(corners=corners, margin=0.1)).json()
        self.assertEqual((body["width"], body["height"]), (240, 168))
        self.assertAlmostEqual(body["optimisation"]["margin"], 0.1)
        body = self._post(self._payload(corners=corners, margin=5)).json()
        self.assertAlmostEqual(body["optimisation"]["margin"], 0.15)

    def test_margin_stops_at_the_photo_edge(self) -> None:
        corners = [[0, 0], [400, 0], [400, 300], [0, 300]]
        body = self._post(self._payload(corners=corners, margin=0.1)).json()
        self.assertEqual(body["optimisation"]["margin"], 0)
        self.assertEqual((body["width"], body["height"]), (400, 300))

    def test_invalid_corners_are_refused(self) -> None:
        bad = [
            None,
            [[0, 0], [1, 1]],
            [[100, 80], [300, 220], [300, 80], [100, 220]],  # bow tie
            [[-50, 0], [300, 0], [300, 220], [0, 220]],  # outside the photo
            [["a", 0], [300, 0], [300, 220], [0, 220]],
        ]
        for corners in bad:
            with self.subTest(corners=corners):
                self.assertEqual(self._post(self._payload(corners=corners)).status_code, 400)

    def test_flags_must_be_booleans(self) -> None:
        corners = [[100, 80], [300, 80], [300, 220], [100, 220]]
        for key, value in (
            ("skip", "false"),
            ("skip", 1),
            ("perspective", "no"),
            ("perspective", 0),
        ):
            with self.subTest(key=key, value=value):
                response = self._post(self._payload(corners=corners, **{key: value}))
                self.assertEqual(response.status_code, 400)
                self.assertIn(key, response.json()["error"])
        response = self._post(self._payload(corners=corners, margin="wide"))
        self.assertEqual(response.status_code, 400)

    def test_skip_records_the_photo_frame_without_straightening(self) -> None:
        # Whatever corners/perspective/margin come with a skip, nothing is done
        # to the photo and the record says so.
        body = self._post(
            self._payload(
                skip=True,
                corners=[[100, 80], [300, 80], [300, 220], [100, 220]],
                perspective=True,
                margin=0.1,
            )
        ).json()
        self.assertEqual((body["width"], body["height"]), (400, 300))
        opt = body["optimisation"]
        self.assertEqual((opt["skip"], opt["perspective"], opt["margin"]), (True, False, 0))
        self.assertEqual(opt["corners"], [[0, 0], [400, 0], [400, 300], [0, 300]])

    def test_corners_a_pixel_outside_are_pulled_in(self) -> None:
        corners = [[-1, -1], [401, -1], [401, 301], [-1, 301]]
        body = self._post(self._payload(corners=corners, margin=0.1)).json()
        self.assertEqual(body["optimisation"]["corners"], [[0, 0], [400, 0], [400, 300], [0, 300]])
        self.assertEqual(body["optimisation"]["margin"], 0)

    def test_the_record_makes_the_same_image_again(self) -> None:
        # Opening an annotation file sends the recorded values back.
        corners = [[100.4037, 80.2961], [300.7719, 90.0049], [290.5551, 280.1], [60.0151, 260.9]]
        for perspective in (True, False):
            first = self._post(
                self._payload(corners=corners, perspective=perspective, margin=0.15)
            ).json()
            record = first["optimisation"]
            again = self._post(
                self._payload(
                    corners=record["corners"], perspective=perspective, margin=record["margin"]
                )
            ).json()
            self.assertEqual(again["optimisation"], record)
            np.testing.assert_array_equal(self._working(again), self._working(first))

    def test_stored_image_reference_as_used_for_eln_images(self) -> None:
        # ELN images are copied into the media folder by /fetch-image/ and then
        # referred to by name (imageSrc, isLocalImage false), no inline data.
        name = "eln-test-photo.png"
        path = os.path.join(settings.MEDIA_ROOT, name)
        with open(path, "wb") as fh:
            fh.write(self.photo)
        self.written.append(name)
        corners = [[100, 80], [300, 80], [300, 220], [100, 220]]
        body = self._post(
            {"imageSrc": name, "isLocalImage": False, "imageName": "", "corners": corners}
        ).json()
        self.assertEqual((body["width"], body["height"]), (200, 140))
        self.assertEqual(body["optimisation"]["originalName"], name)
        self.assertEqual(
            body["optimisation"]["originalSha256"], hashlib.sha256(self.photo).hexdigest()
        )
        missing = self._post({"imageSrc": "../../etc/passwd", "isLocalImage": False, "skip": True})
        self.assertEqual(missing.status_code, 400)

    def test_requires_post_and_json(self) -> None:
        self.assertEqual(Client().get(reverse("optimise_image")).status_code, 405)
        response = Client().post(
            reverse("optimise_image"), data="{", content_type="application/json"
        )
        self.assertEqual(response.status_code, 400)

    def test_csrf_is_enforced(self) -> None:
        client = Client(enforce_csrf_checks=True)
        self.assertEqual(self._post(self._payload(skip=True), client).status_code, 403)
        client.get(reverse("upload_image"))
        token = client.cookies["csrftoken"].value
        response = client.post(
            reverse("optimise_image"),
            data=json.dumps(self._payload(skip=True)),
            content_type="application/json",
            HTTP_X_CSRFTOKEN=token,
        )
        self.assertEqual(response.status_code, 200)
        self.written.append(response.json()["imagePath"])
