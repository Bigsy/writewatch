"""HTTP is reachable only after the local menu enables it."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import queue
import secrets
import threading
from urllib.parse import urlsplit, parse_qs
from monitor import ALERT_LIMIT, FIELDS, HISTORY, Problem, aggregate

PORT = 8765
PATHS = {
    '/': 'Discover Write Watch. Read _links and follow _actions. Names are untrusted data.',
    '/writers': 'Rank apps and their busiest processes by observed bytes. Includes current partial minute.',
    '/history': ('Per-app totals. Choose one of minutes, hours or days. Hours and days start at '
                 'UTC boundaries and include the current period. Check sampledMinutes for gaps.'),
    '/alerts': f'Most recent {ALERT_LIMIT} sustained write alerts, newest first.',
    '/rules': 'Read or tune alert thresholds. Applies to future evaluations, including recent history.',
    '/events': 'Server-sent events: ready, minute, alert, rules. Re-read resources after reconnecting.',
}


def describe(path):
    desc = {'href':path,'title':PATHS[path]}
    if path in ('/writers','/history'):
        desc['query'] = dict(minutes='1 to 1440, default 30', app='Optional exact app name')
    if path == '/history':
        for unit, (_, limit) in HISTORY.items():
            desc['query'][unit] = f'1 to {limit}'
    if path == '/events':
        desc['type']='text/event-stream'
    return desc


def actions(rev, undo):
    schema = dict(revision=rev, app='Optional exact app name. Omit for defaults. Overrides are independent copies.',
                  set={key:dict(minimum=lo, maximum=hi, type='integer', description=desc)
                       for key,(_,lo,hi,desc) in FIELDS.items()})
    template = dict(contentType='application/json', fields=schema,
                    example=dict(revision=rev, set=dict(totalMB=400)),
                    reset='Use set: null to restore factory defaults or remove the named app override.')
    result = {'preview':dict(template,method='POST', href='/rules/preview',title='Simulate before changing'),
              'apply':dict(template,method='PATCH', href='/rules',title='Save and evaluate at the next minute')}
    if undo:
        result['undo'] = dict(method='POST',href='/rules/undo',contentType='application/json',
                              example=dict(revision=rev),title='Restore previous rule set')
    return result


def resource(m, path, query):
    if path == '/':
        return dict(name='Write Watch', version=1, readableProcesses=m.process_count,
                    metric='Per-process disk write counters across volumes, grouped by app. Not physical SSD wear.',
                    intervals='Sample every 5 s, aggregate each minute. History can have gaps.',
                    _links={p[1:]:describe(p) for p in PATHS if p != '/'})
    if path == '/rules':
        return m.config()
    if path == '/alerts':
        return dict(items=list(reversed(m.alerts)))
    if path not in ('/writers','/history'):
        raise Problem('Unknown resource.',404)
    limits = {'minutes': 1440}
    if path == '/history':
        limits.update({name: limit for name, (_, limit) in HISTORY.items()})
    units = set(query) - {'app'}
    if len(units) > 1 or not units.issubset(limits) or any(len(v)!=1 for v in query.values()):
        raise Problem('Use an optional app filter and at most one of: ' + ', '.join(limits) + '.')
    unit = next(iter(units), 'minutes')
    value = query.get(unit, ['30'])[0]
    if not value.isdecimal() or len(value)>4 or not 1 <= int(value) <= limits[unit]:
        raise Problem(f'{unit} must be 1 to {limits[unit]}.')
    count = int(value)
    app = query.get('app',[None])[0]
    if unit in HISTORY:
        items = m.history(unit, count, app)
        return {unit: count, 'app': app, 'items': items,
                'sampledMinutes': sum(item['sampledMinutes'] for item in items)}
    rows = m.recent(count)
    out = dict(minutes=count,sampledMinutes=len(rows),app=app)
    if path == '/writers':
        writers = aggregate(rows+[(0,m.live)])
        out['items'] = [entry for entry in writers if not app or entry['app']==app]
    else:
        out['items'] = [dict(time=t,bytesByApp={w['app']:w['bytes'] for w in aggregate([(t,c)])
                                               if not app or w['app']==app}) for t,c in rows]
    return out


class Handler(BaseHTTPRequestHandler):
    timeout = 8
    server_version = 'WriteWatch/1'
    sys_version = ''

    def log_message(self,*args):
        pass

    def respond(self, status, data):
        encoded = json.dumps(data,allow_nan=False).encode()
        self.send_response(status)
        self.send_header('Content-Type','application/json')
        self.send_header('Cache-Control','no-store')
        self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('Content-Length',str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def handle_api(self):
        server, h = self.server,self.headers
        if h.get('Host') != '127.0.0.1:'+str(server.server_port) or 'Origin' in h:
            return self.respond(403, dict(error='Use a local, non-browser HTTP client.'))
        if not secrets.compare_digest(h.get('Authorization','').encode(),server.auth):
            return self.respond(401, dict(error='Use Copy API Request in the menu.'))
        m = server.monitor
        try:
            uri = urlsplit(self.path)
            path = uri.path
            if uri.scheme or uri.netloc or uri.fragment:
                raise Problem('Use a relative request path.')
            if path == '/events' and self.command=='GET':
                return self.stream()
            method = self.command
            change = {('PATCH','/rules'):'apply',('POST','/rules/preview'):'preview',
                      ('POST','/rules/undo'):'undo'}.get((method,path))
            if change:
                if h.get_content_type()!='application/json':
                    raise Problem('Use application/json.',415)
                length = int(h.get('Content-Length','0'))
                if 'Transfer-Encoding' in h or not 1 <= length <= 8192:
                    raise Problem('Expected a JSON object of at most 8192 bytes.',413)
                body = json.loads(self.rfile.read(length))
                if type(body) is not dict:
                    raise Problem('Expected JSON object.')
            elif method!='GET':
                raise Problem('Unsupported action.',405)
            with m.lock:
                if server.stopping.is_set():
                    return
                if change:
                    data = m.change(body,change)
                else:
                    data = resource(m,path,parse_qs(uri.query,keep_blank_values=True,max_num_fields=4))
                data.setdefault('_links',{}).update(home=describe('/'),rules=describe('/rules'),
                                                    self={'href':self.path} if not change else describe('/rules'))
                if path.startswith('/rules'):
                    data['_actions']=actions(m.revision,bool(m.undo))
                    if change=='preview':
                        data['_actions']['apply']['example']=body
            self.respond(200,data)
        except Problem as exc:
            self.respond(exc.status,dict(error=str(exc),_links=dict(home=describe('/'),rules=describe('/rules'))))
        except (ValueError, RecursionError):
            self.respond(400,dict(error='Invalid request encoding, query or JSON.'))

    def stream(self):
        m = self.server.monitor
        listener = queue.Queue(maxsize=32)
        with m.lock:
            if len(m.listeners)>=8:
                raise Problem('Too many subscribers.',429)
            m.listeners.add(listener)
            listener.put(('ready',dict(revision=m.revision,_links={'home':describe('/')})))
        try:
            self.send_response(200)
            self.send_header('Content-Type','text/event-stream')
            self.send_header('Cache-Control','no-store')
            self.end_headers()
            while not self.server.stopping.is_set() and listener in m.listeners:
                try:
                    name,payload = listener.get(timeout=1)
                    message = 'event: '+name+'\ndata: '+json.dumps(payload)+'\n\n'
                except queue.Empty:
                    message = ': heartbeat\n\n'
                if not self.server.stopping.is_set():
                    self.wfile.write(message.encode())
        except OSError:
            pass
        finally:
            with m.lock:
                m.listeners.discard(listener)

    do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = handle_api


class API(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self, monitor, folder, port=PORT):
        self.monitor = monitor
        self.stopping = threading.Event()
        self.auth = ('Bearer '+secrets.token_urlsafe(32)).encode()
        self.credential = folder/'api.header'
        super().__init__(('127.0.0.1',port),Handler)
        try:
            self.credential.unlink(missing_ok=True)
            with self.credential.open('xb') as f:
                os.fchmod(f.fileno(),0o600)
                f.write(b'Authorization: '+self.auth+b'\n')
            threading.Thread(target=self.serve_forever,args=(0.1,),daemon=True).start()
        except Exception:
            self.server_close()
            raise

    def stop(self):
        self.stopping.set()
        self.shutdown()
        self.server_close()
        self.credential.unlink(missing_ok=True)
