"""Keyword encoder and keyword inoculation diagnosis: negation, rumour stance, inflections, length and repetition
invariance, metadata invariance, misplaced words, discriminant validity of sentiment, and the matched-word evidence.

Each probe of the measurement review (rumour rejection read as distrust, "do not distrust" read as distrust, metadata
moving the score, a merged transcript scoring higher than its notes) is a test here."""
import os
from pathlib import Path
import statistics
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
os.environ['NDIM_DATA_DIR'] = tempfile.mkdtemp(prefix='nidm-encoder-')
os.environ['NDIM_SENTIMENT_MODEL'] = '/nonexistent'
from app.encoding import KEYWORDS, TOPIC_KEYWORDS, encode_rule_based, keyword_counts, keyword_lists  # noqa: E402
from app.inoculation import diagnose_inoculation_rule_based  # noqa: E402
from app.sample_datasets import DATASETS  # noqa: E402
from app.schemas import EncodedNarrative, NarrativeMetadata, NarrativeRecord  # noqa: E402

REJECT = 'Nobody believes the rumour that stoves explode; we know it is false.'
BELIEVE = 'Many buyers believe the rumour that stoves explode.'


def record(text, country=None, place=None, provenance=None):
    return NarrativeRecord(narrative_id='t', text=text, metadata=NarrativeMetadata(
        source_type='field_note', country=country, admin_unit=place, provenance=provenance or {}))


def read(text, topic='clean_cooking', **meta):
    rec = record(text, **meta)
    encoded = encode_rule_based(rec, topic=topic)
    return encoded, diagnose_inoculation_rule_based(rec, encoded)


def sample_texts(dataset_id):
    dataset = next(d for d in DATASETS if d['id'] == dataset_id)
    return [r.get('translation_en') or r['text'] for r in dataset['records']], dataset['topic_id']


class CountTests(unittest.TestCase):
    def test_negated_trust_counts_as_distrust(self):
        for text in ('i do not trust the subsidy', 'nobody trusted the seller', 'we no longer trust them', 'i never believe them'):
            counts = keyword_counts(text)
            self.assertEqual((counts['trust_positive'], counts['trust_negative']), (0, 1), text)
        self.assertEqual(keyword_counts('i trust the nurse')['trust_positive'], 1)

    def test_negated_distrust_is_not_distrust(self):
        counts = keyword_counts('i do not distrust the technician')
        self.assertEqual((counts['trust_positive'], counts['trust_negative']), (1, 0))
        self.assertEqual(keyword_counts('there is no doubt')['trust_negative'], 0)
        encoded, _ = read('I do not distrust the technician.')
        self.assertGreaterEqual(encoded.trust_score, 0.5)

    def test_inflections_match(self):
        for text in ('everyone trusts the nurse', 'they trusted the nurse', 'trusting the nurse is easy', 'she believes him'):
            self.assertEqual(keyword_counts(text)['trust_positive'], 1, text)
        self.assertEqual(read('Everyone trusts the health worker.')[0].trust_score, read('Everyone trust the health worker.')[0].trust_score)
        self.assertEqual(keyword_counts('the rumours spread')['misinformation'], 1)

    def test_negation_looks_three_words_back_only(self):
        counts = keyword_counts('it is not that people here in the village trust it')
        self.assertEqual(counts['trust_positive'], 1)

    def test_mixed_stances_are_both_counted(self):
        counts = keyword_counts('i do not trust the vaccine, but i trust the nurse', 'vaccines')
        self.assertEqual((counts['trust_positive'], counts['trust_negative'], counts['messenger']), (1, 1, 1))

    def test_negated_benefit_counts_as_refusal(self):
        counts = keyword_counts('it did not save money')
        self.assertEqual((counts['positive_stance'], counts['negative_stance']), (0, 1))

    def test_topic_lists_add_to_the_cooking_lists(self):
        self.assertEqual(keyword_counts('they say it causes infertility')['misinformation'], 1)  # the hearsay frame only
        self.assertEqual(keyword_counts('they say it causes infertility', 'vaccines')['misinformation'], 2)
        for topic, extra in TOPIC_KEYWORDS.items():
            merged = keyword_lists(topic)
            for name, words in KEYWORDS.items():
                self.assertEqual(merged[name][:len(words)], words, (topic, name))  # cooking lists unchanged, first

    def test_a_phrase_inside_a_longer_match_counts_once(self):
        counts = keyword_counts('the community health worker came', 'vaccines')
        self.assertEqual((counts['messenger'], counts['health'], counts['local_grounding']), (1, 0, 0))
        self.assertEqual(keyword_counts('the health worker came')['messenger'], 1)


