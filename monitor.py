"""One in-memory writer, shared by the menu and localhost API."""
import collections
from datetime import datetime, timezone
import itertools
import json
import queue
import sqlite3
import statistics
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
HOUR, DAY = 3600, 86400
# Width in seconds and number of UTC periods, including the current one.
HISTORY = {'hours': (HOUR, 30 * 24), 'days': (DAY, 365)}
ALERT_LIMIT = 500
BASELINE_DAYS = 28


def typical_writes(rows, today):
    """Use observed active days only. Missing data and unused apps are not zeroes."""
    values = collections.defaultdict(list)
    for row in rows:
        if today - BASELINE_DAYS * DAY <= row['time'] < today and row['sampledMinutes'] >= 480:
            for app, size in row['bytesByApp'].items():
                if size > 0:
                    values[app].append(size)
    return {app: dict(medianBytes=int(statistics.median(sizes)), baselineDays=len(sizes))
            for app, sizes in values.items() if len(sizes) >= 7}


def unusual_writes(size, minutes, typical):
    if not typical or minutes < 60:
        return False
    median = typical['medianBytes']
    return size >= 3 * median and size - median >= 1000 * MB


def app_totals(changes):
    totals = collections.Counter()
    for (app, _), size in changes.items():
        totals[app] += size
    return totals


