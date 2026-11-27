from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import struct
from collections.abc import Iterable, Sequence
from typing import Literal, Protocol
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .models import normalize

Kind = Literal['doc', 'query']
ENDPOINT = 'http://127.0.0.1:8793/embed'


class Embeddings(Protocol):
    name: str

    def embed(self, texts: Sequence[str], kind: Kind) -> Sequence[Sequence[float]]: ...


class EmbeddingError(RuntimeError):
    pass


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class LocalEmbeddings:
    name = 'http-local-v1'

    def __init__(self, timeout: float = 10) -> None:
        self.timeout = timeout
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())

    def embed(self, texts: Sequence[str], kind: Kind) -> list[tuple[float, ...]]:
        if not texts:
            return []
        req = Request(ENDPOINT, method='POST', headers={'Content-Type': 'application/json'},
                      data=json.dumps({'texts': list(texts), 'kind': kind}, ensure_ascii=False).encode())
        try:
            with self._opener.open(req, timeout=self.timeout) as response:
                data = json.load(response)
            n, d = data['shape']
            if type(n) is not int or type(d) is not int or n != len(texts) or d <= 0:
                raise ValueError('Неверная форма ответа')
            blob = base64.b64decode(data['f32'], validate=True)
            if len(blob) != n * d * 4:
                raise ValueError('Размер f32 не соответствует shape')
            return validate_vectors(struct.iter_unpack(f'<{d}f', blob), n)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise EmbeddingError(f'Ошибка локальных эмбеддингов ({ENDPOINT}): {exc}') from exc


def validate_vectors(vectors: Iterable[Sequence[float]], count: int) -> list[tuple[float, ...]]:
    rows = [tuple(vector) for vector in vectors]
    if len(rows) != count or (count and not rows[0]):
        raise EmbeddingError('Провайдер вернул неверное число векторов или пустой вектор')
    if rows and any(len(row) != len(rows[0]) or not all(map(math.isfinite, row)) for row in rows):
        raise EmbeddingError('Векторы должны иметь общую размерность и конечные значения')
    return rows


class HashEmbeddings:
    """Детерминированная офлайн-заглушка с символьными триграммами слов."""

    def __init__(self, dimensions: int = 512) -> None:
        if dimensions < 1:
            raise ValueError('Размерность должна быть положительной')
        self.dimensions = dimensions
        self.name = f'hash-trigram-v1-{dimensions}'

    def embed(self, texts: Sequence[str], kind: Kind) -> list[tuple[float, ...]]:
        vectors = []
        for text in texts:
            vector = [0.0] * self.dimensions
            for word in re.findall(r'[^\W_]+', normalize(text)):
                padded = f'^{word}$'
                for i in range(len(padded) - 2):
                    digest = hashlib.blake2b(padded[i:i + 3].encode(), digest_size=8).digest()
                    index = int.from_bytes(digest, 'little') % self.dimensions
                    vector[index] += 1 if digest[-1] & 128 else -1
            norm = math.hypot(*vector)
            vectors.append(tuple(value / norm for value in vector) if norm else tuple(vector))
        return vectors
