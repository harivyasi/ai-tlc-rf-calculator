"""Self-contained image-optimisation helpers for the TLC plate application."""

from __future__ import annotations

import math
from typing import Any

import cv2
import numpy as np


class OptimiseError(ValueError):
    """Raised when corner validation or optimisation parameters are invalid."""


def parse_corners(raw: Any, width: int, height: int) -> np.ndarray:
    """Validate and normalise four corner points.

    Parameters
    ----------
    raw :
        A sequence of four [x, y] pairs (list, tuple, ndarray, etc.).
    width :
        Image width in pixels.
    height :
        Image height in pixels.

    Returns
    -------
    np.ndarray
        float32 array of shape (4, 2) preserving the user-supplied
        order (top-left, top-right, bottom-right, bottom-left).

    Raises
    ------
    OptimiseError
        If validation fails.
    """
    try:
        pts = np.asarray(raw, dtype=np.float64)
    except (ValueError, TypeError) as exc:
        raise OptimiseError("Corners must be numeric values.") from exc

    if pts.shape != (4, 2):
        raise OptimiseError(f"Expected 4 points of 2 coordinates, got shape {pts.shape}.")

    if not np.all(np.isfinite(pts)):
        raise OptimiseError("Corners must be finite numbers.")

    tol = 1.0
    if (
        np.any(pts[:, 0] < -tol)
        or np.any(pts[:, 0] > float(width) + tol)
        or np.any(pts[:, 1] < -tol)
        or np.any(pts[:, 1] > float(height) + tol)
    ):
        raise OptimiseError("Corners must lie within the image boundary (±1 px).")

    # Within the tolerance but outside the image: pull onto the edge, so every
    # later step (expand, warp) can rely on corners inside [0, w] x [0, h].
    pts[:, 0] = np.clip(pts[:, 0], 0.0, float(width))
    pts[:, 1] = np.clip(pts[:, 1], 0.0, float(height))

    if not _is_convex(pts):
        raise OptimiseError("The four points do not form a convex quadrilateral.")

    area = _polygon_area(pts)
    if area < 0.01 * width * height:
        raise OptimiseError("Quadrilateral area is less than 1 % of the image.")

    return pts.astype(np.float32)


def _is_convex(pts: np.ndarray) -> bool:
    """Return True if the polygon defined by *pts* is strictly convex."""
    n = len(pts)
    signs: list[int] = []
    for i in range(n):
        p0 = pts[i]
        p1 = pts[(i + 1) % n]
        p2 = pts[(i + 2) % n]
        dx1 = p1[0] - p0[0]
        dy1 = p1[1] - p0[1]
        dx2 = p2[0] - p1[0]
        dy2 = p2[1] - p1[1]
        cross = dx1 * dy2 - dy1 * dx2
        if cross > 1e-9:
            signs.append(1)
        elif cross < -1e-9:
            signs.append(-1)
    if len(signs) < 2:
        return False
    return len(set(signs)) == 1


def _polygon_area(pts: np.ndarray) -> float:
    """Unsigned area of a simple polygon via the shoelace formula."""
    n = len(pts)
    area = 0.0
    for i in range(n):
        j = (i + 1) % n
        area += float(pts[i][0] * pts[j][1] - pts[j][0] * pts[i][1])
    return abs(area) / 2.0


def expand(
    corners: np.ndarray,
    width: int,
    height: int,
    margin: float,
) -> tuple[np.ndarray, float]:
    """Expand a quadrilateral outward along its own axes from its centre.

    Left and right edges move outward by ``margin * quad_width``;
    top and bottom edges move outward by ``margin * quad_height``.
    If any resulting corner would fall outside the image the margin
    is reduced by bisection.

    Parameters
    ----------
    corners :
        (4, 2) float array of TL, TR, BR, BL corners.
    width :
        Image width in pixels.
    height :
        Image height in pixels.
    margin :
        Fractional expansion, clamped to [0, 0.15].

    Returns
    -------
    tuple[np.ndarray, float]
        Expanded corners as a float32 (4, 2) array and the margin
        actually applied.
    """
    margin = max(0.0, min(0.15, float(margin)))
    corners = np.asarray(corners, dtype=np.float64)

    centre = corners.mean(axis=0)
    left_mid = (corners[0] + corners[3]) / 2.0
    right_mid = (corners[1] + corners[2]) / 2.0
    top_mid = (corners[0] + corners[1]) / 2.0
    bot_mid = (corners[3] + corners[2]) / 2.0

    h_axis = right_mid - left_mid
    v_axis = bot_mid - top_mid

    quad_w = float(np.linalg.norm(h_axis))
    quad_h = float(np.linalg.norm(v_axis))

    if quad_w < 1.0 or quad_h < 1.0:
        return corners.astype(np.float32), 0.0

    h_axis = h_axis / np.linalg.norm(h_axis)
    v_axis = v_axis / np.linalg.norm(v_axis)

    # Sign of each corner relative to centre along each axis.
    h_proj = (corners - centre) @ h_axis
    v_proj = (corners - centre) @ v_axis
    sign_h = np.sign(h_proj)
    sign_v = np.sign(v_proj)
    sign_h[sign_h == 0] = 1.0
    sign_v[sign_v == 0] = 1.0

    def _try(m: float) -> np.ndarray:
        result = corners.copy()
        for i in range(4):
            result[i] += sign_h[i] * m * quad_w * h_axis + sign_v[i] * m * quad_h * v_axis
        return result

    if _in_bounds(_try(margin), width, height):
        return _try(margin).astype(np.float32), margin

    lo, hi = 0.0, margin
    for _ in range(50):
        mid = (lo + hi) / 2.0
        if _in_bounds(_try(mid), width, height):
            lo = mid
        else:
            hi = mid

    return _try(lo).astype(np.float32), lo


