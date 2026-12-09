"""Selection and manual CLI. No scheduled jobs and no implicit sending."""
import argparse
from collections import Counter, defaultdict
from datetime import timedelta
import json
import logging
import os
from pathlib import Path
import sqlite3
import sys
import time
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from .api import ApiError, Directory
from .config import Config, ConfigError, ROOT, address, timestamp, utcnow
from .mail import deliver, load_template, prepare
from .state import State, atomic_write, locked, private_dir


def make_plan(cfg, directory, records, boundaries, started, allow_boundary_change=False):
    rows, errors, counts = [], [], {}
    for org in cfg.orgs:
        count = Counter()
        counts[org] = count
        if not allow_boundary_change and boundaries.get(org) != cfg.since:
            errors.append({'org_id': org, 'reason': 'boundary_missing_or_changed'})
            continue
        try:
            users = directory.users(org)
        except ApiError as error:
            errors.append({'org_id': org, 'reason': str(error)})
            continue
        count['fetched'] = len(users)
        org_rows = []
        missing_contract = 0
        for user in users:
            row = {'org_id': org, 'user_id': str(user['id']), 'email': '', 'reason': '', 'created_at': ''}
            try:
                email = address(user.get('default_email') or user.get('email'))
                row['email'] = email
            except ConfigError:
                email = None
            record = records.get((org, row['user_id']))
            if record and record['status'] in ('accepted', 'unknown', 'sending'):
                row['reason'] = 'accepted' if record['status'] == 'accepted' else 'unknown'
            else:
                try:
                    created = timestamp(user.get('created_at'))
                    row['created_at'] = created.isoformat()
                    if type(user.get('is_enabled')) is not bool or type(user.get('is_dismissed')) is not bool:
                        raise ConfigError('Invalid flags')
                    if cfg.exclude_robots and type(user.get('is_robot')) is not bool:
                        raise ConfigError('Invalid robot flag')
                except ConfigError:
                    row['reason'] = 'invalid_contract'
                    missing_contract += 1
                if not row['reason']:
                    if not timestamp(cfg.since) <= created < started:
                        row['reason'] = 'outside_window'
                    elif user['is_dismissed']:
                        row['reason'] = 'dismissed'
                    elif not user['is_enabled']:
                        row['reason'] = 'disabled'
                    elif cfg.exclude_robots and user['is_robot']:
                        row['reason'] = 'robot'
                    elif not email:
                        row['reason'] = 'invalid_email'
                    elif email.rsplit('@', 1)[1] not in cfg.domains:
                        row['reason'] = 'noncorporate_email'
                    elif email.casefold() in cfg.exclude_emails:
                        row['reason'] = 'excluded_email'
                    elif record and record['status'] == 'failed' and (not record['retryable'] or record['attempts'] >= cfg.smtp_attempts):
                        row['reason'] = 'failed_needs_review'
                    elif record and record['next_attempt'] and timestamp(record['next_attempt']) > started:
                        row['reason'] = 'retry_cooldown'
                    else:
                        row['reason'] = 'ready'
            org_rows.append(row)
        # Never interpret a completely wrong response schema as an empty audience.
        if users and missing_contract == len(users):
            errors.append({'org_id': org, 'reason': 'all_records_have_invalid_contract'})
        rows.extend(org_rows)
    # Detect collisions across all fetched accounts, including previously accepted users.
    owners = defaultdict(set)
    for row in rows:
        if row['email']:
            owners[row['email'].casefold()].add((row['org_id'], row['user_id']))
    for row in rows:
        if row['reason'] == 'ready' and len(owners[row['email'].casefold()]) > 1:
            row['reason'] = 'address_conflict'
    blocked_orgs = {error['org_id'] for error in errors}
    for row in rows:
        if row['reason'] == 'ready' and row['org_id'] in blocked_orgs:
            row['reason'] = 'organization_error'
        counts[row['org_id']][row['reason']] += 1
    unresolved = sum(record['status'] in ('unknown', 'sending') for record in records.values())
    problems = sum(row['reason'] in ('invalid_contract','invalid_email','noncorporate_email','address_conflict','failed_needs_review') for row in rows)
    return {'run_id': uuid.uuid4().hex, 'started_at': started.isoformat(),
            'started_at_moscow': started.astimezone(ZoneInfo('Europe/Moscow')).isoformat(),
            'welcome_since': cfg.since, 'summary': dict(counts), 'errors': errors,
            'unresolved': unresolved, 'problems': problems, 'rows': rows}


def plan_file(cfg, plan):
    path = cfg.output / ('plan-' + plan['run_id'] + '.json')
    atomic_write(path, json.dumps(plan, ensure_ascii=False, indent=2) + '\n')
    return path


