import hashlib
import json
from types import SimpleNamespace

import numpy as np
import pytest

from app.services.classroom_scan import ClassroomScan
from app.services.device_camera import DeviceRun
from app.services.room_camera import RoomStart, RoomState
from app.vision.classroom_onnx import Box, CLASSES, ClassroomModels, Detector


def make_room(count=2):
    layout = [{"seat_number": i+1, "box": [i/count+.003, 0, (i+1)/count-.003, 1]} for i in range(count)]
    parent = DeviceRun("teacher", "exam")
    regions = RoomStart(regions=layout).regions
    return RoomState.create(parent, regions, {i+1: f"student-{i}" for i in range(count)})


class FakeDetector:
    def __init__(self, wide=(), crop=()):
        self.wide = wide
        self.crop = crop
        self.thresholds = {'book': .8}

    def detect(self, frame, *, book_preview=False):
        return self.wide if frame.shape[1] == 800 else self.crop


def test_simultaneous_students_track_and_do_not_score_calculators():
    frame = np.zeros((360,800,3), dtype=np.uint8)
    heads = FakeDetector([Box("head", .90, (90,30,130,80)), Box("head", .91, (490,30,530,80))])
    people = FakeDetector([Box("person", .9, (40,20,230,240)), Box("person", .9, (425,20,670,240))])
    signals = FakeDetector([Box("phone", .92, (140,130,181,180)), Box("book", .88, (540,140,620,205)),
                            Box("calculator", .93, (690,130,745,190))])
    room = make_room()
    scan = ClassroomScan(SimpleNamespace(detectors={"heads": heads, "people": people, "objects": signals}))
    _, fresh, first, *_ = scan.scan(room, frame)
    first_tracks = {s["seat_number"]: s["track_id"] for s in scan.status}
    assert all(not rows for rows in fresh.values())
    assert all(not o["confirmed"] for o in first)
    heads.wide.reverse()
    _, events, shown, *_ = scan.scan(room, frame)
    assert {s["seat_number"]: s["track_id"] for s in scan.status} == first_tracks
    assert [x.label for x in events[1]] == ["phone"]
    assert [x.label for x in events[2]] == ["book"]
    assert next(o for o in shown if o["label"] == "calculator")["confirmed"] is False

    heads.wide.append(Box("head", .98, (160,30,205,72)))
    room.seats[1].histories[("PHONE_DETECTED", "old")] = [(1., .9)]
    _, events, _, *_ = scan.scan(room, frame)
    assert not events[1] and not room.seats[1].histories
    assert events[2] and scan.status[0]["state"] == "ambiguous"

    heads.wide.pop()
    scan.scan(room, frame)
    scan.scan(room, frame)
    people.wide.append(Box("person", .90, (152,91,200,210)))
    _, events, _, *_ = scan.scan(room, frame)
    assert not events[1] and events[2]


def test_detail_scan_remains_fair_and_disagreement_never_creates_phone_signal():
    frame = np.zeros((360,800,3), dtype=np.uint8)
    heads = FakeDetector([Box("head", .93, (15,32,32,55))])
    people = FakeDetector([Box("person", .93, (8,24,62,240))])
    objects = FakeDetector([Box("phone", .94, (40,115,65,145)),
                            Box("calculator", .89, (42,113,66,146))])
    scan = ClassroomScan(SimpleNamespace(detectors={"heads": heads, "people": people, "objects": objects}))
    room = make_room(8)
    for _ in range(4):
        _, events, shown, *_ = scan.scan(room, frame)
        assert not events.get(1) and not shown
    assert set(scan.detail_seen) == set(range(1,9))


@pytest.mark.parametrize('mode', ['preview', 'live'])
def test_head_keeps_preview_seat_visible_during_one_short_body_dropout(monkeypatch, mode):
    import app.services.classroom_scan as scanner

    now = [0.]
    monkeypatch.setattr(scanner.time, 'monotonic', lambda: now[0])
    room = make_room()
    room.mode = mode
    head = Box('head', .95, (90,30,130,80))
    body = Box('person', .9, (40,20,230,240))
    heads, people = FakeDetector([head]), FakeDetector([body])
    objects = FakeDetector([Box('book', .9, (115,150,190,210))])
    scan = ClassroomScan(SimpleNamespace(detectors={'heads':heads,'people':people,'objects':objects}))
    frame = np.zeros((360,800,3), dtype=np.uint8)
    scan.scan(room, frame)
    now[0] = 2
    scan.scan(room, frame)
    assert scan.status[0]['state'] == 'occupied'
    track = scan.status[0]['track_id']
    people.wide = []
    now[0] = 4
    _, events, found, *_ = scan.scan(room, frame)
    assert scan.status[0]['state'] == ('head_only' if mode == 'preview' else 'unverified_person')
    assert scan.status[0]['track_id'] == track
    assert not events[1] and not found[0]['confirmed']
    now[0] = 11
    scan.scan(room, frame)
    assert scan.status[0]['state'] == 'unverified_person'
    heads.wide = []
    scan.scan(room, frame)
    heads.wide = [head]
    now[0] = 12
    scan.scan(room, frame)
    assert scan.status[0]['state'] == 'unverified_person'


