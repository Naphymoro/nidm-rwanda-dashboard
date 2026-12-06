"""Claude as NDIM's reader and assistant, tested without network access: Claude is replaced by scripted answers.

Covers the journey's encoder choice (keyword by default; Claude only for accepted records with research or synthetic
permission and no personal-data flag; keyword fallback with a reason), the quote check, the shared inoculation
formulas, and the assistant's Claude stream (reasoning blocks replayed unchanged, refusals reported, blocks never
sent to the page).
"""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
TEMP = tempfile.TemporaryDirectory(prefix='nidm-claude-tests-')
os.environ['NDIM_DATA_DIR'] = TEMP.name
os.environ.pop('DATABASE_URL', None)
os.environ.pop('NDIM_REQUIRE_DATABASE', None)
os.environ.pop('ANTHROPIC_API_KEY', None)
from fastapi.testclient import TestClient
from app import agent, claude_encoder
from app.inoculation import diagnose_inoculation_rule_based, intervention_parameters
from app.main import app
from app.schemas import NarrativeMetadata, NarrativeRecord

NOTE_A = ('Households in Niboye say the improved stoves save charcoal and they trust the health worker who showed them, '
          'but the price is too high and some neighbours heard a rumour that the smoke makes food taste bad.')
NOTE_B = ('In Gatenga the cooperative leader explained the subsidy, yet families worry about repair costs and whether '
          'spare parts can be found nearby. Several said they would adopt if a neighbour they trust used one first.')
NOTE_PII = ('In Kimironko a mother said the stove saved money; call her on 0788 123 456 for the follow-up interview '
            'about how often the family still cooks with charcoal at night.')
APPROVAL = 'Yes, I approve these decisions as reviewed.'


def reading(**changes):
    values = dict(themes=['affordability', 'trust'], sentiment=0.2, trust_score=0.7, trust_quote='they trust the health worker',
                  adoption_barrier_score=0.65, barrier_quote='the price is too high', confidence=0.8, uncertainty_reason='',
                  threat_type='safety_misinformation', misinformation_mechanism='rumor',
                  threat_quote='the smoke makes food taste bad', source_actor='neighbours', susceptible_group='households',
                  psychological_trigger='taste and habit', threat_recognition=0.5, misinformation_risk=0.4, identity_threat=0.1,
                  reactance_risk=0.2, cultural_sensitivity=0.2, refutability=0.7, trusted_messenger='health worker',
                  messenger_quote='the health worker who showed them', trusted_messenger_fit=0.8, narrative_resilience=0.6,
                  weak_dose_claim='Some say the smoke changes the taste of food.',
                  refutational_preemption='Improved stoves make less smoke; cooks can taste the difference at a demonstration.',
                  counter_narrative='Taste it yourself at the next demonstration.', booster_needed=False)
    return claude_encoder.Reading(**(values | changes))


def note(text='A note.'):
    return NarrativeRecord(narrative_id='n1', text=text, metadata=NarrativeMetadata(source_type='field_note', country='Rwanda'))


