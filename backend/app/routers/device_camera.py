"""Browser camera capture with the same cookie, role, seat and case permissions."""
import asyncio
from contextlib import asynccontextmanager
import logging
import time
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.config import settings
from app.db import acquire_connection
from app.deps import CurrentUser, resolve_session_user
from app.models import Role, BehaviourType
from app.routers.sessions import _visible_session
from app.services.device_camera import MAX_IMAGE_BYTES, decode_frame, device_camera
from app.services.device_camera_jobs import object_jobs
from app.services.detection import get_detection_config
from app.services.room_camera import RoomStart, RoomState, assign_box

@asynccontextmanager
async def object_job_lifespan(app):
    try:
        yield
    finally:
        await object_jobs.close()


router = APIRouter(tags=['device camera'], lifespan=object_job_lifespan)
logger = logging.getLogger('proctorai.device-camera')
async def authenticated(request: Request):
    async with acquire_connection() as conn:
        return await resolve_session_user(conn, request.cookies.get(settings.session_cookie_name))


async def teacher(user: CurrentUser = Depends(authenticated)):
    if user.role != Role.TEACHER:
        raise HTTPException(403, 'Only the assigned invigilator can capture exam evidence.')
    return user


class DeviceStart(BaseModel):
    seat_number: int = Field(ge=1, le=1000)


def enabled():
    if not settings.device_camera_enabled:
        raise HTTPException(503, 'Device camera monitoring is disabled.')


async def verify_exam(conn, session_id, user, seat, expected_student_id=None):
    if user.role != Role.TEACHER:
        raise HTTPException(403, 'Only the assigned invigilator can capture exam evidence.')
    session = await _visible_session(conn, UUID(session_id), user)
    if session['status'] != 'in_progress':
        raise HTTPException(409, 'This exam session is not in progress. Camera stopped.')
    student = await conn.fetchval('''SELECT sa.student_id FROM seat_assignments sa JOIN users u ON u.id=sa.student_id
        WHERE sa.session_id=$1 AND sa.seat_number=$2 AND u.status='active' AND u.deleted_at IS NULL''', UUID(session_id), seat)
    if student is None or (expected_student_id is not None and str(student) != expected_student_id):
        raise HTTPException(409, 'The registered student seat assignment changed. Camera stopped.')
    return str(student)


async def room_students(conn, session_id, user):
    session = await _visible_session(conn, UUID(session_id), user)
    if session['status'] != 'in_progress':
        raise HTTPException(409, 'This exam is not in progress. Camera stopped.')
    rows = await conn.fetch('''SELECT sa.seat_number,sa.student_id FROM seat_assignments sa
        JOIN users u ON u.id=sa.student_id WHERE sa.session_id=$1 AND u.role='student'
        AND u.status='active' AND u.deleted_at IS NULL ORDER BY sa.seat_number''', UUID(session_id))
    return {r['seat_number']:str(r['student_id']) for r in rows}


async def verify_room(conn, run, user):
    if user.role != Role.TEACHER:
        raise HTTPException(403, 'Only the assigned invigilator can monitor this room.')
    if run.room is None:
        raise HTTPException(409, 'Start whole-room monitoring before sending room frames.')
    students = await room_students(conn, run.session_id, user)
    if students != run.room.students:
        raise HTTPException(409, 'The CSV roster changed. Remap the classroom and restart monitoring.')


async def verify_classroom(conn, session_id, user):
    if user.role != Role.TEACHER:
        raise HTTPException(403, 'Only the assigned invigilator can monitor this room.')
    session = await _visible_session(conn, UUID(session_id), user)
    if session['status'] != 'in_progress':
        raise HTTPException(409, 'This exam is no longer in progress.')


@router.post('/api/sessions/{session_id}/device-camera/classroom/start', status_code=201)
async def classroom_start(session_id: UUID, user: CurrentUser = Depends(teacher)):
    enabled()
    async with acquire_connection() as conn:
        await verify_classroom(conn, str(session_id), user)
    overview = await device_camera.prepare_overview()
    async with acquire_connection() as conn:
        await verify_classroom(conn, str(session_id), user)
    run = device_camera.start(user.user_id, session_id=str(session_id))
    run.classroom = overview
    return {'run_id': run.run_id, 'model_version': overview.version}


