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
