"""Durable state, process lock and atomic exports. SQLite is the source of truth."""
from contextlib import contextmanager
import csv
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import uuid
from .config import ConfigError, utcnow

if os.name == "nt":
    import msvcrt
else:
    import fcntl

SCHEMA = '''
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE orgs (org_id TEXT PRIMARY KEY, since TEXT NOT NULL);
CREATE TABLE recipients (
 org_id TEXT NOT NULL, user_id TEXT NOT NULL, email TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('pending','sending','accepted','failed','unknown')),
 attempts INTEGER NOT NULL DEFAULT 0, retryable INTEGER NOT NULL DEFAULT 1,
 next_attempt TEXT, last_code TEXT, attempt_id TEXT, message_id TEXT, accepted_at TEXT,
 PRIMARY KEY(org_id,user_id));
CREATE TABLE attempts (
 attempt_id TEXT NOT NULL, org_id TEXT NOT NULL, user_id TEXT NOT NULL,
 email TEXT NOT NULL, message_id TEXT NOT NULL, started_at TEXT NOT NULL,
 status TEXT NOT NULL, code TEXT, PRIMARY KEY(attempt_id,org_id,user_id));
CREATE TABLE audit (at TEXT NOT NULL, action TEXT NOT NULL, details TEXT NOT NULL);
'''


def private_dir(path):
    Path(path).mkdir(parents=True, exist_ok=True, mode=0o700)


