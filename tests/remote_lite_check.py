"""Web playback over the PUBLIC route like a phone away from home: start (should get the light copy), then a seek =
range request in the middle of the file; measures time to first bytes and speed. Temporary device, deleted at the end.
usage: python liteseek.py <mediaId> <publicApiBase>"""
import json
import ssl
import sys
import time
import urllib.error
import urllib.request

try:
    import certifi
    CTX = ssl.create_default_context(cafile=certifi.where())
except ImportError:
    CTX = ssl.create_default_context()
LAN = 'http://192.168.1.156:8090'
MID, PUB = int(sys.argv[1]), sys.argv[2].rstrip('/')


def req(url, method='GET', body=None, h=None, timeout=60, n=None):
    hh = dict(h or {})
    data = json.dumps(body).encode() if body is not None else None
    if data:
        hh['Content-Type'] = 'application/json'
    t0 = time.time()
    try:
        r = urllib.request.urlopen(urllib.request.Request(url, data=data, method=method, headers=hh), timeout=timeout, context=CTX)
        first = None
        got = b''
        while True:
            c = r.read(256 * 1024 if n else 1 << 20)
            if not c:
                break
            if first is None:
                first = time.time() - t0
            got += c
            if n and len(got) >= n:
                break
        return r.status, got, first or 0, time.time() - t0, dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), 0, time.time() - t0, {}


s = json.loads(req(LAN + '/api/device/pair/start', 'POST', {'name': 'liteseek'})[1])
did = json.loads(req(LAN + '/api/device/pair/approve', 'POST', {'code': s['userCode'], 'name': 'liteseek (test, se sterge)', 'profileId': 1},
                     {'X-Profile': '1'})[1]).get('deviceId')
tok = json.loads(req(LAN + '/api/device/pair/poll', 'POST', {'deviceCode': s['deviceCode']})[1]).get('token')
H = {'Authorization': 'Bearer ' + tok, 'X-Profile': '1'}
try:
    st, b, _, dt, _ = req(PUB + '/api/play', 'POST', {'mediaId': MID, 'start': 600, 'audio': 0, 'web': True}, H)
    d = json.loads(b)
    print('play over the public route: %s in %.1fs -> mode %s, light copy %s' % (st, dt, d.get('mode'), d.get('lite')))
    url = PUB + d['url'] + '?t=' + tok
    st, b, _, dt, hd = req(url, h={'Range': 'bytes=0-0'})
    total = int((hd.get('Content-Range') or '/0').split('/')[1])
    dur = d.get('duration') or 1
    for label, sec in (('start at 10:00', 600), ('seek to 20:00', 1200), ('seek to 40:00', 2400)):
        off = int(total * sec / dur)
        st, b, first, dt, _ = req(url, h={'Range': 'bytes=%d-' % off}, n=8 * 1024 * 1024, timeout=120)
        secs = len(b) * 8 / (total * 8 / dur)
        print('%s: %s, first bytes after %.1fs, 8 MB (= %.0fs of video) in %.1fs -> %.1f Mbit/s (needs %.1f)' % (
            label, st, first, secs, dt, len(b) * 8 / 1e6 / max(dt, 0.01), total * 8 / dur / 1e6))
finally:
    print('test device deleted', req(LAN + '/api/devices/%d' % did, 'DELETE', None, {'X-Profile': '1'})[0])
