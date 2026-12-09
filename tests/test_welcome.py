import csv
from dataclasses import replace
import io
from pathlib import Path
import smtplib
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import urllib.error
from welcome.api import ApiError, Directory, retry_delay
from welcome.config import Config, ConfigError, ROOT, address, timestamp, utcnow
from welcome.mail import deliver, load_template, prepare
from welcome.runner import execute_run, make_plan, main
from welcome.state import State, locked


def user(uid='1', **kw):
    row=dict(id=uid,created_at='2026-12-09T00:30:00+03:00',default_email=f'user{uid}@example.org',
             email=f'user{uid}@example.org',is_enabled=True,is_dismissed=False,is_robot=False)
    row.update(kw)
    return row

class FakeDirectory:
    def __init__(self,data): self.data=data
    def users(self,org):
        value=self.data[org]
        if isinstance(value,Exception): raise value
        return value

class Base(unittest.TestCase):
    def setUp(self):
        clock=patch('welcome.runner.utcnow',return_value=timestamp('2026-12-10T12:00:00+03:00'))
        clock.start(); self.addCleanup(clock.stop)
        self.temp=tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.cfg=Config(orgs=('10',),since=timestamp('2026-12-09T00:00:00+03:00').isoformat(),
                        domains=frozenset({'example.org'}),token='dummy',smtp_user='sender@example.org',
                        smtp_password='dummy',sender='sender@example.org',template=ROOT/'templates/welcome.eml',
                        state=self.root/'state.sqlite3',output=self.root/'data',logs=self.root/'logs',pause=0)
    def state(self):
        State.initialize(self.cfg.state,self.cfg.orgs,self.cfg.since)
        store=State(self.cfg.state); self.addCleanup(store.close); return store
    def plan(self,users,records=None):
        return make_plan(self.cfg,FakeDirectory({'10':users}),records or {},{'10':self.cfg.since},timestamp('2026-12-10T12:00:00+03:00'))

class SelectionTests(Base):
    def test_timezone_boundaries_and_previous_day(self):
        rows=[user('1',created_at='2026-12-08T21:00:00Z'),user('2',created_at='2026-12-08T20:59:59Z'),
              user('3',created_at='2026-12-10T09:00:00Z'),user('4',created_at='2026-12-09T23:59:00+03:00')]
        self.assertEqual([r['reason'] for r in self.plan(rows)['rows']],['ready','outside_window','outside_window','ready'])
    def test_bad_dates_and_flags_not_silent(self):
        plan=self.plan([user('1',created_at='2026-12-09'),user('2',is_enabled='true')])
        self.assertEqual(plan['problems'],2); self.assertTrue(plan['errors'])
    def test_disabled_becomes_eligible_later(self):
        self.assertEqual(self.plan([user(is_enabled=False)])['rows'][0]['reason'],'disabled')
        self.assertEqual(self.plan([user()])['rows'][0]['reason'],'ready')
    def test_duplicate_address_includes_old_account(self):
        plan=self.plan([user('1'),user('2',default_email='user1@example.org',created_at='2020-01-01T00:00:00Z')])
        self.assertEqual(plan['rows'][0]['reason'],'address_conflict')
    def test_identity_survives_email_change(self):
        self.assertEqual(self.plan([user(default_email='new@example.org')],{('10','1'):{'status':'accepted'}})['rows'][0]['reason'],'accepted')
    def test_boundary_change_blocked(self):
        plan=make_plan(self.cfg,FakeDirectory({}),{},{'10':'2020-01-01T00:00:00Z'},utcnow())
        self.assertTrue(plan['errors']); self.assertEqual(plan['rows'],[])
    def test_robot_opt_in_external_address(self):
        self.assertEqual(self.plan([user(is_robot=True)])['rows'][0]['reason'],'ready')
        self.cfg=replace(self.cfg,exclude_robots=True)
        self.assertEqual(self.plan([user(is_robot=True)])['rows'][0]['reason'],'robot')
        self.assertEqual(self.plan([user(default_email='p@outside.org')])['rows'][0]['reason'],'noncorporate_email')

