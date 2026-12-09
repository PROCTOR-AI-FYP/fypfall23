"""Bounded server inference for authenticated browser-camera samples.

The browser owns camera capture; this service never opens a server webcam.
Runs are ephemeral, bound to the signed-in user and (for exams) the registered
student. Only server model observations can create object evidence.
"""
from __future__ import annotations

import asyncio
import logging
import math
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

from fastapi import HTTPException

from app.config import settings
from app.models import BehaviourType
from app.schemas import DetectionEventIn
from app.services.detection import DetectionConfig
from app.services.signal_policy import object_signal_score

logger = logging.getLogger('proctorai.device-camera')
MAX_IMAGE_BYTES = 1024 * 1024
IDLE_SECONDS = 90

def decode_frame(data: bytes):
    import cv2
    import numpy as np
    from PIL import Image
    from io import BytesIO
    if not data or len(data) > MAX_IMAGE_BYTES:
        raise HTTPException(413, 'Camera sample exceeds the 1 MB limit.')
    try:
        with Image.open(BytesIO(data)) as image:
            width, height = image.size
            if image.format != 'JPEG' or min(width, height) < 120 or max(width, height) > 1600 or width * height > 1920000:
                raise ValueError('Unsupported camera image')
        frame = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
        if frame is None:
            raise ValueError('Invalid camera image')
        return frame
    except Exception as exc:
        raise HTTPException(422, 'Send a valid JPEG camera sample, at most 1600 pixels per side.') from exc


@dataclass
class DeviceRun:
    owner_id: str
    session_id: str | None = None
    seat_number: int | None = None
    student_id: str | None = None
    run_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    touched: float = field(default_factory=time.monotonic)
    detector: object | None = None
    busy: bool = False
    stopped: bool = False
    frame_index: int = -1
    histories: dict = field(default_factory=dict)
    head: object | None = None
    head_busy: bool = False
    head_index: int = -1
    head_calibrate: bool = False
    head_verified_at: float = 0.
    head_score: float = 0.
    head_epoch: int = 0
    observed_at: float | None = None
    room: object | None = None
    classroom: object | None = None
    # Seat regions the teacher mapped over the whole-classroom view; alerts only.
    classroom_seats: object | None = None

    def observe(self, events, now: float, config: DetectionConfig) -> dict[str, float] | None:
        """Three consecutive recognitions; allow actual hosted inference latency."""
        current = {}
        if not math.isfinite(now):
            raise ValueError('Invalid observation time')
        if self.observed_at is not None and now <= self.observed_at:
            self.histories.clear()
        self.observed_at = now
        for event in events:
            if event.type not in ('PHONE_DETECTED','UNAUTHORISED_OBJECT'):
                continue
            # The policy scale cannot promote weak/unverified neural candidates.
            floor = .50 if event.type == 'PHONE_DETECTED' else .60
            if not math.isfinite(event.confidence) or not floor <= event.confidence <= 1:
                continue
            signal = BehaviourType(event.type)
            score = object_signal_score(event.type, event.confidence)
            if score >= config.thresholds[signal]:
                current[(event.type, event.track_id)] = score
        for key in list(self.histories):
            if key not in current:
                self.histories.pop(key)
        active = {}
        for key, confidence in current.items():
            history = self.histories.setdefault(key, [])
            if history and (now - history[-1][0] > 30 or
                            any(value < config.thresholds[BehaviourType(key[0])] for _,value in history)):
                history.clear()
            history.append((now, confidence))
            del history[:-20]
            while history and now - history[0][0] > 90:
                history.pop(0)
            if len(history) >= 3 and now - history[0][0] >= 3:
                active[key[0]] = max(active.get(key[0], 0.), sum(value for _, value in history) / len(history))
        return active or None


