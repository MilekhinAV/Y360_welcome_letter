"""Template preservation and SMTP outcomes without exposing server text."""
from copy import deepcopy
from email import policy
from email.parser import BytesParser
from email.utils import format_datetime, formataddr, make_msgid
import smtplib
import ssl
from .config import ConfigError, utcnow


def load_template(path):
    try:
        msg = BytesParser(policy=policy.SMTP).parsebytes(path.read_bytes())
    except (OSError, ValueError):
        raise ConfigError('Не удалось прочитать .eml-шаблон.') from None
    if not msg.get('Subject') or len(msg.get_all('Subject', [])) != 1:
        raise ConfigError('В шаблоне должна быть одна непустая тема.')
    if any(part.defects for part in msg.walk()):
        raise ConfigError('Некорректная MIME-структура шаблона.')
    types = {part.get_content_type() for part in msg.walk()}
    if not {'text/plain', 'text/html'} <= types:
        raise ConfigError('В шаблоне нужны text/plain и text/html.')
    return msg


def prepare(template, cfg):
    msg = deepcopy(template)
    for key in list(msg.keys()):
        if key.lower() in ('from','sender','to','cc','bcc','date','message-id','return-path','received','delivered-to',
                           'dkim-signature','authentication-results') or key.lower().startswith(('resent-', 'arc-')):
            del msg[key]
    msg['From'] = formataddr((cfg.sender_name, cfg.sender))
    msg['To'] = 'undisclosed-recipients:;'
    msg['Date'] = format_datetime(utcnow())
    msg['Message-ID'] = make_msgid(domain=cfg.sender.rsplit('@', 1)[1])
    return msg


def quota(code, reply):
    text = reply.decode('utf-8', errors='ignore').lower() if isinstance(reply, bytes) else str(reply).lower()
    return code in (421, 452, 454) or any(x in text for x in ('quota', 'rate limit', 'too many', 'sending limit', 'лимит'))


def deliver(cfg, msg, recipients, factory=None):
    """Return ({email: (state, safe_code, retryable)}, halt).

    Never infer acceptance from QUIT. Network loss after DATA starts is unknown.
    Rejected RCPT addresses remain known failures, even if DATA is interrupted.
    """
    factory = factory or smtplib.SMTP_SSL
    outcomes, accepted = {}, []
    smtp = None
    in_data = False
    try:
        smtp = factory(cfg.smtp_host, cfg.smtp_port, timeout=cfg.timeout, context=ssl.create_default_context())
        smtp.ehlo_or_helo_if_needed()
        smtp.login(cfg.smtp_user, cfg.smtp_password)
        code, reply = smtp.mail(cfg.sender)
        if code != 250:
            return {r: ('failed', code, 400 <= code < 500) for r in recipients}, True
        for index, recipient in enumerate(recipients):
            code, reply = smtp.rcpt(recipient)
            if code in (250, 251, 252):
                accepted.append(recipient)
            else:
                outcomes[recipient] = ('failed', code, 400 <= code < 500)
                if quota(code, reply):
                    for other in recipients:
                        outcomes.setdefault(other, ('failed', 'session_stopped', True))
                    return outcomes, True
        if not accepted:
            return outcomes, False
        payload = msg.as_bytes(policy=policy.SMTP)
        in_data = True
        code, reply = smtp.data(payload)
        # An explicit DATA rejection is known non-acceptance, including SMTPDataError below.
        if code == 250:
            outcomes.update({r: ('accepted', code, False) for r in accepted})
            return outcomes, False
        outcomes.update({r: ('failed', code, 400 <= code < 500) for r in accepted})
        return outcomes, True
    except smtplib.SMTPDataError as error:
        outcomes.update({r: ('failed', error.smtp_code, 400 <= error.smtp_code < 500) for r in accepted})
        return outcomes, True
    except smtplib.SMTPAuthenticationError as error:
        return {r: ('failed', 'auth_' + str(error.smtp_code), False) for r in recipients}, True
    except (smtplib.SMTPException, OSError, TimeoutError):
        for recipient in recipients:
            outcomes.setdefault(recipient, ('unknown', 'data_connection_lost', False) if in_data else ('failed', 'connection_lost_before_data', True))
        return outcomes, True
    finally:
        if smtp is not None:
            # close() avoids QUIT failures changing a confirmed DATA outcome.
            try:
                smtp.close()
            except OSError:
                pass
