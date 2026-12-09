"""Inference contract for the Colab notebook's raw, static YOLO ONNX exports."""
from __future__ import annotations

import hashlib
import json
import math
from ast import literal_eval
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

CLASSES = {"objects": ("phone", "calculator", "book"), "heads": ("head",), "people": ("person",)}
PREVIEW_BOOK_FLOOR = .60


@dataclass(frozen=True)
class Box:
    label: str
    confidence: float
    xyxy: tuple[float, float, float, float]


def verify_preview_devices(detector, image, boxes):
    """Recheck the strongest device candidates at native crop resolution."""
    height, width = image.shape[:2]
    verified = []
    reviewed = 0
    for box in boxes:
        if box.label not in {"phone", "calculator"}:
            verified.append(box)
            continue
        x1, y1, x2, y2 = box.xyxy
        if reviewed >= 3:
            verified.append(Box("uncertain device", box.confidence, box.xyxy))
            continue
        reviewed += 1
        pad = max(16, .40 * max(x2 - x1, y2 - y1))
        left, top = max(0, math.floor(x1 - pad)), max(0, math.floor(y1 - pad))
        right, bottom = min(width, math.ceil(x2 + pad)), min(height, math.ceil(y2 + pad))
        candidates = detector.detect(image[top:bottom, left:right])
        labels = set()
        for candidate in candidates:
            if candidate.label not in {"phone", "calculator"}:
                continue
            a, b, c, d = candidate.xyxy
            a, b, c, d = a + left, b + top, c + left, d + top
            shared = max(0, min(x2, c) - max(x1, a)) * max(0, min(y2, d) - max(y1, b))
            union = (x2 - x1) * (y2 - y1) + (c - a) * (d - b) - shared
            if union > 0 and shared / union >= .45:
                labels.add(candidate.label)
        if labels == {box.label}:
            verified.append(box)
        else:
            verified.append(Box("uncertain device", box.confidence, box.xyxy))
    return verified


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _letterbox(image, size):
    height, width = image.shape[:2]
    scale = min(size / width, size / height)
    resized = (max(1, round(width * scale)), max(1, round(height * scale)))
    left, top = (size - resized[0]) // 2, (size - resized[1]) // 2
    canvas = np.full((size, size, 3), 114, dtype=np.uint8)
    canvas[top:top + resized[1], left:left + resized[0]] = cv2.resize(image, resized)
    tensor = np.ascontiguousarray(canvas[:, :, ::-1].transpose(2, 0, 1)[None], dtype=np.float32) / 255
    return tensor, left, top, resized[0] / width, resized[1] / height


