"""One in-memory writer, shared by the menu and localhost API."""
import collections
import json
import queue
import sqlite3
import threading
import time

from sampler import MB, MINUTES, ACTIVE, ACTIVE_BYTES, MIN_BYTES, COOLDOWN

# default, low, high, explanation
FIELDS = {
    "windowMinutes": (MINUTES, 1, 240, "Rolling window in elapsed minutes"),
    "totalMB": (MIN_BYTES // MB, 1, 1000000, "Minimum total writes in window, decimal MB"),
    "activeMinutes": (ACTIVE, 1, 240, "Minimum number of qualifying minutes, at most windowMinutes"),
    "activeMB": (ACTIVE_BYTES // MB, 1, 100000, "Writes in MB for a minute to qualify as active"),
    "cooldownMinutes": (COOLDOWN // 60, 1, 1440, "Minimum minutes between alerts per app"),
}
DEFAULT = {key: value[0] for key, value in FIELDS.items()}


def aggregate(rows):
    apps = collections.defaultdict(collections.Counter)
    for _, changes in rows:
        for (app, helper), size in changes.items():
            apps[app][helper] += size
    results = []
    for app, counts in apps.items():
        results.append(dict(app=app, bytes=sum(counts.values()), processes=[
            dict(name=k, bytes=v) for k, v in counts.most_common(10)]))
    return sorted(results, key=lambda x: -x['bytes'])


def detect(rows, rules, last):
    """Evaluate only samples ending at the last recorded minute."""
    if not rows:
        return []
    now = rows[-1][0]
    amounts = collections.defaultdict(list)
    for when, changes in reversed(rows[-240:]):
        if when > now or now - when >= 240 * 60:
            break
        per_app = collections.Counter()
        for (app, _), n in changes.items():
            per_app[app] += n
        for app, n in per_app.items():
            rule = rules.get(app, rules[''])
            if now - when < rule['windowMinutes'] * 60:
                amounts[app].append(n)
    result = []
    for app, values in amounts.items():
        rule = rules.get(app, rules[''])
        if now - last.get(app, 0) < rule['cooldownMinutes'] * 60:
            continue
        active = sum(v >= rule['activeMB'] * MB for v in values)
        total = sum(values)
        if total >= rule['totalMB'] * MB and active >= rule['activeMinutes']:
            last[app] = now
            result.append(dict(app=app, bytes=total, activeMinutes=active,
                               windowMinutes=rule['windowMinutes'], time=now))
    return sorted(result, key=lambda a: -a['bytes'])


class Problem(Exception):
    def __init__(self, message, status=400):
        self.status = status
        super().__init__(message)


class Monitor:
    def __init__(self, folder):
        self.lock = threading.RLock()
        self.listeners = set()
        self.samples, self.pending = [], []
        self.live = collections.Counter()
        self.process_count = 0
        self.alerts = collections.deque(maxlen=200)
        self.last = {}
        self.revision, self.rules, self.undo = 0, {'': DEFAULT.copy()}, []
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(folder / 'history.sqlite', check_same_thread=False)
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS minutes (t INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS settings (id INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS alerts (id INTEGER PRIMARY KEY, data TEXT);
        """)
        stored = self.db.execute('SELECT data FROM settings WHERE id=1').fetchone()
        if stored:
            self.revision, self.rules, self.undo = json.loads(stored[0])
        for t, raw in self.db.execute('SELECT t,data FROM minutes WHERE t>? ORDER BY t',
                                      (int(time.time())-86400,)):
            self.samples.append((t, {(a,p):v for a,p,v in json.loads(raw)}))
        for raw, in self.db.execute('SELECT data FROM alerts ORDER BY id'):
            item = json.loads(raw)
            self.last[item['app']] = item['time']
            self.alerts.append(item)

    def publish(self, event, payload):
        for listener in self.listeners.copy():
            try:
                listener.put_nowait((event, payload))
            except queue.Full:
                self.listeners.discard(listener)

    def flush(self):
        if not self.pending:
            return
        with self.db:
            self.db.executemany('INSERT OR REPLACE INTO minutes VALUES (?,?)', self.pending)
            self.db.execute('DELETE FROM minutes WHERE t<=?', (self.pending[-1][0]-86400,))
        self.pending.clear()

    def record(self, when, changes):
        with self.lock:
            self.samples = [(t,c) for t,c in self.samples if when-86400 < t < when]
            self.samples.append((when, changes))
            self.live = collections.Counter()
            self.pending.append((when,json.dumps([[a,p,b] for (a,p),b in changes.items()])))
            alerts = detect(self.samples, self.rules, self.last)
            if len(self.pending) >= 5 or alerts:
                self.flush()
            if alerts:
                with self.db:
                    for item in alerts:
                        self.alerts.append(item)
                        self.db.execute('INSERT INTO alerts(data) VALUES(?)', (json.dumps(item),))
                        self.publish('alert', item)
                    self.db.execute('DELETE FROM alerts WHERE id <= (SELECT max(id)-200 FROM alerts)')
            self.publish('minute', dict(time=when, writers=aggregate(self.samples[-1:])[:5]))
            return alerts

    def recent(self, minutes):
        cutoff = time.time() - minutes * 60
        return [(t,c) for t,c in self.samples if t > cutoff]

    def config(self):
        return dict(revision=self.revision, defaults=self.rules[''], factory=DEFAULT,
                    overrides={a:r for a,r in self.rules.items() if a}, canUndo=bool(self.undo),
                    previous=self.undo[-1] if self.undo else None)

    def change(self, body, action):
        if type(body.get('revision')) is not int or body['revision'] != self.revision:
            raise Problem('Read /rules and supply its current revision.', 409)
        if action == 'undo':
            if set(body) != {'revision'}:
                raise Problem('Undo takes only revision.')
            if not self.undo:
                raise Problem('No previous revision.', 409)
            proposed, history = self.undo[-1], self.undo[:-1]
        else:
            if set(body) - {'revision','app','set'} or 'set' not in body:
                raise Problem('Expected revision, optional app, and set.')
            app = body.get('app', '')
            if (not isinstance(app,str) or len(app)>255 or not app.isprintable()
                    or ('app' in body and not app.strip())):
                raise Problem('Supply a nonempty app name or omit app to change defaults.')
            proposed = self.rules.copy()
            fields = body['set']
            if fields is None:
                if app:
                    proposed.pop(app,None)
                else:
                    proposed[''] = DEFAULT.copy()
            else:
                if type(fields) is not dict or not fields:
                    raise Problem('set must be a nonempty object or null to reset.')
                for k,v in fields.items():
                    if k not in FIELDS or type(v) is not int or not FIELDS[k][1] <= v <= FIELDS[k][2]:
                        raise Problem('Unknown or out-of-range field: '+k)
                rule = dict(proposed.get(app,proposed['']), **fields)
                if rule['activeMinutes'] > rule['windowMinutes']:
                    raise Problem('activeMinutes cannot exceed windowMinutes.')
                proposed[app] = rule
            if len(proposed) > 101:
                raise Problem('Maximum of 100 app overrides.')
            if action == 'preview':
                return self.simulate(app, proposed)
            history = (self.undo+[self.rules])[-10:]
        if proposed != self.rules:
            with self.db:
                self.db.execute('INSERT OR REPLACE INTO settings VALUES (1,?)',
                                (json.dumps([self.revision+1,proposed,history]),))
            self.rules, self.undo = proposed, history
            self.revision += 1
            self.publish('rules', dict(revision=self.revision))
        return self.config()

    def simulate(self, app, proposed):
        # Hold only an hour of data and up to four hours of warmup. No side effects.
        rows = self.recent(300)
        start = time.time()-3600
        def replay(rules):
            last, events = {}, []
            for i,(t,_) in enumerate(rows):
                if t >= start:
                    events += [e for e in detect(rows[:i+1], rules, last) if not app or e['app']==app]
            return events
        return dict(proposed=proposed.get(app,proposed['']), revision=self.revision,
                    sampledMinutes=sum(t>=start for t,_ in rows), periodMinutes=60,
                    note='Simulation starts with no alerts on cooldown. No changes saved.',
                    currentAlerts=replay(self.rules), proposedAlerts=replay(proposed))