def summary(plan, logger):
    logger.info('run=%s started=%s since=%s', plan['run_id'], plan['started_at_moscow'], plan['welcome_since'])
    for org, counts in plan['summary'].items():
        logger.info('org=%s counts=%s', org, json.dumps(counts, ensure_ascii=False))
    for error in plan['errors']:
        logger.error('org=%s reason=%s', error['org_id'], error['reason'])
    logger.info('unknown=%s problems=%s', plan['unresolved'], plan['problems'])


def execute_run(cfg, send=False, directory=None, send_fn=deliver, sleep=time.sleep):
    cfg.require_directory()
    template = load_template(cfg.template)
    if send:
        cfg.require_smtp()
    logger = logging.getLogger('welcome')
    with locked(cfg.state):
        store = None
        try:
            if cfg.state.exists():
                store = State(cfg.state, readonly=not send)
            elif send or Path(str(cfg.state) + '.initialized').exists():
                raise ConfigError('Рабочий журнал отсутствует. Восстановите его или явно выполните init-state для нового проекта.')
            if store and send:
                store.recover()
            records = store.records() if store else {}
            boundaries = store.boundaries() if store else {org: cfg.since for org in cfg.orgs}
            plan = make_plan(cfg, directory or Directory(cfg), records, boundaries, utcnow())
            ready = [row for row in plan['rows'] if row['reason'] == 'ready']
            plan['send_limit'] = cfg.max_run
            plan['selected_count'] = min(len(ready), cfg.max_run)
            plan['deferred_by_limit'] = max(0, len(ready) - cfg.max_run)
            output = plan_file(cfg, plan)
            summary(plan, logger)
            logger.info('План: %s; selected=%s deferred=%s', output, plan['selected_count'], plan['deferred_by_limit'])
            result = 1 if plan['errors'] or plan['problems'] or plan['unresolved'] else 0
            if not send:
                logger.info('DRY-RUN: SMTP не вызывался; рабочая история не изменена.')
                return result
            store.queue(ready)
            selected = ready[:cfg.max_run]
            for i in range(0, len(selected), cfg.batch):
                batch = selected[i:i + cfg.batch]
                msg = prepare(template, cfg)
                attempt = store.begin(batch, str(msg['Message-ID']))
                outcomes, halt = send_fn(cfg, msg, [row['email'] for row in batch])
                retry_at = (utcnow() + timedelta(seconds=cfg.retry_seconds)).isoformat()
                store.finish(batch, outcomes, retry_at)
                outcome_counts = Counter(value[0] for value in outcomes.values())
                logger.info('run=%s attempt=%s outcomes=%s', plan['run_id'], attempt, dict(outcome_counts))
                for org in dict.fromkeys(row['org_id'] for row in batch):
                    org_outcomes = Counter(outcomes[row['email']][0] for row in batch if row['org_id'] == org)
                    logger.info('run=%s org=%s attempt=%s outcomes=%s', plan['run_id'], org, attempt, dict(org_outcomes))
                if any(value[0] != 'accepted' for value in outcomes.values()):
                    result = 1
                if halt:
                    logger.error('SMTP-сеанс остановлен; оставшаяся очередь сохранена.')
                    break
                if i + cfg.batch < len(selected):
                    sleep(cfg.pause)
            return result
        finally:
            if store:
                try:
                    if send:
                        # Export failure must not roll back accepted records.
                        store.backup(cfg.state.with_name(cfg.state.name + '.backup'))
                        store.export(cfg.output / 'sent.csv')
                finally:
                    store.close()


def configure_state(cfg, apply=False, directory=None):
    cfg.require_directory()
    with locked(cfg.state):
        store = State(cfg.state, readonly=not apply)
        try:
            before = store.boundaries()
            plan = make_plan(cfg, directory or Directory(cfg), store.records(), before, utcnow(), allow_boundary_change=True)
            plan['boundary_changes'] = {org: {'old': before.get(org), 'new': cfg.since} for org in cfg.orgs if before.get(org) != cfg.since}
            path = plan_file(cfg, plan)
            summary(plan, logging.getLogger('welcome'))
            print('План изменения границ:', path)
            print(json.dumps(plan['boundary_changes'], ensure_ascii=False, indent=2))
            if plan['errors'] or plan['problems']:
                return 1
            if apply:
                store.backup(cfg.state.with_name(cfg.state.name + '.before-config.backup'))
                store.configure(cfg.orgs, cfg.since)
                print('Границы сохранены. Письма не отправлялись.')
            else:
                print('Это предварительный просмотр. Для сохранения: configure-state --apply')
            return 0
        finally:
            store.close()


def setup_logs(cfg):
    private_dir(cfg.logs)
    path = cfg.logs / 'welcome.log'
    fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
    os.close(fd)
    logger = logging.getLogger('welcome')
    logger.setLevel(logging.INFO)
    for old_handler in logger.handlers:
        old_handler.close()
    logger.handlers.clear()
    formatter = logging.Formatter('%(asctime)sZ %(levelname)s %(message)s')
    formatter.converter = time.gmtime
    for handler in (logging.FileHandler(path, encoding='utf-8'), logging.StreamHandler()):
        handler.setFormatter(formatter)
        logger.addHandler(handler)


