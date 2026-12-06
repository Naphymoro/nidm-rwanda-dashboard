"""Validation workshop tests: Krippendorff's alpha against textbook values and properties, kappa, and the end-to-end
workshop flow (sample and journey sessions, blind coding, reveal, results, CSV export) with isolated data."""
import csv
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
TEMP = tempfile.TemporaryDirectory(prefix='nidm-validation-tests-')
os.environ['NDIM_DATA_DIR'] = TEMP.name
os.environ.pop('DATABASE_URL', None)
os.environ.pop('NDIM_REQUIRE_DATABASE', None)
from fastapi.testclient import TestClient
from app.main import app
from app import validation_workshop as vw

N = np.nan
# Krippendorff (2011), "Computing Krippendorff's alpha-reliability", worked example: 4 observers, 12 units, missing data.
# Published values: nominal 0.743, interval 0.849.
K2011 = [[1, 2, 3, 3, 2, 1, 4, 1, 2, N, N, N],
         [1, 2, 3, 3, 2, 2, 4, 1, 2, 5, N, 3],
         [N, 3, 3, 3, 2, 3, 4, 2, 2, 5, 1, N],
         [1, 2, 3, 3, 2, 4, 4, 1, 2, 5, 1, N]]


class Statistics(unittest.TestCase):
    def test_textbook_values(self):
        self.assertAlmostEqual(vw.krippendorff_alpha(K2011, 'nominal'), 0.743, places=3)
        self.assertAlmostEqual(vw.krippendorff_alpha(K2011, 'interval'), 0.849, places=3)

    def test_perfect_agreement_is_one(self):
        data = [[0, 0.25, 1, 0.5], [0, 0.25, 1, 0.5], [0, 0.25, 1, 0.5]]
        self.assertEqual(vw.krippendorff_alpha(data, 'interval'), 1.0)
        self.assertEqual(vw.krippendorff_alpha(data, 'nominal'), 1.0)

    def test_random_coders_near_zero(self):
        rng = np.random.default_rng(1)
        data = rng.integers(1, 6, size=(5, 400)).astype(float)
        self.assertLess(abs(vw.krippendorff_alpha(data, 'interval')), 0.08)
        self.assertLess(abs(vw.krippendorff_alpha(data, 'nominal')), 0.08)

    def test_no_variation_is_undefined(self):
        self.assertIsNone(vw.krippendorff_alpha([[1, 1, 1], [1, 1, 1]], 'interval'))

    def test_constant_predictor_has_no_skill(self):
        rng = np.random.default_rng(2)
        truth = rng.uniform(0, 1, 40)
        human = truth + rng.normal(0, 0.05, 40)
        self.assertGreater(vw.krippendorff_alpha([truth, human], 'interval'), 0.8)
        self.assertLessEqual(vw.krippendorff_alpha([np.full(40, truth.mean()), human], 'interval'), 0.05)
        self.assertIsNone(vw.spearman(np.full(40, 0.5), human))

    def test_kappa_and_spearman(self):
        self.assertEqual(vw.cohen_kappa(['a', 'b', 'a', 'b'], ['a', 'b', 'a', 'b']), 1.0)
        # 2x2 table [[20, 5], [10, 15]]: po = 0.7, pe = 0.5, kappa = 0.4
        a = ['y'] * 25 + ['n'] * 25
        b = ['y'] * 20 + ['n'] * 5 + ['y'] * 10 + ['n'] * 15
        self.assertAlmostEqual(vw.cohen_kappa(a, b), 0.4)
        self.assertAlmostEqual(vw.spearman([1, 2, 3, 4], [10, 20, 30, 40]), 1.0)
        self.assertAlmostEqual(vw.spearman([1, 2, 3, 4], [4, 3, 2, 1]), -1.0)

    def test_bootstrap_interval_contains_estimate(self):
        low, high = vw.bootstrap_alpha(np.array(K2011, dtype=float), 'interval')
        self.assertLessEqual(low, 0.849)
        self.assertGreaterEqual(high, 0.849)


def code(trust=4, barrier=3, sentiment=0, rumour='no', stance='none', themes=('trust',), **extra):
    return {'trust_innovation': extra.get('innovation'), 'trust_messenger': extra.get('messenger', 4),
            'trust_institutions': extra.get('institutions'), 'trust_overall': trust, 'barrier': barrier,
            'sentiment': sentiment, 'rumour_present': rumour, 'stance': stance, 'themes': list(themes)}


