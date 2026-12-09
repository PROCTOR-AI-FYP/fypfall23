"""Compact, public baseline for deployments without the trained bundle."""
from pathlib import Path
import math

import cv2
from app.vision.classroom_onnx import Box
from app.vision.head_pose import MediaPipePoseSource, pose_from_rotation
from app.vision.phone import overlap


class ClassroomBaseline:
    def __init__(self, object_path: Path, face_path: Path):
        import mediapipe as mp
        self.mp = mp
        base = mp.tasks.BaseOptions(model_asset_path=str(object_path))
        options = mp.tasks.vision.ObjectDetectorOptions(base_options=base, score_threshold=.24,
            max_results=80, category_allowlist=["person", "cell phone", "book"])
        self.objects = mp.tasks.vision.ObjectDetector.create_from_options(options)
        self.faces = MediaPipePoseSource(face_path, num_faces=32, max_dimension=1280, image_mode=True)

    def _detect(self, frame, offset_x=0, offset_y=0):
        h, w = frame.shape[:2]
        image = self.mp.Image(image_format=self.mp.ImageFormat.SRGB, data=cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
        found = []
        for item in self.objects.detect(image).detections:
            category, bbox = item.categories[0], item.bounding_box
            if not math.isfinite(category.score):
                continue
            x1,y1 = max(0,bbox.origin_x),max(0,bbox.origin_y)
            x2,y2 = min(w,bbox.origin_x+bbox.width),min(h,bbox.origin_y+bbox.height)
            if x2 <= x1 or y2 <= y1:
                continue
            name = category.category_name
            coords = (x1+offset_x,y1+offset_y,x2+offset_x,y2+offset_y)
            if name == "person" and category.score >= .30:
                found.append(Box(name,float(category.score),coords))
            elif name == "book" and category.score >= .40:
                found.append(Box(name,float(category.score),coords))
            elif name == "cell phone" and category.score >= .45:
                # This model has no calculator class. A rectangle it calls a
                # phone cannot distinguish an allowed calculator reliably.
                found.append(Box("uncertain device",float(category.score),coords))
        return found

    def confirms_phone(self, frame, box):
        h,w = frame.shape[:2]
        x1,y1,x2,y2 = box
        pad = max(16,.40*max(x2-x1,y2-y1))
        left,top = max(0,int(x1-pad)),max(0,int(y1-pad))
        right,bottom = min(w,int(x2+pad)+1),min(h,int(y2+pad)+1)
        return any(item.label=="uncertain device" and item.confidence>=.50 and overlap(box,item.xyxy)>=.4
                   for item in self._detect(frame[top:bottom,left:right],left,top))

    def detect(self, frame):
        h, w = frame.shape[:2]
        found = self._detect(frame)
        if w >= 640:
            # The 320px full-frame input can miss small subjects. Two native
            # horizontal views provide detail with bounded CPU work.
            for left,right in ((0,round(w*.57)),(round(w*.43),w)):
                for box in self._detect(frame[:,left:right],left):
                    x1,_,x2,_ = box.xyxy
                    if (left and x1<=left+2) or (right<w and x2>=right-2):
                        continue
                    found.append(box)
        kept = []
        for box in sorted(found,key=lambda item:-item.confidence):
            if not any(box.label==other.label and overlap(box.xyxy,other.xyxy,smaller=True)>=.70 for other in kept):
                kept.append(box)
        return [b for b in kept if b.label=="person"],[],[b for b in kept if b.label!="person"]

    def head_observations(self, frame, heads):
        h, w = frame.shape[:2]
        regions = []
        for head in sorted(heads, key=lambda box: -box.confidence)[:8]:
            x1,y1,x2,y2 = head.xyxy
            if x2-x1 < 60 or y2-y1 < 70:
                continue
            pad = .22 * max(x2-x1,y2-y1)
            regions.append((max(0,(x1-pad)/w),max(0,(y1-pad)/h),min(1,(x2+pad)/w),min(1,(y2+pad)/h)))
        observations = self.faces.estimate_all(frame, 0)
        if regions:
            unseen = [r for r in regions if not any(face.box and face.rotation is not None
                and overlap((r[0]*w,r[1]*h,r[2]*w,r[3]*h), face.box, smaller=True) >= .7 for face in observations)]
            observations.extend(self.faces.estimate_regions(frame, unseen, 0))
        elif not observations and not heads and w >= 640:
            observations = self.faces.estimate_regions(frame, [(0,0,.57,1),(.43,0,1,1)], 0)
        kept = []
        for face in sorted(observations, key=lambda item: item.rotation is None):
            if face.box is None or any(overlap(face.box, b.xyxy, smaller=True) >= .7 for b, _ in kept):
                continue
            pose = None
            if face.rotation is not None:
                try:
                    raw = pose_from_rotation(face.rotation)
                    if abs(raw.yaw) <= 55 and abs(raw.pitch) <= 55 and abs(raw.roll) <= 55:
                        pose = raw
                except ValueError:
                    pass
            kept.append((Box("face", None, tuple(face.box)), pose))
        return kept
