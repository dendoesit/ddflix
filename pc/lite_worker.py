"""DDflix light-copy worker for the home PC (Windows, NVIDIA): asks the DDflix server for the next heavy file, converts it
to H.264 1080p ~4 Mbit/s + AAC stereo with NVENC (falls back to libx264 without the GPU), uploads the MP4 back (the server
stores it on the NAS). Runs in the background at low priority whenever the PC is on; one instance only.

    pythonw pc/lite_worker.py            (started at logon by pc/start_lite_worker.vbs)
    python  pc/lite_worker.py --once     (one job, output on the console)

Stdlib only. Needs ffmpeg.exe in %LOCALAPPDATA%\\DDflix (or DDFLIX_FFMPEG). Talks only to the home server on the LAN."""
import http.client
import json
import logging
import logging.handlers
import msvcrt
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

SERVER = os.environ.get('DDFLIX_LAN', 'http://192.168.1.156:8090').rstrip('/')
HOME = os.path.join(os.environ.get('LOCALAPPDATA', '.'), 'DDflix')
FFMPEG = os.environ.get('DDFLIX_FFMPEG', os.path.join(HOME, 'ffmpeg.exe'))
WORK = os.path.join(HOME, 'work')
IDLE_WAIT = 300
LOW = 0x00004000  # BELOW_NORMAL_PRIORITY_CLASS
NOWIN = 0x08000000  # CREATE_NO_WINDOW

os.makedirs(WORK, exist_ok=True)
log = logging.getLogger('lite')
log.setLevel(logging.INFO)
_h = logging.handlers.RotatingFileHandler(os.path.join(HOME, 'lite_worker.log'), maxBytes=1_000_000, backupCount=2, encoding='utf-8')
_h.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
log.addHandler(_h)
if sys.stdout and sys.stdout.isatty():
    log.addHandler(logging.StreamHandler(sys.stdout))


def api(path, method='GET', body=None, timeout=30):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(SERVER + path, data=data, method=method, headers={'Content-Type': 'application/json'} if data else {})
    with urllib.request.urlopen(r, timeout=timeout) as resp:
        return json.loads(resp.read() or b'{}')


def encode(job, out, gpu=True):
    src = SERVER + job['src']
    vf = "scale=-2:'min(1080,ih)'"
    if gpu:
        v = ['-c:v', 'h264_nvenc', '-preset', 'p5', '-rc', 'vbr', '-cq', '24', '-b:v', '4500k', '-maxrate', '6M', '-bufsize', '12M']
    else:
        v = ['-c:v', 'libx264', '-preset', 'veryfast', '-crf', '23', '-maxrate', '6M', '-bufsize', '12M']
    cmd = [FFMPEG, '-hide_banner', '-loglevel', 'error', '-nostdin', '-y', '-i', src, '-map', '0:v:0', '-map', '0:a:%d?' % job['audio'],
           '-vf', vf, '-pix_fmt', 'yuv420p'] + v + ['-c:a', 'aac', '-ac', '2', '-b:a', '160k', '-map_metadata', '-1',
                                                    '-movflags', '+faststart', out]
    t0 = time.time()
    p = subprocess.run(cmd, capture_output=True, text=True, creationflags=LOW | NOWIN)
    if p.returncode != 0 or not os.path.exists(out) or os.path.getsize(out) < 1024 * 1024:
        raise RuntimeError('ffmpeg %s: %s' % (p.returncode, (p.stderr or '')[-400:]))
    return time.time() - t0


def upload(mid, path):
    size = os.path.getsize(path)
    host = SERVER.split('//', 1)[1]
    c = http.client.HTTPConnection(host, timeout=600)
    c.putrequest('PUT', '/api/lite/%d' % mid)
    c.putheader('Content-Type', 'video/mp4')
    c.putheader('Content-Length', str(size))
    c.endheaders()
    with open(path, 'rb') as fh:
        while True:
            b = fh.read(1 << 20)
            if not b:
                break
            c.send(b)
    r = c.getresponse()
    body = r.read()
    if r.status != 200:
        raise RuntimeError('upload %s: %s' % (r.status, body[:200]))


def one():
    """One job; False when there is nothing to do (or the server is not reachable)."""
    try:
        job = api('/api/lite/next').get('job')
    except (urllib.error.URLError, OSError, ValueError) as e:
        log.info('server not reachable: %s', e)
        return False
    if not job:
        return False
    mid = job['mediaId']
    out = os.path.join(WORK, '%d.mp4' % mid)
    log.info('copy %s: %s %sp %.1f Mbit/s, %.0f min', mid, job['vcodec'], job['height'], job['bitrate'] / 1e6, job['duration'] / 60)
    try:
        try:
            took = encode(job, out, gpu=True)
        except RuntimeError as e:
            log.info('NVENC failed (%s), trying the CPU', str(e)[:200])
            took = encode(job, out, gpu=False)
        mb = os.path.getsize(out) / 1e6
        upload(mid, out)
        log.info('copy %s done: %.0f MB, %.1f Mbit/s, %.0fs (%.1fx real time)', mid, mb, mb * 8 / job['duration'], took,
                 job['duration'] / max(took, 1))
    except Exception as e:
        log.warning('copy %s failed: %s', mid, str(e)[:300])
        try:
            api('/api/lite/%d/fail' % mid, 'POST', {'error': str(e)[:400]})
        except Exception:
            pass
    finally:
        try:
            os.remove(out)
        except OSError:
            pass
    return True


def main():
    lock = open(os.path.join(HOME, 'lite_worker.lock'), 'w')
    try:
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        return  # already running
    log.info('worker started (server %s, ffmpeg %s)', SERVER, FFMPEG)
    if '--once' in sys.argv:
        one()
        return
    while True:
        if not one():
            time.sleep(IDLE_WAIT)


if __name__ == '__main__':
    main()