def _in_bounds(pts: np.ndarray, width: int, height: int) -> bool:
    """Return True if all points lie within [0, width] x [0, height]."""
    return bool(
        np.all(pts[:, 0] >= 0.0)
        and np.all(pts[:, 0] <= float(width))
        and np.all(pts[:, 1] >= 0.0)
        and np.all(pts[:, 1] <= float(height))
    )


def optimise(
    bgr: np.ndarray,
    corners: np.ndarray,
    perspective: bool,
) -> np.ndarray:
    """Produce an upright, perspective-corrected view of the plate region.

    Parameters
    ----------
    bgr :
        Source BGR image (H, W, 3) uint8.
    corners :
        (4, 2) float array of TL, TR, BR, BL corners.
    perspective :
        If True apply full perspective transform; if False rotate so
        the top edge is horizontal and crop to the bounding box.

    Returns
    -------
    np.ndarray
        Output BGR image with white borders.
    """
    corners = np.asarray(corners, dtype=np.float32)

    if perspective:
        return _perspective(bgr, corners)
    return _rotate_crop(bgr, corners)


def _perspective(bgr: np.ndarray, corners: np.ndarray) -> np.ndarray:
    """Warp the quadrilateral to an axis-aligned rectangle."""
    tl, tr, br, bl = corners

    w_top = float(np.linalg.norm(tr - tl))
    w_bot = float(np.linalg.norm(br - bl))
    h_left = float(np.linalg.norm(bl - tl))
    h_right = float(np.linalg.norm(br - tr))

    out_w = max(1, round(max(w_top, w_bot)))
    out_h = max(1, round(max(h_left, h_right)))

    dst = np.array(
        [[0, 0], [out_w - 1, 0], [out_w - 1, out_h - 1], [0, out_h - 1]],
        dtype=np.float32,
    )

    M = cv2.getPerspectiveTransform(corners, dst)

    # INTER_AREA is not supported by the warp functions (OpenCV ignores it and
    # samples bilinearly), and the output is about as large as the plate in the
    # photo, so there is no real downscale to filter: say what is used.
    return cv2.warpPerspective(
        bgr,
        M,
        (out_w, out_h),
        flags=cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=(255, 255, 255),
    )


def _rotate_crop(bgr: np.ndarray, corners: np.ndarray) -> np.ndarray:
    """Rotate so the top edge is horizontal, then crop to the plate's box.

    The output canvas is the bounding box of the rotated corners themselves,
    so the whole plate is kept wherever it lies in the photo (nothing is
    clamped to a canvas that assumes a different pivot).
    """
    centre = corners.astype(np.float64).mean(axis=0)

    tl, tr = corners[0], corners[1]
    angle_deg = math.degrees(math.atan2(float(tr[1] - tl[1]), float(tr[0] - tl[0])))

    M = cv2.getRotationMatrix2D((float(centre[0]), float(centre[1])), angle_deg, 1.0)

    homogeneous = np.hstack([corners.astype(np.float64), np.ones((4, 1))])
    rotated_pts = homogeneous @ M.T
    x_min = int(math.floor(rotated_pts[:, 0].min()))
    y_min = int(math.floor(rotated_pts[:, 1].min()))
    crop_w = max(1, int(math.ceil(rotated_pts[:, 0].max())) - x_min)
    crop_h = max(1, int(math.ceil(rotated_pts[:, 1].max())) - y_min)

    # Shift so the box's corner is the output's origin; outside the photo is white.
    M[0, 2] -= x_min
    M[1, 2] -= y_min
    return cv2.warpAffine(
        bgr,
        M,
        (crop_w, crop_h),
        flags=cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=(255, 255, 255),
    )