class Detector:
    def __init__(self, graph, metadata, task, session_factory, *, coco_person=False):
        self.labels = CLASSES[task]
        classes = {str(i): label for i, label in enumerate(self.labels)}
        if metadata["task"] != task or metadata["classes"] != classes:
            raise ValueError(f"Invalid {task} class mapping")
        self.size = metadata["input_size"]
        post = metadata["postprocess"]
        self.iou = post["nms_iou"]
        self.limit = post["max_det"]
        if (type(self.size) is not int or not 320 <= self.size <= 1536 or self.size % 32
                or post["nms_in_graph"] is not False or not 0 < self.iou < 1
                or type(self.limit) is not int or not 1 <= self.limit <= 500
                or metadata["color"] != "RGB"
                or metadata["preprocess"] != "square letterbox (padding 114) and FP32 /255"):
            raise ValueError(f"Unsupported {task} inference settings")
        # These floors preserve the existing review policy. Preview floors
        # show candidates when validation had too little evidence for a threshold.
        floors = {"phone": .50, "book": .60, "calculator": .40, "head": .30, "person": .30}
        self.thresholds = {}
        self.calibrated = set()
        for label in self.labels:
            threshold = metadata["validation_thresholds"][label]["threshold"]
            if threshold is not None:
                if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not 0 < threshold <= 1:
                    raise ValueError(f"Invalid {task} threshold for {label}")
                self.calibrated.add(label)
            self.thresholds[label] = max(floors[label], threshold or 0.)
        self.session = session_factory(graph)
        self.coco_person = coco_person
        n_classes = 80 if coco_person else len(self.labels)
        inputs, outputs = self.session.get_inputs(), self.session.get_outputs()
        if (len(inputs) != 1 or inputs[0].shape != [1, 3, self.size, self.size] or inputs[0].type != "tensor(float)"
                or len(outputs) != 1 or outputs[0].type != "tensor(float)" or len(outputs[0].shape) != 3
                or outputs[0].shape[:2] != [1, 4 + n_classes]):
            raise ValueError(f"Unsupported {task} ONNX tensor contract")
        self.input = inputs[0].name
        if coco_person:
            names = literal_eval(self.session.get_modelmeta().custom_metadata_map["names"])
            if not isinstance(names, dict) or len(names) != 80 or names.get(0) != "person":
                raise ValueError("Invalid COCO class names for preview person model")

    def detect(self, image, *, book_preview=False):
        height, width = image.shape[:2]
        tensor, left, top, scale_x, scale_y = _letterbox(image, self.size)
        rows = self.session.run(None, {self.input: tensor})[0][0].T
        scores = rows[:, 4:]
        if self.coco_person:
            rows = rows[scores.argmax(axis=1) == 0]
            scores = rows[:, 4:5]
        class_ids = scores.argmax(axis=1)
        confidence = scores[np.arange(len(rows)), class_ids]
        floors = np.array([self.thresholds[label] for label in self.labels])
        if book_preview and self.labels == CLASSES["objects"]:
            floors[2] = min(floors[2], PREVIEW_BOOK_FLOOR)
        mask = np.isfinite(rows).all(axis=1) & (confidence >= floors[class_ids]) & (confidence <= 1)
        if self.labels == CLASSES["objects"]:
            # Suppress marginal phone/calculator decisions and favour a clear
            # class margin even when the predicted object clears its floor.
            margin = np.abs(scores[:, 0] - scores[:, 1])
            mask &= (class_ids == 2) | (margin >= .15)
        found = []
        for index, label in enumerate(self.labels):
            keep = mask & (class_ids == index)
            xywh, values = rows[keep, :4].copy(), confidence[keep]
            xywh[:, :2] -= xywh[:, 2:] / 2
            good = (xywh[:, 2:] > 0).all(axis=1)
            xywh, values = xywh[good], values[good]
            if not len(values):
                continue
            # Apply the class floor above in float precision. NMS handles overlaps.
            selected = cv2.dnn.NMSBoxes(xywh.tolist(), values.tolist(), 0., self.iou)
            for i in np.asarray(selected, dtype=int).ravel():
                x, y, w, h = xywh[i]
                box = (max(0., (x - left) / scale_x), max(0., (y - top) / scale_y),
                       min(width, (x + w - left) / scale_x), min(height, (y + h - top) / scale_y))
                if box[2] > box[0] and box[3] > box[1]:
                    found.append(Box(label, float(values[i]), tuple(map(float, box))))
        # Extra preview candidates take the spare slots after detections that
        # pass the regular threshold, even with a small max_det.
        return sorted(found, key=lambda item: (
            item.confidence < self.thresholds[item.label], -item.confidence
        ))[:self.limit]


RELABEL_IOU = .45
RELABEL_FLOOR = .50


def _iou(a, b):
    shared = max(0., min(a[2], b[2]) - max(a[0], b[0])) * max(0., min(a[3], b[3]) - max(a[1], b[1]))
    union = (a[2]-a[0])*(a[3]-a[1]) + (b[2]-b[0])*(b[3]-b[1]) - shared
    return shared / union if union > 0 else 0.


def merge_assist(main, helper):
    """Combine the main model's boxes with the assist model's calculator/book boxes.

    The main model keeps ownership of phone decisions. A main phone box that the
    assist model confidently sees as a calculator is reported as a calculator, and
    assist calculator/book boxes the main model missed are added.
    """
    helper = [box for box in helper if box.label in {"calculator", "book"}]
    merged = []
    for box in main:
        if box.label == "phone":
            calc = max((h for h in helper if h.label == "calculator" and h.confidence >= RELABEL_FLOOR
                        and _iou(box.xyxy, h.xyxy) >= RELABEL_IOU),
                       key=lambda h: h.confidence, default=None)
            if calc is not None:
                box = Box("calculator", calc.confidence, box.xyxy)
        merged.append(box)
    for box in helper:
        if all(other.label != box.label or _iou(other.xyxy, box.xyxy) < .5 for other in merged):
            merged.append(box)
    return merged


