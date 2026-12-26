"""Exercise the packaged menu-to-monitor protocol without touching user data."""
import json
import os
from pathlib import Path
import select
import subprocess
import tempfile
import urllib.request

from api import PORT


def test_service(home):
    script = Path('build/WriteWatch.app/Contents/Resources/service.py').resolve()
    folder = Path(home)/'Library/Application Support/WriteWatch'
    header = folder/'api.header'
    child = subprocess.Popen(['/usr/bin/python3','-I','-B','-u',str(script)],
                             env=dict(os.environ,HOME=home),stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE,text=True)

    def receive(command=''):
        if command:
            print(command,file=child.stdin,flush=True)
        if not select.select([child.stdout],[],[],12)[0]:
            raise RuntimeError('No status from the monitor')
        state = json.loads(child.stdout.readline())
        assert not state['error'],state['error']
        return state

    try:
        initial = receive()
        assert initial['count'] > 0 and not initial['enabled'] and not header.exists()
        print('API off at launch.',initial['count'],'processes readable.')
        assert 'history' not in initial
        history = receive('history')
        assert not history['enabled'] and not header.exists()
        assert len(history['history']['days']) == 30
        assert len(history['history']['months']) == 12
        name = 'Test "Browser"\non\nquit'
        focused = receive('history ' + json.dumps(name))
        assert focused['history']['app'] == name
        assert not focused['enabled'] and not header.exists()
        periodic = receive()
        assert not periodic['enabled'] and 'history' not in periodic
        assert receive('on')['enabled']
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(f'http://127.0.0.1:{PORT}/')
        req.add_header('Authorization',header.read_text().split(': ',1)[1].strip())
        with opener.open(req,timeout=3) as response:
            assert 'rules' in json.load(response)['_links']
        assert not receive('off')['enabled'] and not header.exists()
        print('API enabled, authenticated, disabled. Credential removed.')
    finally:
        child.stdin.close()
        assert child.wait(timeout=5)==0


if __name__=='__main__':
    with tempfile.TemporaryDirectory() as tmp:
        test_service(tmp)
