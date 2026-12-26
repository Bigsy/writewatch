import http.client
from datetime import datetime, timezone
import json
from pathlib import Path
import socket
import tempfile
import time
import unittest
from unittest.mock import patch

from api import API
from monitor import DAY, HOUR, Monitor, MB, typical_writes, unusual_writes
from service import settings_reply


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

    def test_history_discovery_and_validation(self):
        links = self.request('/')['_links']
        query = links['history']['query']
        self.assertIn('720', query['hours'])
        self.assertIn('365', query['days'])
        self.assertIn('500', links['alerts']['title'])
        self.assertNotIn('hours', links['writers']['query'])
        for filters in ('hours=0', 'hours=721', 'days=366', 'days=-1', 'days=',
                        'hours=1.5', 'hours=1&hours=2', 'days=1&hours=2',
                        'minutes=5&days=1', 'weeks=3'):
            self.request('/history?' + filters, status=400)
        self.request('/writers?days=1', status=400)
        self.request('/history?hours=720', Authorization='', status=401)
        self.assertEqual(self.request('/history')['minutes'], 30)

    def test_history_across_midnight_and_pending_batch(self):
        midnight = self.now // DAY * DAY
        with patch('monitor.time.time', return_value=midnight + 180):
            changes = {('Test App','one'):7, ('Test App','two'):3, ('Other','two'):4}
            for offset in (-3*HOUR, -240, -180, -120, -60):
                self.m.record(midnight + offset, changes)
            self.m.record(midnight, {})
            self.m.record(midnight + 60, changes)
            self.m.live[('Test App','one')] = 999
            self.assertEqual(len(self.m.pending), 2)
            hours = self.request('/history?hours=4&app=Test%20App')
            self.assertEqual(hours['sampledMinutes'], 7)
            self.assertEqual(hours['items'], [
                dict(time=midnight-3*HOUR, sampledMinutes=1, bytesByApp={'Test App':10}),
                dict(time=midnight-HOUR, sampledMinutes=4, bytesByApp={'Test App':40}),
                dict(time=midnight, sampledMinutes=2, bytesByApp={'Test App':10})])
            days = self.request('/history?days=2')
            self.assertEqual(days['items'], [
                dict(time=midnight-DAY, sampledMinutes=5, bytesByApp={'Test App':50,'Other':20}),
                dict(time=midnight, sampledMinutes=2, bytesByApp={'Test App':10,'Other':4})])
            self.assertEqual(self.request('/history?days=1&app=Absent')['items'][0]['bytesByApp'], {})
            self.assertEqual(len(self.m.pending), 2)
            self.m.flush()
            self.assertEqual(self.request('/history?days=2'), days)
            self.assertEqual(self.request('/history?hours=4&app=Test%20App'), hours)
            self.assertEqual(self.request('/history?minutes=5')['sampledMinutes'], 3)

    def test_history_before_first_save_after_long_sleep(self):
        today = self.now // DAY * DAY
        with patch('monitor.time.time', return_value=today+60):
            self.m.record(today-2*DAY, {('Test','Helper'):8})
            self.m.flush()
            self.m.record(today-2*DAY+60, {('Test','Helper'):3})
            self.m.record(today+60, {('Test','Helper'):5})
            self.assertEqual(len(self.m.samples), 1)
            days = self.request('/history?days=3')
            self.assertEqual(days['items'], [
                dict(time=today-2*DAY, sampledMinutes=2, bytesByApp={'Test':11}),
                dict(time=today, sampledMinutes=1, bytesByApp={'Test':5})])
            self.m.flush()
            self.assertEqual(self.request('/history?days=3'), days)

    def test_daily_history_for_menu(self):
        today = self.now // DAY * DAY
        with patch('monitor.time.time', return_value=today + 120):
            self.m.record(today - 30*DAY, {('Expired','Helper'):7})
            self.m.record(today - 29*DAY, {('Old','Helper'):8})
            self.m.record(today - 2*DAY, {})
            self.m.flush()
            self.m.record(today, {('Example','Main'):20, ('Example','Helper'):40})
            self.m.record(today + 60, {(f'App {i}','Main'):i for i in range(1, 12)})
            self.m.live[('Partial','Main')] = 999
            saved = self.m.db.total_changes
            snapshot = self.m.daily_history()
            self.assertEqual(snapshot['time'], today + 120)
            days = snapshot['days']
            self.assertEqual([d['time'] for d in days], list(range(today-29*DAY, today+1, DAY)))
            self.assertEqual(days[0]['bytes'], 8)
            self.assertEqual(days[-3]['sampledMinutes'], 1)
            self.assertEqual(days[-3]['bytes'], 0)
            self.assertEqual(days[-2]['sampledMinutes'], 0)
            self.assertEqual(days[-1]['sampledMinutes'], 2)
            self.assertEqual(days[-1]['bytes'], 126)
            self.assertEqual(len(days[-1]['writers']), 10)
            self.assertEqual(days[-1]['writers'][0], dict(app='Example', bytes=60))
            self.assertEqual(days[-1]['writers'][-1], dict(app='App 3', bytes=3))
            self.assertEqual(len(self.m.pending), 2)
            self.assertEqual(self.m.db.total_changes, saved)

    def test_app_history_across_year_and_month_boundaries(self):
        def start(year, month):
            return int(datetime(year, month, 1, tzinfo=timezone.utc).timestamp())
        january = start(2026, 1)
        app = 'Test "App"\nquit'
        with patch('monitor.time.time', return_value=january + 120):
            self.m.record(start(2025, 2), {(app, 'Main'):9})
            self.m.record(january - 60, {(app, 'Helper'):5})
            self.m.flush()
            self.m.record(january, {(app, 'Helper'):2, (app, 'Main'):1})
            self.m.record(january + 60, {(str(i), 'Main'):10 for i in range(12)})
            all_apps = self.m.daily_history()
            self.assertNotIn(app, [w['app'] for w in all_apps['days'][-1]['writers']])
            self.assertIn(app, all_apps['apps'])
            result = self.m.daily_history(app)
            self.assertEqual(result['app'], app)
            self.assertEqual([d['bytes'] for d in result['days'][-2:]], [5, 3])
            months = result['months']
            self.assertEqual(len(months), 12)
            self.assertEqual(months[0]['time'], start(2025, 2))
            self.assertEqual([m['bytes'] for m in months], [9] + [0]*9 + [5, 3])
            self.assertEqual(months[1]['sampledMinutes'], 0)
            self.assertEqual(months[-1]['sampledMinutes'], 2)
            self.assertEqual(months[-1]['allBytes'], 123)
            self.assertEqual(months[-1]['writers'], [])
            self.assertEqual(len(self.m.pending), 2)

    def test_typical_coverage_and_anomaly_bounds(self):
        today = 100 * DAY
        def row(age, value, minutes=480):
            return dict(time=today - age*DAY, sampledMinutes=minutes,
                        bytesByApp={'Test':value, 'Idle':0})
        rows = [row(i, i*MB) for i in range(1, 7)]
        rows.extend([row(0, 10*MB), row(29, 10*MB), row(7, 10*MB, 479)])
        self.assertEqual(typical_writes(rows, today), {})
        rows.append(row(28, 9000*MB))
        self.assertEqual(typical_writes(rows, today), {'Test':dict(medianBytes=4*MB, baselineDays=7)})
        self.assertFalse(unusual_writes(5000*MB, 1440, None))
        self.assertFalse(unusual_writes(2999*MB, 60, dict(medianBytes=1000*MB)))
        self.assertFalse(unusual_writes(1004*MB-1, 60, dict(medianBytes=4*MB)))
        self.assertTrue(unusual_writes(1004*MB, 60, dict(medianBytes=4*MB)))

    def test_unusual_writes_restart_and_midnight(self):
        today = self.now // DAY * DAY
        with patch('monitor.time.time', return_value=today + HOUR):
            with self.m.db:
                for i in range(1, 8):
                    self.m.db.execute('INSERT INTO summaries VALUES (?,?,?,?)',
                        (DAY, today-i*DAY, 500, json.dumps({'Test':1000*MB})))
            monitor = Monitor(self.folder)
            self.addCleanup(monitor.db.close)
            monitor.record(today, {('Test','Worker'):3000*MB})
            for i in range(1, 59):
                monitor.record(today + i*60, {})
            self.assertEqual(monitor.unusual(), [])
            monitor.record(today + 59*60, {})
            flags = monitor.unusual()
            self.assertEqual(flags,[dict(app='Test',bytes=3000*MB,medianBytes=1000*MB,baselineDays=7)])
            self.assertTrue(monitor.daily_history('Test')['unusual'])
            self.assertFalse(monitor.alerts)
            self.assertEqual(monitor.revision, 0)
            monitor.db.close()
            restored = Monitor(self.folder)
            self.addCleanup(restored.db.close)
            self.assertEqual(restored.unusual(), flags)
        with patch('monitor.time.time', return_value=today + DAY):
            self.assertEqual(restored.unusual(), [])
            restored.record(today + DAY, {('Test','Worker'):123})
            self.assertEqual(restored.today_totals['Test'], 123)
            self.assertEqual(restored.today_minutes, 1)
            self.assertFalse(restored.daily_history('Test')['unusual'])

    def test_history_upgrade_and_restart(self):
        # Seed only the old minutes table, including the last partial day before a long gap.
        today = self.now // DAY * DAY
        times = [today-3*DAY, today-120, today-60, today]
        data = json.dumps([['Test','Helper',5], ['Test','Main',11]])
        with self.m.db:
            self.m.db.executemany('INSERT INTO minutes VALUES (?,?)', [(t, data) for t in times])
            self.m.db.execute('DROP TABLE summaries')
        with patch('monitor.time.time', return_value=today+120):
            for _ in range(2):
                restored = Monitor(self.folder)
                try:
                    self.assertEqual(len(restored.samples), 3)
                    days = restored.history('days', 365, None)
                    self.assertEqual([d['sampledMinutes'] for d in days], [1,2,1])
                    self.assertEqual([d['bytesByApp'] for d in days],
                                     [{'Test':16}, {'Test':32}, {'Test':16}])
                    for raw, in restored.db.execute('SELECT data FROM summaries'):
                        self.assertEqual(list(json.loads(raw)), ['Test'])
                finally:
                    restored.db.close()

    def test_retention_boundaries_and_gaps(self):
        today = self.now // DAY * DAY
        with patch('monitor.time.time', return_value=today):
            for age in (365*DAY, 364*DAY, 720*HOUR, 719*HOUR, DAY, DAY-60, 0):
                self.m.record(today-age, {('Test','Helper'):1})
            self.m.flush()
            self.assertEqual(len(self.m.samples), 2)
            self.assertEqual(self.m.db.execute('SELECT count(*) FROM minutes').fetchone()[0], 2)
            self.assertEqual(self.request('/history?days=365')['sampledMinutes'], 6)
            self.assertEqual(self.request('/history?hours=720')['sampledMinutes'], 4)
            self.assertEqual(self.request('/history?hours=1')['sampledMinutes'], 1)
            self.assertEqual(self.request('/history?days=1')['sampledMinutes'], 1)
            stored = dict(self.m.db.execute('SELECT width,min(t) FROM summaries GROUP BY width'))
            self.assertEqual(stored, {HOUR:today-719*HOUR, DAY:today-364*DAY})

    def test_alert_limit_across_restart(self):
        self.m.change({'revision':0, 'set':{'totalMB':1, 'activeMinutes':1,
                                            'cooldownMinutes':1, 'windowMinutes':1}}, 'apply')
        for i in range(501):
            self.m.record(self.now-(500-i)*60, {('Test','Helper'):10*MB})
        items = self.request('/alerts')['items']
        self.assertEqual(len(items), 500)
        self.assertEqual(items[0]['time'], self.now)
        self.assertEqual(items[-1]['time'], self.now-499*60)
        restored = Monitor(self.folder)
        try:
            self.assertEqual(restored.db.execute('SELECT count(*) FROM alerts').fetchone()[0], 500)
            self.assertEqual(list(reversed(restored.alerts)), items)
        finally:
            restored.db.close()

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

    def test_menu_settings_preview_apply_reset_and_undo(self):
        def settings(action, body=None):
            request = dict(id='window', action=action, body=body or {})
            result = settings_reply(self.m, json.dumps(request))
            self.assertEqual(result['id'], 'window')
            return result

        name = 'Test "Browser"'
        self.m.record(self.now, {(name, 'Helper'):10*MB})
        self.m.live[('New app', 'Helper')] = 1
        initial = settings('read')
        self.assertEqual(initial['apps'], ['New app', name])
        self.assertEqual(initial['bounds']['windowMinutes'], [1, 240])
        self.assertNotIn('previous', initial['config'])
        saved = self.m.db.total_changes
        proposal = dict(revision=0, app=name, set=dict(totalMB=10, activeMinutes=1))
        self.assertEqual(settings('preview', proposal)['preview'],
                         dict(sampledMinutes=1, current=0, proposed=1))
        self.assertEqual(self.m.db.total_changes, saved)
        self.assertEqual(settings('read'), initial)
        self.assertEqual(len(self.m.pending), 1)
        self.assertIn('error', settings('apply', dict(revision=0, set=dict(activeMinutes=31))))
        self.assertIn('error', settings('apply', dict(revision=0, set=dict(cooldownMinutes=0))))
        self.assertIn('error', settings('unknown', proposal))
        self.assertIn('error', settings_reply(self.m, 'invalid'))
        applied = settings('apply', proposal)['config']
        self.assertEqual(applied['overrides'][name]['totalMB'], 10)
        self.assertEqual(self.request('/rules')['revision'], 1)
        self.assertTrue(applied['canUndo'])
        self.request('/rules', 'PATCH', dict(revision=1, set=dict(totalMB=800)))
        self.assertIn('error', settings('apply', dict(revision=1, app=name, set=None)))
        self.assertIn('error', settings('undo', dict(revision=1)))
        self.assertEqual(settings('read')['config']['overrides'], applied['overrides'])
        removed = settings('apply', dict(revision=2, app=name, set=None))['config']
        self.assertEqual(removed['overrides'], {})
        restored = settings('undo', dict(revision=3))['config']
        self.assertEqual(restored['overrides'], applied['overrides'])
        self.assertEqual(restored['defaults']['totalMB'], 800)
        reset = settings('apply', dict(revision=4, set=None))['config']
        self.assertEqual(reset['defaults'], reset['factory'])
        self.assertEqual(reset['overrides'], applied['overrides'])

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
