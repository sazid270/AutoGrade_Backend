import json
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import cv2
import numpy as np
from django.conf import settings
from PIL import Image, ImageOps, UnidentifiedImageError

from app.services.ai_provider import (
    AIProviderError,
    array_content,
    image_content,
    output_text,
    request_ai_provider,
    validate_sheet_image,
)
from app.utils.options import BENGALI_DIGITS, normalize_option_label
from filesystem.models.models import ImageModel

ANSWER_VIEWS = ("original", "lighting_corrected", "pen_only")
PRIMARY_VIEWS = ("original", "lighting_corrected")
EXTRA_VIEW = "pen_only"

PROMPT = (
    "Read the whole page and transcribe every answer-key entry you can see. "
    "The layout may be lines, columns, a table, free-form writing, or any mixture. "
    'Entries may look like "1-ক", "1) A", or "১→ক", and explanations may appear '
    "beside an answer. Do not assume one entry per line or any fixed layout. "
    "Read each question number and its option separately. Do not infer an "
    "answer or a number from sequences or explanations. You may compare "
    "handwritten shapes with other entries on the page: the same person draws "
    "each option letter the same way every time, so give identical-looking "
    "shapes the same label, and use this to tell look-alike letters such as "
    "খ and ঘ apart. Use the visible "
    'glyphs only. Write "?" for an unclear question-number or option glyph. '
    "Transcribe every visible entry, including repeated question numbers. "
    "Return only a strict JSON list. Each item must have a "
    '"question_number" field (integer or "?" when unclear) and an "option" '
    'field (one visible option label or "?" when unclear). Do not add '
    "explanations or other fields."
)


def _read_image_views(image: ImageModel) -> dict[str, dict[str, Any]]:
    try:
        with image.image.open("rb") as source:
            with Image.open(source) as opened:
                opened = ImageOps.exif_transpose(opened).convert("RGB")
                opened.thumbnail((2400, 2400))
                pixels = np.asarray(opened, dtype=np.uint8)
    except (OSError, ValueError, UnidentifiedImageError) as exc:
        raise AIProviderError(
            "The uploaded image could not be read.", status_code=400
        ) from exc

    gray = cv2.cvtColor(pixels, cv2.COLOR_RGB2GRAY)
    sigma = max(15.0, min(gray.shape) / 20)
    background = cv2.GaussianBlur(gray, (0, 0), sigmaX=sigma)
    background_level = float(np.median(background))
    corrected = np.clip(
        gray.astype(np.float32)
        * background_level
        / np.maximum(background.astype(np.float32), 1),
        0,
        255,
    ).astype(np.uint8)
    block_size = min(51, min(gray.shape) // 2 * 2 - 1)
    if block_size < 3:
        pen_only = cv2.threshold(
            corrected, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU
        )[1]
    else:
        pen_only = cv2.adaptiveThreshold(
            corrected,
            255,
            cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
            cv2.THRESH_BINARY,
            block_size,
            10,
        )

    return {
        "original": image_content(image, max_edge=2400),
        "lighting_corrected": array_content(corrected, quality=92),
        "pen_only": array_content(pen_only, quality=100),
    }


def _parse_answer_list(text: str) -> list[dict[str, Any]]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(
            r"^```(?:json)?\s*|\s*```$",
            "",
            cleaned,
            flags=re.IGNORECASE,
        )
    try:
        payload = json.loads(cleaned)
    except ValueError as exc:
        raise AIProviderError("The AI provider returned invalid answer JSON.") from exc
    if not isinstance(payload, list) or not all(
        isinstance(entry, dict) for entry in payload
    ):
        raise AIProviderError("The AI response must be a JSON list of answer entries.")
    return payload


def _parse_question_number(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if not isinstance(value, str):
        return None
    value = value.strip().translate(BENGALI_DIGITS)
    match = re.fullmatch(r"([0-9]+)\s*[).:\-]?", value)
    return int(match.group(1)) if match else None


def _merge_answer_reads(
    reads: list[tuple[str, list[dict[str, Any]]]],
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    grouped: dict[int, dict[str, list[dict[str, Any]]]] = {}
    unmatched: list[dict[str, str]] = []
    for view_name, entries in reads:
        for entry in entries:
            number_value = entry.get("question_number")
            option_value = entry.get("option")
            number = _parse_question_number(number_value)
            option = option_value.strip() if isinstance(option_value, str) else "?"
            if number is None:
                unmatched.append(
                    {
                        "view": view_name,
                        "question_number": str(number_value or "?"),
                        "option": option or "?",
                    }
                )
                continue
            grouped.setdefault(number, {}).setdefault(view_name, []).append(
                {"question_number": number, "option": option or "?"}
            )

    merged = []
    for number, readings_by_view in sorted(grouped.items()):
        candidates = [
            {
                "view": view_name,
                "question_number": number,
                "option": entry["option"],
            }
            for view_name in ANSWER_VIEWS
            for entry in readings_by_view.get(view_name, [])
        ]
        reasons = []
        if any(len(readings_by_view.get(view, [])) > 1 for view in ANSWER_VIEWS):
            reasons.append("duplicate_entry")
        present_views = [view for view in ANSWER_VIEWS if readings_by_view.get(view)]
        if len(present_views) == 1:
            reasons.append("seen_in_only_one_read")
        normalized = [
            normalize_option_label(readings_by_view[view][0]["option"], for_answer=True)
            for view in present_views
            if len(readings_by_view.get(view, [])) == 1
        ]
        if any(option is None for option in normalized):
            reasons.append("unclear_option")
        if len(set(normalized)) > 1:
            reasons.append("disagreement")
        confident = (
            not reasons
            and len(normalized) == len(present_views)
            and len(present_views) >= 2
            and normalized[0] is not None
        )
        merged.append(
            {
                "question_number": number,
                "correct_options": [normalized[0]] if confident else [],
                "needs_review": not confident,
                "review_candidates": candidates,
                "review_reasons": reasons,
            }
        )
    return merged, unmatched


def extract_answers_from_image(image: ImageModel) -> dict[str, Any]:
    validate_sheet_image(image)
    views = _read_image_views(image)

    def read_view(view_name: str) -> tuple[str, list[dict[str, Any]]]:
        response_data = request_ai_provider(
            [
                {"type": "text", "text": f"{PROMPT}\nImage view: {view_name}."},
                views[view_name],
            ]
        )
        return view_name, _parse_answer_list(output_text(response_data))

    def read_views(names: tuple[str, ...]) -> list[tuple[str, list[dict[str, Any]]]]:
        workers = max(1, min(len(names), settings.COARENA_MAX_CONCURRENCY))
        with ThreadPoolExecutor(max_workers=workers) as executor:
            return list(executor.map(read_view, names))

    reads = read_views(PRIMARY_VIEWS)
    answers, unmatched = _merge_answer_reads(reads)
    if not answers or any(
        "seen_in_only_one_read" in answer["review_reasons"] for answer in answers
    ):
        reads += read_views((EXTRA_VIEW,))
        answers, unmatched = _merge_answer_reads(reads)
    if not answers and not unmatched:
        raise AIProviderError(
            "No answer entries could be read. Upload a clear, upright, complete photo.",
            status_code=422,
        )
    return {"answers": answers, "unmatched_entries": unmatched}
