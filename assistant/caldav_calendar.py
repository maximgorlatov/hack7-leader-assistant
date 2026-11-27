from __future__ import annotations

import xml.etree.ElementTree as ET
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from urllib.parse import urljoin, urlsplit

import httpx

from .delivery import ADDRESS, artifact_id
from .morning import parse_calendar

DAV = '{DAV:}'
CAL = '{urn:ietf:params:xml:ns:caldav}'
NS = 'xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"'
UTC_FORMAT = '%Y%m%dT%H%M%SZ'


class CalendarError(ValueError):
    pass


@dataclass(frozen=True)
class CalDAVCalendar:
    url: str
    user: str
    password: str = field(repr=False)

    @classmethod
    def from_config(cls, config: dict) -> CalDAVCalendar:
        user = config.get('ASSISTANT_CALDAV_USER') or ''
        password = config.get('ASSISTANT_CALDAV_PASSWORD') or ''
        url = config.get('ASSISTANT_CALDAV_URL') or 'https://caldav.yandex.ru/'
        endpoint = urlsplit(url)
        if not ADDRESS.fullmatch(user) or not password or (
            endpoint.scheme != 'https' or not endpoint.hostname or endpoint.username
            or endpoint.password or endpoint.query or endpoint.fragment
        ):
            raise CalendarError('Укажите HTTPS-адрес, email пользователя и пароль приложения CalDAV.')
        return cls(url, user, password)

    def _url(self, href: str, base: str) -> str:
        url = urljoin(base, href)
        target, origin = urlsplit(url), urlsplit(self.url)
        if (target.scheme, target.hostname, target.port or 443) != (
            origin.scheme, origin.hostname, origin.port or 443
        ) or target.username or target.password:
            raise CalendarError('CalDAV вернул адрес на другом сервере.')
        return url

    @contextmanager
    def _connection(self):
        try:
            with httpx.Client(auth=(self.user, self.password), timeout=10, follow_redirects=False) as client:
                yield client
        except (httpx.HTTPError, ET.ParseError) as exc:
            raise CalendarError('Не удалось выполнить операцию CalDAV.') from exc

    def _request(self, client, method, url, data=None, **headers):
        for _ in range(5):
            response = client.request(method, url, content=data, headers=headers)
            if response.status_code in (301, 302, 307, 308) and 'location' in response.headers:
                url = self._url(response.headers['location'], url)
            else:
                return response
        raise CalendarError('Слишком много перенаправлений CalDAV.')

    @staticmethod
    def _properties(xml):
        for entry in xml.findall(f'{DAV}response'):
            href = entry.findtext(f'{DAV}href')
            for group in entry.findall(f'{DAV}propstat'):
                status = (group.findtext(f'{DAV}status') or '').split()
                if href and len(status) > 1 and status[1] == '200' and (prop := group.find(f'{DAV}prop')) is not None:
                    yield href, prop

    def _propfind(self, client, url: str, depth: int, properties: str):
        query = f'<d:propfind {NS}><d:prop>{properties}</d:prop></d:propfind>'
        response = self._request(client, 'PROPFIND', url, query, Depth=str(depth),
                                 **{'Content-Type': 'application/xml; charset=utf-8'})
        response.raise_for_status()
        return tuple((self._url(href, str(response.url)), prop)
                     for href, prop in self._properties(ET.fromstring(response.content)))

    def _collections(self, client) -> tuple[str, ...]:
        items = self._propfind(client, self.url, 0,
                               '<d:resourcetype/><d:current-user-principal/><c:calendar-home-set/>')
        for href, prop in items:
            if prop.find(f'{DAV}resourcetype/{CAL}calendar') is not None:
                return (href.rstrip('/') + '/',)
        home = next((self._url(path, href) for href, prop in items
                     if (path := prop.findtext(f'{CAL}calendar-home-set/{DAV}href'))), '')
        if not home:
            principal = next((self._url(path, href) for href, prop in items
                              if (path := prop.findtext(f'{DAV}current-user-principal/{DAV}href'))), self.url)
            for href, prop in self._propfind(client, principal, 0, '<c:calendar-home-set/>'):
                if path := prop.findtext(f'{CAL}calendar-home-set/{DAV}href'):
                    home = self._url(path, href)
                    break
        if not home:
            raise CalendarError('CalDAV не вернул коллекцию календарей.')
        items = self._propfind(client, home, 1, '<d:resourcetype/><c:supported-calendar-component-set/>')
        collections = tuple(dict.fromkeys(href.rstrip('/') + '/' for href, prop in items
                            if prop.find(f'{DAV}resourcetype/{CAL}calendar') is not None
                            and (prop.find(f'{CAL}supported-calendar-component-set') is None or any(
                                component.get('name') == 'VEVENT'
                                for component in prop.findall(f'{CAL}supported-calendar-component-set/{CAL}comp')
                            ))))
        if not collections:
            raise CalendarError('CalDAV не вернул календарь событий.')
        return collections

    def events(self, start: datetime, end: datetime, timezone):
        lower, upper = (value.astimezone(UTC).strftime(UTC_FORMAT) for value in (start, end))
        report = (
            f'<c:calendar-query {NS}><d:prop><c:calendar-data><c:expand start="{lower}" end="{upper}"/>'
            '</c:calendar-data></d:prop><c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT">'
            f'<c:time-range start="{lower}" end="{upper}"/></c:comp-filter></c:comp-filter></c:filter></c:calendar-query>'
        )
        events = {}
        with self._connection() as client:
            for url in self._collections(client):
                response = self._request(client, 'REPORT', url, report, Depth='1',
                                         **{'Content-Type': 'application/xml; charset=utf-8'})
                response.raise_for_status()
                for _, prop in self._properties(ET.fromstring(response.content)):
                    if raw := prop.findtext(f'{CAL}calendar-data'):
                        for event in parse_calendar(raw, timezone):
                            if start <= event.start < end or event.start < start < event.end:
                                events[event] = None
        return tuple(sorted(events, key=lambda event: event.start))

    def flush(self, db) -> None:
        rows = db.execute("SELECT key, content FROM artifacts WHERE kind IN ('followup', 'protected') AND folder='calendar' "
                          'AND key NOT IN (SELECT artifact FROM caldav_deliveries) ORDER BY rowid').fetchall()
        if not rows:
            return
        with self._connection() as client:
            calendar = self._collections(client)[0]
            for key, content in rows:
                uid = artifact_id(key)
                url = self._url(f'{uid}.ics', calendar)
                # The local artifact is also used by the offline plan.
                payload = content.replace(b'\r\nEND:VEVENT', f'\r\nORGANIZER:mailto:{self.user}\r\nEND:VEVENT'.encode())
                response = self._request(client, 'PUT', url, payload,
                                         **{'Content-Type': 'text/calendar; charset=utf-8', 'If-None-Match': '*'})
                if response.status_code == 412:
                    response = self._request(client, 'GET', url)
                    response.raise_for_status()
                    if f'UID:{uid}@calendar.invalid' not in response.text.splitlines():
                        raise CalendarError('На месте новой встречи уже находится другое событие.')
                else:
                    response.raise_for_status()
                with db:
                    db.execute('INSERT OR IGNORE INTO caldav_deliveries VALUES (?)', (key,))