class QuoteAndFormulaTests(unittest.TestCase):
    def test_grounded_accepts_verbatim_and_rejects_invented(self):
        self.assertEqual(claude_encoder.grounded('the price is  too HIGH', NOTE_A), 'the price is  too HIGH')
        self.assertEqual(claude_encoder.grounded('“the price is too high”', NOTE_A), 'the price is too high')
        self.assertIsNone(claude_encoder.grounded('the government banned charcoal', NOTE_A))
        self.assertIsNone(claude_encoder.grounded('', NOTE_A))
        self.assertEqual(claude_encoder.grounded('saved money', 'Original text', 'They saved money.'), 'saved money')

    def test_invented_quote_is_removed_and_confidence_lowered(self):
        encoded, diagnosis, removed = claude_encoder.to_engine(reading(threat_quote='the stove explodes at night'), note(NOTE_A), NOTE_A, None)
        self.assertEqual(removed, ['threat_quote'])
        self.assertAlmostEqual(encoded.confidence, 0.65)
        self.assertIsNone(diagnosis.evidence_spans['threat'])
        self.assertEqual(diagnosis.evidence_spans['barrier'], 'the price is too high')
        self.assertIn('not found in the note', encoded.model_notes)

    def test_claude_scores_use_the_same_lever_formulas(self):
        _, diagnosis, _ = claude_encoder.to_engine(reading(), note(NOTE_A), NOTE_A, None)
        self.assertEqual(diagnosis.diagnosis_mode, 'claude')
        self.assertEqual(diagnosis.intervention_parameters, intervention_parameters(0.5, 0.4, 0.7, 0.8, 0.6, 0.2, 0.2))
        self.assertEqual(diagnosis.human_review_status, 'requires_review')

    def test_out_of_range_scores_are_clamped(self):
        encoded, diagnosis, _ = claude_encoder.to_engine(reading(trust_score=1.4, sentiment=-3, refutability=-0.2), note(NOTE_A), NOTE_A, None)
        self.assertEqual((encoded.trust_score, encoded.sentiment, diagnosis.refutability_score), (1.0, -1.0, 0.0))

    def test_rule_based_diagnosis_still_uses_its_formulas(self):
        d = diagnose_inoculation_rule_based(note(NOTE_A))
        expected = intervention_parameters(d.threat_recognition_score, d.misinformation_risk_score, d.refutability_score,
                                           d.trusted_messenger_fit_score, d.narrative_resilience_score, d.reactance_risk_score,
                                           d.cultural_sensitivity_score)
        for key, value in d.intervention_parameters.items():
            self.assertAlmostEqual(value, expected[key], places=2)

    def test_hosted_engine_needs_opt_in(self):
        with patch.dict(os.environ, {'ANTHROPIC_API_KEY': 'sk-test', 'NDIM_DEPLOYMENT_MODE': 'cloud'}):
            self.assertFalse(claude_encoder.status()['available'])
            with patch.dict(os.environ, {'NDIM_CLAUDE_ENCODER_PUBLIC': '1'}):
                self.assertTrue(claude_encoder.status()['available'])
        self.assertIn('No Anthropic API key', claude_encoder.status()['reason'])


class ScriptedClient:
    """Stands in for anthropic.Anthropic in claude_encoder.read: records what was sent, answers from a script."""
    def __init__(self, answer):
        self.sent, self.answer = [], answer
        self.messages = SimpleNamespace(parse=self.parse)

    def parse(self, **kwargs):
        self.sent.append(kwargs)
        result = self.answer(kwargs)
        if isinstance(result, Exception):
            raise result
        return SimpleNamespace(stop_reason='end_turn', parsed_output=result)


class JourneyEncoderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)
        cls.client.__enter__()
        cls.ws = cls.client.post('/workspaces', json={'name': 'Claude test'}).json()['workspace_id']

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)

    def journey(self, encoder=None, records=None):
        body = {'question': 'How might trusted messengers change clean cooking adoption?'} | ({'encoder': encoder} if encoder else {})
        response = self.client.post(f'/engine/workspaces/{self.ws}/journeys', json=body)
        self.assertEqual(response.status_code, 201, response.text)
        base = f"/engine/workspaces/{self.ws}/journeys/{response.json()['journey_id']}"
        records = records or [(NOTE_A, 'Kicukiro / Niboye', 'research_use'), (NOTE_B, 'Kicukiro / Gatenga', 'synthetic')]
        added = self.client.post(f'{base}/evidence', json={'records': [
            {'text': text, 'admin_unit': place, 'source_name': 'Field team', 'period': '2026-Q2', 'consent': consent}
            for text, place, consent in records]}).json()
        review = self.client.post(f'{base}/review', json={'decisions': [{'record_id': r['record_id'], 'decision': 'accept'}
                                                                       for r in added['records']], 'approval_statement': APPROVAL})
        self.assertEqual(review.status_code, 200, review.text)
        return base, response.json()

    def encode(self, base):
        response = self.client.post(f'{base}/stages/encoding', json={})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_keyword_is_the_default_and_never_calls_claude(self):
        base, created = self.journey()
        self.assertEqual(created['encoder'], 'keyword')
        with patch.dict(os.environ, {'ANTHROPIC_API_KEY': 'sk-test'}), patch.object(claude_encoder, 'read_all') as read_all:
            body = self.encode(base)
        read_all.assert_not_called()
        self.assertNotIn('claude', body['output'])
        self.assertIn('keyword heuristic', body['presentation']['stages']['encoding']['sentences'][0])

    def test_claude_reads_only_sendable_records_and_keeps_keyword_for_the_rest(self):
        base, created = self.journey('claude', [(NOTE_A, 'Kicukiro / Niboye', 'research_use'),
                                                (NOTE_B, 'Kicukiro / Gatenga', 'unconfirmed'),
                                                (NOTE_PII, 'Gasabo / Kimironko', 'research_use')])
        self.assertEqual(created['encoder'], 'claude')
        fake = ScriptedClient(lambda kwargs: reading())
        with patch.dict(os.environ, {'ANTHROPIC_API_KEY': 'sk-test'}), patch.object(claude_encoder, '_client', return_value=fake):
            body = self.encode(base)
        out = body['output']
        self.assertEqual(len(fake.sent), 1, 'only the research_use record without personal data may be sent')
        sent = fake.sent[0]
        self.assertEqual(sent['model'], 'claude-haiku-5-5')
        self.assertIn(NOTE_A, sent['messages'][0]['content'])
        self.assertNotIn('temperature', sent)
        self.assertEqual(out['claude']['read'], 1)
        reasons = ' '.join(h['reason'] for h in out['claude']['held'])
        self.assertIn('permission unconfirmed', reasons)
        self.assertIn('personal-data flag', reasons)
        self.assertEqual([e['encoding_mode'] for e in out['encoded']], ['ai', 'manual', 'manual'])
        self.assertEqual(out['diagnoses'][0]['diagnosis_mode'], 'claude')
        self.assertEqual(out['encoded'][0]['trust_score'], 0.7)
        comparison = out['claude']['comparison'][0]
        self.assertEqual(comparison['claude'], {'trust': 0.7, 'barrier': 0.65})
        self.assertIn('Claude (claude-haiku-5-5) read 1 of 3', out['method'])
        shown = body['presentation']['stages']['encoding']
        self.assertIn('Claude (claude-haiku-5-5) read 1 of 3', shown['sentences'][0])
        self.assertIn('judgements with quoted evidence', shown['limits'])
        self.assertIn('kept their keyword scores', shown['explanation'])
        # Later stages describe the scores they read as encoded scores, not keyword scores.
        later = self.client.post(f'{base}/stages/compartmental', json={}).json()['presentation']['stages']['compartmental']
        self.assertNotIn('keyword scores', later['limits'])
        self.assertIn('encoded scores', later['limits'])

    def test_claude_failure_falls_back_per_record_with_the_reason(self):
        base, _ = self.journey('claude')

        def read(client, record, topic, translation=None):
            if 'Gatenga' in record.text:
                raise claude_encoder.ClaudeUnavailable('Anthropic rate limit or spending limit reached')
            return reading()
        with patch.dict(os.environ, {'ANTHROPIC_API_KEY': 'sk-test'}), patch.object(claude_encoder, '_client'), \
                patch.object(claude_encoder, 'read', side_effect=read):
            out = self.encode(base)['output']
        self.assertEqual(out['claude']['read'], 1)
        self.assertIn('rate limit', out['claude']['held'][0]['reason'])
        self.assertEqual([e['encoding_mode'] for e in out['encoded']], ['ai', 'manual'])

    def test_no_key_means_keyword_scores_and_says_why(self):
        base, _ = self.journey('claude')
        with patch.object(claude_encoder, 'read_all') as read_all:
            out = self.encode(base)['output']
        read_all.assert_not_called()
        self.assertEqual(out['claude']['read'], 0)
        self.assertTrue(all('No Anthropic API key' in h['reason'] for h in out['claude']['held']))
        self.assertTrue(out['method'].startswith('English keyword heuristics'))

    def test_guide_reports_claude_availability_without_the_key(self):
        with patch.dict(os.environ, {'ANTHROPIC_API_KEY': 'sk-secret-value'}):
            guide = self.client.get('/engine/journey/stages').json()
        self.assertTrue(guide['claude_encoder']['available'])
        self.assertNotIn('sk-secret-value', json.dumps(guide))


