"""Private, folder-scoped photo bridge. No publish, delete, move or overwrite."""
import hmac
import os
import unicodedata
from urllib.parse import urlsplit

import httpx
from aiohttp import web

BASE = 'https://cloud-api.yandex.net/v1/disk/resources'
ROOT = '/REN — Фото на разбор'
OUT = 'Отбор'
PREFIX = '/api/dot/photos/v1'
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
        parsed = urlsplit(link)
        host = parsed.hostname or ''
        if parsed.scheme != 'https' or parsed.username or parsed.password or not (host == 'yandex.net' or host.endswith('.yandex.net') or host == 'yandex.ru' or host.endswith('.yandex.ru')):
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

    app.router.add_get(PREFIX+'/list', guarded(list_files), allow_head=False)
    app.router.add_get(PREFIX+'/download', guarded(get_download), allow_head=False)
    app.router.add_post(PREFIX+'/mkdir', guarded(mkdir))
    app.router.add_post(PREFIX+'/copy', guarded(copy_file))
    return True
