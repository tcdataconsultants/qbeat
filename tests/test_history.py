import unittest
from unittest.mock import patch
from test_queue import m


class HistoryTests(unittest.TestCase):
    def setUp(self):
        with m.db() as c:
            for table in ('songs', 'library_videos', 'search_history', 'personal_plays', 'video_details', 'search_cache', 'skip_votes'):
                c.execute('DELETE FROM '+table)
            c.execute("UPDATE settings SET paused=0,accepting=1,autoplay=0,player='',heartbeat=0")
        m.hits.clear()
        m.cache.clear()
        self.guest=m.app.test_client()
        self.other=m.app.test_client()
        self.host=m.app.test_client()
        self.host.post('/api/login',json={'pin':'12345678'})

    def seed(self, vid='abcdefghijk', title='Artist - Song'):
        m.app.remember_videos([dict(video_id=vid,title=title,artist='Artist')])
        self.guest.get('/api/state')
        with self.guest.session_transaction() as sess:
            guest_id=sess['guest_id']
        with m.db() as c:
            c.execute('INSERT INTO search_history(guest_id,query,karaoke,cached,results,created) VALUES(?,?,?,?,?,?)', (guest_id,title,0,0,m.json.dumps([vid]),m.time.time()))

    def test_replay_uses_saved_id_without_remote_search_or_metadata(self):
        self.seed()
        with patch.object(m,'API_KEY',''),patch.object(m,'remote_json',side_effect=AssertionError('Unexpected YouTube request')):
            self.assertEqual(self.guest.post('/api/queue',json={'video_id':'abcdefghijk'}).status_code,201)
            song_id=self.guest.get('/api/state').json['queue'][0]['id']
            self.host.post('/api/host/player',json={'client':'tv'})
            self.host.post('/api/host/player',json={'client':'tv','ended':song_id})
            self.assertEqual(self.guest.get('/api/library?view=recent').json['results'][0]['completed'],1)
            self.assertEqual(self.guest.post('/api/queue',json={'video_id':'abcdefghijk'}).status_code,201)
        self.assertEqual(self.guest.get('/api/library?view=mine').json['results'][0]['chosen'],2)
        self.assertEqual(self.other.get('/api/library?view=mine').json['results'],[])
        row=self.host.get('/api/library?view=popular').json['results'][0]
        self.assertEqual((row['chosen'],row['completed']),(2,1))

    def test_search_results_and_events_survive_init_without_exposing_host_history(self):
        result=dict(video_id='abcdefghijk',title='Song',artist='Artist')
        with m.db() as c:
            c.execute('INSERT OR REPLACE INTO search_cache VALUES(?,?,?)',('saved',m.json.dumps([result]),m.time.time()+300))
        with patch.object(m,'API_KEY',''),patch.object(m,'metadata',return_value=result):
            self.assertEqual(self.guest.get('/api/search?q=https://youtu.be/abcdefghijk').status_code,200)
        m.init()
        self.assertEqual(self.guest.get('/api/library?view=found&q=Song').json['results'][0]['video_id'],'abcdefghijk')
        self.assertEqual(self.guest.get('/api/host/history').status_code,401)
        self.assertEqual(self.guest.get('/api/library?view=popular').status_code,401)
        data=self.host.get('/api/host/history').json
        self.assertEqual(data['totals']['searches'],1)
        self.assertEqual(data['searches'][0]['result_count'],1)

    def test_found_results_do_not_expose_another_browsers_private_catalog(self):
        self.seed()
        self.assertEqual(len(self.guest.get('/api/library?view=found').json['results']),1)
        self.assertEqual(self.other.get('/api/library?view=found').json['results'],[])
        self.assertEqual(self.other.get('/api/host/activity').status_code,401)

    def test_filter_pagination_and_expiry(self):
        for n in range(55):
            self.seed(f'{n:011d}',f'Song {n}')
        first=self.guest.get('/api/library?view=found').json
        self.assertTrue(first['more']);self.assertEqual(len(first['results']),50)
        self.assertEqual(len(self.guest.get('/api/library?view=found&offset=50').json['results']),5)
        self.assertEqual(len(self.guest.get('/api/library?view=found&q=Song%2054').json['results']),1)
        self.assertEqual(self.guest.get('/api/library?view=found&q=%25').json['results'],[])
        with m.db() as c:
            c.execute('UPDATE library_videos SET updated=?',(m.time.time()-31*86400,))
        self.assertEqual(self.guest.get('/api/library?view=found').json['results'],[])
        with m.db() as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM library_videos').fetchone()[0],0)

    def test_replay_obeys_restrictions_and_closed_requests(self):
        self.seed()
        with patch.object(m,'API_KEY',''):
            self.host.post('/api/host/control',json={'action':'requests','enabled':False})
            self.assertEqual(self.guest.post('/api/queue',json={'video_id':'abcdefghijk'}).status_code,403)
            self.host.post('/api/host/control',json={'action':'requests','enabled':True})
            with m.db() as c:
                c.execute('INSERT OR REPLACE INTO video_details VALUES(?,?,?,?,?,?)',('abcdefghijk',100,'1:40',0,m.time.time()+3600,'Embedding blocked'))
            self.assertEqual(self.guest.post('/api/queue',json={'video_id':'abcdefghijk'}).status_code,422)

    def test_stale_metadata_refreshes_when_adding(self):
        self.seed()
        with m.db() as c:
            c.execute('UPDATE library_videos SET updated=?',(m.time.time()-2*86400,))
        with patch.object(m,'API_KEY',''),patch.object(m,'remote_json',return_value={'title':'Updated','author_name':'New artist'}) as remote:
            self.assertEqual(self.guest.post('/api/queue',json={'video_id':'abcdefghijk'}).status_code,201)
            self.assertEqual(remote.call_count,1)
            self.assertIn('oembed',remote.call_args.args[0])
        self.assertEqual(self.guest.get('/api/library').json['results'][0]['title'],'Updated')
