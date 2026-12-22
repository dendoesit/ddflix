"""Deleting downloads: "remove from the list" also removes the files. They go to a hidden folder on the same share (a rename, so
it is instant) and are really deleted KEEP days later. On a Synology the folder sits inside '#recycle': anything deleted
elsewhere on the share only lands in that recycle bin and frees no space, a delete inside the bin is final."""
import asyncio
import logging
import os
import re
import shutil
import time

from . import config, db, library, lite

log = logging.getLogger('trash')
KEEP = 7 * 86400
ENTRY_RE = re.compile(r'^(\d{10})-')


def root():
    b = os.path.join(config.MEDIA_DIR, '#recycle')
    return os.path.join(b, '.ddflix') if os.path.isdir(b) else os.path.join(config.MEDIA_DIR, '.ddflix-trash')


def _inside(p):
    base = os.path.normpath(config.MEDIA_DIR)
    return os.path.normpath(p).startswith(base + os.sep)


def collect(save, names, h=''):
    """The torrent's files that exist on disk (finished or partial '.!qB') plus the subtitles that belong to its videos.
    Anything else in the same folder is left alone."""
    out = []
    for n in names:
        p = os.path.normpath(os.path.join(save, n))
        if not _inside(p):
            continue
        out += [x for x in (p, p + '.!qB') if os.path.isfile(x)]
        if p.lower().endswith(library.VIDEO_EXT):
            d, stem = os.path.dirname(p), os.path.splitext(os.path.basename(p))[0]
            try:
                sib = os.listdir(d)
            except OSError:
                sib = []
            out += [os.path.join(d, s) for s in sib if s.startswith(stem + '.') and s.lower().endswith(library.SUB_EXT)]
    parts = os.path.join(save, '.%s.parts' % h)
    if h and _inside(parts) and os.path.isfile(parts):
        out.append(parts)
    return list(dict.fromkeys(out))


def move(files, name):
    """-> (moved, bytes, failed). Keeps the paths relative to the media folder, so a delete can be undone by moving back."""
    dest = os.path.join(root(), '%d-%s' % (time.time(), re.sub(r'[^\w.\- ]+', '_', name or 'x')[:80]))
    moved, size, failed, dirs = 0, 0, [], set()
    for p in files:
        to = os.path.join(dest, os.path.relpath(p, config.MEDIA_DIR))
        for i in range(8):
            try:
                n = os.path.getsize(p)
                os.makedirs(os.path.dirname(to), exist_ok=True)
                os.rename(p, to)
                moved, size = moved + 1, size + n
                dirs.add(os.path.dirname(p))
                break
            except OSError as e:   # qBittorrent may hold the file open for a moment after the torrent is removed
                if i == 7:
                    log.warning('trash %s: %s', os.path.basename(p), e)
                    failed.append(p)
                else:
                    time.sleep(1)
    keep = {os.path.normpath(x) for x in (config.MEDIA_DIR, config.QBT_SAVE_PATH, config.QBT_SAVE_PATH + '/seriale', config.QBT_SAVE_PATH + '/filme')}
    for d in sorted(dirs, key=len, reverse=True):
        while _inside(d) and os.path.normpath(d) not in keep:
            try:
                os.rmdir(d)   # only when empty
            except OSError:
                break
            d = os.path.dirname(d)
    return moved, size, failed


def rows_of(files):
    """Library rows of these files (a partial 'x.mkv.!qB' is the row 'x.mkv')."""
    ps = {p[:-4] if p.endswith('.!qB') else p for p in files}
    return [r for r in db.q('SELECT id, path, imdb, season, episode FROM media_file WHERE missing=0') if os.path.normpath(r['path']) in ps]


async def discard(files, rows, name, imdb=None):
    extra = [p for p in (lite.path_of(r['id']) for r in rows) if os.path.isfile(p)]
    moved, size, failed = await asyncio.get_event_loop().run_in_executor(None, move, files + extra, name)
    bad = {p[:-4] if p.endswith('.!qB') else p for p in failed}
    for r in rows:
        if os.path.normpath(r['path']) not in bad:
            db.x('UPDATE media_file SET missing=1, live=NULL WHERE id=?', (r['id'],))
            db.x('DELETE FROM lite WHERE media_id=?', (r['id'],))
    # a followed season must not fetch again by itself what was deleted by hand (a manual download still works)
    for p in files:
        p = p[:-4] if p.endswith('.!qB') else p
        m = library.SE_RE.search('.' + os.path.basename(p)) if p.lower().endswith(library.VIDEO_EXT) else None
        if m and imdb:
            db.x('INSERT OR REPLACE INTO deleted(imdb, season, episode, at) VALUES(?,?,?,?)', (imdb, int(m.group(1)), int(m.group(2)), db.now()))
    log.info('deleted %s: %d files, %.1f GB%s', name, moved, size / 1e9, ', %d failed' % len(failed) if failed else '')
    return moved, size, failed


def deleted_eps(imdb, season):
    return {r['episode'] for r in db.q('SELECT episode FROM deleted WHERE imdb=? AND season=?', (imdb, season))}


def _purge():
    try:
        names = os.listdir(root())
    except OSError:
        return
    for n in names:
        m = ENTRY_RE.match(n)
        if m and time.time() - int(m.group(1)) > KEEP:
            p = os.path.join(root(), n)
            shutil.rmtree(p, ignore_errors=True)
            log.info('emptied %s%s', n, ' (incomplete)' if os.path.exists(p) else '')


async def job():
    from . import play
    if not play.busy():
        await asyncio.get_event_loop().run_in_executor(None, _purge)
