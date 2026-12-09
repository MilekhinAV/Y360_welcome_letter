#!/usr/bin/env python3
"""Offline multi-organization exercise. Never reads .env or connects to a server."""
import argparse
from collections import Counter
from pathlib import Path
import json
import logging
import sys
import tempfile
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from welcome.api import ApiError, Directory
from welcome.config import Config, ROOT, timestamp
from welcome.runner import execute_run
from welcome.state import State


class SyntheticDirectory(Directory):
    def __init__(self, cfg, users_per_org, failing_org=None):
        super().__init__(cfg)
        self.users_per_org = users_per_org
        self.failing_org = failing_org
        self.page_calls = 0

    def request(self, org, offset):
        self.page_calls += 1
        if org == self.failing_org and offset >= self.cfg.api_limit:
            raise ApiError('Synthetic page failure')
        items = [dict(id=str(i), created_at='2026-01-02T00:00:00Z',
                      default_email=f'user{i}@org{org}.example.invalid',
                      email=f'user{i}@org{org}.example.invalid', is_enabled=True,
                      is_dismissed=False, is_robot=False)
                 for i in range(offset, min(offset + self.cfg.api_limit, self.users_per_org))]
        return {'items': items, 'limit': self.cfg.api_limit, 'offset': offset, 'total': self.users_per_org}


def synthetic_config(root, orgs, max_run=5000, batch=137):
    ids = tuple(str(i) for i in range(1, orgs + 1))
    return Config(orgs=ids, since='2026-01-01T00:00:00+00:00',
                  domains=frozenset(f'org{i}.example.invalid' for i in ids), token='synthetic-placeholder',
                  smtp_user='sender@example.invalid', smtp_password='synthetic-placeholder', sender='sender@example.invalid',
                  state=root/'state.sqlite3', output=root/'output', logs=root/'logs',
                  template=ROOT/'templates/welcome.eml', max_run=max_run, batch=batch, pause=0, api_limit=113)


def exercise(orgs=20, users=1000, max_run=5000):
    started = time.perf_counter()
    expected = orgs * users
    # The outer guard makes accidental real socket creation fail the exercise.
    with tempfile.TemporaryDirectory(prefix='welcome-load-') as name, patch('socket.socket', side_effect=AssertionError('Network forbidden')), patch('welcome.runner.utcnow', return_value=timestamp('2026-01-03T00:00:00Z')):
        cfg = synthetic_config(Path(name), orgs, max_run)
        directory = SyntheticDirectory(cfg, users)
        counts = Counter()
        batches = []
        def accept(config, message, recipients):
            if message.get('Bcc') or message.get('Cc'):
                raise AssertionError('Recipient header leak')
            counts.update(recipients)
            batches.append(len(recipients))
            return {r: ('accepted', 250, False) for r in recipients}, False
        State.initialize(cfg.state, cfg.orgs, cfg.since)
        runs = (expected + max_run - 1) // max_run
        for _ in range(runs):
            if execute_run(cfg, True, directory, accept, sleep=lambda _: None) != 0:
                raise AssertionError('Unexpected processing error')
        # An extra identical run must send absolutely nothing.
        if execute_run(cfg, True, directory, accept, sleep=lambda _: None) != 0:
            raise AssertionError('Unexpected repeat error')
        store = State(cfg.state, readonly=True)
        try:
            records = store.records()
            if len(records) != expected or any(r['status'] != 'accepted' for r in records.values()):
                raise AssertionError('Missing accepted records')
        finally:
            store.close()
        if len(counts) != expected or any(n != 1 for n in counts.values()):
            raise AssertionError('Duplicate or missing recipient')
        if max(batches, default=0) > cfg.batch:
            raise AssertionError('Batch limit exceeded')
        import csv
        with (cfg.output/'sent.csv').open(encoding='utf-8', newline='') as stream:
            if sum(1 for _ in csv.DictReader(stream)) != expected:
                raise AssertionError('Archive mismatch')
        return {'mode':'offline_simulation', 'organizations':orgs, 'users':expected,
                'runs_including_repeat':runs+1, 'api_page_reads':directory.page_calls,
                'simulated_smtp_batches':len(batches), 'duplicates':0, 'missing':0,
                'seconds':round(time.perf_counter()-started, 3)}


def positive(value):
    result=int(value)
    if result <= 0:
        raise argparse.ArgumentTypeError('must be positive')
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--orgs',type=positive,default=20)
    parser.add_argument('--users-per-org',type=positive,default=1000)
    parser.add_argument('--max-per-run',type=positive,default=5000)
    args=parser.parse_args()
    logging.getLogger('welcome').addHandler(logging.NullHandler())
    print(json.dumps(exercise(args.orgs,args.users_per_org,args.max_per_run),indent=2))


if __name__ == '__main__':
    main()
