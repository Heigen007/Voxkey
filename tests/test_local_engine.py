"""The offline GigaAM engine: model choice, routing and long takes, no model needed."""

import dataclasses
import io
import wave

import numpy as np
import pytest

from voxkey import config, local_engine, providers, strings, transcriber


def settings(**overrides):
    return dataclasses.replace(config.Settings(provider='gigaam'), **overrides)


def wav_bytes(seconds=1.0, rate=16000):
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes((np.ones(int(seconds * rate)) * 1000).astype(np.int16).tobytes())
    return buffer.getvalue()


@pytest.mark.parametrize('language, model', [
    ('', local_engine.RUSSIAN_MODEL),
    ('ru', local_engine.RUSSIAN_MODEL),
    ('RU', local_engine.RUSSIAN_MODEL),
    ('kk', local_engine.MULTILINGUAL_MODEL),
    ('kk-KZ', local_engine.MULTILINGUAL_MODEL),
    ('uz', local_engine.MULTILINGUAL_MODEL),
])
def test_language_picks_the_model(language, model):
    assert local_engine.pick_model(settings(language=language)) == model


@pytest.mark.parametrize('language', ['en', 'en-US', 'de'])
def test_languages_gigaam_cannot_do_are_refused_with_a_reason(language):
    with pytest.raises(local_engine.LocalEngineError, match='Groq or OpenAI'):
        local_engine.pick_model(settings(language=language))


def test_an_explicit_model_wins_over_the_language():
    chosen = settings(language='ru', model=local_engine.MULTILINGUAL_MODEL)
    assert local_engine.pick_model(chosen) == local_engine.MULTILINGUAL_MODEL


def test_auto_and_unknown_models_fall_back_to_the_language():
    assert local_engine.pick_model(settings(model='auto', language='kk')) == local_engine.MULTILINGUAL_MODEL
    assert local_engine.pick_model(settings(model='whisper-1')) == local_engine.RUSSIAN_MODEL


def test_english_through_gigaam_tells_the_user_what_to_do(monkeypatch):
    monkeypatch.setattr(transcriber.requests, 'post', lambda *a, **k: pytest.fail('no network for gigaam'))
    with pytest.raises(transcriber.TranscriptionError, match='Groq or OpenAI'):
        transcriber.transcribe(wav_bytes(), settings(language='en'))


def test_offline_provider_needs_no_key():
    assert providers.get('gigaam').local
    assert settings(api_key='').is_configured


def test_transcriber_routes_to_the_local_engine(monkeypatch):
    seen = {}

    def fake(wav, chosen):
        seen['model'] = local_engine.pick_model(chosen)
        return '  Привет, мир.  '

    monkeypatch.setattr(local_engine, 'transcribe', fake)
    monkeypatch.setattr(transcriber.requests, 'post', lambda *a, **k: pytest.fail('no network for gigaam'))
    assert transcriber.transcribe(wav_bytes(), settings()) == 'Привет, мир.'
    assert seen['model'] == local_engine.RUSSIAN_MODEL


def test_empty_result_is_no_speech(monkeypatch):
    monkeypatch.setattr(local_engine, 'transcribe', lambda wav, chosen: '')
    with pytest.raises(transcriber.TranscriptionError, match=strings.ERROR_NO_SPEECH):
        transcriber.transcribe(wav_bytes(), settings())


def test_engine_errors_become_readable_messages(monkeypatch):
    def broken(wav, chosen):
        raise local_engine.LocalEngineError(strings.ERROR_LOCAL_NOT_INSTALLED)

    monkeypatch.setattr(local_engine, 'transcribe', broken)
    with pytest.raises(transcriber.TranscriptionError, match='voxkey\\[local\\]'):
        transcriber.transcribe(wav_bytes(), settings())


def test_wav_samples_are_float_in_range():
    samples, rate = local_engine.wav_samples(wav_bytes(0.5))
    assert rate == 16000
    assert samples.dtype == np.float32
    assert len(samples) == 8000
    assert np.all(np.abs(samples) <= 1)


def test_long_takes_are_cut_at_the_quietest_pause():
    rate = 16000
    loud = np.ones(rate * 70, dtype=np.float32)
    loud[rate * 27: rate * 27 + rate // 2] = 0  # a pause inside the search window
    pieces = local_engine.split_at_pauses(loud, rate)
    assert len(pieces) >= 3
    assert sum(len(p) for p in pieces) == len(loud)
    assert all(len(p) <= local_engine.CHUNK_SECONDS * rate for p in pieces)
    assert 26.5 * rate < len(pieces[0]) < 27.6 * rate


def test_short_takes_stay_whole():
    samples = np.ones(16000 * 10, dtype=np.float32)
    assert len(local_engine.split_at_pauses(samples, 16000)) == 1
