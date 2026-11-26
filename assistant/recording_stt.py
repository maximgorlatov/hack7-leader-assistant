from __future__ import annotations

import base64
import json
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from .meeting_services import SAMPLE_RATE, Segment, deepgram_segments

BATCH_FRAMES = 10 * 60 * SAMPLE_RATE
DEEPGRAM_URL = 'https://api.deepgram.com/v1/listen'
SPEECHKIT_URL = 'https://stt.api.cloud.yandex.net/stt/v3'
OPERATIONS_URL = 'https://operation.api.cloud.yandex.net/operations'


def deepgram(client: httpx.Client, audio: Path, key: str, keyterms: list[str]) -> list[Segment]:
    params = {
        'model': 'nova-3', 'language': 'ru', 'diarize_model': 'latest',
        'smart_format': 'true', 'utterances': 'true', 'keyterm': keyterms,
    }
    with audio.open('rb') as source:
        response = client.post(DEEPGRAM_URL, params=params, content=iter(lambda: source.read(1024 * 1024), b''),
                               headers={'Authorization': f'Token {key}', 'Content-Type': 'audio/wav',
                                        'Content-Length': str(audio.stat().st_size)})
    results = response.raise_for_status().json()['results']
    segments = [
        Segment(item.get('speaker'), item['start'], item['end'], item['transcript'].strip())
        for item in results.get('utterances', []) if item['transcript'].strip()
    ]
    if segments:
        return segments
    return deepgram_segments({'channel': results['channels'][0]})


def speechkit(client: httpx.Client, audio: Path, key: str) -> list[Segment]:
    headers = {'Authorization': f'Api-Key {key}'}
    payload = {
        'content': base64.b64encode(audio.read_bytes()).decode('ascii'),
        'recognitionModel': {
            'model': 'general:rc',
            'audioFormat': {'containerAudio': {'containerAudioType': 'WAV'}},
            'audioProcessingType': 'FULL_DATA',
            'languageRestriction': {'restrictionType': 'WHITELIST', 'languageCode': ['ru-RU']},
        },
        'speakerLabeling': {'speakerLabeling': 'SPEAKER_LABELING_ENABLED'},
    }
    response = client.post(f'{SPEECHKIT_URL}/recognizeFileAsync', headers=headers, json=payload)
    operation = response.raise_for_status().json()['id']
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        status = client.get(f'{OPERATIONS_URL}/{operation}', headers=headers).raise_for_status().json()
        if status.get('error'):
            raise RuntimeError('SpeechKit не обработал аудио')
        if status.get('done'):
            break
        time.sleep(2)
    else:
        raise RuntimeError('SpeechKit не завершил распознавание за отведённое время')

    finals = {}
    response = client.get(f'{SPEECHKIT_URL}/getRecognition', headers=headers, params={'operationId': operation})
    for line in response.raise_for_status().text.splitlines():
        if not line.strip():
            continue
        event = json.loads(line)['result']
        update, index = None, None
        if 'final' in event:
            update = event['final']
            index = event['audioCursors']['finalIndex']
        elif refinement := event.get('finalRefinement'):
            update = refinement['normalizedText']
            index = refinement['finalIndex']
        if not update or not update['alternatives']:
            continue
        alternative = update['alternatives'][0]
        tag = update.get('channelTag', event.get('channelTag'))
        previous = finals.get(index)
        text = alternative['text'].strip()
        if text:
            finals[index] = Segment(
                int(tag) if tag not in (None, '') else (previous.speaker if previous else None),
                int(alternative['startTimeMs']) / 1000, int(alternative['endTimeMs']) / 1000, text,
            )
    return sorted(finals.values(), key=lambda segment: segment.start)


def transcribe(audio: Path, provider: str, key: str, keyterms: list[str]) -> list[Segment]:
    with TemporaryDirectory(dir=audio.parent, prefix='stt-') as temporary, wave.open(str(audio), 'rb') as source:
        batches = [(audio, 0.)]
        if source.getnframes() > BATCH_FRAMES:
            batches = []
            while frames := source.readframes(BATCH_FRAMES):
                offset = len(batches) * BATCH_FRAMES / SAMPLE_RATE
                path = Path(temporary) / f'{len(batches)}.wav'
                with wave.open(str(path), 'wb') as part:
                    part.setparams(source.getparams())
                    part.writeframes(frames)
                batches.append((path, offset))

        def recognize(batch: tuple[Path, float]) -> list[Segment]:
            path, _ = batch
            with httpx.Client(timeout=180) as client:
                if provider == 'speechkit':
                    return speechkit(client, path, key)
                return deepgram(client, path, key, keyterms)

        segments = []
        next_speaker = 0
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = pool.map(recognize, batches)
            for (_, offset), part in zip(batches, results, strict=True):
                # Diarization is local to each batch. Assign separate IDs across batch boundaries.
                speakers = dict.fromkeys(segment.speaker for segment in part if segment.speaker is not None)
                ids = {speaker: index for index, speaker in enumerate(speakers, next_speaker)}
                next_speaker += len(ids)
                segments.extend(Segment(ids.get(segment.speaker), offset + segment.start,
                                        offset + segment.end, segment.text) for segment in part)
        return segments
