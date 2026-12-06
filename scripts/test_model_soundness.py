"""Properties the models must have whatever their constants: shares stay valid, the long-run level depends on trust
and barrier (not only the speed), more trust never lowers adoption, more barrier never raises it, outreach never lowers
it, and the curve settles."""
import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
os.environ['NDIM_DATA_DIR'] = tempfile.mkdtemp(prefix='nidm-soundness-')
from app.modelling import (bass_discontinuance_curve, compartmental_changes, compartmental_rates, effective_trials,
                           fit_adoption_series, run_compartmental_model, run_digital_twin)
from app.schemas import ModelMode

GRID = [0.1, 0.3, 0.5, 0.7, 0.9]


def final(trust, barrier, strength=0.0, days=365, **extra):
    return run_compartmental_model(days, {'trust_score': trust, 'barrier_score': barrier, 'intervention_strength': strength, **extra})[-1]['adoption']


class PopulationModelSoundness(unittest.TestCase):
    def test_shares_stay_valid(self):
        for trust in GRID:
            for barrier in GRID:
                for day in run_compartmental_model(200, {'trust_score': trust, 'barrier_score': barrier, 'intervention_strength': 0.5}):
                    shares = [day[k] for k in 'SMTIR']
                    self.assertAlmostEqual(sum(shares), 1.0, places=9)
                    self.assertTrue(all(0.0 <= v <= 1.0 for v in shares))

    def test_population_is_conserved_by_the_equations_themselves(self):
        # On the raw daily changes, before the rescaling: every flow has a source and a destination.
        import random
        rng = random.Random(7)
        for _ in range(500):
            shares = [rng.random() for _ in range(5)]
            state = dict(zip('SMTIR', [v / sum(shares) for v in shares]))
            params = {key: rng.random() for key in ('trust_score', 'barrier_score', 'narrative_influence', 'intervention_strength',
                                                   'inoculation_strength', 'misinformation_risk', 'reactance_penalty',
                                                   'trusted_messenger_fit', 'resistance_growth', 'misinformation_decay')}
            change = compartmental_changes(state, compartmental_rates(params))
            self.assertAlmostEqual(sum(change.values()), 0.0, places=14)
            self.assertTrue(all(state[k] + change[k] >= 0 for k in state), 'one day never takes more people than a share holds')

    def test_long_run_level_depends_on_trust_and_barrier(self):
        # Before the adopter stop rate, every pair ended near 0.95-1.0.
        low, high = final(0.2, 0.8), final(0.9, 0.1)
        self.assertLess(low, 0.6)
        self.assertGreater(high, 0.7)
        self.assertGreater(high - low, 0.25)

    def test_more_trust_never_lowers_and_more_barrier_never_raises_adoption(self):
        for barrier in GRID:
            levels = [final(trust, barrier) for trust in GRID]
            self.assertEqual(levels, sorted(levels), f'barrier {barrier}: {levels}')
        for trust in GRID:
            levels = [final(trust, barrier) for barrier in GRID]
            self.assertEqual(levels, sorted(levels, reverse=True), f'trust {trust}: {levels}')

    def test_outreach_never_lowers_adoption(self):
        for trust in GRID:
            for barrier in GRID:
                self.assertGreaterEqual(final(trust, barrier, 0.5) + 1e-9, final(trust, barrier, 0.0))

    def test_band_narrows_with_more_evidence_and_holds_the_curve(self):
        widths = []
        for notes in (1, 5, 40):
            last = run_compartmental_model(180, {'trust_score': 0.6, 'barrier_score': 0.4, 'evidence_records': notes})[-1]
            self.assertLessEqual(last['adoption_lower'], last['adoption'])
            self.assertGreaterEqual(last['adoption_upper'], last['adoption'])
            widths.append(last['adoption_upper'] - last['adoption_lower'])
        self.assertEqual(widths, sorted(widths, reverse=True))
        self.assertGreater(widths[0], 2 * widths[-1])
        again = run_compartmental_model(180, {'trust_score': 0.6, 'barrier_score': 0.4, 'evidence_records': 5})[-1]
        self.assertEqual(again['adoption_upper'] - again['adoption_lower'], widths[1])  # seeded: reproducible

    def test_the_curve_settles(self):
        curve = run_compartmental_model(1500, {'trust_score': 0.6, 'barrier_score': 0.35, 'intervention_strength': 0.2})
        self.assertLess(abs(curve[-1]['adoption'] - curve[-31]['adoption']), 0.002)


    def test_day_zero_is_the_observed_adoption(self):
        # Before 2026-12 the five starting shares were normalised together: 0.05 started at 0.109 and 0.6 at 0.496.
        for level in (0.0, 0.02, 0.05, 0.3, 0.6, 0.95):
            params = {'trust_score': 0.5, 'barrier_score': 0.6, 'initial_adoption': level, 'inoculation_strength': 0.4,
                      'misinformation_risk': 0.5}
            first = run_compartmental_model(5, params)[0]
            self.assertAlmostEqual(first['adoption'], level, delta=1e-3)
            self.assertAlmostEqual(sum(first[k] for k in 'SMTIR'), 1.0, places=12)
            twin = run_digital_twin(ModelMode.hybrid, 5, {**params, 'network_replicates': 2})[0]
            self.assertAlmostEqual(twin['adoption'], level, delta=1e-3)

    def test_disagreeing_notes_count_for_less_than_identical_ones(self):
        def sd(scores, a=6.0, b=4.0):
            k, m = effective_trials(scores), sum(scores) / len(scores)
            a, b = a + m * k, b + (1 - m) * k
            return (a * b / ((a + b) ** 2 * (a + b + 1))) ** 0.5
        same, split = sd([0.55] * 4), sd([0.1, 1.0, 0.1, 1.0])
        self.assertGreater(split, 1.5 * same)
        self.assertEqual(effective_trials([0.55] * 4), 48)  # agreeing notes keep the old cap of 12 per note

    def test_rules_band_does_not_collapse_with_many_notes(self):
        last = run_compartmental_model(180, {'trust_score': 0.6, 'barrier_score': 0.4, 'evidence_records': 200})[-1]
        evidence, rules = last['adoption_upper'] - last['adoption_lower'], last['rules_upper'] - last['rules_lower']
        self.assertLess(evidence, 0.03)  # the evidence-only band does shrink
        self.assertGreater(rules, 0.1)
        self.assertLessEqual(last['rules_lower'], last['adoption_lower'])
        self.assertGreaterEqual(last['rules_upper'], last['adoption_upper'])
        wide = run_compartmental_model(180, {'trust_score': 0.6, 'barrier_score': 0.4, 'trust_concentration': 14,
                                             'barrier_concentration': 14})[-1]
        self.assertGreater(wide['adoption_upper'] - wide['adoption_lower'], evidence)


