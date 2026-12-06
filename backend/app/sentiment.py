"""Sentiment from a small classifier trained on African-language tweets, when it is installed; keywords otherwise.

The engine's English keyword heuristic labelled every Kinyarwanda tweet neutral (33% accuracy on 300 held-out AfriSenti
tweets). The AfroXLMR AfriSenti classifier, exported to 8-bit ONNX by scripts/local_ai_training/export_sentiment.py,
scored 74.7% on the same Kinyarwanda tweets and 67.3% on English ones, at about 0.02 s per text on a CPU, with no
PyTorch. It reads tweets, not field notes: check it against your own labelled notes before relying on it.

The model folder (model.onnx, tokenizer.json, labels.json, card.json) is found at NDIM_SENTIMENT_MODEL or
<data folder>/models/sentiment. Without it, or without onnxruntime and tokenizers, sentiment stays the keyword score.
"""
import json
import logging
import os
import re
import threading
from pathlib import Path

from .storage import app_paths

log = logging.getLogger(__name__)
METHOD = 'AfroXLMR AfriSenti classifier (8-bit ONNX)'
_lock = threading.Lock()
_model = {}  # folder -> (session, tokenizer, labels, card) or None when it could not load


def folder():
    configured = os.getenv('NDIM_SENTIMENT_MODEL')
    return Path(configured) if configured else Path(app_paths()['data']) / 'models' / 'sentiment'


def _load():
    path = folder()
    with _lock:
        if str(path) in _model:
            return _model[str(path)]
        loaded = None
        if (path / 'model.onnx').is_file():
            try:
                import onnxruntime
                from tokenizers import Tokenizer
                tokenizer = Tokenizer.from_file(str(path / 'tokenizer.json'))
                card = json.loads((path / 'card.json').read_text()) if (path / 'card.json').is_file() else {}
                tokenizer.enable_truncation(card.get('max_tokens', 128))
                options = onnxruntime.SessionOptions()
                options.intra_op_num_threads = 2  # small and steady: the engine shares the machine
                session = onnxruntime.InferenceSession(str(path / 'model.onnx'), options, providers=['CPUExecutionProvider'])
                loaded = (session, tokenizer, json.loads((path / 'labels.json').read_text()), card)
            except Exception as exc:  # a broken or partial download must never stop the engine
                log.warning('Sentiment classifier at %s could not load (%s); using keywords', path, exc)
        _model[str(path)] = loaded
        return loaded


def status():
    loaded = _load()
    if not loaded:
        return {'available': False, 'method': 'English keyword heuristic', 'folder': str(folder())}
    card = loaded[3]
    return {'available': True, 'method': METHOD, 'source': card.get('source'), 'license': card.get('license'),
            'evaluation': card.get('evaluation')}


def classify(text):
    """{'label', 'probabilities', 'score'} for one text, score = P(positive) - P(negative) in [-1, 1]; None without a model."""
    loaded = _load()
    if not loaded or not (text or '').strip():
        return None
    import numpy as np
    session, tokenizer, labels, _ = loaded
    encoding = tokenizer.encode(text)
    logits = session.run(None, {'input_ids': np.array([encoding.ids], dtype=np.int64),
                                'attention_mask': np.array([encoding.attention_mask], dtype=np.int64)})[0][0]
    probabilities = np.exp(logits - logits.max())
    probabilities = probabilities / probabilities.sum()
    by_label = {label: round(float(p), 4) for label, p in zip(labels, probabilities)}
    return {'label': labels[int(probabilities.argmax())], 'probabilities': by_label,
            'score': round(by_label.get('positive', 0.0) - by_label.get('negative', 0.0), 4)}


# ---------------------------------------------------------------- one entry point for every sentiment method
NEUTRAL_BAND = 0.1  # |score| up to this reads as neutral (the same band as Claude's counts in the journey)
KEYWORD_METHOD = 'English keyword heuristic'
SENTIMENT_LISTS = {'positive_stance': 1, 'feeling_positive': 1, 'negative_stance': -1, 'feeling_negative': -1}
# Common Kinyarwanda function words: enough to tell a Kinyarwanda note from an English one, not a language model.
KINYARWANDA_WORDS = {'ni', 'na', 'kandi', 'ariko', 'ntabwo', 'cyane', 'abantu', 'umuntu', 'iyi', 'ibi', 'ubu', 'nta', 'kuko',
                     'mu', 'ku', 'bya', 'rya', 'ya', 'wa', 'ba', 'yo', 'ko', 'ngo', 'ndetse', 'imbabura', 'amakara', 'inkwi',
                     'guteka', 'twe', 'bavuga', 'bavuze', 'neza', 'nabi', 'murakoze', 'yego', 'oya', 'iki', 'buri', 'gusa'}


def label_of(score):
    if score is None:
        return None
    return 'positive' if score > NEUTRAL_BAND else 'negative' if score < -NEUTRAL_BAND else 'neutral'


