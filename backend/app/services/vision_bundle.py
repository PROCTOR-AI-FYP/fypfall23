"""Install versioned classroom ONNX files from private Supabase Storage."""
import asyncio
import hashlib
import json
import logging
from pathlib import Path
import re
from tempfile import TemporaryDirectory

import httpx

logger = logging.getLogger('proctorai.vision-bundle')
BUCKET = 'classroom-models'
FILES = tuple(f'proctor_{task}.{ext}' for task in ('objects', 'heads', 'people') for ext in ('onnx', 'json'))
MAX_BYTES = 50_000_000
SHA256 = re.compile(r'[a-f0-9]{64}')


async def download_checked(client, url, destination, expected, max_bytes=MAX_BYTES):
    if not isinstance(expected, str) or not SHA256.fullmatch(expected):
        raise ValueError(f'Invalid checksum for {destination.name}')
    if destination.is_file():
        with destination.open('rb') as existing:
            if hashlib.file_digest(existing, 'sha256').hexdigest() == expected:
                return
    digest = hashlib.sha256()
    total = 0
    with TemporaryDirectory(dir=destination.parent) as temporary:
        candidate = Path(temporary) / destination.name
        async with client.stream('GET', url) as response:
            response.raise_for_status()
            with candidate.open('wb') as output:
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError(f'{destination.name} exceeds the download limit')
                    digest.update(chunk)
                    output.write(chunk)
        if digest.hexdigest() != expected:
            raise ValueError(f'Checksum mismatch for {destination.name}')
        candidate.replace(destination)


async def install_classroom_bundle(config, *, transport=None):
    expected = config.room_vision_bundle_manifest_sha256
    if not expected:
        return
    if not SHA256.fullmatch(expected) or not config.supabase_service_role_key or not config.supabase_url.startswith('https://'):
        raise ValueError('Classroom bundle storage requires a pinned manifest, HTTPS and a service credential')
    target = Path(config.room_vision_bundle_path)
    target.mkdir(parents=True, exist_ok=True)
    base = f'{config.supabase_url.rstrip("/")}/storage/v1/object/authenticated/{BUCKET}/{expected}'
    key = config.supabase_service_role_key
    async with httpx.AsyncClient(timeout=30, headers={'Authorization': f'Bearer {key}', 'apikey': key}, transport=transport) as client:
        manifest = target / 'manifest.json'
        await download_checked(client, f'{base}/manifest.json', manifest, expected, max_bytes=100_000)
        hashes = json.loads(manifest.read_text(encoding='utf-8'))['files']
        for filename in FILES:
            await download_checked(client, f'{base}/{filename}', target / filename, hashes[filename])
    logger.info('Classroom model files verified version=%s', expected[:12])


ASSIST_FILES = ('assist_objects.onnx', 'assist_objects.json')
ASSIST_PART_BYTES = 50_000_000  # Supabase free-tier per-object limit


async def install_assist_model(config, *, transport=None):
    """Install the calculator/book assist model, stored as checksummed parts.

    The bucket folder assist/<manifest sha256> holds manifest.json
    ({"files": {name: sha256}, "parts": [sha256, ...]}), assist_objects.json and
    assist_objects.onnx.part<N>. The parts are joined and the whole file verified.
    """
    expected = config.room_vision_assist_manifest_sha256
    if not expected:
        return
    if not SHA256.fullmatch(expected) or not config.supabase_service_role_key or not config.supabase_url.startswith('https://'):
        raise ValueError('Assist model storage requires a pinned manifest, HTTPS and a service credential')
    target = Path(config.room_vision_bundle_path)
    target.mkdir(parents=True, exist_ok=True)
    base = f'{config.supabase_url.rstrip("/")}/storage/v1/object/authenticated/{BUCKET}/assist/{expected}'
    key = config.supabase_service_role_key
    async with httpx.AsyncClient(timeout=60, headers={'Authorization': f'Bearer {key}', 'apikey': key}, transport=transport) as client:
        with TemporaryDirectory(dir=target) as temporary:
            work = Path(temporary)
            manifest = work / 'manifest.json'
            await download_checked(client, f'{base}/manifest.json', manifest, expected, max_bytes=100_000)
            listing = json.loads(manifest.read_text(encoding='utf-8'))
            hashes, parts = listing['files'], listing['parts']
            if set(hashes) != set(ASSIST_FILES) or not isinstance(parts, list) or not 1 <= len(parts) <= 20:
                raise ValueError('Invalid assist model manifest')
            await download_checked(client, f'{base}/assist_objects.json', work / 'assist_objects.json', hashes['assist_objects.json'])
            graph = target / 'assist_objects.onnx'
            if not (graph.is_file() and _sha256(graph) == hashes['assist_objects.onnx']):
                joined = work / 'assist_objects.onnx'
                with joined.open('wb') as output:
                    for index, digest in enumerate(parts):
                        part = work / f'part{index}'
                        await download_checked(client, f'{base}/assist_objects.onnx.part{index}', part, digest,
                                               max_bytes=ASSIST_PART_BYTES)
                        output.write(part.read_bytes())
                        part.unlink()
                if _sha256(joined) != hashes['assist_objects.onnx']:
                    raise ValueError('Checksum mismatch for assist_objects.onnx')
                joined.replace(graph)
            (work / 'assist_objects.json').replace(target / 'assist_objects.json')
    logger.info('Assist model files verified version=%s', expected[:12])


def _sha256(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


async def warm_classroom(service):
    from time import perf_counter

    import numpy as np

    started = perf_counter()
    overview = await service.prepare_overview()
    frame = np.zeros((720, 1280, 3), dtype=np.uint8)
    result = await asyncio.to_thread(overview.scan, frame)
    logger.info('Classroom model ready version=%s startup_seconds=%.2f inference_seconds=%.2f',
                overview.version, perf_counter() - started, result['ai_seconds'])
