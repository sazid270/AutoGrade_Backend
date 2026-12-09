import math
from typing import Any

import cv2
import numpy as np

CANVAS_W, CANVAS_H = 1240, 1754  # A4 at ~150 dpi; every page is warped to this
MARGIN = 40


def _normalize(gray: np.ndarray) -> np.ndarray:
    h, w = gray.shape
    small = cv2.resize(
        gray, (max(1, w // 4), max(1, h // 4)), interpolation=cv2.INTER_AREA
    )
    paper = cv2.dilate(small, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (15, 15)))
    bg = cv2.resize(cv2.GaussianBlur(paper, (0, 0), 6), (w, h))
    return np.clip(cv2.divide(gray, bg, scale=255), 0, 255).astype(np.uint8)


def grid_bounds(circles: np.ndarray) -> list[float]:
    radius = circles[:, 2] / 2
    return [
        round(float((circles[:, 0] - radius).min()), 1),
        round(float((circles[:, 1] - radius).min()), 1),
        round(float((circles[:, 0] + radius).max()), 1),
        round(float((circles[:, 1] + radius).max()), 1),
    ]


def _gray(image: np.ndarray) -> np.ndarray:
    if image.ndim == 2:
        return image
    if image.ndim == 3 and image.shape[2] >= 3:
        return image[:, :, 1]
    raise ValueError("Expected a grayscale or RGB image.")


def _ordered_corners(corners: np.ndarray, scale: float = 1.0) -> np.ndarray:
    sums = corners.sum(axis=1)
    differences = np.diff(corners, axis=1).ravel()
    ordered = np.float32(
        [
            corners[np.argmin(sums)],
            corners[np.argmin(differences)],
            corners[np.argmax(sums)],
            corners[np.argmax(differences)],
        ]
    )
    return ordered / scale


def _find_page_corners(image: np.ndarray) -> np.ndarray | None:
    gray = _gray(image)
    h0, w0 = gray.shape
    scale = min(1.0, 1600 / max(h0, w0))
    small = cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    small_gray = _gray(small)
    masks = []
    if small.ndim == 3:
        hsv = cv2.cvtColor(small, cv2.COLOR_RGB2HSV)
        paper = ((hsv[:, :, 1] < 70) & (hsv[:, :, 2] > 140)).astype(np.uint8) * 255
        kernel_size = max(3, (int(round(min(paper.shape) * 0.015)) | 1))
        kernel = cv2.getStructuringElement(
            cv2.MORPH_ELLIPSE, (kernel_size, kernel_size)
        )
        masks.append(cv2.morphologyEx(paper, cv2.MORPH_CLOSE, kernel))

    threshold = cv2.threshold(small_gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)[
        0
    ]
    gray_mask = cv2.threshold(
        small_gray, min(245, threshold + 15), 255, cv2.THRESH_BINARY
    )[1]
    kernel_size = max(3, int(round(min(small_gray.shape) * 0.04)) | 1)
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (kernel_size, kernel_size))
    masks.append(cv2.morphologyEx(gray_mask, cv2.MORPH_CLOSE, kernel))

    h, w = small_gray.shape
    for mask in masks:
        candidates = []
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for contour in contours:
            hull = cv2.convexHull(contour)
            perimeter = cv2.arcLength(hull, True)
            if not perimeter:
                continue
            corners = cv2.approxPolyDP(hull, 0.015 * perimeter, True).reshape(-1, 2)
            if len(corners) != 4 or not cv2.isContourConvex(corners):
                continue
            area = cv2.contourArea(corners)
            if not 0.25 * w * h <= area <= w * h:
                continue
            bounds = cv2.boundingRect(corners)
            aspect = bounds[2] / bounds[3]
            if not 0.3 <= aspect <= 1.1:
                continue
            candidates.append((area, corners))
        if candidates:
            _, corners = max(candidates, key=lambda candidate: candidate[0])
            return _ordered_corners(corners, scale)
    return None


