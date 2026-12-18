"""What a profile likes -> "Recomandate pentru tine" and "Pentru că îți place X" on the home page.

Seeds (imdb -> weight; positive = liked, negative = disliked):
- the Bingers account export (library.csv / watches.csv / ratings.csv, uploaded once): favourites 3; a series by how many
  episodes were watched (a few 0.5 ... hundreds 2.5); dropped after 1-3 episodes -2; a movie watched 1, rated 1..5 -> -3..+3;
  episode ratings nudge their series; things watched in the last 3 years count fully, older ones 70%;
  the "for later" list is not a seed: those titles get a push among the recommendations;
- a Bingers public profile (bingers.app/@handle, read every 12 h): favourites 3, latest watched 1.5 (new titles since the export);
- DDflix itself: thumbs up / love 2 / 3 and thumbs down -3 (these win), a movie watched / a series followed 1-2,
  a series dropped after an episode or two -1.
Candidates: TMDB "recommendations" of every liked seed and Bingers "Others also watched", weighted by the seed and by the
place in that list, times how much the profile likes the candidate's genres, times its rating. Seen titles are left out;
seeds the profile disliked push their recommendations down."""
import asyncio
import csv
import io
import json
import logging
import math
import os
import re
import time
import zipfile

import aiohttp

from . import config, db, library, tmdb
from .util import body, jerr, jok

log = logging.getLogger('taste')
BINGERS = 'https://bingers.app'
API = 'https://api.bingers.app'
UA = {'User-Agent': 'DDflix/1.0 (home media server)'}
FRESH = 30 * 86400  # Bingers pages / TMDB recommendations are read again after a month
_schema = {'ok': False}
_cache = {}
_running = {'on': False}


def schema():
    if _schema['ok']:
        return
    db.x('CREATE TABLE IF NOT EXISTS bingers_title(slug TEXT PRIMARY KEY, imdb TEXT, tmdb TEXT, type TEXT, name TEXT, year INTEGER, '
         'genres TEXT, similar TEXT, fetched_at INTEGER)')
    db.x('CREATE TABLE IF NOT EXISTS tmdb_title(key TEXT PRIMARY KEY, imdb TEXT, type TEXT, name TEXT, year INTEGER, rating REAL, '
         'recs TEXT, recs_at INTEGER, map_at INTEGER)')
    db.x('CREATE TABLE IF NOT EXISTS taste_seed(profile_id INTEGER, imdb TEXT, src TEXT, weight REAL, name TEXT, slug TEXT, '
         'tmdb TEXT, at INTEGER, PRIMARY KEY(profile_id, imdb, src))')
    _schema['ok'] = True


def handle_of(pid):
    return db.get_setting('bingers:%d' % pid) or None


def export_path(pid):
    return os.path.join(config.DATA_DIR, 'taste', 'bingers-export-%d.zip' % pid)


def put_seed(pid, imdb, src, w, name, slug=None, key=None):
    db.x('INSERT INTO taste_seed(profile_id, imdb, src, weight, name, slug, tmdb, at) VALUES(?,?,?,?,?,?,?,?) '
         'ON CONFLICT(profile_id, imdb, src) DO UPDATE SET weight=excluded.weight, name=excluded.name, '
         'slug=COALESCE(excluded.slug, slug), tmdb=COALESCE(excluded.tmdb, tmdb), at=excluded.at',
         (pid, imdb, src, round(w, 3), name, slug, key, db.now()))


# ---------------- TMDB: ids and recommendations
async def tmdb_imdb(s, key, name=None, year=None, typ=None):
    row = db.q1('SELECT * FROM tmdb_title WHERE key=?', (key,))
    if row and row['map_at']:
        return row['imdb']
    kind, tid = key.split('/')
    try:
        imdb = await tmdb.imdb_of(s, kind, int(tid))
    except Exception as e:
        log.info('tmdb ids %s: %s', key, config.mask(e))
        return None
    db.x('INSERT INTO tmdb_title(key, imdb, type, name, year, map_at) VALUES(?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET '
         'imdb=excluded.imdb, map_at=excluded.map_at, type=COALESCE(type, excluded.type), name=COALESCE(name, excluded.name), '
         'year=COALESCE(year, excluded.year)', (key, imdb, typ or ('series' if kind == 'tv' else 'movie'), name, year, db.now()))
    return imdb


