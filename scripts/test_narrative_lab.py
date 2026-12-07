"""Narrative lab (coding, clusters, graphs) and the narrative-driven sandbox: isolated data dir, synthetic notes, no network."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
TEMP = tempfile.TemporaryDirectory(prefix='nidm-narrative-lab-tests-')
os.environ['NDIM_DATA_DIR'] = TEMP.name
os.environ.pop('DATABASE_URL', None)
os.environ.pop('NDIM_REQUIRE_DATABASE', None)
for name in ('ANTHROPIC_API_KEY', 'ANTHROPIC_BASE_URL'):
    os.environ.pop(name, None)
from fastapi.testclient import TestClient
from app.main import app
from app import claude_encoder, counter_generator, journey as journey_module, narrative_lab

APPROVAL = 'Yes, I approve these decisions as reviewed.'
FEAR = ('People say the gas cylinder exploded in a house near the market and burned everything. My husband says no gas '
        'in our house. But if used correctly, it will do nothing, my sister told me.')
FEAR_2 = ('We hear stories on social media that gas explodes and burns houses. It is not as common as on social media, '
          'but we are still afraid to bring it home.')
TIME = ('I cook with gas because I come home late from work and charcoal takes an hour to light. Now dinner is ready in '
        'forty minutes and the kitchen stays clean.')
COST = ('Gas costs too much for us at first, but we paid for the cylinder in stages through our savings group, and a month '
        'of charcoal costs more than a month of gas.')


def notes():
    """Eight tellers, two answers each: four at North tell fire stories, four at South tell time and cost."""
    rows = []
    for i in range(1, 9):
        north = i <= 4
        for text in ((FEAR, FEAR_2) if north else (TIME, COST)):
            rows.append({'text': text, 'admin_unit': 'North / One' if north else 'South / Two',
                         'source_name': f'Synthetic interview {i}', 'period': '2026-Q4', 'source_type': 'interview',
                         'consent': 'synthetic'})
    return rows


def coding_for(records):
    out = []
    for r in records:
        if r['text'] in (FEAR, FEAR_2):
            seed = 'if used correctly, it will do nothing' if r['text'] == FEAR else 'It is not as common as on social media'
            out.append({'record_id': r['record_id'], 'statement': 'Gas explodes and burns houses.', 'type': 'hearsay',
                        'direction': 'away', 'label': 'gas explodes', 'family': 'Gas explodes and burns houses', 'confidence': 0.6,
                        'arc': {'origin_source': 'people_say', 'pickup': 'believer', 'arc_stage': 'spread', 'mutation': 'generalisation',
                                'counter_seed': seed}})
        elif r['text'] == TIME:
            out.append({'record_id': r['record_id'], 'statement': 'Gas saves time after work.', 'type': 'personal_experience',
                        'direction': 'toward', 'label': 'gas saves time', 'family': 'Gas is quicker', 'confidence': 0.7,
                        'arc': {'origin_source': 'own_experience', 'pickup': 'converter', 'arc_stage': 'resolution',
                                'turning_point': 'coming home late from work'}})
        else:
            out.append({'record_id': r['record_id'], 'statement': 'Gas is affordable in stages.', 'type': 'personal_experience',
                        'direction': 'toward', 'label': 'pay in stages', 'family': 'Gas pays off', 'confidence': 0.7,
                        'arc': {'origin_source': 'own_experience', 'pickup': 'originator', 'arc_stage': 'settled_practice',
                                'counter_seed': 'a month of charcoal costs more than a month of gas'}})
    return out


def supplied(**change):
    base = {'target_id': 'gas-explodes-and-burns-houses', 'strategy': 'prebunk_technique', 'title': 'The three checks',
            'story': 'Many families here cook with gas every day. Fires come from how gas is handled, and handling can be '
                     'learned: soapy water on the joints, the valve closed after cooking. As one woman said, if used '
                     'correctly, it will do nothing.',
            'target_cluster': 'all', 'messenger': 'a long-time gas user', 'channel': 'distribution meeting',
            'mechanism': 'prebunking with self-efficacy', 'built_on': [], 'risks': ['repeats the fire theme'],
            'levers': [{'parameter': 'inoculation_strength', 'low': 0.1, 'central': 0.25, 'high': 0.35, 'justification': 'prebunk'},
                       {'parameter': 'misinformation_risk', 'low': -0.02, 'central': -0.04, 'high': -0.05, 'justification': 'fewer believe'}]}
    return base | change


class NarrativeLabTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)
        cls.client.__enter__()
        cls.ws = cls.client.post('/workspaces', json={'name': 'Narrative lab test'}).json()['workspace_id']
        cls.jid, cls.records = cls.journey()
        cls.base = f'/engine/workspaces/{cls.ws}/journeys/{cls.jid}/narratives'
        response = cls.client.put(f'{cls.base}/coding', json={'coder': 'test coder', 'codings': coding_for(cls.records)})
        assert response.status_code == 200, response.text
        cls.fear_id = next(r['record_id'] for r in cls.records if r['text'] == FEAR)

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)

    @classmethod
    def journey(cls):
        created = cls.client.post(f'/engine/workspaces/{cls.ws}/journeys',
                                  json={'question': 'Why do households hesitate to switch to gas cooking?'})
        assert created.status_code == 201, created.text
        jid = created.json()['journey_id']
        base = f'/engine/workspaces/{cls.ws}/journeys/{jid}'
        records = cls.client.post(f'{base}/evidence', json={'records': notes()}).json()['records']
        review = cls.client.post(f'{base}/review', json={'decisions': [{'record_id': r['record_id'], 'decision': 'accept'}
                                                                       for r in records], 'approval_statement': APPROVAL})
        assert review.status_code == 200, review.text
        assert cls.client.post(f'{base}/stages/encoding', json={}).status_code == 200
        texts = {r['record_id']: n['text'] for r, n in zip(records, notes())}
        return jid, [{'record_id': r['record_id'], 'text': texts[r['record_id']]} for r in records]

    def sandbox(self, **extra):
        response = self.client.post('/engine/sandbox/narratives', json={'journey_id': self.jid, 'workspace_id': self.ws,
                                                                       'model': 'compartmental', **extra})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    # --- coding ---------------------------------------------------------------------------------------------------
    def test_coding_rejects_duplicates_and_unknown_records(self):
        row = coding_for(self.records)[0]
        response = self.client.put(f'{self.base}/coding', json={'coder': 'x', 'codings': [row, row]})
        self.assertEqual(response.status_code, 422)
        response = self.client.put(f'{self.base}/coding', json={'coder': 'x', 'codings': [row | {'record_id': 'nope'}]})
        self.assertEqual(response.status_code, 422)

    def test_counter_seed_not_in_record_is_removed(self):
        jid, records = self.journey()
        rows = coding_for(records)
        rows[0]['arc']['counter_seed'] = 'Gas is perfectly safe for everyone'  # not in the note
        response = self.client.put(f'/engine/workspaces/{self.ws}/journeys/{jid}/narratives/coding',
                                   json={'coder': 'x', 'codings': rows})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(response.json()['counter_seeds_removed']), 1)
        saved = self.client.get(f'/engine/workspaces/{self.ws}/journeys/{jid}/narratives/coding').json()
        self.assertEqual(saved['codings'][0]['arc']['counter_seed'], '')

    # --- clusters -------------------------------------------------------------------------------------------------
    def test_clusters_separate_fire_story_tellers_from_time_and_cost_tellers(self):
        result = self.client.get(f'{self.base}/clusters').json()
        self.assertEqual(result['narratives_from']['source'], 'uploaded_coding')
        self.assertEqual(result['tellers'], 8)
        self.assertEqual(result['k'], 2)
        self.assertGreaterEqual(result['stability_ari'], 0.7)
        by_stance = {p['stance']: p for p in result['clusters']}
        away = by_stance['leans away from the change']
        self.assertEqual(away['tellers'], 4)
        self.assertEqual(away['sites'], {'North / One': 4})
        self.assertEqual(away['hearsay_share'], 1.0)
        self.assertIn('Gas explodes and burns houses', away['name'])
        self.assertTrue(away['counter_seeds'])
        toward = by_stance['leans toward the change']
        self.assertEqual(toward['turning_points'][0]['text'], 'coming home late from work')

    def test_tellers_are_pseudonymised(self):
        response = self.client.get(f'{self.base}/clusters')
        self.assertNotIn('Synthetic interview', response.text)
        self.assertEqual(sorted(p['teller'] for p in response.json()['graphs']['map']['points'])[0], 'T01')

    def test_graphs_page_draws_three_graphs(self):
        response = self.client.get(f'{self.base}/graphs')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.text.count('<svg'), 3)
        self.assertIn('Where narratives come from', response.text)

    def test_k_can_be_fixed(self):
        # Two kinds of teller profile here, so at most two clusters whatever k is asked for.
        self.assertEqual(self.client.get(f'{self.base}/clusters?k=1').json()['k'], 1)
        self.assertEqual(self.client.get(f'{self.base}/clusters?k=3').json()['k'], 2)
        self.assertEqual(self.client.get(f'{self.base}/clusters?k=9').status_code, 422)

    def test_without_coding_narratives_come_from_encoding(self):
        jid, _ = self.journey()
        result = self.client.get(f'/engine/workspaces/{self.ws}/journeys/{jid}/narratives/clusters').json()
        self.assertEqual(result['narratives_from']['source'], 'derived_from_encoding')

    def test_deleting_the_journey_deletes_its_coding(self):
        jid, records = self.journey()
        self.client.put(f'/engine/workspaces/{self.ws}/journeys/{jid}/narratives/coding',
                        json={'coder': 'x', 'codings': coding_for(records)})
        path = narrative_lab.coding_path(self.ws, jid)
        self.assertTrue(path.exists())
        self.assertEqual(self.client.delete(f'/engine/workspaces/{self.ws}/journeys/{jid}').status_code, 200)
        self.assertFalse(path.exists())

    # --- narrative sandbox: checks ----------------------------------------------------------------------------------
    def test_targets_are_the_narratives_against_the_change(self):
        journey = journey_module.load(self.ws, self.jid)
        targets = counter_generator.dossiers(journey, narrative_lab.clusters(journey), 4)
        self.assertEqual([t['target_id'] for t in targets], ['gas-explodes-and-burns-houses'])
        self.assertEqual(targets[0]['origin_mix'], {'people_say': 8})
        seeds = [s['quote'] for s in targets[0]['counter_seeds']]
        self.assertIn('if used correctly, it will do nothing', seeds)

    def test_supplied_narratives_are_checked_and_tested(self):
        good = supplied(built_on=[{'record_id': self.fear_id, 'quote': 'if used correctly, it will do nothing'}])
        zero_risk = supplied(story='Gas is 100% safe and never explodes, so there is nothing to fear from it at home.',
                             built_on=good['built_on'])
        myth_first = supplied(story='Gas explodes and burns houses, people say. But many families cook safely every day.',
                              built_on=good['built_on'])
        invented = supplied(built_on=[{'record_id': self.fear_id, 'quote': 'gas is the best fuel in the world'}])
        result = self.sandbox(candidates=[good, zero_risk, myth_first, invented])
        self.assertEqual(result['generation']['generator'], 'supplied')
        self.assertEqual(len(result['candidates']), 1)
        problems = ' '.join(p for r in result['rejected'] for p in r['problems'])
        self.assertIn('promises zero risk', problems)
        self.assertIn('opens with the myth', problems)
        self.assertIn('builds on no participant words', problems)
        tested = result['candidates'][0]
        self.assertGreater(tested['all_sites']['central']['gain'], 0)
        self.assertLessEqual(tested['all_sites']['low']['gain'], tested['all_sites']['high']['gain'])
        # The fire story is told only at North: the prebunk matters there, not at South.
        self.assertEqual(tested['by_site']['North / One']['relevance'], 2.0)
        self.assertEqual(tested['by_site']['South / Two']['relevance'], 0.0)
        self.assertGreater(tested['by_site']['North / One']['gain'], tested['by_site']['South / Two']['gain'])
        self.assertEqual(result['labels']['levers'], 'assumed')
        self.assertEqual(tested['rank'], 1)
        self.assertFalse(tested['clearly_behind_top'])

    def test_myth_first_needs_more_than_one_shared_word(self):
        target = {'gas-explodes-and-burns-houses': {'narrative': 'Gas explodes and burns houses'}}
        def problems(story):
            return counter_generator.check(supplied(story=story, built_on=[]), target, {}, set(), template=True)[1]
        self.assertTrue(any('opens with the myth' in p for p in problems('Gas explodes, they say. Families cook safely.')))
        self.assertFalse(any('opens with the myth' in p for p in problems(
            'Neighbours who learned the checks cook every day; some houses still burn charcoal. Ask them how.')))

    def test_levers_outside_the_strategy_are_dropped_or_clipped(self):
        candidate = supplied(built_on=[{'record_id': self.fear_id, 'quote': 'if used correctly, it will do nothing'}],
                             levers=[{'parameter': 'inoculation_strength', 'low': 0.3, 'central': 0.6, 'high': 0.9, 'justification': 'x'},
                                     {'parameter': 'barrier_score', 'low': -0.1, 'central': -0.2, 'high': -0.3, 'justification': 'x'}])
        clean, problems, notes = counter_generator.check(candidate, {'gas-explodes-and-burns-houses': {'narrative': 'Gas explodes'}},
                                                         {r['record_id']: r for r in self.records}, {'C1', 'C2'})
        self.assertEqual(problems, [])
        self.assertEqual([l['parameter'] for l in clean['levers']], ['inoculation_strength'])
        self.assertEqual(clean['levers'][0]['high'], 0.4)
        self.assertTrue(any('clipped' in n for n in notes) and any('not allowed' in n for n in notes))

    def test_combined_campaign_and_decision_per_site(self):
        quote = [{'record_id': self.fear_id, 'quote': 'if used correctly, it will do nothing'}]
        cost_id = next(r['record_id'] for r in self.records if r['text'] == COST)
        peer = supplied(strategy='peer_story', title='My sister showed me', built_on=quote,
                        story='My sister has cooked with gas for years. She showed me how to close the valve and check the '
                              'joints, and now I cook in forty minutes.',
                        levers=[{'parameter': 'trusted_messenger_fit', 'low': 0.1, 'central': 0.2, 'high': 0.3, 'justification': 'x'}])
        cost = supplied(target_id='gas-explodes-and-burns-houses', strategy='cost_reframe', title='A month against a month',
                        built_on=[{'record_id': cost_id, 'quote': 'a month of charcoal costs more than a month of gas'}],
                        story='Put a month of charcoal receipts beside a month of gas. Families here found the charcoal month '
                              'costs more, and the savings group lets you pay for the cylinder in stages.',
                        levers=[{'parameter': 'barrier_score', 'low': -0.04, 'central': -0.08, 'high': -0.1, 'justification': 'x'}])
        result = self.sandbox(candidates=[supplied(built_on=quote), peer, cost], context='with_stoves')
        self.assertEqual(len(result['candidates']), 3)
        self.assertIsNotNone(result['combined_campaign'])
        self.assertEqual({d['site'] for d in result['decision']}, {'North / One', 'South / Two'})
        listed = self.client.get('/engine/sandbox/runs', params={'journey_id': self.jid}).json()['runs']
        self.assertIn(result['run_id'], [r['run_id'] for r in listed])

    # --- narrative sandbox: generators ------------------------------------------------------------------------------
    def test_without_claude_or_candidates_it_falls_back_to_template_drafts(self):
        result = self.sandbox()
        self.assertEqual(result['generation']['generator'], 'template')
        self.assertIn('rule-based', result['generation']['method'])
        self.assertTrue(result['candidates'])

    def test_claude_generator_answers_from_the_dossier_and_is_checked(self):
        seen = {}

        def fake(client, dossier, n, topic, country):
            seen['dossier'], seen['n'] = dossier, n
            quote = dossier['counter_seeds'][0]
            return [counter_generator.Candidate(**supplied(target_id='ignored', built_on=[
                {'record_id': quote['record_id'], 'quote': quote['quote']}])),
                counter_generator.Candidate(**supplied(target_id='ignored', story='Gas is completely safe for every family. '
                                                       'Cook without fear from today on.', built_on=[]))], 'claude-opus-5-5'
        with mock.patch.object(claude_encoder, 'status', return_value={'available': True, 'model': 'm', 'reason': None}), \
                mock.patch.object(claude_encoder, '_client', return_value=object()), \
                mock.patch.object(counter_generator, 'generate_for', side_effect=fake):
            result = self.sandbox(candidates_per_target=3)
        self.assertEqual(result['generation']['generator'], 'claude')
        self.assertEqual(seen['n'], 3)
        self.assertEqual(seen['dossier']['target_id'], 'gas-explodes-and-burns-houses')
        self.assertEqual(len(result['candidates']), 1)  # target id forced to the dossier's; the zero-risk one rejected
        self.assertEqual(result['candidates'][0]['target_id'], 'gas-explodes-and-burns-houses')
        self.assertEqual(len(result['rejected']), 1)

    def test_generate_for_asks_for_structured_candidates_with_fallbacks(self):
        calls = {}
        parsed = counter_generator.CandidateSet(candidates=[counter_generator.Candidate(**supplied())])

        class Messages:
            def parse(self, **kwargs):
                calls.update(kwargs)
                return mock.Mock(stop_reason='end_turn', parsed_output=parsed, model='claude-opus-5-5')
        client = mock.Mock()
        client.beta.messages = Messages()
        found, model = counter_generator.generate_for(client, {'target_id': 'abc', 'record_ids': ['r1'], 'counter_seeds': []},
                                                      4, 'clean_cooking', 'Rwanda')
        self.assertEqual(len(found), 1)
        self.assertEqual(calls['model'], 'claude-opus-5-5')
        self.assertEqual(calls['fallbacks'], 'default')
        self.assertIs(calls['output_format'], counter_generator.CandidateSet)
        self.assertNotIn('record_ids', calls['messages'][0]['content'])

    def test_refusal_is_reported_not_raised(self):
        class Messages:
            def parse(self, **kwargs):
                return mock.Mock(stop_reason='refusal', parsed_output=None)
        client = mock.Mock()
        client.beta.messages = Messages()
        with self.assertRaises(claude_encoder.ClaudeUnavailable):
            counter_generator.generate_for(client, {'target_id': 'abc'}, 3, 'clean_cooking', 'Rwanda')


if __name__ == '__main__':
    unittest.main()
