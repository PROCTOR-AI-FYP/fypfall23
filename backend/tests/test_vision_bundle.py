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
