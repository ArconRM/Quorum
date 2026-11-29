#!/usr/bin/env python3
"""
Эталон текста номеров для кадров камеры: Claude Code читает листы с кропами, человек проверяет расхождения.

1) make — вырезать кропы по эталонным рамкам камеры и сложить их в листы по 20 штук с номерами:

    python3 camera_ocr_sheets.py make --camera datasets/camera --out ocr_sheets \
        --calib datasets/ocr_ru --calib-n 100

   --calib (необязательно) — папка кропов с известным текстом в имени файла (Nomeroff). Их кропы
   подмешиваются в листы вслепую, чтобы потом посчитать, как часто Claude ошибается.

2) Claude Code по подписке, без API-ключа: ./ocr_sheets/run_claude.sh — по вызову claude -p на лист,
   ответы в ocr_sheets/answers/sheet_XXXX.txt. Можно прерывать: готовые листы пропускаются.
   (Или вручную в интерактивном claude с промптом из ocr_sheets/PROMPT.md.)

3) collect — собрать ответы, посчитать точность на калибровочных кропах и разложить набор
   в формат experiments.run (--format ocr): <dst>/<день>/<ТЕКСТ>___<id>.png. Нечитаемые (NONE)
   в набор не попадают, но остаются в labels.csv.

    python3 camera_ocr_sheets.py collect --out ocr_sheets --dst datasets/camera-ocr

Нужен только Pillow. Исходные кадры только читаются.
"""
from __future__ import annotations

import argparse
import csv
import json
import random
import re
import shutil
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

COLS, ROWS = 4, 5
TILE_W, TILE_H, LABEL_W = 360, 110, 70
PAD = 0.12  # поля вокруг рамки, доля её размера: чтобы крайние символы не обрезались
PLATE = re.compile(r"[^0-9A-ZА-Я]")
HOMO = str.maketrans("АВЕКМНОРСТУХ", "ABEKMHOPCTYX")

PROMPT = """\
В папке {sheets} лежат листы sheet_XXXX.png. На каждом листе до 20 пронумерованных кропов
автомобильных номеров (номер кропа — крупная цифра слева от картинки).

Для каждого листа по порядку, пропуская листы, для которых уже есть {answers}/sheet_XXXX.txt:
1. Открой картинку листа (Read).
2. Для каждого кропа прочитай номер. Пиши символы номера подряд, латиницей (А→A, В→B, Е→E, К→K, М→M,
   Н→H, О→O, Р→P, С→C, Т→T, У→Y, Х→X), без пробелов и без «RUS». Регион — тоже часть номера
   (например A123BC77 или A123BC777). Если номер нельзя прочитать уверенно целиком — пиши NONE.
   Не угадывай: лучше NONE, чем выдуманный символ.
3. Запиши файл {answers}/sheet_XXXX.txt: по строке на кроп, «<номер кропа><TAB><текст или NONE>».

Ничего больше не делай и ничего не меняй, кроме файлов в {answers}. Работай, пока листы не кончатся.
"""

PROMPT_ONE = """\
Открой картинку {{sheet}} (инструмент Read). На ней до 20 пронумерованных кропов автомобильных номеров
(номер кропа — крупная цифра слева от картинки). Прочитай каждый номер: символы подряд, латиницей
(А→A, В→B, Е→E, К→K, М→M, Н→H, О→O, Р→P, С→C, Т→T, У→Y, Х→X), без пробелов и без «RUS», регион — часть
номера (A123BC77, A123BC777). Если номер нельзя прочитать уверенно целиком — NONE. Не угадывай.
Выведи только строки ответа, по одной на кроп: «<номер кропа><TAB><текст или NONE>». Никакого другого текста.
"""

RUN = """\
#!/usr/bin/env bash
# Каждый лист — отдельный вызов claude -p: контекст не копится, прерывать можно когда угодно,
# готовые листы пропускаются. Пустой или кривой ответ удаляется — лист пойдёт заново при следующем запуске.
cd "$(dirname "$0")"
for s in sheets/sheet_*.png; do
  n=$(basename "$s" .png)
  [ -s "answers/$n.txt" ] && continue
  echo "$n"
  claude -p "$(sed "s|{{sheet}}|$PWD/$s|" PROMPT_ONE.md)" --allowedTools Read > "answers/$n.txt"
  grep -qP '^\\d+\\t' "answers/$n.txt" || { echo "  кривой ответ, удаляю"; rm -f "answers/$n.txt"; }
done
"""