async def tmdb_recs(s, key):
    row = db.q1('SELECT recs, recs_at FROM tmdb_title WHERE key=?', (key,))
    if row and row['recs_at'] and time.time() - row['recs_at'] < FRESH:
        return
    kind = key.split('/')[0]
    try:
        d = await tmdb.get(s, '/%s/recommendations' % key, page=1) or {}
    except Exception as e:
        log.info('tmdb recs %s: %s', key, config.mask(e))
        return
    recs = []
    for x in d.get('results') or []:
        k = '%s/%d' % (kind, x['id'])
        recs.append(k)
        yr = (x.get('first_air_date') or x.get('release_date') or '')[:4]
        db.x('INSERT INTO tmdb_title(key, type, name, year, rating) VALUES(?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET '
             'rating=excluded.rating, name=COALESCE(name, excluded.name), year=COALESCE(year, excluded.year)',
             (k, 'series' if kind == 'tv' else 'movie', x.get('name') or x.get('title'), int(yr) if yr.isdigit() else None,
              x.get('vote_average')))
    db.x('INSERT INTO tmdb_title(key, recs, recs_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET recs=excluded.recs, '
         'recs_at=excluded.recs_at', (key, json.dumps(recs), db.now()))


# ---------------- the Bingers export
def _csv(z, name):
    try:
        raw = z.read(name).decode('utf-8-sig', 'replace')
    except KeyError:
        return []
    return list(csv.DictReader(io.StringIO(raw)))


def export_weights(data):
    """Bingers export zip bytes -> {(tmdb key): (weight, name, year, type, src)}"""
    z = zipfile.ZipFile(io.BytesIO(data))
    lib, watches, ratings = _csv(z, 'library.csv'), _csv(z, 'watches.csv'), _csv(z, 'ratings.csv')
    eps, last = {}, {}
    for w in watches:
        k = ('tv/' if w.get('type') == 'episode' else 'movie/') + (w.get('tmdb_id') or '')
        eps[k] = eps.get(k, 0) + (1 if w.get('type') == 'episode' else 0)
        last[k] = max(last.get(k, ''), w.get('last_watched_at') or '')
    ep_rate = {}
    movie_rate = {}
    for r in ratings:
        if not (r.get('rating') or '').isdigit():
            continue
        if r.get('type') == 'episode':
            ep_rate.setdefault('tv/' + r['tmdb_id'], []).append(int(r['rating']))
        elif r.get('type') == 'movie':
            movie_rate['movie/' + r['tmdb_id']] = int(r['rating'])
    cutoff = time.strftime('%Y-%m-%d', time.gmtime(time.time() - 3 * 365 * 86400))
    out = {}
    for r in lib:
        if not r.get('tmdb_id'):
            continue
        show = r.get('type') == 'show'
        k = ('tv/' if show else 'movie/') + r['tmdb_id']
        yr = int(r['year']) if (r.get('year') or '').isdigit() else None
        typ = 'series' if show else 'movie'
        if r.get('list_status') == 'for_later' and not eps.get(k) and k not in last:
            out.setdefault(k, (0.0, r['title'], yr, typ, 'later'))
            continue
        if show:
            n = eps.get(k, 0)
            if r.get('stopped_watching_at'):
                w = -2.0 if n <= 3 else -0.5 if n < 15 else 0.5
            else:
                w = 0.0 if n == 0 else 0.5 if n < 5 else 1.2 if n < 20 else 2.0 if n < 100 else 2.5
            rs = ep_rate.get(k)
            if rs:
                avg = sum(rs) / len(rs)
                w += 0.5 if avg >= 4 else -1.0 if avg <= 2 else 0
        else:
            w = {5: 3.0, 4: 2.0, 3: 0.5, 2: -1.5, 1: -3.0}.get(movie_rate.get(k), 1.0)
        if r.get('favorite') == 'yes':
            w = max(w, 3.0)
        if w > 0 and (last.get(k) or r.get('added_at') or '') < cutoff:
            w *= 0.7  # watched years ago: tastes move
        if w:
            out[k] = (w, r['title'], yr, typ, 'export')
    return out


async def import_export(s, pid):
    p = export_path(pid)
    if not os.path.exists(p):
        return
    stamp = str(int(os.path.getmtime(p)))
    if db.get_setting('taste_export_at:%d' % pid) == stamp:
        return
    ws = export_weights(open(p, 'rb').read())
    db.x("DELETE FROM taste_seed WHERE profile_id=? AND src IN ('export', 'later')", (pid,))
    n = 0
    for k, (w, name, yr, typ, src) in ws.items():
        imdb = await tmdb_imdb(s, k, name, yr, typ)
        if imdb:
            put_seed(pid, imdb, src, w, name, key=k)
            n += 1
    db.set_setting('taste_export_at:%d' % pid, stamp)
    log.info('bingers export profile %d: %d of %d titles', pid, n, len(ws))


