'''Soundtrack local offline library (v3, 2026-12-08).

Matched tracks are persisted to SQLite, so a container restart or an
interrupted playlist match never loses them:
- matching checks the library first: a track already in it returns
  immediately, no re-search (re-import / reconnect after a drop is instant)
- playing a track also saves it (a searched track that actually plays counts
  as successfully resolved)
- a library track is played by minting a fresh token from its stored
  SongInfo; if the stored audio URL has expired, it is re-resolved once
  and the row is updated

Data lives in DATA_DIR (default /app/data, the ./data bind mount in
docker-compose.yml), so rebuilding the image or deleting the container
does not lose the library.
'''
import json
import os
import re
import sqlite3
import threading
import time

_LOCK = threading.Lock()
_DB = None
_DB_PATH = None


def _data_dir():
    d = os.environ.get('DATA_DIR') or '/app/data'
    try:
        os.makedirs(d, exist_ok=True)
        probe = os.path.join(d, '.write-test')
        with open(probe, 'w') as fh:
            fh.write('ok')
        os.remove(probe)
        return d
    except Exception:
        # Local dev: /app not writable, fall back to data/ next to this file
        d = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')
        os.makedirs(d, exist_ok=True)
        return d


def _norm(text):
    s = (text or '').lower()
    s = re.sub(r'[\(（\[【].*?[\)）\]】]', '', s)
    s = re.sub(r'[\s\-_·.,，。!！?？\'"“”‘’&+/、~]', '', s)
    return s


def init_db():
    global _DB, _DB_PATH
    with _LOCK:
        if _DB is not None:
            return _DB
        _DB_PATH = os.path.join(_data_dir(), 'library.db')
        _DB = sqlite3.connect(_DB_PATH, check_same_thread=False)
        _DB.execute('PRAGMA journal_mode=WAL')
        _DB.execute('PRAGMA synchronous=NORMAL')
        _DB.execute('''CREATE TABLE IF NOT EXISTS tracks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            artist TEXT NOT NULL,
            title_norm TEXT NOT NULL DEFAULT '',
            artist_norm TEXT NOT NULL DEFAULT '',
            album TEXT DEFAULT '',
            duration TEXT DEFAULT '',
            duration_ms INTEGER DEFAULT 0,
            source TEXT DEFAULT '',
            source_label TEXT DEFAULT '',
            ext TEXT DEFAULT '',
            file_size TEXT DEFAULT '',
            cover_url TEXT DEFAULT '',
            has_lyric INTEGER DEFAULT 0,
            lossless INTEGER DEFAULT 0,
            identifier TEXT DEFAULT '',
            song_json TEXT NOT NULL,
            playlist TEXT DEFAULT '',
            matched_at REAL NOT NULL,
            last_played_at REAL,
            play_count INTEGER DEFAULT 0,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )''')
        _DB.execute('CREATE INDEX IF NOT EXISTS idx_tracks_key '
                    'ON tracks(title_norm, artist_norm, duration_ms)')
        _DB.execute('CREATE INDEX IF NOT EXISTS idx_tracks_updated '
                    'ON tracks(updated_at DESC)')
        # imported playlists, one row per import, owned by an account
        _DB.execute('''CREATE TABLE IF NOT EXISTS playlists (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user TEXT NOT NULL DEFAULT '',
            name TEXT NOT NULL,
            kind TEXT DEFAULT '',
            total INTEGER DEFAULT 0,
            matched INTEGER DEFAULT 0,
            sources TEXT DEFAULT '[]',
            entries TEXT NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )''')
        _DB.execute('CREATE INDEX IF NOT EXISTS idx_playlists_user '
                    'ON playlists(user, updated_at DESC)')
        # play cache (v3.8): one audio file per played track, keyed by the
        # library track id. cached_at drives the 24h TTL; last_used drives
        # LRU eviction when the cache grows past the 5 GiB cap.
        _DB.execute('''CREATE TABLE IF NOT EXISTS cache (
            track_id INTEGER PRIMARY KEY,
            filename TEXT NOT NULL,
            bytes INTEGER NOT NULL DEFAULT 0,
            ext TEXT NOT NULL DEFAULT 'mp3',
            cached_at REAL NOT NULL,
            last_used REAL NOT NULL
        )''')
        _DB.execute('CREATE INDEX IF NOT EXISTS idx_cache_used '
                    'ON cache(last_used ASC)')
        _DB.commit()
        return _DB