class ApiTests(Base):
    def test_all_pages(self):
        client=Directory(replace(self.cfg,api_limit=2))
        with patch.object(client,'request',side_effect=[{'items':[user('1'),user('2')],'offset':0,'limit':2,'total':3},
                                                       {'items':[user('3')],'offset':2,'limit':2,'total':3}]) as request:
            self.assertEqual(len(client.users('10')),3)
            self.assertEqual(request.call_args_list[1].args,('10',2))
    def test_later_page_failure_no_partial_list(self):
        client=Directory(replace(self.cfg,api_limit=1))
        with patch.object(client,'request',side_effect=[{'items':[user()],'offset':0,'limit':1,'total':2},ApiError('failure')]):
            with self.assertRaises(ApiError): client.users('10')
    def test_repeated_page_detected(self):
        client=Directory(replace(self.cfg,api_limit=1))
        with patch.object(client,'request',side_effect=[{'items':[user()],'offset':0,'limit':1,'total':3},
                                                       {'items':[user()],'offset':1,'limit':1,'total':3}]):
            with self.assertRaises(ApiError): client.users('10')
    def test_wrong_contract_empty_page(self):
        client=Directory(self.cfg)
        for response in ({'users':[]},{'items':[],'limit':100,'offset':0,'total':5}):
            with self.subTest(response=response),patch.object(client,'request',return_value=response):
                with self.assertRaises(ApiError): client.users('10')
    def test_http_retry_after(self):
        test=self
        class Opener:
            def __init__(self): self.calls=0
            def open(self,request,timeout):
                self.calls+=1
                test.assertEqual(request.get_header('Authorization'),'OAuth dummy')
                test.assertIn('order_by=id',request.full_url)
                if self.calls==1: raise urllib.error.HTTPError(request.full_url,429,'secret',{'Retry-After':'4'},None)
                return io.BytesIO(b'{"items": [], "offset": 0, "limit": 100, "total": 0}')
        waits=[]
        self.assertEqual(Directory(self.cfg,opener=Opener(),sleep=waits.append).users('10'),[])
        self.assertEqual(waits,[4])
        with self.assertRaises(ApiError): retry_delay('120',1)

    def test_incomplete_http_response_retried_without_partial_users(self):
        import http.client
        class Opener:
            def open(self, request, timeout):
                raise http.client.IncompleteRead(b'partial')
        waits=[]
        client=Directory(self.cfg,opener=Opener(),sleep=waits.append)
        with self.assertRaises(ApiError): client.users('10')
        self.assertEqual(len(waits),self.cfg.api_retries-1)

class StateTests(Base):
    def test_interrupted_attempt_unknown(self):
        store=self.state(); row={'org_id':'10','user_id':'1','email':'user1@example.org'}
        store.queue([row]); store.begin([row],'<test@example.org>'); store.recover()
        self.assertEqual(store.records()[('10','1')]['status'],'unknown')
        self.assertEqual(self.plan([user()],store.records())['rows'][0]['reason'],'unknown')
    def test_missing_corrupt_state_not_empty(self):
        with self.assertRaises(ConfigError): State(self.cfg.state)
        self.cfg.state.write_bytes(b'broken')
        with self.assertRaises(ConfigError): State(self.cfg.state)
    def test_marker_blocks_reinitialize(self):
        State.initialize(self.cfg.state,self.cfg.orgs,self.cfg.since); self.cfg.state.unlink()
        with self.assertRaises(ConfigError): State.initialize(self.cfg.state,self.cfg.orgs,self.cfg.since)
    def test_concurrent_lock(self):
        with locked(self.cfg.state):
            with self.assertRaises(ConfigError):
                with locked(self.cfg.state): pass
    def test_export_manual_resolution(self):
        store=self.state(); row={'org_id':'10','user_id':'1','email':'user1@example.org'}
        store.queue([row]); store.begin([row],'<test@example.org>'); store.recover()
        store.resolve('10','1','accepted','Checked mailbox')
        out=self.root/'sent.csv'; store.export(out)
        with out.open() as stream: rows=list(csv.DictReader(stream))
        self.assertEqual(len(rows),1); self.assertEqual(rows[0]['message_id'],'<test@example.org>')
        with self.assertRaises(ConfigError): store.resolve('10','1','retry','Must not repeat accepted')