# ---------------- the Bingers public profile
_FM = re.compile(r'^---\n(.*?)\n---\n', re.S)
_SIM = re.compile(r'^- \[[^\]]*\]\(https://bingers\.app/t/([^)/\s]+)\)', re.M)


def parse_md(slug, text):
    """Front matter (type, year, genres, IMDb / TMDB ids, name) + the slugs under "Others also watched"."""
    text = text.replace('\r\n', '\n')
    m = _FM.match(text)
    fm = m.group(1) if m else ''

    def val(k):
        x = re.search(r'^%s:\s*"?([^"\n]*)"?\s*$' % k, fm, re.M)
        return x.group(1).strip() if x else None
    imdb = re.search(r'^\s+imdb:\s*"?(tt\d+)"?', fm, re.M)
    tm = re.search(r'^\s+tmdb:\s*"?((?:tv|movie)/\d+)"?', fm, re.M)
    gs = re.search(r'^genres:\s*(\[.*\])\s*$', fm, re.M)
    try:
        genres = json.loads(gs.group(1)) if gs else []
    except ValueError:
        genres = []
    sim = []
    part = text.split('## Others also watched', 1)
    if len(part) == 2:
        sim = _SIM.findall(part[1].split('\n## ', 1)[0])
    year = val('year')
    return {'slug': slug, 'imdb': imdb.group(1) if imdb else None, 'tmdb': tm.group(1) if tm else None,
            'type': 'series' if val('type') == 'show' else 'movie', 'name': val('title'),
            'year': int(year) if year and year.isdigit() else None, 'genres': genres, 'similar': sim[:15]}


async def title_info(s, slug):
    row = db.q1('SELECT * FROM bingers_title WHERE slug=?', (slug,))
    if row and time.time() - (row['fetched_at'] or 0) < FRESH:
        return row
    try:
        async with s.get('%s/t/%s.md' % (BINGERS, slug), headers=UA, timeout=aiohttp.ClientTimeout(total=20)) as r:
            if r.status == 404:
                text = None
            else:
                r.raise_for_status()
                text = await r.text()
    except Exception as e:
        log.info('bingers %s: %s', slug, str(e)[:100])
        return row
    await asyncio.sleep(1)  # polite: one page a second
    d = parse_md(slug, text) if text else {'slug': slug, 'imdb': None, 'tmdb': None, 'type': None, 'name': None, 'year': None,
                                           'genres': [], 'similar': []}
    db.x('INSERT INTO bingers_title(slug, imdb, tmdb, type, name, year, genres, similar, fetched_at) VALUES(?,?,?,?,?,?,?,?,?) '
         'ON CONFLICT(slug) DO UPDATE SET imdb=excluded.imdb, tmdb=excluded.tmdb, type=excluded.type, name=excluded.name, '
         'year=excluded.year, genres=excluded.genres, similar=excluded.similar, fetched_at=excluded.fetched_at',
         (slug, d['imdb'], d['tmdb'], d['type'], d['name'], d['year'], json.dumps(d['genres']), json.dumps(d['similar']), db.now()))
    return db.q1('SELECT * FROM bingers_title WHERE slug=?', (slug,))


async def profile_lists(s, handle):
    """-> [(slug, favourite)]: the public profile's latest 12 shows / movies and up to 12 favourites of each."""
    out = []
    for kind in ('show', 'movie'):
        for fav in (True, False):
            url = '%s/users/%s/library?kind=%s%s' % (API, handle, kind, '&favorites=1' if fav else '')
            async with s.get(url, headers=UA, timeout=aiohttp.ClientTimeout(total=20)) as r:
                r.raise_for_status()
                d = await r.json(content_type=None)
            out += [(i['slug'], fav) for i in d.get('items') or [] if i.get('slug')]
    return out


async def sync_profile(s, pid, handle):
    n = 0
    for slug, fav in await profile_lists(s, handle):
        t = await title_info(s, slug)
        if not t or not t['imdb']:
            continue
        src, w = ('bingers-fav', 3.0) if fav else ('bingers', 1.5)
        put_seed(pid, t['imdb'], src, w, t['name'], slug=slug, key=t['tmdb'])
        n += 1
    log.info('bingers @%s: %d titles', handle, n)