def atomic_write(path, text):
    path = Path(path)
    private_dir(path.parent)
    fd, temp = tempfile.mkstemp(prefix='.' + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        if os.name != 'nt':
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


@contextmanager
def locked(state_path):
    private_dir(state_path.parent)
    fd = os.open(str(state_path) + '.lock', os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            if os.name == 'nt':
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ConfigError('Другой процесс уже использует этот журнал.') from None
        yield
    finally:
        os.close(fd)  # Do not unlink the lock: other processes must use the same inode.


class State:
    def __init__(self, path, readonly=False):
        self.path = Path(path)
        if not self.path.is_file():
            raise ConfigError('Журнал не найден. Для нового проекта выполните init-state; потерянный журнал восстановите.')
        try:
            mode = 'ro' if readonly else 'rw'
            self.db = sqlite3.connect(self.path.as_uri() + '?mode=' + mode, uri=True)
            self.db.row_factory = sqlite3.Row
            if not readonly:
                self.db.execute('PRAGMA synchronous=FULL')
            if self.db.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise sqlite3.DatabaseError
            if self.db.execute("SELECT value FROM meta WHERE key='version'").fetchone()[0] != '1':
                raise sqlite3.DatabaseError
            self.db.execute('SELECT status,attempts FROM recipients LIMIT 1')
        except (sqlite3.Error, TypeError):
            if hasattr(self, 'db'):
                self.db.close()
            raise ConfigError('Журнал повреждён или имеет неизвестную версию. Восстановите резервную копию.') from None

    @classmethod
    def initialize(cls, path, orgs, since):
        marker = Path(str(path) + '.initialized')
        if path.exists() or marker.exists():
            raise ConfigError('Журнал или отметка инициализации уже существует. Повторная инициализация запрещена.')
        private_dir(path.parent)
        # Reserve the path exclusively. Failure leaves evidence, never a silently fresh state.
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        db = sqlite3.connect(path)
        try:
            db.execute('PRAGMA synchronous=FULL')
            db.executescript(SCHEMA)
            with db:
                db.execute("INSERT INTO meta VALUES ('version','1')")
                db.executemany('INSERT INTO orgs VALUES (?,?)', [(org, since) for org in orgs])
                db.execute('INSERT INTO audit VALUES (?,?,?)', (utcnow().isoformat(), 'initialize', json.dumps({'orgs': orgs, 'since': since})))
        finally:
            db.close()
        atomic_write(marker, 'Initialized. Restore the database if it is missing.\n')

    def close(self):
        self.db.close()

    def boundaries(self):
        return dict(self.db.execute('SELECT org_id,since FROM orgs'))

    def records(self):
        return {(r['org_id'], r['user_id']): dict(r) for r in self.db.execute('SELECT * FROM recipients')}

    def configure(self, orgs, since):
        with self.db:
            for org in orgs:
                self.db.execute('INSERT INTO orgs VALUES (?,?) ON CONFLICT(org_id) DO UPDATE SET since=excluded.since', (org, since))
            self.db.execute('INSERT INTO audit VALUES (?,?,?)', (utcnow().isoformat(), 'configure', json.dumps({'orgs': orgs, 'since': since})))

    def recover(self):
        with self.db:
            self.db.execute("UPDATE attempts SET status='unknown',code='interrupted' WHERE status='sending'")
            self.db.execute("UPDATE recipients SET status='unknown',retryable=0,last_code='interrupted' WHERE status='sending'")

    def queue(self, rows):
        with self.db:
            for row in rows:
                self.db.execute('''INSERT INTO recipients(org_id,user_id,email,status) VALUES (?,?,?,'pending')
                ON CONFLICT(org_id,user_id) DO UPDATE SET email=excluded.email
                WHERE recipients.status IN ('pending','failed')''', (row['org_id'], row['user_id'], row['email']))

    def begin(self, rows, message_id):
        attempt = uuid.uuid4().hex
        now = utcnow().isoformat()
        with self.db:
            for row in rows:
                count = self.db.execute("""UPDATE recipients SET status='sending',attempts=attempts+1,
                attempt_id=?,message_id=?,next_attempt=NULL WHERE org_id=? AND user_id=? AND status IN ('pending','failed')""",
                                        (attempt, message_id, row['org_id'], row['user_id'])).rowcount
                if count != 1:
                    raise ConfigError('Недопустимый переход состояния отправки.')
                self.db.execute('INSERT INTO attempts VALUES (?,?,?,?,?,?,?,?)',
                                (attempt, row['org_id'], row['user_id'], row['email'], message_id, now, 'sending', None))
        return attempt

    def finish(self, rows, outcomes, next_attempt):
        now = utcnow().isoformat()
        with self.db:
            for row in rows:
                status, code, retryable = outcomes[row['email']]
                self.db.execute('''UPDATE recipients SET status=?,last_code=?,retryable=?,next_attempt=?,accepted_at=?
                WHERE org_id=? AND user_id=? AND status='sending' ''',
                                (status, str(code), int(retryable), next_attempt if retryable else None,
                                 now if status == 'accepted' else None, row['org_id'], row['user_id']))
                self.db.execute('''UPDATE attempts SET status=?,code=? WHERE attempt_id=(
                SELECT attempt_id FROM recipients WHERE org_id=? AND user_id=?) AND org_id=? AND user_id=?''',
                                (status, str(code), row['org_id'], row['user_id'], row['org_id'], row['user_id']))

    def resolve(self, org, user, action, note):
        row = self.db.execute('SELECT * FROM recipients WHERE org_id=? AND user_id=?', (org, user)).fetchone()
        if not row or row['status'] not in ('unknown', 'failed'):
            raise ConfigError('Разрешение доступно только для unknown или failed.')
        with self.db:
            if action == 'accepted':
                self.db.execute("UPDATE recipients SET status='accepted',accepted_at=?,retryable=0 WHERE org_id=? AND user_id=?", (utcnow().isoformat(), org, user))
            else:
                self.db.execute("UPDATE recipients SET status='pending',attempts=0,retryable=1,next_attempt=NULL WHERE org_id=? AND user_id=?", (org, user))
            self.db.execute('INSERT INTO audit VALUES (?,?,?)', (utcnow().isoformat(), 'resolve', json.dumps({'org': org, 'user': user, 'action': action, 'note': note}, ensure_ascii=False)))

    def export(self, path):
        import io
        stream = io.StringIO(newline='')
        fields = ['org_id','user_id','email','accepted_at','message_id','attempt_id']
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for row in self.db.execute("SELECT * FROM recipients WHERE status='accepted' ORDER BY org_id,user_id"):
            # Avoid spreadsheet formula execution when opening the CSV.
            writer.writerow({k: ("'" + str(row[k]) if str(row[k]).startswith(('=', '+', '-', '@', '\t', '\r')) else row[k]) for k in fields})
        atomic_write(path, stream.getvalue())

    def backup(self, path):
        private_dir(path.parent)
        fd, temp = tempfile.mkstemp(prefix='.backup-', dir=path.parent)
        os.close(fd)
        try:
            target = sqlite3.connect(temp)
            try:
                self.db.backup(target)
            finally:
                target.close()
            with open(temp, 'rb+') as stream:
                os.fsync(stream.fileno())
            os.replace(temp, path)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)
