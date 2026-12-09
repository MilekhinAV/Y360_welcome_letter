"""Multi-organization and recovery scenarios with generated, non-real accounts."""
from collections import Counter
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from tools.load_test import exercise, synthetic_config, SyntheticDirectory
from welcome.config import timestamp
from welcome.runner import execute_run, make_plan, configure_state
from welcome.state import State


class ScaleTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.cfg=synthetic_config(self.root,5,max_run=10000,batch=73)
        self.addCleanup(patch.stopall)
        patch('welcome.runner.utcnow',return_value=timestamp('2026-01-03T00:00:00Z')).start()
        patch('socket.socket',side_effect=AssertionError('Network forbidden')).start()

    def initialize(self):
        State.initialize(self.cfg.state,self.cfg.orgs,self.cfg.since)

    def records(self):
        store=State(self.cfg.state,readonly=True)
        try: return store.records()
        finally: store.close()

    def test_ten_thousand_users_across_twenty_orgs(self):
        report=exercise(orgs=20,users=500,max_run=2345)
        self.assertEqual(report['users'],10000)
        self.assertEqual(report['duplicates'],0)
        self.assertEqual(report['missing'],0)
        self.assertEqual(report['runs_including_repeat'],6)

    def test_failed_second_page_does_not_send_partial_org(self):
        self.initialize(); calls=[]
        def accept(cfg,msg,emails):
            calls.extend(emails); return {e:('accepted',250,False) for e in emails},False
        directory=SyntheticDirectory(self.cfg,350,failing_org='3')
        self.assertEqual(execute_run(self.cfg,True,directory,accept),1)
        self.assertEqual(len(calls),1400)
        self.assertFalse(any('@org3.' in email for email in calls))
        self.assertEqual(len(self.records()),1400)
        directory.failing_org=None
        self.assertEqual(execute_run(self.cfg,True,directory,accept),0)
        self.assertEqual(len(calls),1750)
        self.assertTrue(all(n==1 for n in Counter(calls).values()))

    def test_partial_refusals_large_batch_and_retry_exhaustion(self):
        self.initialize()
        directory=SyntheticDirectory(self.cfg,200)
        calls=Counter()
        def mixed(cfg,msg,emails):
            calls.update(emails)
            return {e: (('failed',550,False) if e.startswith('user0@') else ('accepted',250,False)) for e in emails},False
        self.assertEqual(execute_run(self.cfg,True,directory,mixed),1)
        self.assertEqual(execute_run(self.cfg,True,directory,mixed),1)
        self.assertEqual(sum(r['status']=='accepted' for r in self.records().values()),995)
        self.assertTrue(all(n==1 for n in calls.values()))

    def test_disconnect_halts_all_other_batches_and_blocks_duplicates(self):
        self.initialize(); calls=Counter()
        directory=SyntheticDirectory(self.cfg,200)
        def disconnect(cfg,msg,emails):
            calls.update(emails); return {e:('unknown','connection_lost',False) for e in emails},True
        self.assertEqual(execute_run(self.cfg,True,directory,disconnect),1)
        self.assertEqual(sum(calls.values()),73)
        def accept(cfg,msg,emails):
            calls.update(emails); return {e:('accepted',250,False) for e in emails},False
        self.assertEqual(execute_run(self.cfg,True,directory,accept),1)
        records=self.records()
        self.assertEqual(sum(r['status']=='unknown' for r in records.values()),73)
        self.assertEqual(sum(r['status']=='accepted' for r in records.values()),927)
        self.assertTrue(all(n==1 for n in calls.values()))

    def test_duplicate_email_across_orgs_blocks_both(self):
        directory=SyntheticDirectory(self.cfg,200)
        original=directory.request
        def collision(org,offset):
            data=original(org,offset)
            if org in ('1','2') and offset==0:
                data['items'][0]['default_email']='collision@org1.example.invalid'
            return data
        directory.request=collision
        plan=make_plan(self.cfg,directory,{},dict.fromkeys(self.cfg.orgs,self.cfg.since),timestamp('2026-01-03T00:00:00Z'))
        self.assertEqual(sum(r['reason']=='address_conflict' for r in plan['rows']),2)
        self.assertEqual(sum(r['reason']=='ready' for r in plan['rows']),998)

    def test_new_org_requires_explicit_configuration(self):
        self.cfg=replace(self.cfg,orgs=('1',))
        self.initialize()
        self.cfg=replace(self.cfg,orgs=('1','2'))
        directory=SyntheticDirectory(self.cfg,200)
        before=self.cfg.state.read_bytes()
        with patch('builtins.print'):
            self.assertEqual(configure_state(self.cfg,False,directory),0)
        self.assertEqual(before,self.cfg.state.read_bytes())
        with patch('builtins.print'):
            self.assertEqual(configure_state(self.cfg,True,directory),0)
        store=State(self.cfg.state,readonly=True)
        try: self.assertEqual(set(store.boundaries()),{'1','2'})
        finally: store.close()

    def test_retry_limit_and_cooldown(self):
        self.cfg=replace(self.cfg,orgs=('1',),smtp_attempts=2)
        self.initialize()
        directory=SyntheticDirectory(self.cfg,200)
        calls=Counter()
        def temporary(cfg,msg,emails):
            calls.update(emails); return {e:('failed',450,True) for e in emails},False
        self.assertEqual(execute_run(self.cfg,True,directory,temporary),1)
        execute_run(self.cfg,True,directory,temporary)  # cooldown: zero new attempts
        self.assertTrue(all(n==1 for n in calls.values()))
        store=State(self.cfg.state)
        with store.db: store.db.execute('UPDATE recipients SET next_attempt=NULL')
        store.close()
        execute_run(self.cfg,True,directory,temporary)
        execute_run(self.cfg,True,directory,temporary)  # exhausted
        self.assertTrue(all(n==2 for n in calls.values()))


if __name__=='__main__': unittest.main()
