from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from contextvars import ContextVar
from decimal import Decimal, InvalidOperation

_CONTEXT = ContextVar('model_usage', default=None)
_SCHEMA = '''
CREATE TABLE IF NOT EXISTS calls (
    id INTEGER PRIMARY KEY, day TEXT NOT NULL, operation TEXT NOT NULL, item TEXT NOT NULL,
    provider TEXT NOT NULL, model TEXT NOT NULL, input_tokens INTEGER, output_tokens INTEGER,
    rub TEXT, total_tokens INTEGER
)
'''


def tariffs(settings: dict) -> dict:
    raw = settings.get('MODEL_TARIFFS_RUB') or '{}'
    try:
        data = json.loads(raw, parse_float=Decimal, parse_int=Decimal)
        if not isinstance(data, dict):
            raise ValueError
        rates = {}
        for model, pair in data.items():
            if not isinstance(pair, list) or len(pair) != 2 or any(
                not isinstance(rate, Decimal) or not rate.is_finite() or rate < 0 for rate in pair
            ):
                raise ValueError
            rates[model] = tuple(pair)
        return rates
    except (ValueError, InvalidOperation) as exc:
        raise ValueError('MODEL_TARIFFS_RUB: JSON с парами [вход, выход] в ₽ за 1 млн токенов.') from exc


@contextmanager
def track(service, operation: str, item: str):
    context = (service.directory / 'model-usage.sqlite3', service.today().isoformat(),
               operation, item, tariffs(service.settings.env()))
    token = _CONTEXT.set(context)
    try:
        yield
    finally:
        _CONTEXT.reset(token)


def _counts(usage: dict) -> tuple[int | None, int | None]:
    for input_key, output_key in (('prompt_tokens', 'completion_tokens'), ('input_tokens', 'output_tokens'),
                                  ('promptTokenCount', 'candidatesTokenCount')):
        if input_key in usage or output_key in usage:
            incoming, outgoing = usage.get(input_key), usage.get(output_key)
            if type(incoming) is int and incoming >= 0 and type(outgoing) is int and outgoing >= 0:
                if input_key == 'input_tokens':
                    incoming += sum(usage.get(key, 0) or 0
                                    for key in ('cache_read_input_tokens', 'cache_creation_input_tokens'))
                if output_key == 'candidatesTokenCount':
                    outgoing += usage.get('thoughtsTokenCount', 0)
                return incoming, outgoing
    return None, None


@contextmanager
def model_call(provider: str, model: str):
    usage = {}
    try:
        yield usage
    finally:
        context = _CONTEXT.get()
        if context is not None:
            path, day, operation, item, rates = context
            incoming, outgoing = _counts(usage)
            rate = rates.get(f'{provider}/{model}', rates.get(provider))
            rub = None
            reported_total = usage.get('total_tokens')
            total = incoming + outgoing if incoming is not None else (
                reported_total if type(reported_total) is int and reported_total >= 0 else None
            )
            if rate is not None:
                if incoming is not None:
                    rub = str((incoming * rate[0] + outgoing * rate[1]) / Decimal(1_000_000))
                elif total is not None and rate[0] == rate[1]:
                    rub = str(total * rate[0] / Decimal(1_000_000))
            with closing(sqlite3.connect(path, timeout=15)) as db, db:
                db.execute(_SCHEMA)
                db.execute('INSERT INTO calls VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                           (day, operation, item, provider, model, incoming, outgoing, rub, total))


def report(path, start, end) -> tuple[dict[str, dict], int, int, int, int, int]:
    if not path.is_file():
        return {}, 0, 0, 0, 0, 0
    groups = {}
    unknown = calls = incoming = outgoing = total = 0
    with closing(sqlite3.connect(path)) as db:
        db.execute(_SCHEMA)
        rows = db.execute('SELECT operation, item, input_tokens, output_tokens, rub, total_tokens '
                          'FROM calls WHERE day BETWEEN ? AND ?', (start.isoformat(), end.isoformat()))
        for operation, item, input_tokens, output_tokens, rub, total_tokens in rows:
            calls += 1
            unknown += rub is None
            incoming += input_tokens or 0
            outgoing += output_tokens or 0
            total += total_tokens or 0
            groups.setdefault(operation, {}).setdefault(item, []).append(rub)
    costs = {}
    for operation, items in groups.items():
        complete = [sum(map(Decimal, rubs)) for rubs in items.values() if all(rub is not None for rub in rubs)]
        costs[operation] = {
            'average': float(sum(complete) / len(complete)) if complete else None,
            'priced': len(complete), 'items': len(items),
        }
    return costs, calls, unknown, incoming, outgoing, total
