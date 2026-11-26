from __future__ import annotations

import httpx


class Deepgram:
    def __init__(self, key: str, client: httpx.AsyncClient | None = None) -> None:
        self.key = key
        self.client = client

    async def __call__(self, audio: bytes) -> str:
        if not self.key:
            raise ValueError('Для голосовых сообщений нужен DEEPGRAM_API_KEY. Можно отправить текст.')
        try:
            if self.client is None:
                async with httpx.AsyncClient(timeout=30) as client:
                    result = await self._transcribe(client, audio)
            else:
                result = await self._transcribe(self.client, audio)
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            raise ValueError('Deepgram не распознал запись. Повторите её или отправьте текст.') from exc
        if not result:
            raise ValueError('В записи не найден текст.')
        return result

    async def _transcribe(self, client: httpx.AsyncClient, audio: bytes) -> str:
        response = await client.post(
            'https://api.deepgram.com/v1/listen', content=audio,
            headers={'Authorization': f'Token {self.key}', 'Content-Type': 'audio/ogg'},
            params={'model': 'nova-3', 'language': 'multi', 'language_hint': 'ru', 'punctuate': 'true'},
        )
        response.raise_for_status()
        return response.json()['results']['channels'][0]['alternatives'][0]['transcript'].strip()
