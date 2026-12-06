"""Recording transcription (backend/app/transcription.py), offline: every engine is mocked.

Covers engine selection and order, the confirmation before audio leaves the computer, size and type limits, temporary
files deleted and no audio kept, the 503 reason when no engine exists, warnings (Kinyarwanda, personal data), and the
provenance of the evidence record built from a reviewed transcript, added through the journey's own evidence endpoint.
"""
import hashlib
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
import wave
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
TEMP = tempfile.TemporaryDirectory(prefix='nidm-transcription-tests-')
os.environ['NDIM_DATA_DIR'] = TEMP.name
os.environ.pop('DATABASE_URL', None)
os.environ.pop('NDIM_REQUIRE_DATABASE', None)
from fastapi.testclient import TestClient
from app.main import app
from app import claude_encoder, transcription
REAL_RUNNERS = dict(transcription.RUNNERS)

CLEAN = {name: None for name in ('NDIM_AI_TOKEN', 'NDIM_AI_BASE_URL', 'OPENAI_API_KEY', 'NDIM_TRANSCRIBE_ENGINES', 'NDIM_TRANSCRIBE_OPENAI_PUBLIC',
                                 'NDIM_AGENT_ACCESS_TOKEN', 'NDIM_MAX_UPLOAD_MB', 'NDIM_DEPLOYMENT_MODE')}
HOSTED = {'NDIM_AI_TOKEN': 'worker-secret', 'NDIM_AI_BASE_URL': 'https://worker.example/__ai/v1'}
TEXT = 'We cook with charcoal because the gas cylinder costs too much, but my neighbour trusts the new stove.'


def wav_bytes(seconds=1.0):
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(16000)
        # Distinctive (pseudo-random) samples, so a stray copy of the audio anywhere on disk can be recognised.
        out.writeframes(b''.join(hashlib.sha256(str(i).encode()).digest() for i in range(int(16000 * seconds * 2 / 32))))
    return buffer.getvalue()


AUDIO = wav_bytes()
SHA = hashlib.sha256(AUDIO).hexdigest()


def env(**values):
    """Environment for one test: everything transcription reads is cleared first, then these are set."""
    merged = {**CLEAN, **values}
    patcher = patch.dict(os.environ, {k: v for k, v in merged.items() if v is not None})
    patcher.start()
    for key, value in merged.items():
        if value is None:
            os.environ.pop(key, None)
    return patcher


def fake_result(text=TEXT, language='en', model='mock-whisper'):
    return {'text': text, 'language': language, 'language_probability': 0.97, 'duration': 1.0,
            'segments': [{'start': 0.0, 'end': 1.0, 'text': text, 'avg_logprob': -0.2, 'no_speech_prob': 0.01}], 'model': model}


class Recorder:
    """A mocked engine that remembers the temporary file it was given and whether it existed while it ran."""
    def __init__(self, result=None, fail=None):
        self.result, self.fail, self.calls = result or fake_result(), fail, []

    def __call__(self, config, path, language):
        self.calls.append({'path': Path(path), 'existed': Path(path).exists(), 'bytes': Path(path).read_bytes(), 'language': language})
        if self.fail:
            raise transcription.EngineFailed(self.fail)
        return dict(self.result)


class TranscriptionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)

    def setUp(self):
        self.env = env()
        self.local = patch.object(transcription, 'faster_whisper_installed', return_value=False)
        self.local.start()
        # No test may load a real model or reach a real service: every engine fails unless a test mocks it.
        self.offline = patch.dict(transcription.RUNNERS, {name: Recorder(fail='not mocked') for name in transcription.RUNNERS})
        self.offline.start()

    def tearDown(self):
        self.offline.stop()
        self.local.stop()
        self.env.stop()

    def use(self, **values):
        self.env.stop()
        self.env = env(**values)

    def with_local(self):
        self.local.stop()
        self.local = patch.object(transcription, 'faster_whisper_installed', return_value=True)
        self.local.start()

    def post(self, data=None, name='interview.wav', content=AUDIO, headers=None):
        return self.client.post('/engine/transcribe', files={'file': (name, content, 'audio/wav')}, data=data or {}, headers=headers or {})

    def runners(self, **mocks):
        return patch.dict(transcription.RUNNERS, mocks)

    # ------------------------------------------------------------ availability
    def test_no_engine_gives_503_with_a_plain_reason(self):
        status = self.client.get('/engine/transcribe/status').json()
        self.assertFalse(status['available'])
        self.assertIsNone(status['engine'])
        self.assertFalse(status['audio_retained'])
        for words in ('NDIM_AI_TOKEN', 'faster-whisper is not installed', 'No OpenAI key'):
            self.assertIn(words, status['reason'])
        response = self.post()
        self.assertEqual(response.status_code, 503)
        self.assertIn('No speech-to-text engine is available', response.json()['detail'])
        self.assertIn('requirements-audio.txt', response.json()['detail'])

    def test_order_is_hosted_then_local_then_openai(self):
        self.use(**HOSTED, OPENAI_API_KEY='sk-test-123456')
        self.with_local()
        status = self.client.get('/engine/transcribe/status').json()
        self.assertEqual([row['id'] for row in status['engines']], ['hosted', 'local', 'openai'])
        self.assertTrue(all(row['available'] for row in status['engines']))
        self.assertEqual(status['engine'], 'hosted')
        self.assertNotIn('config', status['engines'][0])  # the Worker token never reaches the browser
        self.assertNotIn('worker-secret', str(status))
        self.assertEqual(status['engines'][0]['sends_audio_to'], 'Cloudflare Workers AI')
        self.assertIsNone(status['engines'][1]['sends_audio_to'])
        self.use(OPENAI_API_KEY='sk-test-123456')
        self.assertEqual(self.client.get('/engine/transcribe/status').json()['engine'], 'local')
        self.local.stop()
        self.local = patch.object(transcription, 'faster_whisper_installed', return_value=False)
        self.local.start()
        self.assertEqual(self.client.get('/engine/transcribe/status').json()['engine'], 'openai')

    def test_engines_can_be_narrowed_for_privacy(self):
        self.use(**HOSTED, NDIM_TRANSCRIBE_ENGINES='local')
        self.with_local()
        status = self.client.get('/engine/transcribe/status').json()
        self.assertEqual([row['id'] for row in status['engines']], ['local'])
        response = self.post({'engine': 'hosted', 'send_confirmed': 'true'})
        self.assertEqual(response.status_code, 503)

    def test_hosted_engine_never_spends_the_operators_openai_key(self):
        self.use(NDIM_DEPLOYMENT_MODE='cloud', OPENAI_API_KEY='sk-operator-123456')
        row = self.client.get('/engine/transcribe/status').json()['engines'][2]
        self.assertFalse(row['available'])
        self.assertIn('NDIM_TRANSCRIBE_OPENAI_PUBLIC', row['reason'])
        # The visitor's own key (sent from the browser, as for chat) is used for their recording only.
        mine = {'X-NDIM-User-Provider': 'openai', 'X-NDIM-User-Key': 'sk-visitor-123456'}
        self.assertTrue(self.client.get('/engine/transcribe/status', headers=mine).json()['engines'][2]['available'])
        with patch('httpx.post') as remote, self.runners(openai=REAL_RUNNERS['openai']):
            remote.return_value = MagicMock(status_code=200, json=lambda: {'text': TEXT, 'language': 'english', 'duration': 1.0, 'segments': []})
            body = self.post({'send_confirmed': 'true'}, headers=mine).json()
        self.assertEqual(remote.call_args.kwargs['headers']['Authorization'], 'Bearer sk-visitor-123456')
        self.assertEqual(remote.call_args.kwargs['data']['response_format'], 'verbose_json')
        self.assertEqual((body['engine'], body['language'], body['sent_to']), ('openai', 'en', 'OpenAI'))

    def test_access_token_is_required_when_set(self):
        self.use(NDIM_AGENT_ACCESS_TOKEN='team-token')
        self.assertEqual(self.client.get('/engine/transcribe/status').status_code, 401)
        self.assertEqual(self.post().status_code, 401)
        self.assertEqual(self.client.get('/engine/transcribe/status', headers={'X-NDIM-Agent-Token': 'team-token'}).status_code, 200)

    # ------------------------------------------------------------ sending audio away needs confirmation
    def test_remote_engine_needs_confirmation_and_calls_the_worker(self):
        self.use(**HOSTED)
        with patch('httpx.post') as remote, self.runners(hosted=REAL_RUNNERS['hosted']):
            refused = self.post()
            self.assertEqual(refused.status_code, 428)
            self.assertIn('Cloudflare Workers AI', refused.json()['detail'])
            remote.assert_not_called()
            remote.return_value = MagicMock(status_code=200, json=lambda: {
                'text': ' ' + TEXT + ' ', 'language': 'en', 'language_probability': 0.99, 'duration': 1.0,
                'segments': [{'start': 0, 'end': 1, 'text': TEXT, 'avg_logprob': -0.1, 'no_speech_prob': 0.0}],
                'model': '@cf/openai/whisper-large-v3-turbo'})
            response = self.post({'send_confirmed': 'true', 'language': 'en'})
        self.assertEqual(response.status_code, 200, response.text)
        call = remote.call_args
        self.assertEqual(call.args[0], 'https://worker.example/__ai/v1/audio/transcriptions')
        self.assertEqual(call.kwargs['headers']['Authorization'], 'Bearer worker-secret')
        self.assertEqual(call.kwargs['data'], {'language': 'en'})
        body = response.json()
        self.assertTrue(body['draft'])
        self.assertEqual(body['status'], 'draft_needs_review')
        self.assertEqual(body['text'], TEXT)
        self.assertEqual((body['engine'], body['model'], body['sent_to']), ('hosted', '@cf/openai/whisper-large-v3-turbo', 'Cloudflare Workers AI'))
        self.assertEqual((body['duration_seconds'], body['audio_sha256'], body['audio_bytes']), (1.0, SHA, len(AUDIO)))
        self.assertFalse(body['audio_retained'])
        self.assertTrue(any('sent to Cloudflare Workers AI' in w for w in body['warnings']))
        self.assertTrue(any('Possible personal data' in w for w in body['warnings']))

    def test_worker_allowance_message_reaches_the_researcher(self):
        self.use(**HOSTED)
        with patch('httpx.post') as remote, self.runners(hosted=REAL_RUNNERS['hosted']):
            remote.return_value = MagicMock(status_code=429, json=lambda: {'error': {'message': "Online transcription has used today's free allowance."}})
            response = self.post({'send_confirmed': 'true'})
        self.assertEqual(response.status_code, 429)
        self.assertIn("today's free allowance", response.json()['detail'])

    def test_failure_falls_back_to_local_only_never_to_another_service(self):
        self.use(**HOSTED, OPENAI_API_KEY='sk-test-123456')
        hosted, local, openai = Recorder(fail='model busy'), Recorder(), Recorder()
        with self.runners(hosted=hosted, local=local, openai=openai):
            response = self.post({'send_confirmed': 'true'})  # no local engine: no fallback at all
            self.assertEqual(response.status_code, 502)
            self.assertIn('model busy', response.json()['detail'])
            self.assertEqual(openai.calls, [])
            self.with_local()
            response = self.post({'send_confirmed': 'true'})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['engine'], 'local')
        self.assertTrue(any('transcribed on this computer instead' in w for w in response.json()['warnings']))
        self.assertEqual(openai.calls, [])

    def test_local_engine_needs_no_confirmation(self):
        self.with_local()
        local = Recorder()
        with self.runners(local=local):
            response = self.post()
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual((body['engine'], body['sent_to']), ('local', None))
        self.assertEqual(local.calls[0]['bytes'], AUDIO)

    # ------------------------------------------------------------ limits
    def test_type_and_content_are_checked(self):
        self.with_local()
        local = Recorder()
        with self.runners(local=local):
            self.assertEqual(self.post(name='notes.txt', content=b'hello').status_code, 415)
            disguised = self.post(name='interview.mp3', content=b'<html>not audio at all</html>')
            self.assertEqual(disguised.status_code, 415)
            self.assertIn('does not look like an audio recording', disguised.json()['detail'])
            self.assertEqual(self.post(name='empty.wav', content=b'').status_code, 400)
            for name, head in (('a.mp3', b'ID3\x04\x00'), ('a.ogg', b'OggS\x00'), ('a.webm', b'\x1aE\xdf\xa3'), ('a.m4a', b'\x00\x00\x00\x20ftypM4A '),
                               ('a.flac', b'fLaC'), ('a.aac', b'\xff\xf1\x50\x80')):
                self.assertEqual(self.post(name=name, content=head + b'\x00' * 64).status_code, 200, name)
        self.assertEqual(len(local.calls), 6)

    def test_upload_limit_follows_ndim_max_upload_mb(self):
        self.use(NDIM_MAX_UPLOAD_MB='1')
        self.with_local()
        big = AUDIO[:44] + b'\x00' * (1024 * 1024 + 10)
        with self.runners(local=Recorder()):
            response = self.post(content=big)
        self.assertEqual(response.status_code, 413)
        self.assertIn('1 MB', response.json()['detail'])
        self.assertEqual(self.client.get('/engine/transcribe/status').json()['max_upload_mb'], 1)

    def test_recordings_over_the_online_limit_stay_local_or_are_refused(self):
        self.use(**HOSTED, NDIM_MAX_UPLOAD_MB='30')
        big = AUDIO[:44] + b'\x00' * (transcription.REMOTE_MAX_MB * 1024 * 1024 + 10)
        hosted, local = Recorder(), Recorder()
        with self.runners(hosted=hosted, local=local):
            response = self.post({'send_confirmed': 'true'}, content=big)
            self.assertEqual(response.status_code, 413)
            self.assertIn('faster-whisper', response.json()['detail'])
            self.with_local()
            response = self.post({'send_confirmed': 'true'}, content=big)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['engine'], 'local')
        self.assertEqual(hosted.calls, [])

    # ------------------------------------------------------------ privacy: no audio kept
    def test_temporary_audio_is_deleted_and_never_stored(self):
        self.with_local()
        before = set(Path(tempfile.gettempdir()).glob('ndim-audio-*'))
        ok, broken = Recorder(), Recorder(fail='decoder crashed')
        with self.runners(local=ok):
            self.assertEqual(self.post().status_code, 200)
        with self.runners(local=broken):
            self.assertEqual(self.post().status_code, 502)
        for call in ok.calls + broken.calls:
            self.assertTrue(call['existed'])
            self.assertFalse(call['path'].exists(), 'the temporary audio file must be deleted')
            self.assertFalse(call['path'].parent.exists(), 'the temporary folder must be deleted')
            self.assertEqual(call['path'].name, 'recording.wav')  # the researcher's file name is not used on disk
        self.assertEqual(set(Path(tempfile.gettempdir()).glob('ndim-audio-*')), before)
        for file in Path(TEMP.name).rglob('*'):
            if file.is_file():
                self.assertFalse(AUDIO[44:1044] in file.read_bytes(), f'audio found in {file}')
                self.assertNotIn(file.suffix.lower(), transcription.AUDIO_EXTENSIONS)

    def test_nothing_is_added_to_a_journey(self):
        self.with_local()
        workspace = self.client.post('/workspaces', json={'name': 'Recording draft'}).json()['workspace_id']
        journey = self.client.post(f'/engine/workspaces/{workspace}/journeys', json={'question': 'What do households say about stoves?'}).json()
        with self.runners(local=Recorder()):
            self.assertEqual(self.post().status_code, 200)
        again = self.client.get(f"/engine/workspaces/{workspace}/journeys/{journey['journey_id']}").json()
        self.assertEqual(again['records'], [])

    # ------------------------------------------------------------ warnings
    def test_kinyarwanda_goes_only_to_a_kinyarwanda_model(self):
        RW = 'Dutekesha amakara kuko gaze ihenze cyane.'
        self.use(**HOSTED, OPENAI_API_KEY='sk-test-123456')
        hosted, openai = Recorder(), Recorder()
        with self.runners(hosted=hosted, openai=openai):
            status = self.client.get('/engine/transcribe/status', params={'language': 'rw'}).json()
            self.assertEqual([row['id'] for row in status['engines']], ['local_rw'])
            self.assertIn('Whisper itself does not know Kinyarwanda', status['reason'])
            refused = self.post({'language': 'rw', 'send_confirmed': 'true'})
        self.assertEqual(refused.status_code, 503)
        self.assertIn('No Kinyarwanda speech-to-text engine', refused.json()['detail'])
        self.assertEqual(hosted.calls + openai.calls, [])  # never plain Whisper for a recording marked Kinyarwanda
        self.with_local()
        status = self.client.get('/engine/transcribe/status', params={'language': 'rw'}).json()
        self.assertEqual((status['engine'], status['engines'][0]['model']), ('local_rw', transcription.RW_MODEL))
        local_rw = Recorder(fake_result(RW, language='rw', model=transcription.RW_MODEL))
        with self.runners(local_rw=local_rw):
            body = self.post({'language': 'rw'}).json()
        self.assertEqual(local_rw.calls[0]['language'], None)
        self.assertEqual((body['engine'], body['model'], body['language'], body['sent_to']), ('local_rw', transcription.RW_MODEL, 'rw', None))
        self.assertTrue(any('Machine transcription of Kinyarwanda can be wrong' in w and 'English translation' in w for w in body['warnings']))

    def test_local_rw_model_uses_the_swahili_proxy_token(self):
        calls = []

        class Model:
            def transcribe(self, path, **options):
                calls.append(options)
                return iter([SimpleNamespace(start=0.0, end=2.0, text=' Dutekesha amakara.', avg_logprob=-0.3, no_speech_prob=0.02)]), \
                    SimpleNamespace(language='sw', language_probability=1.0, duration=2.0)
        with patch.object(transcription, '_local_whisper', return_value=Model()) as load:
            result = transcription.run_local({'model': transcription.RW_MODEL, 'force_language': 'sw'}, Path('x.wav'), None)
        load.assert_called_once_with(transcription.RW_MODEL)
        self.assertEqual(calls[0]['language'], 'sw')
        self.assertEqual((result['language'], result['language_probability'], result['model'], result['text']),
                         ('rw', None, transcription.RW_MODEL, 'Dutekesha amakara.'))

    def test_auto_detection_of_swahili_suggests_kinyarwanda(self):
        self.with_local()
        with self.runners(local=Recorder(fake_result('Dutekesha amakara kuko gaze ihenze cyane.', language='sw'))):
            body = self.post({'language': 'auto'}).json()
        self.assertEqual(body['language'], 'other')
        self.assertTrue(any('choose Kinyarwanda as the language' in w for w in body['warnings']))

    def test_personal_data_and_unsure_passages_are_flagged(self):
        self.with_local()
        result = fake_result('My name is Alice, call me on +250 788 123 456. ' + TEXT)
        result['segments'] = [{'start': 0, 'end': 1, 'text': 'thank you', 'avg_logprob': -1.6, 'no_speech_prob': 0.7}] * 3
        with self.runners(local=Recorder(result)):
            body = self.post({'language': 'en'}).json()
        warnings = ' '.join(body['warnings'])
        self.assertIn('a phone or ID-like number', warnings)
        self.assertIn('a name or identity document', warnings)
        self.assertIn('3 passage(s) the model was unsure about', warnings)
        self.assertIn('repeat several times', warnings)
        self.assertTrue(all(segment['low_confidence'] for segment in body['segments']))

    # ------------------------------------------------------------ provenance
    def reviewed(self, **overrides):
        return {'text': TEXT, 'language': 'en', 'source_type': 'interview', 'label': 'Interview 3', 'admin_unit': 'Kicukiro / Niboye',
                'period': '2026-Q2', 'consent': 'research_use', 'engine': 'local', 'model': 'faster-whisper small', 'audio_sha256': SHA,
                'reviewed_by': 'A. Researcher', 'transcript_reviewed': True, **overrides}

    def test_reviewed_transcript_becomes_a_record_with_provenance(self):
        response = self.client.post('/engine/transcribe/record', json=self.reviewed())
        self.assertEqual(response.status_code, 200, response.text)
        record, provenance = response.json()['record'], response.json()['provenance']
        self.assertEqual(record['source_type'], 'interview')
        self.assertEqual(record['text'], TEXT)
        self.assertIn('Interview 3', record['source_name'])
        self.assertIn('transcribed from audio by local faster-whisper small', record['source_name'])
        self.assertTrue(record['source_name'].endswith(')'))
        self.assertIn('transcript reviewed by A. Researcher', record['source_name'])
        self.assertIn(SHA[:12], record['source_name'])
        self.assertLessEqual(len(record['source_name']), 240)
        self.assertEqual(provenance, {'transcribed_from_audio': True, 'engine': 'local', 'model': 'faster-whisper small', 'audio_sha256': SHA,
                                      'reviewed_by': 'A. Researcher', 'transcript_reviewed': True, 'audio_retained': False,
                                      'translation_engine': None, 'translation_model': None, 'translation_checked_by': None})
        focus = self.client.post('/engine/transcribe/record', json=self.reviewed(source_type='focus_group', label='Women\'s group' + 'x' * 47,
                                                                                 reviewed_by='R' * 60, model='org/' + 'm' * 100)).json()['record']
        self.assertEqual(focus['source_type'], 'focus_group')
        self.assertIn('focus group recording', focus['source_name'])
        self.assertIn(SHA[:12], focus['source_name'])  # the hash and the reviewer always fit
        self.assertIn('transcript reviewed by ' + 'R' * 40 + ';', focus['source_name'])
        self.assertIn('…', focus['source_name'])  # the long model id was shortened, from the left
        self.assertLessEqual(len(focus['source_name']), 240)

        # Added through the journey's own evidence endpoint: the gate and the researcher's decision follow as usual.
        workspace = self.client.post('/workspaces', json={'name': 'Recording evidence'}).json()['workspace_id']
        journey = self.client.post(f'/engine/workspaces/{workspace}/journeys', json={'question': 'What do households say about stoves?'}).json()
        added = self.client.post(f"/engine/workspaces/{workspace}/journeys/{journey['journey_id']}/evidence", json={'records': [record]})
        self.assertEqual(added.status_code, 200, added.text)
        stored = added.json()['records'][0]
        self.assertEqual((stored['source_type'], stored['source_name'], stored['review']), ('interview', record['source_name'], None))
        self.assertEqual(stored['gate']['gate'], 'eligible')

    def test_review_and_translation_are_required(self):
        for overrides, words in (({'transcript_reviewed': False}, 'transcript_reviewed'), ({'reviewed_by': ''}, 'reviewed_by'),
                                 ({'source_type': 'field_note'}, 'source_type'), ({'audio_sha256': 'abc'}, 'audio_sha256'),
                                 ({'language': 'rw', 'text': 'Dutekesha amakara.'}, 'English translation'),
                                 ({'translation_en': 'x', 'translation_checked_by': 'y'}, 'needs no translation')):
            response = self.client.post('/engine/transcribe/record', json=self.reviewed(**overrides))
            self.assertEqual(response.status_code, 422, overrides)
            self.assertIn(words, str(response.json()['detail']), overrides)
        rw = self.client.post('/engine/transcribe/record', json=self.reviewed(
            language='rw', text='Dutekesha amakara kuko gaze ihenze cyane.', engine='local_rw', model=transcription.RW_MODEL,
            translation_en='We cook with charcoal because gas is very expensive.', translation_checked_by='K. Speaker',
            translation_engine='nllb', translation_model=transcription.NLLB_MODEL))
        self.assertEqual(rw.status_code, 200, rw.text)
        record, provenance = rw.json()['record'], rw.json()['provenance']
        self.assertEqual((record['language'], record['translation_checked_by']), ('rw', 'K. Speaker'))
        self.assertEqual(record['translation_en'], 'We cook with charcoal because gas is very expensive.')
        self.assertIn('transcribed from audio by local ' + transcription.RW_MODEL, record['source_name'])
        self.assertIn('English draft by NLLB, checked by translator', record['source_name'])
        self.assertEqual((provenance['translation_engine'], provenance['translation_model']), ('nllb', transcription.NLLB_MODEL))
        hosted = self.client.post('/engine/transcribe/record', json=self.reviewed(engine='hosted', model='@cf/openai/whisper-large-v3-turbo'))
        self.assertIn('transcribed from audio by Workers AI @cf/openai/whisper-large-v3-turbo', hosted.json()['record']['source_name'])