@router.put('/api/device-camera/{run_id}/classroom/seats')
async def classroom_seats(run_id: UUID, body: RoomStart, user: CurrentUser = Depends(teacher)):
    """Seat regions over the whole-classroom view. The stream stays whole-room;
    only detections inside a mapped seat with an assigned student can alert."""
    enabled()
    run = device_camera.get(str(run_id), user.user_id)
    if run.classroom is None:
        raise HTTPException(409, 'Start a whole-classroom camera first.')
    async with acquire_connection() as conn:
        students = await room_students(conn, run.session_id, user)
    unknown = sorted({region.seat_number for region in body.regions} - set(students))
    if unknown:
        raise HTTPException(409, 'No active student is assigned to seat ' + ', '.join(map(str, unknown)) + ' in this exam.')
    run.classroom_seats = RoomState.create(run, body.regions, {r.seat_number: students[r.seat_number] for r in body.regions})
    return {'mapped_seats': len(body.regions), 'assigned_seats': len(students)}


CLASSROOM_SIGNALS = {'phone': 'PHONE_DETECTED', 'book': 'UNAUTHORISED_OBJECT'}


async def classroom_alerts(run, request, frame, result):
    """Attribute whole-classroom detections to mapped seats and save review alerts."""
    from app.vision.phone import DetectionEvent
    async with acquire_connection() as conn:
        current = await resolve_session_user(conn, request.cookies.get(settings.session_cookie_name))
        students = await room_students(conn, run.session_id, current)
        config = await get_detection_config(conn)
    if run.classroom_seats is None and len(students) == 1:
        # One assigned student: the whole frame is unambiguously their seat.
        from app.services.room_camera import CameraRegion
        seat, student = next(iter(students.items()))
        run.classroom_seats = RoomState.create(run, [CameraRegion(seat_number=seat, box=[0, 0, 1, 1])], {seat: student})
    seats = run.classroom_seats
    idle = {'alerts': [], 'detections': [], 'alert_error': None, 'reviews': [],
            'mapped_seats': 0 if seats is None else len(seats.seats)}
    if seats is None:
        return idle
    if any(students.get(seat) != student for seat, student in seats.students.items()):
        # Keep the stream; a stale map must not attribute evidence to the wrong student.
        run.classroom_seats = None
        return {**idle, 'mapped_seats': 0,
                'alert_error': 'The seating plan changed. Map the seats again to resume alerts.'}
    now = time.monotonic()
    grouped = {seat: [] for seat in seats.seats}
    verified = []
    for obj in result['objects']:
        seat = assign_box(obj['box'], seats.regions)
        obj['seat_number'] = seat
        signal = CLASSROOM_SIGNALS.get(obj['label'])
        if signal is None or seat is None or obj['tentative'] or obj['confidence'] is None:
            continue
        grouped[seat].append(DetectionEvent(signal, obj['confidence'], now, tuple(obj['box']),
                                            obj['label'], f"classroom:{seat}:{obj['label']}"))
        verified.append(obj)
    alerts, errors, reviews = [], [], []
    for seat, target in seats.seats.items():
        scores = target.observe(grouped[seat], now, config)
        alert, error = None, None
        if scores:
            alert, error = await save_alert(target, request, frame, scores,
                                            evidence=seats.evidence(frame, seat, objects=verified))
        observations = min(3, max((len(h) for h in target.histories.values()), default=0))
        status = 'failed' if error else 'saved' if alert else 'cooldown' if scores else 'confirming' if observations else 'clear'
        reviews.append({'seat_number': seat, 'observations': observations, 'status': status})
        if alert:
            alerts.append(alert)
        if error:
            errors.append(error)
    return {'alerts': alerts, 'detections': await committed_detections(alerts, request),
            'alert_error': next(iter(errors), None), 'reviews': reviews, 'mapped_seats': len(seats.seats)}


