from __future__ import annotations

import argparse
import json
import re
import sqlite3
import struct
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path
from textwrap import wrap

from .dates import moscow_today
from .embeddings import EmbeddingError, Embeddings, HashEmbeddings, LocalEmbeddings, validate_vectors
from .models import DEFAULT_PROFILE, Organization, normalize, read_inbox
from .profile import Profile, load_profile
from .tasks import TaskRecord, read_tasks


@dataclass(frozen=True)
class Source:
    file: str
    kind: str
    meeting: str | None
    date: str | None
    locator: str
    fragment: str


@dataclass(frozen=True)
class SearchHit:
    score: float
    source: Source


@dataclass(frozen=True)
class PrepQuestion:
    kind: str
    question: str
    source: Source


@dataclass(frozen=True)
class BriefTask:
    id: str
    title: str
    due: date | None
    status: str
    origin: str
    source: Source


@dataclass(frozen=True)
class Brief:
    person: str
    as_of: date
    tasks: tuple[BriefTask, ...]
    overdue: tuple[BriefTask, ...]
    protocol_mentions: tuple[Source, ...]
    email_mentions: tuple[Source, ...]


@dataclass(frozen=True)
class _Fragment:
    source: Source
    section: str = ''
    question_kind: str = ''
    owner: str = ''
    status: str = ''
    origin: str = ''

    def embedding_text(self) -> str:
        context = ' — '.join(part for part in (self.source.meeting, self.section) if part)
        return f'{context}\n{self.source.fragment}' if context else self.source.fragment


SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_profiles (
    profile_id TEXT PRIMARY KEY, provider TEXT NOT NULL, dimension INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_fragments (
    profile_id TEXT NOT NULL, seq INTEGER NOT NULL,
    file TEXT NOT NULL, kind TEXT NOT NULL, meeting TEXT, date TEXT,
    locator TEXT NOT NULL, fragment TEXT NOT NULL, question_kind TEXT NOT NULL,
    owner TEXT NOT NULL, status TEXT NOT NULL, origin TEXT NOT NULL, vector BLOB NOT NULL,
    PRIMARY KEY (profile_id, seq)
);
CREATE TABLE IF NOT EXISTS memory_people (
    profile_id TEXT NOT NULL, id TEXT NOT NULL, name TEXT NOT NULL,
    PRIMARY KEY (profile_id, id)
);
"""

SOURCE_FIELDS = tuple(Source.__dataclass_fields__)
FRAGMENT_COLUMNS = 'file, kind, meeting, date, locator, fragment'
DATE_PREFIX = re.compile(r'^\s*(\d{2})-(\d{2})\s+')
BULLET = re.compile(r'^\s*(?:>\s*)*(?:[-*+]\s+|\d+[.)]\s+|(?=\[[ xX✓]\]))(.*)$')
CHECKBOX = re.compile(r'^\[([ xX✓])\]\s*(.*)$')
OPEN_SECTION = re.compile(r'нереш|открыт|риски|предложени.*\bии\b')
TASK_SECTION = re.compile(r'поручени|дальнейш|^следующие шаги$|план действ')
_PLACEHOLDER = re.compile(r'^\[(?:встав|укаж|добав|опишите|дополн)', re.I)
_LINE_LIMIT = 1100
_BATCH_SIZE = 32


def _source(row: sqlite3.Row) -> Source:
    return Source(**{field: row[field] for field in SOURCE_FIELDS})


def _profile_id(profile: Profile | str) -> str:
    value = profile if isinstance(profile, str) else profile.id
    if not value.strip():
        raise ValueError('Нужен идентификатор профиля')
    return value


def meeting_date(summary: list[str], name: str, year: int | None) -> str | None:
    explicit = re.search(r'(?:Дата(?: встречи)?\s*:\s*\**\s*)(\d{4}-\d{2}-\d{2})',
                         '\n'.join(summary[:12]), re.I)
    if explicit:
        return date.fromisoformat(explicit[1]).isoformat()
    prefix = DATE_PREFIX.match(name)
    if prefix and year is not None:
        return date(year, int(prefix[1]), int(prefix[2])).isoformat()
    return None


def _question_kind(line: str, section: str) -> str:
    bullet = BULLET.match(line)
    if not bullet:
        return ''
    text = bullet[1].strip()
    check = CHECKBOX.match(text)
    if check:
        if check[1] != ' ' or not check[2]:
            return ''
        text = check[2]
    if _PLACEHOLDER.match(text):
        return ''
    if OPEN_SECTION.search(normalize(section)) or normalize(text).startswith('открытый вопрос'):
        return 'open'
    if check or TASK_SECTION.search(normalize(section)):
        return 'task'
    return ''


def _summary_fragments(path: Path, lines: list[str], title: str, day: str | None) -> Iterator[_Fragment]:
    heading = ''
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        if line.startswith('#'):
            heading = line.lstrip('# ').strip(' *')
            continue
        if line.strip() == title:
            continue
        source = Source(str(path), 'summary', title, day, f'L{number}', line.strip())
        yield _Fragment(source, heading, _question_kind(line, heading))


def protocol_sources(file: str, body: str, day: str) -> tuple[Source, ...]:
    lines = body.splitlines()
    title = next((line.lstrip('# ').strip() for line in lines if line.strip()), file)
    return tuple(fragment.source for fragment in _summary_fragments(Path(file), lines, title, day))


def _transcript_fragments(path: Path, title: str, day: str | None) -> Iterator[_Fragment]:
    chunk = []
    start = end = 0
    length = 0
    for number, line in enumerate(path.read_text(encoding='utf-8-sig').splitlines(), start=1):
        for part in wrap(line, width=_LINE_LIMIT, break_on_hyphens=False):
            if chunk and length + len(part) > _LINE_LIMIT:
                yield _Fragment(Source(str(path), 'transcript', title, day, f'L{start}-L{end}', '\n'.join(chunk)))
                chunk, length = [], 0
            if not chunk:
                start = number
            chunk.append(part)
            length += len(part) + 1
            end = number
    if chunk:
        yield _Fragment(Source(str(path), 'transcript', title, day, f'L{start}-L{end}', '\n'.join(chunk)))


def _protocols(root: Path, year: int | None) -> Iterator[_Fragment]:
    if not root.is_dir():
        raise FileNotFoundError(root)
    meetings = {}
    for path in sorted(root.rglob('*.txt')):
        for suffix, kind in (('-Summary.txt', 'summary'), ('-transcript.txt', 'transcript')):
            if path.name.casefold().endswith(suffix.casefold()):
                base = path.with_name(path.name[:-len(suffix)])
                meetings.setdefault(base, {})[kind] = path

    for base, files in meetings.items():
        summary = files.get('summary')
        lines = summary.read_text(encoding='utf-8-sig').splitlines() if summary else []
        title = next((line.lstrip('# ').strip() for line in lines if line.strip()), base.name)
        day = meeting_date(lines, base.name, year)
        if summary is not None:
            yield from _summary_fragments(summary, lines, title, day)
        if 'transcript' in files:
            yield from _transcript_fragments(files['transcript'], title, day)


def _fragments(dataset: Path, protocols: Path, year: int | None) -> Iterator[_Fragment]:
    yield from _protocols(protocols, year)
    inbox = dataset / 'inbox.csv'
    for email in read_inbox(inbox) if inbox.is_file() else ():
        text = f'{email.subject}\nОт: {email.from_name} <{email.from_email}>\nКому: {email.to}\n{email.body}'
        yield _Fragment(Source(str(inbox), 'email', None, email.received.isoformat(), email.id, text.strip()))

    tasks = dataset / 'tasks.csv'
    for task in read_tasks(tasks) if tasks.is_file() else ():
        due = task.due.isoformat() if task.due is not None else None
        text = f'{task.title}\nИсполнитель: {task.owner}\nСрок: {due or "не указан"}\nСтатус: {task.status}'
        yield _Fragment(Source(str(tasks), 'task', None, due, task.id, text),
                        owner=task.owner, status=task.status, origin=task.origin)


def _title_key(text: str) -> str:
    text = DATE_PREFIX.sub('', normalize(text))
    return ' '.join(re.findall(r'[^\W_]+', text))


class Memory:
    def __init__(self, database: str | Path, embeddings: Embeddings) -> None:
        self._db = sqlite3.connect(database)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)
        self.embeddings = embeddings

    def __enter__(self) -> Memory:
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self._db.close()

    def for_profile(self, profile: Profile | str) -> ProfileMemory:
        return ProfileMemory(self, _profile_id(profile))

    def indexed(self, profile: Profile | str) -> bool:
        return self._db.execute('SELECT 1 FROM memory_profiles WHERE profile_id=?',
                                (_profile_id(profile),)).fetchone() is not None

    @contextmanager
    def _snapshot(self) -> Iterator[None]:
        with self._db:
            self._db.execute('BEGIN')
            yield

    def _vectors(self, fragments: list[_Fragment]) -> list[tuple[float, ...]]:
        vectors = []
        for offset in range(0, len(fragments), _BATCH_SIZE):
            batch = [fragment.embedding_text() for fragment in fragments[offset:offset + _BATCH_SIZE]]
            vectors.extend(validate_vectors(self.embeddings.embed(batch, 'doc'), len(batch)))
        if vectors and any(len(row) != len(vectors[0]) for row in vectors):
            raise EmbeddingError('Размерность эмбеддингов изменилась при индексации')
        return vectors

    def index_recording(self, profile: Profile | str, path: Path, title: str, day: str) -> None:
        profile_id = _profile_id(profile)
        fragments = list(_transcript_fragments(path, title, day))
        vectors = self._vectors(fragments)
        if not vectors:
            return
        dimension = len(vectors[0])
        pack = struct.Struct(f'<{dimension}f').pack
        with self._db:
            self._db.execute('BEGIN IMMEDIATE')
            config = self._db.execute('SELECT provider, dimension FROM memory_profiles WHERE profile_id=?',
                                      (profile_id,)).fetchone()
            if config and config['dimension'] and tuple(config) != (self.embeddings.name, dimension):
                raise EmbeddingError('Провайдер или размерность записи отличаются от индекса')
            self._db.execute('INSERT OR REPLACE INTO memory_profiles VALUES (?, ?, ?)',
                             (profile_id, self.embeddings.name, dimension))
            self._db.execute('DELETE FROM memory_fragments WHERE profile_id=? AND file=? AND seq<0',
                             (profile_id, str(path)))
            first = self._db.execute('SELECT min(seq) FROM memory_fragments WHERE profile_id=?',
                                     (profile_id,)).fetchone()[0]
            start = min(first or 0, 0) - len(fragments)
            self._db.executemany(
                'INSERT INTO memory_fragments VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                ((profile_id, seq, *asdict(fragment.source).values(), '', '', '', '', pack(*vector))
                 for seq, (fragment, vector) in enumerate(zip(fragments, vectors, strict=True), start)),
            )

    def remove_recording(self, profile: Profile | str, path: Path) -> None:
        with self._db:
            self._db.execute('DELETE FROM memory_fragments WHERE profile_id=? AND file=? AND seq<0',
                             (_profile_id(profile), str(path)))

    def index(self, profile: Profile | str, dataset: str | Path, protocols: str | Path,
              *, protocol_year: int | None = None) -> dict[str, int]:
        profile_id = _profile_id(profile)
        dataset = Path(dataset).resolve()
        source = dataset / 'org_structure.csv'
        organization = Organization.load(source) if source.is_file() else Organization(())
        fragments = list(_fragments(dataset, Path(protocols).resolve(), protocol_year))
        vectors = self._vectors(fragments)
        dimension = len(vectors[0]) if vectors else 0
        vector_format = struct.Struct(f'<{dimension}f')
        rows = []
        counts = dict.fromkeys(('summary', 'transcript', 'email', 'task'), 0)
        for seq, (fragment, vector) in enumerate(zip(fragments, vectors, strict=True)):
            source = fragment.source
            counts[source.kind] += 1
            rows.append((profile_id, seq, source.file, source.kind, source.meeting, source.date,
                         source.locator, source.fragment, fragment.question_kind, fragment.owner,
                         fragment.status, fragment.origin, vector_format.pack(*vector)))

        with self._db:
            self._db.execute('BEGIN IMMEDIATE')
            recordings = self._db.execute(
                'SELECT provider, dimension FROM memory_profiles WHERE profile_id=? AND EXISTS ('
                'SELECT 1 FROM memory_fragments WHERE profile_id=? AND seq<0)', (profile_id, profile_id),
            ).fetchone()
            if recordings:
                if recordings['provider'] != self.embeddings.name or dimension not in (0, recordings['dimension']):
                    raise EmbeddingError('Провайдер или размерность архива отличаются от индекса записей')
                dimension = recordings['dimension']
            self._db.execute('DELETE FROM memory_fragments WHERE profile_id = ? AND seq>=0', (profile_id,))
            self._db.execute('DELETE FROM memory_people WHERE profile_id = ?', (profile_id,))
            self._db.executemany('INSERT INTO memory_fragments VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)', rows)
            self._db.executemany('INSERT INTO memory_people VALUES (?, ?, ?)',
                                 ((profile_id, person.id, person.name) for person in organization.people))
            self._db.execute('INSERT OR REPLACE INTO memory_profiles VALUES (?, ?, ?)',
                             (profile_id, self.embeddings.name, dimension))
        return counts

    def search(self, profile: Profile | str, query: str, k: int = 5, *,
               kinds: tuple[str, ...] = (), extra: tuple[Source, ...] = (),
               recordings_only: bool = False) -> list[SearchHit]:
        profile_id = _profile_id(profile)
        if k < 0:
            raise ValueError('k должно быть неотрицательным')
        if k == 0 or not query.strip():
            return []
        with self._snapshot():
            config = self._db.execute('SELECT provider, dimension FROM memory_profiles WHERE profile_id = ?',
                                      (profile_id,)).fetchone()
            if config and config['dimension'] and config['provider'] != self.embeddings.name:
                raise EmbeddingError('Для этого провайдера нужно переиндексировать профиль')
            rows = self._db.execute('SELECT * FROM memory_fragments WHERE profile_id = ? ORDER BY seq',
                                    (profile_id,)).fetchall()

        rows = [row for row in rows if (not recordings_only or row['seq'] < 0)
                and (not kinds or row['kind'] in kinds)]
        extra = tuple(source for source in extra if not kinds or source.kind in kinds)
        if not rows and not extra:
            return []
        vector, = validate_vectors(self.embeddings.embed([query], 'query'), 1)
        if rows and len(vector) != config['dimension']:
            raise EmbeddingError('Размерность запроса отличается от индекса. Переиндексируйте профиль.')
        if not any(vector):
            return []
        vector_format = struct.Struct(f'<{len(vector)}f')
        candidates = [(_source(row), vector_format.unpack(row['vector'])) for row in rows]
        for offset in range(0, len(extra), _BATCH_SIZE):
            sources = extra[offset:offset + _BATCH_SIZE]
            batch = [_Fragment(source).embedding_text() for source in sources]
            vectors = validate_vectors(self.embeddings.embed(batch, 'doc'), len(batch))
            if any(len(row) != len(vector) for row in vectors):
                raise EmbeddingError('Размерность фрагмента отличается от запроса')
            candidates.extend(zip(sources, vectors, strict=True))
        hits = [SearchHit(sum(a * b for a, b in zip(vector, candidate, strict=True)), source)
                for source, candidate in candidates]
        title_query = f' {_title_key(query)} '
        recording_files = {row['file'] for row in rows if row['seq'] < 0}

        def rank(hit: SearchHit) -> tuple[bool, float]:
            title = _title_key(hit.source.meeting or '')
            named_recording = hit.source.file in recording_files and bool(title) and f' {title} ' in title_query
            return named_recording, hit.score

        return sorted(hits, key=rank, reverse=True)[:k]


@dataclass(frozen=True)
class ProfileMemory:
    memory: Memory
    profile_id: str

    def prep_questions(self, meeting_title: str, *, before: date | None = None) -> list[PrepQuestion]:
        key = _title_key(meeting_title)
        if not key:
            return []
        rows = self.memory._db.execute(
            f"SELECT {FRAGMENT_COLUMNS}, question_kind FROM memory_fragments "
            "WHERE profile_id = ? AND kind = 'summary' ORDER BY seq",
            (self.profile_id,)).fetchall()
        cutoff = (before or moscow_today()).isoformat()
        titles = {}
        for row in rows:
            candidate = _title_key(row['meeting'])
            if row['date'] and row['date'] >= cutoff:
                continue
            if f' {key} ' in f' {candidate} ' or set(key.split()) <= set(candidate.split()):
                titles[row['file']] = (candidate == key, row['date'] or '')
        if not titles:
            return []
        previous = max(titles, key=titles.get)
        result = []
        for row in rows:
            kind = row['question_kind']
            if row['file'] != previous or not kind:
                continue
            text = BULLET.match(row['fragment'])[1].strip()
            text = re.sub(r'^\[ \]\s*', '', text).replace('**', '')
            text = ' '.join(text.split())
            prefix = ('Каков статус поручения «' if kind == 'task'
                      else 'Что удалось решить по открытому вопросу «')
            result.append(PrepQuestion(kind, f'{prefix}{text.rstrip(".?!")}»?', _source(row)))
        return result

    def one_on_one_brief(self, person: str, *, today: date | None = None, limit: int = 5) -> Brief:
        if not person.strip() or limit < 0:
            raise ValueError('Нужно имя или id сотрудника и неотрицательный лимит')
        today = today or moscow_today()
        with self.memory._snapshot():
            people = self.memory._db.execute('SELECT id, name FROM memory_people WHERE profile_id = ?',
                                             (self.profile_id,)).fetchall()
            rows = self.memory._db.execute(
                f'SELECT {FRAGMENT_COLUMNS}, owner, status, origin FROM memory_fragments '
                'WHERE profile_id = ? ORDER BY seq',
                (self.profile_id,)).fetchall()
        key = normalize(person)
        match = next((row for row in people if key in (normalize(row['name']), normalize(row['id']))), None)
        name = match['name'] if match else person.strip()
        aliases = [normalize(name)]
        owners = {normalize(name)}
        if match:
            aliases.append(f"{match['id'].casefold()}@company.example")
            owners.add(normalize(match['id']))
        aliases_pattern = '|'.join(map(re.escape, aliases))
        mention = re.compile(rf'(?<![\w@])(?:{aliases_pattern})(?![\w@])')

        tasks = []
        overdue = []
        messages = {}
        protocols = {}
        for row in rows:
            source = _source(row)
            if source.kind == 'task':
                if normalize(row['owner']) not in owners:
                    continue
                title = source.fragment.rpartition('\nИсполнитель: ')[0]
                due = date.fromisoformat(source.date) if source.date else None
                task = TaskRecord(source.locator, title, row['owner'], due,
                                  row['status'], row['origin'])
                item = BriefTask(task.id, title, task.due, task.status, task.origin, source)
                tasks.append(item)
                if task.overdue(today):
                    overdue.append(item)
            elif (not source.date or source.date[:10] <= today.isoformat()) and mention.search(normalize(source.fragment)):
                if source.kind == 'email':
                    key = normalize(source.fragment)
                    if key not in messages or (source.date or '') > (messages[key].date or ''):
                        messages[key] = source
                else:
                    protocols[(source.file, source.locator)] = source

        tasks.sort(key=lambda item: (item.due or date.max, item.id))
        overdue.sort(key=lambda item: (item.due or date.max, item.id))
        protocol_hits = sorted(protocols.values(), key=lambda source: source.date or '', reverse=True)
        mail_hits = sorted(messages.values(), key=lambda source: source.date or '', reverse=True)
        return Brief(name, today, tuple(tasks), tuple(overdue), tuple(protocol_hits[:limit]), tuple(mail_hits[:limit]))


def main() -> int:
    parser = argparse.ArgumentParser(description='Память руководителя в локальном SQLite')
    parser.add_argument('--db', type=Path, default=Path('memory.sqlite'))
    parser.add_argument('--profile', type=Path, default=DEFAULT_PROFILE)
    parser.add_argument('--embeddings', choices=('http', 'hash'), default='http')
    commands = parser.add_subparsers(dest='command', required=True)
    index = commands.add_parser('index', help='Обновить индекс выбранного профиля')
    index.add_argument('--dataset', type=Path, required=True)
    index.add_argument('--protocols', type=Path, required=True)
    index.add_argument('--protocol-year', type=int, help='Год для файлов с префиксом ММ-ДД')
    search = commands.add_parser('search', help='Поиск с источниками')
    search.add_argument('query')
    search.add_argument('-k', type=int, default=5)
    prep = commands.add_parser('prep-questions', help='Вопросы по предыдущему протоколу')
    prep.add_argument('meeting_title')
    prep.add_argument('--before', type=date.fromisoformat)
    brief = commands.add_parser('one-on-one-brief', help='Задачи, просрочки и упоминания сотрудника')
    brief.add_argument('person')
    brief.add_argument('--today', type=date.fromisoformat)
    brief.add_argument('--limit', type=int, default=5)
    args = parser.parse_args()

    try:
        profile = load_profile(args.profile)
        embeddings = HashEmbeddings() if args.embeddings == 'hash' else LocalEmbeddings()
        with Memory(args.db, embeddings) as memory:
            selected = memory.for_profile(profile)
            match args.command:
                case 'index':
                    output = memory.index(profile, args.dataset, args.protocols, protocol_year=args.protocol_year)
                case 'search':
                    output = [asdict(hit) for hit in memory.search(profile, args.query, args.k)]
                case 'prep-questions':
                    output = [asdict(question) for question in selected.prep_questions(args.meeting_title, before=args.before)]
                case 'one-on-one-brief':
                    output = asdict(selected.one_on_one_brief(args.person, today=args.today, limit=args.limit))
    except (OSError, ValueError, EmbeddingError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print(json.dumps(output, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
