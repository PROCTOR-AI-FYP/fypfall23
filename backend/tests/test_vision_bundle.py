import hashlib
import json
from types import SimpleNamespace

import httpx
import pytest

from app.services.vision_bundle import FILES, install_classroom_bundle


def bundle_fixture(tmp_path, *, corrupt=None):
    def digest(data):
        return hashlib.sha256(data).hexdigest()

    files = {name: name.encode() for name in FILES}
    files['manifest.json'] = json.dumps({'files': {name: digest(data) for name, data in files.items()}}).encode()
    settings = SimpleNamespace(
        room_vision_bundle_manifest_sha256=digest(files['manifest.json']),
        room_vision_bundle_path=str(tmp_path),
        supabase_url='https://storage.example.com',
        supabase_service_role_key='fixture-key',
    )
    calls = []

    def request(http_request):
        assert http_request.url.host == 'storage.example.com'
        assert http_request.headers['apikey'] == 'fixture-key'
        assert http_request.url.path.startswith(
            '/storage/v1/object/authenticated/classroom-models/' + settings.room_vision_bundle_manifest_sha256 + '/'
        )
        path = http_request.url.path.rsplit('/', 1)[-1]
        calls.append(path)
        return httpx.Response(200, content=b'invalid' if path == corrupt else files[path])

    return settings, httpx.MockTransport(request), calls


async def test_model_install_checks_every_file_and_reuses_verified_files(tmp_path):
    settings, storage, calls = bundle_fixture(tmp_path)
    await install_classroom_bundle(settings, transport=storage)
    assert calls == ['manifest.json', *FILES]
    await install_classroom_bundle(settings, transport=storage)
    assert len(calls) == len(FILES) + 1


@pytest.mark.parametrize('filename', ['manifest.json', 'proctor_objects.onnx'])
async def test_bad_download_does_not_install_the_corrupt_file(tmp_path, filename):
    settings, storage, _ = bundle_fixture(tmp_path, corrupt=filename)
    with pytest.raises(ValueError, match='Checksum mismatch'):
        await install_classroom_bundle(settings, transport=storage)
    assert not (tmp_path / filename).exists()


def assist_fixture(tmp_path, *, corrupt=None):
    from app.services.vision_bundle import ASSIST_FILES

    def digest(data):
        return hashlib.sha256(data).hexdigest()

    graph = bytes(range(256)) * 300
    files = {'assist_objects.json': b'{"role": "assist"}',
             'assist_objects.onnx.part0': graph[:50_000], 'assist_objects.onnx.part1': graph[50_000:]}
    manifest = {'files': {'assist_objects.json': digest(files['assist_objects.json']), 'assist_objects.onnx': digest(graph)},
                'parts': [digest(files['assist_objects.onnx.part0']), digest(files['assist_objects.onnx.part1'])]}
    assert set(manifest['files']) == set(ASSIST_FILES)
    files['manifest.json'] = json.dumps(manifest).encode()
    settings = SimpleNamespace(
        room_vision_assist_manifest_sha256=digest(files['manifest.json']), room_vision_bundle_path=str(tmp_path),
        supabase_url='https://storage.example.com', supabase_service_role_key='fixture-key')
    calls = []

    def request(http_request):
        prefix = '/storage/v1/object/authenticated/classroom-models/assist/' + settings.room_vision_assist_manifest_sha256 + '/'
        assert http_request.url.path.startswith(prefix) and http_request.headers['apikey'] == 'fixture-key'
        name = http_request.url.path.removeprefix(prefix)
        calls.append(name)
        return httpx.Response(200, content=b'invalid' if name == corrupt else files[name])

    return settings, httpx.MockTransport(request), calls, graph


async def test_assist_parts_are_joined_verified_and_reused(tmp_path):
    from app.services.vision_bundle import install_assist_model

    settings, storage, calls, graph = assist_fixture(tmp_path)
    await install_assist_model(settings, transport=storage)
    assert (tmp_path / 'assist_objects.onnx').read_bytes() == graph
    assert calls == ['manifest.json', 'assist_objects.json', 'assist_objects.onnx.part0', 'assist_objects.onnx.part1']
    await install_assist_model(settings, transport=storage)
    assert calls[4:] == ['manifest.json', 'assist_objects.json']  # verified graph is not downloaded again
    assert sorted(p.name for p in tmp_path.iterdir()) == ['assist_objects.json', 'assist_objects.onnx']


async def test_corrupt_assist_part_installs_nothing(tmp_path):
    from app.services.vision_bundle import install_assist_model

    settings, storage, _, _ = assist_fixture(tmp_path, corrupt='assist_objects.onnx.part1')
    with pytest.raises(ValueError, match='Checksum mismatch'):
        await install_assist_model(settings, transport=storage)
    assert list(tmp_path.iterdir()) == []


async def test_assist_install_is_off_without_a_pinned_manifest(tmp_path):
    from app.services.vision_bundle import install_assist_model

    await install_assist_model(SimpleNamespace(room_vision_assist_manifest_sha256=None, room_vision_bundle_path=str(tmp_path)))
    assert list(tmp_path.iterdir()) == []