@router.post('/api/sessions/{session_id}/device-camera/room/start', status_code=201)
async def room_start(session_id: UUID, body: RoomStart, user: CurrentUser = Depends(teacher)):
    enabled()
    async with acquire_connection() as conn:
        students = await room_students(conn,str(session_id),user)
    if not students or set(students) != {r.seat_number for r in body.regions}:
        raise HTTPException(409, 'Map every active CSV student seat once before starting room monitoring.')
    mode = settings.room_vision_mode
    models = await device_camera.prepare_classroom(mode)
    if models is not None:
        async with acquire_connection() as conn:
            if students != await room_students(conn,str(session_id),user):
                raise HTTPException(409, 'The CSV roster changed. Remap the classroom and restart monitoring.')
    run = device_camera.start(user.user_id,session_id=str(session_id))
    run.room = RoomState.create(run,body.regions,students)
    if models is not None:
        from app.services.classroom_scan import ClassroomScan
        run.room.scanner = ClassroomScan(models)
    run.room.mode = mode
    return {'run_id':run.run_id,'mapped_seats':len(students),'mode':mode,
            'model_version':models.version if models is not None else None}


@router.get('/api/sessions/{session_id}/device-camera/seats')
async def seats(session_id: UUID, user: CurrentUser = Depends(teacher)):
    enabled()
    async with acquire_connection() as conn:
        await _visible_session(conn, session_id, user)
        rows = await conn.fetch('''SELECT sa.seat_number,u.full_name AS student_name,u.registration_or_employee_no AS registration_no
            FROM seat_assignments sa JOIN users u ON u.id=sa.student_id WHERE sa.session_id=$1
            AND u.status='active' AND u.deleted_at IS NULL ORDER BY sa.seat_number''', session_id)
    return [dict(row) for row in rows]


@router.post('/api/sessions/{session_id}/device-camera/start', status_code=201)
async def start(session_id: UUID, body: DeviceStart, user: CurrentUser = Depends(teacher)):
    enabled()
    async with acquire_connection() as conn:
        student = await verify_exam(conn, str(session_id), user, body.seat_number)
    run = device_camera.start(user.user_id, session_id=str(session_id), seat_number=body.seat_number, student_id=student)
    return {'run_id': run.run_id}


@router.post('/api/device-camera/check/start', status_code=201)
async def check_start(user: CurrentUser = Depends(authenticated)):
    enabled()
    # A personal equipment check cannot create evidence, cases or notifications.
    return {'run_id': device_camera.start(user.user_id).run_id}


@router.post('/api/device-camera/{run_id}/stop', status_code=204)
async def stop(run_id: UUID, user: CurrentUser = Depends(authenticated)):
    run = device_camera.get(str(run_id), user.user_id)
    device_camera.stop(run)
    object_jobs.discard_run(run.run_id)

async def camera_sample(request: Request):
    if request.headers.get('content-type', '').split(';')[0] != 'image/jpeg':
        raise HTTPException(415, 'Camera samples must be JPEG images.')
    chunks = bytearray()
    async for chunk in request.stream():
        chunks.extend(chunk)
        if len(chunks) > MAX_IMAGE_BYTES:
            raise HTTPException(413, 'Camera sample exceeds the 1 MB limit.')
    return bytes(chunks)

async def save_alert(run, request, image, scores, *, head_only=False, evidence=None):
    if not run.session_id or not scores:
        return None, None
    async with acquire_connection() as conn:
        current = await resolve_session_user(conn, request.cookies.get(settings.session_cookie_name))
        await verify_exam(conn, run.session_id, current, run.seat_number, run.student_id)
        config = await get_detection_config(conn)
        try:
            case = await device_camera.persist(run,image,scores,config,conn,head_only=head_only,evidence=evidence)
            if case:
                from app.sockets import emit_sync
                try:
                    await emit_sync()
                except Exception:
                    logger.exception('Saved case %s; live refresh notification failed',case.id)
            return case.model_dump(mode='json') if case else None, None
        except HTTPException:
            raise
        except Exception:
            logger.exception('Could not persist device-camera evidence for run %s', run.run_id)
            return None, 'Detection worked, but evidence could not be saved. Monitoring will retry.'


async def committed_detections(alerts, request):
    """Return committed alert rows for immediate first-party feed delivery.

    This is the same authorized wire format as REST/Socket.IO. Browser head
    measurements cannot create these rows, and a revoked teacher gets no data.
    """
    if not alerts:
        return []
    from app.routers.detections import DETECTION_SELECT, row_to_detection
    async with acquire_connection() as conn:
        current = await resolve_session_user(conn,request.cookies.get(settings.session_cookie_name))
        if current.role != Role.TEACHER:
            raise HTTPException(403,'Exam monitoring access changed.')
        rows = await conn.fetch(DETECTION_SELECT+'''
            WHERE c.id=ANY($1::uuid[]) AND s.invigilator_id=$2::uuid
            ORDER BY de.detected_at DESC''',[UUID(alert['id']) for alert in alerts],current.user_id)
    return [row_to_detection(row).model_dump(mode='json') for row in rows]

