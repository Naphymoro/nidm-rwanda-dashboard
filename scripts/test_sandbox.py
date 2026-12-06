"""Counterfactual sandbox tests (no stoves): isolated data dir, sample journeys, no network."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
TEMP = tempfile.TemporaryDirectory(prefix='nidm-sandbox-tests-')
os.environ['NDIM_DATA_DIR'] = TEMP.name
os.environ.pop('DATABASE_URL', None)
os.environ.pop('NDIM_REQUIRE_DATABASE', None)
for name in ('ANTHROPIC_API_KEY', 'ANTHROPIC_BASE_URL'):
    os.environ.pop(name, None)
from fastapi.testclient import TestClient
from app.main import app
from app.sample_datasets import BY_ID

APPROVAL = 'Yes, I approve these decisions as reviewed.'


class SandboxTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)
        cls.client.__enter__()
        cls.ws = cls.client.post('/workspaces', json={'name': 'Sandbox test'}).json()['workspace_id']
        cls.provoking = cls.journey('cooking-provoking', digital=True)
        cls.simple = cls.journey('cooking-simple', digital=False)

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)

    @classmethod
    def journey(cls, dataset_id, digital):
        dataset = BY_ID[dataset_id]
        created = cls.client.post(f'/engine/workspaces/{cls.ws}/journeys', json={'question': dataset['question']})
        assert created.status_code == 201, created.text
        journey_id = created.json()['journey_id']
        base = f'/engine/workspaces/{cls.ws}/journeys/{journey_id}'
        records = cls.client.post(f'{base}/evidence', json={'records': dataset['records']}).json()['records']
        review = cls.client.post(f'{base}/review', json={'decisions': [{'record_id': r['record_id'], 'decision': 'accept'}
                                                                       for r in records], 'approval_statement': APPROVAL})
        assert review.status_code == 200, review.text
        for stage in ('encoding', 'compartmental', 'agents'):
            assert cls.client.post(f'{base}/stages/{stage}', json={}).status_code == 200
        if digital:
            twin = dataset['twin']
            response = cls.client.post(f'{base}/stages/digital', json={
                'observed_adoption': twin['obs'], 'trust_shift': twin['trust'], 'barrier_shift': twin['barrier'],
                'approval_statement': 'Teaching numbers for a synthetic example.'})
            assert response.status_code == 200, response.text
        return {'id': journey_id, 'base': base}

    def run_sandbox(self, journey, **extra):
        response = self.client.post('/engine/sandbox/counterfactual', json={'journey_id': journey['id'], **extra})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_scenarios_list_states_each_assumption(self):
        body = self.client.get('/engine/sandbox/scenarios').json()
        self.assertTrue(body['hypothetical'])
        self.assertIn('did NOT receive stoves', body['banner'])
        scenario = next(s for s in body['scenarios'] if s['id'] == 'no_stoves')
        self.assertTrue(scenario['default'])
        names = {a['name'] for a in scenario['assumptions']}
        self.assertTrue({'device_cost_barrier', 'programme_trust_drop', 'unanswered_rumour_risk'} <= names)
        self.assertTrue(all(a['rationale'] and isinstance(a['value'], float) for a in scenario['assumptions']))

    def test_no_stoves_lowers_adoption_with_the_journeys_twin(self):
        body = self.run_sandbox(self.provoking)
        self.assertEqual(body['model']['mode'], 'hybrid')  # the digital stage's twin
        self.assertEqual(body['model']['baseline_from_stage'], 'digital')
        base, cf = body['baseline'], body['counterfactual']
        self.assertEqual(len(base['trajectory']), len(cf['trajectory']))
        self.assertLess(cf['final']['adoption'], base['final']['adoption'])
        self.assertLess(body['difference']['final_adoption'], 0)
        self.assertLessEqual(cf['final']['adoption_lower'], cf['final']['adoption'])
        self.assertGreaterEqual(cf['final']['adoption_upper'], cf['final']['adoption'])
        changed = body['parameters_changed']
        self.assertGreater(changed['barrier_score']['counterfactual'], changed['barrier_score']['baseline'])
        self.assertLess(changed['trust_score']['counterfactual'], changed['trust_score']['baseline'])
        self.assertGreater(changed['misinformation_risk']['counterfactual'], changed['misinformation_risk']['baseline'])
        # Population model when the journey has no digital twin run yet
        simple = self.run_sandbox(self.simple, horizon_days=90)
        self.assertEqual(simple['model']['mode'], 'compartmental')
        self.assertEqual(simple['model']['horizon_days'], 90)
        self.assertLess(simple['counterfactual']['final']['adoption'], simple['baseline']['final']['adoption'])

    def test_everything_is_labelled_hypothetical_and_stored_apart(self):
        body = self.run_sandbox(self.provoking)
        self.assertTrue(body['hypothetical'])
        self.assertIn('did NOT receive stoves', body['banner'])
        self.assertTrue(body['counterfactual']['hypothetical'])
        for message in body['prebunks'] + body['counter_narratives']:
            self.assertTrue(message['hypothetical'], message['id'])
        self.assertTrue(body['limits'])
        self.assertGreaterEqual(body['summary'].count('. '), 2)
        stored = self.client.get(f"/engine/sandbox/runs/{body['run_id']}")
        self.assertEqual(stored.status_code, 200)
        self.assertEqual(stored.json()['run_id'], body['run_id'])
        listed = self.client.get('/engine/sandbox/runs', params={'journey_id': self.provoking['id']}).json()
        self.assertIn(body['run_id'], [run['run_id'] for run in listed['runs']])
        self.assertEqual(self.client.get(f'/engine/sandbox/runs/{uuid4()}').status_code, 404)

    def test_journey_is_unchanged_by_a_run(self):
        before = self.client.get(f"{self.provoking['base']}?full=true").json()
        self.run_sandbox(self.provoking)
        after = self.client.get(f"{self.provoking['base']}?full=true").json()
        self.assertEqual(before, after)
        self.assertNotIn('sandbox', str(after['outputs']).lower())

    def test_messages_target_the_rumours_in_the_notes(self):
        body = self.run_sandbox(self.provoking)
        prebunks, counters = body['prebunks'], body['counter_narratives']
        self.assertTrue(prebunks and counters)
        targets = {t['id'] for t in body['targets']}
        self.assertTrue({'explosion', 'trick', 'vested_interest', 'taste', 'breakage', 'tradition'} <= targets, targets)
        self.assertEqual(prebunks[0]['target_id'], body['targets'][0]['id'])
        explosion = next(p for p in prebunks if p['target_id'] == 'explosion')
        for part in ('forewarning', 'weakened_dose', 'technique_exposure', 'refutational_preemption'):
            self.assertTrue(explosion[part], part)
        self.assertIn('explode', explosion['weakened_dose'].lower())
        self.assertIn('Without a stove of your own', explosion['refutational_preemption'])
        self.assertEqual(body['top_messages'][0], prebunks[0]['id'])
        self.assertTrue(all(c['text'] and c['correction'] and c['call_to_action'] for c in counters))
        self.assertIn('Top messages to test', body['summary'])

    def test_overrides_and_errors(self):
        mild = self.run_sandbox(self.provoking, overrides={'device_cost_barrier': 0.0, 'programme_trust_drop': 0.0,
                                                           'unanswered_rumour_risk': 0.0, 'starting_adoption_factor': 1.0})
        strong = self.run_sandbox(self.provoking)
        self.assertGreater(mild['counterfactual']['final']['adoption'], strong['counterfactual']['final']['adoption'])
        bad = self.client.post('/engine/sandbox/counterfactual', json={'journey_id': self.provoking['id'], 'overrides': {'nope': 1}})
        self.assertEqual(bad.status_code, 422)
        self.assertEqual(self.client.post('/engine/sandbox/counterfactual', json={
            'journey_id': self.provoking['id'], 'scenario': 'cheaper_lpg'}).status_code, 422)

    def test_unknown_or_unencoded_journey(self):
        for journey_id in (str(uuid4()), 'not-a-uuid'):
            response = self.client.post('/engine/sandbox/counterfactual', json={'journey_id': journey_id})
            self.assertEqual(response.status_code, 404, journey_id)
        created = self.client.post(f'/engine/workspaces/{self.ws}/journeys', json={'question': 'An empty journey for the test'})
        response = self.client.post('/engine/sandbox/counterfactual', json={'journey_id': created.json()['journey_id'],
                                                                             'workspace_id': self.ws})
        self.assertEqual(response.status_code, 409)


if __name__ == '__main__':
    unittest.main(verbosity=2)