def test_preview_book_candidate_cannot_hide_or_score_against_a_device():
    frame = np.zeros((360,800,3), dtype=np.uint8)
    heads = FakeDetector([Box('head', .95, (90,30,130,80))])
    people = FakeDetector([Box('person', .9, (40,20,230,240))])
    objects = FakeDetector([Box('phone', .91, (115,150,190,210)),
                            Box('book', .65, (115,150,190,210)),
                            Box('book', .65, (250,150,330,220))])
    room = make_room()
    room.mode = 'preview'
    scan = ClassroomScan(SimpleNamespace(detectors={'heads':heads,'people':people,'objects':objects}))
    scan.scan(room, frame)
    _, events, found, *_ = scan.scan(room, frame)
    assert [e.label for e in events[1]] == ['phone']
    assert [(o['label'],o['tentative']) for o in found] == [('phone', False),('book', True)]
    assert not found[1]['confirmed']


def metadata(task):
    labels = CLASSES[task]
    return {"task": task, "classes": dict(enumerate(labels)), "input_size": 320, "color": "RGB",
            "preprocess": "square letterbox (padding 114) and FP32 /255",
            "postprocess": {"nms_in_graph": False, "nms_iou": .55, "max_det": 300},
            "validation_thresholds": {label: {"threshold": .55} for label in labels},
            "parity": {"result": "pass", "agreement": 1.0}}


def test_letterbox_decoding_nms_and_phone_calculator_margin():
    rows = np.array([[160,160,80,40,.81,.20,.01], [160,160,80,40,.74,.20,.01],
                     [90,140,20,20,.78,.76,.01], [200,150,35,40,.02,.85,.07]], dtype=np.float32)
    def input_check(_, feeds):
        image = feeds["pixels"]
        assert image.shape == (1,3,320,320)
        assert image[0,:,0,0] == pytest.approx([114/255]*3)
        assert image[0,:,160,160] == pytest.approx([1.,0.,0.])
        return [rows.T[None]]
    fake = SimpleNamespace(get_inputs=lambda:[SimpleNamespace(name="pixels",type="tensor(float)",shape=[1,3,320,320])],
                           get_outputs=lambda:[SimpleNamespace(type="tensor(float)",shape=[1,7,4])], run=input_check)
    record = json.loads(json.dumps(metadata("objects")))
    detector = Detector("unused", record, "objects", lambda _:fake)
    image = np.zeros((100,200,3), dtype=np.uint8)
    image[:,:,2] = 255
    results = detector.detect(image)
    assert [box.label for box in results] == ["calculator", "phone"]
    assert results[1].xyxy == pytest.approx([75,37.5,125,62.5])


def test_preview_book_threshold_does_not_displace_regular_detections():
    rows = np.array([[120,100,35,35,.01,.02,.72], [180,180,40,40,.62,.12,.01]],
                    dtype=np.float32)
    fake = SimpleNamespace(get_inputs=lambda:[SimpleNamespace(name='pixels',type='tensor(float)',shape=[1,3,320,320])],
                           get_outputs=lambda:[SimpleNamespace(type='tensor(float)',shape=[1,7,2])],
                           run=lambda *_: [rows.T[None]])
    record = json.loads(json.dumps(metadata('objects')))
    record['validation_thresholds']['book']['threshold'] = .8
    detector = Detector('unused', record, 'objects', lambda _:fake)
    frame = np.zeros((320,320,3), dtype=np.uint8)
    assert [box.label for box in detector.detect(frame)] == ['phone']
    assert [box.label for box in detector.detect(frame, book_preview=True)] == ['phone', 'book']
    detector.limit = 1
    assert [box.label for box in detector.detect(frame, book_preview=True)] == ['phone']


def test_coco_preview_returns_people_only():
    rows = np.zeros((2,84), dtype=np.float32)
    rows[:, :4] = [[80,80,40,50], [170,170,40,50]]
    rows[:, 4] = [.90,.60]
    rows[1, 5] = .94
    names = {i:str(i) for i in range(80)}
    names[0] = 'person'
    fake = SimpleNamespace(get_inputs=lambda:[SimpleNamespace(name='pixels',type='tensor(float)',shape=[1,3,320,320])],
                           get_outputs=lambda:[SimpleNamespace(type='tensor(float)',shape=[1,84,2])],
                           get_modelmeta=lambda:SimpleNamespace(custom_metadata_map={'names':str(names)}),
                           run=lambda *_: [rows.T[None]])
    record = json.loads(json.dumps(metadata('people')))
    model = Detector('unused', record, 'people', lambda _:fake, coco_person=True)
    found = model.detect(np.zeros((320,320,3), dtype=np.uint8))
    assert [(b.label,b.xyxy) for b in found] == [('person',(60.,55.,100.,105.))]