@router.post('/api/device-camera/{run_id}/head/calibrate', status_code=204)
async def calibrate_head(run_id: UUID, user: CurrentUser = Depends(teacher)):
    enabled()
    run = device_camera.get(str(run_id),user.user_id)
    if run.classroom is not None:
        raise HTTPException(409, 'Head visibility in the classroom feed needs no calibration.')
    if not run.session_id:
        raise HTTPException(409,'Server head verification requires an active exam.')
    async with acquire_connection() as conn:
        if run.room is not None:
            await verify_room(conn,run,user)
            for target in run.room.seats.values():
                target.head_score = 0.
        else:
            await verify_exam(conn,run.session_id,user,run.seat_number,run.student_id)
    run.head_calibrate = True
    run.head_epoch += 1
    run.head_score = 0.

@router.post('/api/device-camera/{run_id}/head/frame')
async def head_frame(run_id: UUID, request: Request, frame_index: int = Query(ge=0), user: CurrentUser = Depends(teacher)):
    enabled()
    run = device_camera.get(str(run_id),user.user_id)
    if run.classroom is not None:
        raise HTTPException(409, 'Use the whole-classroom endpoint for this camera.')
    if run.room is not None:
        raise HTTPException(409,'Use room verification for this camera.')
    if not run.session_id:
        raise HTTPException(409,'Server head verification requires an active exam.')
    async with acquire_connection() as conn:
        await verify_exam(conn,run.session_id,user,run.seat_number,run.student_id)
    image,state = await device_camera.verify_head(run,await camera_sample(request),frame_index)
    async with acquire_connection() as conn:
        current = await resolve_session_user(conn, request.cookies.get(settings.session_cookie_name))
        await verify_exam(conn,run.session_id,current,run.seat_number,run.student_id)
        config = await get_detection_config(conn)
    signal = 'HEAD_POSE_VIOLATION'
    scores = {signal:run.head_score} if run.head_score >= config.thresholds[BehaviourType(signal)] else {}
    alert,error = await save_alert(run,request,image,scores,head_only=True)
    return {'head':state,'alert':alert,'detections':await committed_detections([alert] if alert else [],request),'alert_error':error,
            'review_enabled':bool(scores)}


@router.post('/api/device-camera/{run_id}/frame')
async def frame(run_id: UUID, request: Request,
                frame_index: int = Query(ge=0), head_sustained: bool = Query(False),
                user: CurrentUser = Depends(authenticated)):
    enabled()
    run = device_camera.get(str(run_id), user.user_id)
    if run.classroom is not None:
        raise HTTPException(409, 'Use whole-classroom monitoring for this camera.')
    if run.room is not None:
        raise HTTPException(409,'Use room monitoring for this camera.')
    if run.session_id:
        async with acquire_connection() as conn:
            await verify_exam(conn, run.session_id, user, run.seat_number, run.student_id)
    data = await camera_sample(request)
    # Match head context to capture, not to a later pose after slow inference.
    captured_head = request.scope.get('proctorai_object_head_context')
    if captured_head is None:
        sampled_head_score = run.head_score if time.monotonic()-run.head_verified_at < 1 else 0.
        head_epoch = run.head_epoch
    else:
        head_epoch, sampled_head_score = captured_head
    scene, events, objects, seconds = await device_camera.infer(run, data, frame_index)
    alert = None
    alert_error = None
    observations = 0
    if run.session_id:
        # Re-check after inference: an exam/assignment/account can change while
        # the model works. Never keep a DB connection during expensive inference.
        async with acquire_connection() as conn:
            current = await resolve_session_user(conn, request.cookies.get(settings.session_cookie_name))
            await verify_exam(conn, run.session_id, current, run.seat_number, run.student_id)
            config = await get_detection_config(conn)
            scores = run.observe(events, time.monotonic(), config)
            observations = min(3,max((len(history) for history in run.histories.values()),default=0))
            if scores:
                # Only recently image-verified head pose can accompany objects.
                if head_epoch == run.head_epoch and sampled_head_score >= config.thresholds[BehaviourType.HEAD_POSE_VIOLATION]:
                    scores['HEAD_POSE_VIOLATION'] = sampled_head_score
        alert,alert_error = await save_alert(run,request,scene,scores)
    return {'objects': objects, 'ai_seconds': seconds, 'frame_index': frame_index,
            'alert': alert, 'detections':await committed_detections([alert] if alert else [],request), 'alert_error': alert_error,
            'review_observations': observations}


