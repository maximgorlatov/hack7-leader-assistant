from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import date
from difflib import SequenceMatcher

from . import demo_dayplan
from .demo_data import ARCHITECTURE_MEETING, FOLLOWUP_MEETING, demo_protocols
from .protocol_edit import Rule, apply_rules
from .settings import Settings

PROTOCOL_EVENT = 'Черновик протокола готов%'
CORRECTION_EVENT = 'Сохранена правка протокола'


def _event_ids(db: sqlite3.Connection, kind: str, detail: str, items: list[int]) -> dict[int, int]:
    # Both writers append a result and its event in the same transaction. The legacy
    # schema has no foreign key. Matching their order also works with a fixed clock.
    events = [row[0] for row in db.execute(
        'SELECT id FROM events WHERE kind=? AND detail LIKE ? ORDER BY id', (kind, detail)
    )]
    return dict(zip(items, events)) if len(items) == len(events) else {}


def _changed_excerpt(without_rule: str, saved: str) -> str:
    before, after = without_rule.splitlines(), saved.splitlines()
    for tag, _, _, start, stop in SequenceMatcher(a=before, b=after, autojunk=False).get_opcodes():
        if tag == 'delete':
            return '\n'.join(after[max(0, start - 1):start + 1])
        if tag != 'equal':
            return '\n'.join(after[start:stop])
    return ''


class Results:
    def __init__(self, settings: Settings, profile_id: str, replay_day: date | None) -> None:
        self.db_path = settings.state / profile_id / 'assistant.sqlite3'
        self.dataset = settings.dataset
        self.profile_id = profile_id
        self.scenario = settings.demo and profile_id == settings.dataset_profile
        self.replay_day = replay_day if self.scenario else None

    @contextmanager
    def _read(self):
        if not self.db_path.is_file():
            yield None
            return
        with closing(sqlite3.connect(self.db_path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute('BEGIN')
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
            yield db if {'events', 'drafts', 'correction_log'} <= tables else None

    def _corrections(self, db: sqlite3.Connection) -> list[sqlite3.Row]:
        return db.execute(
            "SELECT id, source, rules_json FROM correction_log WHERE profile_id=? AND kind='protocol' ORDER BY id",
            (self.profile_id,),
        ).fetchall()

    def _correction_events(self, db: sqlite3.Connection, corrections: list[sqlite3.Row]) -> dict[int, int]:
        return _event_ids(db, 'correction', CORRECTION_EVENT, [row['id'] for row in corrections])

    def _protocol_events(self, db: sqlite3.Connection) -> dict[int, int]:
        items = [row[0] for row in db.execute('SELECT id FROM drafts ORDER BY id')]
        return _event_ids(db, 'protocol_ready', PROTOCOL_EVENT, items)

    def event_links(self) -> dict[int, str]:
        with self._read() as db:
            if db is None:
                return {}
            protocols = self._protocol_events(db)
            corrections = self._correction_events(db, self._corrections(db))
        base = f'/results/{self.profile_id}'
        return {
            **{event: f'{base}/protocols/{item}' for item, event in protocols.items()},
            **{event: f'{base}/corrections/{item}' for item, event in corrections.items()},
        }

    def _scenario_input(self, draft: sqlite3.Row) -> str | None:
        if not self.scenario or draft['source'] not in (ARCHITECTURE_MEETING, FOLLOWUP_MEETING):
            return None
        try:
            return demo_protocols(self.dataset, date.fromisoformat(draft['meeting_day']))[draft['source']]
        except (OSError, UnicodeError):
            return None

    @staticmethod
    def _active_rules(corrections: list[sqlite3.Row], events: dict[int, int],
                      ready: int) -> dict[Rule, int]:
        # As in Corrections.protocol_rules, the latest rule for a given old text wins.
        rules = {}
        for row in reversed(corrections):
            if events[row['id']] < ready:
                for kind, old, new in json.loads(row['rules_json']):
                    rules.setdefault((kind, old), ((kind, old, new), row['id']))
        return dict(rules.values())

    def _original(self, db: sqlite3.Connection, draft: sqlite3.Row) -> str | None:
        if draft['revision'] == 1:
            return draft['body']
        raw = self._scenario_input(draft)
        ready = self._protocol_events(db).get(draft['id'])
        corrections = self._corrections(db)
        events = self._correction_events(db, corrections)
        if raw is None or ready is None or len(events) != len(corrections):
            return None
        original = apply_rules(raw, list(self._active_rules(corrections, events, ready))).strip()
        body = original
        for row in corrections:
            if row['source'] == str(draft['id']) and events[row['id']] > ready:
                body = apply_rules(body, json.loads(row['rules_json']))
        return original if body == draft['body'] else None

    def protocol(self, item: int) -> dict | None:
        with self._read() as db:
            draft = db.execute('SELECT * FROM drafts WHERE id=?', (item,)).fetchone() if db else None
            if draft is None:
                return None
            original = self._original(db, draft)
        return dict(draft=draft, original=original)

    def correction(self, item: int) -> dict | None:
        with self._read() as db:
            if db is None:
                return None
            corrections = self._corrections(db)
            correction = next((row for row in corrections if row['id'] == item), None)
            if correction is None:
                return None
            events = self._correction_events(db, corrections)
            example = self._application(db, correction, corrections, events) if item in events else None
        return dict(correction=correction, rules=json.loads(correction['rules_json']), example=example)

    def _application(self, db: sqlite3.Connection, correction: sqlite3.Row,
                     corrections: list[sqlite3.Row], events: dict[int, int]) -> dict | None:
        if not self.scenario:
            return None
        draft = db.execute('SELECT * FROM drafts WHERE source=?', (FOLLOWUP_MEETING,)).fetchone()
        if draft is None or str(draft['id']) == correction['source']:
            return None
        ready = self._protocol_events(db).get(draft['id'])
        if ready is None or ready <= events[correction['id']]:
            return None
        raw = self._scenario_input(draft)
        original = self._original(db, draft)
        if raw is None or original is None:
            return None
        active = self._active_rules(corrections, events, ready)
        if apply_rules(raw, list(active)).strip() != original:
            return None
        without = apply_rules(raw, [rule for rule, owner in active.items() if owner != correction['id']]).strip()
        excerpt = _changed_excerpt(without, original)
        return dict(id=draft['id'], title=original.splitlines()[0], excerpt=excerpt) if excerpt else None

    def plan(self) -> dict | None:
        if self.replay_day is None:
            return None
        # demo_dayplan.load() creates a new plan when the file is missing.
        try:
            data = json.loads(demo_dayplan.PATH.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or data.get('day') != self.replay_day.isoformat():
            return None
        items = data.get('items')
        if not isinstance(items, list) or not items or not all(
            isinstance(item, dict) and all(isinstance(item.get(key), str) for key in ('start', 'end', 'title'))
            for item in items
        ):
            return None
        return data
