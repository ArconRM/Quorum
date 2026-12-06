import json
from pathlib import Path

import pytest

from experiments.datasets import load_coco
from experiments.evaluate import SCORE_GRID, evaluate, split_holdout, tune_min_scores
from experiments.run import load_manifest


def _roboflow(tmp_path):
    from PIL import Image

    d = tmp_path / "train"
    d.mkdir()
    for name in ("plate.jpg", "container.jpg", "both.jpg"):
        Image.new("RGB", (100, 50)).save(d / name)
    (d / "_annotations.coco.json").write_text(json.dumps({
        # Как в экспорте Roboflow: имя набора — «надкласс» с id 0 и то же имя у настоящего класса.
        "categories": [{"id": 0, "name": "Plate"}, {"id": 1, "name": "ContainerCode"}, {"id": 2, "name": "Plate"}],
        "images": [{"id": 1, "file_name": "plate.jpg", "width": 100, "height": 50},
                   {"id": 2, "file_name": "container.jpg", "width": 100, "height": 50},
                   {"id": 3, "file_name": "both.jpg", "width": 100, "height": 50}],
        "annotations": [{"id": 1, "image_id": 1, "category_id": 2, "bbox": [10, 5, 20, 10]},
                        {"id": 2, "image_id": 2, "category_id": 1, "bbox": [0, 0, 5, 40]},
                        {"id": 3, "image_id": 3, "category_id": 2, "bbox": [10, 5, 20, 10]},
                        {"id": 4, "image_id": 3, "category_id": 1, "bbox": [0, 0, 5, 40]}]}))
    return tmp_path


def test_coco_classes_keep_only_wanted_boxes_and_frames(tmp_path):
    root = _roboflow(tmp_path)
    assert len(load_coco(root)) == 3                      # без фильтра — как раньше, все классы
    items = {i.frame_id: i for i in load_coco(root, ["plate"])}
    assert sorted(items) == ["train/both.jpg", "train/plate.jpg"]
    assert len(items["train/both.jpg"].boxes) == 1 and items["train/both.jpg"].boxes[0].w == 0.2
    assert load_coco(root, ["no-such-class"]) == []


def _run_dir(tmp_path, n=40):
    """Учитель a ставит верную рамку с 0.9 и ложную с 0.4; учитель b — только верную."""
    truth, false = [0.1, 0.1, 0.2, 0.2], [0.6, 0.6, 0.2, 0.2]
    out = tmp_path / "run"
    (out / "predictions").mkdir(parents=True)
    ids = [f"f{k:02d}.jpg" for k in range(n)]
    (out / "manifest.jsonl").write_text("".join(json.dumps(
        {"frame_id": i, "path": i, "text": "", "domain": "d", "boxes": [truth]}) + "\n" for i in ids))
    row = lambda i, boxes: json.dumps({"frame_id": i, "text": None, "confidence": 0.9, "error": None, "boxes": boxes}) + "\n"
    (out / "predictions" / "a.jsonl").write_text("".join(row(i, [truth + [0.9], false + [0.4]]) for i in ids))
    (out / "predictions" / "b.jsonl").write_text("".join(row(i, [truth + [0.8]]) for i in ids))
    return out


def test_holdout_split_is_disjoint_and_reproducible(tmp_path):
    items = load_manifest(_run_dir(tmp_path))
    tune, test = split_holdout(items, 0.25, seed=1)
    assert len(test) == 10 and len(tune) == 30 and not tune & test
    assert (tune, test) == split_holdout(items, 0.25, seed=1)
    assert test != split_holdout(items, 0.25, seed=2)[1]


def test_tuning_respects_fixed_thresholds_and_reports_on_holdout_only(tmp_path):
    out = _run_dir(tmp_path)
    tune, test = split_holdout(load_manifest(out), 0.5)
    tuned, accuracy = tune_min_scores(out, {}, {"b": 0.3}, None, {}, tune)
    assert tuned["b"] == 0.3 and tuned["a"] in SCORE_GRID and accuracy == 1.0
    result = evaluate(out, {}, tuned, None, {}, keep=test)
    assert result["n"] == len(test) == 20
    assert result["teachers"][-1]["frame_accuracy"] == 1.0