@router.post('/api/device-camera/{run_id}/room/head/frame')
async def room_head_frame(run_id: UUID, request: Request, frame_index: int = Query(ge=0),
                          user: CurrentUser = Depends(teacher)):
    enabled()
    run = device_camera.get(str(run_id),user.user_id)
    if run.classroom is not None:
        raise HTTPException(409, 'Use the whole-classroom endpoint for this camera.')
    async with acquire_connection() as conn:
        await verify_room(conn,run,user)
    image,states = await device_camera.verify_head(run,await camera_sample(request),frame_index)
    async with acquire_connection() as conn:
        current = await resolve_session_user(conn,request.cookies.get(settings.session_cookie_name))
        await verify_room(conn,run,current)
    # A fixed classroom camera sees different neutral angles at different seats.
    # These observations help inspect camera coverage but carry no case weight.
    for state in states:
        state['review_enabled'] = False
    return {'seats':states,'alerts':[],'detections':[],'alert_error':None,
            'image_size':[image.shape[1],image.shape[0]]}


@router.post('/api/device-camera/{run_id}/room/frame')
async def room_frame(run_id: UUID, request: Request, frame_index: int = Query(ge=0),
                     user: CurrentUser = Depends(teacher)):
    enabled()
    run = device_camera.get(str(run_id),user.user_id)
    async with acquire_connection() as conn:
        await verify_room(conn,run,user)
        room = run.room
    if room.frame_lock.locked():
        raise HTTPException(429, 'The previous room sample is still being processed.', headers={'Retry-After':'1'})
    async with room.frame_lock:
        return await process_room_sample(run, request, frame_index)


async def process_room_sample(run, request, frame_index):
    scene,target,events,objects,seconds,warning = await device_camera.infer(run,await camera_sample(request),frame_index)
    async with acquire_connection() as conn:
        current = await resolve_session_user(conn,request.cookies.get(settings.session_cookie_name))
        await verify_room(conn,run,current)
        room = run.room
        config = await get_detection_config(conn) if room.mode != 'preview' else None
    if run.stopped:
        raise HTTPException(410, 'Camera was stopped.')
    scan = room.scanner
    tracking = scan.status if scan is not None else None
    if room.mode == 'preview':
        return {'objects':objects,'ai_seconds':seconds,'frame_index':frame_index,'alert':None,
                'alerts':[],'detections':[],'alert_error':None,'warning':warning,
                'checked_seat':None,'mapped_seats':len(room.seats),'reviews':[],
                'review_observations':0,'review_status':'preview','tracking':tracking}
    whole_room = target is None
    batches = [(target,events)] if target is not None else [(room.seats[seat],sample) for seat,sample in events.items()]
    alerts,errors,reviews = [],[],[]
    for target,observations_in_frame in batches:
        scores = target.observe(observations_in_frame,time.monotonic(),config)
        alert,error = (None, None)
        if scores:
            alert,error = await save_alert(target,request,scene,scores,
                evidence=room.evidence(scene,target.seat_number,objects=objects))
        observations = min(3,max((len(h) for h in target.histories.values()),default=0))
        if error:
            decision = 'failed'
        elif alert:
            decision = 'saved'
        elif scores:
            decision = 'cooldown' if config.composite({BehaviourType(k):v for k,v in scores.items()})>=.75 else 'below_review_cutoff'
        else:
            decision = 'confirming' if observations else 'below_signal_threshold' if any(o['seat_number']==target.seat_number for o in objects) else 'no_verified_object'
        reviews.append({'seat_number':target.seat_number,'observations':observations,'status':decision})
        if alert:alerts.append(alert)
        if error:errors.append(error)
    priority = ['failed','saved','confirming','cooldown','below_review_cutoff','below_signal_threshold','no_verified_object']
    review_status = min((r['status'] for r in reviews),key=priority.index,default='no_verified_object')
    return {'objects':objects,'ai_seconds':seconds,'frame_index':frame_index,
            'alert':next(iter(alerts),None),'alerts':alerts,'detections':await committed_detections(alerts,request),'alert_error':next(iter(errors),None),
            'warning':warning,'checked_seat':None if whole_room else batches[0][0].seat_number,
            'mapped_seats':len(room.seats),'reviews':reviews,'tracking':tracking,
            'review_observations':max((r['observations'] for r in reviews),default=0),'review_status':review_status}