class RumourStanceTests(unittest.TestCase):
    def test_rejecting_a_rumour_scores_more_trust_and_less_misinformation_than_believing_it(self):
        rejected, rejected_diagnosis = read(REJECT)
        believed, believed_diagnosis = read(BELIEVE)
        self.assertGreater(rejected.trust_score, believed.trust_score + 0.15)
        self.assertGreaterEqual(rejected.trust_score, 0.5)
        self.assertLess(rejected_diagnosis.misinformation_risk_score, believed_diagnosis.misinformation_risk_score - 0.3)
        self.assertFalse(rejected_diagnosis.booster_needed)
        self.assertTrue(believed_diagnosis.booster_needed)
        self.assertEqual((rejected.keyword_evidence['rumour_stance'], believed.keyword_evidence['rumour_stance']), ('rejected', 'endorsed'))

    def test_rejection_phrasings(self):
        for text in ('The rumour that the stove explodes is not true.', 'People say gas explodes but it is a lie.',
                     'The rumour about poison is wrong.', 'Nobody believes the rumour about poison.'):
            encoded, diagnosis = read(text)
            self.assertIn(encoded.keyword_evidence['rumour_stance'], ('rejected', 'contested'), text)
            self.assertGreaterEqual(encoded.trust_score, read(BELIEVE)[0].trust_score + 0.1, text)
            self.assertLess(diagnosis.misinformation_risk_score, read(BELIEVE)[1].misinformation_risk_score, text)

    def test_believing_a_rumour_is_not_trust(self):
        for text in (BELIEVE, 'Sellers say the stoves break. Many buyers believe them.', 'I heard a rumour about poison. Some mothers believe it.'):
            counts = keyword_counts(text)
            self.assertEqual(counts['trust_positive'], 0, text)
            self.assertGreaterEqual(counts['rumour_endorsed'], 1, text)
            self.assertLess(read(text)[0].trust_score, 0.5, text)
        self.assertEqual(keyword_counts('they believe the change helps only the rich')['trust_positive'], 0)  # a claim, not trust

    def test_sample_rumours_are_detected_and_need_a_booster(self):
        for dataset_id, index in (('vaccine-provoking', 3), ('vaccine-provoking', 2), ('cooking-provoking', 2),
                                  ('cooking-provoking', 0), ('transition-provoking', 0), ('vaccine-simple', 1)):
            texts, topic = sample_texts(dataset_id)
            encoded, diagnosis = read(texts[index], topic)
            self.assertNotEqual(encoded.keyword_evidence['rumour_stance'], 'none', (dataset_id, index))
            self.assertTrue(diagnosis.booster_needed, (dataset_id, index))
            self.assertGreaterEqual(diagnosis.misinformation_risk_score, 0.45, (dataset_id, index))
            self.assertEqual(diagnosis.misinformation_mechanism, 'rumor', (dataset_id, index))
        texts, topic = sample_texts('vaccine-provoking')
        _, debunked = read(texts[3], topic)  # "many people say ... causes infertility, but the health worker told us it is not true"
        self.assertEqual(debunked.evidence_spans['rumour_stance'], 'contested')
        self.assertIn('contested', debunked.model_notes)

    def test_notes_without_a_rumour_get_no_booster(self):
        for dataset_id, index in (('cooking-simple', 2), ('vaccine-simple', 0), ('vaccine-simple', 2), ('transition-simple', 1)):
            texts, topic = sample_texts(dataset_id)
            _, diagnosis = read(texts[index], topic)
            self.assertFalse(diagnosis.booster_needed, (dataset_id, index))

    def test_diagnosis_without_an_encoding_uses_every_topic_list(self):
        _, diagnosis = read('Many people say the vaccine causes infertility.', 'clean_cooking')
        rec = record('Many people say the vaccine causes infertility.')
        alone = diagnose_inoculation_rule_based(rec)
        self.assertIn('infertility', alone.evidence_spans['rumour'])
        self.assertTrue(alone.booster_needed)


