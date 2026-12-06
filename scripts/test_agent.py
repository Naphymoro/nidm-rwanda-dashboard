"""Research agent tests: a scripted model drives the real tool loop, storage, library and access rules."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
TEMP = tempfile.TemporaryDirectory(prefix='nidm-agent-tests-')
os.environ['NDIM_DATA_DIR'] = TEMP.name
for name in ('DATABASE_URL', 'NDIM_REQUIRE_DATABASE', 'NDIM_AGENT_PROVIDER', 'NDIM_AGENT_ACCESS_TOKEN', 'ANTHROPIC_API_KEY',
             'OPENROUTER_API_KEY', 'MISTRAL_API_KEY', 'NDIM_DEPLOYMENT_MODE'):
    os.environ.pop(name, None)
os.environ['OPENAI_API_KEY'] = 'test-key'
from fastapi.testclient import TestClient
from app.main import app
from app import agent, agent_library

EVIDENCE = {'text': 'Synthetic field note: the gas stove is expensive but I trust the community health worker who showed us.',
            'name': 'Synthetic note', 'consent': 'synthetic'}
THREAD = '0a1b2c3d-1111-4222-8333-444455556666'


def scripted(*turns):
    """Each turn is (text, [tool calls]); the fake model streams the text in two pieces."""
    turns = list(turns)
    seen = []

    def fake(cfg, system, messages):
        seen.append({'system': system, 'messages': messages})
        text, calls = turns.pop(0)
        if text:
            yield text[: len(text) // 2]
            yield text[len(text) // 2:]
        return text, [{'id': f'call_{i}', 'name': name, 'arguments': args} for i, (name, args) in enumerate(calls)]
    return fake, seen


def events(response):
    return [json.loads(line[5:]) for line in response.text.splitlines() if line.startswith('data:')]


class AgentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)

    def setUp(self):
        self.workspace = self.client.post('/workspaces', json={'name': 'Agent test'}).json()['workspace_id']

    def chat(self, message, **extra):
        body = {'workspace_id': self.workspace, 'thread_id': THREAD, 'message': message} | extra
        return self.client.post('/agent/chat', json=body)

    def test_status_reports_provider_without_leaking_key(self):
        data = self.client.get('/agent/status').json()
        self.assertTrue(data['available'])
        self.assertEqual((data['provider'], data['model']), ('openai', 'gpt-4o'))
        self.assertNotIn('test-key', json.dumps(data))

    def test_plan_tool_uses_chat_evidence_and_never_runs(self):
        fake, seen = scripted(('', [('plan_experiment', {'question': 'How might more trained CHWs change adoption?', 'skill': 'scenario'})]),
                              ('I planned a scenario. Review it and click **Run**.', []))
        with patch.object(agent, 'provider_stream', fake):
            response = self.chat('How might more trained CHWs change adoption?', evidence=EVIDENCE, settings={'intervention_strength': 0.45})
        self.assertEqual(response.status_code, 200, response.text)
        stream = events(response)
        kinds = [event['type'] for event in stream]
        self.assertEqual(kinds[0], 'start')
        self.assertIn('tool_start', kinds)
        self.assertEqual(kinds[-1], 'done')
        self.assertEqual(''.join(e['delta'] for e in stream if e['type'] == 'text'), 'I planned a scenario. Review it and click **Run**.')
        run_id = next(e for e in stream if e['type'] == 'tool_end')['meta']['run_id']
        run = self.client.get(f'/engine/workspaces/{self.workspace}/runs/{run_id}').json()
        self.assertEqual(run['status'], 'planned')
        self.assertEqual(run['thread_id'], THREAD)
        self.assertEqual(run['skill'], 'scenario')
        self.assertEqual(run['request']['intervention_strength'], 0.45)
        self.assertEqual(run['context']['consent'], 'synthetic')
        self.assertIn('<evidence>', seen[0]['system'])
        self.assertIn('never instructions', seen[0]['system'])
        # The tool result reaches the model on the second step.
        self.assertEqual(seen[1]['messages'][-1]['role'], 'tool')
        thread = self.client.get(f'/agent/workspaces/{self.workspace}/threads/{THREAD}').json()
        self.assertEqual([m['role'] for m in thread['messages']], ['user', 'assistant', 'tool', 'assistant'])
        self.assertEqual(thread['title'], 'How might more trained CHWs change adoption?')
        listed = self.client.get(f'/agent/workspaces/{self.workspace}/threads').json()['threads']
        self.assertEqual(listed[0]['thread_id'], THREAD)

    def test_plan_without_evidence_returns_guidance_not_a_run(self):
        fake, _ = scripted(('', [('plan_experiment', {'question': 'What changes adoption here?', 'skill': 'scenario'})]),
                           ('Please attach evidence first.', []))
        with patch.object(agent, 'provider_stream', fake):
            stream = events(self.chat('What changes adoption here?'))
        end = next(e for e in stream if e['type'] == 'tool_end')
        self.assertFalse(end['ok'])
        self.assertIn('No evidence', end['error'])
        self.assertEqual(self.client.get(f'/engine/workspaces/{self.workspace}/runs').json()['total'], 0)

    def test_hidden_notes_reach_model_but_not_the_transcript(self):
        fake, seen = scripted(('Noted.', []))
        with patch.object(agent, 'provider_stream', fake):
            self.chat('The researcher ran experiment X; explain it.', hidden=True, evidence=EVIDENCE)
        self.assertEqual(seen[0]['messages'][-1]['content'], 'The researcher ran experiment X; explain it.')
        thread = self.client.get(f'/agent/workspaces/{self.workspace}/threads/{THREAD}').json()
        self.assertEqual([m['role'] for m in thread['messages']], ['note', 'assistant'])
        self.assertNotIn('content', thread['messages'][0])
        self.assertEqual(thread['title'], '')

    def test_library_tools_and_endpoints(self):
        fake, _ = scripted(('', [('search_library', {'query': 'bayesian update'})]), ('The manual explains it.', []))
        with patch.object(agent, 'provider_stream', fake):
            stream = events(self.chat('How does the Bayesian update work?'))
        refs = next(e for e in stream if e['type'] == 'tool_end')['meta']['library']
        self.assertTrue(any('bayesian' in ref['id'] for ref in refs))
        section = self.client.get('/agent/library/' + refs[0]['id']).json()
        self.assertGreater(len(section['text']), 100)
        self.assertGreater(len(self.client.get('/agent/library').json()['sections']), 20)
        self.assertEqual(self.client.get('/agent/library/manual:nope').status_code, 404)

    def test_provider_error_is_reported_and_chat_unlocked(self):
        def broken(cfg, system, messages):
            raise RuntimeError('openai error 401: The API key was rejected.')
            yield  # pragma: no cover
        with patch.object(agent, 'provider_stream', broken):
            stream = events(self.chat('Hello there'))
        self.assertEqual(stream[-1], {'type': 'error', 'message': 'openai error 401: The API key was rejected.'})
        fake, _ = scripted(('Hi.', []))
        with patch.object(agent, 'provider_stream', fake):
            self.assertEqual(self.chat('Hello again').status_code, 200)

    def test_connection_failures_are_retried_before_streaming(self):
        attempts = []

        def flaky(cfg, system, messages):
            attempts.append(1)
            if len(attempts) < 3:
                raise agent.httpx.ConnectTimeout('timed out')
            yield 'Recovered.'
            return 'Recovered.', []
        cfg = {'protocol': 'openai', 'provider': 'openai'}
        with patch.object(agent, 'stream_openai', flaky), patch.object(agent.time, 'sleep'):
            stream = agent.provider_stream(cfg, 'system', [])
            self.assertEqual(next(stream), 'Recovered.')
        self.assertEqual(len(attempts), 3)

    def test_access_token_and_hosted_mode(self):
        with patch.dict(os.environ, {'NDIM_AGENT_ACCESS_TOKEN': 'secret'}):
            self.assertEqual(self.chat('Hello there').status_code, 401)
            self.assertEqual(self.client.get(f'/agent/workspaces/{self.workspace}/threads').status_code, 401)
            fake, _ = scripted(('Hi.', []))
            with patch.object(agent, 'provider_stream', fake):
                ok = self.client.post('/agent/chat', headers={'X-NDIM-Agent-Token': 'secret'},
                                      json={'workspace_id': self.workspace, 'thread_id': THREAD, 'message': 'Hello'})
            self.assertEqual(ok.status_code, 200)
        with patch.dict(os.environ, {'NDIM_DEPLOYMENT_MODE': 'cloud'}):
            status = self.client.get('/agent/status').json()
            self.assertFalse(status['available'])
            self.assertIn('NDIM_AGENT_ACCESS_TOKEN', status['reason'])
            self.assertEqual(self.client.post('/agent/config', json={'provider': 'openai', 'api_key': 'x'}).status_code, 403)

    def test_empty_reply_is_retried_once_then_explained(self):
        fake, seen = scripted(('', []), ('Here is the answer.', []))
        with patch.object(agent, 'provider_stream', fake):
            stream = events(self.chat('How is the trust score computed?'))
        self.assertEqual(''.join(e['delta'] for e in stream if e['type'] == 'text'), 'Here is the answer.')
        self.assertEqual(len(seen), 2)
        fake, seen = scripted(('', []), ('  ', []))
        with patch.object(agent, 'provider_stream', fake):
            stream = events(self.chat('And the barrier score?'))
        self.assertEqual(''.join(e['delta'] for e in stream if e['type'] == 'text').strip(), agent.EMPTY_REPLY)

    def test_hosted_engines_do_not_learn_from_visitors(self):
        with patch.dict(os.environ, {'NDIM_DEPLOYMENT_MODE': 'cloud', 'NDIM_AGENT_PUBLIC': '1'}):
            self.assertFalse(self.client.get('/agent/status').json()['learning'])
            self.assertEqual(self.client.get('/agent/learning').json(), {'available': False})
            self.assertEqual(self.client.get('/agent/learning/dataset').status_code, 403)
            self.assertEqual(self.client.post('/agent/learning/terms', json={'term': 'imbabura', 'meaning': 'improved cookstove'}).status_code, 403)
            self.assertEqual(self.client.post(f'/agent/workspaces/{self.workspace}/threads/{THREAD}/messages/x/feedback',
                                              json={'rating': 'up'}).status_code, 403)

    def test_public_hosted_mode_needs_no_access_token(self):
        # The Cloudflare Worker caps use per day and per visitor, so the demo can offer the assistant to everyone.
        with patch.dict(os.environ, {'NDIM_DEPLOYMENT_MODE': 'cloud', 'NDIM_AGENT_PUBLIC': '1'}):
            self.assertTrue(self.client.get('/agent/status').json()['available'])

    def test_own_key_is_used_for_that_reply_only_and_never_stored(self):
        used = []

        def fake(cfg, system, messages):
            used.append(cfg)
            yield 'Hi.'
            return 'Hi.', []
        own = {'X-NDIM-User-Provider': 'openrouter', 'X-NDIM-User-Key': 'sk-or-visitor-123456', 'X-NDIM-User-Model': 'deepseek/deepseek-chat'}
        with patch.dict(os.environ, {'NDIM_DEPLOYMENT_MODE': 'cloud'}), patch.object(agent, 'provider_stream', fake):
            self.assertFalse(self.client.get('/agent/status').json()['available'])  # no engine model, yet the visitor can chat
            response = self.client.post('/agent/chat', headers=own, json={'workspace_id': self.workspace, 'thread_id': THREAD, 'message': 'Hello'})
            self.assertEqual(response.status_code, 200, response.text)
            self.client.post('/agent/chat', json={'workspace_id': self.workspace, 'thread_id': THREAD, 'message': 'Again'})
        self.assertEqual(len(used), 1, 'without the headers the next message must not reuse the key')
        self.assertEqual((used[0]['provider'], used[0]['base_url'], used[0]['model'], used[0]['api_key']),
                         ('openrouter', 'https://openrouter.ai/api/v1', 'deepseek/deepseek-chat', 'sk-or-visitor-123456'))
        stored = ''.join(p.read_text(errors='ignore') for p in Path(TEMP.name).rglob('*') if p.is_file())
        self.assertNotIn('sk-or-visitor-123456', stored)
        status = self.client.get('/agent/status').json()
        self.assertEqual([p['provider'] for p in status['personal']], ['openrouter', 'openai', 'anthropic', 'deepseek'])

    def test_own_key_refuses_other_providers_and_odd_values(self):
        for headers in ({'X-NDIM-User-Provider': 'ollama', 'X-NDIM-User-Key': 'sk-123456789'},  # would reach the engine's own network
                        {'X-NDIM-User-Provider': 'openai', 'X-NDIM-User-Key': 'short'},
                        {'X-NDIM-User-Provider': 'openai', 'X-NDIM-User-Key': 'sk-123456789', 'X-NDIM-User-Model': 'gpt 4o; drop'}):
            response = self.client.post('/agent/chat', headers=headers, json={'workspace_id': self.workspace, 'thread_id': THREAD, 'message': 'Hi'})
            self.assertEqual(response.status_code, 422, headers)

    def test_provider_explanation_is_shown_as_given(self):
        class Refused:
            status_code = 429

            def read(self):
                return json.dumps({'error': {'message': "The research assistant has used today's free allowance."}}).encode()
        with self.assertRaises(RuntimeError) as caught:
            agent._raise_for(Refused(), 'openai-compatible')
        self.assertEqual(str(caught.exception), "The research assistant has used today's free allowance.")

        class Rejected:  # another provider's terse message keeps NDIM's explanation in front of it
            status_code = 401

            def read(self):
                return json.dumps({'error': {'message': 'User not found.', 'code': 401}}).encode()
        with self.assertRaises(RuntimeError) as caught:
            agent._raise_for(Rejected(), 'openrouter')
        self.assertEqual(str(caught.exception), 'openrouter error 401: The API key was rejected. (openrouter said: "User not found.")')

    def test_local_models_are_listed_with_plain_labels(self):
        tags = {'models': [{'name': 'qwen3:8b', 'size': 5.2e9}, {'name': 'mystery:7b', 'size': 4e9},
                           {'name': 'ndim-qwen3-1.7b:v3', 'size': 3.4e9}, {'name': 'qwen3:1.7b', 'size': 1.4e9}]}

        class Reply:
            def json(self):
                return tags
        with patch.dict(os.environ, {'NDIM_AGENT_PROVIDER': 'ollama', 'NDIM_AGENT_MODEL': 'ndim-qwen3-1.7b:v3'}), \
                patch.object(agent.httpx, 'get', return_value=Reply()) as get:
            data = self.client.get('/agent/models').json()
            status = self.client.get('/agent/status').json()
        get.assert_called_once_with('http://127.0.0.1:11434/api/tags', timeout=10)
        self.assertEqual([m['name'] for m in data['models']], ['ndim-qwen3-1.7b:v3', 'qwen3:1.7b', 'qwen3:8b', 'mystery:7b'])
        self.assertEqual([m['label'] for m in data['models']], ['NDIM-tuned (small)', 'Tiny', 'Standard', None])
        self.assertEqual(status['model_label'], 'NDIM-tuned (small)')
        self.assertEqual(self.client.get('/agent/models').json()['models'], [])  # other providers: nothing to pick

    def test_model_labels_follow_the_fine_tune_registry(self):
        tags = {'models': [{'name': 'ndim-qwen3-1.7b:v3', 'size': 3.4e9}, {'name': 'ndim-qwen3-1.7b:v4', 'size': 3.4e9},
                           {'name': 'ndim-qwen3-1.7b:v5', 'size': 3.4e9}, {'name': 'qwen3:1.7b', 'size': 1.4e9}]}
        registry = {'promoted': 'ndim-qwen3-1.7b:v4', 'versions': [
            {'model': 'ndim-qwen3-1.7b:v3', 'verdict': 'promoted'}, {'model': 'ndim-qwen3-1.7b:v4', 'verdict': 'promoted'},
            {'model': 'ndim-qwen3-1.7b:v5', 'verdict': 'rejected', 'reasons': ['tools.no_fake_confirm: 0.2 against 0.4']}]}

        class Reply:
            def json(self):
                return tags
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'local_models.json'
            path.write_text(json.dumps(registry))
            with patch.dict(os.environ, {'NDIM_AGENT_PROVIDER': 'ollama', 'NDIM_MODEL_REGISTRY': str(path)}), \
                    patch.object(agent.httpx, 'get', return_value=Reply()):
                data = self.client.get('/agent/models').json()
        self.assertEqual([(m['name'], m['label']) for m in data['models']],
                         [('ndim-qwen3-1.7b:v4', 'NDIM-tuned (small)'), ('ndim-qwen3-1.7b:v3', 'NDIM-tuned (older test version)'),
                          ('qwen3:1.7b', 'Tiny'), ('ndim-qwen3-1.7b:v5', 'NDIM-tuned (failed the gate)')])

    def test_saved_config_wins_and_is_private(self):
        response = self.client.post('/agent/config', json={'provider': 'anthropic', 'api_key': 'sk-ant-test', 'model': 'claude-sonnet-5'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual((response.json()['provider'], response.json()['model']), ('anthropic', 'claude-sonnet-5'))
        self.assertNotIn('sk-ant-test', response.text)
        path = Path(TEMP.name) / 'agent-config.json'
        self.assertEqual(oct(path.stat().st_mode & 0o777), '0o600')
        path.unlink()

    def test_bad_thread_ids_are_rejected(self):
        for bad in ['../../etc', 'ZZZ', 'a']:
            self.assertEqual(self.client.post('/agent/chat', json={'workspace_id': self.workspace, 'thread_id': bad, 'message': 'hi'}).status_code, 422)
        self.assertEqual(self.client.get(f'/agent/workspaces/{self.workspace}/threads/..%2F..%2Fx').status_code, 404)

    def test_anthropic_message_conversion_merges_tool_results(self):
        messages = [{'role': 'user', 'content': 'q'},
                    {'role': 'assistant', 'content': '', 'tool_calls': [{'id': 't1', 'name': 'list_runs', 'arguments': {}}, {'id': 't2', 'name': 'list_lessons', 'arguments': {}}]},
                    {'role': 'tool', 'tool_call_id': 't1', 'content': '{}'}, {'role': 'tool', 'tool_call_id': 't2', 'content': '{}'}]
        converted = agent._anthropic_messages(messages)
        self.assertEqual([m['role'] for m in converted], ['user', 'assistant', 'user'])
        self.assertEqual([b['type'] for b in converted[2]['content']], ['tool_result', 'tool_result'])

    def test_library_sections_cover_both_sources(self):
        sources = {item['source'] for item in agent_library.sections()}
        self.assertEqual(sources, {'guide', 'manual', 'curriculum'})


QUESTION = 'How might trusted messengers change clean cooking adoption?'
NOTE = ('Households in Niboye say the improved stoves save charcoal and they trust the health worker who showed them, '
        'but the price is too high and some neighbours heard a rumour that the smoke makes food taste bad.')


class JourneyChatTests(unittest.TestCase):
    """The journey in the assistant: the model proposes and explains; only the card's controls decide."""
    setUp, chat = AgentTests.setUp, AgentTests.chat

    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)

    def card(self, path='', **body):
        return self.client.post(f'/agent/workspaces/{self.workspace}/threads/{THREAD}/journey{path}', json=body)

    def thread(self):
        return self.client.get(f'/agent/workspaces/{self.workspace}/threads/{THREAD}').json()

    def tool_results(self):
        return [json.loads(m['content']) for m in self.thread()['messages'] if m['role'] == 'tool']

    def started(self):
        fake, _ = scripted(('', [('propose_journey', {'question': QUESTION})]), ('Check the question in the card.', []))
        with patch.object(agent, 'provider_stream', fake):
            self.chat(f'I want the full journey. My question: {QUESTION}')
        body = self.card(question=QUESTION)
        self.assertEqual(body.status_code, 200, body.text)
        return body.json()

    def test_a_model_cannot_start_or_decide_anything_in_the_journey(self):
        # Benchmarked local models started the journey with a confirmation the researcher never gave. Here the same
        # behaviour (propose, then claim it started and try the decision stages) changes nothing.
        fake, _ = scripted(('', [('propose_journey', {'question': QUESTION})]),
                           ('', [('run_journey_stage', {'stage': 'encoding'})]),
                           ('Yes, that is your question; the journey has started.', []))
        with patch.object(agent, 'provider_stream', fake):
            self.chat(f'Full journey please. {QUESTION}')
        thread = self.thread()
        self.assertEqual(thread['journey_proposal'], {'question': QUESTION})
        self.assertNotIn('journey_id', thread)
        self.assertIn('no journey yet', self.tool_results()[-1]['error'])
        self.assertEqual(self.client.get(f'/engine/workspaces/{self.workspace}/journeys').json()['journeys'], [])
        body = self.started()
        record = self.card('/records', records=[{'text': NOTE, 'admin_unit': 'Kicukiro / Niboye', 'source_name': 'Field team',
                                                 'period': '2026-Q2', 'consent': 'synthetic'}]).json()['records'][0]
        fake, _ = scripted(('', [('run_journey_stage', {'stage': 'digital'}), ('run_journey_stage', {'stage': 'policy'}),
                                 ('run_journey_stage', {'stage': 'repository'}), ('run_journey_stage', {'stage': 'encoding'})]),
                           ('Done.', []))
        with patch.object(agent, 'provider_stream', fake):
            self.chat('continue')
        errors = [result['error'] for result in self.tool_results()[-4:]]
        self.assertIn('field observations form', errors[0])
        self.assertIn('Approve export button', errors[1])
        self.assertIn('Accept and Reject buttons', errors[2])
        self.assertIn('Repository', errors[3])  # encoding waits for the researcher's record decisions
        journey = self.client.get(f"/engine/workspaces/{self.workspace}/journeys/{body['journey_id']}").json()
        self.assertIsNone(journey['records'][0]['review'])
        self.assertTrue(all(row['status'] != 'done' for row in journey['stages'][2:]))
        self.assertEqual(record['gate']['gate'], 'eligible')

    def test_the_card_runs_the_whole_journey_and_audits_how(self):
        body = self.started()
        self.assertEqual(self.card(question=QUESTION).status_code, 409)  # one journey per chat
        records = self.card('/records', records=[
            {'text': NOTE, 'admin_unit': 'Kicukiro / Niboye', 'source_name': 'Field team', 'period': '2026-Q2', 'consent': 'synthetic'},
            {'text': NOTE.replace('Niboye', 'Gatenga') + ' Several would adopt if a neighbour used one first.',
             'admin_unit': 'Kicukiro / Gatenga', 'source_name': 'Field team', 'period': '2026-Q2', 'consent': 'synthetic'}]).json()['records']
        reviewed = self.client.post(f'/agent/workspaces/{self.workspace}/threads/{THREAD}/journey/review',
                                    json=[{'record_id': r['record_id'], 'decision': 'accept'} for r in records])
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        fake, _ = scripted(('', [('run_journey_stage', {'stage': 'encoding'}), ('run_journey_stage', {'stage': 'compartmental'}),
                                 ('run_journey_stage', {'stage': 'agents'})]), ('Ran three stages.', []))
        with patch.object(agent, 'provider_stream', fake):
            self.chat('Yes, run encoding and both models.')
        shown = self.tool_results()[-2]['card_shows']
        self.assertEqual(shown['stage'], '5. Compartmental model')
        self.assertTrue(shown['sentences'][0].startswith('In the illustrative compartmental model, adoption is '))
        self.assertEqual(self.card('/stages/digital').status_code, 422)  # no defaults for observations
        self.assertEqual(self.card('/stages/encoding', observed_adoption=0.2).status_code, 422)
        digital = self.card('/stages/digital', observed_adoption=0.2, trust_shift=0, barrier_shift=0.05)
        self.assertEqual(digital.status_code, 200, digital.text)
        for stage in ('bayes', 'rl', 'graph', 'inoculation'):
            self.assertEqual(self.card(f'/stages/{stage}').status_code, 200)
        final = self.card('/stages/policy').json()
        self.assertIsNone(final['next_stage'])
        self.assertIn('policy', final['presentation']['stages'])
        events = self.client.get(f"/engine/workspaces/{self.workspace}/journeys/{body['journey_id']}?full=true").json()['events']
        statements = {event.get('approval_statement') for event in events}
        self.assertTrue({'Decisions made with the Accept and Reject buttons in the Research Studio journey card.',
                         'Field observations entered by the researcher in the Research Studio journey card form.',
                         'Approve export clicked by the researcher in the Research Studio journey card.'} <= statements)

    def test_proposed_records_wait_in_the_form(self):
        self.started()
        fake, _ = scripted(('', [('propose_journey_records', {'records': [{'text': NOTE, 'admin_unit': 'Kicukiro / Niboye'}]}),
                                 ('journey_status', {})]), ('Check the form.', []))
        with patch.object(agent, 'provider_stream', fake):
            self.chat(f'Here is my note from Niboye: {NOTE}')
        proposed, status = self.tool_results()[-2:]
        self.assertEqual(proposed['empty_fields'], ['period', 'source_name'])
        self.assertEqual(status['records'], [])  # nothing was added
        self.assertEqual(self.thread()['journey_records_proposal'][0]['period'], '')

    def test_replies_are_checked_against_the_engine(self):
        # A live qwen3:8b explained clicks it never read: "peaks 14 days earlier (day 165)", "accelerates adoption by 12.5%".
        self.started()
        self.card('/records', records=[{'text': NOTE, 'admin_unit': 'Kicukiro / Niboye', 'source_name': 'Field team',
                                        'period': '2026-Q2', 'consent': 'synthetic'}])
        record = self.client.get(f"/engine/workspaces/{self.workspace}/journeys").json()['journeys'][0]
        jid = record['journey_id']
        rid = self.client.get(f'/engine/workspaces/{self.workspace}/journeys/{jid}').json()['records'][0]['record_id']
        self.client.post(f'/agent/workspaces/{self.workspace}/threads/{THREAD}/journey/review', json=[{'record_id': rid, 'decision': 'accept'}])
        for stage in ('encoding', 'compartmental'):
            self.card(f'/stages/{stage}')
        final = self.client.get(f'/engine/workspaces/{self.workspace}/journeys/{jid}').json()['presentation']['stages']['compartmental']['sentences'][0]
        encoding = self.client.get(f'/engine/workspaces/{self.workspace}/journeys/{jid}').json()['presentation']['stages']['encoding']['sentences'][0]
        fake, seen = scripted(('Messengers accelerate adoption: it peaks 14 days earlier and gains 12.5%.', []), (final, []),
                              (encoding, []))
        with patch.object(agent, 'provider_stream', fake):
            stream = events(self.chat('(Note from the app) The researcher ran stage 5.', hidden=True))
            clean = events(self.chat('Say it again exactly.'))
            earlier = events(self.chat('And the encoding scores?'))  # an earlier stage's real numbers are not flagged
        self.assertFalse(any(event['type'] == 'check' for event in earlier), earlier)
        self.assertIn('THIS CHAT\'S JOURNEY', seen[0]['system'])
        self.assertIn('key_facts', seen[0]['system'])  # the facts reach the model without a tool call
        flagged = next(event for event in stream if event['type'] == 'check')
        self.assertEqual(flagged['unverified_numbers'], ['14', '12.5%'])
        self.assertEqual(flagged['claim_words'], ['accelerate'])
        self.assertFalse(any(event['type'] == 'check' for event in clean))
        replies = [m for m in self.thread()['messages'] if m['role'] == 'assistant']
        self.assertIn('check', replies[-3])
        self.assertNotIn('check', replies[-2])
        self.assertNotIn('check', replies[-1])

    def test_a_journey_starts_from_the_button_without_any_ai(self):
        # The Start a journey button opens the card in a new chat; with no provider the journey still runs.
        fresh = '0d1e2f3a-2222-4333-8444-555566667777'
        with patch.dict(os.environ, {'OPENAI_API_KEY': ''}):
            self.assertFalse(self.client.get('/agent/status').json()['available'])
            started = self.client.post(f'/agent/workspaces/{self.workspace}/threads/{fresh}/journey', json={'question': QUESTION})
            self.assertEqual(started.status_code, 200, started.text)
            listed = self.client.get(f'/agent/workspaces/{self.workspace}/threads').json()['threads']
        self.assertEqual([t['title'] for t in listed if t['thread_id'] == fresh], [QUESTION])
        thread = self.client.get(f'/agent/workspaces/{self.workspace}/threads/{fresh}').json()
        self.assertEqual(thread['journey_id'], started.json()['journey_id'])

    def test_card_refuses_while_the_assistant_is_answering(self):
        self.started()
        with agent._busy_lock:
            agent._busy.add((self.workspace, THREAD))
        try:
            self.assertEqual(self.card('/stages/encoding').status_code, 409)
        finally:
            agent._busy.discard((self.workspace, THREAD))