def test_tuning_raises_threshold_when_it_removes_false_boxes(tmp_path):
    out = _run_dir(tmp_path)
    ids = {i.frame_id for i in load_manifest(out)}
    # С весом 3 учитель a один набирает кворум, и его ложная рамка 0.4 проходит в консенсус,
    # пока порог не поднят выше 0.4.
    tuned, accuracy = tune_min_scores(out, {"a": 3.0}, {}, None, {}, ids)
    assert tuned["a"] > 0.4 and accuracy == 1.0


# ---------------- experiments.student ----------------

def _student_frames(tmp_path):
    """Два дня по 10 кадров. В каждом дне у 4 кадров учитель b молчит: согласие 0.5, метка консенсуса пустая (неверная)."""
    from experiments.evaluate import evaluate

    truth = [0.1, 0.1, 0.2, 0.2]
    out = tmp_path / "run"
    (out / "predictions").mkdir(parents=True)
    ids = [f"d{d}/images/f{k:02d}.jpg" for d in (1, 2) for k in range(10)]
    (out / "manifest.jsonl").write_text("".join(json.dumps(
        {"frame_id": i, "path": "/x/" + i, "text": "", "domain": i.split("/")[0], "boxes": [truth]}) + "\n" for i in ids))
    row = lambda i, boxes: json.dumps({"frame_id": i, "text": None, "confidence": 0.9, "error": None, "boxes": boxes}) + "\n"
    (out / "predictions" / "a.jsonl").write_text("".join(row(i, [truth + [0.9]]) for i in ids))
    (out / "predictions" / "b.jsonl").write_text("".join(
        row(i, [] if int(i[-6:-4]) < 4 else [truth + [0.8]]) for i in ids))
    return evaluate(out, {}, {}, None, {})["frames"]


def test_student_strategies_and_cycles_are_parsed():
    from experiments.student import parse_cycles, parse_strategies

    s = parse_strategies("none, auto@0.85,hybrid@0.7,manual")
    assert [(x.kind, x.threshold) for x in s] == [("none", 0.0), ("auto", 0.85), ("hybrid", 0.7), ("manual", 0.0)]
    c = parse_cycles(["a,b>c", "a,b,c>d,e"])
    assert c[1].index == 2 and c[1].train == ("a", "b", "c") and c[1].test == ("d", "e")
    for bad in (["a,b"], ["a>a"], [">c"]):
        with pytest.raises(SystemExit):
            parse_cycles(bad)
    with pytest.raises(SystemExit):
        parse_strategies("auto")


def test_student_group_can_come_from_file_name():
    import re
    from experiments.student import group_of, stem_of

    pattern = re.compile(r"_(2024\d{4})\d{6}_")
    assert group_of("train/Placa_Dianteira_20240319004552_x.jpg", "brazil", pattern) == "20240319"
    assert group_of("train/other.jpg", "brazil", pattern) == ""
    assert group_of("2025-11-09/images/f.jpg", "2025-11-09", None) == "2025-11-09"
    assert stem_of("2025-11-09/images/frame_1-2.jpg") == "2025-11-09__images__frame_1-2"


def test_student_training_set_follows_the_strategy(tmp_path):
    from experiments.student import Strategy, assemble

    day1 = [f for f in _student_frames(tmp_path) if f["item"].domain == "d1"]
    none = assemble(day1, Strategy("none", "none"))
    assert (len(none.samples), none.human, none.dropped, none.label_accuracy) == (10, 0, 0, 0.6)
    auto = assemble(day1, Strategy("auto@0.8", "auto", 0.8))
    assert (len(auto.samples), auto.human, auto.dropped, auto.label_accuracy) == (6, 0, 4, 1.0)
    hybrid = assemble(day1, Strategy("hybrid@0.8", "hybrid", 0.8))
    assert (len(hybrid.samples), hybrid.human, hybrid.dropped, hybrid.label_accuracy) == (10, 4, 0, 1.0)
    assert all(len(s.boxes) == 1 for s in hybrid.samples)          # спорные кадры получили эталонную рамку
    manual = assemble(day1, Strategy("manual", "manual"))
    assert (manual.human, manual.label_accuracy) == (10, 1.0)


