import asyncio
from types import SimpleNamespace

import numpy as np

from app.services.classroom_overview import ClassroomOverview
from app.vision.classroom_onnx import Box, verify_preview_devices
from tests.helpers import STUDENT_A_EMAIL, TEACHER_EMAIL, auth, login
from tests.test_device_camera import device, jpeg  # noqa: F401
from tests.test_detection_pipeline import active_session  # noqa: F401


def test_tracks_are_anonymous_stable_and_not_resurrected_after_ambiguity():
    scan = ClassroomOverview(None)
    left = Box('person', .9, (10,10,100,145))
    right = Box('person', .9, (180,10,290,150))
    assert [key for key,_ in scan.people_tracks([left,right], 1)] == [1,2]
    assert [key for key,_ in scan.people_tracks([right,left], 2)] == [2,1]
    overlap = Box('person', .85, (9,10,105,140))
    ids = [key for key,_ in scan.people_tracks([left,overlap,right], 3)]
    assert len(set(ids)) == 3 and 1 not in ids and ids[-1] == 2
    assert scan.people_tracks([],4) == []
    assert scan.people_tracks([right],20)[0][0] != 2


def test_phone_calculator_disagreement_is_not_labelled_phone():
    frame = np.zeros((320,320,3), np.uint8)
    phone = Box('phone',.92,(100,100,160,150))
    matcher = SimpleNamespace(detect=lambda _frame:[Box('calculator',.89,(24,24,84,74))])
    assert verify_preview_devices(matcher,frame,[phone])[0].label == 'uncertain device'


def test_wide_frame_checks_both_sides_for_small_objects_on_successive_samples():
    class DetailDetector:
        thresholds = {'book': .6}

        def detect(self, frame, **kwargs):
            if frame.shape[1] == 1200:
                return [Box('book', .91, (100,60,140,100))]
            return [Box('book', .85, (100,60,140,100))]

    empty = SimpleNamespace(detect=lambda frame: [])
    models = SimpleNamespace(version='test',detectors={'objects':DetailDetector(),'people':empty,'heads':empty})
    scan = ClassroomOverview(models)
    frame = np.zeros((360,1200,3), np.uint8)
    assert len(scan.scan(frame)['objects']) == 1
    assert [row['box'][0] for row in scan.scan(frame)['objects']] == [100/1200,580/1200]


async def test_classroom_runs_without_roster_and_cannot_create_student_case(
        client, admin_conn, active_session, device, monkeypatch):
    people = [Box('person',.9,(15,10,100,115)),Box('person',.82,(200,15,300,115))]
    base = SimpleNamespace(
        detect=lambda frame:(people,[],[Box('uncertain device',.9,(102,20,140,70))]),
        head_observations=lambda frame,heads:[],
    )
    async def prepare():
        return ClassroomOverview(None,base)
    from app.services.device_camera import DeviceCameraService
    monkeypatch.setattr(device,'prepare_overview',prepare)
    monkeypatch.setattr(device,'_infer',DeviceCameraService._infer.__get__(device))
    await admin_conn.execute('DELETE FROM seat_assignments WHERE session_id=$1::uuid',active_session)
    initial_cases = await admin_conn.fetchval('SELECT count(*) FROM cases')
    teacher = auth(await login(client,TEACHER_EMAIL))
    student = auth(await login(client,STUDENT_A_EMAIL))
    route = f'/api/sessions/{active_session}/device-camera/classroom/start'
    assert (await client.post(route,headers=student)).status_code == 403
    start = await client.post(route,headers=teacher)
    assert start.status_code == 201, start.text
    run = start.json()['run_id']
    assert device.runs[run].student_id is None
    url = f'/api/device-camera/{run}'
    image_headers = {**teacher,'Content-Type':'image/jpeg'}
    assert (await client.post(url+'/frame?frame_index=0',headers=image_headers,content=jpeg())).status_code == 409
    enqueue = await client.post(url+'/object-jobs?mode=classroom&frame_index=0',
                                headers=image_headers,content=jpeg())
    assert enqueue.status_code == 202, enqueue.text
    poll = url+'/object-jobs/'+enqueue.json()['job_id']
    assert (await client.get(poll,headers=student)).status_code == 404
    for _ in range(50):
        reply = await client.get(poll,headers=teacher)
        assert reply.status_code == 200, reply.text
        if reply.json()['state'] == 'complete':
            break
        await asyncio.sleep(.02)
    result = reply.json()['result']
    assert [p['track_id'] for p in result['people']] == [1,2]
    assert all('student_id' not in p and 'seat_number' not in p for p in result['people'])
    assert result['objects'][0]['label'] == 'uncertain device'
    assert result['objects'][0]['confidence'] is None
    assert await admin_conn.fetchval('SELECT count(*) FROM cases') == initial_cases

    await admin_conn.execute("UPDATE exam_sessions SET status='completed' WHERE id=$1::uuid",active_session)
    assert (await client.get(poll,headers=teacher)).status_code == 409
    assert (await client.get(poll,headers=teacher)).status_code == 404