def font(size: int):
    for name in ("DejaVuSans-Bold.ttf", "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans-Bold.ttf",
                 "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def text_from_name(name: str) -> str:
    stem = re.sub(r"_\d+$", "", Path(name).stem.split("___")[0])
    return PLATE.sub("", stem.upper()).translate(HOMO)


def camera_crops(camera: Path):
    """(день, имя кадра, путь, [x, y, w, h]) по всем эталонным рамкам камеры."""
    for labels in sorted(camera.glob("*/labels/output_coco.json")):
        day = labels.parent.parent.name
        coco = json.loads(labels.read_text(encoding="utf-8"))
        names = {i["id"]: i["file_name"] for i in coco["images"]}
        for a in coco["annotations"]:
            frame = names[a["image_id"]]
            yield day, frame, labels.parent.parent / "images" / frame, a["bbox"]


def make(args) -> None:
    out = Path(args.out)
    crops_dir, sheets_dir = out / "crops", out / "sheets"
    crops_dir.mkdir(parents=True, exist_ok=True)
    sheets_dir.mkdir(parents=True, exist_ok=True)
    (out / "answers").mkdir(exist_ok=True)

    items = []  # {"id", "day", "src", "crop", "truth"}
    for n, (day, frame, path, (x, y, w, h)) in enumerate(camera_crops(Path(args.camera)), 1):
        cid = f"c{n:05d}"
        target = crops_dir / day / f"{cid}.png"
        if not target.is_file():
            target.parent.mkdir(exist_ok=True)
            with Image.open(path) as img:
                px, py = w * PAD, h * PAD
                img.crop((max(0, round(x - px)), max(0, round(y - py)),
                          min(img.width, round(x + w + px)), min(img.height, round(y + h + py)))).save(target)
        items.append({"id": cid, "day": day, "src": frame, "crop": str(target.relative_to(out)), "truth": None})
    print(f"кропов с камеры: {len(items)}")

    if args.calib:
        files = sorted(p for p in Path(args.calib).rglob("*") if p.suffix.lower() in (".png", ".jpg", ".jpeg"))
        files = [p for p in files if sum(c.isdigit() for c in text_from_name(p.name)) >= 3]
        random.Random(0).shuffle(files)
        (crops_dir / "calib").mkdir(exist_ok=True)
        for n, p in enumerate(files[:args.calib_n], 1):
            cid = f"k{n:04d}"
            target = crops_dir / "calib" / f"{cid}{p.suffix.lower()}"
            shutil.copy2(p, target)   # имя без текста: Claude не должен видеть ответ
            items.append({"id": cid, "day": "calib", "src": p.name, "crop": str(target.relative_to(out)),
                          "truth": text_from_name(p.name)})
        print(f"калибровочных кропов: {min(len(files), args.calib_n)}")

    order = items[:]
    random.Random(1).shuffle(order)   # калибровочные вперемешку с камерой, дни тоже
    per = COLS * ROWS
    big, small = font(44), font(18)
    sheets = {}
    for s in range(0, len(order), per):
        chunk = order[s:s + per]
        name = f"sheet_{s // per + 1:04d}"
        sheets[name] = [c["id"] for c in chunk]
        path = sheets_dir / f"{name}.png"
        if path.is_file():
            continue
        sheet = Image.new("RGB", (COLS * (LABEL_W + TILE_W), ROWS * TILE_H), "white")
        draw = ImageDraw.Draw(sheet)
        for k, c in enumerate(chunk):
            col, row = k % COLS, k // COLS
            x0, y0 = col * (LABEL_W + TILE_W), row * TILE_H
            draw.text((x0 + 8, y0 + TILE_H // 2 - 26), str(k + 1), fill="black", font=big)
            with Image.open(out / c["crop"]) as crop:
                crop = crop.convert("RGB")
                k_ = min((TILE_W - 10) / crop.width, (TILE_H - 10) / crop.height)
                crop = crop.resize((max(1, round(crop.width * k_)), max(1, round(crop.height * k_))), Image.LANCZOS)
                sheet.paste(crop, (x0 + LABEL_W + 5, y0 + (TILE_H - crop.height) // 2))
            draw.rectangle((x0, y0, x0 + LABEL_W + TILE_W - 1, y0 + TILE_H - 1), outline="#999999")
        draw.text((4, 2), name, fill="#888888", font=small)
        sheet.save(path)

    (out / "index.json").write_text(json.dumps({"items": items, "sheets": sheets}, ensure_ascii=False, indent=1),
                                    encoding="utf-8")
    (out / "PROMPT.md").write_text(PROMPT.format(sheets=sheets_dir, answers=out / "answers"), encoding="utf-8")
    (out / "PROMPT_ONE.md").write_text(PROMPT_ONE.replace("{{sheet}}", "{sheet}"), encoding="utf-8")
    run = out / "run_claude.sh"
    run.write_text(RUN.replace("{{sheet}}", "{sheet}"), encoding="utf-8")
    run.chmod(0o755)
    print(f"листов: {len(sheets)} в {sheets_dir}; промпт для Claude Code: {out / 'PROMPT.md'}")


def collect(args) -> None:
    out = Path(args.out)
    index = json.loads((out / "index.json").read_text(encoding="utf-8"))
    by_id = {i["id"]: i for i in index["items"]}
    answers, missing = {}, []
    for name, ids in index["sheets"].items():
        f = out / "answers" / f"{name}.txt"
        if not f.is_file():
            missing.append(name)
            continue
        got = {}
        for line in f.read_text(encoding="utf-8").splitlines():
            m = re.match(r"\s*(\d+)\s+(\S+)", line)
            if m:
                got[int(m.group(1))] = m.group(2)
        for k, cid in enumerate(ids, 1):
            raw = got.get(k, "NONE").upper()
            answers[cid] = "" if raw == "NONE" else PLATE.sub("", raw).translate(HOMO)
    print(f"листов с ответами: {len(index['sheets']) - len(missing)} из {len(index['sheets'])}")
    if missing:
        print(f"  без ответов: {', '.join(missing[:10])}{' …' if len(missing) > 10 else ''}")

    calib = [i for i in index["items"] if i["truth"] and i["id"] in answers]
    if calib:
        read = [i for i in calib if answers[i["id"]]]
        right = sum(answers[i["id"]] == i["truth"] for i in read)
        print(f"калибровка (Nomeroff, {len(calib)} кропов): прочитано {len(read)}, "
              f"из них верно {right} ({right / max(len(read), 1):.1%}); NONE {len(calib) - len(read)}")
        for i in read:
            if answers[i["id"]] != i["truth"]:
                print(f"  {i['id']}: эталон {i['truth']}, Claude {answers[i['id']]}")

    dst = Path(args.dst)
    rows, kept = [], 0
    for cid, text in answers.items():
        item = by_id[cid]
        if item["truth"]:
            continue
        rows.append({"id": cid, "day": item["day"], "frame": item["src"], "claude": text or "NONE"})
        if text and sum(ch.isdigit() for ch in text) >= 3:
            target = dst / item["day"] / f"{text}___{cid}.png"
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.is_file():
                shutil.copy2(out / item["crop"], target)
            kept += 1
    with (out / "labels.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["id", "day", "frame", "claude"])
        w.writeheader()
        w.writerows(sorted(rows, key=lambda r: r["id"]))
    none = sum(r["claude"] == "NONE" for r in rows)
    print(f"камера: {len(rows)} кропов, прочитано {kept}, NONE {none}; набор для OCR: {dst}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("make")
    m.add_argument("--camera", required=True, help="набор камеры: <день>/labels/output_coco.json")
    m.add_argument("--out", default="ocr_sheets")
    m.add_argument("--calib", help="кропы с текстом в имени файла (Nomeroff) для проверки точности Claude")
    m.add_argument("--calib-n", type=int, default=100)
    c = sub.add_parser("collect")
    c.add_argument("--out", default="ocr_sheets")
    c.add_argument("--dst", default="datasets/camera-ocr")
    args = ap.parse_args()
    make(args) if args.cmd == "make" else collect(args)


if __name__ == "__main__":
    main()
