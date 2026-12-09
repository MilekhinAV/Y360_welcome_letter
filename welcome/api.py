"""Read-only directory v2 client with bounded retries and validated pagination."""
import json
import http.client
import time
import urllib.error
import urllib.parse
import urllib.request
from email.utils import parsedate_to_datetime
from .config import utcnow

API_URL = 'https://cloud-api.yandex.net/v1/directory/organizations/{org_id}/users'


class ApiError(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Never forward OAuth credentials to another endpoint.


def retry_delay(header, attempt):
    if header:
        try:
            delay = float(header)
        except ValueError:
            try:
                delay = (parsedate_to_datetime(header) - utcnow()).total_seconds()
            except (ValueError, TypeError, OverflowError):
                delay = 2 ** attempt
        if delay > 60:
            raise ApiError('API запросил длительную паузу; повторите запуск позднее.')
        return max(0, delay)
    return min(2 ** attempt, 30)


class Directory:
    def __init__(self, config, opener=None, sleep=time.sleep):
        self.cfg = config
        self.opener = opener or urllib.request.build_opener(NoRedirect())
        self.sleep = sleep

    def request(self, org, offset):
        query = urllib.parse.urlencode({'limit': self.cfg.api_limit, 'offset': offset, 'order_by': 'id'})
        request = urllib.request.Request(API_URL.format(org_id=org) + '?' + query,
                                        headers={'Authorization': 'OAuth ' + self.cfg.token, 'Accept': 'application/json'})
        for attempt in range(self.cfg.api_retries):
            try:
                with self.opener.open(request, timeout=self.cfg.timeout) as response:
                    payload = response.read(32 * 1024 * 1024 + 1)
                if len(payload) > 32 * 1024 * 1024:
                    raise ApiError('Слишком большой ответ API.')
                return json.loads(payload)
            except urllib.error.HTTPError as error:
                code, retry_after = error.code, error.headers.get('Retry-After')
                error.close()
                if code not in (429, 500, 502, 503, 504) or attempt + 1 == self.cfg.api_retries:
                    raise ApiError(f'API HTTP {code}') from None
                self.sleep(retry_delay(retry_after, attempt))
            except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException):
                if attempt + 1 == self.cfg.api_retries:
                    raise ApiError('API недоступен: ошибка соединения или тайм-аут.') from None
                self.sleep(retry_delay(None, attempt))
            except (ValueError, UnicodeError):
                raise ApiError('API вернул некорректный JSON.') from None
        raise ApiError('Исчерпаны попытки API.')

    def users(self, org):
        offset, result, pages = 0, {}, set()
        for _ in range(10000):
            data = self.request(org, offset)
            if not isinstance(data, dict) or not isinstance(data.get('items'), list):
                raise ApiError('Неверный контракт API: ожидается items.')
            if any(type(data.get(k)) is not int for k in ('limit', 'offset', 'total')):
                raise ApiError('Неверная пагинация API.')
            if data['offset'] != offset or data['limit'] != self.cfg.api_limit or data['total'] < 0:
                raise ApiError('API вернул неожиданную пагинацию.')
            items = data['items']
            if len(items) > data['limit']:
                raise ApiError('Размер страницы превышает limit.')
            ids = []
            for item in items:
                if not isinstance(item, dict) or type(item.get('id')) not in (int, str):
                    raise ApiError('У записи API отсутствует корректный id.')
                uid = str(item['id'])
                if not uid.isascii() or not uid.isdigit():
                    raise ApiError('Некорректный id пользователя.')
                ids.append(uid)
                if uid in result and result[uid] != item:
                    raise ApiError('Данные пользователя изменились между страницами; повторите чтение.')
                result[uid] = item
            fingerprint = tuple(ids)
            if fingerprint in pages and items:
                raise ApiError('API повторяет страницу.')
            pages.add(fingerprint)
            if not items and offset < data['total']:
                raise ApiError('Пустая страница до конца списка.')
            if offset + len(items) >= data['total']:
                return list(result.values())
            if len(items) != data['limit']:
                raise ApiError('Неполная промежуточная страница API.')
            offset += data['limit']
        raise ApiError('Превышено ограничение страниц API.')