class AdoptionFit(unittest.TestCase):
    def test_recovers_known_parameters(self):
        truth = {'A0': 0.05, 'p': 0.01, 'q': 0.3, 'delta': 0.02}
        series = list(bass_discontinuance_curve(range(12), **truth))
        fit = fit_adoption_series(series)
        self.assertEqual(fit['status'], 'fitted')
        self.assertTrue(fit['identifiable'])
        for name, value in truth.items():
            self.assertAlmostEqual(fit['parameters'][name], value, delta=0.05 * value + 1e-4, msg=name)
        self.assertLess(fit['rmse'], 1e-4)

    def test_flat_series_gives_a_flat_fit(self):
        fit = fit_adoption_series([0.12, 0.12, 0.12])
        self.assertEqual(fit['status'], 'fitted')
        self.assertTrue(all(abs(v - 0.12) < 0.02 for v in fit['trajectory']))
        self.assertFalse(fit['identifiable'])  # 3 points, 4 parameters
        self.assertIn('equally spaced', ' '.join(fit['assumptions']))

    def test_declining_series_is_not_fitted_as_rising(self):
        fit = fit_adoption_series([0.30, 0.20, 0.10])
        self.assertEqual(fit['status'], 'fitted')
        self.assertLess(fit['trajectory'][-1], fit['trajectory'][0] - 0.1)

    def test_fit_passes_near_the_data_or_says_not_fitted(self):
        for series in ([0.10, 0.11, 0.12, 0.13, 0.30], [0.10, 0.29, 0.30, 0.30, 0.30], [0.05, 0.07, 0.09, 0.12]):
            fit = fit_adoption_series(series)
            self.assertEqual(fit['status'], 'fitted')
            self.assertLessEqual(fit['rmse'], 0.05)
        zigzag = fit_adoption_series([0.1, 0.9, 0.1, 0.9])
        self.assertEqual(zigzag['status'], 'not_fitted')
        self.assertIsNone(zigzag['parameters'])
        self.assertEqual(fit_adoption_series([0.1, 0.2])['status'], 'not_fitted')


class EvidenceGrade(unittest.TestCase):
    def grade(self, places, texts):
        from app.pipeline import evidence_grade
        from app.schemas import EncodedNarrative, EncodingMode, NarrativeMetadata, NarrativeRecord
        records = [NarrativeRecord(narrative_id=str(i), text=text, metadata=NarrativeMetadata(source_type='field_note', admin_unit=place))
                   for i, (place, text) in enumerate(zip(places, texts))]
        encoded = [EncodedNarrative(narrative_id=str(i), encoding_mode=EncodingMode.manual, confidence=0.8) for i in range(len(records))]
        return evidence_grade(records, encoded)

    def test_one_village_is_never_more_than_learning_only(self):
        # 22 notes from one village used to score C, "pilot_or_targeted_policy_only", with no warning.
        texts = [f'Household {i} says gas is costly and the cylinder refill is far, number {i} {i * 7} {i * 13} week.' for i in range(22)]
        grade = self.grade(['Musanze / Cyuve', 'Musanze/Cyuve', 'musanze / cyuve'] * 7 + ['Musanze / Cyuve'], texts)
        self.assertEqual(grade['grade'], 'D')
        self.assertEqual(grade['distinct_sites'], 1)
        self.assertIn('Only 1 distinct place', grade['warning'])
        self.assertNotIn('policy', grade['readiness'])

    def test_near_duplicates_are_counted_once(self):
        base = 'The stove saves money but the gas refill station is far from our village and the cost keeps rising'
        texts = [base] * 18 + [base + ' again'] * 2 + ['The nurse explained how to light it safely', 'Our leader says the subsidy came late this season',
                                                    'Neighbours laughed at the new pot at first', 'My husband decides what we buy for cooking',
                                                    'Charcoal smoke hurts the children at night']
        grade = self.grade(['A / x', 'B / y', 'C / z', 'D / w', 'E / v'] * 5, texts)
        self.assertEqual(grade['distinct_records'], 6)
        self.assertIn('near-duplicates', grade['warning'])
        self.assertEqual(grade['grade'], 'C')  # 25 notes, 5 places: would be B without merging duplicates
        self.assertEqual(grade['readiness'], 'exploratory')


if __name__ == '__main__':
    unittest.main()