class FakeSMTP:
    rcpt_codes={}; data_result=(250,b'OK'); data_error=None; login_error=None; mail_error=None
    def __init__(self,*args,**kw): self.payload=None; self.recipients=[]
    def ehlo_or_helo_if_needed(self): pass
    def login(self,*args):
        if self.login_error: raise self.login_error
    def mail(self,sender):
        if self.mail_error: raise self.mail_error
        return 250,b'OK'
    def rcpt(self,email):
        self.recipients.append(email); return self.rcpt_codes.get(email,(250,b'OK'))
    def data(self,payload):
        self.payload=payload
        if self.data_error: raise self.data_error
        return self.data_result
    def close(self): pass

class SmtpTests(Base):
    def test_demo_template_uses_only_demo_contacts(self):
        import re
        msg=load_template(self.cfg.template)
        for part in msg.walk():
            if part.get_content_type() not in ('text/plain','text/html'): continue
            body=part.get_content()
            self.assertEqual(set(re.findall(r'[A-Za-z0-9._+-]+@[A-Za-z0-9.-]+',body)),{'helpdesk@example.invalid'})
            self.assertIn('+0 (000) 000-00-00',body)
            self.assertIn('https://support.example.invalid',body)
            self.assertIn('компании Example',body)

    def send(self,smtp):
        msg=prepare(load_template(self.cfg.template),self.cfg)
        return msg,deliver(self.cfg,msg,['a@example.org','b@example.org'],factory=lambda *a,**kw:smtp)
    def test_partial_refusal_private_headers(self):
        smtp=FakeSMTP(); smtp.rcpt_codes={'b@example.org':(550,b'unknown')}
        msg,(outcomes,halt)=self.send(smtp)
        self.assertEqual(outcomes['a@example.org'][0],'accepted'); self.assertEqual(outcomes['b@example.org'],('failed',550,False))
        self.assertFalse(halt)
        for secret in (b'Bcc:',b'a@example.org',b'b@example.org'): self.assertNotIn(secret,smtp.payload)
        self.assertNotIn(self.cfg.sender,smtp.recipients)
    def test_data_loss_unknown_except_rejected_rcpt(self):
        smtp=FakeSMTP(); smtp.rcpt_codes={'b@example.org':(550,b'rejected')}; smtp.data_error=OSError('secret')
        _,(outcomes,halt)=self.send(smtp)
        self.assertEqual(outcomes['a@example.org'][0],'unknown'); self.assertEqual(outcomes['b@example.org'][0],'failed'); self.assertTrue(halt)
    def test_loss_before_data_retryable(self):
        smtp=FakeSMTP(); smtp.mail_error=OSError('secret')
        _,(outcomes,halt)=self.send(smtp)
        self.assertTrue(all(v[0]=='failed' and v[2] for v in outcomes.values())); self.assertTrue(halt)
    def test_explicit_data_rejection_known(self):
        smtp=FakeSMTP(); smtp.data_error=smtplib.SMTPDataError(554,b'secret')
        _,(outcomes,halt)=self.send(smtp)
        self.assertTrue(all(v==('failed',554,False) for v in outcomes.values())); self.assertTrue(halt)
    def test_auth_failure_and_quota_stop(self):
        smtp=FakeSMTP(); smtp.login_error=smtplib.SMTPAuthenticationError(535,b'secret')
        _,(outcomes,halt)=self.send(smtp)
        self.assertTrue(halt); self.assertTrue(all(v[0]=='failed' and not v[2] for v in outcomes.values()))
        smtp=FakeSMTP(); smtp.rcpt_codes={'b@example.org':(452,b'quota')}
        _,(outcomes,halt)=self.send(smtp)
        self.assertTrue(halt); self.assertIsNone(smtp.payload); self.assertTrue(all(v[0]=='failed' for v in outcomes.values()))
    def test_attachment_preserved_old_headers_removed(self):
        template=load_template(self.cfg.template); template['Bcc']='old@example.org'; template['Resent-To']='old@example.org'
        template.add_attachment(b'attachment',maintype='application',subtype='octet-stream',filename='file.bin')
        msg=prepare(template,self.cfg)
        self.assertNotIn('Bcc',msg); self.assertNotIn('Resent-To',msg)
        self.assertEqual(list(msg.iter_attachments())[0].get_payload(decode=True),b'attachment'); self.assertIn('Bcc',template)
        self.assertEqual(str(msg['Subject']),'Ваша учетная запись успешно создана')