class InvarianceTests(unittest.TestCase):
    def test_one_transcript_scores_like_the_mean_of_its_notes(self):
        texts, topic = sample_texts('cooking-provoking')
        notes = [read(t, topic)[0] for t in texts]
        merged = read(' '.join(texts), topic)[0]
        for field in ('trust_score', 'adoption_barrier_score', 'sentiment'):
            mean = statistics.mean(getattr(n, field) for n in notes)
            self.assertLess(abs(getattr(merged, field) - mean), 0.05, field)
        for dataset in DATASETS:
            texts = [r.get('translation_en') or r['text'] for r in dataset['records']]
            notes = [read(t, dataset['topic_id'])[0] for t in texts]
            merged = read(' '.join(texts), dataset['topic_id'])[0]
            for field in ('trust_score', 'adoption_barrier_score'):
                self.assertLess(abs(getattr(merged, field) - statistics.mean(getattr(n, field) for n in notes)), 0.05, (dataset['id'], field))

    def test_repeating_a_note_does_not_change_its_scores(self):
        for text in ('The price is high.', sample_texts('cooking-provoking')[0][1]):
            once, once_diagnosis = read(text)
            thrice, thrice_diagnosis = read(' '.join([text] * 3))
            for field in ('trust_score', 'adoption_barrier_score', 'sentiment', 'confidence'):
                self.assertLessEqual(abs(getattr(once, field) - getattr(thrice, field)), 0.02, (text, field))
            self.assertLessEqual(abs(once_diagnosis.misinformation_risk_score - thrice_diagnosis.misinformation_risk_score), 0.02)

    def test_metadata_does_not_move_the_scores(self):
        text = sample_texts('cooking-simple')[0][0]
        bare, bare_diagnosis = read(text)
        placed, placed_diagnosis = read(text, country='Rwanda', place='Kicukiro / Niboye', provenance={'question_title': 'Q1'})
        for field in ('trust_score', 'adoption_barrier_score', 'sentiment', 'confidence'):
            self.assertEqual(getattr(bare, field), getattr(placed, field), field)
        self.assertEqual(bare_diagnosis.misinformation_risk_score, placed_diagnosis.misinformation_risk_score)
        self.assertEqual(bare_diagnosis.confidence, placed_diagnosis.confidence)

    def test_an_empty_note_is_neutral_with_low_confidence(self):
        for meta in ({}, {'country': 'Rwanda', 'place': 'Musanze / Muhoza'}):
            encoded, diagnosis = read('We talked.', **meta)
            self.assertEqual((encoded.trust_score, encoded.adoption_barrier_score, encoded.sentiment), (0.5, 0.3, 0.0))
            self.assertLess(encoded.confidence, 0.3)
            self.assertFalse(diagnosis.booster_needed)
        self.assertLess(read('We talked.')[0].confidence, read(sample_texts('cooking-simple')[0][0])[0].confidence - 0.2)


class MisplacedWordTests(unittest.TestCase):
    def test_fear_is_a_feeling_and_a_barrier_not_distrust(self):
        encoded, _ = read('They fear the price of gas.')
        self.assertEqual(encoded.trust_score, 0.5)
        self.assertGreater(encoded.adoption_barrier_score, read('The price of gas.')[0].adoption_barrier_score)
        self.assertLess(encoded.sentiment, 0)

    def test_safe_does_not_raise_the_barrier(self):
        safe, _ = read('The nurse told us the vaccine is safe.', 'vaccines')
        self.assertLessEqual(safe.adoption_barrier_score, 0.3)
        self.assertGreater(read('The nurse told us the vaccine is not safe.', 'vaccines')[0].adoption_barrier_score, 0.3)

    def test_family_words_and_used_are_not_habit_barriers(self):
        for text in ('A mother said the stove helped her family.', 'My husband cooks.',
                     'My neighbour has used an LPG stove for a year with no problem.'):
            self.assertEqual(keyword_counts(text)['habit'], 0, text)
        self.assertLessEqual(read('A mother said the stove helped her family.')[0].adoption_barrier_score, 0.3)
        self.assertEqual(keyword_counts('we are used to charcoal')['habit'], 1)

    def test_clean_stoves_taking_income_is_not_a_benefit(self):
        counts = keyword_counts('the sellers say the clean stoves will take their income')
        self.assertEqual(counts['positive_stance'], 0)
        self.assertEqual(keyword_counts('the kitchen air is cleaner now')['positive_stance'], 1)

    def test_market_counts_once(self):
        counts = keyword_counts('we met at the market')
        self.assertEqual((counts['affordability'], counts['social'], counts['local_grounding']), (0, 0, 1))

    def test_health_and_place_words_do_not_raise_trust(self):
        self.assertEqual(read('The children cough from the smoke in the village.')[0].trust_score, 0.5)