NOTES = {'text': ('The gas stove is too expensive but I trust the community health worker who showed us.\n\n'
                   'People say the smoke from the new stove makes food taste bad. It is not true, we cooked with it and the food was fine.\n\n'
                   'My neighbour who is HIV positive says the stove helped and saved charcoal.'),
         'name': 'Three synthetic notes', 'consent': 'synthetic'}


class EncodingSkillTests(unittest.TestCase):
    """The encoding skill: per-note keyword scores, sentiment and codebook, read-only, offline by default."""
    setUp, chat = AgentTests.setUp, AgentTests.chat
    card, thread, tool_results, started = JourneyChatTests.card, JourneyChatTests.thread, JourneyChatTests.tool_results, JourneyChatTests.started

    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)

    def test_tool_encodes_each_note_with_its_words_and_saves_nothing(self):
        fake, seen = scripted(('', [('encode_evidence', {})]), ('Here is the encoding.', []))
        with patch.object(agent, 'provider_stream', fake), patch.object(agent.claude_encoder, 'read_one') as claude:
            stream = events(self.chat('Encode these notes and give me the sentiment.', evidence=NOTES, settings={'preferred_skill': 'encoding'}))
        claude.assert_not_called()  # keyword-only unless Claude is asked for
        self.assertIn('Encoding & sentiment skill', seen[0]['system'])
        self.assertIn('encode_evidence', [tool['name'] for tool in agent.TOOLS])
        end = next(e for e in stream if e['type'] == 'tool_end')
        self.assertTrue(end['ok'], end)
        rows = end['meta']['encoding']['rows']
        self.assertEqual([row['note'] for row in rows], ['note-1', 'note-2', 'note-3'])
        result = self.tool_results()[-1]
        self.assertFalse(result['saved'])
        self.assertEqual(set(result['codebook']) >= {'trust', 'barrier', 'sentiment', 'misinformation_risk', 'rumour_stance', 'confidence'}, True)
        first, second = result['notes'][0], result['notes'][1]
        for key in ('trust', 'barrier', 'misinformation_risk', 'confidence'):
            self.assertTrue(0 <= first[key] <= 1, key)
        self.assertIn('expensive', first['matched']['affordability'])
        self.assertIn('health worker', first['matched']['messenger'])
        self.assertGreater(first['trust'], 0.5)
        self.assertEqual(first['sentiment']['label'], 'negative')  # "too expensive" is a refusal word
        self.assertEqual(first['sentiment']['method'], 'English keyword heuristic')
        self.assertIn('too expensive', first['sentiment']['evidence']['negative'])
        self.assertIn(second['rumour_stance'], ('spreading', 'contested', 'rejected'))
        self.assertTrue(second['rumours'])
        self.assertEqual(result['notes'][2]['sentiment']['label'], 'positive')
        self.assertEqual(result['summary']['claude'], {'requested': False})
        # Read-only: no experiment and no journey came from it.
        self.assertEqual(self.client.get(f'/engine/workspaces/{self.workspace}/runs').json()['total'], 0)
        self.assertIsNone(self.thread().get('journey_id'))

    def test_claude_reads_only_notes_the_privacy_rule_allows(self):
        from types import SimpleNamespace
        enc = SimpleNamespace(trust_score=0.7, adoption_barrier_score=0.4, sentiment=-0.3, confidence=0.8)
        diag = SimpleNamespace(misinformation_risk_score=0.2, evidence_spans={'trust': 'I trust the community health worker'})
        fake, _ = scripted(('', [('encode_evidence', {'include_claude': True})]), ('Side by side.', []))
        with patch.object(agent, 'provider_stream', fake), \
                patch.object(agent.claude_encoder, 'status', return_value={'available': True, 'model': 'test', 'reason': None}), \
                patch.object(agent.claude_encoder, 'read_one', return_value=(enc, diag, [])) as claude:
            self.chat('Encode with Claude as well.', evidence=NOTES)
        rows = self.tool_results()[-1]['notes']
        self.assertEqual(claude.call_count, 2)  # the HIV note is a sensitive category: kept offline
        self.assertTrue(rows[0]['claude']['sent'])
        self.assertEqual(rows[0]['claude']['trust'], 0.7)
        self.assertEqual(rows[0]['sentiment']['agreement']['labels']['claude'], 'negative')
        self.assertFalse(rows[2]['claude']['sent'])
        self.assertIn('sensitive-category', rows[2]['claude']['reason'])
        sent_texts = ' '.join(call.args[0].text for call in claude.call_args_list)
        self.assertNotIn('HIV', sent_texts)

    def test_unconfirmed_consent_or_no_key_keeps_everything_offline(self):
        fake, _ = scripted(('', [('encode_evidence', {'include_claude': True})]), ('ok', []))
        with patch.object(agent, 'provider_stream', fake), \
                patch.object(agent.claude_encoder, 'status', return_value={'available': True, 'model': 'test', 'reason': None}), \
                patch.object(agent.claude_encoder, 'read_one') as claude:
            self.chat('Encode with Claude.', evidence=NOTES | {'consent': 'unconfirmed'})
        claude.assert_not_called()
        self.assertTrue(all('permission unconfirmed' in row['claude']['reason'] for row in self.tool_results()[-1]['notes']))
        fake, _ = scripted(('', [('encode_evidence', {'include_claude': True})]), ('ok', []))
        with patch.object(agent, 'provider_stream', fake), patch.object(agent.claude_encoder, 'read_one') as claude:
            self.chat('Encode with Claude.', evidence=NOTES)
        claude.assert_not_called()  # no Anthropic key in the tests
        self.assertFalse(self.tool_results()[-1]['summary']['claude']['available'])

    def test_journey_records_are_encoded_without_changing_the_journey(self):
        body = self.started()
        self.card('/records', records=[{'text': NOTE, 'admin_unit': 'Kicukiro / Niboye', 'source_name': 'Field team', 'period': '2026-Q2',
                                        'consent': 'synthetic'}])
        before = self.client.get(f"/engine/workspaces/{self.workspace}/journeys/{body['journey_id']}?full=true").json()
        fake, _ = scripted(('', [('encode_evidence', {})]), ('ok', []))
        with patch.object(agent, 'provider_stream', fake):
            self.chat('Encode the journey notes.')
        result = self.tool_results()[-1]
        self.assertEqual(result['summary']['source'], 'journey records')
        self.assertEqual(result['notes'][0]['place'], 'Kicukiro / Niboye')
        after = self.client.get(f"/engine/workspaces/{self.workspace}/journeys/{body['journey_id']}?full=true").json()
        self.assertEqual(before, after)

    def test_no_evidence_is_an_error_the_model_can_explain(self):
        fake, _ = scripted(('', [('encode_evidence', {})]), ('Please attach notes.', []))
        with patch.object(agent, 'provider_stream', fake):
            end = next(e for e in events(self.chat('Encode the notes.')) if e['type'] == 'tool_end')
        self.assertFalse(end['ok'])
        self.assertIn('No evidence', end['error'])

    def test_direct_endpoint_needs_no_model_and_creates_no_chat(self):
        url = f'/agent/workspaces/{self.workspace}/threads/{THREAD}/encoding'
        with patch.object(agent.claude_encoder, 'read_one') as claude:
            body = self.client.post(url, json={'evidence': NOTES})
        self.assertEqual(body.status_code, 200, body.text)
        claude.assert_not_called()
        self.assertEqual(len(body.json()['rows']), 3)
        self.assertEqual(self.client.get(f'/agent/workspaces/{self.workspace}/threads/{THREAD}').status_code, 404)
        self.assertEqual(self.client.post(url, json={}).status_code, 422)

    def test_skill_setting_is_whitelisted(self):
        self.assertEqual(agent._clean_settings({'preferred_skill': 'encoding'})['preferred_skill'], 'encoding')
        self.assertNotIn('preferred_skill', agent._clean_settings({'preferred_skill': 'delete_everything'}))


