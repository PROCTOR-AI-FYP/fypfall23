"""Frame-local observations and anonymous tracks for a camera without a seat map."""
from dataclasses import asdict, dataclass
import time

from app.vision.phone import overlap

TRACK_MAX_AGE = 8.
TRACK_MIN_IOU = .30


@dataclass
class Track:
    box: tuple
    seen: float


class ClassroomOverview:
    def __init__(self, models, baseline=None, assist=None):
        self.models = models
        self.baseline = baseline
        # Calculator/book helper for the fallback path. Bundle models wrap it in AssistedObjects.
        self.assist = assist
        self.tracks = {}
        self.next_id = 0
        self.frame_shape = None
        self.detail_pass = 0

    @property
    def version(self):
        if self.models:
            return self.models.version
        return "public-baseline-assist" if self.assist else "public-baseline"

    def people_tracks(self, boxes, now):
        current = [box for box in boxes if box.label == "person"]
        self.tracks = {key:t for key,t in self.tracks.items() if now-t.seen <= TRACK_MAX_AGE}
        matches = [[key for key,t in self.tracks.items() if overlap(t.box, box.xyxy) >= TRACK_MIN_IOU]
                   for box in current]
        assigned = []
        new = {}
        for box, options in zip(current, matches):
            if len(options) == 1 and sum(options[0] in other for other in matches) == 1:
                ident = options[0]
            else:
                self.next_id += 1
                ident = self.next_id
                for key in options:
                    self.tracks.pop(key, None)
            new[ident] = Track(box.xyxy, now)
            assigned.append((ident, box))
        self.tracks.update(new)
        return assigned

    def scan(self, frame, *, now=None):
        from app.vision.classroom_onnx import Box, merge_assist, verify_preview_devices

        clock = time.monotonic()
        h, w = frame.shape[:2]
        if self.frame_shape != (h,w):
            self.tracks.clear()
            self.frame_shape = (h,w)
        if self.models is None:
            people, _, objects = self.baseline.detect(frame)
            if self.assist is not None:
                objects = merge_assist(objects, self.assist.detect(frame, book_preview=True))
            heads = []
        else:
            detectors = self.models.detectors
            people = detectors["people"].detect(frame)
            heads = detectors["heads"].detect(frame)
            detector = detectors["objects"]
            objects = detector.detect(frame, book_preview=True)
            if w >= 960:
                # Alternate overlapping native crops so nearby objects cannot
                # starve distant detail checks on the other side of the room.
                left, right = ((0, round(w*.60)), (round(w*.40), w))[self.detail_pass % 2]
                self.detail_pass += 1
                for box in detector.detect(frame[:,left:right], book_preview=True):
                    x1,y1,x2,y2 = box.xyxy
                    if (left and x1 <= 2) or (right < w and x2 >= right-left-2):
                        continue
                    coords = (x1+left,y1,x2+left,y2)
                    objects.append(Box(box.label, box.confidence, coords))
            kept = []
            objects.sort(key=lambda box: -box.confidence)
            for box in objects:
                if any(overlap(box.xyxy, other.xyxy, smaller=True) >= .75 for other in kept):
                    continue
                competing = any(
                    {box.label, other.label} == {"phone", "calculator"}
                    and overlap(box.xyxy, other.xyxy, smaller=True) >= .75 for other in objects
                )
                kept.append(Box("uncertain device", box.confidence, box.xyxy) if competing else box)
            objects = verify_preview_devices(detector, frame, kept)
            objects = [
                Box("uncertain device",box.confidence,box.xyxy)
                if box.label=="phone" and (self.baseline is None or
                                           not self.baseline.confirms_phone(frame,box.xyxy))
                else box for box in objects
            ]

        def wire(box, key, *, tentative=False):
            return {"track_id": key, "label": box.label,
                    "confidence": None if box.label == "uncertain device" else box.confidence,
                    "tentative": tentative,
                    "box": [min(1.,max(0.,v / (h if index % 2 else w))) for index,v in enumerate(box.xyxy)]}

        tracks = self.people_tracks(people, clock if now is None else now)
        book_floor = self.models.detectors["objects"].thresholds["book"] if self.models else .6
        faces = self.baseline.head_observations(frame, heads) if self.baseline else []
        reported_heads = []
        for face, pose in faces:
            reported_heads.append({**wire(face, len(reported_heads)), "pose": asdict(pose) if pose else None})
        for head in heads:
            if not any(overlap(head.xyxy, face.xyxy, smaller=True) >= .6 for face, _ in faces):
                reported_heads.append({**wire(head, len(reported_heads)), "pose": None})
        return {
            "people": [wire(box, key) for key,box in tracks],
            "heads": reported_heads,
            "objects": [wire(box, i, tentative=box.label == "book" and box.confidence < book_floor)
                        for i,box in enumerate(objects)],
            "model_version": self.version,
            "ai_seconds": time.monotonic() - clock,
        }
