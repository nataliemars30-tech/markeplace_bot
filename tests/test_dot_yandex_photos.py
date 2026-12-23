import unittest
import hashlib
import httpx
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from dot_yandex_photos import register_dot_yandex_photos, PREFIX, ROOT, relative, output

KEY='private-test-key-'+'x'*50
AUTH={'Authorization':'Bearer '+KEY}
OAUTH='test-yandex-token'

class Tests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls=[]
        self.file_type='file'
        self.link='https://downloader.disk.yandex.ru/disk/mock-private-link'
        self.uploaded={}
        self.upload_link='https://uploader.disk.yandex.net/disk/test-upload'
        self.upload_destination=None
        def respond(req):
            self.calls.append(req)
            if req.url.path.endswith('/upload'):
                self.upload_destination=req.url.params['path']
                return httpx.Response(200,json={'href':self.upload_link})
            if req.url.host=='uploader.disk.yandex.net':
                self.uploaded[self.upload_destination]=req.content
                return httpx.Response(201)
            if req.method=='GET' and req.url.params.get('path','').endswith('/fresh.jpg'):
                b=self.uploaded.get(req.url.params['path'])
                if b is None: return httpx.Response(404,json={})
                return httpx.Response(200,json={'type':'file','name':'fresh.jpg','size':len(b),'md5':hashlib.md5(b).hexdigest()})
            if req.url.path.endswith('/download'): return httpx.Response(200,json={'href':self.link})
            if req.url.path.endswith('/copy'): return httpx.Response(201,json={})
            if req.method=='PUT': return httpx.Response(201,json={})
            if req.url.params.get('limit'): return httpx.Response(200,json={'type':'dir','_embedded':{'total':102,'items':[{'name':'abc.jpg','type':'file','size':7,'public_url':'never-return','file':'private-href','md5':'md5'}]}})
            return httpx.Response(200,json={'type':self.file_type,'name':'abc.jpg','size':7})
        app=web.Application()
        self.assertTrue(register_dot_yandex_photos(app,OAUTH,KEY,True,lambda **kw:httpx.AsyncClient(transport=httpx.MockTransport(respond),**kw)))
        self.c=TestClient(TestServer(app));await self.c.start_server()
    async def asyncTearDown(self): await self.c.close()
    async def test_disabled(self):
        for k,e in [('',True),(KEY,False),('short',True),(OAUTH,True)]:
            app=web.Application();self.assertFalse(register_dot_yandex_photos(app,OAUTH,k,e));self.assertEqual(len(list(app.router.routes())),0)
    async def test_auth(self):
        for method,path in [('GET','/list'),('GET','/download'),('POST','/copy'),('POST','/mkdir'),('POST','/upload')]:
            r=await self.c.request(method,PREFIX+path);self.assertEqual(r.status,403)
        for method,path in [('DELETE','/copy'),('PUT','/list'),('HEAD','/list'),('POST','/delete'),('POST','/publish'),('POST','/move')]:
            r=await self.c.request(method,PREFIX+path,headers=AUTH);self.assertIn(r.status,(404,405))
        self.assertEqual(self.calls,[])
    async def test_list(self):
        r=await self.c.get(PREFIX+'/list',headers=AUTH);self.assertEqual(r.status,200);j=await r.json();self.assertEqual(j['total'],102);self.assertEqual(j['items'][0]['name'],'abc.jpg');self.assertNotIn('private-href',str(j));self.assertNotIn('never-return',str(j));self.assertEqual(self.calls[-1].url.params['path'],ROOT);self.assertEqual(self.calls[-1].headers['Authorization'],'OAuth '+OAUTH)
    async def test_bad_path(self):
        for p in ('../abc.jpg','/abc.jpg','a/../abc.jpg','disk:/abc.jpg','a\\abc.jpg','a%2fabc.jpg','a//abc.jpg','.','a/.',' a.jpg'):
            r=await self.c.get(PREFIX+'/download',params={'path':p},headers=AUTH);self.assertEqual(r.status,400,p)
        for p in ('..','/other','Other', 'Отбор/../else'):
            r=await self.c.post(PREFIX+'/mkdir',json={'path':p},headers=AUTH);self.assertEqual(r.status,400,p)
        r=await self.c.get(PREFIX+'/list?path=x&path=y',headers=AUTH);self.assertEqual(r.status,400)
        self.assertEqual(self.calls,[])
    async def test_download(self):
        r=await self.c.get(PREFIX+'/download',params={'path':'abc.jpg'},headers=AUTH);self.assertEqual(r.status,200);self.assertEqual((await r.json())['href'],self.link);self.assertEqual(self.calls[-1].url.params['path'],ROOT+'/abc.jpg')
        self.link='https://evil.example/';r=await self.c.get(PREFIX+'/download',params={'path':'abc.jpg'},headers=AUTH);self.assertEqual(r.status,502)
    async def test_copy(self):
        for s,d in [('abc.jpg','Else/abc.jpg'),('../abc.jpg','Отбор/abc.jpg'),('abc.jpg','Отбор/renamed.jpg'),('abc.jpg','Отбор/../abc.jpg'),('abc.txt','Отбор/abc.txt'),('Отбор/abc.jpg','Отбор/abc.jpg')]:
            r=await self.c.post(PREFIX+'/copy',json={'source':s,'destination':d},headers=AUTH);self.assertEqual(r.status,400)
        self.assertEqual(self.calls,[])
        r=await self.c.post(PREFIX+'/mkdir',json={'path':'Отбор'},headers=AUTH);self.assertEqual(r.status,201)
        r=await self.c.post(PREFIX+'/copy',json={'source':'abc.jpg','destination':'Отбор/abc.jpg'},headers=AUTH);self.assertEqual(r.status,201)
        self.assertEqual(dict(self.calls[-1].url.params),{'from':ROOT+'/abc.jpg','path':ROOT+'/Отбор/abc.jpg','overwrite':'false'})
        self.assertEqual(self.calls[-1].method,'POST')
        self.file_type='dir';r=await self.c.post(PREFIX+'/copy',json={'source':'abc.jpg','destination':'Отбор/abc.jpg'},headers=AUTH);self.assertEqual(r.status,400)
        self.assertTrue(all(c.method != 'DELETE' and not c.url.path.endswith('/publish') for c in self.calls))

    async def test_upload_and_no_overwrite(self):
        data=b'\xff\xd8\xfftest-photo'
        path='Отбор/fresh.jpg'
        r=await self.c.post(PREFIX+'/upload',params={'path':path},data=data,headers=AUTH)
        self.assertEqual(r.status,201);j=await r.json();self.assertEqual(j['status'],'verified');self.assertEqual(j['md5'],hashlib.md5(data).hexdigest())
        put=[c for c in self.calls if c.url.host=='uploader.disk.yandex.net'][0]
        self.assertNotIn('Authorization',put.headers)
        get=[c for c in self.calls if c.url.path.endswith('/upload')][0];self.assertEqual(get.url.params['overwrite'],'false');self.assertEqual(get.url.params['path'],ROOT+'/'+path)
        n=len([c for c in self.calls if c.url.host=='uploader.disk.yandex.net'])
        r=await self.c.post(PREFIX+'/upload',params={'path':path},data=data,headers=AUTH);self.assertEqual(r.status,409)
        self.assertEqual(len([c for c in self.calls if c.url.host=='uploader.disk.yandex.net']),n)
    async def test_upload_rejects_bad_path_and_not_media(self):
        for path in ('fresh.jpg','../fresh.jpg','Отбор/../fresh.jpg','Отбор/fresh.py','Отбор/fresh%2Ejpg'):
            r=await self.c.post(PREFIX+'/upload',params={'path':path},data=b'\xff\xd8\xfftest',headers=AUTH);self.assertEqual(r.status,400,path)
        self.assertEqual(self.calls,[])
        r=await self.c.post(PREFIX+'/upload',params={'path':'Отбор/fresh.jpg'},data=b'<script>x</script>',headers=AUTH);self.assertEqual(r.status,400)
        self.assertFalse(any(c.url.path.endswith('/upload') for c in self.calls))
    async def test_upload_rejects_unexpected_provider(self):
        self.upload_link='https://evil.example/x'
        r=await self.c.post(PREFIX+'/upload',params={'path':'Отбор/fresh.jpg'},data=b'\xff\xd8\xfftest',headers=AUTH);self.assertEqual(r.status,502)
        self.assertFalse(any(c.url.host=='evil.example' for c in self.calls))

if __name__=='__main__': unittest.main()