def rollup(rows, width):
    """Combine ordered observations, leaving unsampled periods absent."""
    for start, group in itertools.groupby(rows, key=lambda row: row[0] // width * width):
        totals = collections.Counter()
        sampled = 0
        for _, count, amounts in group:
            sampled += count
            totals.update(amounts)
        yield start, sampled, totals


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
        for app, n in app_totals(changes).items():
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
        self.pending = []
        self.live = collections.Counter()
        self.process_count = 0
        self.alerts = collections.deque(maxlen=ALERT_LIMIT)
        self.last = {}
        self.revision, self.rules, self.undo = 0, {'': DEFAULT.copy()}, []
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(folder / 'history.sqlite', check_same_thread=False)
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS minutes (t INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS summaries (
            width INTEGER, t INTEGER, sampled INTEGER, data TEXT, PRIMARY KEY (width,t)
        );
        CREATE TABLE IF NOT EXISTS settings (id INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS alerts (id INTEGER PRIMARY KEY, data TEXT);
        """)
        stored = self.db.execute('SELECT data FROM settings WHERE id=1').fetchone()
        if stored:
            self.revision, self.rules, self.undo = json.loads(stored[0])
        # Also backfill a pre-upgrade database and close periods spent offline.
        now = int(time.time())
        with self.db:
            self._archive(now)
        self.samples = list(self._minutes(now-DAY+1, now+1))
        self._start_day(now)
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

    def _minutes(self, start, end, pending=()):
        rows = self.db.execute('SELECT t,data FROM minutes WHERE t>=? AND t<? ORDER BY t',
                               (start, end))
        for t, raw in itertools.chain(rows, ((t, raw) for t, raw in pending if start <= t < end)):
            yield t, {(a,p): v for a,p,v in json.loads(raw)}

    def _minute_totals(self, start, end, pending=()):
        # A sleep longer than a day can evict unsummarised minutes from RAM.
        for t, changes in self._minutes(start, end, pending):
            yield t, 1, app_totals(changes)

    def _stored(self, width, start, end):
        rows = self.db.execute(
            'SELECT t,sampled,data FROM summaries WHERE width=? AND t>=? AND t<? ORDER BY t',
            (width, start, end))
        for t, count, raw in rows:
            yield t, count, json.loads(raw)

    def _archive(self, now):
        # Seal hours before days, then prune. Even a long sleep cannot discard
        # the last partial hour before it has contributed to both resolutions.
        for width in (HOUR, DAY):
            end = now // width * width
            last, = self.db.execute('SELECT max(t) FROM summaries WHERE width=?', (width,)).fetchone()
            start = last + width if last is not None else 0
            if start >= end:
                continue
            if width == HOUR:
                source = self._minute_totals(start, end)
            else:
                source = self._stored(HOUR, start, end)
            for t, count, totals in rollup(source, width):
                self.db.execute('INSERT INTO summaries VALUES (?,?,?,?)',
                                (width, t, count, json.dumps(totals)))
        self.db.execute('DELETE FROM minutes WHERE t<=?', (now-DAY,))
        for width, limit in HISTORY.values():
            first = (now // width - limit + 1) * width
            self.db.execute('DELETE FROM summaries WHERE width=? AND t<?', (width, first))

    def _periods(self, width, start, end):
        # The last save may predate a boundary. Fill the remaining interval
        # from finer data, including completed minutes waiting for a batch.
        for t, count, totals in self._stored(width, start, end):
            yield t, count, totals
            start = t + width
        if start >= end:
            return
        if width == DAY:
            source = self._periods(HOUR, start, end)
        else:
            source = self._minute_totals(start, end, self.pending)
        yield from rollup(source, width)

    def history(self, unit, count, app, now=None):
        width, _ = HISTORY[unit]
        end = ((int(time.time()) if now is None else now) // width + 1) * width
        items = []
        for t, sampled, totals in self._periods(width, end - count * width, end):
            if app is not None:
                totals = {app: totals[app]} if app in totals else {}
            items.append(dict(time=t, sampledMinutes=sampled, bytesByApp=totals))
        return items

    def _start_day(self, now):
        # Rebuild from completed minutes (including unsaved ones) just once per UTC day.
        self.today = now // DAY * DAY
        rows = self.history('days', BASELINE_DAYS + 1, None, now)
        self.typical = typical_writes(rows, self.today)
        current = rows[-1] if rows and rows[-1]['time'] == self.today else {}
        self.today_totals = collections.Counter(current.get('bytesByApp', {}))
        self.today_minutes = current.get('sampledMinutes', 0)
        self._unusual = None

    def unusual(self):
        if int(time.time()) // DAY * DAY != self.today:
            return []
        if self._unusual is None:
            flags = [dict(app=app, bytes=size, **self.typical[app])
                     for app, size in self.today_totals.items()
                     if unusual_writes(size, self.today_minutes, self.typical.get(app))]
            self._unusual = sorted(flags, key=lambda flag: -flag['bytes'])[:5]
        return self._unusual

    def daily_history(self, app=None):
        """Build the selectable chart from all apps, before trimming the writer lists."""
        now = int(time.time())
        today = now // DAY * DAY
        rows = self.history('days', HISTORY['days'][1], None, now)
        by_day = {row['time']: row for row in rows}
        apps = set()
        monthly = collections.defaultdict(collections.Counter)
        minutes = collections.Counter()
        for row in rows:
            totals = row['bytesByApp']
            apps.update(totals)
            date = datetime.fromtimestamp(row['time'], timezone.utc)
            month = date.year * 12 + date.month - 1
            monthly[month].update(totals)
            minutes[month] += row['sampledMinutes']

        def period(t, sampled, totals):
            total = sum(totals.values())
            top = collections.Counter(totals).most_common(10) if app is None else []
            return dict(time=t, sampledMinutes=sampled, allBytes=total,
                        bytes=total if app is None else totals.get(app, 0),
                        writers=[dict(app=a, bytes=b) for a, b in top])

        days = []
        for t in range(today - 29 * DAY, today + DAY, DAY):
            row = by_day.get(t, {})
            days.append(period(t, row.get('sampledMinutes', 0), row.get('bytesByApp', {})))
        months = []
        date = datetime.fromtimestamp(today, timezone.utc)
        current = date.year * 12 + date.month - 1
        for month in range(current - 11, current + 1):
            year, index = divmod(month, 12)
            start = int(datetime(year, index + 1, 1, tzinfo=timezone.utc).timestamp())
            months.append(period(start, minutes[month], monthly[month]))
        typical = typical_writes(rows, today).get(app) if app is not None else None
        return dict(time=now, days=days, months=months, app=app, apps=sorted(apps, key=str.casefold),
                    typical=typical, unusual=unusual_writes(days[-1]['bytes'], days[-1]['sampledMinutes'], typical))

    def flush(self):
        if not self.pending:
            return
        with self.db:
            self.db.executemany('INSERT OR REPLACE INTO minutes VALUES (?,?)', self.pending)
            self._archive(self.pending[-1][0])
        self.pending.clear()

    def record(self, when, changes):
        with self.lock:
            self.samples = [(t,c) for t,c in self.samples if when-DAY < t < when]
            self.samples.append((when, changes))
            self.live = collections.Counter()
            self.pending.append((when,json.dumps([[a,p,b] for (a,p),b in changes.items()])))
            if when // DAY * DAY != self.today:
                self._start_day(when)
            else:
                self.today_minutes += 1
                self.today_totals.update(app_totals(changes))
                self._unusual = None
            alerts = detect(self.samples, self.rules, self.last)
            if len(self.pending) >= 5 or alerts:
                self.flush()
            if alerts:
                with self.db:
                    for item in alerts:
                        self.alerts.append(item)
                        self.db.execute('INSERT INTO alerts(data) VALUES(?)', (json.dumps(item),))
                        self.publish('alert', item)
                    self.db.execute('DELETE FROM alerts WHERE id <= (SELECT max(id)-? FROM alerts)',
                                    (ALERT_LIMIT,))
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