class DeviceCameraService:
    def __init__(self):
        self.runs: dict[str, DeviceRun] = {}
        self.model = None
        self.classroom_models = {}
        self.classroom_baseline = None
        self.classroom_assist = None
        self.classroom_load_lock = asyncio.Lock()
        self.inference_lock = asyncio.Lock()
        self.head_slots = asyncio.Semaphore(2)

    def start(self, owner_id, *, session_id=None, seat_number=None, student_id=None):
        now = time.monotonic()
        for key, run in list(self.runs.items()):
            if run.stopped or now - run.touched > IDLE_SECONDS:
                self.stop(run)
        for run in self.runs.values():
            if run.owner_id == owner_id and run.session_id == session_id:
                raise HTTPException(409, 'This camera is already open in another tab. Stop it there or retry after 90 seconds.')
        if len(self.runs) >= 16:
            raise HTTPException(429, 'Camera capacity is busy. Retry shortly.')
        run = DeviceRun(owner_id, session_id, seat_number, student_id)
        self.runs[run.run_id] = run
        return run

    def get(self, run_id, owner_id):
        run = self.runs.get(run_id)
        if run is None or run.owner_id != owner_id or run.stopped:
            raise HTTPException(404, 'Camera connection expired. Start the camera again.')
        if time.monotonic() - run.touched > IDLE_SECONDS:
            self.stop(run)
            raise HTTPException(410, 'Camera connection expired. Start the camera again.')
        run.touched = time.monotonic()
        return run

    def stop(self, run):
        run.stopped = True
        self.runs.pop(run.run_id, None)
        if run.room is not None:
            for target in run.room.seats.values():
                target.stopped = True
        if run.room is not None and not run.head_busy:
            run.room.close()
            run.room = None
        if run.head is not None and not run.head_busy:
            run.head.close()
            run.head = None

    def _head(self, run, data):
        from pathlib import Path
        from app.vision.head_pose import HeadPoseDetector, MediaPipePoseSource
        frame = decode_frame(data)
        path = Path(settings.device_camera_head_model_path)
        if not path.exists() and not settings.is_production:
            path = Path(__file__).resolve().parents[3] / 'ai-engine/models/face_landmarker.task'
        calibrate = run.head_calibrate
        run.head_calibrate = False
        if run.room is not None:
            states = run.room.heads(frame,path,calibrate)
            return frame, states
        if run.head is None:
            run.head = HeadPoseDetector(source=MediaPipePoseSource(path),max_gap=2.,reference_loss_seconds=4.)
        if calibrate:
            run.head.begin_calibration()
        run.head.process_frame(frame)
        state = run.head.status()
        run.head_verified_at = time.monotonic()
        run.head_score = .85 if state['sustained'] else 0.
        return frame, state

    async def verify_head(self, run, data, frame_index):
        if run.head_busy or self.head_slots.locked():
            raise HTTPException(429,'Head verifier busy; retry shortly.')
        if frame_index <= run.head_index:
            raise HTTPException(409,'Head sample is out of order.')
        run.head_busy = True
        run.head_index = frame_index
        epoch = run.head_epoch
        try:
            async with self.head_slots:
                task = asyncio.create_task(asyncio.to_thread(self._head,run,data))
                try:
                    result = await asyncio.shield(task)
                except asyncio.CancelledError:
                    await task
                    raise
            if run.stopped:
                raise HTTPException(410,'Camera was stopped.')
            if epoch != run.head_epoch:
                run.head_score = 0.
                if run.room is not None:
                    for target in run.room.seats.values():target.head_score = 0.
                raise HTTPException(429,'Neutral calibration changed during verification; retrying.')
            return result
        except HTTPException:
            raise
        except Exception as exc:
            run.head_score = 0.
            if run.room is not None:
                for target in run.room.seats.values():
                    target.head_score = 0.
            logger.exception('Head verification failed')
            raise HTTPException(503,'Head verification is unavailable; no head alert was saved.') from exc
        finally:
            run.head_busy = False
            if run.stopped and run.room is not None:
                run.room.close()
                run.room = None
            if run.stopped and run.head is not None:
                run.head.close()
                run.head = None

    def _infer(self, run, data):
        from app.vision.phone import PhoneDetector
        frame = decode_frame(data)
        if run.classroom is not None:
            return frame, run.classroom.scan(frame)
        room = run.room
        if room is not None and room.scanner is not None:
            return (frame, *room.objects(frame, None))
        self._load_model()
        if room is not None:
            return (frame, *room.objects(frame,self.model))
        if run.detector is None:
            run.detector = PhoneDetector(model=self.model, use_tiling=False, full_imgsz=640,
                                         min_hits=1, track_ttl=90)
        events = run.detector.process_frame(frame)
        height, width = frame.shape[:2]
        confirmed = {event.track_id for event in events}
        objects = []
        for track in run.detector._tracks:
            detection = track.detection
            if track.missed_frames or detection.confidence < run.detector.thresholds[detection.type]:
                continue
            objects.append(dict(label=detection.label, type=detection.type, confidence=detection.confidence,
                                track_id=track.id, confirmed=track.id in confirmed,
                                box=[v / (width if i % 2 == 0 else height) for i, v in enumerate(detection.box)]))
        return frame, events, objects, run.detector.last_inference_seconds

    async def prepare_classroom(self, mode):
        if mode == 'legacy':
            return None
        from app.vision.classroom_onnx import ClassroomModels
        preview_person = settings.room_vision_preview_person_onnx if mode == 'preview' else None
        checksum = settings.room_vision_preview_person_sha256 if mode == 'preview' else None
        key = (settings.room_vision_bundle_path, mode, preview_person, checksum)
        async with self.classroom_load_lock:
            try:
                if key not in self.classroom_models:
                    self.classroom_models[key] = await asyncio.to_thread(
                        ClassroomModels, key[0], live=mode == 'live',
                        preview_person=preview_person, preview_person_sha256=checksum
                    )
                return self.classroom_models[key]
            except Exception as exc:
                logger.exception('Could not load the trained classroom model bundle')
                raise HTTPException(503, 'The trained classroom models could not be loaded. Ask the administrator to check the model bundle and room vision settings.') from exc

    async def prepare_overview(self):
        from pathlib import Path
        from app.services.classroom_overview import ClassroomOverview

        bundle = Path(settings.room_vision_bundle_path) / 'manifest.json'
        models = await self.prepare_classroom('preview') if bundle.is_file() else None
        from app.vision.classroom_baseline import ClassroomBaseline

        async with self.classroom_load_lock:
            if self.classroom_baseline is None:
                path = Path(settings.device_camera_head_model_path)
                detector_path = Path(settings.classroom_baseline_model_path)
                if not path.exists() and not settings.is_production:
                    path = Path(__file__).resolve().parents[3] / 'public/vision/face_landmarker.task'
                if not detector_path.exists() and not settings.is_production:
                    detector_path = (Path(__file__).resolve().parents[3] /
                                     'ai-engine/.runtime/local-web/efficientdet_lite0.tflite')
                try:
                    self.classroom_baseline = await asyncio.to_thread(
                        ClassroomBaseline, detector_path, path
                    )
                except Exception as exc:
                    logger.exception('Could not load the classroom fallback model')
                    raise HTTPException(503, 'Classroom models could not be loaded.') from exc
            if models is None and self.classroom_assist is None:
                from app.vision.classroom_onnx import cpu_session, load_assist
                try:
                    self.classroom_assist = await asyncio.to_thread(
                        load_assist, settings.room_vision_bundle_path, lambda graph: cpu_session(graph, 4))
                except Exception:
                    # Monitoring continues on the fallback model alone.
                    logger.exception('Could not load the calculator/book assist model')
        return ClassroomOverview(models, self.classroom_baseline, None if models else self.classroom_assist)

    def _load_model(self):
        from app.vision.grounding import GroundingModel
        if self.model is None:
            from pathlib import Path
            model_path = Path(settings.device_camera_model_path)
            if not model_path.exists() and settings.app_env != 'production':
                local = Path(__file__).resolve().parents[3] / 'ai-engine/models/grounding-dino-tiny'
                if local.exists():
                    model_path = local
            self.model = GroundingModel(model_path)

    async def infer(self, run, data, frame_index):
        if run.busy or self.inference_lock.locked():
            raise HTTPException(429, 'Object checker is busy; the camera preview continues.', headers={'Retry-After': '1'})
        if frame_index <= run.frame_index:
            raise HTTPException(409, 'Camera sample is out of order.')
        run.busy = True
        run.frame_index = frame_index
        try:
            async with self.inference_lock:
                task = asyncio.create_task(asyncio.to_thread(self._infer, run, data))
                try:
                    result = await asyncio.shield(task)
                except asyncio.CancelledError:
                    # A browser disconnect cannot release the shared model lock
                    # while its CPU thread is still working.
                    await task
                    raise
            if run.stopped:
                raise HTTPException(410, 'Camera was stopped.')
            return result
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception('Device camera inference failed')
            raise HTTPException(503, 'Object model is unavailable. Retry shortly; head pose and preview remain on your device.') from exc
        finally:
            run.busy = False

    async def persist(self, run, frame, scores, config, conn, *, head_only=False, evidence=None):
        from app.redis_client import get_redis
        from app.services.detection import cooldown_key
        from app.services.storage import get_storage
        from app.routers.internal import save_detection
        import cv2
        if run.stopped:
            raise HTTPException(410, 'Camera was stopped.')
        scores = {k:v for k,v in scores.items() if v >= config.thresholds[BehaviourType(k)]}
        score = config.composite({BehaviourType(k): v for k, v in scores.items()})
        if score < .75:
            return None
        signals = sorted(scores)
        keys = [cooldown_key(run.session_id, run.seat_number) + ':device:' + signal for signal in signals]
        claim = str(uuid.uuid4())
        # Claim per signal in one atomic call. A combined object/head result
        # cannot bypass the head-only cooldown and create duplicate head cases.
        won = await get_redis().eval("local won={} for i,key in ipairs(KEYS) do if redis.call('SET',key,ARGV[1],'NX','EX',30) then table.insert(won,i) end end return won", len(keys), *keys, claim)
        if not won:
            return None
        claimed_keys = [keys[i-1] for i in won]
        scores = {signals[i-1]:scores[signals[i-1]] for i in won}
        score = config.composite({BehaviourType(k):v for k,v in scores.items()})
        async def release():
            await get_redis().eval("for _,key in ipairs(KEYS) do if redis.call('GET',key)==ARGV[1] then redis.call('DEL',key) end end return 1", len(claimed_keys), *claimed_keys, claim)
        if score < .75:
            await release()
            return None
        path = f'{settings.supabase_snapshot_bucket}/{run.session_id}/{uuid.uuid4()}.jpg'
        uploaded = False
        try:
            storage = get_storage()
            annotated = evidence if evidence is not None else (run.head.annotate_frame(frame) if head_only else run.detector.annotate_frame(frame))
            encoded, jpeg = cv2.imencode('.jpg', annotated, [cv2.IMWRITE_JPEG_QUALITY, 85])
            if not encoded:
                raise RuntimeError('Evidence encoding failed')
            await storage.upload(path, jpeg.tobytes(), 'image/jpeg')
            uploaded = True
            if run.stopped:
                raise HTTPException(410, 'Camera was stopped.')
            body = DetectionEventIn(session_id=run.session_id, seat_number=run.seat_number,
                                   behaviour_types=list(scores), per_signal=scores, composite_score=score,
                                   snapshot_path=path, detected_at=datetime.now(timezone.utc))
            return await save_detection(body, conn, expected_student_id=run.student_id,
                                        expected_invigilator_id=run.owner_id)
        except Exception:
            if uploaded:
                try:
                    await storage.delete([path])
                except Exception:
                    logger.exception('Could not remove an uncommitted camera snapshot')
            await release()
            raise


device_camera = DeviceCameraService()
