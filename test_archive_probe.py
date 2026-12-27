import json
import tempfile
import unittest
from pathlib import Path
from urllib.error import HTTPError

import archive_probe as ap
from store import Lab


class ArchiveProbeTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.lab=Lab(Path(tmp.name)/'db')

    def add(self,game,teams,start=ap.START):
        with self.lab.db() as db:
            db.execute("INSERT INTO signals(game,sid,start,teams,score,state,result) VALUES(?,1,?,?,?,'open',NULL)",
                       (str(game),start,json.dumps(teams,ensure_ascii=False),'1:3'))

    def archive(self,idx=0):
        id,teams,_=ap.EXAMPLES[idx]
        return dict(id=id,sportId=1,opp1=teams[0],opp2=teams[1],
                    dateStart=ap.START,score='1:3 (0:1,1:2)' if idx==0 else '1:1 (1:1,0:0)')

    def test_exact_ids_both_endpoints_no_db_write(self):
        for id,teams,_ in ap.EXAMPLES:
            self.add(id,teams)
        with self.lab.db() as db:
            before=list(db.iterdump())
        requests=[]
        def fetch(url):
            requests.append(url)
            return {'items':[self.archive(0)]} if len(requests)==1 else {'champs':[{'games':[self.archive(1)]}]}
        result=ap.run(self.lab,fetch)
        self.assertEqual(result['verified'],2)
        self.assertEqual(len(requests),2)
        self.assertEqual(requests,[x[2] for x in ap.EXAMPLES])
        with self.lab.db() as db:
            self.assertEqual(before,list(db.iterdump()))

    def test_different_id_does_not_verify(self):
        id,teams,_=ap.EXAMPLES[0]
        self.add(id+100,teams)
        result=ap.run(self.lab,lambda url:{'items':[self.archive()]})
        self.assertEqual(result['cases'][0]['id_check'],'mismatch')
        self.assertFalse(result['cases'][0]['verified'])

    def test_same_id_wrong_teams_or_start(self):
        id,teams,_=ap.EXAMPLES[0]
        self.add(id,('Other','Team'))
        self.add(id+1,teams,ap.START-3600)
        self.assertEqual(ap.local_fixtures(self.lab,id,teams)['id_check'],'not_found')
        self.assertEqual(ap.archive_fixture([dict(self.archive(),dateStart=ap.START+1)],id,teams)['archive_status'],'identity_conflict')

    def test_ambiguity_and_conflicting_archive(self):
        id,teams,_=ap.EXAMPLES[0]
        self.add(id,teams)
        self.add(id+1,teams)
        self.assertEqual(ap.local_fixtures(self.lab,id,teams)['id_check'],'ambiguous')
        self.assertEqual(ap.archive_fixture([self.archive(),dict(self.archive(),score='0:0')],id,teams)['archive_status'],'ambiguous_score')

    def test_403_stops_no_retry_and_no_secret(self):
        calls=[]
        def deny(url):
            calls.append(url)
            raise HTTPError(url,403,'private response body',None,None)
        result=ap.run(self.lab,deny)
        self.assertEqual(len(calls),1)
        self.assertEqual(result['cases'][0]['error'],'HTTP 403')
        self.assertEqual(result['cases'][1]['archive_status'],'skipped_after_error')
        self.assertNotIn('private response body',json.dumps(result))
        self.assertEqual(result['verified'],0)

    def test_archive_not_found(self):
        id,teams,_=ap.EXAMPLES[0]
        self.assertEqual(ap.archive_fixture({'items':[]},id,teams)['archive_status'],'not_found')
