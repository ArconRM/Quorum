"""
Мультимодальные модели — учителя для распознавания текста на кропах и (VlmDetectorTeacher)
для обнаружения объектов: модель возвращает рамки текстом, в JSON.

Модели не живут в воркере: их держит OpenAI-совместимый сервер (llama-swap поверх llama.cpp),
который сам выгружает одну модель и подгружает другую по полю "model" в запросе. Это и есть
«одна модель в памяти за раз» для VLM — 16 ГБ не вмещают две модели 8–9B.

Модель не отдаёт вероятностей, поэтому confidence = 1 для прочитанного и 0 для отказа;
надёжность метки берётся из согласия ансамбля, а не из модели.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Iterator

from ..common import Box, box_from_xyxy, clean_vlm_answer, resolve_frame
from .base import FramePrediction, Teacher, TeacherError, confidence_of

log = logging.getLogger("quorum.worker.vlm")

BASE_URL = os.getenv("VLM_BASE_URL", "http://llm:8080/v1").rstrip("/")
TIMEOUT = float(os.getenv("VLM_TIMEOUT", "300"))
PARALLEL = int(os.getenv("VLM_PARALLEL", "2"))
REQUIRE_DIGITS = int(os.getenv("OCR_REQUIRE_DIGITS", "3"))

PROMPT = (
    "Read the text on this {subject}. Answer with the characters exactly as written, "
    "without spaces, punctuation or explanations. If the text is unreadable, answer: NONE."
)
MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp", ".bmp": "image/bmp"}


def _model_map() -> dict[str, str]:
    path = os.getenv("TEACHER_MAP_FILE")
    if not path:
        return {}
    return json.loads(Path(path).read_text(encoding="utf-8"))


class VlmTeacher(Teacher):
    def __init__(self, name: str) -> None:
        super().__init__(name)
        mapping = _model_map()
        self.model = mapping.get(name) or mapping.get(re.sub(r"-\d+$", "", name)) or re.sub(r"-\d+$", "", name)

    @property
    def model_key(self) -> str:
        return f"vlm:{self.model}"  # VRAM держит внешний сервер; слот воркера VLM не занимает

    def _ask(self, session, path: Path, prompt: str, *, image: bytes | None = None, mime: str | None = None,
             max_tokens: int = 32) -> str:
        data = image if image is not None else path.read_bytes()
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": f"data:{mime or MIME.get(path.suffix.lower(), 'image/jpeg')};"
                                                          f"base64,{base64.b64encode(data).decode()}"}},
                {"type": "text", "text": prompt},
            ]}],
            # Нулевая температура: разметка должна воспроизводиться, иначе повторный прогон даст другие метки.
            "temperature": 0.0,
            "max_tokens": max_tokens,
        }
        r = session.post(f"{BASE_URL}/chat/completions", json=payload, timeout=TIMEOUT)
        if r.status_code in (404, 400) and "model" in r.text.lower():
            raise TeacherError(f"Model {self.model!r} is not served at {BASE_URL}: {r.text[:200]}")
        r.raise_for_status()
        return r.json()["choices"][0]["message"].get("content") or ""

    def predict(self, frames, prompt) -> Iterator[FramePrediction]:
        import requests

        session = requests.Session()
        question = PROMPT.format(subject=(prompt or "license plate").strip())

        def one(item: tuple[str, str]) -> FramePrediction:
            frame_id, rel = item
            path = resolve_frame(rel)
            if not path.is_file():
                return FramePrediction(frame_id, error="file not found")
            try:
                raw = self._ask(session, path, question)
            except TeacherError:
                raise
            except Exception as e:  # таймаут на одном кадре — «не прочитал», а не падение прогона
                log.warning("%s failed on %s: %s", self.model, frame_id, e)
                return FramePrediction(frame_id, error=str(e))
            text = clean_vlm_answer(raw, REQUIRE_DIGITS)
            return FramePrediction(frame_id, text=text, confidence=1.0 if text else 0.0)

        try:
            session.get(f"{BASE_URL}/models", timeout=10).raise_for_status()
        except Exception as e:
            raise TeacherError(f"VLM server {BASE_URL} is unavailable: {e}") from e

        with ThreadPoolExecutor(max_workers=PARALLEL) as pool:
            yield from pool.map(one, frames)


# ---------------- VLM как детектор ----------------

DET_PROMPT = (
    "Find every {subject} in this image. Answer only with a JSON list, one item per object: "
    '[{{"bbox_2d": [x1, y1, x2, y2]}}], coordinates relative to the image on a 0-1000 scale. '
    "If there are none, answer []."
)
DET_MAX_TOKENS = int(os.getenv("VLM_DET_MAX_TOKENS", "512"))
# Сетка разрезания кадра: номер на уличной камере занимает доли процента кадра, а VLM сжимает картинку
# под свой энкодер. 2 — четыре куска с перекрытием, рамки переводятся обратно в координаты кадра.
DET_GRID = int(os.getenv("VLM_DET_GRID", "1"))
DET_OVERLAP = float(os.getenv("VLM_DET_OVERLAP", "0.15"))
# Шкала координат в ответе: auto — доли (≤1), 0–1000 (≤1000) или пиксели куска; можно задать явно: 1, 1000, px.
DET_SCALE = os.getenv("VLM_DET_SCALE", "auto")
DET_MAX_AREA = float(os.getenv("VLM_MAX_BOX_AREA", os.getenv("DETECTOR_MAX_BOX_AREA", "1.0")))
# Длинная сторона картинки, которая уходит модели: кадр 1920 px — это ~2000 визуальных токенов у Qwen3-VL,
# а контекст слота llama-server ограничен. Координаты в ответе относительные, так что уменьшение их не портит.
DET_MAX_SIDE = int(os.getenv("VLM_DET_MAX_SIDE", "1280"))

_NUMS = re.compile(r"-?\d+(?:\.\d+)?")
_ITEM = re.compile(r'"?(bbox_2d|box_2d|bbox|box)"?\s*:\s*\[([^\]]*)\]', re.I)
_LIST4 = re.compile(r"\[\s*(-?\d+(?:\.\d+)?\s*,\s*){3}-?\d+(?:\.\d+)?\s*\]")


def parse_vlm_boxes(raw: str, width: int, height: int, scale: str = "auto") -> list[Box]:
    """
    Ответ VLM → рамки в долях кадра (width × height — размер картинки, которую видела модель).
    Ключ "box_2d" — порядок [y1, x1, y2, x2] (так отвечают модели Google), остальные — [x1, y1, x2, y2].
    Модели добавляют пояснения и ```json```, поэтому числа ищутся регуляркой, а не json.loads всего ответа.
    """
    text = re.sub(r"<think>.*?</think>", " ", raw or "", flags=re.S | re.I)
    quads: list[tuple[str, list[float]]] = []
    for key, body in _ITEM.findall(text):
        nums = [float(n) for n in _NUMS.findall(body)]
        if len(nums) == 4:
            quads.append((key.lower(), nums))
    if not quads:  # просто списки из четырёх чисел без ключей
        quads = [("bbox_2d", [float(n) for n in _NUMS.findall(m.group(0))]) for m in _LIST4.finditer(text)]
    if not quads:
        return []
    top = max(max(q) for _, q in quads)
    s = scale if scale != "auto" else ("1" if top <= 1.0 else "1000" if top <= 1000 else "px")
    boxes = []
    for key, (a, b, c, d) in quads:
        x1, y1, x2, y2 = (b, a, d, c) if key == "box_2d" else (a, b, c, d)
        if s == "1":
            x1, x2, y1, y2 = x1 * width, x2 * width, y1 * height, y2 * height
        elif s == "1000":
            x1, x2, y1, y2 = x1 * width / 1000, x2 * width / 1000, y1 * height / 1000, y2 * height / 1000
        box = box_from_xyxy(x1, y1, x2, y2, width, height, 1.0)
        if box is not None:
            boxes.append(box)
    return boxes


def tiles(width: int, height: int, grid: int, overlap: float) -> list[tuple[int, int, int, int]]:
    """Прямоугольники (x1, y1, x2, y2) сетки grid × grid с перекрытием — номер на стыке не теряется."""
    if grid <= 1:
        return [(0, 0, width, height)]
    tw, th = width / grid, height / grid
    px, py = tw * overlap, th * overlap
    out = []
    for i in range(grid):
        for j in range(grid):
            out.append((int(max(0, j * tw - px)), int(max(0, i * th - py)),
                        int(min(width, (j + 1) * tw + px)), int(min(height, (i + 1) * th + py))))
    return out


def merge_boxes(boxes: list[Box], iou: float = 0.5) -> list[Box]:
    """Дубликаты с перекрытия соседних кусков: оставляем по одной рамке."""
    kept: list[Box] = []
    for b in sorted(boxes, key=lambda b: b.area, reverse=True):
        if all(b.iou(k) < iou for k in kept):
            kept.append(b)
    return kept


class VlmDetectorTeacher(VlmTeacher):
    """
    VLM как детектор: «vlm-<модель>» в реестре (вид OpenVocabDetector), модель — та же, что на llama-swap.
    Уверенности у рамок нет (score = 1): порог не откалибруешь, надёжность — только из согласия ансамбля.
    """

    def __init__(self, name: str) -> None:
        base = re.sub(r"^vlm[-_]", "", re.sub(r"-\d+$", "", name), flags=re.I)
        # «vlm-qwen3-vl-8b-g2» — та же модель, но кадр режется на сетку 2 × 2; у варианта свой кэш ответов.
        m = re.search(r"[-_]g(\d)$", base)
        self.grid = int(m.group(1)) if m else DET_GRID
        super().__init__(base[:m.start()] if m else base)
        self.name = name

    def _detect(self, session, path: Path, question: str) -> list[Box]:
        import io

        from PIL import Image

        with Image.open(path) as img:
            img = img.convert("RGB")
            width, height = img.size
            found: list[Box] = []
            for x1, y1, x2, y2 in tiles(width, height, self.grid, DET_OVERLAP):
                piece = img if (x1, y1, x2, y2) == (0, 0, width, height) else img.crop((x1, y1, x2, y2))
                if max(piece.size) > DET_MAX_SIDE:
                    k = DET_MAX_SIDE / max(piece.size)
                    piece = piece.resize((max(1, round(piece.width * k)), max(1, round(piece.height * k))))
                buf = io.BytesIO()
                piece.save(buf, format="JPEG", quality=95)
                raw = self._ask(session, path, question, image=buf.getvalue(), mime="image/jpeg",
                                max_tokens=DET_MAX_TOKENS)
                pw, ph = x2 - x1, y2 - y1
                # Рамки — в долях отправленной картинки (с учётом уменьшения), затем в координаты кадра.
                for b in parse_vlm_boxes(raw, piece.width, piece.height, DET_SCALE):
                    found.append(Box((x1 + b.x * pw) / width, (y1 + b.y * ph) / height,
                                     b.w * pw / width, b.h * ph / height, b.score))
        boxes = merge_boxes(found)
        return boxes if DET_MAX_AREA >= 1.0 else [b for b in boxes if b.area <= DET_MAX_AREA]

    def predict(self, frames, prompt) -> Iterator[FramePrediction]:
        import requests

        session = requests.Session()
        question = DET_PROMPT.format(subject=(prompt or "license plate").strip())

        def one(item: tuple[str, str]) -> FramePrediction:
            frame_id, rel = item
            path = resolve_frame(rel)
            if not path.is_file():
                return FramePrediction(frame_id, error="file not found")
            try:
                boxes = self._detect(session, path, question)
            except TeacherError:
                raise
            except Exception as e:  # таймаут или битый кадр — голос «ничего нет», прогон идёт дальше
                log.warning("%s failed on %s: %s", self.model, frame_id, e)
                return FramePrediction(frame_id, error=str(e))
            return FramePrediction(frame_id, boxes=boxes, confidence=confidence_of(boxes))

        try:
            session.get(f"{BASE_URL}/models", timeout=10).raise_for_status()
        except Exception as e:
            raise TeacherError(f"VLM server {BASE_URL} is unavailable: {e}") from e

        with ThreadPoolExecutor(max_workers=PARALLEL) as pool:
            yield from pool.map(one, frames)