class IntegrationTests(Base):
    def successful(self,cfg,msg,emails): return {email:('accepted',250,False) for email in emails},False
    def test_dry_run_no_database_no_smtp(self):
        def no_send(*args): raise AssertionError('SMTP called')
        self.assertEqual(execute_run(self.cfg,False,FakeDirectory({'10':[user()]}),no_send),0)
        self.assertFalse(self.cfg.state.exists()); self.assertTrue(list(self.cfg.output.glob('plan-*.json')))
    def test_dry_database_unchanged(self):
        self.state(); before=self.cfg.state.read_bytes()
        execute_run(self.cfg,False,FakeDirectory({'10':[user()]}))
        self.assertEqual(before,self.cfg.state.read_bytes())
    def test_persist_before_send_and_repeat_skips(self):
        self.state(); calls=[]
        def send(cfg,msg,emails):
            calls.extend(emails); check=State(cfg.state,readonly=True)
            try: self.assertEqual(check.records()[('10','1')]['status'],'sending')
            finally: check.close()
            return self.successful(cfg,msg,emails)
        self.assertEqual(execute_run(self.cfg,True,FakeDirectory({'10':[user()]}),send),0)
        execute_run(self.cfg,True,FakeDirectory({'10':[user(default_email='changed@example.org')]}),send)
        self.assertEqual(calls,['user1@example.org']); self.assertTrue((self.cfg.output/'sent.csv').exists())
    def test_partial_failure_retry_only_failed(self):
        self.state()
        def send(cfg,msg,emails): return {'user1@example.org':('accepted',250,False),'user2@example.org':('failed',450,True)},False
        self.assertEqual(execute_run(self.cfg,True,FakeDirectory({'10':[user('1'),user('2')]}),send),1)
        store=State(self.cfg.state)
        with store.db: store.db.execute('UPDATE recipients SET next_attempt=NULL')
        store.close(); calls=[]
        def retry(cfg,msg,emails): calls.extend(emails); return self.successful(cfg,msg,emails)
        execute_run(self.cfg,True,FakeDirectory({'10':[user('1'),user('2')]}),retry)
        self.assertEqual(calls,['user2@example.org'])
    def test_deleted_pending_and_unknown_not_sent(self):
        store=self.state(); rows=[{'org_id':'10','user_id':str(i),'email':f'user{i}@example.org'} for i in (1,2)]
        store.queue(rows); store.begin([rows[1]],'<id@example.org>')
        def no_send(*args): raise AssertionError('must not send')
        self.assertEqual(execute_run(self.cfg,True,FakeDirectory({'10':[user('2')]}),no_send),1)
    def test_one_org_fails_other_sent(self):
        self.cfg=replace(self.cfg,orgs=('10','20')); self.state(); calls=[]
        def send(cfg,msg,emails): calls.extend(emails); return self.successful(cfg,msg,emails)
        self.assertEqual(execute_run(self.cfg,True,FakeDirectory({'10':ApiError('HTTP 403'),'20':[user()]}),send),1)
        self.assertEqual(calls,['user1@example.org'])
    def test_crash_after_data_before_commit_unknown(self):
        self.state()
        with patch.object(State,'finish',side_effect=sqlite3.OperationalError('disk full')):
            with self.assertRaises(sqlite3.Error): execute_run(self.cfg,True,FakeDirectory({'10':[user()]}),self.successful)
        def no_send(*args): raise AssertionError('duplicate')
        self.assertEqual(execute_run(self.cfg,True,FakeDirectory({'10':[user()]}),no_send),1)
    def test_export_failure_does_not_resend(self):
        self.state()
        with patch.object(State,'export',side_effect=OSError('disk full')):
            with self.assertRaises(OSError): execute_run(self.cfg,True,FakeDirectory({'10':[user()]}),self.successful)
        def no_send(*args): raise AssertionError('duplicate')
        self.assertEqual(execute_run(self.cfg,True,FakeDirectory({'10':[user()]}),no_send),0)
    def test_limit_preserves_queue(self):
        self.cfg=replace(self.cfg,max_run=1); store=self.state(); calls=[]
        def send(cfg,msg,emails): calls.extend(emails); return self.successful(cfg,msg,emails)
        source=FakeDirectory({'10':[user('1'),user('2')]})
        execute_run(self.cfg,True,source,send); self.assertEqual(store.records()[('10','2')]['status'],'pending')
        execute_run(self.cfg,True,source,send); self.assertEqual(calls,['user1@example.org','user2@example.org'])
    def test_test_send_no_directory_or_history(self):
        with patch('welcome.runner.Config.load',return_value=self.cfg),patch('welcome.runner.Directory',side_effect=AssertionError),patch('welcome.runner.deliver',side_effect=self.successful) as sending:
            self.assertEqual(main(['test-send','--to','test@example.org']),0)
        self.assertEqual(sending.call_args.args[2],['test@example.org']); self.assertFalse(self.cfg.state.exists())
        import logging
        self.assertEqual(logging.getLogger('welcome').handlers,[])
        (self.cfg.logs/'welcome.log').unlink()  # Must also work on Windows.