def _db():
    if _DB is None:
        init_db()
    return _DB


def _clean_song_dict(d):
    '''Drop non-JSON-safe / bulky fields before storing a SongInfo dict.'''
    if not isinstance(d, dict):
        return {}
    out = {}
    for k, v in d.items():
        if k in ('downloaded_contents', 'work_dir', '_save_path'):
            continue
        try:
            json.dumps(v)
            out[k] = v
        except (TypeError, ValueError):
            try:
                out[k] = str(v)
            except Exception:
                continue
    return out


def is_preview_song_dict(d):
    '''True when the audio behind this SongInfo dict is only a short preview
    clip (e.g. Bodian ~29s/60s audition, JBSou ~30s/45s clip) rather than the
    full recording. Three independent signals, most reliable first:
    1. Bodian's official checkRight API says so: raw download data.status
       == 3 ("restricted to preview playback only") — the API itself flags it.
    2. Kuwo audition URL: resource/pay3_v2/<rid>_<clip_seconds>_… — the clip
       length is in the filename; a clip far shorter than the song is a preview.
    3. Size-vs-duration sanity (mp3, any source): full mp3s in this library
       measure >= 1.1x the bytes of a 128k file of the same duration, while
       preview clips measure 0.09–0.27x; 0.5x sits in the empty gap between
       them. Genuine short songs are safe: their own duration_s is short,
       so the ratio stays ~1.
    Duration metadata alone is NOT a signal: Bodian reports the full song
    duration (223s) for a 29s clip, and audition.duration is the full length
    too. File size alone is NOT a signal either: 0.44MB is a full 29s song.
    app.py's _is_preview() is the SongInfo adapter for this same rule.'''
    try:
        raw = d.get('raw_data') or {}
        dl = (raw.get('download') or {}) if isinstance(raw, dict) else {}
        data = (dl.get('data') or {}) if isinstance(dl, dict) else {}
        if str(data.get('status')) == '3':
            return True
    except Exception:
        pass
    try:
        url = str(d.get('download_url') or '')
        m = re.search(r'pay3_v2/\d+_(\d+)_', url)
        dur = int(float(d.get('duration_s') or 0))
        if m and dur and int(m.group(1)) * 2 < dur:
            return True
    except Exception:
        pass
    try:
        dur = int(float(d.get('duration_s') or 0))
        size = int(d.get('file_size_bytes') or 0)
        ext = str(d.get('ext') or '').lower().lstrip('.')
        if dur >= 60 and size > 0 and ext == 'mp3' and size < 0.5 * dur * 16000:
            return True
    except Exception:
        pass
    return False


def song_to_record(song_info, source, playlist=None):
    '''Serialize a SongInfo into a library row dict (without id/timestamps).'''
    if isinstance(song_info, dict):
        d = dict(song_info)
    else:
        try:
            from musicdl.modules.utils.data import SongInfo
            d = song_info.todict() if isinstance(song_info, SongInfo) else {}
        except Exception:
            d = {}
    d = _clean_song_dict(d)
    dur_ms = 0
    try:
        dur_ms = int(d.get('duration_s') or 0) * 1000
    except Exception:
        pass
    return {
        'title': str(d.get('song_name') or ''),
        'artist': str(d.get('singers') or ''),
        'title_norm': _norm(d.get('song_name')),
        'artist_norm': _norm(d.get('singers')),
        'album': str(d.get('album') or ''),
        'duration': str(d.get('duration') or ''),
        'duration_ms': dur_ms,
        'source': str(d.get('source') or source or ''),
        'source_label': '',
        'ext': str(d.get('ext') or '').lower().lstrip('.'),
        'file_size': str(d.get('file_size') or ''),
        'cover_url': str(d.get('cover_url') or ''),
        'has_lyric': 1 if d.get('lyric') else 0,
        'lossless': 1 if str(d.get('ext') or '').lower().lstrip('.') in
                    {'flac', 'wav', 'ape', 'alac'} else 0,
        'identifier': str(d.get('identifier') or ''),
        'song_json': json.dumps(d, ensure_ascii=False),
        'playlist': playlist or '',
    }