def test_fallback_phone_is_a_phone_and_assist_relabels_calculators_and_adds_books():
    phone, lookalike = Box('phone', .57, (10,10,50,90)), Box('phone', .70, (200,10,240,90))
    base = SimpleNamespace(detect=lambda frame:([],[],[phone, lookalike]), head_observations=lambda frame,heads:[])
    assist = SimpleNamespace(detect=lambda frame, **kw:[
        Box('calculator', .66, (202,12,242,88)), Box('book', .75, (100,100,180,160)), Box('phone', .9, (400,10,440,90))])
    result = ClassroomOverview(None, base, assist).scan(np.zeros((320,640,3), np.uint8))
    assert result['model_version'] == 'public-baseline-assist'
    found = sorted((o['label'], o['confidence'], o['tentative']) for o in result['objects'])
    # the assist model never adds phones: the existing model owns phone decisions
    assert found == [('book', .75, False), ('calculator', .66, False), ('phone', .57, False)]
    assert ClassroomOverview(None, base).scan(np.zeros((320,640,3), np.uint8))['objects'][1]['label'] == 'phone'


SEATS = [{'seat_number':14,'box':[0,0,.48,1]}, {'seat_number':25,'box':[.52,0,1,1]}]


async def classroom_check(client, run, headers, index):
    url = f'/api/device-camera/{run}'
    enqueue = await client.post(url+f'/object-jobs?mode=classroom&frame_index={index}',
                                headers={**headers,'Content-Type':'image/jpeg'},content=jpeg())
    assert enqueue.status_code == 202, enqueue.text
    for _ in range(100):
        reply = await client.get(url+'/object-jobs/'+enqueue.json()['job_id'],headers=headers)
        assert reply.status_code == 200, reply.text
        if reply.json()['state'] == 'complete':
            return reply.json()['result']
        await asyncio.sleep(.02)
    raise AssertionError('classroom check did not finish')


async def test_whole_classroom_alerts_only_for_mapped_seats(client, admin_conn, active_session, device, monkeypatch):
    from app.services import storage
    from app.services.device_camera import DeviceCameraService, time
    from tests.test_room_camera import add_second_student
    saved = {}
    class Storage:
        async def upload(self,path,data,kind): saved[path] = data
        async def delete(self,paths):
            for path in paths: saved.pop(path,None)
    monkeypatch.setattr(storage,'get_storage',lambda:Storage())
    await add_second_student(admin_conn,active_session)
    # jpeg() is 640x360: seat 14 is the left half, seat 25 the right half
    objects = [Box('phone',.9,(30,40,80,120)),        # seat 14
               Box('book',.8,(400,40,480,120)),        # seat 25
               Box('phone',.9,(300,40,340,120))]       # the aisle between seats
    base = SimpleNamespace(detect=lambda frame:([],[],list(objects)), head_observations=lambda frame,heads:[])
    async def prepare():
        return ClassroomOverview(None,base)
    monkeypatch.setattr(device,'prepare_overview',prepare)
    monkeypatch.setattr(device,'_infer',DeviceCameraService._infer.__get__(device))
    teacher = auth(await login(client,TEACHER_EMAIL))
    run = (await client.post(f'/api/sessions/{active_session}/device-camera/classroom/start',headers=teacher)).json()['run_id']

    # the stream works before any seat is mapped, without alerts
    first = await classroom_check(client, run, teacher, 0)
    assert len(first['objects']) == 3 and first['alerts'] == [] and first['mapped_seats'] == 0

    seats = f'/api/device-camera/{run}/classroom/seats'
    student = auth(await login(client,STUDENT_A_EMAIL))
    assert (await client.put(seats,headers=student,json={'regions':SEATS})).status_code == 403
    unknown = await client.put(seats,headers=teacher,json={'regions':[{'seat_number':99,'box':[0,0,.4,1]}]})
    assert unknown.status_code == 409 and '99' in unknown.json()['detail']
    mapped = await client.put(seats,headers=teacher,json={'regions':SEATS})
    assert mapped.status_code == 200 and mapped.json() == {'mapped_seats':2,'assigned_seats':2}

    # two earlier recognitions per seat, then one live frame completes the evidence
    targets = device.runs[run].classroom_seats.seats
    now = time.monotonic()
    targets[14].histories[('PHONE_DETECTED','classroom:14:phone')] = [(now-4,.96),(now-2,.96)]
    targets[25].histories[('UNAUTHORISED_OBJECT','classroom:25:book')] = [(now-4,.88),(now-2,.88)]
    result = await classroom_check(client, run, teacher, 1)
    assert result['alert_error'] is None, result
    assert sorted(a['seat_number'] for a in result['alerts']) == [14,25]
    assert len(result['detections']) == 2
    assert [o['seat_number'] for o in result['objects']] == [14,25,None]
    rows = await admin_conn.fetch('''SELECT seat_number,behaviour_types,snapshot_path FROM detection_events
        WHERE session_id=$1::uuid ORDER BY seat_number''',active_session)
    assert [(r['seat_number'],list(r['behaviour_types'])) for r in rows] == [(14,['PHONE_DETECTED']),(25,['UNAUTHORISED_OBJECT'])]
    import cv2
    for row in rows:
        image = cv2.imdecode(np.frombuffer(saved[row['snapshot_path']],np.uint8),cv2.IMREAD_COLOR)
        assert image.shape[1] < 340  # evidence holds only that student's seat region

    # a roster change pauses alerts but keeps the stream running
    await admin_conn.execute('DELETE FROM seat_assignments WHERE session_id=$1::uuid AND seat_number=25',active_session)
    paused = await classroom_check(client, run, teacher, 2)
    assert paused['mapped_seats'] == 0 and paused['alerts'] == [] and 'Map the seats again' in paused['alert_error']
    assert len(paused['objects']) == 3
    assert await admin_conn.fetchval('SELECT count(*) FROM detection_events WHERE session_id=$1::uuid',active_session) == 2
