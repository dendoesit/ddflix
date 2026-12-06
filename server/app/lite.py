"""Light copies for watching away from home. The home is behind the ISP's CGNAT, so outside the only way in is the
Tailscale Funnel, which carries ~6-20 Mbit/s: heavy files (10-30 Mbit/s, 4K) cannot play through it, and HA Green is far
too weak to transcode live. The home PC (RTX 4070) makes, ahead of time, an H.264 1080p ~4 Mbit/s MP4 of each heavy file
(pc/lite_worker.py, ~15x real time) and uploads it here; it is kept on the NAS next to the library (hidden folder, not
scanned). Browsers on the public route get the light copy as a plain MP4 (instant seeking with range requests); at home
everything stays the original. The copies are capped (LITE_CAP_GB), the least recently used go first."""
import json
import logging
import os
import time

from aiohttp import web

from . import config, db
from .util import body, jerr, jok

log = logging.getLogger('lite')
LITE_DIR = os.path.join(config.MEDIA_DIR, '.ddflix-lite')
CAP = float(os.environ.get('LITE_CAP_GB', '150')) * 1024 ** 3
HEAVY_BPS = 6.5e6        # above this average bitrate a copy is made (the public route carries ~6-20 Mbit/s)
STALE_CLAIM = 3 * 3600   # a worker that took a job and vanished (PC turned off) frees it after this
_schema = {'ok': False}


def schema():
    if _schema['ok']:
        return
    db.x('CREATE TABLE IF NOT EXISTS lite(media_id INTEGER PRIMARY KEY, state TEXT, size INTEGER, audio_n INTEGER, '
         'made_at INTEGER, used_at INTEGER, claimed_at INTEGER, tries INTEGER DEFAULT 0, src_size INTEGER, info TEXT)')
    _schema['ok'] = True


def path_of(mid):
    return os.path.join(LITE_DIR, '%d.mp4' % mid)


def bitrate(f):
    return (f['size'] or 0) * 8 / f['duration'] if f['duration'] else 0


def needs_copy(f):
    """Heavy for the public route, or HEVC (most browsers outside Safari cannot play it)."""
    return bool(f['duration'] and f['duration'] > 60 and (bitrate(f) > HEAVY_BPS or f['vcodec'] == 'hevc'))


def ready(mid):
    """The light copy of this file, if there is one (and it belongs to the current version of the file)."""
    schema()
    r = db.q1("SELECT * FROM lite WHERE media_id=? AND state='ready'", (mid,))
    if not r or not os.path.exists(path_of(mid)):
        return None
    f = db.q1('SELECT size FROM media_file WHERE id=?', (mid,))
    if f and r['src_size'] and f['size'] != r['src_size']:  # the file was replaced (another release): the copy is stale
        return None
    return r


def default_audio(f):
    try:
        au = [s for s in (json.loads(f['probe'] or '{}').get('streams') or []) if s.get('codec_type') == 'audio']
    except ValueError:
        au = []
    for n, s in enumerate(au):
        if (s.get('disposition') or {}).get('default'):
            return n
    return 0


def queue(limit=50):
    """Files that should get a copy, most useful first: being watched / recently watched, then newest."""
    schema()
    rows = db.q("SELECT m.*, (SELECT MAX(p.updated_at) FROM progress p WHERE p.media_id=m.id) watched_at, "
                "l.state lstate, l.tries ltries, l.claimed_at lclaimed, l.src_size lsrc FROM media_file m "
                "LEFT JOIN lite l ON l.media_id=m.id WHERE m.missing=0 AND m.live IS NULL")
    now = time.time()
    out = []
    for f in rows:
        if not needs_copy(f) or f['hdr']:   # HDR: the PC's ffmpeg has no tone mapping yet
            continue
        st = f['lstate']
        if st == 'ready' and (not f['lsrc'] or f['lsrc'] == f['size']):
            continue
        if st == 'working' and now - (f['lclaimed'] or 0) < STALE_CLAIM:
            continue
        if st == 'failed' and (f['ltries'] or 0) >= 3:
            continue
        out.append(f)
    out.sort(key=lambda f: (-(f['watched_at'] or 0), -(f['added_at'] or 0)))
    return out[:limit]