def align_page(image: np.ndarray) -> np.ndarray | None:
    points = _find_page_corners(image)
    gray = _gray(image)
    if points is None:
        return cv2.resize(
            gray,
            (CANVAS_W, CANVAS_H),
            interpolation=cv2.INTER_AREA,
        )
    target = np.float32(
        [
            [MARGIN, MARGIN],
            [CANVAS_W - MARGIN, MARGIN],
            [CANVAS_W - MARGIN, CANVAS_H - MARGIN],
            [MARGIN, CANVAS_H - MARGIN],
        ]
    )
    matrix = cv2.getPerspectiveTransform(points, target)
    return cv2.warpPerspective(gray, matrix, (CANVAS_W, CANVAS_H), borderValue=255)


def _groups(values: np.ndarray, gap: float) -> list[list[int]]:
    order = np.argsort(values)
    groups = [[int(order[0])]]
    for a, b in zip(order[:-1], order[1:]):
        if values[b] - values[a] > gap:
            groups.append([])
        groups[-1].append(int(b))
    return groups


def _hough(norm: np.ndarray, diameter: float, param2: float) -> np.ndarray:
    if not math.isfinite(diameter) or diameter <= 0:
        return np.zeros((0, 3), dtype=np.float32)

    enhanced = cv2.createCLAHE(3.0, (8, 8)).apply(norm)
    blurred = cv2.GaussianBlur(enhanced, (0, 0), 1.5)
    radius = diameter / 2
    min_radius = max(1, int(0.75 * radius))
    max_radius = max(min_radius, int(1.3 * radius))
    found = cv2.HoughCircles(
        blurred,
        cv2.HOUGH_GRADIENT,
        1,
        0.7 * diameter,
        param1=70,
        param2=param2,
        minRadius=min_radius,
        maxRadius=max_radius,
    )
    if found is None:
        return np.zeros((0, 3), dtype=np.float32)

    detected = np.column_stack((found[0, :, :2], 2 * found[0, :, 2])).astype(np.float32)
    if not len(detected):
        return detected

    median_diameter = float(np.median(detected[:, 2]))
    unique = []
    for circle in detected:
        if all(
            np.linalg.norm(circle[:2] - kept[:2]) > 0.5 * median_diameter
            for kept in unique
        ):
            unique.append(circle)
    detected = np.asarray(unique, dtype=np.float32).reshape((-1, 3))
    if len(detected) < 3:
        return detected

    dx = np.abs(detected[:, None, 0] - detected[None, :, 0])
    dy = np.abs(detected[:, None, 1] - detected[None, :, 1])
    neighbor = (
        (dy < 0.4 * median_diameter)
        & (dx > 0.5 * median_diameter)
        & (dx < 2.2 * median_diameter)
    ) | (
        (dx < 0.4 * median_diameter)
        & (dy > 0.5 * median_diameter)
        & (dy < 2.2 * median_diameter)
    )
    return detected[np.count_nonzero(neighbor, axis=1) >= 2]


def _extend(
    strong: list[float],
    sparse: list[float],
    pitch: float,
    tolerance: float = 0.3,
) -> list[float]:
    positions = sorted(strong)
    changed = True
    while changed:
        changed = False
        for coordinate in sorted(sparse):
            if coordinate in positions:
                continue
            if abs(coordinate - (positions[0] - pitch)) <= tolerance * pitch:
                positions.insert(0, coordinate)
                changed = True
            elif abs(coordinate - (positions[-1] + pitch)) <= tolerance * pitch:
                positions.append(coordinate)
                changed = True
    return sorted(positions)


