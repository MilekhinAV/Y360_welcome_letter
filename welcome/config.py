"""Local configuration. No interpolation or shell execution in .env files."""
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
import math
import os
import re

ROOT = Path(__file__).resolve().parents[1]


class ConfigError(Exception):
    pass


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError
        return parsed.astimezone(timezone.utc)
    except (ValueError, TypeError, AttributeError):
        raise ConfigError('Дата должна быть ISO 8601 с часовым поясом.') from None


def utcnow():
    return datetime.now(timezone.utc)


def address(value):
    # Deliberately accept only unambiguous ASCII SMTP mailboxes, not display names.
    if not isinstance(value, str) or not re.fullmatch(
        r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]+@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", value
    ):
        raise ConfigError('Некорректный адрес электронной почты.')
    local, domain = value.rsplit('@', 1)
    if local.startswith('.') or local.endswith('.') or '..' in value or '.' not in domain:
        raise ConfigError('Некорректный адрес электронной почты.')
    if len(value) > 254 or len(local) > 64:
        raise ConfigError('Слишком длинный адрес электронной почты.')
    return local + '@' + domain.lower()


def read_env(path):
    result = {}
    if not path.exists():
        return result
    for number, line in enumerate(path.read_text(encoding='utf-8-sig').splitlines(), 1):
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        if '=' not in line:
            raise ConfigError(f'Некорректная строка .env: {number}')
        key, value = line.split('=', 1)
        key, value = key.strip(), value.strip()
        if not re.fullmatch(r'[A-Z][A-Z0-9_]*', key) or key in result:
            raise ConfigError(f'Некорректное или повторное имя настройки, строка {number}')
        if value[:1] in ('"', "'"):
            if len(value) < 2 or value[-1] != value[0]:
                raise ConfigError(f'Незакрытые кавычки .env: {number}')
            value = value[1:-1]
        result[key] = value
    return result


@dataclass(frozen=True)
class Config:
    orgs: tuple
    since: str
    domains: frozenset
    token: str = field(repr=False)
    smtp_user: str = ''
    smtp_password: str = field(default='', repr=False)
    sender: str = ''
    sender_name: str = 'Служба технической поддержки Example'
    smtp_host: str = 'smtp.yandex.ru'
    smtp_port: int = 465
    state: Path = ROOT / 'data/state.sqlite3'
    template: Path = ROOT / 'templates/welcome.eml'
    output: Path = ROOT / 'data'
    logs: Path = ROOT / 'logs'
    batch: int = 20
    max_run: int = 100
    pause: float = 2
    timeout: float = 30
    api_limit: int = 100
    api_retries: int = 3
    smtp_attempts: int = 3
    retry_seconds: int = 300
    exclude_robots: bool = False
    exclude_emails: frozenset = frozenset()

    @classmethod
    def load(cls, env_file=ROOT / '.env'):
        values = read_env(Path(env_file))
        # Explicit environment overrides file. Only known setting names are read below.
        def get(name, default=''):
            return os.environ.get(name, values.get(name, default)).strip()

        def number(name, default, minimum, integer=True):
            try:
                value = int(get(name, str(default))) if integer else float(get(name, str(default)))
                if not math.isfinite(value) or value < minimum:
                    raise ValueError
                return value
            except ValueError:
                raise ConfigError(f'Некорректная настройка {name}') from None

        def path(name, default):
            p = Path(get(name, default)).expanduser()
            return (ROOT / p).resolve() if not p.is_absolute() else p.resolve()

        orgs = tuple(dict.fromkeys(x.strip() for x in get('ORG_IDS').split(',') if x.strip()))
        if any(not x.isascii() or not x.isdigit() for x in orgs):
            raise ConfigError('ORG_IDS: нужны числовые ID через запятую.')
        domains = frozenset(x.strip().lower() for x in get('CORPORATE_DOMAINS').split(',') if x.strip())
        for domain in domains:
            address('check@' + domain)
        since = get('WELCOME_SINCE')
        if since:
            since = timestamp(since).isoformat()
        token = get('OAUTH_TOKEN')
        if any(ch.isspace() for ch in token):
            raise ConfigError('OAUTH_TOKEN: только токен, без префикса OAuth/Bearer.')
        user = get('SMTP_USER')
        sender = get('SMTP_FROM_EMAIL') or user
        if user:
            address(user)
        if sender:
            address(sender)
        allowed = {address(x.strip()).casefold() for x in get('SMTP_ALLOWED_SENDERS').split(',') if x.strip()}
        if sender and sender.casefold() != user.casefold() and sender.casefold() not in allowed:
            raise ConfigError('SMTP_FROM_EMAIL не входит в SMTP_ALLOWED_SENDERS.')
        name = get('SMTP_FROM_NAME', 'Служба технической поддержки Example')
        if '\r' in name or '\n' in name:
            raise ConfigError('Некорректное имя отправителя.')
        robots = get('EXCLUDE_ROBOTS', 'false').lower()
        if robots not in ('true', 'false'):
            raise ConfigError('EXCLUDE_ROBOTS: true или false.')
        cfg = cls(orgs=orgs, since=since, domains=domains, token=token,
                  smtp_user=user, smtp_password=get('SMTP_PASSWORD'), sender=sender, sender_name=name,
                  state=path('STATE_PATH', 'data/state.sqlite3'), template=path('TEMPLATE_PATH', 'templates/welcome.eml'),
                  output=path('OUTPUT_DIR', 'data'), logs=path('LOG_DIR', 'logs'),
                  batch=number('BCC_BATCH', 20, 1), max_run=number('MAX_RECIPIENTS_PER_RUN', 100, 1),
                  pause=number('BATCH_PAUSE_SECONDS', 2, 0, False), timeout=number('TIMEOUT_SECONDS', 30, 1, False),
                  api_limit=number('API_PAGE_SIZE', 100, 1), api_retries=number('API_ATTEMPTS', 3, 1),
                  smtp_attempts=number('SMTP_MAX_ATTEMPTS', 3, 1), retry_seconds=number('SMTP_RETRY_SECONDS', 300, 1),
                  exclude_robots=robots == 'true',
                  exclude_emails=frozenset(address(x.strip()).casefold() for x in get('EXCLUDE_EMAILS').split(',') if x.strip()))
        return cfg

    def require_directory(self):
        if not self.orgs or not self.since or not self.domains or not self.token:
            raise ConfigError('Заполните ORG_IDS, WELCOME_SINCE, CORPORATE_DOMAINS и OAUTH_TOKEN.')

    def require_smtp(self):
        if not self.smtp_user or not self.smtp_password or not self.sender:
            raise ConfigError('Заполните SMTP_USER, SMTP_PASSWORD и SMTP_FROM_EMAIL.')