def test_student_experiment_runs_every_pair_once_and_resumes(tmp_path):
    from experiments.student import parse_cycles, parse_strategies, run_experiment, write_report

    frames = _student_frames(tmp_path)
    groups = {f["item"].frame_id: f["item"].domain for f in frames}
    calls = []

    def fake_train(job, samples, start, epochs, imgsz, seed):
        calls.append((job.name, len(samples), start))
        return "weights-of-" + job.name

    fake_eval = lambda job, weights, samples, imgsz: {"map50": len(samples) / 100, "map50_95": 0.1, "precision": 0.5, "recall": 0.5}
    report = tmp_path / "report"
    report.mkdir()
    args = (frames, groups, parse_cycles(["d1>d2"]), parse_strategies("none,auto@0.8,hybrid@0.8,manual"),
            report / "results.jsonl", tmp_path / "work", 1, 64, 0, "fresh", "yolov8n.pt")
    rows = run_experiment(*args, train_fn=fake_train, eval_fn=fake_eval)
    assert [c[1] for c in calls] == [10, 6, 10, 10] and all(c[2] == "yolov8n.pt" for c in calls)
    assert [r["human_fraction"] for r in rows] == [0.0, 0.0, 0.4, 1.0]
    assert all(r["test_frames"] == 10 and r["map50"] == 0.1 for r in rows)

    again = run_experiment(*args, train_fn=fake_train, eval_fn=fake_eval)     # всё из кэша, обучение не вызывается
    assert len(calls) == 4 and again == rows
    write_report(rows, report, ["заголовок"])
    summary = (report / "summary.md").read_text(encoding="utf-8")
    assert "hybrid@0.8" in summary and "40.0%" in summary and (report / "results.csv").is_file()

    with pytest.raises(SystemExit):
        run_experiment(frames, groups, parse_cycles(["d1>d9"]), parse_strategies("none"), tmp_path / "r.jsonl",
                       tmp_path / "w", 1, 64, 0, "fresh", "yolov8n.pt", train_fn=fake_train, eval_fn=fake_eval)


def test_student_budget_strategies_are_parsed():
    from experiments.student import parse_strategies

    s = parse_strategies("random@0.2,agree@0.12,conf@0.3,mix@0.3,uncert@0.1,single@owlv2-large")
    assert [(x.kind, x.threshold, x.teacher) for x in s] == [
        ("random", 0.2, ""), ("agree", 0.12, ""), ("conf", 0.3, ""), ("mix", 0.3, ""), ("uncert", 0.1, ""),
        ("single", 0.0, "owlv2-large")]
    for bad in ("random", "random@1.5", "single"):
        with pytest.raises(SystemExit):
            parse_strategies(bad)


def test_student_budget_goes_to_lowest_scores_and_single_uses_one_teacher(tmp_path):
    from experiments.student import Strategy, assemble, frame_scores, select_budget

    day1 = [f for f in _student_frames(tmp_path) if f["item"].domain == "d1"]
    for i, f in enumerate(day1):
        f["teacher_conf"] = 1.0 - i / 100           # у последних кадров уверенность ниже
    agree = select_budget(day1, 0.4, frame_scores("agree", day1), set(), 0)
    assert agree == {f"d1/images/f{k:02d}.jpg" for k in range(4)}     # ровно кадры с согласием 0.5
    a = assemble(day1, Strategy("agree@0.4", "agree", 0.4), agree)
    assert (a.human, a.label_accuracy) == (4, 1.0)
    conf = select_budget(day1, 0.2, frame_scores("conf", day1), set(), 0)
    assert conf == {"d1/images/f08.jpg", "d1/images/f09.jpg"}
    mix = select_budget(day1, 0.2, frame_scores("mix", day1), set(), 0)
    assert mix == {"d1/images/f02.jpg", "d1/images/f03.jpg"}         # низкое согласие × самая низкая уверенность
    rnd = select_budget(day1, 0.3, frame_scores("random", day1), set(), 0)
    assert len(rnd) == 3 and rnd == select_budget(day1, 0.3, {}, set(), 0)      # детерминирован
    assert select_budget(day1, 0.3, {}, set(), 0) != select_budget(day1, 0.3, {}, set(), 1)
    single_b = assemble(day1, Strategy("single@b", "single", teacher="b"))
    assert (single_b.human, single_b.label_accuracy) == (0, 0.6)
    assert assemble(day1, Strategy("single@a", "single", teacher="a")).label_accuracy == 1.0
    with pytest.raises(SystemExit):
        assemble(day1, Strategy("single@c", "single", teacher="c"))


