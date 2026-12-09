"""Export the fine-tuned OIV7 model as the calculator/book assist detector.

Usage (from the repository root, with the backend venv active):
    python backend/scripts/export_assist_model.py path/to/proctor_objects.pt --out <classroom bundle folder>

Writes assist_objects.onnx and assist_objects.json into --out (ROOM_VISION_BUNDLE_PATH locally),
and an upload/ folder with the model split into parts under the Supabase free-tier 50 MB limit.
The backend picks the files up on restart: the fallback model and trained bundle both use them.
"""
import argparse
import hashlib
import json
import shutil
from pathlib import Path

import numpy as np

ap = argparse.ArgumentParser()
ap.add_argument('weights')
ap.add_argument('--out', required=True, help='classroom model bundle folder (ROOM_VISION_BUNDLE_PATH)')
ap.add_argument('--imgsz', type=int, default=640)
args = ap.parse_args()

from ultralytics import YOLO

CLASSES = ('phone', 'calculator', 'book')
model = YOLO(args.weights)
names = tuple(model.names[i] for i in sorted(model.names))
if names != CLASSES:
    raise SystemExit(f'Expected classes {CLASSES}, got {names}')

onnx_path = Path(model.export(format='onnx', imgsz=args.imgsz, dynamic=False, simplify=True, nms=False))
out = Path(args.out); out.mkdir(parents=True, exist_ok=True)
graph = out / 'assist_objects.onnx'
shutil.copy(onnx_path, graph)
digest = hashlib.sha256(graph.read_bytes()).hexdigest()
metadata = {
    'task': 'objects', 'classes': {str(i): n for i, n in enumerate(CLASSES)}, 'input_size': args.imgsz,
    'color': 'RGB', 'preprocess': 'square letterbox (padding 114) and FP32 /255',
    'postprocess': {'nms_in_graph': False, 'nms_iou': .5, 'max_det': 300},
    # None -> the backend's review floors apply (calculator .40, book .60, phone .50)
    'validation_thresholds': {n: {'threshold': None} for n in CLASSES},
    'source': Path(args.weights).name, 'role': 'calculator/book assist', 'sha256': digest,
}
(out / 'assist_objects.json').write_text(json.dumps(metadata, indent=2), encoding='utf-8')

# Smoke test with the backend's own loader
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.vision.classroom_onnx import cpu_session, load_assist
detector = load_assist(out, cpu_session)
detector.detect(np.zeros((720, 1280, 3), np.uint8))
print('assist model ready:', graph, 'sha256', digest)

# Railway: the private classroom-models bucket stores the graph as parts.
upload = out / 'upload'
upload.mkdir(exist_ok=True)
data, size, parts = graph.read_bytes(), 45_000_000, []
for index in range(0, len(data), size):
    chunk = data[index:index + size]
    (upload / f'assist_objects.onnx.part{len(parts)}').write_bytes(chunk)
    parts.append(hashlib.sha256(chunk).hexdigest())
shutil.copy(out / 'assist_objects.json', upload / 'assist_objects.json')
files = {name: hashlib.sha256((out / name).read_bytes()).hexdigest() for name in ('assist_objects.onnx', 'assist_objects.json')}
(upload / 'manifest.json').write_text(json.dumps({'files': files, 'parts': parts}, indent=2), encoding='utf-8')
pin = hashlib.sha256((upload / 'manifest.json').read_bytes()).hexdigest()
print(f'Upload {upload}/* to classroom-models/assist/{pin}/ and set ROOM_VISION_ASSIST_MANIFEST_SHA256={pin}')
