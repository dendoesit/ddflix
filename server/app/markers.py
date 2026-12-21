"""Skip intro / credits markers and trickplay sprite sheets (background jobs, niced).

Markers (v2): 1) chapters named Intro/Opening/Credits/Ending; 2) audio fingerprints (chromaprint) compared between episodes
of the same season: the intro is the longest stretch of identical audio near the start, the credits the identical stretch
near the end. Exposed in /api/media/{id} as markers {intro, credits, v}. Trickplay: one 320-px frame every 10 s, 10x10 tiles
per JPEG sheet, served at /api/media/{id}/trick/{n}.jpg."""
import asyncio
import json
import logging
import os
import re
import struct
import time

from aiohttp import web

from . import config, db
from .util import jerr

log = logging.getLogger('markers')
FP_ITEM = 4096 / 3 / 11025          # seconds per chromaprint item (algorithm 1, 11025 Hz, 1/3 overlap)
HEAD_S, TAIL_S = 900, 420           # fingerprint the first 15 min and the last 7 min
TRICK_DIR = os.path.join(config.DATA_DIR, 'trick')
TI, TCOLS, TROWS, TW = 10, 10, 10, 320
V = 4   # 3: point chapters (Preview Start / openCreditStart ...) and chapter recaps; 4: chapter credits moved back to the black

SCHEMA = """
CREATE TABLE IF NOT EXISTS marker(media_id INTEGER PRIMARY KEY, intro_start REAL, intro_end REAL, intro_src TEXT, intro_conf REAL,
  credits_start REAL, credits_end REAL, credits_src TEXT, credits_conf REAL, v INTEGER, done_at INTEGER);
CREATE TABLE IF NOT EXISTS recap(media_id INTEGER PRIMARY KEY, start REAL, end_ REAL, done_at INTEGER, mtime INTEGER);
CREATE TABLE IF NOT EXISTS fp(media_id INTEGER, part TEXT, data BLOB, PRIMARY KEY(media_id, part));
CREATE TABLE IF NOT EXISTS trick(media_id INTEGER PRIMARY KEY, interval INTEGER, cols INTEGER, rows INTEGER, w INTEGER, h INTEGER,
  sheets INTEGER, done_at INTEGER, failed INTEGER DEFAULT 0);
"""
_schema = {'ok': False}


def schema():
    if not _schema['ok']:
        with db._lock:
            db.conn().executescript(SCHEMA)
            for col in ('recap_start', 'recap_end'):
                try:
                    db.conn().execute('ALTER TABLE marker ADD COLUMN %s REAL' % col)
                except Exception:
                    pass
        _schema['ok'] = True