class SentimentTests(unittest.TestCase):
    def test_sentiment_is_not_the_trust_score_again(self):
        trust, sentiment = [], []
        for dataset in DATASETS:
            for r in dataset['records']:
                encoded = read(r.get('translation_en') or r['text'], dataset['topic_id'])[0]
                trust.append(encoded.trust_score)
                sentiment.append(encoded.sentiment)
        self.assertLess(statistics.correlation(trust, sentiment), 0.7)  # was 0.90 when sentiment reused the trust counts
        self.assertEqual(read('Everyone trusts the health worker.')[0].sentiment, 0.0)


class InterviewTests(unittest.TestCase):
    def test_prompt_inviting_an_answer_is_a_question(self):
        from app.encoding import is_interviewer_question
        self.assertTrue(is_interviewer_question("Okay, you're going to tell us how much it cost you"))
        self.assertFalse(is_interviewer_question("Okay, it cost me a lot of money"))

    def test_interviewer_questions_are_not_the_participants_words(self):
        from app.encoding import analyse_text
        answer = 'We cook with charcoal at home. The price of gas is high.'
        asked = ('Have you heard stories about safety or the taste of the food? Do you trust that person? '
                 'What do people around you say about gas? ' + answer)
        self.assertEqual(analyse_text(asked, 'cooking')['rumour_stance'], 'none')
        self.assertEqual(analyse_text(asked, 'cooking')['interviewer_questions_dropped'], 3)
        self.assertEqual(keyword_counts(asked.lower(), 'cooking'), keyword_counts(answer.lower(), 'cooking'))
        # Machine transcripts drop the question mark; the opener still marks the prompt.
        self.assertEqual(analyse_text('So tell me about the first time you heard about gas cooking. We use charcoal.', 'cooking')['rumour_stance'], 'none')
        # The participant's own question stays.
        self.assertGreater(keyword_counts('why would i pay that price for gas?', 'cooking')['affordability'], 0)
        # A participant reporting a rumour is still read.
        self.assertNotEqual(analyse_text(asked + ' People say the gas explodes.', 'cooking')['rumour_stance'], 'none')


class StanceAcrossSentencesTests(unittest.TestCase):
    def test_spread_then_rejected_is_contested(self):
        from app.encoding import analyse_text
        self.assertEqual(analyse_text('People say the gas explodes. It is not true.', 'cooking')['rumour_stance'], 'contested')

    def test_common_positive_feelings_count(self):
        from app.encoding import sentiment_score
        self.assertGreater(sentiment_score(keyword_counts('we love the new stove, it is great', 'cooking')), 0)


class EvidenceTests(unittest.TestCase):
    def test_matched_words_are_recorded_per_list(self):
        texts, topic = sample_texts('cooking-simple')
        encoded, _ = read(texts[0], topic)
        evidence = encoded.keyword_evidence
        self.assertIn('trust', evidence['matches']['trust_positive'])
        self.assertIn('health worker', evidence['matches']['messenger'])
        self.assertIn('price', evidence['matches']['affordability'])
        self.assertEqual(evidence['topic'], 'clean_cooking')
        self.assertIn('matched: ', encoded.model_notes)
        negated, _ = read('I do not trust the subsidy.')
        self.assertIn('not trust', negated.keyword_evidence['matches']['trust_negative'])
        self.assertTrue(negated.keyword_evidence['negated'])
        EncodedNarrative.model_validate(encoded.model_dump(mode='json'))  # round-trips through the schema
        self.assertIsNone(EncodedNarrative(narrative_id='x', encoding_mode='ai').keyword_evidence)  # optional for other readers


if __name__ == '__main__':
    unittest.main()