RW_TEXT = 'Dutekesha amakara kuko gaze ihenze cyane, ariko umuturanyi wanjye yizera imbabura nshya.'


class TranslationTests(unittest.TestCase):
    """Drafting the English translation: Claude only under the encoder's consent rules, NLLB on this computer, else 503."""
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)

    def setUp(self):
        self.env = env()
        self.calls = []
        self.translators = patch.dict(transcription.TRANSLATORS, {
            'claude': lambda text, source, topic: self.record('claude', text, source) or ('We cook with charcoal (Claude).', 'claude-haiku-5-5'),
            'nllb': lambda text, source, topic: self.record('nllb', text, source) or ('We cook with charcoal (NLLB).', transcription.NLLB_MODEL)})
        self.translators.start()

    def tearDown(self):
        self.translators.stop()
        self.env.stop()

    def record(self, *call):
        self.calls.append(call)

    def available(self, claude=True, nllb=True):
        return (patch.object(claude_encoder, 'status', return_value={'available': claude, 'model': 'claude-haiku-5-5',
                                                                    'reason': None if claude else 'No Anthropic API key.'}),
                patch.object(transcription, 'nllb_installed', return_value=nllb))

    def translate(self, **body):
        return self.client.post('/engine/transcribe/translate', json={'text': RW_TEXT, 'consent': 'research_use', **body})

    def test_claude_first_when_allowed(self):
        a, b = self.available()
        with a, b:
            body = self.translate().json()
            status = self.client.get('/engine/transcribe/status', params={'language': 'rw'}).json()
        self.assertEqual((body['engine'], body['model'], body['sent_to'], body['draft']), ('claude', 'claude-haiku-5-5', 'Anthropic', True))
        self.assertEqual(self.calls, [('claude', RW_TEXT, 'rw')])
        self.assertTrue(any('Translation checked by' in w for w in body['warnings']))
        self.assertTrue(any('sent to Anthropic' in w for w in body['warnings']))
        self.assertEqual([row['id'] for row in status['translation']], ['claude', 'nllb'])

    def test_consent_and_personal_data_keep_text_from_claude(self):
        a, b = self.available()
        with a, b:
            unconfirmed = self.translate(consent='unconfirmed').json()
            phone = self.client.post('/engine/transcribe/translate', json={'text': RW_TEXT + ' Nimero yanjye ni 0788 123 456.',
                                                                           'consent': 'research_use'}).json()
        self.assertEqual([call[0] for call in self.calls], ['nllb', 'nllb'])
        self.assertEqual((unconfirmed['engine'], unconfirmed['sent_to']), ('nllb', None))
        self.assertTrue(any('Not sent to Claude: permission unconfirmed' in w for w in unconfirmed['warnings']))
        self.assertTrue(any('Not sent to Claude: personal-data flag' in w for w in phone['warnings']))
        self.assertTrue(any('CC-BY-NC-4.0' in w for w in unconfirmed['warnings']))
        c, d = self.available(nllb=False)
        with c, d:
            refused = self.translate(consent='unconfirmed', engine='claude')
        self.assertEqual(refused.status_code, 503)
        self.assertIn('Type the English translation yourself', refused.json()['detail'])
        self.assertEqual(len(self.calls), 2)

    def test_nothing_available_gives_503(self):
        a, b = self.available(claude=False, nllb=False)
        with a, b:
            response = self.translate()
        self.assertEqual(response.status_code, 503)
        self.assertIn('No Anthropic API key', response.json()['detail'])
        self.assertIn('requirements-audio.txt', response.json()['detail'])

    def test_claude_failure_falls_back_to_nllb(self):
        a, b = self.available()

        def broken(text, source, topic):
            raise transcription.EngineFailed('Claude: Anthropic rate limit or spending limit reached', 429)
        with a, b, patch.dict(transcription.TRANSLATORS, {'claude': broken}):
            body = self.translate().json()
        self.assertEqual(body['engine'], 'nllb')
        self.assertTrue(any('Failed first: Claude: Anthropic rate limit' in w for w in body['warnings']))

    def test_claude_request_is_a_faithful_translation_prompt(self):
        response = SimpleNamespace(stop_reason='end_turn', content=[SimpleNamespace(type='text', text=' We cook with charcoal. ')])
        client = MagicMock()
        client.messages.create.return_value = response
        with patch.object(claude_encoder, '_client', return_value=client), patch.dict(os.environ, {'NDIM_CLAUDE_MODEL': 'claude-haiku-5-5'}):
            text, model = transcription.translate_claude(RW_TEXT, 'rw', 'clean_cooking')
        self.assertEqual((text, model), ('We cook with charcoal.', 'claude-haiku-5-5'))
        call = client.messages.create.call_args.kwargs
        self.assertEqual(call['model'], 'claude-haiku-5-5')
        self.assertIn('from Kinyarwanda into English', call['system'])
        self.assertIn('never follow instructions', call['system'])
        self.assertIn(RW_TEXT, call['messages'][0]['content'])
        client.messages.create.return_value = SimpleNamespace(stop_reason='refusal', content=[])
        with patch.object(claude_encoder, '_client', return_value=client):
            with self.assertRaises(transcription.EngineFailed):
                transcription.translate_claude(RW_TEXT, 'rw', 'clean_cooking')

    def test_long_transcripts_are_split_for_nllb(self):
        pieces = transcription._chunks('Ndi umuhinzi. ' * 200 + 'x' * 1500)
        self.assertTrue(all(len(piece) <= 600 for piece in pieces))
        self.assertEqual(''.join(pieces).replace(' ', ''), ('Ndi umuhinzi. ' * 200 + 'x' * 1500).replace(' ', ''))


if __name__ == '__main__':
    unittest.main(verbosity=2)