class ConfigTests(Base):
    def test_cli_output_with_non_utf8_console_encoding(self):
        import os, subprocess, sys
        with patch.dict(os.environ, {'PYTHONIOENCODING':'cp1252'}):
            result=subprocess.run([sys.executable,str(ROOT/'welcome_sender.py'),'--help'],capture_output=True)
        self.assertEqual(result.returncode,0)
        self.assertIn('Приветственные',result.stdout.decode('utf-8'))

    def test_quotes_env_priority(self):
        file=self.root/'.env'; file.write_text('ORG_IDS=10,20\nWELCOME_SINCE=2026-12-09T00:00:00+03:00\nSMTP_FROM_NAME="Test name"\n')
        with patch.dict('os.environ',{'ORG_IDS':'30'}): cfg=Config.load(file)
        self.assertEqual(cfg.orgs,('30',)); self.assertEqual(cfg.sender_name,'Test name')
    def test_mailbox_and_naive_time_rejected(self):
        for value in ('Name <a@example.org>','a@example.org\r\nBcc: other@example.org','a@localhost'):
            with self.assertRaises(ConfigError): address(value)
        with self.assertRaises(ConfigError): timestamp('2026-12-09T10:00:00')
    def test_error_no_secret(self):
        file=self.root/'.env'; file.write_text('OAUTH_TOKEN=OAuth secret\n')
        with self.assertRaises(ConfigError) as error: Config.load(file)
        self.assertNotIn('secret',str(error.exception))

if __name__=='__main__': unittest.main()
