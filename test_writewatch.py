import http.client
import json
from pathlib import Path
import socket
import tempfile
import time
import unittest

from api import API
from monitor import Monitor, MB


class Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)
        self.m = Monitor(self.folder)
        self.api = API(self.m, self.folder, 0)
        self.now = int(time.time())

    def tearDown(self):
        self.api.stop()
        self.m.db.close()
        self.temp.cleanup()

    def request(self, path, method='GET', data=None, status=200, **headers):
        conn = http.client.HTTPConnection('127.0.0.1',self.api.server_port, timeout=3)
        headers.setdefault('Authorization', self.api.auth.decode())
        if data is not None:
            headers['Content-Type']='application/json'
        try:
            conn.request(method,path,json.dumps(data) if data is not None else None,headers)
            response = conn.getresponse()
            body = json.load(response)
            self.assertEqual(response.status,status,body)
            return body
        finally:
            conn.close()

    def test_access_and_rotation(self):
        self.assertEqual(self.api.server_address[0],'127.0.0.1')
        self.assertEqual(self.api.credential.stat().st_mode & 0o777,0o600)
        self.request('/',Authorization='',status=401)
        self.request('/',Origin='https://example.org',status=403)
        self.request('/',Host='example.org',status=403)
        old = self.api.auth.decode()
        port = self.api.server_port
        self.api.stop()
        self.assertFalse(self.api.credential.exists())
        with self.assertRaises(OSError):
            socket.create_connection(('127.0.0.1',port),timeout=1)
        self.api = API(self.m,self.folder,port)
        self.request('/',Authorization=old,status=401)

    def test_stream(self):
        conn = http.client.HTTPConnection('127.0.0.1',self.api.server_port,timeout=3)
        self.addCleanup(conn.close)
        conn.request('GET','/events',headers={'Authorization': self.api.auth.decode()})
        res = conn.getresponse()
        self.addCleanup(res.close)
        self.assertEqual(res.getheader('Content-Type'),'text/event-stream')
        self.request('/rules','PATCH',{'revision':0,'set':{'totalMB':1,'activeMinutes':1}})
        self.m.record(self.now,{('Browser','Worker'):10*MB})
        for expected in ('ready','rules','alert','minute'):
            self.assertEqual(res.readline().strip(),('event: '+expected).encode())
            self.assertIsInstance(json.loads(res.readline()[6:]),dict)
            self.assertEqual(res.readline(),b'\n')
        self.api.stop()
        self.assertNotIn(b'event:',res.read())
        self.api=API(self.m,self.folder,0)

    def test_activity(self):
        for i in range(30):
            changes = {('Browser','Network'):43*MB,('Browser','Main'):3*MB,
                       ('Quiet','Network'):2425000,('Download','Main'):5000*MB if i==0 else 0}
            self.m.record(self.now-(29-i)*60,changes)
        self.assertEqual([a['app'] for a in self.request('/alerts')['items']],['Browser'])
        self.assertEqual(self.request('/writers?app=Browser')['items'][0]['bytes'],1380*MB)
        self.assertEqual(len(self.request('/history?minutes=10')['items']),10)
        self.request('/history?minutes=0',status=400)
        self.request('/writers?minutes=1441',status=400)

    def test_rule_discovery_and_preview(self):
        for i in range(20):
            self.m.record(self.now-(19-i)*60,{('Browser','Helper'):20*MB})
        rules = self.request(self.request('/')['_links']['rules']['href'])
        preview = rules['_actions']['preview']
        change = {'revision':rules['revision'],'app':'Browser','set':{'totalMB':300}}
        result = self.request(preview['href'],preview['method'],change)
        self.assertEqual(len(result['proposedAlerts']),1)
        self.assertFalse(result['currentAlerts'])
        self.assertEqual(self.request('/rules'),rules)
        self.assertFalse(self.m.alerts)
        apply = result['_actions']['apply']
        updated = self.request(apply['href'],apply['method'],apply['example'])
        self.assertEqual(updated['overrides']['Browser']['totalMB'],300)
        self.assertEqual(updated['defaults']['totalMB'],500)
        self.request('/rules','PATCH',change,409)
        restored = Monitor(self.folder)
        self.assertEqual(restored.revision,1)
        self.assertEqual(len(restored.samples),20)
        restored.db.close()
        undo = updated['_actions']['undo']
        reverted = self.request(undo['href'],undo['method'],undo['example'])
        self.assertEqual(reverted['overrides'],{})
        self.assertEqual(reverted['revision'],2)

    def test_bounds_and_reset(self):
        for change in ({'totalMB':False},{'totalMB':0},{'activeMinutes':31},{'port':9000},{}):
            self.request('/rules','PATCH',dict(revision=0,set=change),400)
        self.request('/rules','PATCH',dict(revision=0,set={'totalMB':800}))
        reset=self.request('/rules','PATCH',dict(revision=1,set=None))
        self.assertEqual(reset['defaults'],reset['factory'])
        self.request('/api/enable','POST',{},405)
        self.request('/api/enable',status=404)

    def test_gaps(self):
        for i in range(25):
            self.m.record(self.now-(24-i)*120,{('Browser','Worker'):60*MB})
        self.assertFalse(self.m.alerts)