# ---------------- background job
async def job():
    if _running['on']:
        return
    _running['on'] = True
    try:
        await _job()
    finally:
        _running['on'] = False


async def _job():
    schema()
    pids = [p['id'] for p in db.q("SELECT id FROM profile WHERE kind != 'kids'")
            if handle_of(p['id']) or os.path.exists(export_path(p['id']))]
    if not pids:
        return
    async with aiohttp.ClientSession() as s:
        for pid in pids:
            if tmdb.configured():
                await import_export(s, pid)
            if handle_of(pid):
                try:
                    await sync_profile(s, pid, handle_of(pid))
                except Exception as e:
                    log.info('bingers @%s: %s', handle_of(pid), str(e)[:100])
            # recommendations of every liked seed (TMDB), "Others also watched" of the Bingers ones
            for r in db.q('SELECT DISTINCT tmdb, slug FROM taste_seed WHERE profile_id=? AND weight >= 1', (pid,)):
                if r['tmdb'] and tmdb.configured():
                    await tmdb_recs(s, r['tmdb'])
                if r['slug']:
                    t = await title_info(s, r['slug'])
                    for sl in (db.jl(t['similar'], []) if t else []) or []:
                        await title_info(s, sl)
            _cache.clear()
            # the best candidates need an IMDb id and a title row (poster, genres, rating) to be shown
            for typ in ('series', 'movie'):
                for c in candidates(pid, typ, mapped_only=False)[:90]:
                    imdb = c['imdb'] or (await tmdb_imdb(s, c['key'], c['name'], c['year'], typ) if c['key'] else None)
                    if imdb:
                        await library.ensure_title(s, imdb, c['name'], c['year'], typ)
            for r in db.q('SELECT DISTINCT imdb, name FROM taste_seed WHERE profile_id=? AND ABS(weight) >= 1 AND imdb NOT IN '
                          '(SELECT imdb FROM title WHERE genres IS NOT NULL AND genres != \'[]\')', (pid,)):
                await library.ensure_title(s, r['imdb'], r['name'], None, None)  # genres of the seeds -> genre taste
            _cache.clear()


# ---------------- the taste
def seeds(pid, with_names=False):
    """imdb -> weight. An explicit DDflix rating wins; otherwise a dislike from the history beats a weak like."""
    schema()
    w, names = {}, {}
    for r in db.q("SELECT imdb, src, weight, name FROM taste_seed WHERE profile_id=? AND src != 'later'", (pid,)):
        names[r['imdb']] = r['name']
        old = w.get(r['imdb'])
        v = r['weight']
        if old is None:
            w[r['imdb']] = v
        elif v < 0 or old < 0:
            w[r['imdb']] = max(old, v) if max(old, v) >= 2 else min(old, v)
        else:
            w[r['imdb']] = max(old, v)
    rows = db.q('SELECT m.imdb, MIN(m.season) season, MAX(p.watched) done, COUNT(DISTINCT CASE WHEN p.watched=1 OR p.position > 300 '
                'THEN m.id END) eps, MAX(p.updated_at) at FROM progress p JOIN media_file m ON m.id=p.media_id WHERE p.profile_id=? '
                'AND m.imdb IS NOT NULL GROUP BY m.imdb', (pid,))
    for r in rows:
        if r['season'] is None:
            v = 1.0 if r['done'] else 0
        elif r['eps'] >= 3:
            v = 1.0 + min(1.0, r['eps'] / 10)
        elif r['at'] and db.now() - r['at'] > 14 * 86400:
            v = -1.0  # tried it here, never went on
        else:
            v = 0
        if v and (r['imdb'] not in w or (v > 0 and w[r['imdb']] > 0 and v > w[r['imdb']])):
            w[r['imdb']] = v
    for r in db.q('SELECT imdb, value FROM rating WHERE profile_id=? AND value != 0', (pid,)):
        w[r['imdb']] = {-1: -3.0, 1: 2.0, 2: 3.0}.get(r['value'], 0)
    return (w, names) if with_names else w


def _genres(imdb):
    t = db.q1('SELECT genres FROM title WHERE imdb=?', (imdb,))
    g = db.jl(t['genres'], []) if t else []
    if not g:
        b = db.q1('SELECT genres FROM bingers_title WHERE imdb=?', (imdb,))
        g = db.jl(b['genres'], []) if b else []
    return g or []


