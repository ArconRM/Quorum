import pytest
from PIL import Image

from experiments.run import kind_for
from quorum_worker.teachers import detectors


@pytest.mark.parametrize("name, cls, attr, value", [
    ("omdet-turbo", detectors.OmDetTurboTeacher, "model_id", "omlab/omdet-turbo-swin-tiny-hf"),
    ("florence-2", detectors.Florence2Teacher, "model_id", "florence-community/Florence-2-large"),
    ("florence-2-base-1234", detectors.Florence2Teacher, "model_id", "florence-community/Florence-2-base"),
    ("yoloe", detectors.YoloETeacher, "weights", "yoloe-11l-seg.pt"),
    ("yoloe-26l", detectors.YoloETeacher, "weights", "yoloe-26l-seg.pt"),
    ("yoloe-v8s-1234", detectors.YoloETeacher, "weights", "yoloe-v8s-seg.pt"),
])
def test_new_open_vocab_teachers_resolve(name, cls, attr, value):
    t = detectors.open_vocab(name)
    assert isinstance(t, cls) and getattr(t, attr) == value
    assert kind_for("detection", name) == "OpenVocabDetector"


class _Inputs(dict):
    def to(self, device):
        return self


class _Tensor(list):
    def float(self):
        return self

    def tolist(self):
        return list(self)


def test_omdet_detect_falls_back_to_old_postprocess_signature():
    class Proc:
        def __call__(self, images, text, return_tensors):
            assert text == ["license plate"]
            return _Inputs()

        def post_process_grounded_object_detection(self, outputs, **kw):
            if "text_labels" in kw:   # как в transformers < 4.51
                raise TypeError("unexpected keyword")
            assert kw["classes"] == [["license plate"]] and kw["target_sizes"] == [(100, 200)]
            return [{"boxes": _Tensor([[20, 10, 60, 30]]), "scores": _Tensor([0.7])}]

    class Model:
        device = "cpu"

        def __call__(self, **kw):
            return object()

    t = detectors.OmDetTurboTeacher("omdet-turbo")
    (b,) = t._detect(Proc(), Model(), Image.new("RGB", (200, 100)), "license plate")
    assert (b.x, b.y, round(b.w, 3), round(b.h, 3), round(b.score, 2)) == (0.1, 0.1, 0.2, 0.2, 0.7)


def test_florence_detect_parses_boxes_without_scores():
    class Proc:
        def __call__(self, text, images, return_tensors):
            assert text == "<OPEN_VOCABULARY_DETECTION> license plate"
            return _Inputs(input_ids=[1])

        def batch_decode(self, ids, skip_special_tokens):
            return ["</s><s>license plate<loc_1><loc_2><loc_3><loc_4></s>"]

        def post_process_generation(self, raw, task, image_size):
            assert image_size == (200, 100)
            return {task: {"bboxes": [[20, 10, 60, 30]], "bboxes_labels": ["license plate"]}}

    class Model:
        device = "cpu"

        def generate(self, **kw):
            return [[0]]

    t = detectors.Florence2Teacher("florence-2")
    (b,) = t._detect(Proc(), Model(), Image.new("RGB", (200, 100)), "license plate")
    assert (b.x, b.y, b.score) == (0.1, 0.1, 1.0)
