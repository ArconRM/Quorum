import pytest

from experiments.run import kind_for
from quorum_worker.teachers import detectors
from quorum_worker.teachers.vlm import VlmDetectorTeacher, merge_boxes, parse_vlm_boxes, tiles


def test_qwen_style_relative_boxes_are_normalized():
    raw = '```json\n[{"bbox_2d": [100, 200, 300, 250], "label": "license plate"}]\n```'
    (b,) = parse_vlm_boxes(raw, 1920, 1080)
    assert (round(b.x, 3), round(b.y, 3), round(b.w, 3), round(b.h, 3)) == (0.1, 0.2, 0.2, 0.05)
    assert b.score == 1.0


def test_google_style_box_2d_is_yxyx():
    (b,) = parse_vlm_boxes('[{"box_2d": [200, 100, 250, 300]}]', 1000, 1000)
    assert (round(b.x, 3), round(b.y, 3), round(b.w, 3), round(b.h, 3)) == (0.1, 0.2, 0.2, 0.05)


def test_pixel_coordinates_and_bare_lists():
    (b,) = parse_vlm_boxes("Here: [1500, 900, 1700, 950]", 1920, 1080)
    assert round(b.x * 1920) == 1500 and round(b.w * 1920) == 200


def test_empty_answers_give_no_boxes():
    assert parse_vlm_boxes("[]", 100, 100) == []
    assert parse_vlm_boxes("<think>[1, 2, 3, 4]</think> none", 100, 100) == []
    assert parse_vlm_boxes("", 100, 100) == []


def test_tiles_cover_frame_with_overlap():
    t = tiles(1000, 500, 2, 0.1)
    assert len(t) == 4 and t[0][0] == 0 and t[-1][2] == 1000 and t[-1][3] == 500
    assert t[0][2] > t[1][0]  # соседние куски перекрываются
    assert tiles(1000, 500, 1, 0.1) == [(0, 0, 1000, 500)]


def test_duplicates_from_overlap_are_merged():
    (b,) = parse_vlm_boxes('[{"bbox_2d": [100, 100, 200, 150]}]', 1000, 1000)
    shifted = type(b)(b.x + 0.002, b.y, b.w, b.h, 1.0)
    assert len(merge_boxes([b, shifted])) == 1


@pytest.mark.parametrize("name, model, grid", [("vlm-qwen3-vl-8b", "qwen3-vl-8b", 1),
                                               ("vlm-gemma-4-12b-1234", "gemma-4-12b", 1),
                                               ("vlm-qwen3-vl-8b-g2", "qwen3-vl-8b", 2)])
def test_vlm_detector_resolves_by_prefix(name, model, grid):
    t = detectors.open_vocab(name)
    assert isinstance(t, VlmDetectorTeacher) and t.model == model and t.name == name and t.grid == grid
    assert kind_for("detection", name) == "OpenVocabDetector"


def test_downscaled_and_tiled_frames_map_back(tmp_path, monkeypatch):
    from PIL import Image

    import quorum_worker.teachers.vlm as vlm

    Image.new("RGB", (4000, 2000)).save(tmp_path / "f.jpg")
    t = VlmDetectorTeacher("vlm-qwen3-vl-8b-g2")
    sizes = []

    def ask(session, path, q, image=None, mime=None, max_tokens=32):
        import io
        sizes.append(Image.open(io.BytesIO(image)).size)
        return '[{"bbox_2d": [0, 0, 500, 500]}]'  # левая верхняя четверть куска

    monkeypatch.setattr(t, "_ask", ask)
    boxes = t._detect(None, tmp_path / "f.jpg", "q")
    assert len(sizes) == 4 and all(max(s) <= vlm.DET_MAX_SIDE for s in sizes)
    first = min(boxes, key=lambda b: (b.y, b.x))
    assert first.x == 0 and first.y == 0 and abs(first.w - 0.2875) < 0.01