def parser():
    p = argparse.ArgumentParser(description='Приветственные письма Яндекс 360. Запуск вручную; по умолчанию без отправки.')
    p.add_argument('--env-file', type=Path, default=ROOT / '.env', help='UTF-8 .env; переменные процесса имеют приоритет')
    sub = p.add_subparsers(dest='command', required=True)
    run = sub.add_parser('run', help='Получить план; --send включает SMTP')
    mode = run.add_mutually_exclusive_group()
    mode.add_argument('--dry-run', action='store_true')
    mode.add_argument('--send', action='store_true')
    sub.add_parser('init-state', help='Явно создать новый журнал; не отправляет письма')
    config = sub.add_parser('configure-state', help='Предпросмотр изменения границы/добавления организаций')
    config.add_argument('--apply', action='store_true')
    test = sub.add_parser('test-send', help='Одно тестовое письмо; каталог и рабочая история не используются')
    test.add_argument('--to', required=True)
    sub.add_parser('check-config', help='Проверить настройки и .eml локально, без сети')
    sub.add_parser('status', help='Сводка сохранённой истории')
    sub.add_parser('export', help='Восстановить CSV из журнала без SMTP')
    resolve = sub.add_parser('resolve', help='Явное решение после ручной проверки failed/unknown')
    resolve.add_argument('--org', required=True)
    resolve.add_argument('--user', required=True)
    resolve.add_argument('--action', choices=('accepted','retry'), required=True)
    resolve.add_argument('--note', required=True, help='Причина решения; не вводите секреты')
    return p


def main(argv=None):
    # Redirected Windows output may otherwise use cp1252 and fail on Russian text.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='backslashreplace')
    os.umask(0o077)
    args = parser().parse_args(argv)
    try:
        cfg = Config.load(args.env_file)
        setup_logs(cfg)
        if args.command == 'run':
            return execute_run(cfg, args.send)
        if args.command == 'check-config':
            cfg.require_directory()
            cfg.require_smtp()
            load_template(cfg.template)
            print('Конфигурация и MIME-шаблон корректны. Доступ API/SMTP этой командой не проверяется.')
            return 0
        if args.command == 'test-send':
            cfg.require_smtp()
            target = address(args.to)
            msg = prepare(load_template(cfg.template), cfg)
            outcomes, _ = deliver(cfg, msg, [target])
            status, code, _ = outcomes[target]
            print(f'Тест: {status}; код={code}. Рабочая история не изменена.')
            return 0 if status == 'accepted' else 1
        if args.command == 'configure-state':
            return configure_state(cfg, args.apply)
        with locked(cfg.state):
            if args.command == 'init-state':
                if not cfg.orgs or not cfg.since or not cfg.domains:
                    raise ConfigError('Для инициализации нужны ORG_IDS, WELCOME_SINCE, CORPORATE_DOMAINS.')
                State.initialize(cfg.state, cfg.orgs, cfg.since)
                print('Создан пустой журнал с заданной границей. Пользователи не помечены отправленными.')
                return 0
            store = State(cfg.state, readonly=args.command in ('status','export'))
            try:
                if args.command == 'status':
                    counts = Counter(row['status'] for row in store.records().values())
                    print(json.dumps({'states': dict(counts), 'boundaries': store.boundaries()}, ensure_ascii=False, indent=2))
                    return 1 if counts['unknown'] or counts['sending'] else 0
                if args.command == 'resolve':
                    if not args.note.strip():
                        raise ConfigError('Укажите причину ручного решения.')
                    store.recover()
                    store.resolve(args.org, args.user, args.action, args.note)
                    store.backup(cfg.state.with_name(cfg.state.name + '.backup'))
                store.export(cfg.output / 'sent.csv')
                print('CSV-архив обновлён. Письма не отправлялись.')
                return 0
            finally:
                store.close()
    except ZoneInfoNotFoundError:
        print('Нет базы часовых поясов. Установите зависимости: python -m pip install -r requirements.txt')
        return 2
    except ConfigError as error:
        print('Ошибка конфигурации:', error)
        return 2
    except (OSError, sqlite3.Error, ValueError):
        # Do not log raw exceptions: they may contain SMTP text, payloads or credentials.
        print('Ошибка локального файла, состояния или данных. Историю не удаляйте; проверьте пути и права доступа.')
        return 1
    except KeyboardInterrupt:
        print('Запуск прерван. Незавершённая попытка будет считаться unknown, без автоматического повтора.')
        return 130
    finally:
        logger = logging.getLogger('welcome')
        for handler in logger.handlers:
            handler.close()
        logger.handlers.clear()