def lattice(
    circles: np.ndarray,
    min_frac: float = 0.4,
) -> tuple[list[list[list[float]]], int]:
    if circles.ndim != 2 or circles.shape[1] < 3 or not len(circles):
        return [], 0

    diameter = float(np.median(circles[:, 2]))
    if not math.isfinite(diameter) or diameter <= 0:
        return [], 0

    column_groups = _groups(circles[:, 0], 0.5 * diameter)
    largest_column = max(map(len, column_groups))
    strong_columns = [
        group for group in column_groups if len(group) >= min_frac * largest_column
    ]
    if not strong_columns:
        return [], 0

    sparse_columns = [
        group
        for group in column_groups
        if max(3, 0.25 * largest_column) <= len(group) < min_frac * largest_column
    ]
    strong_x = [
        float(np.median(circles[group, 0])) for group in strong_columns
    ]
    if len(strong_x) >= 2:
        column_pitch = float(np.median(np.diff(sorted(strong_x))))
        column_x = _extend(
            strong_x,
            [float(np.median(circles[group, 0])) for group in sparse_columns],
            column_pitch,
        )
    else:
        column_x = sorted(strong_x)

    selected_groups = [
        group
        for group in column_groups
        if any(
            abs(float(np.median(circles[group, 0])) - x) < 0.5 * diameter
            for x in column_x
        )
    ]
    selected = circles[np.concatenate(selected_groups)]
    minimum_row_size = max(2, min_frac * len(column_x))
    all_row_groups = _groups(selected[:, 1], 0.5 * diameter)
    strong_rows = [
        float(np.median(selected[group, 1]))
        for group in all_row_groups
        if len(group) >= minimum_row_size
    ]
    sparse_rows = [
        float(np.median(selected[group, 1]))
        for group in all_row_groups
        if 2 <= len(group) < minimum_row_size
    ]
    row_y = sorted(strong_rows)
    if not row_y:
        return [], 0

    differences = np.diff(row_y)
    pitch = (
        float(np.median(differences[differences <= 1.5 * differences.min()]))
        if len(differences)
        else diameter
    )
    if not math.isfinite(pitch) or pitch <= 0:
        return [], 0
    row_y = _extend(row_y, sparse_rows, pitch)

    row_positions = [row_y[0]]
    for position in row_y[1:]:
        previous = row_positions[-1]
        steps = max(1, int(round((position - previous) / pitch)))
        row_positions.extend(
            previous + (position - previous) * step / steps
            for step in range(1, steps + 1)
        )

    cells, observations = [], []
    for row_index, y in enumerate(row_positions):
        for column_index, x in enumerate(column_x):
            distances = np.hypot(selected[:, 0] - x, selected[:, 1] - y)
            nearest = int(np.argmin(distances))
            if distances[nearest] <= 0.6 * diameter:
                cells.append((column_index, row_index))
                observations.append(selected[nearest, :2])
    missing = len(row_positions) * len(column_x) - len(cells)

    if len(cells) >= 6:
        design = np.asarray(
            [[1.0, column_index, row_index] for column_index, row_index in cells]
        )
        observed = np.asarray(observations)
        keep = np.ones(len(design), dtype=bool)
        for _ in range(3):
            coefficients, *_ = np.linalg.lstsq(design[keep], observed[keep], rcond=None)
            residuals = np.linalg.norm(design @ coefficients - observed, axis=1)
            updated = residuals <= max(
                0.25 * diameter,
                2.5 * float(np.median(residuals[keep])),
            )
            if updated.sum() < 6 or np.array_equal(updated, keep):
                break
            keep = updated
        grid = [
            [
                [
                    float(value)
                    for value in (
                        np.asarray([1.0, column_index, row_index]) @ coefficients
                    )
                ]
                + [diameter]
                for column_index in range(len(column_x))
            ]
            for row_index in range(len(row_positions))
        ]
    else:
        grid = [[[x, y, diameter] for x in column_x] for y in row_positions]
    return grid, missing


def trim_rows(grid: list[list[list[float]]], expected: int) -> list[list[list[float]]]:
    return list(grid)[-expected:] if len(grid) > expected else list(grid)