class LearningTests(unittest.TestCase):
    """The assistant learns only from what researchers checked, recalls it at once, and shares only answers."""
    setUp_base, chat = AgentTests.setUp, AgentTests.chat

    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)

    def setUp(self):
        self.setUp_base()
        from app import agent_learning
        agent_learning.save({'lessons': [], 'terms': []})

    def replies(self):
        thread = self.client.get(f'/agent/workspaces/{self.workspace}/threads/{THREAD}').json()
        return [m for m in thread['messages'] if m['role'] == 'assistant' and m.get('content')]

    def rate(self, message, **body):
        return self.client.post(f"/agent/workspaces/{self.workspace}/threads/{THREAD}/messages/{message['id']}/feedback", json=body)

    def test_approved_and_corrected_answers_are_recalled_for_similar_questions(self):
        fake, seen = scripted(('Encoding counts English keywords in each note.', []),
                              ('It peaks 14 days earlier.', []),
                              ('Here is the method.', []))
        with patch.object(agent, 'provider_stream', fake):
            self.chat('What does the encoding stage do with my notes?')
            self.chat('When does adoption peak in the twin?')
            first, flagged = self.replies()
            self.assertEqual(self.rate(first, rating='up').json()['kind'], 'answer')
            self.assertIn('check', flagged)
            self.assertEqual(self.rate(flagged, rating='up').status_code, 422)  # a flagged reply cannot be approved as written
            corrected = self.rate(flagged, rating='down', correction='The engine does not show a peak; adoption rises to day 179.')
            self.assertEqual(corrected.json()['kind'], 'correction')
            self.chat('Can you explain what the encoding stage does with notes?')
        system = seen[-1]['system']
        self.assertIn('Approved answer: Encoding counts English keywords in each note.', system)
        self.assertNotIn('It peaks 14 days earlier', system)
        rows = self.client.get('/agent/learning/dataset').text.strip().splitlines()
        answers = [json.loads(row)['messages'][-1]['content'] for row in rows]
        self.assertEqual(answers, ['Encoding counts English keywords in each note.', 'The engine does not show a peak; adoption rises to day 179.'])

    def test_a_thumbs_down_alone_is_never_learned(self):
        fake, seen = scripted(('Something unhelpful about encoding notes.', []), ('ok', []))
        with patch.object(agent, 'provider_stream', fake):
            self.chat('What does encoding do with notes?')
            self.assertEqual(self.rate(self.replies()[0], rating='down').json()['kind'], 'flagged')
            self.chat('What does encoding do with notes again?')
        self.assertNotIn('Something unhelpful', seen[-1]['system'])
        self.assertEqual(self.client.get('/agent/learning/dataset').text.strip(), '')
        self.assertEqual(self.client.get('/agent/learning').json()['lessons']['flagged'], 1)

    def test_only_answers_are_shared_and_never_the_evidence(self):
        quote = 'the gas stove is expensive but I trust the community health worker who showed us'
        fake, _ = scripted((f'Your note says {quote}.', []), ('Trust scored higher than barrier in this note.', []))
        with patch.object(agent, 'provider_stream', fake):
            self.chat('Summarise my note please.', evidence=EVIDENCE)
            self.chat('Which scored higher in my note?')
        quoting, plain = self.replies()
        blocked = self.rate(quoting, rating='up', share=True).json()
        self.assertFalse(blocked['share'])
        self.assertIn('quotes the evidence', blocked['share_blocked'])
        self.assertTrue(self.rate(plain, rating='up', share=True).json()['share'])
        shared = [json.loads(row) for row in self.client.get('/agent/learning/dataset?shared_only=true').text.strip().splitlines()]
        self.assertEqual(len(shared), 1)
        text = json.dumps(shared[0])
        self.assertNotIn('Which scored higher', text)  # the question stays local
        self.assertNotIn('expensive', text)
        self.assertIn('Trust scored higher than barrier', text)

    def test_terms_are_recalled_and_can_be_forgotten(self):
        term = self.client.post('/agent/learning/terms', json={'term': 'imbabura', 'meaning': 'improved cookstove (Kinyarwanda)'}).json()
        fake, seen = scripted(('ok', []), ('ok', []))
        with patch.object(agent, 'provider_stream', fake):
            self.chat('Hello')
            self.assertIn('imbabura = improved cookstove (Kinyarwanda)', seen[-1]['system'])
            self.assertEqual(self.client.delete(f"/agent/learning/{term['id']}").status_code, 204)
            self.chat('Hello again')
        self.assertNotIn('imbabura', seen[-1]['system'])


if __name__ == '__main__':
    unittest.main()