def genre_weights(sd):
    gw = {}
    for imdb, w in sd.items():
        for g in _genres(imdb):
            gw[g] = gw.get(g, 0) + w
    top = max([v for v in gw.values() if v > 0] or [1])
    return {g: v / top for g, v in gw.items()}


def similar_lists(imdb, tkey, slug, maps):
    """Ordered lists of (imdb or None, tmdb key or None, name, year, type) recommended from one seed."""
    tm_by_key, b_by_slug = maps
    out = []
    if tkey and tkey in tm_by_key and tm_by_key[tkey]['recs']:
        out.append([(tm_by_key[k]['imdb'], k, tm_by_key[k]['name'], tm_by_key[k]['year'], tm_by_key[k]['type'])
                    for k in json.loads(tm_by_key[tkey]['recs']) if k in tm_by_key])
    b = b_by_slug.get(slug) if slug else None
    if b and b['similar']:
        out.append([(b_by_slug[s_]['imdb'], b_by_slug[s_]['tmdb'], b_by_slug[s_]['name'], b_by_slug[s_]['year'], b_by_slug[s_]['type'])
                    for s_ in json.loads(b['similar']) if s_ in b_by_slug and b_by_slug[s_]['imdb']])
    return out


def _maps():
    return ({r['key']: r for r in db.q('SELECT key, imdb, name, year, type, rating, recs FROM tmdb_title')},
            {r['slug']: r for r in db.q('SELECT slug, imdb, tmdb, name, year, type, similar FROM bingers_title')})


