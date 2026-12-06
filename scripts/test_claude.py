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
        # A record flagged at the gate needs the researcher's reason to be accepted (journey.review).
        review = self.client.post(f'{base}/review', json={'decisions': [{'record_id': r['record_id'], 'decision': 'accept',
                                                                        'reason': 'Checked by the researcher for the test'}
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
        self.assertEqual(comparison['claude'], {'trust': 0.7, 'barrier': 0.65, 'sentiment': 0.2, 'confidence': 0.8,
                                                'themes': ['affordability', 'trust']})
        self.assertEqual(comparison['admin_unit'], 'Kicukiro / Niboye')
        self.assertEqual(set(comparison['keyword']), {'trust', 'barrier', 'sentiment', 'confidence', 'themes'})
        # Claude's sentiment sits beside the keyword/classifier summary, which keeps its shape.
        self.assertIn('counts', out['sentiment'])
        self.assertEqual(out['claude_sentiment']['mean'], 0.2)
        self.assertEqual(out['claude_sentiment']['per_note'], [{'record_id': comparison['record_id'],
                                                                'admin_unit': 'Kicukiro / Niboye', 'sentiment': 0.2}])
        self.assertIn("Claude's judgement", out['claude_sentiment']['method'])
        self.assertTrue(out['claude']['repeatable'].startswith('approximately'))
        self.assertIn('Claude (claude-haiku-5-5) read 1 of 3', out['method'])
        shown = body['presentation']['stages']['encoding']
        self.assertIn('Claude (claude-haiku-5-5) read 1 of 3', shown['sentences'][0])
        self.assertIn('judgements with quoted evidence', shown['limits'])
        self.assertIn('kept their keyword scores', shown['explanation'])
        # Later stages describe the scores they read as encoded scores, not keyword scores.
        later = self.client.post(f'{base}/stages/compartmental', json={}).json()['presentation']['stages']['compartmental']
        self.assertNotIn('keyword scores', later['limits'])
        self.assertIn('encoded scores', later['limits'])

    def test_inoculation_drafts_from_claude_read_cleanly(self):
        base, _ = self.journey('claude')
        answer = reading(trusted_messenger='local health worker', misinformation_risk=0.9,
                         weak_dose_claim='Some gas cylinders may explode if kept in a hot kitchen.',
                         counter_narrative='taste it yourself at the next demonstration; for human review, never posted.')
        with patch.dict(os.environ, {'ANTHROPIC_API_KEY': 'sk-test'}), \
                patch.object(claude_encoder, '_client', return_value=ScriptedClient(lambda kwargs: answer)):
            self.encode(base)
        for stage in ('compartmental', 'agents'):
            self.assertEqual(self.client.post(f'{base}/stages/{stage}', json={}).status_code, 200)
        self.assertEqual(self.client.post(f'{base}/stages/digital', json={'observed_adoption': 0.2, 'trust_shift': 0, 'barrier_shift': 0,
                                          'approval_statement': 'Teaching numbers for a test.'}).status_code, 200)
        for stage in ('bayes', 'rl', 'graph'):
            self.assertEqual(self.client.post(f'{base}/stages/{stage}', json={}).status_code, 200)
        response = self.client.post(f'{base}/stages/inoculation', json={})
        self.assertEqual(response.status_code, 200, response.text)
        drafts = {d['type']: d['text'] for d in response.json()['output']['drafts']}
        self.assertIn('Local health worker can show', drafts['pre-bunk'])
        # The pre-bunk opens by reporting the myth, never by asserting it.
        self.assertTrue(drafts['pre-bunk'].startswith('Some people say that some gas cylinders may explode'), drafts['pre-bunk'])
        self.assertTrue(drafts['counter-feed'].startswith('Taste it yourself at the next demonstration.'))
        self.assertNotIn('human review', ' '.join(drafts.values()))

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


class ClaudeReadingFixTests(unittest.TestCase):
    """Fixes from a live read of sample notes: messenger default, punctuation, model name, drafts, errors."""
    def test_missing_messenger_uses_the_rule_based_fit_not_claudes(self):
        record = note(NOTE_A)
        encoded, diagnosis, _ = claude_encoder.to_engine(reading(trusted_messenger='  ', trusted_messenger_fit=0.0), record, NOTE_A, None)
        rule = diagnose_inoculation_rule_based(record, encoded)
        self.assertEqual(diagnosis.trusted_messenger, 'local peer demonstrator')
        self.assertEqual(diagnosis.trusted_messenger_fit_score, rule.trusted_messenger_fit_score)
        self.assertGreater(diagnosis.trusted_messenger_fit_score, 0)
        self.assertEqual(diagnosis.intervention_parameters['trusted_messenger_fit'], rule.trusted_messenger_fit_score)
        self.assertIn('named no trusted messenger', diagnosis.evidence_spans['uncertainty'])
        self.assertIn('named no trusted messenger', diagnosis.model_notes)
        # A named messenger keeps Claude's own fit.
        _, named, _ = claude_encoder.to_engine(reading(trusted_messenger_fit=0.0), record, NOTE_A, None)
        self.assertEqual(named.trusted_messenger_fit_score, 0.0)

    def test_uncertainty_is_not_double_punctuated(self):
        for reason in ('Translation unclear.', 'Translation unclear', 'Mixed views?'):
            encoded, diagnosis, _ = claude_encoder.to_engine(reading(uncertainty_reason=reason), note(NOTE_A), NOTE_A, None)
            self.assertNotIn('..', encoded.model_notes)
            self.assertNotIn('?.', encoded.model_notes)
            self.assertIn('Uncertainty: ' + reason.rstrip('.'), encoded.model_notes)

    def test_notes_name_the_model_actually_used(self):
        fake = ScriptedClient(lambda kwargs: reading())
        with patch.object(claude_encoder, '_client', return_value=fake):
            encoded, diagnosis, _ = claude_encoder.read_one(note(NOTE_A), 'sk-test', 'claude-sonnet-5-5')
        self.assertEqual(fake.sent[0]['model'], 'claude-sonnet-5-5')
        self.assertIn('Claude (claude-sonnet-5-5)', encoded.model_notes)
        self.assertIn('Claude (claude-sonnet-5-5)', diagnosis.model_notes)
        self.assertNotIn('haiku', encoded.model_notes)

    def test_no_sampling_parameters_are_sent(self):
        fake = ScriptedClient(lambda kwargs: reading())
        claude_encoder.read(fake, note(NOTE_A), 'clean_cooking')
        self.assertNotIn('temperature', fake.sent[0], 'the API rejects temperature on current models')
        self.assertNotIn('thinking', fake.sent[0])

    def test_drafts_drop_review_wording_and_start_with_a_capital(self):
        _, diagnosis, _ = claude_encoder.to_engine(reading(
            counter_narrative='Draft: local health worker can show the stove (for human review, never posted).',
            refutational_preemption='improved stoves make less smoke; for human review.'), note(NOTE_A), NOTE_A, None)
        self.assertEqual(diagnosis.counter_narrative, 'Local health worker can show the stove.')
        self.assertEqual(diagnosis.refutational_preemption, 'Improved stoves make less smoke.')
        self.assertNotIn('review', claude_encoder.Reading.model_json_schema()['properties']['counter_narrative']['description'])
        self.assertEqual(claude_encoder.clean_draft('Review the costs for yourself.'), 'Review the costs for yourself.')

    def test_empty_draft_with_booster_needed_falls_back_to_rule_based(self):
        record = note(NOTE_A)
        _, diagnosis, _ = claude_encoder.to_engine(reading(counter_narrative='', booster_needed=True), record, NOTE_A, None)
        self.assertTrue(diagnosis.counter_narrative)
        self.assertTrue(diagnosis.booster_strategy)
        self.assertIn('Rule-based draft text used for: counter_narrative.', diagnosis.model_notes)
        self.assertEqual(claude_encoder.rule_based_fields(diagnosis.model_dump()), {'counter_narrative', 'booster_strategy'})
        _, quiet, _ = claude_encoder.to_engine(reading(counter_narrative='', booster_needed=False), record, NOTE_A, None)
        self.assertEqual(quiet.counter_narrative, '')
        self.assertNotIn('Rule-based draft', quiet.model_notes)

    def test_booster_strategy_is_always_rule_based_and_evidence_spans_hold_only_quotes(self):
        record = note(NOTE_A)
        encoded, diagnosis, _ = claude_encoder.to_engine(reading(booster_needed=True), record, NOTE_A, None)
        rule = diagnose_inoculation_rule_based(record, encoded)
        self.assertEqual(diagnosis.booster_strategy, rule.booster_strategy)
        # Claude wrote every draft it was asked for: no note blames it for the booster strategy it was never asked for.
        self.assertNotIn('booster_strategy', diagnosis.model_notes)
        self.assertNotIn('left', diagnosis.evidence_spans['uncertainty'] or '')
        self.assertEqual(set(diagnosis.evidence_spans), {'threat', 'messenger', 'trust', 'barrier', 'uncertainty'})
        self.assertEqual(claude_encoder.rule_based_fields(diagnosis.model_dump()), {'booster_strategy'})
        # Journeys stored before the fix kept the list in evidence_spans; it is still honoured.
        self.assertIn('counter_narrative', claude_encoder.rule_based_fields({'evidence_spans': {'rule_based_drafts': 'counter_narrative'}}))

    def test_weak_dose_claim_is_reported_not_asserted(self):
        attributed = claude_encoder.attributed_claim
        self.assertEqual(attributed('Some gas cylinders may explode if kept in a hot kitchen.'),
                         'Some people say that some gas cylinders may explode if kept in a hot kitchen.')
        self.assertEqual(attributed('A video shows a girl fainting after an injection, so injections are dangerous.'),
                         'Some people say that a video shows a girl fainting after an injection, so injections are dangerous.')
        for kept in ('Some say the smoke changes the taste of food.', 'A claim going around is that LPG is unsafe.',
                     'Neighbours heard a rumour that the stove explodes.', 'some PEOPLE believe gas is poison.',
                     'It is said that vaccines cause infertility.', 'Bavuga ko gaz iturika.', ''):
            self.assertEqual(attributed(kept), kept)
        # Proper nouns and acronyms keep their capitals; Kinyarwanda without an attribution word is prefixed as is.
        self.assertEqual(attributed('LPG tanks explode.'), 'Some people say that LPG tanks explode.')
        self.assertEqual(attributed('Kigali vendors sell fake stoves.'), 'Some people say that Kigali vendors sell fake stoves.')
        self.assertEqual(attributed('Gaz iturika mu gikoni.'), 'Some people say that Gaz iturika mu gikoni.')
        # to_engine applies it, and the schema and system prompt ask for the reported form.
        _, diagnosis, _ = claude_encoder.to_engine(reading(weak_dose_claim='Some gas cylinders may explode in a hot kitchen.'),
                                                   note(NOTE_A), NOTE_A, None)
        self.assertTrue(diagnosis.weak_dose_claim.startswith('Some people say that some gas cylinders'))
        self.assertIn('Some people say that', claude_encoder.Reading.model_json_schema()['properties']['weak_dose_claim']['description'])
        self.assertIn('never write it as a statement of fact', claude_encoder.SYSTEM)

    def test_evidence_quotes_join_without_doubled_punctuation(self):
        text = 'The nurse is respected by everyone. The price is too high.'
        encoded, _, _ = claude_encoder.to_engine(reading(trust_quote='respected by everyone.', barrier_quote='The price is too high.'),
                                                 note(text), text, None)
        self.assertIn('Trust evidence: "respected by everyone"; barrier evidence: "The price is too high".', encoded.model_notes)
        self.assertNotIn('.;', encoded.model_notes)
        encoded, _, _ = claude_encoder.to_engine(reading(trust_quote='', barrier_quote=''), note(text), text, None)
        self.assertIn('Trust evidence: none; barrier evidence: none.', encoded.model_notes)

    def test_unexpected_errors_and_stop_reasons_become_per_record_fallbacks(self):
        def boom(kwargs):
            raise RuntimeError('bug')
        items = [('r1', note(NOTE_A), NOTE_A, None)]
        result = claude_encoder.read_all(items, 'clean_cooking', client=ScriptedClient(boom))
        self.assertIsInstance(result['r1'], claude_encoder.ClaudeUnavailable)
        for stop, message in (('refusal', 'declined'), ('max_tokens', 'cut off')):
            client = SimpleNamespace(messages=SimpleNamespace(parse=lambda **kw: SimpleNamespace(stop_reason=stop, parsed_output=None)))
            with self.assertRaisesRegex(claude_encoder.ClaudeUnavailable, message):
                claude_encoder.read(client, note(NOTE_A), 'clean_cooking')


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

    def test_earlier_turns_drop_reasoning_and_keep_tool_pairs(self):
        history = [{'role': 'user', 'content': 'first'},
                   {'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'toolu_a', 'name': 'list_runs', 'arguments': {}}],
                    'blocks': [{'type': 'thinking', 'thinking': '', 'signature': 'old-1'},
                               {'type': 'tool_use', 'id': 'toolu_a', 'name': 'list_runs', 'input': {}}]},
                   {'role': 'tool', 'tool_call_id': 'toolu_a', 'content': '{}'},
                   {'role': 'assistant', 'content': 'Done.', 'blocks': [{'type': 'redacted_thinking', 'data': 'xyz'},
                                                                         {'type': 'text', 'text': 'Done.'}]},
                   # Only reasoning left after stripping: the stored plain text stands in for it.
                   {'role': 'user', 'content': 'second'},
                   {'role': 'assistant', 'content': 'Short.', 'blocks': [{'type': 'thinking', 'thinking': '', 'signature': 'old-2'}]},
                   {'role': 'user', 'content': 'third', 'hidden': True},
                   {'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'toolu_b', 'name': 'list_runs', 'arguments': {}}],
                    'blocks': [{'type': 'thinking', 'thinking': '', 'signature': 'new-1'},
                               {'type': 'tool_use', 'id': 'toolu_b', 'name': 'list_runs', 'input': {}}]},
                   {'role': 'tool', 'tool_call_id': 'toolu_b', 'content': '{}'}]
        converted = agent._anthropic_messages(history)
        sent = json.dumps(converted)
        for gone in ('old-1', 'old-2', 'redacted_thinking'):
            self.assertNotIn(gone, sent)
        self.assertEqual(converted[1]['content'], [{'type': 'tool_use', 'id': 'toolu_a', 'name': 'list_runs', 'input': {}}])
        self.assertEqual(converted[2]['content'][0], {'type': 'tool_result', 'tool_use_id': 'toolu_a', 'content': '{}'})
        self.assertEqual(converted[3]['content'], [{'type': 'text', 'text': 'Done.'}])
        self.assertEqual(converted[5]['content'], [{'type': 'text', 'text': 'Short.'}])
        self.assertEqual(converted[-2]['content'], history[-2]['blocks'], 'the current turn is replayed unchanged')
        assert_valid_claude_messages(self, converted)
        # OpenAI-style providers never had blocks and are unaffected.
        self.assertEqual(agent._openai_messages('s', history)[2]['tool_calls'][0]['id'], 'toolu_a')

    def test_tool_steps_share_one_system_prompt_and_old_reasoning_is_not_replayed(self):
        """Two chat turns through the real tool loop against a fake Claude that, like the API, rejects a replayed
        reasoning block whose system prompt differs from the one it was made with."""
        fake = SignatureCheckingClaude(self, [
            # Turn 1: propose_journey changes the thread (and so the live system prompt), then a second tool step.
            ([block(type='thinking', thinking='', signature='t1-s1'),
              block(type='tool_use', id='toolu_1', name='propose_journey', input={'question': 'How might trusted messengers change adoption?'})], 'tool_use'),
            ([block(type='thinking', thinking='', signature='t1-s2'),
              block(type='tool_use', id='toolu_2', name='list_runs', input={'limit': 3})], 'tool_use'),
            ([block(type='thinking', thinking='', signature='t1-s3'), block(type='text', text='Check the card.')], 'end_turn'),
            # Turn 2: one tool step and an answer.
            ([block(type='thinking', thinking='', signature='t2-s1'),
              block(type='tool_use', id='toolu_3', name='list_lessons', input={})], 'tool_use'),
            ([block(type='text', text='Here are the labs.')], 'end_turn'),
        ])
        cfg = dict(self.CFG, available=True)
        client = TestClient(app)
        with client, patch.object(agent, 'resolve', return_value=cfg), patch.object(agent, '_anthropic_client', return_value=fake):
            ws = client.post('/workspaces', json={'name': 'Signature test'}).json()['workspace_id']
            thread_id = 'abcdef12-1111'

            def turn(message):
                response = client.post('/agent/chat', json={'workspace_id': ws, 'thread_id': thread_id, 'message': message})
                self.assertEqual(response.status_code, 200, response.text)
                stream = [json.loads(line[5:]) for line in response.text.splitlines() if line.startswith('data:')]
                self.assertEqual([e for e in stream if e['type'] == 'error'], [])
                self.assertEqual(stream[-1]['type'], 'done')
            turn('I want to study trusted messengers for clean cooking.')
            first = list(fake.sent)
            self.assertEqual(len(first), 3)
            self.assertIsNotNone(agent.load_thread(ws, thread_id).get('journey_proposal'), 'the tool changed the thread')
            self.assertNotIn('A journey is proposed', first[0]['system'])
            self.assertEqual({s['system'] for s in first}, {first[0]['system']}, 'one system prompt for every step of a turn')
            # The current turn's reasoning is replayed unchanged between its tool steps.
            self.assertEqual(first[2]['messages'][1]['content'][0], {'type': 'thinking', 'thinking': '', 'signature': 't1-s1'})
            self.assertEqual(first[2]['messages'][3]['content'][0], {'type': 'thinking', 'thinking': '', 'signature': 't1-s2'})

            turn('Which guided labs are there?')
            second = fake.sent[3:]
            self.assertEqual(len(second), 2)
            self.assertIn('A journey is proposed', second[0]['system'], 'a new turn sees the new state')
            self.assertEqual(second[0]['system'], second[1]['system'])
            for request in second:
                sent = json.dumps(request['messages'])
                for old in ('t1-s1', 't1-s2', 't1-s3'):
                    self.assertNotIn(old, sent)
            self.assertIn('t2-s1', json.dumps(second[1]['messages']))
            replayed = second[1]['messages']
            self.assertIn({'type': 'tool_use', 'id': 'toolu_1', 'name': 'propose_journey',
                           'input': {'question': 'How might trusted messengers change adoption?'}}, replayed[1]['content'])
            self.assertIn({'type': 'text', 'text': 'Check the card.'}, json.loads(json.dumps(replayed))[5]['content'])
            for request in fake.sent:
                assert_valid_claude_messages(self, request['messages'])


def assert_valid_claude_messages(test, messages):
    """Roles alternate from a user message, and every tool_use is answered by a tool_result in the next message."""
    test.assertEqual(messages[0]['role'], 'user')
    for before, after in zip(messages, messages[1:]):
        test.assertNotEqual(before['role'], after['role'])
    for i, m in enumerate(messages):
        test.assertTrue(m['content'], f'message {i} is empty')
        uses = [b['id'] for b in m['content'] if b['type'] == 'tool_use']
        if uses:
            test.assertEqual(m['role'], 'assistant')
            test.assertLess(i + 1, len(messages), 'a tool_use needs its tool_result')
            results = [b['tool_use_id'] for b in messages[i + 1]['content'] if b['type'] == 'tool_result']
            test.assertEqual(sorted(uses), sorted(results))
        if m['role'] == 'user' and i:
            results = [b['tool_use_id'] for b in m['content'] if b['type'] == 'tool_result']
            earlier = [b['id'] for b in messages[i - 1]['content'] if b['type'] == 'tool_use']
            test.assertEqual(sorted(results), sorted(earlier) if results else [])


class SignatureCheckingClaude:
    """A scripted anthropic.Anthropic for the assistant's tool loop. Like the real API, it answers 400 when a replayed
    thinking block was created under a different system prompt."""
    def __init__(self, test, replies):
        self.test, self.replies, self.sent, self.made_with = test, list(replies), [], {}
        self.messages = SimpleNamespace(stream=self.stream)

    def stream(self, **kwargs):
        import anthropic
        import httpx
        self.sent.append(json.loads(json.dumps({'system': kwargs['system'], 'messages': kwargs['messages']})))
        for m in kwargs['messages']:
            for b in m['content']:
                if b.get('type') in ('thinking', 'redacted_thinking') and self.made_with.get(b.get('signature')) != kwargs['system']:
                    response = httpx.Response(400, request=httpx.Request('POST', 'https://api.anthropic.com/v1/messages'))
                    raise anthropic.BadRequestError(
                        "messages.1.content.0: Invalid 'signature' in 'thinking' block. The block is bound to a different "
                        "conversation. The 'system' prompt differs from the one this block was created with.",
                        response=response, body=None)
        content, stop = self.replies.pop(0)
        for b in content:
            if b.type == 'thinking':
                self.made_with[b.signature] = kwargs['system']
        events = [SimpleNamespace(type='text', text=b.text) for b in content if b.type == 'text']
        return FakeStream(events, SimpleNamespace(stop_reason=stop, content=content))


if __name__ == '__main__':
    unittest.main()