def test_bundle_checksum_and_live_gate(tmp_path):
    def checksum(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    files = {}
    for task in CLASSES:
        model = tmp_path / f"proctor_{task}.onnx"
        model.write_bytes(task.encode())
        config = tmp_path / f"proctor_{task}.json"
        record = metadata(task)
        record["files"] = {model.name: checksum(model)}
        config.write_text(json.dumps(record))
        files.update({path.name: checksum(path) for path in (model, config)})
    report = tmp_path / "objects_evaluation.json"
    report.write_text(json.dumps({"threshold_source":"public_validation", "holdouts":{}}))
    files[report.name] = checksum(report)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"files": files}))
    def factory(model):
        n = len(CLASSES[model.stem.removeprefix("proctor_")])
        return SimpleNamespace(get_inputs=lambda:[SimpleNamespace(name="pixels",type="tensor(float)",shape=[1,3,320,320])],
                               get_outputs=lambda:[SimpleNamespace(type="tensor(float)",shape=[1,n+4,20])])
    assert set(ClassroomModels(tmp_path, session_factory=factory).detectors) == set(CLASSES)
    with pytest.raises(ValueError, match="Use preview"):
        ClassroomModels(tmp_path, live=True, session_factory=factory)
    report.write_text(json.dumps({"threshold_source":"classroom_validation",
                                  "holdouts":{"test_classroom":{"ap":{"mAP50":.9}}}}))
    files[report.name] = checksum(report)
    manifest.write_text(json.dumps({"files": files}))
    assert set(ClassroomModels(tmp_path, live=True, session_factory=factory).detectors) == set(CLASSES)
    (tmp_path / "proctor_objects.onnx").write_text("changed")
    with pytest.raises(ValueError, match="hash mismatch"):
        ClassroomModels(tmp_path, session_factory=factory)


def test_assist_model_relabels_calculator_and_adds_books():
    from app.vision.classroom_onnx import AssistedObjects

    class Stub:
        labels, calibrated, size, iou, limit, session = CLASSES["objects"], {"phone", "book"}, 320, .5, 50, None
        thresholds = {"phone": .5, "calculator": .4, "book": .6}

        def __init__(self, boxes):
            self.boxes = boxes

        def detect(self, image, *, book_preview=False):
            return list(self.boxes)

    main = Stub([Box("phone", .82, (10., 10., 50., 90.)), Box("phone", .70, (200., 10., 240., 90.))])
    assist = Stub([Box("calculator", .66, (12., 12., 52., 88.)), Box("book", .75, (100., 100., 180., 160.)),
                   Box("phone", .90, (300., 10., 340., 90.))])
    found = AssistedObjects(main, assist).detect(np.zeros((320, 320, 3), dtype=np.uint8))
    labels = sorted((b.label, b.xyxy[0]) for b in found)
    # calculator relabelled, real phone kept, assist book added, assist phone ignored (main owns phones)
    assert labels == [("book", 100.), ("calculator", 10.), ("phone", 200.)]


def test_bundle_loads_optional_assist_model(tmp_path):
    from app.vision.classroom_onnx import AssistedObjects

    def checksum(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    files = {}
    for task in CLASSES:
        model = tmp_path / f"proctor_{task}.onnx"
        model.write_bytes(task.encode())
        config = tmp_path / f"proctor_{task}.json"
        record = metadata(task)
        record["files"] = {model.name: checksum(model)}
        config.write_text(json.dumps(record))
        files.update({path.name: checksum(path) for path in (model, config)})
    (tmp_path / "manifest.json").write_text(json.dumps({"files": files}))
    assist = tmp_path / "assist_objects.onnx"
    assist.write_bytes(b"assist")
    record = metadata("objects")
    record["sha256"] = checksum(assist)
    (tmp_path / "assist_objects.json").write_text(json.dumps(record))

    def factory(model):
        task = "objects" if model.stem == "assist_objects" else model.stem.removeprefix("proctor_")
        n = len(CLASSES[task])
        return SimpleNamespace(get_inputs=lambda:[SimpleNamespace(name="pixels",type="tensor(float)",shape=[1,3,320,320])],
                               get_outputs=lambda:[SimpleNamespace(type="tensor(float)",shape=[1,n+4,20])])
    models = ClassroomModels(tmp_path, session_factory=factory)
    assert isinstance(models.detectors["objects"], AssistedObjects)
    assist.write_bytes(b"tampered")
    with pytest.raises(ValueError, match="Assist object model checksum"):
        ClassroomModels(tmp_path, session_factory=factory)
