#!/usr/bin/env python3
"""Ставит/удаляет события прямо в Google Календаре Максима (без писем-приглашений).

Запуск от jarvis (там токен календаря): sudo -n -u jarvis python3 -I gcal_put.py put|delete|check
stdin: JSON [{"id": "<hex>", "title": "...", "start": iso, "end": iso}] для put, ["<id>", ...] для delete.
"""
import json
import sys
import urllib.error
import urllib.parse
import urllib.request

TOKEN = '/home/jarvis/.google-workspace-mcp/token_calendar.json'
API = 'https://www.googleapis.com/calendar/v3/calendars/primary/events'


def token() -> str:
    with open(TOKEN, encoding='utf-8') as f:
        t = json.load(f)
    data = urllib.parse.urlencode({'client_id': t['client_id'], 'client_secret': t['client_secret'],
                                   'refresh_token': t.get('refresh_token') or '',
                                   'grant_type': 'refresh_token'}).encode()
    with urllib.request.urlopen(t.get('token_uri') or 'https://oauth2.googleapis.com/token', data, timeout=30) as r:
        return json.loads(r.read())['access_token']


def call(tok: str, method: str, url: str, body: dict | None = None) -> dict:
    req = urllib.request.Request(url, json.dumps(body).encode() if body is not None else None,
                                 {'Authorization': f'Bearer {tok}', 'Content-Type': 'application/json'},
                                 method=method)
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read()
    return json.loads(raw) if raw else {}


def main() -> int:
    mode = sys.argv[1]
    tok = token()
    if mode == 'check':
        print(json.dumps(call(tok, 'GET', API + '?maxResults=1').get('summary')))
        return 0
    items = json.load(sys.stdin)
    done = []
    for item in items:
        if mode == 'put':
            body = {'id': item['id'], 'summary': item['title'], 'description': item.get('description', ''),
                    'start': {'dateTime': item['start'], 'timeZone': 'Europe/Moscow'},
                    'end': {'dateTime': item['end'], 'timeZone': 'Europe/Moscow'},
                    'status': 'confirmed',
                    'reminders': {'useDefault': False, 'overrides': [{'method': 'popup', 'minutes': 10}]}}
            try:
                call(tok, 'POST', API, body)
            except urllib.error.HTTPError as e:
                if e.code != 409:
                    raise
                call(tok, 'PUT', f'{API}/{item["id"]}', body)  # уже было (или удалено) — обновить
            done.append(item['id'])
        elif mode == 'delete':
            try:
                call(tok, 'DELETE', f'{API}/{item}')
                done.append(item)
            except urllib.error.HTTPError as e:
                if e.code not in (404, 410):
                    raise
    print(json.dumps(done))
    return 0


if __name__ == '__main__':
    sys.exit(main())
