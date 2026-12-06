"""
Главный эксперимент: ученик (YOLOv8n) обучается на метках ансамбля при разных стратегиях валидации,
качество меряется на кадрах, которых он не видел. Отвечает на вопрос работы — какую долю ручного труда
можно убрать без заметной потери качества ученика.

  python -m experiments.student --out runs/camera_v1 \\
      --max-area mm-grounding-dino-large=0.03,llmdet-large=0.03,owlv2-large=0.03 \\
      --cycle "2025-11-09,2025-11-15>2025-11-16" \\
      --cycle "2025-11-09,2025-11-15,2025-11-16>2025-11-29,2025-11-30" \\
      --strategies none,auto@0.85,hybrid@0.7,hybrid@0.85,manual

Другие ученики-детекторы (experiments.tvdet): --student ssdlite, ssdlite640 (та же SSDlite на входе --imgsz),
ssdlite640a (плюс мелкие якоря) или fasterrcnn.

Распознавание текста (прогон experiments.run --task ocr) определяется по манифесту само: ученик — CRNN,
метрики — доля точно распознанных номеров и CER. Для набора без естественных групп (дней) кадры
делятся на случайные группы r1…rN флагом --random-groups N:

  python -m experiments.student --out runs/ocr_v2 --teachers qwen3-vl-8b,qwen3.5-9b,gemma-4-12b \
      --random-groups 3 --cycle "r1>r3" --cycle "r1,r2>r3"

Вход — каталог прогона experiments.run (manifest.jsonl + predictions/). Кадры делятся на группы:
по умолчанию группа — домен кадра (для набора с камеры это день съёмки), --group-regex достаёт группу
из имени файла. Цикл «A,B>C»: учимся на метках групп A и B, проверяем на группе C по эталону.

Стратегии (человека изображает эталон, как в experiments.evaluate):
  none      все метки консенсуса принимаются без проверки;
  auto@T    кадры с согласием ≥ T принимаются, остальные отбрасываются;
  hybrid@T  кадры с согласием ≥ T принимаются, остальные размечает человек;
  manual    все кадры размечает человек (верхняя граница).

Стратегии с заданным бюджетом человека p (доля накопленных кадров цикла; кадры, проверенные в прошлых
циклах, остаются проверенными, новые добираются до доли p) — для сравнения при равном ручном труде:
  random@p  человеку случайные кадры;
  agree@p   человеку кадры с наименьшим согласием учителей (hybrid с бюджетом вместо порога);
  conf@p    человеку кадры, где меньше всего уверен лучший учитель (--conf-teacher или лучший на калибровке);
  mix@p     человеку кадры с наименьшим произведением согласия и уверенности лучшего учителя;
  uncert@p  человеку кадры, где меньше всего уверен ученик прошлого цикла этой же стратегии
            (классическое активное обучение; в первом цикле — случайно; только YOLO).
  split@p:r смешанный бюджет: доля r новых кадров человеку — случайно, остальные — по наименьшему согласию
            (split@0.3:0.5 — 30% кадров, половина случайно, половина по согласию).
Без человека:
  single@<учитель>  метки одного учителя (дистилляция одной большой модели).

Пороги уверенности учителей нельзя подбирать по проверочным кадрам. Они либо задаются через --min-score,
либо подбираются на небольшой калибровочной выборке из обучающих групп первого цикла (--tune-frames):
это тоже ручная разметка, её объём печатается в сводке.

Результаты — <out>/<report>/: results.jsonl (кэш: прерванный запуск продолжается с места остановки),
results.csv, summary.md, cycles.png, tradeoff.png. Веса и наборы YOLO лежат в STUDENT_WORK_DIR
(по умолчанию /cache/quorum-student), в каталог прогона они не попадают.
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import random
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from quorum_worker.students import Sample, validation_split

from . import evaluate as ev
from .run import load_manifest, resolve_out

log = logging.getLogger("experiments.student")


# ---------------- стратегии и циклы ----------------

@dataclass(frozen=True)
class Strategy:
    name: str        # как в командной строке: none, auto@0.85, hybrid@0.7, manual, random@0.2, single@owlv2
    kind: str        # none | auto | hybrid | manual | random | agree | conf | mix | uncert | single
    threshold: float = 0.0   # порог согласия (auto, hybrid) или доля кадров человеку (бюджетные стратегии)
    teacher: str = ""        # single
    ratio: float = 0.0       # split: доля бюджета, выбираемая случайно


BUDGET_KINDS = ("random", "agree", "conf", "mix", "uncert", "split")


def parse_strategies(text: str) -> list[Strategy]:
    out = []
    for part in (p.strip() for p in text.split(",") if p.strip()):
        kind, _, value = part.partition("@")
        if kind in ("none", "manual") and not value:
            out.append(Strategy(part, kind))
        elif kind in ("auto", "hybrid") and value:
            out.append(Strategy(part, kind, float(value)))
        elif kind == "split" and value.count(":") == 1 and all(
                _is_share(x) for x in value.split(":")):
            share, ratio = (float(x) for x in value.split(":"))
            out.append(Strategy(part, kind, share, ratio=ratio))
        elif kind in BUDGET_KINDS and kind != "split" and _is_share(value):
            out.append(Strategy(part, kind, float(value)))
        elif kind == "single" and value:
            out.append(Strategy(part, kind, teacher=value))
        else:
            raise SystemExit(f"--strategies: не понял {part!r}; примеры: none, auto@0.85, hybrid@0.7, manual, "
                             f"random@0.2, agree@0.2, conf@0.2, mix@0.2, uncert@0.2, split@0.3:0.5, single@owlv2-large")
    return out


def _is_share(text: str) -> bool:
    try:
        return 0 <= float(text) <= 1
    except ValueError:
        return False


@dataclass(frozen=True)
class Cycle:
    index: int
    train: tuple[str, ...]
    test: tuple[str, ...]


def parse_cycles(specs: list[str]) -> list[Cycle]:
    cycles = []
    for i, spec in enumerate(specs, 1):
        left, sep, right = spec.partition(">")
        train = tuple(g.strip() for g in left.split(",") if g.strip())
        test = tuple(g.strip() for g in right.split(",") if g.strip())
        if not sep or not train or not test:
            raise SystemExit(f"--cycle: не понял {spec!r}; формат «обучающие,группы>проверочные,группы»")
        if set(train) & set(test):
            raise SystemExit(f"--cycle {spec!r}: группа одновременно в обучении и в проверке")
        cycles.append(Cycle(i, train, test))
    return cycles


def group_of(frame_id: str, domain: str, pattern: re.Pattern | None) -> str:
    """Группа кадра: домен или первая скобка регулярного выражения по имени файла (например, дата)."""
    if pattern is None:
        return domain
    m = pattern.search(frame_id)
    return m.group(1) if m else ""


def random_groups(frame_ids: list[str], n: int, seed: int) -> dict[str, str]:
    """Случайное разбиение на n равных групп r1…rn — для наборов без дней съёмки (кропы номеров)."""
    ids = sorted(frame_ids)
    random.Random(seed).shuffle(ids)
    return {fid: f"r{i % n + 1}" for i, fid in enumerate(ids)}


# Задача → ключ главной метрики и столбцы отчёта (подпись, ключ).
METRICS = {
    "detection": ("map50", [("mAP50", "map50"), ("mAP50-95", "map50_95"), ("P", "precision"), ("R", "recall")]),
    "ocr": ("accuracy", [("точность", "accuracy"), ("CER", "cer")]),
}


def stem_of(frame_id: str) -> str:
    """frame_id в экспериментах — относительный путь; для имени файла в наборе YOLO убираем каталоги."""
    return str(Path(frame_id).with_suffix("")).replace("/", "__").replace("\\", "__")


# ---------------- сборка обучающей выборки ----------------

@dataclass
class Assembled:
    samples: list[Sample]
    pool: int            # кадров в обучающих группах цикла
    human: int           # сколько из них размечено человеком
    dropped: int         # отброшено (Auto)
    label_accuracy: float  # доля кадров выборки с полностью верной меткой


def assemble(frames: list[dict], strategy: Strategy, human_ids: set[str] | None = None) -> Assembled:
    """frames — элементы evaluate()['frames']: item (эталон), consensus, correct, votes. Метка — рамки или текст.
    human_ids — кадры, отданные человеку бюджетной стратегией (select_budget)."""
    samples, human, dropped, right = [], 0, 0, 0
    for f in frames:
        item, consensus = f["item"], f["consensus"]
        confident = consensus.agreement >= strategy.threshold
        if strategy.kind in BUDGET_KINDS:
            to_human = item.frame_id in (human_ids or set())
        else:
            to_human = strategy.kind == "manual" or (strategy.kind == "hybrid" and not confident)
        if to_human:
            boxes, text, ok = item.boxes, item.text, True
            human += 1
        elif strategy.kind == "auto" and not confident:
            dropped += 1
            continue
        elif strategy.kind == "single":
            own = f.get("single", {})          # ответы учителя с его собственным порогом (если подобран)
            vote = own.get(strategy.teacher) or next((v for v in f["votes"] if v.teacher == strategy.teacher), None)
            if vote is None:
                raise SystemExit(f"single@{strategy.teacher}: нет такого учителя; есть {[v.teacher for v in f['votes']]}")
            boxes, text = vote.boxes, vote.text or ""
            ok = (ev.match(boxes, item.boxes)[1:] == (0, 0)) if item.boxes or boxes else text == item.text
        else:
            boxes, text, ok = consensus.boxes, consensus.text or "", f["correct"]
        right += ok
        samples.append(Sample(stem_of(item.frame_id), item.path, list(boxes), text))
    return Assembled(samples, len(frames), human, dropped, round(right / max(len(samples), 1), 4))


def _tiebreak(seed: int, frame_id: str) -> float:
    """Детерминированное случайное число кадра: одинаковое между циклами и запусками."""
    return random.Random(f"{seed}:{frame_id}").random()


def select_budget(pool: list[dict], share: float, scores: dict[str, float], already: set[str], seed: int,
                  random_ratio: float = 0.0) -> set[str]:
    """Кадры человеку: проверенные раньше остаются, новые добираются по возрастанию score до доли share пула.
    random_ratio — доля новых кадров, которые выбираются случайно (смешанный бюджет split@p:r)."""
    ids = {f["item"].frame_id for f in pool}
    chosen = set(already & ids)
    need = max(round(share * len(pool)) - len(chosen), 0)
    n_random = round(need * random_ratio)
    by_score = sorted((fid for fid in ids - chosen), key=lambda fid: (scores.get(fid, 0.0), _tiebreak(seed, fid)))
    chosen |= set(by_score[:need - n_random])
    # Отдельная «соль»: иначе случайная часть совпадала бы с порядком random@p и равных по согласию кадров.
    by_chance = sorted((fid for fid in ids - chosen), key=lambda fid: _tiebreak(seed, "split:" + fid))
    return chosen | set(by_chance[:n_random])


def frame_scores(kind: str, pool: list[dict], certainty: dict[str, float] | None = None) -> dict[str, float]:
    """Чем меньше score, тем раньше кадр уходит человеку."""
    if kind == "random":
        return {}
    if kind in ("agree", "split"):
        return {f["item"].frame_id: f["consensus"].agreement for f in pool}
    if kind == "conf":
        return {f["item"].frame_id: f["teacher_conf"] for f in pool}
    if kind == "mix":
        return {f["item"].frame_id: f["consensus"].agreement * f["teacher_conf"] for f in pool}
    if kind == "uncert":
        return certainty or {}
    raise ValueError(kind)


def teacher_confidence(out: Path, teacher: str, min_scores: dict[str, float], max_area: dict[str, float]) -> dict[str, float]:
    """Уверенность одного учителя в кадре. Детекция: минимальный score принятых рамок; если рамок нет —
    1 − максимальный score отброшенных порогом. Текст: уверенность из ответа, отказ — 0."""
    preds = ev.load_predictions(out)
    if teacher not in preds:
        raise SystemExit(f"--conf-teacher: нет предсказаний {teacher!r}; есть {sorted(preds)}")
    preds = {teacher: preds[teacher]}
    ev.apply_max_area(preds, max_area)
    threshold = min_scores.get(teacher, 0.0)
    conf = {}
    for fid, row in preds[teacher].items():
        boxes = ev.boxes_of(row)
        if row.get("text") is not None and not boxes:
            conf[fid] = float(row.get("confidence") or 0.0) if row.get("text") else 0.0
            continue
        kept = [b.score for b in boxes if b.score >= threshold]
        conf[fid] = min(kept) if kept else 1.0 - max((b.score for b in boxes), default=0.0)
    return conf


def best_teacher(frames: list[dict], ids: set[str]) -> str:
    """Учитель с наибольшей долей полностью верных кадров на калибровочной выборке."""
    score: dict[str, int] = {}
    for f in frames:
        if f["item"].frame_id not in ids:
            continue
        for v in f["votes"]:
            score[v.teacher] = score.get(v.teacher, 0) + (ev.match(v.boxes, f["item"].boxes)[1:] == (0, 0))
    return max(sorted(score), key=lambda t: score[t])


# ---------------- обучение и оценка (Ultralytics) ----------------

def work_root(run_name: str) -> Path:
    base = os.getenv("STUDENT_WORK_DIR") or ("/cache/quorum-student" if Path("/cache").is_dir()
                                              else str(Path(tempfile.gettempdir()) / "quorum-student"))
    return Path(base) / run_name


def train_yolo(job_dir: Path, samples: list[Sample], start: str, epochs: int, imgsz: int, seed: int) -> str:
    """Обучает ученика и возвращает путь к лучшим весам. Лучшая эпоха выбирается по части тех же меток."""
    from ultralytics import YOLO
    from quorum_worker import vram
    from quorum_worker.students import yolo

    vram.slot.release()
    train_set, val_set = validation_split(samples)
    data = yolo.write_dataset(job_dir / "dataset", {"train": train_set, "val": val_set})
    model = YOLO(start)
    model.train(data=str(data), epochs=epochs, imgsz=imgsz, batch=min(yolo.BATCH, max(2, len(train_set))),
                device=yolo._device(), workers=yolo.WORKERS, project=str(job_dir), name="run", exist_ok=True,
                plots=False, verbose=False, amp=vram.device() == "cuda", seed=seed)
    trainer = model.trainer
    return str(trainer.best if Path(trainer.best).is_file() else trainer.last)


def eval_yolo(job_dir: Path, weights: str, samples: list[Sample], imgsz: int) -> dict:
    from ultralytics import YOLO
    from quorum_worker.students import yolo

    data = yolo.write_dataset(job_dir / "test", {"val": samples})
    m = YOLO(weights).val(data=str(data), split="val", imgsz=imgsz, batch=yolo.BATCH, device=yolo._device(),
                          workers=0, plots=False, verbose=False, project=str(job_dir), name="metrics", exist_ok=True)
    return {"map50": round(float(m.box.map50), 4), "map50_95": round(float(m.box.map), 4),
            "precision": round(float(m.box.mp), 4), "recall": round(float(m.box.mr), 4)}


def certainty_yolo(weights: str, samples: list[Sample], imgsz: int) -> dict[str, float]:
    """Уверенность ученика в кадре: 1 − максимальная неуверенность рамки (1 − |2c − 1|, рамки с c ≥ 0,05).
    Кадр без рамок — 1 (ученик уверен, что номеров нет)."""
    from ultralytics import YOLO
    from quorum_worker.students import yolo

    model = YOLO(weights)
    out = {}
    for s in samples:
        r = next(iter(model.predict(s.path, conf=0.05, imgsz=imgsz, device=yolo._device(), verbose=False)))
        cs = [float(c) for c in r.boxes.conf.tolist()] if r.boxes is not None else []
        out[s.frame_id] = 1.0 - max((1 - abs(2 * c - 1) for c in cs), default=0.0)
    return out


def train_crnn(job_dir: Path, samples: list[Sample], start: str, epochs: int, imgsz: int, seed: int) -> str:
    """CRNN с нуля (или с весов start). Лучшая эпоха выбирается по части тех же меток, как у YOLO."""
    import torch
    from quorum_worker.students import crnn

    random.seed(seed)
    torch.manual_seed(seed)
    job_dir.mkdir(parents=True, exist_ok=True)
    artifact = job_dir / "crnn.pt"
    previous = os.environ.pop("CRNN_PRETRAINED", None)   # ученик стартует только с явно заданных весов
    try:
        for event in crnn.train(samples, epochs, start, artifact):
            if hasattr(event, "loss"):
                log.info("CRNN epoch %d/%d, loss %.4f", event.epoch, event.epochs, event.loss)
    finally:
        if previous is not None:
            os.environ["CRNN_PRETRAINED"] = previous
    return str(artifact)


def eval_crnn(job_dir: Path, weights: str, samples: list[Sample], imgsz: int) -> dict:
    """Доля точно распознанных номеров и CER по эталону."""
    import torch
    from quorum_worker import vram
    from quorum_worker.students import crnn

    device = vram.device()
    model = crnn._load(weights, device)
    model.eval()
    hit = total = 0
    edits = chars = 0
    with torch.inference_mode():
        for images, _, _, texts in crnn._batches(samples, augment=False, shuffle=False):
            for pred, truth in zip(crnn.decode(model(images.to(device))), texts):
                hit += pred == truth
                total += 1
                edits += _levenshtein(pred, truth)
                chars += len(truth)
    return {"accuracy": round(hit / max(total, 1), 4), "cer": round(edits / max(chars, 1), 4)}


def _levenshtein(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


# ---------------- эксперимент ----------------

def run_experiment(frames: list[dict], groups: dict[str, str], cycles: list[Cycle], strategies: list[Strategy],
                   results_file: Path, work: Path, epochs: int, imgsz: int, seed: int, init: str, base: str,
                   train_fn: Callable = train_yolo, eval_fn: Callable = eval_yolo, task: str = "detection",
                   fraction: float = 1.0, certainty_fn: Callable | None = certainty_yolo) -> list[dict]:
    """Все пары (цикл, стратегия). Готовые строки берутся из results.jsonl — запуск можно прерывать.
    Выбор кадров бюджетных стратегий детерминирован, поэтому при продолжении он восстанавливается заново."""
    done = {}
    if results_file.is_file():
        for line in results_file.read_text(encoding="utf-8").splitlines():
            if line:
                row = json.loads(line)
                done[(row["cycle"], row["strategy"])] = row
    by_group: dict[str, list[dict]] = {}
    for f in frames:
        by_group.setdefault(groups[f["item"].frame_id], []).append(f)
    for c in cycles:
        for g in c.train + c.test:
            if g not in by_group:
                raise SystemExit(f"Цикл {c.index}: нет кадров группы {g!r}; есть {sorted(by_group)}")

    rows = []
    checked: dict[str, set[str]] = {}   # бюджетная стратегия → кадры, уже проверенные человеком
    for c in cycles:
        pool = [f for g in c.train for f in by_group[g]]
        if fraction < 1.0:
            # Кривая обучения: та же случайная доля накопленных кадров для всех стратегий цикла.
            pool = sorted(pool, key=lambda f: f["item"].frame_id)
            random.Random(seed).shuffle(pool)
            pool = pool[:max(1, round(len(pool) * fraction))]
        test = [Sample(stem_of(f["item"].frame_id), f["item"].path, list(f["item"].boxes), f["item"].text)
                for g in c.test for f in by_group[g]]
        for s in strategies:
            human_ids = None
            if s.kind in BUDGET_KINDS:
                saved = done.get((c.index, s.name), {}).get("human_ids")
                if saved is not None:     # uncert: выбор зависел от весов ученика и сохранён в строке
                    human_ids = set(saved)
                else:
                    certainty = None
                    previous = work / f"c{c.index - 1}_{re.sub(r'[^0-9a-zA-Z]+', '_', s.name)}" / "best.pt"
                    if s.kind == "uncert" and previous.is_file() and certainty_fn is not None:
                        fresh = [f for f in pool if f["item"].frame_id not in checked.get(s.name, set())]
                        by_stem = certainty_fn(str(previous), [Sample(stem_of(f["item"].frame_id), f["item"].path, [], "")
                                                               for f in fresh], imgsz)
                        certainty = {f["item"].frame_id: by_stem[stem_of(f["item"].frame_id)] for f in fresh}
                    elif s.kind == "uncert" and c.index > 1:
                        log.warning("Cycle %d, %s: нет весов прошлого цикла (%s) — кадры выбираются случайно",
                                    c.index, s.name, previous)
                    human_ids = select_budget(pool, s.threshold, frame_scores(s.kind, pool, certainty),
                                              checked.get(s.name, set()), seed, s.ratio)
                checked[s.name] = human_ids
            if (c.index, s.name) in done:
                rows.append(done[(c.index, s.name)])
                continue
            a = assemble(pool, s, human_ids)
            row = {"cycle": c.index, "strategy": s.name, "train_groups": "+".join(c.train),
                   "test_groups": "+".join(c.test), "pool_frames": a.pool, "train_frames": len(a.samples),
                   "human_frames": a.human, "human_fraction": round(a.human / max(a.pool, 1), 4),
                   "dropped_frames": a.dropped, "label_accuracy": a.label_accuracy, "test_frames": len(test)}
            if s.kind == "uncert":   # выбор зависит от весов ученика — сохраняем, чтобы продолжение не пересчитывало
                row["human_ids"] = sorted(human_ids)
            job = work / f"c{c.index}_{re.sub(r'[^0-9a-zA-Z]+', '_', s.name)}"
            key, columns = METRICS[task]
            if not any(x.boxes or x.text for x in a.samples):
                # Ни одной принятой метки с объектом — учить нечему, ученик остаётся необученным.
                row |= {k: 0.0 for _, k in columns} | {"note": "нет меток с объектами"}
            else:
                previous = work / f"c{c.index - 1}_{re.sub(r'[^0-9a-zA-Z]+', '_', s.name)}" / "best.pt"
                start = str(previous) if init == "previous" and previous.is_file() else base
                log.info("Cycle %d, %s: %d frames (%d human, %d dropped), from %s", c.index, s.name,
                         len(a.samples), a.human, a.dropped, start)
                weights = train_fn(job, a.samples, start, epochs, imgsz, seed)
                job.mkdir(parents=True, exist_ok=True)
                if Path(weights).is_file() and Path(weights) != job / "best.pt":
                    (job / "best.pt").write_bytes(Path(weights).read_bytes())
                row |= eval_fn(job, weights, test, imgsz)
            log.info("Cycle %d, %s: %s %.4f", c.index, s.name, key, row[key])
            with results_file.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
            rows.append(row)
    return rows


# ---------------- отчёт ----------------

def write_report(rows: list[dict], report: Path, header: list[str], task: str = "detection") -> None:
    key, columns = METRICS[task]
    label = dict((k, name) for name, k in columns)[key]
    keys = list(dict.fromkeys(k for r in rows for k in r))
    with (report / "results.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        w.writerows(rows)

    cycles = sorted({r["cycle"] for r in rows})
    strategies = list(dict.fromkeys(r["strategy"] for r in rows))
    cell = {(r["cycle"], r["strategy"]): r for r in rows}
    text = ["# Ученик на метках ансамбля", "", *header, "", f"## {label} ученика на проверочных группах", "",
            "| стратегия | " + " | ".join(f"цикл {c}" for c in cycles) + " | среднее |",
            "|---|" + "---|" * (len(cycles) + 1)]
    for s in strategies:
        values = [cell[(c, s)][key] for c in cycles if (c, s) in cell]
        text.append(f"| {s} | " + " | ".join(f"{cell[(c, s)][key]:.3f}" if (c, s) in cell else "" for c in cycles)
                    + f" | {sum(values) / max(len(values), 1):.3f} |")
    text += ["", "## Ручной труд и чистота меток (нарастающим итогом по обучающим группам цикла)", "",
             "| цикл | стратегия | кадров в обучении | человеку | доля человеку | отброшено | меток верно | "
             + " | ".join(name for name, _ in columns) + " |",
             "|---|---|---|---|---|---|---|" + "---|" * len(columns)]
    for r in rows:
        text.append(f"| {r['cycle']} | {r['strategy']} | {r['train_frames']} | {r['human_frames']} | "
                    f"{r['human_fraction']:.1%} | {r['dropped_frames']} | {r['label_accuracy']:.1%} | "
                    + " | ".join(f"{r.get(k, 0.0):.3f}" for _, k in columns) + " |")
    text += ["", "Циклы:", ""] + [f"- цикл {c}: обучение на {cell[(c, strategies[0])]['train_groups']}, "
                                   f"проверка на {cell[(c, strategies[0])]['test_groups']} "
                                   f"({cell[(c, strategies[0])]['test_frames']} кадров)"
                                   for c in cycles if (c, strategies[0]) in cell]
    (report / "summary.md").write_text("\n".join(text) + "\n", encoding="utf-8")

    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        print("! matplotlib не установлен — графики пропущены")
        return
    fig, ax = plt.subplots(figsize=(8, 4.5))
    for s in strategies:
        pts = [(c, cell[(c, s)][key]) for c in cycles if (c, s) in cell]
        ax.plot([p[0] for p in pts], [p[1] for p in pts], "o-", label=s)
    ax.set_xticks(cycles)
    ax.set_xlabel("Цикл адаптации")
    ax.set_ylabel(f"{label} ученика на новых кадрах")
    ax.set_title("Качество ученика по циклам")
    ax.grid(alpha=0.3)
    ax.legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(report / "cycles.png", dpi=150)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(7, 4.5))
    for s in strategies:
        mine = [cell[(c, s)] for c in cycles if (c, s) in cell]
        x = sum(r["human_fraction"] for r in mine) / len(mine)
        y = sum(r[key] for r in mine) / len(mine)
        ax.plot([x], [y], "o", markersize=9)
        ax.annotate(s, (x, y), textcoords="offset points", xytext=(6, 5), fontsize=8)
    ax.set_xlabel("Доля кадров, размеченных человеком (среднее по циклам)")
    ax.set_ylabel(f"{label} ученика (среднее по циклам)")
    ax.set_xlim(-0.03, 1.05)
    ax.set_title("Ручной труд ↔ качество ученика")
    ax.grid(alpha=0.3)
    fig.tight_layout()
    fig.savefig(report / "tradeoff.png", dpi=150)
    plt.close(fig)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, required=True, help="каталог прогона experiments.run")
    ap.add_argument("--cycle", action="append", default=[], help="«обучающие,группы>проверочные,группы»; можно несколько раз")
    ap.add_argument("--strategies", default="none,auto@0.85,hybrid@0.7,hybrid@0.85,manual")
    ap.add_argument("--group-regex", default="", help="регулярное выражение с одной скобкой: группа из имени файла вместо домена")
    ap.add_argument("--random-groups", type=int, default=0, help="N: случайные группы r1…rN вместо доменов (seed — --seed)")
    ap.add_argument("--teachers", default="", help="только эти учителя, через запятую")
    ap.add_argument("--weights", default="", help="имя=вес через запятую")
    ap.add_argument("--min-score", default="", help="имя=порог через запятую; учителя без порога подбираются (--tune-frames)")
    ap.add_argument("--max-area", default="", help="имя=доля кадра через запятую")
    ap.add_argument("--tune-frames", type=int, default=200,
                    help="размер калибровочной выборки из обучающих групп первого цикла для подбора порогов; 0 — не подбирать")
    ap.add_argument("--epochs", type=int, help="по умолчанию 30 для YOLO и SSDlite, 12 для Faster R-CNN, 100 для CRNN")
    ap.add_argument("--imgsz", type=int, default=int(os.getenv("YOLO_IMGSZ", "640")))
    ap.add_argument("--student", choices=["yolo", "ssdlite", "ssdlite640", "ssdlite640a", "fasterrcnn"], default="yolo",
                    help="ученик-детектор: yolo (Ultralytics, веса --base), ssdlite или fasterrcnn (torchvision, веса COCO)")
    ap.add_argument("--base", help="веса необученного ученика; по умолчанию yolov8n.pt для детекции, "
                                   "для OCR — CRNN со случайными весами")
    ap.add_argument("--init", choices=["fresh", "previous"], default="fresh",
                    help="fresh — каждый цикл учим с --base на всех накопленных метках; previous — дообучаем веса прошлого цикла")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--fraction", type=float, default=1.0,
                    help="доля накопленных кадров цикла для обучения (кривая обучения), выборка зависит от --seed")
    ap.add_argument("--conf-teacher", default="",
                    help="учитель для стратегий conf@p и mix@p; по умолчанию лучший на калибровочной выборке")
    ap.add_argument("--report", default="student", help="имя каталога отчёта внутри --out")
    ap.add_argument("--groups", action="store_true", help="только показать группы и число кадров в них")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parse = lambda text: {k.strip(): float(v) for k, v in (p.split("=") for p in text.split(",") if "=" in p)}
    out = resolve_out(args.out)

    pattern = re.compile(args.group_regex) if args.group_regex else None
    items = load_manifest(out)
    task = "ocr" if any(i.text for i in items) and not any(i.boxes for i in items) else "detection"
    if args.random_groups > 0:
        groups = random_groups([i.frame_id for i in items], args.random_groups, args.seed)
    else:
        groups = {i.frame_id: group_of(i.frame_id, i.domain, pattern) for i in items}
    epochs = args.epochs or (100 if task == "ocr" else 12 if args.student == "fasterrcnn" else 30)
    base = args.base if args.base is not None else ("" if task == "ocr" else "yolov8n.pt")
    if args.groups or not args.cycle:
        counts: dict[str, list[int]] = {}
        for i in items:
            c = counts.setdefault(groups[i.frame_id], [0, 0])
            c[0] += 1
            c[1] += bool(i.boxes or i.text)
        print("Группы (кадров всего / с объектами):")
        for g in sorted(counts):
            print(f"  {g or '<без группы>'}: {counts[g][0]} / {counts[g][1]}")
        if not args.cycle:
            print("Задай циклы: --cycle «обучающие,группы>проверочные,группы»")
        return

    cycles = parse_cycles(args.cycle)
    strategies = parse_strategies(args.strategies)
    only = [t.strip() for t in args.teachers.split(",") if t.strip()]
    weights, min_scores, max_area = parse(args.weights), parse(args.min_score), parse(args.max_area)

    header = []
    calibration: set[str] = set()
    if args.tune_frames > 0 and task == "detection":   # у VLM нет порога уверенности — подбирать нечего
        candidates = sorted(i.frame_id for i in items if groups[i.frame_id] in cycles[0].train)
        random.Random(args.seed).shuffle(candidates)
        calibration = set(candidates[:args.tune_frames])
        min_scores, accuracy = ev.tune_min_scores(out, weights, min_scores, only, max_area, calibration)
        header.append(f"Калибровка порогов учителей: {len(calibration)} кадров из групп {'+'.join(cycles[0].train)}, "
                      f"размеченных человеком (кадров верно на калибровке: {accuracy:.4f}).")
    header.append(f"Пороги уверенности учителей: {min_scores or 'как при прогоне'}; "
                  f"максимальная площадь рамки: {max_area or 'без ограничения'}; веса: {weights or 'равные'}.")
    if task == "detection" and args.student != "yolo":
        student = {"ssdlite": "SSDlite320-MobileNetV3 (COCO)",
                   "ssdlite640": f"SSDlite-MobileNetV3 {args.imgsz}×{args.imgsz} (COCO)",
                   "ssdlite640a": f"SSDlite-MobileNetV3 {args.imgsz}×{args.imgsz}, мелкие якоря (COCO)",
                   "fasterrcnn": "Faster R-CNN MobileNetV3-FPN (COCO)"}[args.student]
        base = ""
    else:
        student = (base or "yolov8n.pt") if task == "detection" else f"CRNN ({base or 'случайные веса'})"
    if args.fraction < 1.0:
        header.append(f"Кривая обучения: в каждом цикле берётся {args.fraction:.0%} накопленных кадров (случайно).")
    header.append(f"Ученик: {student}, эпох {epochs}, размер входа {args.imgsz if task == 'detection' else '32×128'}, "
                  f"{'каждый цикл с нуля на накопленных метках' if args.init == 'fresh' else 'дообучение весов прошлого цикла'}.")
    for line in header:
        log.info(line)

    result = ev.evaluate(out, weights, min_scores, only, max_area)
    if any(s.kind in ("conf", "mix") for s in strategies):
        teacher = args.conf_teacher or (best_teacher(result["frames"], calibration) if calibration else "")
        if not teacher:
            raise SystemExit("conf@p и mix@p: задай --conf-teacher (калибровочной выборки нет)")
        conf = teacher_confidence(out, teacher, min_scores, max_area)
        for f in result["frames"]:
            f["teacher_conf"] = conf.get(f["item"].frame_id, 0.0)
        header.append(f"Уверенность для conf@p и mix@p: {teacher}"
                      f"{'' if args.conf_teacher else ' (лучший учитель на калибровочной выборке)'}.")
    singles = sorted({s.teacher for s in strategies if s.kind == "single"})
    if singles and calibration:
        # Одному учителю нужен свой порог: подобранный для тройки рассчитан на то, что ошибки отсеет голосование.
        own = {}
        for t in singles:
            th, acc = ev.tune_min_scores(out, weights, {}, [t], max_area, calibration)
            own[t] = th[t]
            single_frames = ev.evaluate(out, weights, th, [t], max_area)["frames"]
            for f, sf in zip(result["frames"], single_frames, strict=True):
                assert f["item"].frame_id == sf["item"].frame_id
                f.setdefault("single", {})[t] = sf["votes"][0]
        header.append(f"Пороги учителей для single@: {own} (подобраны для каждого отдельно на той же калибровке).")
    if any(s.kind == "uncert" for s in strategies) and (task != "detection" or args.student != "yolo"):
        raise SystemExit("uncert@p сейчас только для YOLO")
    if any(s.kind in BUDGET_KINDS for s in strategies):
        header.append("Бюджетные стратегии: доля кадров человеку задана, проверенные кадры прошлых циклов остаются проверенными.")
    report = out / args.report
    report.mkdir(exist_ok=True)
    (report / "config.json").write_text(json.dumps(vars(args) | {"out": str(out), "min_score_used": min_scores,
                                                                  "task": task, "epochs_used": epochs, "base_used": base},
                                                   ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    if task == "ocr":
        fns = {"train_fn": train_crnn, "eval_fn": eval_crnn}
    elif args.student != "yolo":
        from functools import partial
        from . import tvdet
        fns = {"train_fn": partial(tvdet.train, args.student),
               "eval_fn": lambda job, weights, samples, imgsz: tvdet.evaluate(args.student, weights, samples, imgsz)}
    else:
        fns = {}
    rows = run_experiment(result["frames"], groups, cycles, strategies, report / "results.jsonl",
                          work_root(out.name + "_" + args.report), epochs, args.imgsz, args.seed, args.init, base,
                          task=task, fraction=args.fraction, **fns)
    write_report(rows, report, header, task)
    print((report / "summary.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    main()
