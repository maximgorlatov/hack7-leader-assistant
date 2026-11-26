from __future__ import annotations

import math
import re
from dataclasses import dataclass

from .embeddings import EmbeddingError, Embeddings, validate_vectors
from .models import normalize
from .protocols import Mention, known_owner

_STOP = frozenset({
    'для', 'как', 'или', 'при', 'срок', 'года', 'статус', 'задача', 'после', 'возможность',
    'возможности', 'ответственный', 'этот', 'этих', 'уточнить', 'проверить', 'поручение',
    'возможные', 'возможную', 'встреча', 'результат', 'автоматически', 'автоматического',
})
_STEMS = ('созда', 'сделк', 'соглас', 'подготов', 'обнов', 'показател',
          'отчет', 'заказ', 'клиент', 'номенклатур', 'регламент', 'подпис')
_FOLLOWUP = re.compile(
    r'^(?:уточнить|проверить|запросить|обсудить)\s+(?:у .+? )?'
    r'(?:статус(?: и возможности)?|ход|возможность)\s+'
)
_DEADLINE = re.compile(r'\s+(?:в срок |до |к )(?:\d{1,4}[.-]\d|конца месяца|следующей встрече).*$')


def match_text(title: str) -> str:
    title = _FOLLOWUP.sub('', normalize(title))
    title = _DEADLINE.sub('', title)
    return ' '.join(re.findall(r'[^\W_]+', title))


def keywords(title: str) -> set[str]:
    def stem(word: str) -> str:
        if word == 'сделок':
            return 'сделк'
        return next((prefix for prefix in _STEMS if word.startswith(prefix)), word[:6] if len(word) >= 7 else word)

    return {
        stem(word)
        for word in match_text(title).split()
        if word not in _STOP and not word.isdecimal() and (len(word) >= 3 or word == '1с')
    }


def _owners(mention: Mention) -> set[str]:
    if not known_owner(mention.owner):
        return set()
    return set(re.split(r'\s+и\s+|[,/]\s*', normalize(mention.owner)))


def _cosine(left: tuple[float, ...], right: tuple[float, ...]) -> float:
    denom = math.hypot(*left) * math.hypot(*right)
    return sum(a * b for a, b in zip(left, right, strict=True)) / denom if denom else 0.0


@dataclass(frozen=True)
class Match:
    task_id: str
    score: float
    strong: bool
    prior: Mention


def match_candidates(embeddings: Embeddings, mention: Mention,
                     previous: list[tuple[str, Mention]]) -> list[Match]:
    title = match_text(mention.title)
    owner = _owners(mention)
    words = keywords(mention.title)
    eligible = []
    matches: dict[str, Match] = {}

    def remember(result: Match) -> None:
        old = matches.get(result.task_id)
        if old is None or (result.strong, result.score) > (old.strong, old.score):
            matches[result.task_id] = result

    for task_id, prior in previous:
        prior_owner = _owners(prior)
        if owner and prior_owner and owner.isdisjoint(prior_owner):
            continue
        same_meeting = mention.source.file == prior.source.file
        if title == match_text(prior.title) and title:
            if len(words) >= 2 or owner.intersection(prior_owner):
                remember(Match(task_id, 1.0, True, prior))
            continue
        if same_meeting:
            continue
        prior_words = keywords(prior.title)
        overlap = len(words & prior_words)
        if overlap < 2:
            continue
        coverage = overlap / min(len(words), len(prior_words))
        if coverage >= 0.4:
            eligible.append((task_id, prior, overlap, coverage, bool(owner & prior_owner)))
    if eligible:
        query = validate_vectors(embeddings.embed([title], 'query'), 1)[0]
        docs = validate_vectors(
            embeddings.embed([match_text(prior.title) for _, prior, *_ in eligible], 'doc'), len(eligible)
        )
        if len(query) != len(docs[0]):
            raise EmbeddingError('Размерности запроса и документов различаются')
        for (task_id, prior, overlap, coverage, same_owner), vector in zip(eligible, docs, strict=True):
            similarity = _cosine(query, vector)
            score = 0.70 * similarity + 0.30 * coverage
            semantic = similarity >= 0.37 and score >= 0.52
            lexical = overlap >= 3 and coverage >= 0.65 and similarity >= 0.20
            if semantic or lexical:
                strong = (same_owner and score >= 0.73) or (overlap >= 3 and score >= 0.88)
                remember(Match(task_id, score, strong, prior))
    return sorted(matches.values(), key=lambda result: (-result.score, result.task_id))


def unambiguous(matches: list[Match]) -> str | None:
    if matches and matches[0].strong and (len(matches) == 1 or matches[0].score - matches[1].score >= 0.08):
        return matches[0].task_id
    return None