def detect_language(text):
    """'rw' when at least a fifth of the words (and two or more) are common Kinyarwanda words, else 'en'."""
    words = [w.lower() for w in re.findall(r"[A-Za-z']+", text or '')]
    hits = sum(w in KINYARWANDA_WORDS for w in words)
    return 'rw' if words and hits >= 2 and hits / len(words) >= 0.2 else 'en'


def _keyword(text):
    from . import encoding  # lazy: encoding imports this module
    analysis = encoding.analyse_text(text)
    scaled = encoding.scaled_counts(analysis['counts'], analysis['scale'])
    score = round(max(-0.8, min(0.8, encoding.sentiment_score(scaled))), 3)  # the clamp encode_rule_based applies
    evidence = {'positive': [], 'negative': []}
    for name, sign in SENTIMENT_LISTS.items():
        evidence['positive' if sign > 0 else 'negative'] += list(dict.fromkeys(analysis['matches'].get(name, [])))
    signals = len(evidence['positive']) + len(evidence['negative'])
    mixed = bool(evidence['positive'] and evidence['negative'])
    confidence = 0.3 if not signals else min(0.7, 0.4 + 0.1 * signals) - (0.15 if mixed else 0.0)
    return {'method': KEYWORD_METHOD, 'score': score, 'label': label_of(score), 'confidence': round(confidence, 2),
            'evidence': evidence, 'negated': [w for w in analysis['negated'] if any(k in w for k in SENTIMENT_LISTS)]}


def analyse_sentiment(text, language='auto', claude_score=None):
    """Sentiment of one text by every method that can read it, with the one the engine uses first.

    language: 'en', 'rw' or 'auto' (a simple word check). Methods: the English keyword heuristic (always runs, but on
    Kinyarwanda it can only say neutral, so it is not used as the answer there); the AfriSenti classifier when installed;
    Claude's judgement when the caller already has one (claude_score, -1 to 1; this function never calls Claude).
    The answer is the classifier's when it ran (as in the journey's encoder), else the keyword score; on Kinyarwanda
    without the classifier the answer is neutral with confidence 0.1 and a note saying it was not really read.
    Returns {label, score (-1..1), method, confidence, evidence {positive, negative}, language, methods {...},
    agreement {...} or None, available_methods [...], note}."""
    text = text or ''
    language = detect_language(text) if language not in ('en', 'rw') else language
    keyword = _keyword(text)
    methods = {'keyword': keyword}
    classified = classify(text)
    if classified:
        methods['classifier'] = {'method': METHOD, 'score': classified['score'], 'label': classified['label'],
                                 'confidence': round(max(classified['probabilities'].values()), 3),
                                 'probabilities': classified['probabilities']}
    if isinstance(claude_score, (int, float)) and not isinstance(claude_score, bool):
        score = round(max(-1.0, min(1.0, float(claude_score))), 3)
        methods['claude'] = {'method': "Claude's judgement (a judgement, not a measurement)", 'score': score, 'label': label_of(score)}
    note = None
    if 'classifier' in methods:
        primary = methods['classifier']
    elif language == 'rw':
        keyword['usable'] = False
        primary = {'method': KEYWORD_METHOD + ' (cannot read Kinyarwanda)', 'score': 0.0, 'label': 'neutral', 'confidence': 0.1}
        note = ('Kinyarwanda text and no sentiment classifier installed: the English keyword reader cannot read it, so '
                '"neutral" here means "not read". Install the AfriSenti classifier or add a checked English translation.')
    else:
        primary = keyword
    # Agreement only between methods that really read the text.
    readers = {name: m['label'] for name, m in methods.items() if m.get('usable', True)}
    agreement = None
    if len(readers) > 1:
        agreement = {'labels': readers, 'agree': len(set(readers.values())) == 1,
                     'max_score_gap': round(max(methods[n]['score'] for n in readers) - min(methods[n]['score'] for n in readers), 3)}
    loaded = _load()
    available = [{'method': 'keyword', 'available': True, 'note': 'English word lists (encoding.py); reads English only.'},
                 {'method': 'classifier', 'available': bool(loaded),
                  'note': METHOD + (': installed.' if loaded else f': not installed (model folder {folder()}).')},
                 {'method': 'claude', 'available': 'claude' in methods,
                  'note': "Claude's judgement: included when the note was read by Claude (journey Claude encoder, or the "
                          "encoding skill with Claude allowed); never for notes with personal-data, sensitive or instruction-like flags."}]
    return {'label': primary['label'], 'score': primary['score'], 'method': primary['method'],
            'confidence': primary.get('confidence'), 'evidence': keyword['evidence'], 'language': language,
            'methods': methods, 'agreement': agreement, 'available_methods': available, 'note': note,
            'neutral_band': NEUTRAL_BAND}