class Workshop(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)

    def make(self, **body):
        response = self.client.post('/validate/sessions', json=body)
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def test_page_and_codebook(self):
        page = self.client.get('/validate')
        self.assertEqual(page.status_code, 200)
        self.assertIn('Validation workshop', page.text)
        self.assertNotIn('https://', page.text.split('</head>')[0])  # no CDN
        book = self.client.get('/validate/codebook').json()
        ids = [item['id'] for item in book['items']]
        for item in ('trust_innovation', 'trust_messenger', 'trust_institutions', 'trust_overall', 'barrier', 'sentiment',
                     'rumour_present', 'stance', 'themes'):
            self.assertIn(item, ids)
        barrier = next(item for item in book['items'] if item['id'] == 'barrier')
        self.assertEqual([o['score'] for o in barrier['options']], [0, 0.25, 0.5, 0.75, 1])
        self.assertTrue(all(o['example'] for o in barrier['options']))
        self.assertIn('version', book)

    def test_end_to_end_sample_session(self):
        created = self.make(source='sample', dataset_id='cooking-provoking')
        sid, key = created['session_id'], created['facilitator_key']
        base = f'/validate/sessions/{sid}'
        self.assertEqual(len(created['notes']), 4)
        self.assertNotIn('machine', created)
        # Three coders; slightly different readings of the four notes.
        plans = {
            'Aline': [code(4, 5, -1, 'yes', 'endorses', ('safety', 'misinformation', 'trust')),
                      code(1, 4, -2, 'yes', 'endorses', ('affordability', 'maintenance')),
                      code(2, 4, -1, 'yes', 'endorses', ('misinformation', 'convenience')),
                      code(3, 4, 0, 'no', 'none', ('social_norms', 'convenience'))],
            'Bosco': [code(3, 5, -1, 'yes', 'endorses', ('safety', 'misinformation')),
                      code(1, 4, -1, 'yes', 'neutral', ('affordability', 'maintenance', 'trust')),
                      code(2, 3, -1, 'yes', 'endorses', ('misinformation',)),
                      code(3, 3, 1, 'no', 'none', ('social_norms', 'habit'))],
            'Chantal': [code(4, 4, -2, 'yes', 'endorses', ('safety', 'misinformation')),
                        code(2, 5, -2, 'yes', 'endorses', ('affordability', 'maintenance')),
                        code(3, 4, -1, 'yes', 'neutral', ('misinformation',)),
                        code(4, 3, 0, 'no', 'none', ('social_norms',))],
        }
        coders = {}
        for name, plan in plans.items():
            joined = self.client.post(f'{base}/coders', json={'name': name})
            self.assertEqual(joined.status_code, 201, joined.text)
            coders[name] = joined.json()['coder_id']
        # Rejoining by name returns the same coder (a phone that lost its tab).
        self.assertEqual(self.client.post(f'{base}/coders', json={'name': 'aline'}).json()['coder_id'], coders['Aline'])
        # Blind: no machine scores before submitting, results locked before reveal.
        self.assertNotIn('machine', self.client.get(f'{base}/coders/{coders["Aline"]}').json())
        self.assertEqual(self.client.get(f'{base}/results').status_code, 403)
        self.assertEqual(self.client.post(f'{base}/reveal').status_code, 403)
        # Validation of codes.
        bad = self.client.put(f'{base}/coders/{coders["Aline"]}/codes/n1', json={'codes': code(rumour='yes', stance='none')})
        self.assertEqual(bad.status_code, 422)
        bad = self.client.put(f'{base}/coders/{coders["Aline"]}/codes/n1', json={'codes': code(trust=7)})
        self.assertEqual(bad.status_code, 422)
        self.assertEqual(self.client.post(f'{base}/coders/{coders["Aline"]}/submit').status_code, 409)  # nothing coded yet
        for name, plan in plans.items():
            for index, codes in enumerate(plan, 1):
                response = self.client.put(f'{base}/coders/{coders[name]}/codes/n{index}', json={'codes': codes})
                self.assertEqual(response.status_code, 200, response.text)
            submitted = self.client.post(f'{base}/coders/{coders[name]}/submit')
            self.assertEqual(submitted.status_code, 200, submitted.text)
            self.assertIn('keyword', submitted.json()['machine']['n1'])
        locked = self.client.put(f'{base}/coders/{coders["Aline"]}/codes/n1', json={'codes': code()})
        self.assertEqual(locked.status_code, 409)
        progress = self.client.get(base).json()['progress']
        self.assertTrue(all(row['submitted'] and row['coded'] == 4 for row in progress))
        # Facilitator sees results with the key; then reveals for everyone.
        results = self.client.get(f'{base}/results', headers={'X-Facilitator-Key': key})
        self.assertEqual(results.status_code, 200, results.text)
        body = results.json()
        self.assertEqual(body['coders'], ['Aline', 'Bosco', 'Chantal'])
        by_item = {entry['item']: entry for entry in body['constructs']}
        trust = by_item['trust_overall']
        self.assertIsNotNone(trust['humans']['alpha'])
        self.assertGreater(trust['humans']['alpha'], 0.3)
        self.assertEqual(len(trust['humans']['ci95']), 2)
        keyword = trust['machine']['keyword']
        for key_name in ('mae', 'bias', 'spearman', 'machine_human_alpha', 'pct_of_human_alpha', 'n'):
            self.assertIn(key_name, keyword)
        baseline = trust['machine']['constant_baseline']
        self.assertIsNone(baseline['spearman'])
        self.assertLess(baseline['machine_human_alpha'], 0.1)
        self.assertEqual(len(by_item['rumour_present']['humans']['pairwise_kappa']), 3)
        self.assertEqual(by_item['rumour_present']['humans']['alpha'], 1.0)
        self.assertIn('keyword', by_item['rumour_present']['machine'])
        self.assertIn('stance', by_item)
        self.assertTrue(by_item['themes']['per_theme'])
        self.assertIn('keyword', by_item['themes']['machine'])
        self.assertEqual(body['readers'], ['keyword'])  # samples have no Claude reading
        disagreements = body['disagreements']
        self.assertEqual(len(disagreements), 4)
        self.assertEqual(disagreements, sorted(disagreements, key=lambda row: -row['disagreement']))
        self.assertTrue(body['caveats'])
        self.client.post(f'{base}/reveal', headers={'X-Facilitator-Key': key}).raise_for_status()
        self.assertEqual(self.client.get(f'{base}/results').status_code, 200)
        # Exports.
        exported = self.client.get(f'{base}/export.csv')
        self.assertEqual(exported.status_code, 200)
        rows = list(csv.DictReader(io.StringIO(exported.text)))
        self.assertEqual(len(rows), 3 * 4 * len(vw.CODEBOOK['items']))
        barrier_row = next(r for r in rows if r['coder'] == 'Aline' and r['note_id'] == 'n1' and r['item'] == 'barrier')
        self.assertEqual((barrier_row['value'], barrier_row['score']), ('5', '1.0'))
        download = self.client.get(f'{base}/results?download=true')
        self.assertIn('attachment', download.headers['content-disposition'])
        self.assertIn('constructs', download.json())
        self.assertTrue(any(row['session_id'] == sid for row in self.client.get('/validate/sessions').json()['sessions']))

    def test_journey_session_uses_accepted_records_only(self):
        ws = self.client.post('/workspaces', json={'name': 'Validation test'}).json()['workspace_id']
        journey = self.client.post(f'/engine/workspaces/{ws}/journeys', json={'question': 'How might trusted messengers change clean cooking adoption?'}).json()
        base = f"/engine/workspaces/{ws}/journeys/{journey['journey_id']}"
        texts = ['Households say the improved stoves save charcoal and they trust the health worker who showed them, but the price is too high.',
                 'Families worry about repair costs and whether spare parts can be found nearby; some heard the stove explodes.',
                 'A third note the researcher rejects because it repeats the first one with only a few words changed here.']
        records = [{'text': t, 'admin_unit': 'Kicukiro / Niboye', 'source_name': 'Field team', 'period': '2026-Q2', 'consent': 'research_use'}
                   for t in texts]
        ids = [r['record_id'] for r in self.client.post(f'{base}/evidence', json={'records': records}).json()['records']]
        self.client.post(f'{base}/review', json={'decisions': [{'record_id': ids[0], 'decision': 'accept'},
                                                               {'record_id': ids[1], 'decision': 'accept'},
                                                               {'record_id': ids[2], 'decision': 'reject'}],
                                                 'approval_statement': 'Yes, I approve these decisions as reviewed.'}).raise_for_status()
        self.client.post(f'{base}/stages/encoding', json={}).raise_for_status()
        created = self.make(source='journey', workspace=ws, journey_id=journey['journey_id'])
        self.assertEqual([n['text'] for n in created['notes']], texts[:2])  # full text, not the 160-character excerpt
        session = vw.load(created['session_id'])
        self.assertEqual(session['source']['keyword_method'], "keyword scores saved at the journey's stage 4")
        self.assertIsNotNone(session['machine']['n1']['keyword']['trust'])
        self.assertEqual(self.client.post('/validate/sessions', json={'source': 'journey', 'workspace': ws,
                                                                      'journey_id': '00000000-0000-0000-0000-000000000000'}).status_code, 404)

    def test_bad_ids(self):
        self.assertEqual(self.client.get('/validate/sessions/not-a-uuid').status_code, 404)
        self.assertEqual(self.client.post('/validate/sessions', json={'source': 'sample', 'dataset_id': 'nope'}).status_code, 404)


if __name__ == '__main__':
    unittest.main()