def test_student_teacher_confidence_and_best_teacher(tmp_path):
    from experiments.student import best_teacher, teacher_confidence

    frames = _student_frames(tmp_path)
    conf = teacher_confidence(tmp_path / "run", "b", {"b": 0.85}, {})
    assert conf["d1/images/f00.jpg"] == 1.0                # рамок нет вовсе — учитель уверен, что номера нет
    assert conf["d1/images/f05.jpg"] == pytest.approx(0.2)  # рамка 0.8 отброшена порогом 0.85
    assert teacher_confidence(tmp_path / "run", "b", {}, {})["d1/images/f05.jpg"] == pytest.approx(0.8)
    assert best_teacher(frames, {f["item"].frame_id for f in frames}) == "a"
    with pytest.raises(SystemExit):
        teacher_confidence(tmp_path / "run", "zzz", {}, {})


def test_student_split_budget_mixes_disagreement_and_random(tmp_path):
    from experiments.student import assemble, frame_scores, parse_strategies, select_budget

    s = parse_strategies("split@0.3:0.5")[0]
    assert (s.kind, s.threshold, s.ratio) == ("split", 0.3, 0.5)
    for bad in ("split@0.3", "split@0.3:2", "split@x:0.5"):
        with pytest.raises(SystemExit):
            parse_strategies(bad)
    frames = _student_frames(tmp_path)                       # 20 кадров, у 8 согласие 0.5
    low = {f["item"].frame_id for f in frames if f["consensus"].agreement < 1}
    picked = select_budget(frames, 0.4, frame_scores("split", frames), set(), 0, 0.5)
    assert len(picked) == 8 and len(picked & low) >= 4      # половина по согласию, половина случайно
    assert select_budget(frames, 0.4, frame_scores("split", frames), set(), 0, 0.0) == low
    assert assemble(frames, s, picked).human == 8
    # Все кадры с одинаковым согласием: случайная половина split не должна повторять порядок random@p.
    same = {f["item"].frame_id: 1.0 for f in frames}
    rnd = select_budget(frames, 0.5, {}, set(), 0)
    mixed = select_budget(frames, 0.5, same, set(), 0, 0.5)
    assert mixed != rnd


def test_student_budget_keeps_checked_frames_between_cycles(tmp_path):
    from experiments.student import parse_cycles, parse_strategies, run_experiment

    frames = _student_frames(tmp_path)
    # d1 — 10 кадров; день 2 делим на d2a (f00–f04) и d2b (f05–f09)
    groups = {f["item"].frame_id: f["item"].domain if f["item"].domain == "d1"
              else ("d2a" if int(f["item"].frame_id[-6:-4]) < 5 else "d2b") for f in frames}

    def fake_train(job, samples, start, epochs, imgsz, seed):
        job.mkdir(parents=True, exist_ok=True)
        (job / "best.pt").write_text("w")
        return str(job / "best.pt")

    asked = []

    def fake_certainty(weights, samples, imgsz):
        asked.append((Path(weights).parent.name, len(samples)))
        return {s.frame_id: 0.0 if s.frame_id == "d2__images__f04" else 1.0 for s in samples}

    fake_eval = lambda job, weights, samples, imgsz: {"map50": 0.5, "map50_95": 0.1, "precision": 0.5, "recall": 0.5}
    args = (frames, groups, parse_cycles(["d1>d2b", "d1,d2a>d2b"]), parse_strategies("random@0.3,uncert@0.2"),
            tmp_path / "results.jsonl", tmp_path / "work", 1, 64, 0, "fresh", "yolov8n.pt")
    rows = run_experiment(*args, train_fn=fake_train, eval_fn=fake_eval, certainty_fn=fake_certainty)
    cell = {(r["cycle"], r["strategy"]): r for r in rows}
    assert [cell[(1, "random@0.3")]["human_frames"], cell[(2, "random@0.3")]["human_frames"]] == [3, 4]
    assert [cell[(1, "uncert@0.2")]["human_frames"], cell[(2, "uncert@0.2")]["human_frames"]] == [2, 3]
    assert asked == [("c1_uncert_0_2", 13)]          # цикл 1 — случайно; цикл 2 — ученик цикла 1, без уже проверенных
    first, second = set(cell[(1, "uncert@0.2")]["human_ids"]), set(cell[(2, "uncert@0.2")]["human_ids"])
    assert first < second and second - first == {"d2/images/f04.jpg"}

    again = run_experiment(*args, train_fn=fake_train, eval_fn=fake_eval, certainty_fn=fake_certainty)
    assert again == rows and len(asked) == 1         # продолжение берёт выбор из кэша