class AssistedObjects:
    """Main object detector plus an assist model used only for calculator and book."""

    def __init__(self, main, assist):
        self.main, self.assist = main, assist
        self.labels, self.thresholds, self.calibrated = main.labels, main.thresholds, main.calibrated
        self.size, self.iou, self.limit, self.session = main.size, main.iou, main.limit, main.session

    def detect(self, image, *, book_preview=False):
        merged = merge_assist(self.main.detect(image, book_preview=book_preview),
                              self.assist.detect(image, book_preview=book_preview))
        return sorted(merged, key=lambda item: (
            item.confidence < self.thresholds[item.label], -item.confidence
        ))[:self.limit]


def load_assist(root, session_factory):
    """Optional assist_objects.onnx/.json beside the bundle (calculator + book helper)."""
    graph, record = Path(root) / "assist_objects.onnx", Path(root) / "assist_objects.json"
    if not graph.is_file():
        return None
    metadata = json.loads(record.read_text(encoding="utf-8"))
    if _digest(graph) != metadata.get("sha256"):
        raise ValueError("Assist object model checksum mismatch")
    return Detector(graph, metadata, "objects", session_factory)


def cpu_session(path, threads=2):
    import onnxruntime as ort

    options = ort.SessionOptions()
    options.intra_op_num_threads = threads
    options.inter_op_num_threads = 1
    # Three different static graphs run serially in one backend. Releasing
    # temporary buffers between calls keeps their arenas from accumulating.
    options.enable_cpu_mem_arena = False
    options.enable_mem_pattern = False
    return ort.InferenceSession(str(path), sess_options=options, providers=["CPUExecutionProvider"])


class ClassroomModels:
    def __init__(self, root, *, live=False, session_factory=cpu_session,
                 preview_person=None, preview_person_sha256=None):
        root = Path(root)
        manifest_path = root / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.version = _digest(manifest_path)[:12]
        self.detectors = {}
        for task in CLASSES:
            base = root / f"proctor_{task}"
            graph, record = base.with_suffix(".onnx"), base.with_suffix(".json")
            for file in (graph, record):
                if _digest(file) != manifest["files"].get(file.name):
                    raise ValueError(f"Classroom model bundle hash mismatch for {file.name}")
            metadata = json.loads(record.read_text(encoding="utf-8"))
            if metadata["files"].get(graph.name) != manifest["files"][graph.name]:
                raise ValueError(f"Invalid model receipt for {task}")
            if (metadata["parity"]["result"] != "pass" or not math.isfinite(metadata["parity"]["agreement"])
                    or metadata["parity"]["agreement"] < .90):
                raise ValueError(f"{task} export requires a successful PyTorch/ONNX parity check")
            detector = Detector(graph, metadata, task, session_factory)
            if live and task == "objects":
                report = root / "objects_evaluation.json"
                if _digest(report) != manifest["files"].get(report.name):
                    raise ValueError("Object evaluation report hash mismatch")
                evaluation = json.loads(report.read_text(encoding="utf-8"))
                if not ({"phone", "book"} <= detector.calibrated
                        and evaluation.get("threshold_source") == "classroom_validation"
                        and evaluation.get("holdouts", {}).get("test_classroom")):
                    raise ValueError("Live classroom scoring requires phone and book thresholds and classroom holdout results. Use preview.")
            self.detectors[task] = detector
        assist = load_assist(root, session_factory)
        if assist is not None:
            self.detectors["objects"] = AssistedObjects(self.detectors["objects"], assist)
            self.version += "-assist"
        if preview_person is not None and not live:
            # Locally exported YOLO11s COCO graph. Slot zero in the native
            # 80-class head is person. Preserve the bundle detector for live.
            graph = Path(preview_person)
            graph_digest = _digest(graph)
            if not preview_person_sha256 or graph_digest != preview_person_sha256.strip().lower():
                raise ValueError("Unexpected preview person model checksum")
            metadata = {
                "task": "people", "classes": {"0": "person"}, "input_size": 640,
                "color": "RGB", "preprocess": "square letterbox (padding 114) and FP32 /255",
                "postprocess": {"nms_in_graph": False, "nms_iou": .55, "max_det": 300},
                "validation_thresholds": {"person": {"threshold": .30}},
            }
            self.detectors["people"] = Detector(graph, metadata, "people", session_factory, coco_person=True)
            self.version += "-coco"