def candidates(pid, typ=None, mapped_only=True):
    """[{imdb, key, name, year, type, score, because}] best first."""
    key = (pid, typ, mapped_only, db.now() // 600)
    if key in _cache:
        return _cache[key]
    schema()
    sd, names = seeds(pid, True)
    gw = genre_weights(sd)
    maps = _maps()
    seen = set(sd) | {r['imdb'] for r in db.q('SELECT DISTINCT m.imdb FROM progress p JOIN media_file m ON m.id=p.media_id '
                                               'WHERE p.profile_id=? AND m.imdb IS NOT NULL', (pid,))}
    seed_refs = {r['imdb']: dict(r) for r in db.q('SELECT imdb, MAX(tmdb) tmdb, MAX(slug) slug FROM taste_seed WHERE profile_id=? '
                                            'GROUP BY imdb', (pid,))}
    tm_imdb = {r['imdb']: r['key'] for r in maps[0].values() if r['imdb']}
    score, why, info = {}, {}, {}
    for imdb, w in sd.items():
        if abs(w) < 0.5:
            continue
        ref = seed_refs.get(imdb) or {}
        for lst in similar_lists(imdb, ref.get('tmdb') or tm_imdb.get(imdb), ref.get('slug'), maps):
            for i, (ci, ck, cn, cy, ct) in enumerate(lst[:20]):
                cid = ci or ('tmdb:' + ck if ck else None)
                if not cid or ci in seen:
                    continue
                part = w * (1.0 - i / 25.0)
                score[cid] = score.get(cid, 0) + part
                info.setdefault(cid, (ci, ck, cn, cy, ct))
                if part > why.get(cid, (0, ''))[0]:
                    why[cid] = (part, names.get(imdb))
    # the "for later" list: wanted once, pushed up
    for r in db.q("SELECT s.imdb, s.name, s.tmdb FROM taste_seed s WHERE s.profile_id=? AND s.src='later'", (pid,)):
        if r['imdb'] in seen:
            continue
        score[r['imdb']] = score.get(r['imdb'], 0) + 1.5
        info.setdefault(r['imdb'], (r['imdb'], r['tmdb'], r['name'], None, 'series' if (r['tmdb'] or '').startswith('tv/') else 'movie'))
        why.setdefault(r['imdb'], (0, 'lista ta „de văzut”'))
    ids = [i[0] for i in info.values() if i[0]]
    trow = {r['imdb']: r for r in db.q('SELECT imdb, type, imdb_rating, genres FROM title WHERE imdb IN (%s)' % ','.join('?' * len(ids)),
                                       ids)} if ids else {}
    out = []
    for cid, sc in score.items():
        if sc <= 0:
            continue
        ci, ck, cn, cy, ct = info[cid]
        t = trow.get(ci)
        if mapped_only and not t:
            continue
        ct = (t['type'] if t else None) or ct
        if typ and ct != typ:
            continue
        gs = (db.jl(t['genres'], []) if t else []) or (_genres(ci) if ci else [])
        aff = sum(gw.get(g, 0) for g in gs) / len(gs) if gs else 0.3
        if aff < 0:
            continue  # mostly genres the profile dislikes
        tm = maps[0].get(ck) if ck else None
        r = (t['imdb_rating'] if t else None) or (tm['rating'] if tm else None) or 7.0
        out.append({'imdb': ci, 'key': ck, 'name': cn, 'year': cy, 'type': ct,
                    'score': round(sc * (0.5 + aff) * (max(r, 4.0) / 7.5) ** 2, 3), 'because': why.get(cid, (0, None))[1]})
    out.sort(key=lambda x: -x['score'])
    _cache[key] = out
    return out


def favourites(pid, typ=None, n=2):
    """Loved titles for "Pentru că îți place X" rows: a different pair every day."""
    sd, names = seeds(pid, True)
    rows = db.q('SELECT imdb, type FROM title WHERE imdb IN (%s)' % ','.join('?' * len(sd)), list(sd)) if sd else []
    tp = {r['imdb']: r['type'] for r in rows}
    favs = sorted(i for i, w in sd.items() if w >= 3 and names.get(i) and (not typ or tp.get(i) == typ))
    if not favs:
        return []
    k = (db.now() // 86400) % len(favs)
    return [{'imdb': i, 'name': names[i]} for i in (favs[k:] + favs[:k])[:n]]


def similar_of(pid, fav):
    sd = seeds(pid)
    maps = _maps()
    ref = db.q1('SELECT MAX(tmdb) tmdb, MAX(slug) slug FROM taste_seed WHERE profile_id=? AND imdb=?', (pid, fav['imdb'])) or {}
    tk = ref['tmdb'] or next((r['key'] for r in maps[0].values() if r['imdb'] == fav['imdb']), None)
    out = []
    for lst in similar_lists(fav['imdb'], tk, ref['slug'], maps):
        for ci, *_ in lst:
            if ci and sd.get(ci, 0) == 0 and ci not in out:
                out.append(ci)
    return out


# ---------------- API
async def get_taste(request):
    p = request['profile']
    if not p:
        return jerr(401, 'no profile')
    sd, names = seeds(p['id'], True)
    gw = genre_weights(sd)
    return jok({'bingers': handle_of(p['id']), 'export': os.path.exists(export_path(p['id'])), 'seeds': len(sd),
                'liked': [names.get(i) or i for i, w in sorted(sd.items(), key=lambda x: -x[1]) if w >= 2][:40],
                'disliked': [names.get(i) or i for i, w in sd.items() if w < 0],
                'genres': {g: round(v, 2) for g, v in sorted(gw.items(), key=lambda x: -x[1])[:15]},
                'recommended': candidates(p['id'])[:40]})


async def set_bingers(request):
    p = request['profile']
    if not p or p['kind'] == 'kids':
        return jerr(400, 'adult profile only')
    b = await body(request)
    h = re.sub(r'^.*bingers\.app/@?|[?#].*$', '', str(b.get('handle') or '').strip()).lstrip('@')
    if h and not re.fullmatch(r'[A-Za-z0-9_.-]{2,40}', h):
        return jerr(400, 'bad handle')
    db.set_setting('bingers:%d' % p['id'], h)
    if h:
        asyncio.ensure_future(job())
    return jok({'ok': True, 'bingers': h or None})


async def upload_export(request):
    """The zip from Bingers (Settings -> export): the whole history at once."""
    p = request['profile']
    if not p or p['kind'] == 'kids':
        return jerr(400, 'adult profile only')
    data = await request.read()
    try:
        ws = export_weights(data)
    except Exception as e:
        return jerr(400, 'not a Bingers export: %s' % str(e)[:80])
    os.makedirs(os.path.dirname(export_path(p['id'])), exist_ok=True)
    with open(export_path(p['id']) + '.tmp', 'wb') as fh:
        fh.write(data)
    os.replace(export_path(p['id']) + '.tmp', export_path(p['id']))
    asyncio.ensure_future(job())
    return jok({'ok': True, 'titles': len(ws), 'liked': sum(1 for v in ws.values() if v[0] >= 2),
                'disliked': sum(1 for v in ws.values() if v[0] < 0), 'later': sum(1 for v in ws.values() if v[4] == 'later')})


def routes(app):
    app.router.add_get('/api/taste', get_taste)
    app.router.add_post('/api/taste/bingers', set_bingers)
    app.router.add_post('/api/taste/import', upload_export)
