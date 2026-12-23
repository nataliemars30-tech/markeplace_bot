"""Private, folder-scoped photo bridge. No publish, delete, move or overwrite."""
import hmac
import hashlib
import os
import tempfile
import unicodedata
from urllib.parse import urlsplit

import httpx
from aiohttp import web

BASE = 'https://cloud-api.yandex.net/v1/disk/resources'
ROOT = '/REN — Фото на разбор'
OUT = 'Отбор'
PREFIX = '/api/dot/photos/v1'
MAX_UPLOAD = 100 * 1024 * 1024
MEDIA = {'.jpg', '.jpeg', '.png', '.heic', '.heif', '.webp', '.gif', '.mov', '.mp4', '.m4v', '.dng', '.tiff', '.tif', '.avi'}


def relative(value, allow_root=False):
    if not isinstance(value, str) or len(value) > 1024:
        raise ValueError('invalid path')
    if value == '' and allow_root:
        return ''
    if any(c in value for c in ('\\', '%', ':', '\x00')) or any(unicodedata.category(c).startswith('C') for c in value):
        raise ValueError('invalid path')
    parts = value.split('/')
    if len(parts) > 12 or any(p in ('', '.', '..') or p != p.strip() or len(p) > 255 for p in parts):
        raise ValueError('invalid path')
    return '/'.join(parts)


def output(value):
    path = relative(value)
    if path != OUT and not path.startswith(OUT + '/'):
        raise ValueError('destination outside selection folder')
    return path


def media(path):
    if '.' not in path.rsplit('/',1)[-1] or '.' + path.rsplit('.',1)[-1].lower() not in MEDIA:
        raise ValueError('not photo or video')
    return path


def resource(path):
    return ROOT + ('/' + path if path else '')


def provider_link(link):
    if not isinstance(link, str): return False
    try:
        parsed = urlsplit(link)
        host = parsed.hostname or ''
        return (parsed.scheme == 'https' and not parsed.username and not parsed.password and parsed.port in (None, 443)
                and (host.endswith('.yandex.net') or host.endswith('.yandex.ru') or host in ('yandex.net','yandex.ru')))
    except ValueError:
        return False


def valid_media_header(path, header):
    ext = path.rsplit('.',1)[-1].lower()
    if ext in ('jpg','jpeg'): return header.startswith(b'\xff\xd8\xff')
    if ext == 'png': return header.startswith(b'\x89PNG\r\n\x1a\n')
    if ext == 'gif': return header.startswith((b'GIF87a',b'GIF89a'))
    if ext == 'webp': return header.startswith(b'RIFF') and header[8:12] == b'WEBP'
    if ext in ('tif','tiff','dng'): return header[:4] in (b'II*\x00',b'MM\x00*')
    if ext in ('heic','heif','mov','mp4','m4v'): return header[4:8] == b'ftyp' or (ext == 'mov' and header[4:8] in (b'moov',b'mdat',b'wide'))
    if ext == 'avi': return header.startswith(b'RIFF') and header[8:12] == b'AVI '
    return False


