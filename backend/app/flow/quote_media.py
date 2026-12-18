"""Revision-pinned quote media and private, restart-safe derivative storage.

The quote JSON is the durable snapshot; all paths come from the published index,
never from URL parameters. Viewer capabilities can submit PDF responses for
their request, but cannot issue ops commands. The existing private scan folder/deletion lifecycle owns derivatives.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import json
import logging
import math
import re
import tempfile
import time
import zipfile
from pathlib import Path

import httpx
from fastapi import HTTPException

from ..config import settings
from ..home_index import HomeIndex
from . import supabase_store, scan_uploads
from .context_archive import validate, MAX_DOWNLOAD_BYTES

logger = logging.getLogger(__name__)
TTL = 30 * 86400
BUCKET = 'metashape-exports'
CONVERTER_VERSION = 'usd25.11-glb-v2'
_tasks: dict[str, asyncio.Task] = {}
_slots = asyncio.Semaphore(1)
_photo_slots = asyncio.Semaphore(1)


def _hash(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


async def capture(record) -> dict:
    """One atomic published index read; never combine pending context with models."""
    if not record.homeId:
        return {}
    state = await scan_uploads.transition(record.homeId, 'read')
    if not state or not state.get('publishedIndex'):
        return {}  # Legacy scan: retain its submission-time USDZ link.
    if record.homeownerId and state.get('ownerId') != record.homeownerId:
        raise HTTPException(403, 'This scan belongs to another homeowner')
    raw = state['publishedIndex']
    upload = raw.get('upload') or {}
    from .walkthroughs import ready
    if not ready(raw) or not upload.get('revision'):
        return {}  # Older indexes have no revision-pinned context gallery.
    if state.get('revision') != upload['revision']:
        # The submit gate raced a new build. Do not silently quote the old scan.
        raise HTTPException(409, detail='A scan update is still uploading. Submit after it finishes.')
    index = HomeIndex.from_json(raw)
    if record.scopeIntent == 'whole_home':
        rooms = index.rooms
    elif record.scopeIntent == 'selected_rooms':
        rooms = []
        for name in record.scopeRooms:
            matches = [r for r in index.rooms if r.key == name or r.display_name.casefold() == name.casefold()]
            if len(matches) != 1:
                return {'version': 1, 'reason': 'The requested rooms could not be matched unambiguously to the scan.'}
            if matches[0] not in rooms: rooms.append(matches[0])
    elif record.roomKey:
        rooms = [r for r in index.rooms if r.key == record.roomKey]
    else:
        rooms = index.rooms
    models = []
    if record.scopeIntent == 'whole_home' or (not record.roomKey and record.scopeIntent != 'selected_rooms'):
        candidates = [('home', 'Whole home', index.home_model)]
    else:
        candidates = [(r.key, r.display_name, r.model) for r in rooms]
    for key, label, m in candidates:
        # A rescan can be represented by multiple physical hosts. Do not
        # expose unrelated home geometry just because the legacy single-model
        # link points at the whole home. All components must be available.
        if m.get('modelScope') == 'whole_home' and key != 'home' and not m.get('componentModels'):
            continue
        components = m.get('componentModels') or [m]
        if not all(c.get('bucket') == BUCKET and re.search(r'-[a-f0-9]{64}\.usdz$', c.get('object', ''))
                   for c in components):
            continue
        for component in components:
            scope = component.get('modelScope')
            existing = next((item for item in models if item['object'] == component['object']), None) if scope else None
            if existing is not None:
                keys = existing.setdefault('areaKeys', [existing['key']])
                if key not in keys:
                    keys.append(key)
                continue
            item = dict(key=key, label=label, bucket=BUCKET, object=component['object'], bytes=component.get('bytes', 0))
            if scope:
                suffix = f" · {component['key']}" if len(components) > 1 else ''
                item.update(areaKeys=[key], modelScope=scope,
                            label='Whole home (combined areas)' if scope == 'whole_home' else f'{label} (combined area){suffix}')
            models.append(item)
    supplemental = (((record.quoteDraft or {}).get('intake') or {}).get('supplementalPhotos') or [])
    # intakeDetails is also accepted on the public direct-submission endpoint.
    # Never turn caller-provided paths into service-role downloads of other
    # owners' objects. Accept only canonical intake derivatives for this home.
    root = f'{state.get("ownerId")}/{record.homeId}/quote-intake/'
    uuid_pattern = r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
    for photo in supplemental:
        path = photo.get('storagePath', '')
        pattern = re.escape(root) + uuid_pattern + '/' + re.escape(photo.get('id', '')) + r'-[0-9a-f]{64}\.jpg'
        if (photo.get('storageBucket') != BUCKET
                or not re.fullmatch(uuid_pattern, photo.get('id', ''))
                or not re.fullmatch(pattern, path)
                or photo.get('thumbnailPath') != path[:-4] + '-thumb.jpg'):
            raise HTTPException(422, 'Supplemental photos must belong to this homeowner and scan.')
    media = {'version': 1, 'homeId': record.homeId, 'ownerId': upload.get('ownerId') or state.get('ownerId'),
             'revision': upload['revision'], 'context': {'bucket': upload.get('contextBucket', BUCKET), 'object': upload.get('contextObject')},
             'rooms': [{'key': r.key, 'label': r.display_name, 'frameIds': list(r.frame_ids)} for r in rooms],
             'models': models, 'photos': [dict(label=p['fileName'], object=p['storagePath'],
                                                thumbnail=p['thumbnailPath'], supplemental=True)
                                         for p in supplemental]}
    if index.media_type == 'walkthrough':
        media.update(mediaType='walkthrough', video=dict(index.video), context={}, photosPrepared=True)
    if all(r.provider_frames is not None for r in rooms):
        media['version'] = 2
        versions = sorted({f.get('selectionVersion', 1) for r in rooms for f in r.provider_frames})
        media['providerSelectionVersions'] = versions
        if len(versions) == 1:
            media['providerSelectionVersion'] = versions[0]
        media['rooms'] = [{'key': r.key, 'label': r.display_name,
                           'frameIds': [f['id'] for f in r.provider_frames]} for r in rooms]
        # Metadata only: no ZIP download, image decoding or derivative uploads
        # on the submission / email path. This list is immutable with the scan.
        for room in rooms:
            for n, frame in enumerate(room.provider_frames):
                media['photos'].append({'roomKey': room.key, 'label': f'{room.display_name} · view {n + 1}',
                                        'frameId': frame['id'], 'captureArea': frame['captureArea'],
                                        'camera': camera_pose(frame)})
        media['photosPrepared'] = True
    media['snapshotId'] = _hash(media)
    return media


def signature(record, exp: int) -> str:
    secret = settings.flow_token_secret or settings.auth_token
    if not secret: raise ValueError('Private media signing is not configured')
    payload = f"quote-media-v1:{record.id}:{record.scanMedia.get('snapshotId')}:{exp}"
    return hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


def link(record) -> str | None:
    if not settings.public_base_url or not record.scanMedia.get('snapshotId'):
        return None
    # Stable expiry/payload across retries also preserves Resend idempotency.
    exp = record.scanMedia.get('expiresAt')
    if not exp: return None
    return f'{settings.public_base_url.rstrip("/")}{settings.api_prefix}/quote-media/{record.id}/{exp}/{signature(record, exp)}'


async def authorized(request_id: str, exp: int, sig: str):
    from ..flow_quotes import quote_store
    if exp <= int(time.time()): raise HTTPException(410, 'This scan link has expired. Request a new email from TakeShape.')
    record = await quote_store.get(request_id, include_provider_responses=False)
    if not record or not record.scanMedia.get('snapshotId'): raise HTTPException(404, 'Scan media not found')
    if exp != record.scanMedia.get('expiresAt') or not hmac.compare_digest(signature(record, exp), sig):
        raise HTTPException(403, 'Invalid scan link')
    if supabase_store.enabled():
        state = await scan_uploads.transition(record.homeId, 'read')
        if not state or state.get('ownerId') != record.scanMedia.get('ownerId'):
            raise HTTPException(404, 'This scan is no longer available')
    return record


def prefix(media) -> str:
    # The snapshot only originates from the trusted published scan record.
    from uuid import UUID
    return f"{UUID(media['ownerId'])}/{UUID(media['homeId'])}/"


async def put_bytes(path: str, data: bytes, content_type: str, *, replace=False):
    if not supabase_store.enabled(): raise RuntimeError('Private storage is not configured')
    async with httpx.AsyncClient(timeout=60) as client:
        response = await client.post(f'{settings.supabase_url.rstrip("/")}/storage/v1/object/{BUCKET}/{path}',
            headers={'Authorization': f'Bearer {settings.supabase_service_role_key}',
                     'apikey': settings.supabase_service_role_key, 'Content-Type': content_type,
                     'x-upsert': 'true' if replace else 'false'}, content=data)
        if not replace and response.status_code in (400, 409):
            # Storage's HTTP status can be 400 while its JSON error is 409.
            # The bytes are deterministic for this immutable derivative name.
            try:
                duplicate = str(response.json().get('statusCode')) == '409'
            except ValueError:
                duplicate = False
            if response.status_code == 409 or duplicate: return
        response.raise_for_status()


async def get_json(path: str) -> dict:
    if not supabase_store.enabled(): return {}
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.get(f'{settings.supabase_url.rstrip("/")}/storage/v1/object/{BUCKET}/{path}',
            headers={'Authorization': f'Bearer {settings.supabase_service_role_key}'})
        if response.status_code in (400, 404): return {}
        response.raise_for_status()
        return response.json()


def camera_pose(frame: dict) -> dict | None:
    """ARKit column-major camera-to-world; metres, Y up, forward = -Z.

    Both the area exports and assembled home retain this world space.
    Portrait rotation affects the photo pixels, not this viewing direction.
    """
    pose = frame.get('cameraTransform')
    if not isinstance(pose, list) or len(pose) != 16:
        return None
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in pose):
        return None
    direction = [-pose[8], -pose[9], -pose[10]]
    length = math.sqrt(sum(v * v for v in direction))
    if length < 0.001:
        return None
    return {'position': pose[12:15], 'direction': [v / length for v in direction]}


def _archive_frames(z):
    frames = {}
    for item in validate(z):
        match = re.fullmatch(r'(?:[^/]+/)?rooms/(room-\d+)/rebuild/manifest\.json', item.filename)
        if not match:
            continue
        manifest = json.loads(z.read(item))
        base = item.filename.rsplit('/', 1)[0]
        for frame in manifest.get('frames', []):
            fid = str(frame.get('id', ''))
            if re.fullmatch(r'[A-Za-z0-9_-]{1,80}', fid):
                frames[(match[1], fid)] = (f'{base}/images/{fid}.jpg', frame)
    return frames


def _frame_lookup(frames, capture_area=None):
    # New snapshots disambiguate by capture area. Legacy globally unique IDs
    # retain their original behavior; ambiguous IDs fail closed.
    lookup, ambiguous = {}, set()
    for (area, fid), value in frames.items():
        if capture_area and area != capture_area:
            continue
        if fid in lookup: ambiguous.add(fid)
        lookup[fid] = value
    return {fid: value for fid, value in lookup.items() if fid not in ambiguous}


def _photo_bytes(archive: Path, media: dict):
    """Yield one upright derivative at a time; never retain a dense image batch."""
    from PIL import Image
    from ..frame_select import upright_rotation
    with zipfile.ZipFile(archive) as z:
        names = set(z.namelist())
        frames = _frame_lookup(_archive_frames(z), media.get('captureArea'))
        # Round robin: representative first view from every in-scope area.
        for n in range(max((len(r['frameIds']) for r in media['rooms']), default=0)):
            for room in media['rooms']:
                ids = room['frameIds']
                if n >= len(ids) or ids[n] not in frames: continue
                name, frame = frames[ids[n]]
                if name not in names: continue
                try:
                    with Image.open(io.BytesIO(z.read(name))) as image:
                        if image.width * image.height > 16_000_000: continue
                        image = image.convert('RGB')
                        pose = frame.get('cameraTransform') or []
                        turns = upright_rotation(pose) if camera_pose(frame) else 0
                        if turns: image = image.rotate(90 * turns, expand=True)
                        image.thumbnail((768, 768))
                        full = io.BytesIO(); image.save(full, format='JPEG', quality=88)
                        image.thumbnail((360, 270))
                        canvas = Image.new('RGB', (360, 270), '#edf0f3')
                        canvas.paste(image, ((360 - image.width) // 2, (270 - image.height) // 2))
                        thumb = io.BytesIO(); canvas.save(thumb, format='JPEG', quality=82)
                    yield ({'roomKey': room['key'], 'label': f"{room['label']} · view {n + 1}",
                            'frameId': ids[n], 'camera': camera_pose(frame)}, full.getvalue(), thumb.getvalue())
                except (OSError, ValueError, Image.DecompressionBombError):
                    continue


def photo_bytes(archive: Path, media: dict) -> list[tuple[dict, bytes, bytes]]:
    return list(_photo_bytes(archive, media))


def _camera_metadata(archive: Path) -> dict:
    with zipfile.ZipFile(archive) as z:
        frames = _frame_lookup(_archive_frames(z))
        return {'frames': {fid: camera_pose(frame) for fid, (_, frame) in frames.items()}}


async def photo_object(media: dict, photo: dict, size: str) -> str:
    """Prepare just the requested v2 photo, with one bounded worker per process.

    A durable receipt follows both uploads, so retries/restarts reuse immutable
    derivatives. The pinned ZIP is streamed to temporary disk, never retained
    in memory or substituted with a newer scan revision.
    """
    if photo.get('object'):
        return photo['object' if size == 'full' else 'thumbnail']
    key = _hash([media['snapshotId'], photo['captureArea'], photo['frameId'], 'upright-v3'])
    obj = prefix(media) + f'quote-photo-{key}.jpg'
    thumb = prefix(media) + f'quote-thumb-{key}.jpg'
    receipt = obj + '.json'
    try:
        await asyncio.wait_for(_photo_slots.acquire(), timeout=5)
    except TimeoutError as exc:
        raise HTTPException(503, 'Photos are busy. Please try again.') from exc
    try:
        if not (await get_json(receipt)).get('ready'):
            with tempfile.TemporaryDirectory(prefix='quote-photo-') as tmp:
                archive = Path(tmp) / 'context.zip'
                context = media['context']
                if not await supabase_store.download_object(context['bucket'], context['object'], archive, max_bytes=MAX_DOWNLOAD_BYTES):
                    raise RuntimeError('Context photo could not be retrieved')
                selection = {'rooms': [{'key': photo['roomKey'], 'label': photo['label'], 'frameIds': [photo['frameId']]}],
                             'captureArea': photo['captureArea']}
                extracted = await asyncio.to_thread(photo_bytes, archive, selection)
                if not extracted:
                    raise HTTPException(404, 'This scan photo is unavailable')
                # Avoid recreating media for a deleted / reassigned scan.
                state = await scan_uploads.transition(media['homeId'], 'read')
                if not state or state.get('ownerId') != media['ownerId']:
                    raise HTTPException(404, 'This scan is no longer available')
                _, full, small = extracted[0]
                await put_bytes(obj, full, 'image/jpeg')
                await put_bytes(thumb, small, 'image/jpeg')
                await put_bytes(receipt, b'{"ready":true}', 'application/json')
        return obj if size == 'full' else thumb
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning('Quote photo unavailable (%s)', type(exc).__name__)
        raise HTTPException(503, 'This photo could not be prepared. Please try again.') from exc
    finally:
        _photo_slots.release()


async def prepare_email(record):
    """Cheap signing + bounded photo preparation; model conversion is queued separately."""
    media = record.scanMedia
    if not media.get('snapshotId'): return
    from ..flow_quotes import quote_store
    media.setdefault('expiresAt', int(time.time()) + TTL)
    context = media['context']
    if not media.get('photosPrepared') and context.get('object'):
        try:
            with tempfile.TemporaryDirectory(prefix='quote-photos-') as tmp:
                archive = Path(tmp) / 'context.zip'
                if not await supabase_store.download_object(context['bucket'], context['object'], archive, max_bytes=MAX_DOWNLOAD_BYTES):
                    raise RuntimeError('Context photos could not be retrieved')
                from contextlib import closing
                entries = []
                with closing(_photo_bytes(archive, media)) as photos:
                    while (photo := await asyncio.to_thread(next, photos, None)) is not None:
                        info, full, thumb = photo
                        key = _hash([media['snapshotId'], info['frameId'], 'upright-v2'])
                        obj = prefix(media) + f'quote-photo-{key}.jpg'
                        small = prefix(media) + f'quote-thumb-{key}.jpg'
                        await put_bytes(obj, full, 'image/jpeg'); await put_bytes(small, thumb, 'image/jpeg')
                        entries.append(dict(info, object=obj, thumbnail=small))
                media['photos'] = list(media.get('photos', [])) + entries
                media['photosPrepared'] = True
        except Exception as exc:
            logger.warning('Quote photos unavailable for %s (%s)', record.id, type(exc).__name__)
    await quote_store.save(record)
    viewer = link(record)
    if viewer:
        record.modelLink = {'kind': 'quote_media', 'viewerUrl': viewer,
                            'url': viewer + '/models/0/usdz' if media['models'] else None,
                            'note': 'Private scan gallery and desktop viewer; link expires in 30 days.'}
        await quote_store.save(record)
    if media['models']: queue_conversion(media, media['models'][0])


async def photos_with_camera(media: dict) -> list[dict]:
    """Backfill poses for existing emails from their original saved ZIP only."""
    photos = media.get('photos', [])
    if media.get('version') == 2 or all('camera' in p or p.get('supplemental') for p in photos) or not supabase_store.enabled():
        return photos
    context = media.get('context', {})
    if not context.get('object'): return photos
    try:
        path = prefix(media) + f"quote-cameras-{media['snapshotId']}.json"
        poses = await get_json(path)
        if not poses:
            with tempfile.TemporaryDirectory(prefix='quote-cameras-') as tmp:
                archive = Path(tmp) / 'context.zip'
                if not await supabase_store.download_object(context['bucket'], context['object'], archive, max_bytes=MAX_DOWNLOAD_BYTES):
                    return photos
                poses = await asyncio.to_thread(_camera_metadata, archive)
            await put_bytes(path, json.dumps(poses).encode(), 'application/json')
        return [p if 'camera' in p or p.get('supplemental') else dict(p, camera=poses['frames'].get(p.get('frameId'))) for p in photos]
    except Exception as exc:
        logger.warning('Quote camera positions unavailable (%s)', type(exc).__name__)
        return photos


def derivative_path(media, model) -> str:
    return prefix(media) + 'quote-model-' + _hash([CONVERTER_VERSION, model['bucket'], model['object']]) + '.glb'


def queue_conversion(media, model):
    key = derivative_path(media, model)
    if key not in _tasks:
        task = asyncio.create_task(_convert(media, model))
        _tasks[key] = task
        task.add_done_callback(lambda t: _tasks.pop(key, None))


async def conversion_status(media, model) -> dict:
    path = derivative_path(media, model)
    state = await get_json(path + '.json')
    if state.get('status') == 'ready': return state
    if state.get('status') == 'failed' and time.time() - state.get('updatedAt', 0) < 3600:
        return {'status': 'failed'}
    queue_conversion(media, model)
    return {'status': 'preparing'}


async def _convert(media, model):
    """One bounded subprocess at a time. Durable ready receipt only follows upload.

    A process killed by deploy leaves a preparing receipt. The next viewer visit
    requeues it; completed derivatives are reused across requests/restarts.
    """
    import sys
    from .model_archive import upload_model
    path = derivative_path(media, model)
    process = None
    async with _slots:
        try:
            status = await get_json(path + '.json')
            if status.get('status') == 'ready': return
            if status.get('status') == 'failed' and time.time() - status.get('updatedAt', 0) < 3600: return
            await put_bytes(path + '.json', json.dumps({'status': 'preparing', 'updatedAt': time.time()}).encode(), 'application/json', replace=True)
            with tempfile.TemporaryDirectory(prefix='quote-model-') as tmp:
                source, target = Path(tmp) / 'source.usdz', Path(tmp) / 'model.glb'
                if not await supabase_store.download_object(model['bucket'], model['object'], source, max_bytes=min(model['bytes'] or 1_048_576_000, 1_048_576_000)):
                    raise RuntimeError('Model download unavailable')
                digest = await asyncio.to_thread(_file_hash, source)
                if not model['object'].endswith('-' + digest + '.usdz'):
                    raise ValueError('Model content does not match its immutable name')
                process = await asyncio.create_subprocess_exec(sys.executable, '-m', 'app.flow.usdz_to_glb', str(source), str(target),
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
                stdout, _ = await asyncio.wait_for(process.communicate(), timeout=1200)
                if process.returncode != 0: raise ValueError('Model conversion failed')
                stats = json.loads(stdout)
                # Do not resurrect derivatives after homeowner deletion.
                state = await scan_uploads.transition(media['homeId'], 'read')
                if not state or state.get('ownerId') != media['ownerId']: return
                async def session(_): pass
                await upload_model(target, path, None, session, content_type='model/gltf-binary')
                await put_bytes(path + '.json', json.dumps({'status': 'ready', 'updatedAt': time.time(), 'stats': stats}).encode(), 'application/json', replace=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning('Desktop conversion unavailable (%s)', type(exc).__name__)
            try:
                await put_bytes(path + '.json', json.dumps({'status': 'failed', 'updatedAt': time.time()}).encode(), 'application/json', replace=True)
            except Exception: pass
        finally:
            if process and process.returncode is None:
                process.kill(); await process.wait()


def _file_hash(path):
    with path.open('rb') as f: return hashlib.file_digest(f, 'sha256').hexdigest()