class FakeStream:
    def __init__(self, events, final):
        self.events, self.final = events, final

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __iter__(self):
        return iter(self.events)

    def get_final_message(self):
        return self.final


def block(**fields):
    return SimpleNamespace(**fields, model_dump=lambda mode='json', exclude_none=True: {k: v for k, v in fields.items() if v is not None})


class AssistantStreamTests(unittest.TestCase):
    CFG = {'provider': 'anthropic', 'protocol': 'anthropic', 'model': 'claude-haiku-5-5', 'api_key': 'sk-test',
           'base_url': 'https://api.anthropic.com/v1'}

    def run_stream(self, final, events=()):
        sent = {}

        def stream(**kwargs):
            sent.update(kwargs)
            return FakeStream(list(events), final)
        client = SimpleNamespace(messages=SimpleNamespace(stream=stream))
        with patch.object(agent, '_anthropic_client', return_value=client):
            gen = agent.stream_anthropic(self.CFG, 'system', [{'role': 'user', 'content': 'q'}])
            deltas = []
            try:
                while True:
                    deltas.append(next(gen))
            except StopIteration as stop:
                return deltas, stop.value, sent

    def test_reasoning_blocks_come_back_and_are_replayed_unchanged(self):
        thinking = block(type='thinking', thinking='', signature='sig-abc')
        tool = block(type='tool_use', id='toolu_1', name='list_runs', input={'limit': 3})
        final = SimpleNamespace(stop_reason='tool_use', content=[thinking, tool])
        deltas, (text, calls, blocks), sent = self.run_stream(final)
        self.assertEqual(sent['model'], 'claude-haiku-5-5')
        self.assertNotIn('temperature', sent)
        self.assertEqual(calls, [{'id': 'toolu_1', 'name': 'list_runs', 'arguments': {'limit': 3}}])
        self.assertEqual(blocks[0], {'type': 'thinking', 'thinking': '', 'signature': 'sig-abc'})
        history = [{'role': 'user', 'content': 'q'},
                   {'role': 'assistant', 'content': '', 'tool_calls': calls, 'blocks': blocks},
                   {'role': 'tool', 'tool_call_id': 'toolu_1', 'content': '{}'}]
        converted = agent._anthropic_messages(history)
        self.assertEqual(converted[1]['content'], blocks, 'the assistant turn is replayed exactly as Claude sent it')
        self.assertEqual(converted[2]['content'][0]['tool_use_id'], 'toolu_1')

    def test_text_is_streamed(self):
        final = SimpleNamespace(stop_reason='end_turn', content=[block(type='text', text='Hello there.')])
        deltas, (text, calls, blocks), _ = self.run_stream(final, [SimpleNamespace(type='text', text='Hello '), SimpleNamespace(type='text', text='there.')])
        self.assertEqual((deltas, text, calls), (['Hello ', 'there.'], 'Hello there.', []))

    def test_refusal_and_cut_off_tool_calls_are_reported(self):
        with self.assertRaisesRegex(RuntimeError, 'declined'):
            self.run_stream(SimpleNamespace(stop_reason='refusal', content=[]))
        cut = SimpleNamespace(stop_reason='max_tokens', content=[block(type='tool_use', id='t', name='list_runs', input={})])
        with self.assertRaisesRegex(RuntimeError, 'cut off'):
            self.run_stream(cut)

    def test_page_never_receives_reasoning_blocks(self):
        client = TestClient(app)
        with client:
            ws = client.post('/workspaces', json={'name': 'Blocks test'}).json()['workspace_id']
            thread = agent.load_thread(ws, 'abcdef12-0000', create=True)
            thread['messages'].append(agent._message('assistant', 'Hi', blocks=[{'type': 'thinking', 'thinking': '', 'signature': 's'}]))
            agent.save_thread(thread)
            body = client.get(f'/agent/workspaces/{ws}/threads/abcdef12-0000').json()
        self.assertNotIn('blocks', body['messages'][-1])
        self.assertNotIn('signature', json.dumps(body))


if __name__ == '__main__':
    unittest.main()
