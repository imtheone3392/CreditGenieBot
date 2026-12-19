"""Regression tests for the TMG Club feed, privacy and additive migrations.
Run: python -m unittest -v test_social_v2 (with requirements.txt installed).
No live Telegram calls are made.
"""
import base64
import hashlib
import hmac
import json
import os
import sqlite3
import tempfile
import time
import unittest
import uuid
from urllib.parse import urlencode
from fastapi.testclient import TestClient

os.environ.setdefault('BOT_TOKEN','123456:offline-test-token')
import app


def signed(user_id, name):
    payload={'auth_date':str(int(time.time())), 'user':json.dumps({'id':user_id,'first_name':name},separators=(',',':'))}
    secret=hmac.new(b'WebAppData',app.BOT_TOKEN.encode(),hashlib.sha256).digest()
    payload['hash']=hmac.new(secret,'\n'.join(f'{k}={payload[k]}' for k in sorted(payload)).encode(),hashlib.sha256).hexdigest()
    return {'X-Telegram-Init-Data':urlencode(payload)}


class SocialV2Test(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.old_path=app.DB_PATH
        app.DB_PATH=self.temp.name+'/test.sqlite'
        app.init_db()
        self.client=TestClient(app.api) # no lifespan, no bot polling
        self.headers={}
        self.ids={}
        for n,name in enumerate(('Alice','Bob','Casey'),101):
            h=self.headers[name]=signed(n,name)
            self.ids[name]=self.client.get('/api/me',headers=h).json()['member_id']
            self.assertEqual(self.client.put('/api/me/phone',headers=h,json={'phone':'+12025550123'}).status_code,200)
            self.profile(name,True)

    def tearDown(self):
        self.client.close()
        app.DB_PATH=self.old_path
        self.temp.cleanup()

    def profile(self,name,published):
        return self.client.put('/api/profiles/me',headers=self.headers[name],json={'display_name':name,'published':published})

    def call(self,method,path,name,**kwargs):
        return self.client.request(method,path,headers=self.headers[name],**kwargs)

    def post(self,name,body='Hello',image=''):
        r=self.call('POST','/api/profiles/me/posts',name,json={'body':body,'image':image})
        self.assertEqual(r.status_code,200,r.text)
        return r.json()['id']

    def feed(self,name,mode='community'):
        r=self.call('GET','/api/feed?mode='+mode,name)
        self.assertEqual(r.status_code,200,r.text)
        return r.json()['posts']

    def test_reactions_comments_saves_and_activity(self):
        pid=self.post('Alice')
        self.assertEqual(self.call('PUT',f'/api/notifications/preferences','Alice',json={'enabled':False}).status_code,200)
        for reaction in ('love','support','support'):
            r=self.call('PUT',f'/api/profile-posts/{pid}/reaction','Bob',json={'reaction':reaction})
            self.assertEqual(r.status_code,200,r.text)
            self.assertEqual(r.json()['likes'],1)
        self.assertEqual(r.json()['reactions'],{'support':1})
        self.assertEqual(self.call('PUT',f'/api/profile-posts/{pid}/save','Bob',json={'saved':True}).status_code,200)
        self.assertTrue(self.feed('Bob','saved')[0]['saved'])
        self.assertEqual(self.feed('Casey','saved'),[])
        self.assertEqual(self.call('POST',f'/api/posts/{pid}/comments','Bob',json={'body':'Hi','request_id':str(uuid.uuid4())}).status_code,200)
        self.assertEqual(self.feed('Bob')[0]['comment_count'],1)
        self.assertEqual(len(self.call('GET','/api/post-activity','Alice').json()['activity']),2)
        self.assertEqual(self.call('GET','/api/post-activity','Casey').json()['activity'],[])
        self.assertEqual(self.call('POST','/api/post-activity/read','Alice').status_code,200)
        self.assertTrue(all(a['read_at'] for a in self.call('GET','/api/post-activity','Alice').json()['activity']))
        self.assertEqual(self.call('PUT',f'/api/profile-posts/{pid}/reaction','Bob',json={'reaction':None}).json()['likes'],0)

    def test_private_profiles_friends_and_author_permissions(self):
        pid=self.post('Alice')
        self.assertFalse(any(p['id']==pid for p in self.feed('Bob','friends')))
        self.call('POST',f"/api/friends/{self.ids['Alice']}",'Bob')
        fid=self.call('GET','/api/friends','Alice').json()['friends'][0]['id']
        self.call('POST',f'/api/friend-requests/{fid}','Alice',json={'action':'accept'})
        self.assertTrue(any(p['id']==pid for p in self.feed('Bob','friends')))
        self.call('PUT',f'/api/profile-posts/{pid}/save','Bob',json={'saved':True})
        self.assertEqual(self.call('PATCH',f'/api/profile-posts/{pid}','Bob',json={'body':'not mine'}).status_code,404)
        self.assertEqual(self.call('PATCH',f'/api/profile-posts/{pid}','Alice',json={'body':'Edited'}).status_code,200)
        self.assertEqual(self.feed('Alice')[0]['body'],'Edited')
        self.profile('Alice',False)
        self.assertEqual(self.feed('Bob','saved'),[])
        self.assertFalse(any(p['id']==pid for p in self.feed('Bob','friends')))
        self.assertTrue(any(p['id']==pid for p in self.feed('Alice')))
        self.assertEqual(self.call('PUT',f'/api/profile-posts/{pid}/reaction','Bob',json={'reaction':'like'}).status_code,404)
        self.assertEqual(self.call('GET',f'/api/posts/{pid}/comments','Bob').status_code,404)
        self.assertEqual(self.call('DELETE',f'/api/profile-posts/{pid}','Bob').status_code,404)
        self.assertEqual(self.call('DELETE',f'/api/profile-posts/{pid}','Alice').status_code,200)
        with app.db() as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM saved_posts').fetchone()[0],0)

    def test_photo_only_post_and_story(self):
        image='data:image/jpeg;base64,/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAoHBwgHBgoICAgLCgoLDhgQDg0NDh0VFhEYIx8lJCIfIiEmKzcvJik0KSEiMEExNDk7Pj4+JS5ESUM8SDc9Pjv/2wBDAQoLCw4NDhwQEBw7KCIoOzs7Ozs7Ozs7Ozs7Ozs7Ozs7Ozs7Ozs7Ozs7Ozs7Ozs7Ozs7Ozs7Ozs7Ozs7Ozs7Ozv/wAARCAACAAIDASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwDnqKKKo+RP/9k='
        pid=self.post('Alice',body='',image=image)
        self.assertEqual(self.feed('Bob')[0]['image'],image)
        self.assertEqual(self.call('PATCH',f'/api/profile-posts/{pid}','Alice',json={'body':'Photo caption'}).status_code,200)
        r=self.call('POST','/api/stories','Alice',json={'image':image})
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(self.call('GET','/api/stories','Bob').json()['stories'][0]['image'],image)
        self.profile('Alice',False)
        self.assertEqual(self.feed('Bob'),[])
        self.assertEqual(self.call('GET','/api/stories','Bob').json()['stories'],[])

    def test_stories_expiry_owner_privacy_and_search(self):
        r=self.call('POST','/api/stories','Alice',json={'caption':'Today'})
        self.assertEqual(r.status_code,200,r.text)
        sid=r.json()['id']
        self.assertEqual(self.call('GET','/api/stories','Bob').json()['stories'][0]['id'],sid)
        self.assertEqual(self.call('DELETE',f'/api/stories/{sid}','Bob').status_code,404)
        self.profile('Alice',False)
        self.assertEqual(self.call('GET','/api/stories','Bob').json()['stories'],[])
        self.assertEqual(len(self.call('GET','/api/stories','Alice').json()['stories']),1)
        with app.db() as c:c.execute('UPDATE member_stories SET expires_at=?',(time.time()-1,))
        self.assertEqual(self.call('GET','/api/stories','Alice').json()['stories'],[])
        result=self.call('GET','/api/profiles?q=BO','Alice').json()['profiles']
        self.assertEqual([r['display_name'] for r in result],['Bob'])
        self.assertNotIn('phone',result[0])

    def test_validation_and_legacy_migration(self):
        self.assertEqual(self.call('POST','/api/profiles/me/posts','Alice',json={'body':'  '}).status_code,422)
        self.assertEqual(self.call('POST','/api/profiles/me/posts','Alice',json={'image':'data:text/html;base64,abc'}).status_code,422)
        self.assertEqual(self.call('POST','/api/stories','Alice',json={'caption':'','image':''}).status_code,422)
        # Recreate the old column layout and seed records, then run the real upgrade.
        with app.db() as c:
            c.execute('DROP TABLE profile_likes')
            c.execute('DROP TABLE profile_posts')
            c.execute('CREATE TABLE profile_posts(id INTEGER PRIMARY KEY,user_id INTEGER NOT NULL,body TEXT NOT NULL,created_at TEXT NOT NULL)')
            c.execute('CREATE TABLE profile_likes(post_id INTEGER NOT NULL,user_id INTEGER NOT NULL,PRIMARY KEY(post_id,user_id))')
            c.execute('INSERT INTO profile_posts VALUES(85,?,?,?)',(self.ids['Alice'],'Legacy post',app.now_iso()))
            c.execute('INSERT INTO profile_likes VALUES(85,?)',(self.ids['Bob'],))
        app.init_db()
        app.init_db()
        post=self.feed('Bob')[0]
        self.assertEqual((post['id'],post['body'],post['image'],post['reaction']),(85,'Legacy post','','like'))
        self.assertEqual(post['likes'],1)
        self.assertEqual(self.call('PUT','/api/profile-posts/85/like','Bob',json={'liked':False}).status_code,200)


if __name__=='__main__':
    unittest.main()