def answer(data, status=200):
    return web.json_response(data, status=status, headers={'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})


def register_dot_yandex_photos(app, disk_token, key=None, enabled=None, client_factory=httpx.AsyncClient):
    key = os.getenv('DOT_PHOTO_BRIDGE_KEY', '') if key is None else key
    enabled = os.getenv('DOT_PHOTO_BRIDGE_ENABLED', '') == '1' if enabled is None else enabled
    if not enabled or not disk_token or not key or len(key) < 48 or hmac.compare_digest(str(key), str(disk_token)):
        return False
    headers = {'Authorization': 'OAuth ' + disk_token, 'Accept': 'application/json'}

    def guarded(handler):
        async def route(req):
            supplied = req.headers.get('Authorization', '')
            # Bytes comparison handles arbitrary non-ASCII input without throwing.
            if not hmac.compare_digest(supplied.encode('utf-8'), ('Bearer ' + key).encode('utf-8')):
                return answer({'error': 'forbidden'}, 403)
            try:
                async with client_factory(timeout=30.0, follow_redirects=False) as client:
                    return await handler(req, client)
            except (ValueError, TypeError, KeyError):
                return answer({'error': 'invalid request'}, 400)
            except (httpx.HTTPError, RuntimeError):
                return answer({'error': 'disk upstream unavailable'}, 502)
        return route

    def query(req, allowed):
        if set(req.query) - set(allowed) or any(len(req.query.getall(k)) != 1 for k in req.query):
            raise ValueError('unexpected parameter')
        return req.query

    async def data(req, allowed):
        if req.query or req.content_length is None or not 0 < req.content_length <= 8192:
            raise ValueError('invalid body')
        body = await req.json()
        if not isinstance(body, dict) or set(body) != set(allowed):
            raise ValueError('unexpected keys')
        return body

    def upstream_error(resp):
        status = resp.status_code if resp.status_code in (404, 409, 429) else 502
        return answer({'error': 'disk request failed', 'upstream_status': resp.status_code}, status)

    async def metadata(client, path):
        return await client.get(BASE, headers=headers, params={'path': resource(path), 'fields': 'type,name,size,mime_type,md5,created,modified'})

    async def list_files(req, client):
        q = query(req, {'path', 'offset'})
        path = relative(q.get('path', ''), True)
        offset = int(q.get('offset', '0'))
        if not 0 <= offset <= 100000:
            raise ValueError('invalid offset')
        r = await client.get(BASE, headers=headers, params={'path': resource(path), 'limit': 100, 'offset': offset, 'fields': 'type,_embedded.total,_embedded.items.name,_embedded.items.type,_embedded.items.size,_embedded.items.mime_type,_embedded.items.md5,_embedded.items.created,_embedded.items.modified'})
        if r.status_code != 200: return upstream_error(r)
        j = r.json()
        if j.get('type') != 'dir': return answer({'error': 'not directory'}, 400)
        inner = j.get('_embedded', {})
        rows = []
        for item in inner.get('items', []):
            if not isinstance(item, dict): continue
            name = item.get('name')
            try:
                if '/' in name: continue
                relative(name)
            except (TypeError, ValueError): continue
            kind = item.get('type')
            if kind not in ('dir', 'file'): continue
            rows.append({k: item.get(k) for k in ('name','type','size','mime_type','md5','created','modified')})
        total = inner.get('total')
        next_offset = offset + len(inner.get('items', []))
        return answer({'path': path, 'items': rows, 'total': total, 'next_offset': next_offset if isinstance(total,int) and next_offset < total else None})

    async def get_download(req, client):
        q = query(req, {'path'})
        path = media(relative(q.get('path')))
        m = await metadata(client, path)
        if m.status_code != 200: return upstream_error(m)
        if m.json().get('type') != 'file': return answer({'error':'not file'},400)
        r = await client.get(BASE + '/download', headers=headers, params={'path': resource(path)})
        if r.status_code != 200: return upstream_error(r)
        link = r.json().get('href', '')
        if not provider_link(link):
            return answer({'error':'unexpected download link'},502)
        # Private, temporary capability URL; never publish or print it.
        return answer({'href':link,'name':m.json().get('name'),'size':m.json().get('size')})

    async def mkdir(req, client):
        body = await data(req, {'path'})
        path = output(body['path'])
        r = await client.put(BASE, headers=headers, params={'path':resource(path)})
        if r.status_code in (201, 202): return answer({'status':'created','path':path}, 201)
        if r.status_code == 409:
            m = await metadata(client, path)
            if m.status_code == 200 and m.json().get('type') == 'dir': return answer({'status':'exists','path':path})
        return upstream_error(r)

    async def copy_file(req, client):
        body = await data(req, {'source', 'destination'})
        source = media(relative(body['source']))
        dest = media(output(body['destination']))
        if source == dest or source.rsplit('/',1)[-1] != dest.rsplit('/',1)[-1]: raise ValueError('destination filename must match source')
        m = await metadata(client, source)
        if m.status_code != 200: return upstream_error(m)
        if m.json().get('type') != 'file': return answer({'error':'not file'},400)
        r = await client.post(BASE+'/copy', headers=headers, params={'from':resource(source),'path':resource(dest),'overwrite':'false'})
        if r.status_code in (201,202): return answer({'status':'accepted' if r.status_code == 202 else 'copied','path':dest},r.status_code)
        return upstream_error(r)

    async def upload_file(req, client):
        q = query(req, {'path'})
        path = media(output(q.get('path')))
        length = req.content_length
        if length is None or length <= 0 or length > MAX_UPLOAD:
            return answer({'error':'upload size must be 1–100 MiB'}, 413)
        if req.headers.get('Content-Encoding', 'identity').lower() != 'identity':
            raise ValueError('unsupported content encoding')
        # Never overwrite: check destination and request overwrite=false upstream too.
        exists = await metadata(client, path)
        if exists.status_code == 200: return answer({'error':'destination exists'},409)
        if exists.status_code != 404: return upstream_error(exists)
        md5 = hashlib.md5()
        size = 0
        with tempfile.SpooledTemporaryFile(max_size=2 * 1024 * 1024, mode='w+b') as data_file:
            async for chunk in req.content.iter_chunked(256 * 1024):
                size += len(chunk)
                if size > MAX_UPLOAD or size > length: return answer({'error':'upload too large'},413)
                data_file.write(chunk)
                md5.update(chunk)
            if size != length: return answer({'error':'incomplete upload'},400)
            data_file.seek(0)
            if not valid_media_header(path, data_file.read(32)):
                return answer({'error':'file does not match photo/video extension'},400)
            data_file.seek(0)
            # Keep OAuth within the official metadata API; only the signed URL receives the bytes.
            link_response = await client.get(BASE+'/upload', headers=headers, params={'path':resource(path),'overwrite':'false'})
            if link_response.status_code != 200: return upstream_error(link_response)
            href = link_response.json().get('href', '')
            if not provider_link(href): return answer({'error':'unexpected upload link'},502)
            async def chunks():
                while True:
                    chunk = data_file.read(256 * 1024)
                    if not chunk: break
                    yield chunk
            sent = await client.put(href, content=chunks(), headers={'Content-Length':str(size),'Content-Type':'application/octet-stream'}, timeout=90.0)
            if sent.status_code not in (200,201,202): return upstream_error(sent)
        check = await metadata(client, path)
        if check.status_code == 200:
            uploaded=check.json()
            if uploaded.get('size') == size and uploaded.get('md5') == md5.hexdigest():
                return answer({'status':'verified','path':path,'size':size,'md5':md5.hexdigest()},201)
        # Never retry automatically: bytes may already have arrived.
        return answer({'status':'accepted_unverified','path':path,'size':size,'md5':md5.hexdigest()},202)

    app.router.add_get(PREFIX+'/list', guarded(list_files), allow_head=False)
    app.router.add_get(PREFIX+'/download', guarded(get_download), allow_head=False)
    app.router.add_post(PREFIX+'/mkdir', guarded(mkdir))
    app.router.add_post(PREFIX+'/copy', guarded(copy_file))
    app.router.add_post(PREFIX+'/upload', guarded(upload_file))
    return True
