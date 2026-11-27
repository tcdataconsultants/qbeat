"""Local discovery history and Qbeat activity, independent of YouTube view counts."""
import json
import time
from flask import request, session, jsonify


def register_history(app, db, error, format_track):
    with db() as c:
        c.executescript('''
        CREATE TABLE IF NOT EXISTS library_videos (
          video_id TEXT PRIMARY KEY, title TEXT NOT NULL, artist TEXT NOT NULL, updated REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS search_history (
          id INTEGER PRIMARY KEY, guest_id TEXT NOT NULL, query TEXT NOT NULL,
          karaoke INTEGER NOT NULL, cached INTEGER NOT NULL, results TEXT NOT NULL, created REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS search_history_guest ON search_history(guest_id,id);
        CREATE TABLE IF NOT EXISTS personal_plays (
          token TEXT PRIMARY KEY, account_id INTEGER NOT NULL, video_id TEXT NOT NULL, created REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS personal_plays_account ON personal_plays(account_id,created);
        ''')
        columns = {r['name'] for r in c.execute('PRAGMA table_info(songs)')}
        if 'played_at' not in columns:
            c.execute('ALTER TABLE songs ADD COLUMN played_at REAL')
        # Existing records retain their original request dates; do not invent play times.
        c.execute('''INSERT OR IGNORE INTO library_videos
            SELECT video_id,title,artist,MAX(created) FROM songs GROUP BY video_id''')
        for row in c.execute('SELECT results,expires FROM search_cache WHERE expires>?', (time.time(),)).fetchall():
            for item in json.loads(row['results']):
                c.execute('INSERT OR IGNORE INTO library_videos VALUES(?,?,?,?)',
                          (item['video_id'], item['title'], item['artist'], row['expires']-86400))

    def remember_videos(items):
        with db() as c:
            for item in items:
                c.execute('''INSERT INTO library_videos VALUES(?,?,?,?) ON CONFLICT(video_id)
                    DO UPDATE SET title=excluded.title,artist=excluded.artist,updated=excluded.updated''',
                          (item['video_id'], item['title'], item['artist'], time.time()))
    app.remember_videos = remember_videos

    @app.before_request
    def expire_library_metadata():
        # Drop stale YouTube labels while retaining first-party activity and video IDs.
        with db() as c:
            c.execute('DELETE FROM library_videos WHERE updated<?', (time.time()-30*86400,))

    @app.after_request
    def record_search(response):
        if request.endpoint == 'search' and response.status_code == 200:
            data = response.get_json()
            items = data.get('results', [])
            # A cache hit must not reset the age of the underlying YouTube data.
            with db() as c:
                for item in items:
                    c.execute('INSERT OR IGNORE INTO library_videos VALUES(?,?,?,?)',
                              (item['video_id'], item['title'], item['artist'], time.time()))
                if not data.get('cached') and not request.args.get('q','').startswith(('http', 'www.', 'youtu')):
                    for item in items:
                        c.execute('UPDATE library_videos SET title=?,artist=?,updated=? WHERE video_id=?',
                                  (item['title'], item['artist'], time.time(), item['video_id']))
                c.execute('INSERT INTO search_history(guest_id,query,karaoke,cached,results,created) VALUES(?,?,?,?,?,?)',
                          (session['guest_id'], ' '.join(request.args.get('q','').split())[:160],
                           int(request.args.get('karaoke') == '1'), int(bool(data.get('cached'))),
                           json.dumps([i['video_id'] for i in items]), time.time()))
        return response

    @app.get('/api/library')
    def library():
        view = request.args.get('view', 'mine')
        query = request.args.get('q', '').strip()[:160]
        try:
            offset = max(0, min(1000000, int(request.args.get('offset', 0))))
        except ValueError:
            return error('Invalid page.')
        conditions = ['v.updated>?', "(v.title LIKE ? ESCAPE '\\' OR v.artist LIKE ? ESCAPE '\\')"]
        term = '%' + query.replace('\\','\\\\').replace('%','\\%').replace('_','\\_') + '%'
        args = [time.time()-30*86400, term, term]
        joins = ''
        fields = 'v.*'
        if view == 'popular' and not session.get('host'):
            return error('Host sign-in required.', 401)
        if view in ('mine', 'recent', 'popular'):
            where = ''
            if view == 'mine':
                where = 'WHERE guest_id=?'
                args.insert(0, session['guest_id'])
            joins = ''' JOIN (SELECT video_id,COUNT(*) AS chosen,
                SUM(status='played') AS completed,MAX(created) AS last_chosen,
                MAX(CASE WHEN status='played' THEN COALESCE(played_at,created) END) AS last_played
                FROM songs ''' + where + ''' GROUP BY video_id) s ON s.video_id=v.video_id'''
            fields += ',s.chosen,s.completed,s.last_chosen,s.last_played'
            if view == 'recent':
                conditions.append('s.completed>0')
            order = 's.chosen DESC,s.last_chosen DESC' if view == 'popular' else 's.last_played DESC' if view == 'recent' else 's.last_chosen DESC'
        elif view == 'found':
            conditions.append('''(EXISTS (SELECT 1 FROM songs shared WHERE shared.video_id=v.video_id)
                OR EXISTS (SELECT 1 FROM search_history h, json_each(h.results) r
                    WHERE h.guest_id=? AND r.value=v.video_id))''')
            args.append(session['guest_id'])
            order = 'v.updated DESC'
        else:
            return error('Choose a valid library view.')
        with db() as c:
            rows = c.execute('SELECT '+fields+' FROM library_videos v'+joins+' WHERE '+' AND '.join(conditions)+' ORDER BY '+order+',v.video_id LIMIT 51 OFFSET ?', (*args, offset)).fetchall()
        return jsonify(results=[format_track(dict(r)) for r in rows[:50]], more=len(rows)>50)

    @app.get('/api/host/activity')
    def host_activity():
        try:
            offset = max(0, min(1000000, int(request.args.get('offset', 0))))
        except ValueError:
            return error('Invalid page.')
        with db() as c:
            rows = c.execute("""SELECT * FROM (
                SELECT s.video_id,COALESCE(v.title,s.video_id) AS title,
                    COALESCE(v.artist,'') AS artist,s.status,s.created AS requested,
                    s.played_at AS completed,'Shared room' AS source
                FROM songs s LEFT JOIN library_videos v ON v.video_id=s.video_id
                UNION ALL SELECT p.video_id,COALESCE(v.title,p.video_id),COALESCE(v.artist,''),
                    'played',p.created,p.created,'Personal playlist'
                FROM personal_plays p LEFT JOIN library_videos v ON v.video_id=p.video_id
                ) ORDER BY requested DESC,video_id LIMIT 51 OFFSET ?""", (offset,)).fetchall()
        return jsonify(results=[dict(r) for r in rows[:50]], more=len(rows)>50)

    @app.get('/api/host/history')
    def host_history():
        try:
            offset = max(0, min(1000000, int(request.args.get('offset', 0))))
        except ValueError:
            return error('Invalid page.')
        with db() as c:
            searches = [dict(r) for r in c.execute('SELECT query,karaoke,cached,created,results FROM search_history ORDER BY id DESC LIMIT 51 OFFSET ?', (offset,))]
            for row in searches:
                row['result_count'] = len(json.loads(row.pop('results')))
            totals = dict(c.execute("SELECT COUNT(*) AS chosen,SUM(status='played') AS completed,SUM(status='skipped') AS skipped FROM songs").fetchone())
            totals['searches'] = c.execute('SELECT COUNT(*) FROM search_history').fetchone()[0]
            totals['cached_searches'] = c.execute('SELECT COUNT(*) FROM search_history WHERE cached=1').fetchone()[0]
            totals['personal_completed'] = c.execute('SELECT COUNT(*) FROM personal_plays').fetchone()[0]
        return jsonify(searches=searches[:50], more=len(searches)>50, totals=totals)