async def authorize_object_run(run, user, mode):
    if mode == 'classroom':
        if run.classroom is None:
            raise HTTPException(409, 'Start a whole-classroom camera first.')
        async with acquire_connection() as conn:
            await verify_classroom(conn, run.session_id, user)
    elif run.classroom is not None:
        raise HTTPException(409, 'Use whole-classroom monitoring for this camera.')
    elif mode == 'room':
        async with acquire_connection() as conn:
            await verify_room(conn, run, user)
    elif run.room is not None:
        raise HTTPException(409, 'Use room monitoring for this camera.')
    elif run.session_id:
        async with acquire_connection() as conn:
            await verify_exam(conn, run.session_id, user, run.seat_number, run.student_id)


def detached_sample(request, data, captured_head):
    """Own the JPEG and cookie independently of the completed POST request."""
    headers = [(b'content-type', b'image/jpeg')]
    headers.extend((key, bytes(value)) for key, value in request.scope['headers']
                   if key.lower() == b'cookie')
    scope = {'type': 'http', 'method': 'POST', 'path': request.url.path,
             'headers': headers, 'query_string': b'',
             'proctorai_object_head_context': captured_head}
    delivered = False

    async def receive():
        nonlocal delivered
        if delivered:
            return {'type': 'http.request', 'body': b'', 'more_body': False}
        delivered = True
        return {'type': 'http.request', 'body': data, 'more_body': False}

    return Request(scope, receive)


@router.post('/api/device-camera/{run_id}/object-jobs', status_code=202)
async def start_object_job(run_id: UUID, request: Request,
                           frame_index: int = Query(ge=0, le=2147483647),
                           mode: Literal['single', 'room', 'classroom'] = Query('single'),
                           user: CurrentUser = Depends(authenticated)):
    enabled()
    run = device_camera.get(str(run_id), user.user_id)
    await authorize_object_run(run, user, mode)
    object_jobs.ensure_available(run, frame_index)
    if run.busy or device_camera.inference_lock.locked():
        raise HTTPException(429, 'Object checker is busy; the camera preview continues.',
                            headers={'Retry-After': '1'})
    data = await camera_sample(request)
    captured_head = None
    if mode == 'single':
        now = time.monotonic()
        captured_head = (run.head_epoch,
                         run.head_score if now - run.head_verified_at < 1 else 0.)
    # Reject malformed/oversized images before accepting background work.
    await asyncio.to_thread(decode_frame, data)
    sample = detached_sample(request, data, captured_head)

    async def check():
        current = await authenticated(sample)
        if mode == 'classroom':
            await authorize_object_run(run, current, mode)
            image, result = await device_camera.infer(run, data, frame_index)
            await authorize_object_run(run, await authenticated(sample), mode)
            return {**result, **await classroom_alerts(run, sample, image, result), 'frame_index': frame_index}
        if mode == 'room':
            return await room_frame(run_id, sample, frame_index, current)
        return await frame(run_id, sample, frame_index, False, current)

    job = object_jobs.submit(run, frame_index, check, lambda: device_camera.stop(run))
    return {'job_id': job.job_id, 'state': 'running'}


@router.get('/api/device-camera/{run_id}/object-jobs/{job_id}')
async def object_job_result(run_id: UUID, job_id: UUID,
                            user: CurrentUser = Depends(authenticated)):
    enabled()
    run = device_camera.get(str(run_id), user.user_id)
    try:
        mode = 'classroom' if run.classroom is not None else 'room' if run.room is not None else 'single'
        await authorize_object_run(run, user, mode)
    except HTTPException:
        device_camera.stop(run)
        object_jobs.discard_run(run.run_id)
        raise
    job = object_jobs.get(str(job_id), run, user.user_id)
    if job.error is not None:
        raise HTTPException(job.error.status_code, job.error.detail, headers=job.error.headers)
    if job.result is not None:
        return {'state': 'complete', 'result': job.result}
    return {'state': 'running'}