def _circles(bw: np.ndarray) -> np.ndarray:
    contours, hierarchy = cv2.findContours(bw, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    if hierarchy is None:
        return np.zeros((0, 3), dtype=np.float32)
    found = []
    min_side = max(10, int(round(min(bw.shape) * 0.008)))
    max_side = int(round(min(bw.shape) * 0.08))
    top_level = hierarchy[0][:, 3] == -1
    for contour, is_top_level in zip(contours, top_level):
        if not is_top_level:
            continue
        x, y, w, h = cv2.boundingRect(contour)
        if not (
            min_side <= w <= max_side
            and min_side <= h <= max_side
            and 0.8 <= w / h <= 1.25
        ):
            continue
        area, perimeter = cv2.contourArea(contour), cv2.arcLength(contour, True)
        if (
            perimeter
            and 4 * math.pi * area / perimeter**2 >= 0.72
            and area / (w * h) <= 0.92
        ):
            found.append((x + w / 2, y + h / 2, (w + h) / 2))
    circles = np.asarray(found, dtype=np.float32).reshape((-1, 3))
    if not len(circles):
        return circles
    median_diameter = float(np.median(circles[:, 2]))
    return circles[
        (circles[:, 2] >= 0.45 * median_diameter)
        & (circles[:, 2] <= 1.6 * median_diameter)
    ]


def _bubble_binary(norm: np.ndarray) -> np.ndarray:
    limit = min(norm.shape)
    block_size = min(31, limit if limit % 2 else limit - 1)
    block_size = max(3, block_size)
    if block_size % 2 == 0:
        block_size -= 1
    binary = cv2.adaptiveThreshold(
        norm,
        255,
        cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
        cv2.THRESH_BINARY_INV,
        block_size,
        10,
    )
    binary |= (norm < 90).astype(np.uint8) * 255
    return cv2.morphologyEx(binary, cv2.MORPH_CLOSE, np.ones((3, 3), dtype=np.uint8))


def bubble_components(
    aligned: np.ndarray,
    circles: np.ndarray | None = None,
) -> list[np.ndarray]:
    if circles is None:
        circles = detect_bubbles(aligned)
    if not len(circles):
        return []
    circles = np.asarray(circles, dtype=np.float32)
    dx = np.abs(circles[:, None, 0] - circles[None, :, 0])
    dy = np.abs(circles[:, None, 1] - circles[None, :, 1])
    tolerance = 0.4 * float(np.median(circles[:, 2]))
    horizontal_distances = np.where(dy <= tolerance, dx, np.inf)
    vertical_distances = np.where(dx <= tolerance, dy, np.inf)
    np.fill_diagonal(horizontal_distances, np.inf)
    np.fill_diagonal(vertical_distances, np.inf)
    horizontal_nearest = np.min(horizontal_distances, axis=1)
    vertical_nearest = np.min(vertical_distances, axis=1)
    horizontal_limit = 1.2 * np.minimum(
        horizontal_nearest[:, None], horizontal_nearest[None, :]
    )
    vertical_limit = 1.2 * np.minimum(
        vertical_nearest[:, None], vertical_nearest[None, :]
    )
    links = (
        np.isfinite(horizontal_distances) & (horizontal_distances <= horizontal_limit)
    ) | (np.isfinite(vertical_distances) & (vertical_distances <= vertical_limit))
    parent = list(range(len(circles)))

    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(first, second):
        first_root, second_root = find(first), find(second)
        if first_root != second_root:
            parent[second_root] = first_root

    for first, second in zip(*np.nonzero(np.triu(links, 1))):
        union(int(first), int(second))

    components: dict[int, list[np.ndarray]] = {}
    for index, circle in enumerate(circles):
        components.setdefault(find(index), []).append(circle)
    return [
        np.asarray(component, dtype=np.float32)
        for component in sorted(
            (items for items in components.values() if len(items) >= 10),
            key=lambda items: (
                float(np.min(np.asarray(items)[:, 1])),
                float(np.min(np.asarray(items)[:, 0])),
            ),
        )
    ]


def _grid_score(
    aligned: np.ndarray,
    circles: np.ndarray,
    tolerance: float,
) -> int:
    score = 0
    for component in bubble_components(aligned, circles):
        grid, missing = lattice(component)
        if (
            len(grid) >= 4
            and len(grid[0]) >= 3
            and missing <= tolerance * len(grid) * len(grid[0])
        ):
            score += len(grid) * len(grid[0])
    return score


def detect_bubbles(aligned: np.ndarray) -> np.ndarray:
    norm = _normalize(aligned)
    contour_circles = _circles(_bubble_binary(norm))
    sizes = (
        [float(np.median(contour_circles[:, 2]))]
        if len(contour_circles) > 20
        else []
    )
    for diameter in (16, 20, 25, 31, 39, 48):
        if all(abs(diameter - existing) / existing > 0.12 for existing in sizes):
            sizes.append(float(diameter))

    for tolerance in (0.05, 0.2):
        best_circles = contour_circles
        best_score = 0
        best_diameter = None
        for diameter in sizes:
            for threshold in (20, 14):
                circles = _hough(norm, diameter, threshold)
                if len(circles) < 20:
                    continue
                score = _grid_score(aligned, circles, tolerance)
                if score > best_score:
                    best_circles = circles
                    best_score = score
                    best_diameter = diameter
        if best_diameter is not None:
            for threshold in (24, 18, 16, 12, 10):
                circles = _hough(norm, best_diameter, threshold)
                if len(circles) < 20:
                    continue
                score = _grid_score(aligned, circles, tolerance)
                if score > best_score:
                    best_circles = circles
                    best_score = score
            return best_circles
    return contour_circles


def annotate_components(
    aligned: np.ndarray, components: list[np.ndarray]
) -> np.ndarray:
    annotated = cv2.cvtColor(aligned, cv2.COLOR_GRAY2BGR)
    for index, component in enumerate(components):
        x0 = int(np.min(component[:, 0] - component[:, 2]))
        y0 = int(np.min(component[:, 1] - component[:, 2]))
        x1 = int(np.max(component[:, 0] + component[:, 2]))
        y1 = int(np.max(component[:, 1] + component[:, 2]))
        cv2.rectangle(annotated, (x0, y0), (x1, y1), (0, 0, 255), 3)
        label = f"GRID {index + 1}"
        (label_width, label_height), _ = cv2.getTextSize(
            label, cv2.FONT_HERSHEY_SIMPLEX, 0.8, 2
        )
        baseline = min(annotated.shape[0] - 4, y1 + label_height + 10)
        cv2.rectangle(
            annotated,
            (x0, baseline - label_height - 6),
            (x0 + label_width + 8, baseline + 6),
            (255, 255, 255),
            -1,
        )
        cv2.putText(
            annotated,
            label,
            (x0 + 4, baseline),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.8,
            (0, 0, 255),
            2,
            cv2.LINE_AA,
        )
    return annotated


def mask_to_components(
    aligned: np.ndarray,
    components: list[np.ndarray],
    pad: float = 3.0,
    pad_top: float = 4.0,
) -> np.ndarray:
    height, width = aligned.shape
    masked = np.full_like(aligned, 255)
    for component in components:
        diameter = float(np.median(component[:, 2]))
        x0 = max(0, int(component[:, 0].min() - pad * diameter))
        x1 = min(width, int(component[:, 0].max() + pad * diameter))
        y0 = max(0, int(component[:, 1].min() - pad_top * diameter))
        y1 = min(height, int(component[:, 1].max() + pad * diameter))
        masked[y0:y1, x0:x1] = aligned[y0:y1, x0:x1]
    return masked


def template_for_components(
    aligned: np.ndarray,
    components: list[np.ndarray],
    *,
    diagnostics: list[str] | None = None,
) -> dict[str, Any] | None:
    if not components:
        if diagnostics is not None:
            diagnostics.append("No answer bubble groups were selected.")
        return None
    circles = np.concatenate(components, axis=0)
    diameter = float(np.median(circles[:, 2]))
    component_centers = np.asarray(
        [float(np.mean(component[:, 0])) for component in components],
        dtype=np.float32,
    )
    component_columns = _groups(component_centers, 2.7 * diameter)
    questions = []
    col_offset = 0
    for component_indices in component_columns:
        column_circles = np.concatenate(
            [components[index] for index in component_indices], axis=0
        )
        template = template_from_circles(
            aligned,
            column_circles,
            diagnostics=diagnostics,
        )
        if template is None:
            return None
        width = max(question["col"] for question in template["questions"]) + 1
        for question in template["questions"]:
            question["col"] += col_offset
            questions.append(question)
        col_offset += width

    grid_top = int(
        min(bubble[1] for question in questions for bubble in question["bubbles"])
        - 1.6 * diameter
    )
    grid_bottom = int(
        max(bubble[1] for question in questions for bubble in question["bubbles"])
        + 1.6 * diameter
    )
    norm = _normalize(aligned)
    return {
        "canvas": [CANVAS_W, CANVAS_H],
        "diameter": round(diameter, 1),
        "grid_top": grid_top,
        "grid_bottom": grid_bottom,
        "ink_top": round(_ink(norm, 0, grid_top), 4),
        "ink_bottom": round(_ink(norm, grid_bottom, CANVAS_H), 4),
        "questions": questions,
    }


def _similarity(reference: np.ndarray, warped: np.ndarray) -> float:
    def blurred_normalized(image: np.ndarray) -> np.ndarray:
        return cv2.GaussianBlur(_normalize(image), (0, 0), 4).astype(np.float32)

    reference_image = blurred_normalized(reference)
    warped_image = blurred_normalized(warped)
    reference_image -= reference_image.mean()
    warped_image -= warped_image.mean()
    denominator = np.linalg.norm(reference_image) * np.linalg.norm(warped_image)
    return float((reference_image * warped_image).sum() / (denominator + 1e-9))


def register_to_reference(
    gray: np.ndarray,
    reference: np.ndarray,
    min_inliers: int = 30,
    min_similarity: float = 0.3,
) -> tuple[np.ndarray, np.ndarray, int, float] | None:
    expected_shape = (CANVAS_H, CANVAS_W)
    if gray.ndim != 2 or reference.ndim != 2 or reference.shape != expected_shape:
        return None

    scale = min(1.0, 1300 / max(gray.shape))
    small = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    sift = cv2.SIFT_create(3000)
    reference_keypoints, reference_descriptors = sift.detectAndCompute(
        _normalize(reference), None
    )
    image_keypoints, image_descriptors = sift.detectAndCompute(_normalize(small), None)
    if (
        reference_descriptors is None
        or image_descriptors is None
        or len(reference_keypoints) < 50
        or len(image_keypoints) < 50
    ):
        return None

    pairs = cv2.BFMatcher().knnMatch(image_descriptors, reference_descriptors, k=2)
    good = [
        pair[0]
        for pair in pairs
        if len(pair) == 2 and pair[0].distance < 0.75 * pair[1].distance
    ]
    if len(good) < min_inliers:
        return None

    source = np.float32([image_keypoints[match.queryIdx].pt for match in good])
    target = np.float32([reference_keypoints[match.trainIdx].pt for match in good])
    homography, inliers = cv2.findHomography(source, target, cv2.RANSAC, 3.0)
    if homography is None or inliers is None or not np.isfinite(homography).all():
        return None
    inlier_count = int(inliers.sum())
    if inlier_count < min_inliers or inlier_count < 0.3 * len(good):
        return None

    homography = homography @ np.diag([scale, scale, 1.0])
    size = (CANVAS_W, CANVAS_H)
    warped = cv2.warpPerspective(gray, homography, size, borderValue=255)
    valid = cv2.warpPerspective(
        np.full(gray.shape, 255, dtype=np.uint8),
        homography,
        size,
        flags=cv2.INTER_NEAREST,
        borderValue=0,
    )
    similarity = _similarity(reference, warped)
    if similarity < min_similarity:
        return None
    return warped, valid, inlier_count, similarity


def points_covered(
    valid: np.ndarray,
    groups: list[list[list[float]]],
) -> bool:
    height, width = valid.shape
    for group in groups:
        for x, y, diameter in group:
            margin = int(0.7 * diameter)
            x0, x1 = int(x) - margin, int(x) + margin
            y0, y1 = int(y) - margin, int(y) + margin
            if (
                x0 < 0
                or y0 < 0
                or x1 >= width
                or y1 >= height
                or valid[y0:y1, x0:x1].min() == 0
            ):
                return False
    return True


def digit_columns(
    circles: np.ndarray,
    rows: int = 10,
    max_missing: float = 0.1,
    diagnostics: list[str] | None = None,
) -> list[list[list[float]]] | None:
    def reject(reason: str) -> None:
        if diagnostics is not None:
            diagnostics.append(reason)

    if circles.ndim != 2 or circles.shape[1] < 3 or rows < 1:
        reject("Digit-grid geometry is invalid.")
        return None
    if len(circles) < rows:
        reject(f"Only {len(circles)} bubbles were found for {rows} digit rows.")
        return None

    diameter = float(np.median(circles[:, 2]))
    if not math.isfinite(diameter) or diameter <= 0:
        reject("Digit-grid bubble diameters are invalid.")
        return None

    circles = circles[np.abs(circles[:, 2] - diameter) <= 0.5 * diameter]
    if len(circles) < rows:
        reject(f"Only {len(circles)} bubbles remain after size filtering.")
        return None
    diameter = float(np.median(circles[:, 2]))
    unique = []
    for bubble in circles[np.lexsort((circles[:, 0], circles[:, 1]))]:
        if all(
            np.linalg.norm(bubble[:2] - kept[:2]) > 0.5 * diameter for kept in unique
        ):
            unique.append(bubble)
    circles = np.asarray(unique, dtype=np.float32).reshape((-1, 3))
    if len(circles) < rows:
        reject(f"Only {len(circles)} bubbles remain after duplicate cleanup.")
        return None
    diameter = float(np.median(circles[:, 2]))
    grid, _ = lattice(circles)
    grid = trim_rows(grid, rows)
    if len(grid) != rows:
        reject(f"Found {len(grid)} digit rows; expected {rows}.")
        return None
    if not grid or not grid[0]:
        reject("No digit columns were detected.")
        return None

    missing = sum(
        not np.any(
            np.hypot(circles[:, 0] - bubble[0], circles[:, 1] - bubble[1])
            <= 0.6 * diameter
        )
        for row in grid
        for bubble in row
    )
    total = rows * len(grid[0])
    if missing > max_missing * total:
        reject(
            f"{missing} of {total} digit bubbles were not detected "
            f"({len(grid[0])} columns, {len(circles)} bubbles used)."
        )
        return None

    return [
        [
            [
                round(float(grid[row_index][column_index][0]), 1),
                round(float(grid[row_index][column_index][1]), 1),
                round(diameter, 1),
            ]
            for row_index in range(rows)
        ]
        for column_index in range(len(grid[0]))
    ]


def _ink(norm: np.ndarray, y0: int, y1: int) -> float:
    band = norm[max(0, y0) : max(1, y1)]
    return float((band < 128).mean()) if band.size else 0.0


def template_from_circles(
    aligned: np.ndarray,
    circles: np.ndarray,
    *,
    diagnostics: list[str] | None = None,
) -> dict[str, Any] | None:
    def reject(reason: str) -> None:
        if diagnostics is not None:
            diagnostics.append(reason)

    if len(circles) < 8:
        reject(f"Only {len(circles)} bubbles were found; at least 8 are required.")
        return None
    diameter = float(np.median(circles[:, 2]))
    circles = circles[
        (circles[:, 2] >= 0.7 * diameter) & (circles[:, 2] <= 1.4 * diameter)
    ]
    if len(circles) < 8:
        reject("Too few bubbles remain after removing size outliers.")
        return None
    diameter = float(np.median(circles[:, 2]))
    norm = _normalize(aligned)
    columns = _groups(circles[:, 0], 2.7 * diameter)
    rows = []
    for column_index, column in enumerate(columns):
        sub = circles[column]
        grid, missing = lattice(sub)
        if not grid or not grid[0]:
            reject(f"Column group {column_index + 1} has no valid rows.")
            return None
        total = len(grid) * len(grid[0])
        if missing > 0.1 * total:
            reject(
                f"{missing} bubbles were not detected in column group "
                f"{column_index + 1}."
            )
            return None
        for row_index, row in enumerate(grid):
            if not 2 <= len(row) <= 10:
                reject(
                    f"Column group {column_index + 1}, row group {row_index + 1} "
                    f"contains {len(row)} bubbles; expected 2 through 10."
                )
                return None
            rows.append(
                {
                    "col": column_index,
                    "row": row_index,
                    "bubbles": [
                        [
                            round(float(b[0]), 1),
                            round(float(b[1]), 1),
                            round(diameter, 1),
                        ]
                        for b in row
                    ],
                }
            )
    top = min(b[1] for r in rows for b in r["bubbles"]) - 1.6 * diameter
    bottom = max(b[1] for r in rows for b in r["bubbles"]) + 1.6 * diameter
    return {
        "canvas": [CANVAS_W, CANVAS_H],
        "diameter": round(diameter, 1),
        "grid_top": int(top),
        "grid_bottom": int(bottom),
        "ink_top": round(_ink(norm, 0, int(top)), 4),
        "ink_bottom": round(_ink(norm, int(bottom), CANVAS_H), 4),
        "questions": rows,
    }


def prepare_template_sheet(aligned: np.ndarray) -> np.ndarray:
    norm = _normalize(aligned)
    return (
        cv2.rotate(aligned, cv2.ROTATE_180)
        if _ink(norm, 0, 500) < _ink(norm, CANVAS_H - 500, CANVAS_H) * 0.5
        else aligned
    )


def read_marks(
    aligned: np.ndarray, template: dict[str, Any]
) -> tuple[list[list[float]], float]:
    groups = [question["bubbles"] for question in template["questions"]]
    return read_bubble_groups(aligned, groups, template["diameter"])


def read_bubble_groups(
    aligned: np.ndarray,
    groups: list[list[list[float]]],
    diameter: float,
) -> tuple[list[list[float]], float]:
    norm = _normalize(aligned)
    masks_by_diameter: dict[float, tuple[int, np.ndarray, np.ndarray, np.ndarray]] = {}

    def masks_for(
        bubble_diameter: float,
    ) -> tuple[int, np.ndarray, np.ndarray, np.ndarray]:
        key = round(bubble_diameter, 1)
        if key not in masks_by_diameter:
            diameter = key
            half = int(math.ceil(diameter * 0.95))
            yy, xx = np.mgrid[-half : half + 1, -half : half + 1]
            radius = np.sqrt(xx**2 + yy**2)
            masks_by_diameter[key] = (
                half,
                radius <= 0.35 * diameter,
                (radius >= 0.44 * diameter) & (radius <= 0.58 * diameter),
                (radius >= 0.75 * diameter) & (radius <= 0.95 * diameter),
            )
        return masks_by_diameter[key]

    values, fitting, total = [], 0, 0
    for group in groups:
        row = []
        for cx, cy, bubble_diameter in group:
            bubble_diameter = bubble_diameter or diameter
            half, inner, ring, around = masks_for(bubble_diameter)
            radius_shape = inner.shape
            x0, y0 = int(round(cx)) - half, int(round(cy)) - half
            roi = norm[y0 : y0 + radius_shape[0], x0 : x0 + radius_shape[1]]
            total += 1
            if x0 < 0 or y0 < 0 or roi.shape != radius_shape:
                row.append(0.0)
                continue
            dark = 1 - roi.astype(np.float32) / 255
            row.append(float(dark[inner].mean()))
            fitting += (dark[ring].mean() - dark[around].mean()) > 0.06
        values.append(row)
    return values, fitting / max(1, total)


def decode_marks(
    values: list[list[float]],
    *,
    mark_gap: float = 0.35,
    faint_gap: float = 0.10,
    relative: float = 0.6,
) -> tuple[list[list[int]], list[bool]]:
    flat = [value for row in values for value in row]
    baseline = float(np.median(flat)) if flat else 0.0
    selected, unclear = [], []
    for row in values:
        top = max(row) if row else 0.0
        chosen = [
            index
            for index, value in enumerate(row)
            if value >= baseline + mark_gap and value >= relative * top
        ]
        selected.append(chosen)
        unclear.append(
            any(
                value >= baseline + faint_gap and index not in chosen
                for index, value in enumerate(row)
            )
        )
    return selected, unclear


def question_order(template: dict[str, Any], numbering: str = "column") -> list[int]:
    rows = template["questions"]
    if numbering == "column":
        return sorted(range(len(rows)), key=lambda i: (rows[i]["col"], rows[i]["row"]))
    return sorted(range(len(rows)), key=lambda i: (rows[i]["row"], rows[i]["col"]))


def answers_by_number(
    values, template, numbering="column"
) -> dict[int, tuple[list[str], bool]]:
    order = question_order(template, numbering)
    selected, unclear = decode_marks([values[i] for i in order])
    return {
        n + 1: ([chr(65 + i) for i in sel], flag)
        for n, (sel, flag) in enumerate(zip(selected, unclear))
    }