# ---------------- experiments.student: распознавание текста ----------------

def _ocr_frames(tmp_path):
    """10 кропов. У двух учитель b читает иначе: согласие 0.5, консенсус может быть неверным."""
    from experiments.evaluate import evaluate

    out = tmp_path / "ocr"
    (out / "predictions").mkdir(parents=True)
    ids = [f"img/A{k:03d}BC77.png" for k in range(10)]
    (out / "manifest.jsonl").write_text("".join(json.dumps(
        {"frame_id": i, "path": "/x/" + i, "text": i[4:12], "domain": "img", "boxes": []}) + "\n" for i in ids))
    row = lambda i, text: json.dumps({"frame_id": i, "text": text, "confidence": None, "error": None, "boxes": []}) + "\n"
    (out / "predictions" / "a.jsonl").write_text("".join(row(i, i[4:12]) for i in ids))
    (out / "predictions" / "b.jsonl").write_text("".join(row(i, "X999XX99" if k < 2 else i[4:12]) for k, i in enumerate(ids)))
    return evaluate(out, {}, {}, None, {})["frames"]


def test_random_groups_are_balanced_and_repeatable():
    from experiments.student import random_groups

    ids = [f"f{k}" for k in range(10)]
    g = random_groups(ids, 3, seed=0)
    assert sorted(set(g.values())) == ["r1", "r2", "r3"]
    assert sorted(list(g.values()).count(x) for x in ("r1", "r2", "r3")) == [3, 3, 4]
    assert g == random_groups(list(reversed(ids)), 3, seed=0) and g != random_groups(ids, 3, seed=1)


def test_ocr_training_set_carries_text_labels(tmp_path):
    from experiments.student import Strategy, assemble

    frames = _ocr_frames(tmp_path)
    hybrid = assemble(frames, Strategy("hybrid@0.8", "hybrid", 0.8))
    assert hybrid.human == 2 and all(s.text == s.frame_id[5:13] for s in hybrid.samples)
    manual = assemble(frames, Strategy("manual", "manual"))
    assert [s.text for s in manual.samples] == [f["item"].text for f in frames]


def test_ocr_experiment_reports_accuracy(tmp_path):
    from experiments.student import parse_cycles, parse_strategies, random_groups, run_experiment, write_report

    frames = _ocr_frames(tmp_path)
    groups = random_groups([f["item"].frame_id for f in frames], 2, seed=0)
    seen = []
    fake_train = lambda job, samples, start, epochs, imgsz, seed: seen.append([s.text for s in samples]) or "w"
    fake_eval = lambda job, weights, samples, imgsz: {"accuracy": 0.9, "cer": 0.02}
    report = tmp_path / "report"
    report.mkdir()
    rows = run_experiment(frames, groups, parse_cycles(["r1>r2"]), parse_strategies("none,manual"),
                          report / "results.jsonl", tmp_path / "work", 1, 64, 0, "fresh", "",
                          train_fn=fake_train, eval_fn=fake_eval, task="ocr")
    assert [r["accuracy"] for r in rows] == [0.9, 0.9] and all(len(t) == 5 for t in seen)
    write_report(rows, report, ["заголовок"], "ocr")
    summary = (report / "summary.md").read_text(encoding="utf-8")
    assert "точность ученика" in summary and "CER" in summary


