"""App-owned monitor. Only the parent process controls the API over stdin."""
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from api import API
from monitor import FIELDS, HISTORY, Monitor, aggregate, Problem
from sampler import Processes


def settings_reply(m, payload):
    """Answer only the requesting window. Use the same rule operations as the API."""
    reply = {}
    try:
        request = json.loads(payload)
        if type(request) is not dict or not isinstance(request.get('id'), str):
            raise Problem('Invalid settings request.')
        reply['id'] = request['id']
        action = request.get('action')
        body = request.get('body', {})
        if action not in ('read', 'preview', 'apply', 'undo') or type(body) is not dict:
            raise Problem('Invalid settings action.')
        with m.lock:
            if action == 'read':
                config = m.config()
                apps = {app for app, _ in m.live}
                for row in m.history('days', HISTORY['days'][1], None):
                    apps.update(row['bytesByApp'])
                reply['apps'] = sorted(apps, key=str.casefold)
                reply['bounds'] = {k: [lo, hi] for k, (_, lo, hi, _) in FIELDS.items()}
            else:
                config = m.change(body, action)
            if action == 'preview':
                reply['preview'] = dict(sampledMinutes=config['sampledMinutes'],
                                        current=len(config['currentAlerts']),
                                        proposed=len(config['proposedAlerts']))
            else:
                reply['config'] = {k: v for k, v in config.items() if k != 'previous'}
    except Problem as exc:
        reply['error'] = str(exc)
    except (ValueError, RecursionError):
        reply['error'] = 'Invalid settings data.'
    except sqlite3.Error:
        reply['error'] = 'Could not access saved rules. Reload and try again.'
    return reply


def main():
    os.umask(0o077)
    folder = Path.home() / 'Library/Application Support/WriteWatch'
    folder.mkdir(mode=0o700,parents=True,exist_ok=True)
    guard = (folder/'monitor.lock').open('a')
    fcntl.flock(guard,fcntl.LOCK_EX | fcntl.LOCK_NB)
    (folder/'api.header').unlink(missing_ok=True)
    reader, m = Processes(), Monitor(folder)
    reader.sample()
    m.process_count = len(reader.previous)
    stop = threading.Event()
    server = None

    def report(alerts=(), error=None, history=False, app=None, settings=None):
        with m.lock:
            rows = m.recent(30)
            current = aggregate(rows+[(0,m.live)])
            state = dict(enabled=server is not None, count=m.process_count,
                    minutes=len(rows), top=current[:6], total=sum(a['bytes'] for a in current),
                    recent=list(m.alerts)[-5:][::-1], alerts=alerts, error=error,
                    rule=m.rules[''], overrides=len(m.rules)-1, revision=m.revision,
                    undo=bool(m.undo), unusual=m.unusual())
            if settings is not None:
                state['settings'] = settings
            if history:
                try:
                    state['history'] = m.daily_history(app)
                except (sqlite3.Error, ValueError):
                    state['historyError'] = 'Unable to read write history.'
            print(json.dumps(state),flush=True)

    def collect():
        try:
            start = time.time()
            while not stop.wait(5):
                delta = reader.sample()
                now = time.time()
                with m.lock:
                    m.process_count = len(reader.previous)
                    alerts = []
                    if not 0 <= now-start < 73:
                        start = now
                        m.live.clear()
                    else:
                        m.live.update(delta)
                        if now-start >= 60:
                            alerts = m.record(int(now),m.live)
                            start = now
                    report(alerts)
        except BaseException as exc:
            print(str(exc),file=sys.stderr)
            os._exit(1)

    report()
    worker = threading.Thread(target=collect,daemon=True)
    worker.start()
    try:
        for line in sys.stdin:
            command = line.strip()
            try:
                if command == 'on' and server is None:
                    server = API(m,folder)
                elif command == 'off' and server is not None:
                    server.stop()
                    server = None
                elif command.startswith('undo '):
                    with m.lock:
                        m.change(dict(revision=int(command.split()[1])), 'undo')
                elif command == 'quit':
                    break
                if command.startswith('settings '):
                    report(settings=settings_reply(m, command[9:]))
                elif command.startswith('history '):
                    try:
                        app = json.loads(command[8:])
                        if not isinstance(app, str):
                            raise ValueError
                    except (ValueError, RecursionError):
                        report(error='Expected a JSON app name.')
                        continue
                    report(history=True, app=app)
                else:
                    report(history=command == 'history')
            except (OSError,Problem) as exc:
                report(error=str(exc))
    finally:
        stop.set()
        if server is not None:
            server.stop()
        worker.join()
        with m.lock:
            m.flush()
            m.db.close()


if __name__ == '__main__':
    main()