def enforce_cap():
    rows = db.q("SELECT media_id, size, used_at, made_at FROM lite WHERE state='ready' ORDER BY COALESCE(used_at, made_at)")
    total = sum(r['size'] or 0 for r in rows)
    for r in rows:
        if total <= CAP:
            break
        try:
            os.remove(path_of(r['media_id']))
        except OSError:
            pass
        db.x("UPDATE lite SET state='evicted' WHERE media_id=?", (r['media_id'],))
        total -= r['size'] or 0
        log.info('light copy %s removed (space cap)', r['media_id'])


def stats():
    schema()
    r = db.q1("SELECT COUNT(*) n, COALESCE(SUM(size),0) b FROM lite WHERE state='ready'")
    w = db.q1("SELECT COUNT(*) n FROM lite WHERE state='working'")
    return {'ready': r['n'], 'bytes': r['b'], 'working': w['n'], 'waiting': len(queue(500)), 'capGB': CAP / 1024 ** 3}


# ---------------- worker API (home network only)
def _home_only(request):
    from . import auth
    return not auth.is_public(request) and auth.trusted(request)


async def next_job(request):
    if not _home_only(request):
        return jerr(403, 'home network only')
    q = queue(1)
    if not q:
        return jok({'job': None})
    f = q[0]
    n = default_audio(f)
    db.x('INSERT INTO lite(media_id, state, claimed_at, audio_n, src_size, tries) VALUES(?,?,?,?,?,0) ON CONFLICT(media_id) DO UPDATE '
         "SET state='working', claimed_at=excluded.claimed_at, audio_n=excluded.audio_n, src_size=excluded.src_size",
         (f['id'], 'working', int(time.time()), n, f['size']))
    log.info('light copy %s claimed (%.1f Mbit/s %s)', f['id'], bitrate(f) / 1e6, f['vcodec'])
    return jok({'job': {'mediaId': f['id'], 'src': '/api/media/%d/file' % f['id'], 'duration': f['duration'], 'audio': n,
                        'height': f['height'], 'vcodec': f['vcodec'], 'bitrate': round(bitrate(f))}})


async def upload(request):
    if not _home_only(request):
        return jerr(403, 'home network only')
    mid = int(request.match_info['mid'])
    r = db.q1('SELECT * FROM lite WHERE media_id=?', (mid,))
    if not r:
        return jerr(404, 'no such job')
    os.makedirs(LITE_DIR, exist_ok=True)
    part = path_of(mid) + '.part'
    n = 0
    with open(part, 'wb') as fh:
        while True:
            chunk = await request.content.read(1 << 20)
            if not chunk:
                break
            fh.write(chunk)
            n += len(chunk)
    if n < 1024 * 1024:
        os.remove(part)
        return jerr(400, 'upload too small')
    os.replace(part, path_of(mid))
    db.x("UPDATE lite SET state='ready', size=?, made_at=?, used_at=NULL, info=NULL WHERE media_id=?", (n, int(time.time()), mid))
    log.info('light copy %s ready: %.0f MB', mid, n / 1e6)
    enforce_cap()
    return jok({'ok': True, 'size': n})


async def fail(request):
    if not _home_only(request):
        return jerr(403, 'home network only')
    mid = int(request.match_info['mid'])
    b = await body(request)
    db.x("UPDATE lite SET state='failed', tries=COALESCE(tries,0)+1, info=? WHERE media_id=?", (str(b.get('error'))[:500], mid))
    log.info('light copy %s failed: %s', mid, str(b.get('error'))[:200])
    return jok({'ok': True})


async def serve(request):
    from . import play
    mid = int(request.match_info['mid'])
    f = play.media_file(mid)
    if not f or not play.allowed_imdb(request, f['imdb']) or not ready(mid):
        return jerr(404, 'no light copy')
    play.ACTIVE['at'] = time.time()
    play.ACTIVE['mid'] = mid
    db.x('UPDATE lite SET used_at=? WHERE media_id=?', (int(time.time()), mid))
    return web.FileResponse(path_of(mid), headers={'Content-Type': 'video/mp4', 'Cache-Control': 'private, max-age=3600'})


def routes(app):
    r = app.router
    r.add_get('/api/lite/next', next_job)
    r.add_put('/api/lite/{mid:\\d+}', upload)
    r.add_post('/api/lite/{mid:\\d+}/fail', fail)
    r.add_get('/api/media/{mid:\\d+}/lite', serve)