def save_track(song_info, source, playlist=None):
    '''Upsert by (normalized title, artist, duration): returns row id.'''
    rec = song_to_record(song_info, source, playlist)
    if not rec['title']:
        return None
    now = time.time()
    with _LOCK:
        db = _db()
        row = _find_locked(db, rec['title'], rec['artist'], rec['duration_ms'])
        if row:
            db.execute('''UPDATE tracks SET album=?, duration=?, duration_ms=?,
                source=?, ext=?, file_size=?, cover_url=?, has_lyric=?, lossless=?,
                identifier=?, song_json=?, playlist=?,
                matched_at=?, updated_at=? WHERE id=?''',
                (rec['album'], rec['duration'], rec['duration_ms'], rec['source'],
                 rec['ext'], rec['file_size'], rec['cover_url'], rec['has_lyric'],
                 rec['lossless'], rec['identifier'], rec['song_json'],
                 playlist or row['playlist'], now, now, row['id']))
            db.commit()
            return row['id']
        cur = db.execute('''INSERT INTO tracks
            (title, artist, title_norm, artist_norm, album, duration, duration_ms,
             source, source_label, ext, file_size, cover_url, has_lyric, lossless,
             identifier, song_json, playlist, matched_at, created_at, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (rec['title'], rec['artist'], rec['title_norm'], rec['artist_norm'],
             rec['album'], rec['duration'],
             rec['duration_ms'], rec['source'], rec['source_label'], rec['ext'],
             rec['file_size'], rec['cover_url'], rec['has_lyric'], rec['lossless'],
             rec['identifier'], rec['song_json'], rec['playlist'], now, now, now))
        db.commit()
        return cur.lastrowid


def _find_locked(db, title, artist, duration_ms):
    '''Lookup by normalized title+artist, duration within 8s
    (or either side unknown). Returns a row dict or None.'''
    nt, na = _norm(title), _norm(artist)
    if not nt:
        return None
    cur = db.execute('SELECT * FROM tracks WHERE title_norm=? AND artist_norm=?',
                     (nt, na))
    cols = [c[0] for c in cur.description]
    for r in cur.fetchall():
        row = dict(zip(cols, r))
        d = abs(int(row['duration_ms'] or 0) - int(duration_ms or 0))
        if d <= 8000 or not row['duration_ms'] or not duration_ms:
            return row
    return None


def search_tracks(keyword_norm, limit=20):
    '''Local-first search (v4.8): rows whose normalized title or artist
    contains the normalized keyword, most-played first. Returns row dicts.'''
    q = (keyword_norm or '').strip()
    q = q.replace('\\', '').replace('%', '').replace('_', '')
    if not q:
        return []
    with _LOCK:
        db = _db()
        like = '%' + q + '%'
        cur = db.execute('''SELECT * FROM tracks
            WHERE title_norm LIKE ? OR artist_norm LIKE ?
            ORDER BY play_count DESC, matched_at DESC LIMIT ?''',
            (like, like, int(limit)))
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def find_track(title, artist, duration_ms=0):
    with _LOCK:
        return _find_locked(_db(), title, artist, duration_ms)


def get_track(track_id):
    with _LOCK:
        db = _db()
        cur = db.execute('SELECT * FROM tracks WHERE id=?', (int(track_id),))
        row = cur.fetchone()
        if not row:
            return None
        return dict(zip([c[0] for c in cur.description], row))


def list_tracks(query=None, limit=200, offset=0):
    with _LOCK:
        db = _db()
        if query:
            q = '%{}%'.format(query)
            cur = db.execute('''SELECT * FROM tracks
                WHERE title LIKE ? OR artist LIKE ? OR album LIKE ?
                ORDER BY updated_at DESC LIMIT ? OFFSET ?''',
                (q, q, q, int(limit), int(offset)))
        else:
            cur = db.execute('''SELECT * FROM tracks ORDER BY updated_at DESC
                LIMIT ? OFFSET ?''', (int(limit), int(offset)))
        cols = [c[0] for c in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        total = db.execute('SELECT COUNT(*) FROM tracks').fetchone()[0]
        for r in rows:
            try:
                r['preview_only'] = 1 if is_preview_song_dict(
                    json.loads(r.get('song_json') or '{}')) else 0
            except Exception:
                r['preview_only'] = 0
            r.pop('song_json', None)
        return {'total': total, 'tracks': rows}


def delete_track(track_id):
    with _LOCK:
        db = _db()
        cur = db.execute('DELETE FROM tracks WHERE id=?', (int(track_id),))
        db.commit()
        return cur.rowcount > 0


def touch_played(track_id):
    with _LOCK:
        db = _db()
        db.execute('''UPDATE tracks SET last_played_at=?, play_count=play_count+1,
            updated_at=? WHERE id=?''', (time.time(), time.time(), int(track_id)))
        db.commit()


def count_tracks():
    with _LOCK:
        return _db().execute('SELECT COUNT(*) FROM tracks').fetchone()[0]


# ---------------------------------------------------------------------------
# imported playlists (history, per account)
# ---------------------------------------------------------------------------
def _entries_sig(entries):
    return [(str(e.get('title', '')), str(e.get('artist', '')))
            for e in (entries or [])]


def find_playlist(user, name, entries):
    '''The stored history row for this user whose name and title/artist
    sequence match the given entries, or None.'''
    sig = _entries_sig(entries)
    with _LOCK:
        db = _db()
        cur = db.execute('''SELECT id, user, name, kind, total, matched,
            sources, entries, created_at, updated_at FROM playlists
            WHERE user=? AND name=? ORDER BY updated_at DESC''',
            (user or '', name or '导入的歌单'))
        cols = [c[0] for c in cur.description]
        for r in cur.fetchall():
            row = dict(zip(cols, r))
            try:
                old = json.loads(row['entries'] or '[]')
            except Exception:
                old = []
            if _entries_sig(old) != sig:
                continue
            try:
                row['sources'] = json.loads(row['sources'] or '[]')
            except Exception:
                row['sources'] = []
            try:
                row['entries'] = json.loads(row['entries'] or '[]')
            except Exception:
                row['entries'] = []
            return row
    return None


def save_playlist(user, name, kind, total, sources, entries):
    '''One row per playlist; returns the playlist id.

    Re-importing the same playlist (same user, same name, same
    title/artist sequence) updates the existing row in place instead of
    inserting a duplicate, and keeps its saved matched count — so the
    history shows one row per playlist with the latest progress.'''
    now = time.time()
    entries = list(entries or [])
    existing = find_playlist(user, name, entries)
    with _LOCK:
        db = _db()
        if existing:
            db.execute('''UPDATE playlists SET kind=?, total=?, sources=?,
                entries=?, updated_at=? WHERE id=?''',
                (kind or '', int(total or 0),
                 json.dumps(list(sources or []), ensure_ascii=False),
                 json.dumps(entries, ensure_ascii=False), now, existing['id']))
            db.commit()
            return existing['id']
        cur = db.execute('''INSERT INTO playlists
            (user, name, kind, total, matched, sources, entries,
             created_at, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?)''',
            (user or '', name or '导入的歌单', kind or '', int(total or 0), 0,
             json.dumps(list(sources or []), ensure_ascii=False),
             json.dumps(list(entries or []), ensure_ascii=False), now, now))
        db.commit()
        return cur.lastrowid


def list_playlists(user, limit=50):
    '''History rows for one account, newest first (entries omitted).'''
    with _LOCK:
        db = _db()
        cur = db.execute('''SELECT id, user, name, kind, total, matched,
            sources, created_at, updated_at FROM playlists
            WHERE user=? ORDER BY updated_at DESC LIMIT ?''',
            (user or '', int(limit)))
        cols = [c[0] for c in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        for r in rows:
            try:
                r['sources'] = json.loads(r['sources'] or '[]')
            except Exception:
                r['sources'] = []
        return rows


def get_playlist(user, playlist_id):
    with _LOCK:
        db = _db()
        cur = db.execute('SELECT * FROM playlists WHERE id=? AND user=?',
                         (int(playlist_id), user or ''))
        row = cur.fetchone()
        if not row:
            return None
        out = dict(zip([c[0] for c in cur.description], row))
        try:
            out['sources'] = json.loads(out['sources'] or '[]')
        except Exception:
            out['sources'] = []
        try:
            out['entries'] = json.loads(out['entries'] or '[]')
        except Exception:
            out['entries'] = []
        return out


def update_playlist_matched(playlist_id, matched):
    with _LOCK:
        db = _db()
        db.execute('''UPDATE playlists SET matched=?, updated_at=?
            WHERE id=?''', (int(matched or 0), time.time(), int(playlist_id)))
        db.commit()


def delete_playlist(user, playlist_id):
    with _LOCK:
        db = _db()
        cur = db.execute('DELETE FROM playlists WHERE id=? AND user=?',
                         (int(playlist_id), user or ''))
        db.commit()
        return cur.rowcount > 0


# ---------------------------------------------------------------------------
# play cache (v3.8): played audio kept on disk, 24h TTL, 5 GiB cap
# ---------------------------------------------------------------------------
def cache_get(track_id):
    with _LOCK:
        db = _db()
        cur = db.execute('SELECT * FROM cache WHERE track_id=?',
                         (int(track_id),))
        row = cur.fetchone()
        return dict(zip([c[0] for c in cur.description], row)) if row else None


def cache_put(track_id, filename, size, ext):
    now = time.time()
    with _LOCK:
        db = _db()
        db.execute('''INSERT INTO cache
            (track_id, filename, bytes, ext, cached_at, last_used)
            VALUES (?,?,?,?,?,?)
            ON CONFLICT(track_id) DO UPDATE SET
            filename=excluded.filename, bytes=excluded.bytes,
            ext=excluded.ext, cached_at=excluded.cached_at,
            last_used=excluded.last_used''',
            (int(track_id), filename, int(size or 0),
             (ext or 'mp3').lstrip('.').lower(), now, now))
        db.commit()


def cache_touch(track_id):
    with _LOCK:
        db = _db()
        db.execute('UPDATE cache SET last_used=? WHERE track_id=?',
                   (time.time(), int(track_id)))
        db.commit()


def cache_delete(track_id):
    with _LOCK:
        db = _db()
        db.execute('DELETE FROM cache WHERE track_id=?', (int(track_id),))
        db.commit()


def cache_total_bytes():
    with _LOCK:
        db = _db()
        row = db.execute('SELECT COALESCE(SUM(bytes), 0) FROM cache').fetchone()
        return int(row[0] or 0)


def cache_oldest(limit=1):
    with _LOCK:
        db = _db()
        cur = db.execute('SELECT * FROM cache ORDER BY last_used ASC LIMIT ?',
                         (int(limit),))
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def cache_expired(cutoff):
    with _LOCK:
        db = _db()
        cur = db.execute('SELECT * FROM cache WHERE cached_at < ?',
                         (float(cutoff),))
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def cache_list():
    with _LOCK:
        db = _db()
        cur = db.execute('''SELECT c.track_id, c.filename, c.bytes, c.ext,
            c.cached_at, c.last_used, t.title, t.artist
            FROM cache c LEFT JOIN tracks t ON t.id = c.track_id
            ORDER BY c.last_used DESC''')
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def rebuild_song(row):
    '''Rebuild a SongInfo from a stored library row.'''
    try:
        from musicdl.modules.utils.data import SongInfo
        return SongInfo.fromdict(json.loads(row['song_json']))
    except Exception:
        return None