def test_crnn_student_trains_and_evaluates(tmp_path, monkeypatch):
    pytest.importorskip("torch")
    cv2 = pytest.importorskip("cv2")
    import numpy as np
    from quorum_worker.students import Sample
    from experiments.student import eval_crnn, train_crnn

    samples = []
    for k in range(12):
        text = f"A{k:03d}BC77"
        img = np.full((40, 160), 255, np.uint8)
        cv2.putText(img, text, (4, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.9, 0, 2)
        path = tmp_path / f"{text}.png"
        cv2.imwrite(str(path), img)
        samples.append(Sample(text, str(path), [], text))
    monkeypatch.setenv("CRNN_PRETRAINED", "/nonexistent.pt")
    weights = train_crnn(tmp_path / "job", samples, "", 2, 0, 0)
    assert (tmp_path / "job" / "crnn.pt").is_file() and weights.endswith("crnn.pt")
    import os
    assert os.environ["CRNN_PRETRAINED"] == "/nonexistent.pt"       # переменная окружения восстановлена
    m = eval_crnn(tmp_path / "job", weights, samples, 0)
    assert set(m) == {"accuracy", "cer"} and 0.0 <= m["accuracy"] <= 1.0 and m["cer"] >= 0.0


# ---------------- experiments.tvdet: SSDlite и Faster R-CNN ----------------

def test_detection_metrics_perfect_partial_and_empty():
    from experiments.tvdet import detection_metrics

    gt = [[[10, 10, 50, 30]], [[100, 100, 140, 120]], []]
    perfect = [([[10, 10, 50, 30]], [0.9]), ([[100, 100, 140, 120]], [0.8]), ([], [])]
    assert detection_metrics(perfect, gt) == {"map50": 1.0, "map50_95": 1.0, "precision": 1.0, "recall": 1.0}
    half = [([[10, 10, 50, 30]], [0.9]), ([], []), ([[0, 0, 5, 5]], [0.95])]   # одна найдена, одна ложная
    m = detection_metrics(half, gt)
    assert 0.24 < m["map50"] < 0.26 and m["recall"] == 0.5   # точность 0.5 до полноты 0.5
    shifted = [([[14, 10, 54, 30]], [0.9]), ([[100, 100, 140, 120]], [0.8]), ([], [])]  # IoU 0.82 у первой
    m = detection_metrics(shifted, gt)
    assert m["map50"] == 1.0 and m["map50_95"] < 1.0
    assert detection_metrics([([], [])], [[]])["map50"] == 0.0


@pytest.mark.parametrize("kind", ["ssdlite", "ssdlite640", "ssdlite640a", "fasterrcnn"])
def test_torchvision_students_train_and_evaluate(tmp_path, kind, monkeypatch):
    pytest.importorskip("torchvision")
    cv2 = pytest.importorskip("cv2")
    import numpy as np
    from quorum_worker.common import Box
    from quorum_worker.students import Sample
    from experiments import tvdet

    monkeypatch.setenv("YOLO_DATALOADER_WORKERS", "0")
    samples = []
    for k in range(6):
        img = np.full((180, 320, 3), 200, np.uint8)
        boxes = []
        if k % 3:   # каждый третий кадр пустой — отрицательный пример
            cv2.rectangle(img, (40 + 10 * k, 60), (120 + 10 * k, 90), (0, 0, 0), -1)
            boxes = [Box((40 + 10 * k) / 320, 60 / 180, 80 / 320, 30 / 180, 1.0)]
        path = tmp_path / f"f{k}.jpg"
        cv2.imwrite(str(path), img)
        samples.append(Sample(f"f{k}", str(path), boxes))
    weights = tvdet.train(kind, tmp_path / "job", samples, "", 1, 320, 0, pretrained=False)
    assert (tmp_path / "job" / f"{kind}.pt").is_file() and weights.endswith(f"{kind}.pt")
    m = tvdet.evaluate(kind, weights, samples, 320, pretrained=False)
    assert set(m) == {"map50", "map50_95", "precision", "recall"} and all(0.0 <= v <= 1.0 for v in m.values())


# ---------------- experiments.drift ----------------

def test_drift_matrix_marks_training_days_and_resumes(tmp_path, monkeypatch):
    from experiments.datasets import Item
    from experiments.drift import run, student_models, write_report
    from quorum_worker.common import Box

    monkeypatch.setattr("quorum_worker.students.yolo.write_dataset", lambda root, splits: root / "data.yaml")
    items = [Item(f"{d}/images/f{k}.jpg", f"/x/{d}/f{k}.jpg", [Box(0.1, 0.1, 0.1, 0.05)], "", d)
             for d in ("2025-11-09", "2025-11-16") for k in range(2)]
    report = tmp_path / "report"
    report.mkdir()
    (report / "config.json").write_text(json.dumps({"cycle": ["2025-11-09>2025-11-16"]}))
    work = tmp_path / "work"
    (work / "c1_none").mkdir(parents=True)
    (work / "c1_none" / "best.pt").write_bytes(b"w")
    models = [("до адаптации", "/m.pt", set())] + student_models(report, work, ["none", "manual"])
    assert [m[0] for m in models] == ["до адаптации", "цикл 1, none"] and models[1][2] == {"2025-11-09"}
    calls = []
    fake = lambda data, w, imgsz, project: calls.append((w, data.parent.name)) or {"map50": 0.5, "map50_95": 0.3, "precision": 0.6, "recall": 0.7}
    rows = run(items, models, ["2025-11-09", "2025-11-16"], work / "drift", 640, eval_fn=fake, results=report / "drift.jsonl")
    assert len(calls) == 4 and [r["in_train"] for r in rows] == [False, False, True, False]
    again = run(items, models, ["2025-11-09", "2025-11-16"], work / "drift", 640, eval_fn=fake, results=report / "drift.jsonl")
    assert len(calls) == 4 and again == rows
    write_report(rows, report, ["2025-11-09", "2025-11-16"])
    md = (report / "drift.md").read_text(encoding="utf-8")
    assert "0.500*" in md and "| до адаптации | 0.500 | 0.500 |" in md


def test_student_fraction_subsamples_pool_for_learning_curve(tmp_path):
    from experiments.student import parse_cycles, parse_strategies, run_experiment

    frames = _student_frames(tmp_path)
    groups = {f["item"].frame_id: f["item"].domain for f in frames}
    sizes = []
    fake_train = lambda job, samples, start, epochs, imgsz, seed: sizes.append(len(samples)) or "w"
    fake_eval = lambda job, weights, samples, imgsz: {"map50": 0.5, "map50_95": 0.3, "precision": 0.5, "recall": 0.5}
    rows = run_experiment(frames, groups, parse_cycles(["d1>d2"]), parse_strategies("none,manual"),
                          tmp_path / "r.jsonl", tmp_path / "w", 1, 64, 0, "fresh", "yolov8n.pt",
                          train_fn=fake_train, eval_fn=fake_eval, fraction=0.3)
    assert sizes == [3, 3] and all(r["pool_frames"] == 3 and r["test_frames"] == 10 for r in rows)


def test_ssdlite640_resizes_input_but_keeps_weights_layout():
    pytest.importorskip("torchvision")
    import torch
    from experiments import tvdet

    small, big = tvdet.build_model("ssdlite", False, 640), tvdet.build_model("ssdlite640", False, 640)
    assert big.transform.fixed_size == (640, 640) and small.transform.fixed_size == (320, 320)
    # одинаковое устройство: веса одной модели грузятся в другую
    big.load_state_dict(small.state_dict())
    big.eval()
    with torch.no_grad():
        out = big([torch.rand(3, 360, 640)])
    assert set(out[0]) == {"boxes", "scores", "labels"}


def test_ssdlite640a_has_small_default_boxes():
    pytest.importorskip("torchvision")
    from experiments import tvdet

    plain, small = tvdet.build_model("ssdlite640", False, 640), tvdet.build_model("ssdlite640a", False, 640)
    assert plain.anchor_generator.scales[0] == 0.2 and small.anchor_generator.scales[0] == 0.03
    assert small.anchor_generator.num_anchors_per_location() == plain.anchor_generator.num_anchors_per_location()
    small.load_state_dict(plain.state_dict())