async def run(args, timeout, binary=False, stderr=False):
    p = await asyncio.create_subprocess_exec('nice', '-n', '15', *args, stdin=asyncio.subprocess.DEVNULL,
                                             stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(p.communicate(), timeout)
    except asyncio.TimeoutError:
        p.kill()
        await p.wait()
        raise RuntimeError('timeout')
    if p.returncode != 0:
        raise RuntimeError(err.decode('utf-8', 'replace')[-300:])
    if stderr:
        return err.decode('utf-8', 'replace')
    return out if binary else out.decode('utf-8', 'replace')


# ---------------- markers
INTRO_RE = re.compile(r'\b(intro|opening|op|generic de (inceput|început)|title sequence)\b', re.I)
CRED_RE = re.compile(r'\b(credits|end ?credits|ending|ed|outro|generic( de final)?)\b', re.I)


RECAP_RE = re.compile(r'\b(recap|previously( on)?|preview)\b', re.I)
# streaming releases (Paramount+, Max, ...) mark points instead of spans: "Preview Start" / "Preview End", "openCreditStart" ...
POINT_RE = re.compile(r'(preview|recap|previouslyon|previously|opencredits?|openingcredits?|intro|opening|titlesequence|'
                      r'closingcredits?|endcredits?)(start|begin|end)$')


def parse_chapters(chs):
    """ffprobe chapters -> (intro, credits, recap), each {start, end, src, conf} or None."""
    intro = credits = recap = None
    pts = {'recap': {}, 'intro': {}, 'credits': {}}
    for c in chs or []:
        title = (c.get('tags') or {}).get('title') or ''
        st, en = float(c.get('start_time') or 0), float(c.get('end_time') or 0)
        m = POINT_RE.match(re.sub(r'[^a-z]', '', title.lower()))
        if m:
            w = m.group(1)
            kind = 'recap' if w.startswith(('preview', 'recap', 'previously')) else 'credits' if w.startswith(('closing', 'end')) else 'intro'
            pts[kind].setdefault('e' if m.group(2) == 'end' else 's', st)
            continue
        if not intro and INTRO_RE.search(title) and en > st:
            intro = {'start': round(st, 2), 'end': round(en, 2), 'src': 'chapters', 'conf': 0.9}
        elif not recap and RECAP_RE.search(title) and en > st and st < 300:
            recap = {'start': round(st, 2), 'end': round(en, 2), 'src': 'chapters', 'conf': 0.9}
        elif CRED_RE.search(title) and st > 0:
            credits = {'start': round(st, 2), 'end': round(en, 2) if en else None, 'src': 'chapters', 'conf': 0.9}
    p = pts['recap']
    if 's' in p and p.get('e', 0) > p['s'] and p['s'] < 300:
        recap = {'start': round(p['s'], 2), 'end': round(p['e'], 2), 'src': 'chapters', 'conf': 0.9}
    p = pts['intro']
    if 's' in p and p.get('e', 0) > p['s']:
        intro = {'start': round(p['s'], 2), 'end': round(p['e'], 2), 'src': 'chapters', 'conf': 0.9}
    p = pts['credits']
    if 's' in p and not credits:
        credits = {'start': round(p['s'], 2), 'end': None, 'src': 'chapters', 'conf': 0.9}
    return intro, credits, recap


async def chapters(path):
    try:
        d = json.loads(await run(['ffprobe', '-v', 'error', '-show_chapters', '-of', 'json', path], 60))
    except Exception:
        return None, None, None
    return parse_chapters(d.get('chapters'))


BLACK_RE = re.compile(r'black_start:([\d.]+) black_end:([\d.]+)')


async def black_before(f, c):
    """Streaming releases put their "Credits" point where the next-episode prompt goes, often 10 s into the end credits (white
    text on black). Returns where the picture went black, if that black run covers the point (keyframes only, about 30 decoded
    frames), else None."""
    s0 = max(0.0, c - 60)
    err = await run(['ffmpeg', '-nostdin', '-hide_banner', '-nostats', '-skip_frame', 'nokey', '-ss', '%.2f' % s0, '-i', f['path'],
                     '-t', '65', '-map', '0:v:0', '-an', '-sn', '-vf', 'blackdetect=d=3:pix_th=0.10', '-f', 'null', '-'], 300, stderr=True)
    pt = c - s0
    for a, b in BLACK_RE.findall(err):
        a, b = float(a), float(b)
        if a < pt - 1 and b >= pt - 0.5:
            return round(s0 + a, 2)
    return None


async def fingerprint(f, part):
    row = db.q1('SELECT data FROM fp WHERE media_id=? AND part=?', (f['id'], part))
    if row:
        return list(struct.unpack('<%dI' % (len(row['data']) // 4), row['data']))
    dur = f['duration'] or 0
    if part == 'head':
        pos = ['-t', str(HEAD_S)]
    else:
        if dur < TAIL_S + 60:
            return []
        pos = ['-ss', str(max(0, dur - TAIL_S))]
    raw = await run(['ffmpeg', '-nostdin', '-v', 'error'] + pos + ['-i', f['path'], '-map', '0:a:0', '-vn', '-sn', '-ac', '1',
                    '-f', 'chromaprint', '-fp_format', 'raw', '-'], 600, binary=True)
    db.x('INSERT OR REPLACE INTO fp(media_id, part, data) VALUES(?,?,?)', (f['id'], part, raw))
    return list(struct.unpack('<%dI' % (len(raw) // 4), raw))


def common(a, b, min_s, max_s):
    """Longest stretch of near-identical audio between two fingerprints -> (a_start, a_end, b_start, b_end) in items, or None."""
    if not a or not b:
        return None
    idx = {}
    for j, v in enumerate(b):
        idx.setdefault(v, []).append(j)
    shifts = {}
    for i, v in enumerate(a):
        for j in idx.get(v, ()):
            shifts[i - j] = shifts.get(i - j, 0) + 1
    best = None
    gap = int(2.5 / FP_ITEM)
    for sh, n in sorted(shifts.items(), key=lambda x: -x[1])[:6]:
        if n < 8:
            break
        run_s = run_e = None
        cur_s = last = None
        for i in range(max(0, sh), min(len(a), len(b) + sh)):
            if bin(a[i] ^ b[i - sh]).count('1') <= 6:
                if cur_s is None or i - last > gap:
                    cur_s = i
                last = i
                if run_s is None or last - cur_s > run_e - run_s:
                    run_s, run_e = cur_s, last
        if run_s is None:
            continue
        ln = (run_e - run_s) * FP_ITEM
        if min_s <= ln <= max_s and (best is None or ln > (best[1] - best[0]) * FP_ITEM):
            best = (run_s, run_e, run_s - sh, run_e - sh)
    return best


async def episode_markers(f):
    intro, credits, recap = await chapters(f['path'])
    dur = f['duration'] or 0
    if credits and credits.get('start') and dur and dur - credits['start'] < 240:
        try:
            b = await black_before(f, credits['start'])
            if b is not None:
                log.info('markers %s: credits %.1f -> %.1f (black)', f['id'], credits['start'], b)
                credits = dict(credits, start=b)
        except Exception as e:
            log.info('markers %s: blackdetect %s', f['id'], str(e)[:200])
    if f['season'] is None or (intro and credits):
        return intro, credits, recap
    sib = db.q('SELECT id, path, duration, season, episode FROM media_file WHERE imdb=? AND season=? AND missing=0 AND live IS NULL AND id<>? '
               'ORDER BY ABS(COALESCE(episode,0)-?) LIMIT 2', (f['imdb'], f['season'], f['id'], f['episode'] or 0))
    if not sib:
        return intro, credits, recap
    dur = f['duration'] or 0
    best_i = best_c = None
    for s in sib:
        if not intro:
            m = common(await fingerprint(f, 'head'), await fingerprint(s, 'head'), 15, 180)
            if m and (best_i is None or m[1] - m[0] > best_i[1] - best_i[0]):
                best_i = m
        if not credits and dur:
            m = common(await fingerprint(f, 'tail'), await fingerprint(s, 'tail'), 15, TAIL_S)
            if m and (best_c is None or m[1] - m[0] > best_c[1] - best_c[0]):
                best_c = m
    if not intro and not best_i:
        intro = {'start': None, 'end': None, 'src': 'none', 'conf': None}   # compared with a sibling: really no intro
    if best_i:
        st, en = best_i[0] * FP_ITEM, best_i[1] * FP_ITEM
        intro = {'start': round(0 if st < 3 else st, 2), 'end': round(en, 2), 'src': 'chromaprint', 'conf': 0.75}
    if best_c:
        base = max(0, dur - TAIL_S)
        st, en = base + best_c[0] * FP_ITEM, base + best_c[1] * FP_ITEM
        credits = {'start': round(st, 2), 'end': None if dur - en < 20 else round(en, 2), 'src': 'chromaprint', 'conf': 0.7}
    return intro, credits, recap


def save_markers(mid, intro, credits, recap=None):
    i, c, r = intro or {}, credits or {}, recap or {}
    db.x('INSERT OR REPLACE INTO marker(media_id, intro_start, intro_end, intro_src, intro_conf, credits_start, credits_end, credits_src, '
         'credits_conf, recap_start, recap_end, v, done_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
         (mid, i.get('start'), i.get('end'), i.get('src'), i.get('conf'), c.get('start'), c.get('end'), c.get('src'), c.get('conf'),
          r.get('start'), r.get('end'), V, db.now()))


# ---------------- recap ("previously on"): the first minutes repeat lines of earlier episodes. Found from subtitle text only
# (no video read): a run of cues near the start whose text appears in the subtitles of the earlier episodes of the show.
_TAGS, _NORM = re.compile(r'<[^>]+>|\{[^}]*\}'), re.compile(r'[^a-z0-9 ]+')


def _norm(t):
    return ' '.join(_NORM.sub(' ', _TAGS.sub(' ', t).lower().replace('\n', ' ')).split())


def grams(cues, n=3):
    """Word n-grams of a whole subtitle (across cue and line breaks: different releases split lines differently)."""
    w = _norm(' '.join(c[2] for c in cues)).split()
    return {' '.join(w[i:i + n]) for i in range(len(w) - n + 1)}


def find_recap(cues, earlier):
    """cues: [[start, end, text]] of this episode; earlier: grams() of earlier episodes -> (start, end) or None.
    A cue is repeated when most of its word triples were said before; a recap is a run of those near the start."""
    run_s = run_e = lone = None
    hits = miss = 0
    for st, en, txt in cues:
        if st > 420:
            break
        if run_e is not None and st - run_e > 20:
            break                 # 20 s without a repeated line: the episode has started
        w = _norm(txt).split()
        if len(w) < 4:            # music notes, "fucking hell", names: neutral
            continue
        g = [' '.join(w[i:i + 3]) for i in range(len(w) - 2)]
        if sum(x in earlier for x in g) >= (len(g) if len(w) < 6 else 0.6 * len(g)):   # short lines: every triple
            if run_s is None:
                run_s = st
            elif miss >= 2 and not lone:
                lone = en                 # one hit after a gap: only counts if the next spoken line is repeated too
                miss = 0
                continue
            run_e, hits, miss, lone = en, hits + 1, 0, None
        elif run_s is not None:
            miss += 1
            if lone or miss >= 4:
                break
        elif st > 120:            # nothing repeated in the first 2 minutes: no recap
            break
    if run_s is None or hits < 5 or run_e - run_s < 15:
        return None
    return (0.0 if run_s < 20 else max(0.0, run_s - 1.0)), round(run_e + 1.0, 2)


def recap_of(f):
    """Cached; recomputed when the file changes or (not found yet) every 6 h, since earlier episodes' subtitles may arrive later."""
    if f['season'] is None or not f['episode'] or (f['season'] == 1 and f['episode'] == 1):
        return None
    r = db.q1('SELECT * FROM recap WHERE media_id=?', (f['id'],))
    if r and r['mtime'] == f['mtime'] and (r['end_'] is not None or db.now() - r['done_at'] < 6 * 3600):
        return {'start': r['start'], 'end': r['end_'], 'src': 'subs', 'conf': 0.8} if r['end_'] is not None else None
    from . import subs
    found = None
    try:
        cues = subs.reference(f)
        prev = db.q('SELECT * FROM media_file WHERE imdb=? AND missing=0 AND live IS NULL AND season IS NOT NULL AND '
                    '(season < ? OR (season = ? AND episode < ?)) ORDER BY season DESC, episode DESC LIMIT 6',
                    (f['imdb'], f['season'], f['season'], f['episode']))
        earlier = set()
        for p in prev:
            earlier |= grams(subs.reference(p) or [])
        if cues and earlier:
            found = find_recap(cues, earlier)
    except Exception as e:
        log.info('recap %s: %s', f['id'], str(e)[:150])
    db.x('INSERT OR REPLACE INTO recap(media_id, start, end_, done_at, mtime) VALUES(?,?,?,?,?)',
         (f['id'], found and found[0], found and found[1], db.now(), f['mtime']))
    return {'start': found[0], 'end': found[1], 'src': 'subs', 'conf': 0.8} if found else None


def markers_out(mid):
    schema()
    r = db.q1('SELECT * FROM marker WHERE media_id=?', (mid,))
    f = db.q1('SELECT * FROM media_file WHERE id=?', (mid,))
    if r and r['recap_end'] is not None:   # the file's own chapters say exactly where the recap is
        rc = {'start': r['recap_start'], 'end': r['recap_end'], 'src': 'chapters', 'conf': 0.9}
    else:
        rc = recap_of(f) if f else None
    if not r:
        return {'intro': None, 'credits': None, 'recap': rc, 'v': V} if rc else None
    intro = {'start': r['intro_start'], 'end': r['intro_end'], 'src': r['intro_src'], 'conf': r['intro_conf']} if r['intro_end'] else None
    credits = {'start': r['credits_start'], 'end': r['credits_end'], 'src': r['credits_src'], 'conf': r['credits_conf']} \
        if r['credits_start'] is not None else None
    if rc and intro and rc['end'] > intro['start']:
        rc = None if rc['start'] >= intro['start'] - 10 else dict(rc, end=intro['start'])
    return {'intro': intro, 'credits': credits, 'recap': rc, 'v': V}


# ---------------- trickplay
def trick_size(f):
    w, h = f['width'] or 1920, f['height'] or 1080
    th = max(2, int(round(TW * h / w / 2)) * 2)
    return TW, th


async def make_trick(f):
    dur = f['duration'] or 0
    if dur < 60:
        return
    w, h = trick_size(f)
    out = os.path.join(TRICK_DIR, str(f['id']))
    tmp = out + '.tmp'
    import shutil
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    vf = 'fps=1/%d,scale=%d:%d' % (TI, w, h)
    if f['hdr'] in ('hdr10', 'hlg'):
        vf += ',zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv'
    vf += ',format=yuvj420p,tile=%dx%d' % (TCOLS, TROWS)
    await run(['ffmpeg', '-nostdin', '-v', 'error', '-skip_frame', 'nokey', '-i', f['path'], '-map', '0:v:0', '-an', '-sn', '-vf', vf,
               '-vsync', 'vfr', '-q:v', '6', os.path.join(tmp, '%d.jpg')], max(900, dur))
    sheets = len([x for x in os.listdir(tmp) if x.endswith('.jpg')])
    if not sheets:
        raise RuntimeError('no sheets')
    shutil.rmtree(out, ignore_errors=True)
    os.replace(tmp, out)
    db.x('INSERT OR REPLACE INTO trick(media_id, interval, cols, rows, w, h, sheets, done_at, failed) VALUES(?,?,?,?,?,?,?,?,0)',
         (f['id'], TI, TCOLS, TROWS, w, h, sheets, db.now()))


def trick_out(mid):
    schema()
    r = db.q1('SELECT * FROM trick WHERE media_id=? AND failed=0', (mid,))
    if not r or not os.path.isdir(os.path.join(TRICK_DIR, str(mid))):
        return None
    return {'interval': r['interval'], 'cols': r['cols'], 'rows': r['rows'], 'w': r['w'], 'h': r['h'], 'sheets': r['sheets'],
            'url': '/api/media/%d/trick/' % mid}


async def trick_file(request):
    from . import play
    mid = int(request.match_info['mid'])
    f = play.media_file(mid)
    if not f or not play.allowed_imdb(request, f['imdb']):
        return jerr(404, 'media not found')
    fn = os.path.join(TRICK_DIR, str(mid), '%d.jpg' % int(request.match_info['n']))
    if not os.path.exists(fn):
        return jerr(404, 'no sheet')
    return web.FileResponse(fn, headers={'Content-Type': 'image/jpeg', 'Cache-Control': 'private, max-age=86400'})


# ---------------- job: newest files first, one at a time
_busy = {'on': False}


async def job():
    schema()
    if _busy['on']:
        return
    _busy['on'] = True
    try:
        from . import play
        t0 = time.time()
        while time.time() - t0 < 1500:
            if play.busy():
                # someone watches: only the title on screen gets its seek thumbnails (keyframes only, niced), nothing else
                mid = play.ACTIVE.get('mid')
                f = db.q1('SELECT * FROM media_file m WHERE id=? AND missing=0 AND live IS NULL AND duration > 60 AND NOT EXISTS '
                          '(SELECT 1 FROM trick t WHERE t.media_id=m.id)', (mid,)) if mid else None
                if not f:
                    break
                try:
                    await make_trick(f)
                    log.info('trickplay %s done (while watching)', f['id'])
                except Exception as e:
                    log.info('trickplay %s failed: %s', f['id'], str(e)[:200])
                    db.x('INSERT OR REPLACE INTO trick(media_id, failed, done_at) VALUES(?,1,?)', (f['id'], db.now()))
                continue
            # no marker yet, or no intro found while no finished sibling existed to compare with (looked at again once one does)
            f = db.q1('SELECT * FROM media_file m WHERE missing=0 AND live IS NULL AND season IS NOT NULL AND duration > 300 AND (NOT EXISTS '
                      '(SELECT 1 FROM marker k WHERE k.media_id=m.id AND k.v=?) OR (EXISTS (SELECT 1 FROM marker k WHERE k.media_id=m.id '
                      'AND k.intro_end IS NULL AND k.intro_src IS NULL) AND EXISTS (SELECT 1 FROM media_file s WHERE s.imdb=m.imdb AND '
                      's.season=m.season AND s.id<>m.id AND s.missing=0 AND s.live IS NULL))) ORDER BY added_at DESC LIMIT 1', (V,))
            if f:
                try:
                    intro, credits, recap = await episode_markers(f)
                except Exception as e:
                    log.info('markers %s: %s', f['id'], str(e)[:200])
                    intro, credits, recap = {'src': 'error'}, None, None    # not picked again by the query above
                save_markers(f['id'], intro, credits, recap)
                log.info('markers %s S%sE%s: intro=%s credits=%s recap=%s', f['id'], f['season'], f['episode'],
                         intro and (intro.get('start'), intro.get('end')), credits and credits['start'], recap and (recap['start'], recap['end']))
                continue
            f = db.q1('SELECT * FROM media_file m WHERE missing=0 AND live IS NULL AND duration > 60 AND NOT EXISTS '
                      '(SELECT 1 FROM trick t WHERE t.media_id=m.id) ORDER BY added_at DESC LIMIT 1')
            if not f:
                # movies: chapter markers only (cheap)
                f = db.q1('SELECT * FROM media_file m WHERE missing=0 AND live IS NULL AND season IS NULL AND NOT EXISTS '
                          '(SELECT 1 FROM marker k WHERE k.media_id=m.id AND k.v=?) LIMIT 1', (V,))
                if not f:
                    break
                save_markers(f['id'], *(await chapters(f['path'])))
                continue
            try:
                await make_trick(f)
                log.info('trickplay %s done', f['id'])
            except Exception as e:
                log.info('trickplay %s failed: %s', f['id'], str(e)[:200])
                db.x('INSERT OR REPLACE INTO trick(media_id, failed, done_at) VALUES(?,1,?)', (f['id'], db.now()))
    finally:
        _busy['on'] = False


def routes(app):
    app.router.add_get('/api/media/{mid:\\d+}/trick/{n:\\d+}.jpg', trick_file)
