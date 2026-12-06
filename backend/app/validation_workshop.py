"""Validation workshop: guests code the same notes by hand, then the room compares human agreement with NDIM's readers.

A facilitator makes a coding session from a journey's accepted notes or from a synthetic sample dataset. Coders join by
name (no accounts) and code every note blind with the codebook below; they see the machine's scores for a note only
after they submit. The facilitator then reveals the results:

- Krippendorff's alpha among the human coders for every item (interval for scores, nominal for categories), with a
  bootstrap 95% interval over notes; pairwise Cohen's kappa for the categorical items.
- Machine against humans for the keyword reader and, when the journey's stage 4 has a Claude block, for Claude: mean
  absolute error against the human mean, Spearman correlation, bias, and machine-human alpha as a share of the
  human-human alpha (both are mean pairwise alphas, so they are on the same footing). A constant predictor that always
  gives the humans' average is shown beside them so the room can see what "no skill" looks like.
- The notes the humans disagreed on most, largest first, for discussion.

Everything is local: sessions are JSON files in the app data folder. A pilot with a handful of notes and coders gives
wide intervals; the page says so.
"""
from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import secrets
import threading
from itertools import combinations
from pathlib import Path
from typing import Literal, Optional
from uuid import UUID, uuid4

import numpy as np
from fastapi import APIRouter, Header, HTTPException, Query
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, ConfigDict, Field
from typing import get_args

from . import engine_store as store
from .claude_encoder import Theme
from .storage import app_paths

router = APIRouter(prefix='/validate', tags=['validation workshop'])
PAGE = Path(__file__).with_name('engine_assets') / 'validate.html'
_lock = threading.Lock()

# ---------------------------------------------------------------------------------------------------------------------
# Codebook
# ---------------------------------------------------------------------------------------------------------------------

THEMES = list(get_args(Theme))
SCALE_SCORES = {1: 0.0, 2: 0.25, 3: 0.5, 4: 0.75, 5: 1.0}
SENTIMENT_SCORES = {-2: -1.0, -1: -0.5, 0: 0.0, 1: 0.5, 2: 1.0}
NOT_STATED = {'value': None, 'label': 'Not mentioned', 'example': 'The note says nothing about this.'}


def _scale(*anchors, scores=SCALE_SCORES, not_stated=False):
    options = [{'value': value, 'score': scores[value], 'label': label, 'example': example}
               for value, (label, example) in zip(scores, anchors)]
    return options + ([dict(NOT_STATED)] if not_stated else [])


def _trust_item(item_id, label, target, definition, include, exclude, examples):
    return {'id': item_id, 'group': 'trust', 'kind': 'scale', 'level': 'interval', 'label': label,
            'question': f'How much does the speaker (or the people described) trust {target}?',
            'definition': definition, 'include': include, 'exclude': exclude, 'required': False,
            'options': _scale(('Strong distrust', examples[0]), ('Some distrust', examples[1]),
                              ('Mixed or unclear', examples[2]), ('Some trust', examples[3]),
                              ('Strong trust', examples[4]), not_stated=True)}


CODEBOOK = {
    'version': '2026-12-06.1',
    'title': 'NDIM validation codebook',
    'how_to_use': [
        'Read the note (and the checked English translation, if there is one) once all the way through.',
        'Code only what the note says. Do not guess what the speaker might feel.',
        'Code each note on its own: do not compare it with the other notes.',
        'If you hesitate between two anchors, pick the one closer to the middle.',
        'Work alone. You will see NDIM\'s scores only after you submit.',
    ],
    'scale_mapping': 'Scales 1-5 become 0, 0.25, 0.5, 0.75 and 1. Sentiment -2..+2 becomes -1, -0.5, 0, 0.5 and 1, '
                     'the same range as NDIM\'s sentiment.',
    'items': [
        _trust_item('trust_innovation', 'Trust in the innovation', 'the innovation or technology itself (for example the stove, the fuel, the vaccine)',
                    'Belief that the thing being introduced works, is safe and is worth it.',
                    'Statements about whether the technology works, is safe, saves money or time.',
                    'Trust in the person who talks about it (that is the messenger item) or in the government (institutions).',
                    ['"Those stoves explode, I would never use one."', '"I am not sure the stove lasts."',
                     '"It saves charcoal, but it breaks in the rain."', '"It seems to work for my neighbour."',
                     '"It is safe and it really saves money."']),
        _trust_item('trust_messenger', 'Trust in the messenger', 'the person who brings the message (health worker, leader, neighbour, seller)',
                    'Belief that the person passing on information is honest and knows what they are talking about.',
                    'Named or described people who spread information or advice, including people who spread rumours.',
                    'Trust in the technology itself, or in an organisation as a whole.',
                    ['"The seller lies to us."', '"We do not really listen to him."', '"Some believe her, some do not."',
                     '"People listen to the cooperative leader."', '"Everyone here trusts our health worker."']),
        _trust_item('trust_institutions', 'Trust in institutions', 'institutions (government, programmes, subsidies, companies, cooperatives as organisations)',
                    'Belief that organisations and programmes will keep their promises and act fairly.',
                    'Subsidies, programmes, officials, companies, cooperatives, schools as organisations.',
                    'A single person (messenger item), even if they work for the institution.',
                    ['"It was a trick to sell us something."', '"I do not trust the subsidy to last."',
                     '"The programme helped some, not others."', '"The district kept its promise last time."',
                     '"The government programme has always been fair to us."']),
        {'id': 'trust_overall', 'group': 'trust', 'kind': 'scale', 'level': 'interval', 'label': 'Overall trust',
         'question': 'Taking the whole note together, how much trust does it show in the change being studied?',
         'definition': 'Your overall judgement across the innovation, the messengers and the institutions.',
         'include': 'Everything in the note that shows trust or distrust about the change.',
         'exclude': 'General mood that is not about trust (that is sentiment).', 'required': True,
         'options': _scale(('Strong distrust', '"Nobody here believes anything they say about the stoves."'),
                           ('Some distrust', '"People doubt every promise about the transition."'),
                           ('Mixed, neutral or nothing said about trust', '"Some trust it, others do not."'),
                           ('Some trust', '"Several would adopt if a neighbour they trust used one first."'),
                           ('Strong trust', '"We trust the health worker and the stove has proved itself."'))},
        {'id': 'barrier', 'group': 'barrier', 'kind': 'scale', 'level': 'interval', 'label': 'Adoption barrier',
         'question': 'How large is the obstacle to adopting the change in this note?',
         'definition': 'Practical or social obstacles: price, repairs, access, supply, habit, family or community pressure, fear.',
         'include': 'Obstacles the speaker or the people described face, even if they still want to adopt.',
         'exclude': 'Negative mood with no obstacle named (that is sentiment). Do not count obstacles already solved.',
         'required': True,
         'options': _scale(('No obstacle', '"We bought one and it works well."'),
                           ('Small obstacle', '"It took a week to find a seller."'),
                           ('Moderate obstacle', '"We want one but must save for months."'),
                           ('Large obstacle', '"Spare parts doubled in price; we cannot repair it."'),
                           ('Blocking obstacle', '"Nobody in our village wants to try one."'))},
        {'id': 'sentiment', 'group': 'sentiment', 'kind': 'scale', 'level': 'interval', 'label': 'Sentiment',
         'question': 'How does the note feel about the change being studied?',
         'definition': 'The feeling towards the change (not towards life in general), from very negative to very positive.',
         'include': 'Feelings, hopes and fears about the change.',
         'exclude': 'Feelings about unrelated matters.', 'required': True,
         'options': _scale(('Very negative (-2)', '"It is a trick and it will ruin us."'),
                           ('Negative (-1)', '"I worry it will break."'),
                           ('Neutral or mixed (0)', '"It saves money, but my husband says no."'),
                           ('Positive (+1)', '"It seems to save time."'),
                           ('Very positive (+2)', '"Since we changed, my children cough less. It is wonderful."'),
                           scores=SENTIMENT_SCORES)},
        {'id': 'rumour_present', 'group': 'rumour', 'kind': 'choice', 'level': 'nominal', 'label': 'Rumour present',
         'question': 'Does the note report a rumour or an unverified claim about the change?',
         'definition': 'A claim passed from person to person that the note does not show to be checked ("people say", "I heard").',
         'include': 'Claims about danger, cost, taste, plots or motives that are passed on, true or not.',
         'exclude': 'The speaker\'s own first-hand experience ("my stove broke").', 'required': True,
         'options': [{'value': 'yes', 'label': 'Yes', 'example': '"She had heard that gas cylinders can explode."'},
                     {'value': 'no', 'label': 'No', 'example': '"My neighbour has used it for a year without problems."'}]},
        {'id': 'stance', 'group': 'rumour', 'kind': 'choice', 'level': 'nominal', 'label': 'Stance toward the rumour',
         'question': 'What is the speaker\'s stance toward the rumour?',
         'definition': 'Whether the speaker (or the community described) accepts, questions or rejects the rumour.',
         'include': 'Clear signs of belief or disbelief, including acting on it.',
         'exclude': 'Choose "No rumour" when you answered No above.', 'required': True,
         'options': [{'value': 'endorses', 'label': 'Endorses', 'example': '"Since then nobody wants to try one."'},
                     {'value': 'neutral', 'label': 'Neutral or unclear', 'example': '"People say it, I do not know."'},
                     {'value': 'rejects', 'label': 'Rejects', 'example': '"They say it explodes, but I have seen it is safe."'},
                     {'value': 'none', 'label': 'No rumour', 'example': 'The note reports no rumour.'}]},
        {'id': 'themes', 'group': 'themes', 'kind': 'multi', 'level': 'nominal', 'label': 'Themes',
         'question': 'Which themes does the note itself support? Tick all that apply.',
         'definition': 'Topics the note talks about. The list is the one NDIM\'s Claude reader uses.',
         'include': 'A theme the note states or clearly describes.',
         'exclude': 'Themes you would only infer. Tick "general" only when nothing else fits.', 'required': False,
         'options': [{'value': theme, 'label': theme.replace('_', ' ')} for theme in THEMES]},
    ],
}
ITEMS = {item['id']: item for item in CODEBOOK['items']}
SCALE_ITEMS = [item['id'] for item in CODEBOOK['items'] if item['kind'] == 'scale']
CHOICE_ITEMS = [item['id'] for item in CODEBOOK['items'] if item['kind'] == 'choice']
# Machine readers give one trust score, one barrier score, sentiment, themes and (keyword only) a rumour flag.
MACHINE_ITEMS = {'trust_overall': 'trust', 'barrier': 'barrier', 'sentiment': 'sentiment'}
KEYWORD_THEME_MAP = {'inoculation': 'misinformation'}  # keyword-only themes: 'inoculation' counts misinformation and safety words
MIN_HUMAN_ALPHA_FOR_SHARE = 0.2  # below this the ratio swings wildly (a share of almost nothing), so it is not shown
CAVEATS = [
    'This is a pilot. With a few notes and a few coders, the 95% intervals are wide: read them before the point estimates.',
    'Krippendorff\'s alpha: 1 means perfect agreement, 0 means no better than chance, below 0 means systematic disagreement. '
    'A common rule of thumb asks for 0.8 (0.667 for tentative conclusions); a pilot will rarely reach it.',
    'The intervals come from resampling notes (bootstrap), so they ignore which coders happened to be in the room.',
    'With very few notes the bootstrap interval can also look falsely certain (for example 1.0 to 1.0 when every note '
    'was coded the same way): treat any interval from fewer than about 20 notes as a rough guide only.',
    'The machine is compared with the average of the people in this room, who are not a gold standard either.',
    'The constant predictor always answers the humans\' average. A reader that does not beat it has no demonstrated skill here.',
    'Machine-human agreement as a % of human-human agreement: around 100% means the machine agrees with people about as '
    'well as people agree with each other. It is not shown when the human-human alpha is below 0.2, where the ratio is meaningless.',
]


# ---------------------------------------------------------------------------------------------------------------------
# Statistics (numpy only)
# ---------------------------------------------------------------------------------------------------------------------

def krippendorff_alpha(data, level='interval'):
    """Krippendorff's alpha for a coders x units matrix (np.nan = missing). level: 'interval' or 'nominal'.

    Units with fewer than two values are not pairable and are dropped. Returns None when the pairable values show no
    variation at all (expected disagreement 0), where alpha is undefined."""
    data = np.asarray(data, dtype=float)
    if data.ndim != 2:
        raise ValueError('data must be coders x units')
    units = [column[~np.isnan(column)] for column in data.T]
    units = [values for values in units if len(values) >= 2]
    if not units:
        return None
    values = np.concatenate(units)
    n = len(values)

    def pair_sum(v):  # sum over ordered pairs i != j of the distance
        if level == 'interval':
            return 2 * len(v) * float(np.sum((v - v.mean()) ** 2))
        if level == 'nominal':
            _, counts = np.unique(v, return_counts=True)
            return float(len(v) ** 2 - np.sum(counts ** 2))
        raise ValueError(f'unknown level {level!r}')

    observed = sum(pair_sum(v) / (len(v) - 1) for v in units) / n
    expected = pair_sum(values) / (n * (n - 1))
    if expected <= 1e-12:
        return None
    return 1.0 - observed / expected


def bootstrap_alpha(data, level, draws=1000, seed=20261206):
    """Percentile 95% interval for alpha from resampling units (notes) with replacement."""
    data = np.asarray(data, dtype=float)
    if data.shape[1] < 2:
        return None
    rng = np.random.default_rng(seed)
    values = []
    for _ in range(draws):
        sample = data[:, rng.integers(0, data.shape[1], data.shape[1])]
        value = krippendorff_alpha(sample, level)
        if value is not None:
            values.append(value)
    if len(values) < draws * 0.5:
        return None
    low, high = np.percentile(values, [2.5, 97.5])
    return [round(float(low), 3), round(float(high), 3)]


def cohen_kappa(a, b):
    """Cohen's kappa for two raters over the units both coded (None entries skipped). None when undefined."""
    pairs = [(x, y) for x, y in zip(a, b) if x is not None and y is not None]
    if len(pairs) < 2:
        return None
    categories = sorted({x for pair in pairs for x in pair}, key=str)
    n = len(pairs)
    observed = sum(x == y for x, y in pairs) / n
    expected = sum((sum(x == c for x, _ in pairs) / n) * (sum(y == c for _, y in pairs) / n) for c in categories)
    if expected >= 1 - 1e-12:
        return None
    return (observed - expected) / (1 - expected)


def _ranks(values):
    values = np.asarray(values, dtype=float)
    order = values.argsort(kind='mergesort')
    ranks = np.empty(len(values))
    ranks[order] = np.arange(1, len(values) + 1)
    for value in np.unique(values):  # average ranks for ties
        tied = values == value
        ranks[tied] = ranks[tied].mean()
    return ranks


def spearman(x, y):
    x, y = np.asarray(x, dtype=float), np.asarray(y, dtype=float)
    if len(x) < 3 or np.ptp(x) == 0 or np.ptp(y) == 0:
        return None
    return float(np.corrcoef(_ranks(x), _ranks(y))[0, 1])


def _r(value, digits=3):
    return None if value is None or (isinstance(value, float) and np.isnan(value)) else round(float(value), digits)


def _mean_pairwise_alpha(rows, level):
    values = [krippendorff_alpha(np.array([a, b]), level) for a, b in combinations(rows, 2)]
    values = [value for value in values if value is not None]
    return float(np.mean(values)) if values else None


# ---------------------------------------------------------------------------------------------------------------------
# Sessions on disk
# ---------------------------------------------------------------------------------------------------------------------

def folder() -> Path:
    return app_paths()['data'] / 'validation-workshop'


def _check_uuid(value, what):
    try:
        if str(UUID(value)) != value:
            raise ValueError()
    except (ValueError, TypeError):
        raise HTTPException(404, f'{what} not found')
    return value


def session_path(session_id):
    return folder() / (_check_uuid(session_id, 'Session') + '.json')


def load(session_id):
    try:
        return json.loads(session_path(session_id).read_text(encoding='utf-8'))
    except FileNotFoundError:
        raise HTTPException(404, 'Session not found')
    except (ValueError, OSError):
        raise HTTPException(500, 'Session file could not be read')


def save(session):
    session['updated_at'] = store.now()
    store.atomic_write(session_path(session['session_id']), session)


def _hash(key):
    return hashlib.sha256(key.encode('utf-8')).hexdigest()


def _is_facilitator(session, key):
    return bool(key) and hmac.compare_digest(_hash(key), session['facilitator_key_sha256'])


def _require_facilitator(session, key):
    if not _is_facilitator(session, key):
        raise HTTPException(403, 'Only the facilitator (with the session key) can do this.')


# ---------------------------------------------------------------------------------------------------------------------
# Machine readings
# ---------------------------------------------------------------------------------------------------------------------

def _machine_themes(themes, keyword=False):
    out = set()
    for theme in themes or []:
        theme = KEYWORD_THEME_MAP.get(theme, theme) if keyword else theme
        if theme in THEMES and theme != 'general':
            out.add(theme)
    return sorted(out)


def _keyword_rumour(note, topic):
    """The keyword reader's rumour flag: 'yes' when it finds a rumour sentence in the English text it reads, whatever
    the stance (reported, spreading, contested, endorsed or rejected) — the same thing a human coder marks as present."""
    from .encoding import analyse_text
    return 'no' if analyse_text(note.get('translation_en') or note['text'], topic).get('rumour_stance', 'none') == 'none' else 'yes'


def _keyword_reading(encoded, note, topic):
    return {'trust': encoded.get('trust_score'), 'barrier': encoded.get('adoption_barrier_score'),
            'sentiment': encoded.get('sentiment'), 'themes': _machine_themes(encoded.get('themes'), keyword=True),
            'rumour_present': _keyword_rumour(note, topic)}


def _keyword_readings_live(notes, topic):
    """Run the offline keyword reader now (for samples, or a journey whose stage 4 has not run)."""
    from .encoding import encode_rule_based
    from .schemas import EncodingMode, NarrativeMetadata, NarrativeRecord
    out = {}
    for note in notes:
        record = NarrativeRecord(narrative_id=note['note_id'], text=note.get('translation_en') or note['text'],
                                 metadata=NarrativeMetadata(source_type=note.get('source_type') or 'interview',
                                                            source_name=note.get('source_name') or 'workshop',
                                                            country='Rwanda', admin_unit=note.get('admin_unit'),
                                                            language=note.get('language') or 'en'))
        encoded = encode_rule_based(record, EncodingMode.manual, 'validation workshop: keyword encoder',
                                    sentiment_text=note['text'], topic=topic)
        out[note['note_id']] = _keyword_reading(encoded.model_dump(mode='json'), note, topic)
    return out


def _notes_from_sample(dataset_id):
    from .sample_datasets import DATASETS
    dataset = next((d for d in DATASETS if d['id'] == dataset_id), None)
    if dataset is None:
        raise HTTPException(404, f'Sample dataset {dataset_id!r} not found')
    notes = []
    for index, record in enumerate(dataset['records'], 1):
        notes.append({'note_id': f'n{index}', 'record_id': None, 'text': record['text'],
                      'translation_en': record.get('translation_en'), 'translation_checked_by': record.get('translation_checked_by'),
                      'admin_unit': record.get('admin_unit'), 'source_name': record.get('source_name'),
                      'language': record.get('language', 'en')})
    machine = _keyword_readings_live(notes, dataset.get('topic_id'))
    source = {'kind': 'sample', 'dataset_id': dataset_id, 'title': dataset['title'], 'topic': dataset.get('topic_id'),
              'question': dataset.get('question'), 'keyword_method': 'keyword encoder run when the session was made'}
    return notes, {nid: {'keyword': reading, 'claude': None} for nid, reading in machine.items()}, source


def _notes_from_journey(workspace, journey_id):
    from . import journey as journeys
    full = journeys.get(workspace, journey_id, full=True)  # 404s for unknown workspace or journey
    raw = journeys.load(workspace, journey_id)  # public() shows 160-character excerpts; coders need the whole note
    kept = journeys.accepted(raw)
    if not kept:
        raise HTTPException(409, 'This journey has no accepted records yet. Accept records at stage 3 first.')
    notes = []
    for index, record in enumerate(kept, 1):
        notes.append({'note_id': f'n{index}', 'record_id': record['record_id'], 'text': record['text'],
                      'translation_en': record.get('translation_en'), 'translation_checked_by': record.get('translation_checked_by'),
                      'admin_unit': record.get('admin_unit'), 'source_name': record.get('source_name'),
                      'source_type': record.get('source_type'), 'language': record.get('language', 'en')})
    topic = full.get('topic', 'clean_cooking')
    encoding = (full.get('outputs') or {}).get('encoding')
    machine = {note['note_id']: {'keyword': None, 'claude': None} for note in notes}
    by_record = {note['record_id']: note['note_id'] for note in notes}
    claude = (encoding or {}).get('claude')
    if encoding and not claude and len(encoding.get('encoded', [])) == len(notes):
        # Stage 4 read with keywords only: its encoded list follows the accepted records in order.
        method = 'keyword scores saved at the journey\'s stage 4'
        for note, encoded in zip(notes, encoding['encoded']):
            machine[note['note_id']]['keyword'] = _keyword_reading(encoded, note, topic)
    else:
        method = 'keyword encoder run when the session was made'
        for nid, reading in _keyword_readings_live(notes, topic).items():
            machine[nid]['keyword'] = reading
    if claude:
        for row in claude.get('comparison', []):
            nid = by_record.get(row['record_id'])
            if nid:
                scores = row['claude']
                machine[nid]['claude'] = {'trust': scores.get('trust'), 'barrier': scores.get('barrier'),
                                          'sentiment': scores.get('sentiment'), 'themes': _machine_themes(scores.get('themes')),
                                          'rumour_present': None}
    source = {'kind': 'journey', 'workspace': workspace, 'journey_id': journey_id, 'title': full.get('question'),
              'topic': topic, 'question': full.get('question'), 'keyword_method': method,
              'claude_model': claude.get('model') if claude else None, 'claude_read': claude.get('read') if claude else 0}
    return notes, machine, source


# ---------------------------------------------------------------------------------------------------------------------
# Codes
# ---------------------------------------------------------------------------------------------------------------------

def validate_codes(raw):
    """Check one note's codes against the codebook; returns the cleaned dict (stance forced to 'none' without a rumour)."""
    if not isinstance(raw, dict):
        raise HTTPException(422, 'codes must be an object')
    unknown = set(raw) - set(ITEMS)
    if unknown:
        raise HTTPException(422, f'Unknown items: {", ".join(sorted(unknown))}')
    clean = {}
    for item in CODEBOOK['items']:
        value = raw.get(item['id'])
        if item['kind'] == 'multi':
            value = value or []
            if not isinstance(value, list) or any(v not in THEMES for v in value):
                raise HTTPException(422, f'{item["label"]}: pick from the theme list')
            clean[item['id']] = sorted(set(value))
            continue
        allowed = [option['value'] for option in item['options']]
        if value not in allowed or isinstance(value, bool):
            if value is None and item['required']:
                raise HTTPException(422, f'{item["label"]}: please choose an answer')
            raise HTTPException(422, f'{item["label"]}: {value!r} is not one of the anchors')
        clean[item['id']] = value
    if clean['rumour_present'] == 'no':
        clean['stance'] = 'none'
    elif clean['stance'] == 'none':
        raise HTTPException(422, 'Stance toward the rumour: you said a rumour is present, so choose endorses, neutral or rejects.')
    return clean


def score_of(item_id, value):
    """The numeric score (0-1, or -1..1 for sentiment) a scale anchor stands for; None for 'not mentioned'."""
    if value is None:
        return None
    return (SENTIMENT_SCORES if item_id == 'sentiment' else SCALE_SCORES)[value]


def _submitted(session):
    return [coder for coder in session['coders'].values() if coder.get('submitted_at')]


def _progress(session):
    return [{'name': coder['name'], 'coded': len(coder['codes']), 'of': len(session['notes']),
             'submitted': bool(coder.get('submitted_at'))} for coder in session['coders'].values()]


def public(session, facilitator=False):
    body = {key: session[key] for key in ('session_id', 'title', 'created_at', 'updated_at', 'codebook_version', 'revealed')}
    body['source'] = {key: value for key, value in session['source'].items() if key != 'workspace'} | (
        {'workspace': session['source'].get('workspace')} if facilitator else {})
    body['notes'] = [{key: note.get(key) for key in ('note_id', 'text', 'translation_en', 'translation_checked_by', 'admin_unit', 'language')}
                     for note in session['notes']]
    body['progress'] = _progress(session)
    body['facilitator'] = facilitator
    return body


# ---------------------------------------------------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------------------------------------------------

def _matrix(coders, notes, item_id, numeric=True):
    rows = []
    for coder in coders:
        row = []
        for note in notes:
            code = coder['codes'].get(note['note_id'], {})
            value = code.get(item_id)
            if numeric:
                row.append(np.nan if value is None else score_of(item_id, value))
            else:
                row.append(value)
        rows.append(row)
    return rows


def _nominal_numeric(rows, categories):
    index = {category: i for i, category in enumerate(categories)}
    return np.array([[np.nan if v is None else index[v] for v in row] for row in rows], dtype=float)


def _human_agreement(rows, level, categories=None):
    data = np.array(rows, dtype=float) if level == 'interval' else _nominal_numeric(rows, categories)
    alpha = krippendorff_alpha(data, level) if len(rows) >= 2 else None
    pairable = int(sum(np.sum(~np.isnan(column)) >= 2 for column in data.T)) if len(rows) else 0
    return {'alpha': _r(alpha), 'ci95': bootstrap_alpha(data, level) if alpha is not None else None,
            'mean_pairwise_alpha': _r(_mean_pairwise_alpha(list(data), level)) if len(rows) >= 2 else None,
            'pairable_notes': pairable, 'level': level}


def _interval_vs_humans(predictions, rows, human_pairwise):
    """predictions: one value per note (None = missing). rows: human score rows (np.nan = missing)."""
    data = np.array(rows, dtype=float)
    with np.errstate(all='ignore'):
        human_mean = np.nanmean(data, axis=0) if len(rows) else np.array([])
    pairs = [(p, h) for p, h in zip(predictions, human_mean) if p is not None and not np.isnan(h)]
    if not pairs:
        return None
    p, h = np.array([x for x, _ in pairs]), np.array([y for _, y in pairs])
    machine_row = np.array([np.nan if v is None else v for v in predictions], dtype=float)
    pairwise = [krippendorff_alpha(np.array([machine_row, human]), 'interval') for human in data]
    pairwise = [value for value in pairwise if value is not None]
    machine_alpha = float(np.mean(pairwise)) if pairwise else None
    share = (machine_alpha / human_pairwise * 100) if machine_alpha is not None and human_pairwise and human_pairwise >= MIN_HUMAN_ALPHA_FOR_SHARE else None
    return {'n': len(pairs), 'mae': _r(np.mean(np.abs(p - h))), 'bias': _r(np.mean(p - h)), 'spearman': _r(spearman(p, h)),
            'machine_human_alpha': _r(machine_alpha), 'pct_of_human_alpha': _r(share, 0)}


def _nominal_vs_humans(predictions, rows, categories, human_pairwise):
    majority = []
    for column in zip(*rows):
        values = [v for v in column if v is not None]
        if not values:
            majority.append(None)
            continue
        counts = {v: values.count(v) for v in set(values)}
        top = max(counts.values())
        winners = sorted(v for v, c in counts.items() if c == top)
        majority.append(winners[0] if len(winners) == 1 else None)  # ties have no majority
    pairs = [(p, m) for p, m in zip(predictions, majority) if p is not None and m is not None]
    if not pairs:
        return None
    pairwise = [krippendorff_alpha(_nominal_numeric([predictions, row], categories), 'nominal') for row in rows]
    pairwise = [value for value in pairwise if value is not None]
    machine_alpha = float(np.mean(pairwise)) if pairwise else None
    kappas = [cohen_kappa(predictions, row) for row in rows]
    kappas = [k for k in kappas if k is not None]
    share = (machine_alpha / human_pairwise * 100) if machine_alpha is not None and human_pairwise and human_pairwise >= MIN_HUMAN_ALPHA_FOR_SHARE else None
    return {'n': len(pairs), 'agreement_with_majority': _r(sum(p == m for p, m in pairs) / len(pairs)),
            'mean_kappa_vs_each_human': _r(np.mean(kappas)) if kappas else None,
            'machine_human_alpha': _r(machine_alpha), 'pct_of_human_alpha': _r(share, 0)}


def _jaccard(a, b):
    a, b = set(a), set(b)
    return 1.0 if not a and not b else len(a & b) / len(a | b)


def compute_results(session):
    coders = _submitted(session)
    notes = session['notes']
    machine = session['machine']
    readers = ['keyword'] + (['claude'] if any((machine[n['note_id']] or {}).get('claude') for n in notes) else [])
    names = [coder['name'] for coder in coders]
    constructs = []
    for item_id in SCALE_ITEMS:
        rows = _matrix(coders, notes, item_id)
        agreement = _human_agreement(rows, 'interval')
        entry = {'item': item_id, 'label': ITEMS[item_id]['label'], 'level': 'interval', 'humans': agreement, 'machine': {}}
        if item_id in MACHINE_ITEMS and coders:
            key = MACHINE_ITEMS[item_id]
            for reader in readers:
                predictions = [((machine[n['note_id']] or {}).get(reader) or {}).get(key) for n in notes]
                entry['machine'][reader] = _interval_vs_humans(predictions, rows, agreement['mean_pairwise_alpha'])
            all_scores = [v for row in rows for v in row if not np.isnan(v)]
            constant = float(np.mean(all_scores)) if all_scores else None
            if constant is not None:
                entry['machine']['constant_baseline'] = _interval_vs_humans([constant] * len(notes), rows, agreement['mean_pairwise_alpha'])
                entry['machine']['constant_baseline']['constant'] = _r(constant)
        constructs.append(entry)
    for item_id in CHOICE_ITEMS:
        categories = [option['value'] for option in ITEMS[item_id]['options']]
        rows = _matrix(coders, notes, item_id, numeric=False)
        agreement = _human_agreement(rows, 'nominal', categories)
        agreement['pairwise_kappa'] = [{'coders': [names[i], names[j]], 'kappa': _r(cohen_kappa(rows[i], rows[j]))}
                                       for i, j in combinations(range(len(rows)), 2)]
        entry = {'item': item_id, 'label': ITEMS[item_id]['label'], 'level': 'nominal', 'humans': agreement, 'machine': {}}
        if item_id == 'rumour_present' and coders:
            predictions = [((machine[n['note_id']] or {}).get('keyword') or {}).get('rumour_present') for n in notes]
            entry['machine']['keyword'] = _nominal_vs_humans(predictions, rows, categories, agreement['mean_pairwise_alpha'])
            flat = [v for row in rows for v in row if v is not None]
            if flat:
                mode = max(sorted(set(flat)), key=flat.count)
                entry['machine']['constant_baseline'] = _nominal_vs_humans([mode] * len(notes), rows, categories,
                                                                           agreement['mean_pairwise_alpha'])
                entry['machine']['constant_baseline']['constant'] = mode
        constructs.append(entry)
    # Themes: one yes/no nominal alpha per theme anyone ticked; set overlap (Jaccard) for humans and machines.
    theme_rows = {coder['name']: [coder['codes'].get(n['note_id'], {}).get('themes', []) for n in notes] for coder in coders}
    per_theme = []
    for theme in THEMES:
        rows = [[None if n['note_id'] not in coder['codes'] else ('yes' if theme in coder['codes'][n['note_id']].get('themes', []) else 'no')
                 for n in notes] for coder in coders]
        if any(v == 'yes' for row in rows for v in row):
            agreement = _human_agreement(rows, 'nominal', ['yes', 'no'])
            per_theme.append({'theme': theme, 'alpha': agreement['alpha'], 'ci95': agreement['ci95'],
                              'ticked': sum(v == 'yes' for row in rows for v in row)})
    human_jaccard = [_jaccard(a[k], b[k]) for a, b in combinations(theme_rows.values(), 2) for k in range(len(notes))]
    theme_entry = {'item': 'themes', 'label': 'Themes', 'level': 'nominal (one yes/no per theme)', 'per_theme': per_theme,
                   'human_mean_jaccard': _r(np.mean(human_jaccard)) if human_jaccard else None, 'machine': {}}
    if coders:
        for reader in readers:
            scores = []
            for k, note in enumerate(notes):
                reading = (machine[note['note_id']] or {}).get(reader)
                if reading is None:
                    continue
                scores += [_jaccard(reading.get('themes', []), row[k]) for row in theme_rows.values()]
            theme_entry['machine'][reader] = {'mean_jaccard_vs_humans': _r(np.mean(scores)) if scores else None}
    constructs.append(theme_entry)
    return {'session_id': session['session_id'], 'title': session['title'], 'codebook_version': session['codebook_version'],
            'source': {key: value for key, value in session['source'].items() if key != 'workspace'},
            'coders': names, 'notes': len(notes), 'readers': readers, 'constructs': constructs,
            'disagreements': _disagreements(session, coders), 'caveats': CAVEATS,
            'enough_coders': len(coders) >= 2,
            'note': None if len(coders) >= 2 else 'Human agreement needs at least two coders who submitted.'}


def _disagreements(session, coders):
    out = []
    for note in session['notes']:
        nid, parts, detail = note['note_id'], [], {}
        for item_id in SCALE_ITEMS:
            scores = [score_of(item_id, c['codes'].get(nid, {}).get(item_id)) for c in coders]
            scores = [s for s in scores if s is not None]
            spread = (max(scores) - min(scores)) / (2 if item_id == 'sentiment' else 1) if len(scores) >= 2 else None
            if spread is not None:
                parts.append(spread)
            detail[item_id] = {'codes': {c['name']: c['codes'].get(nid, {}).get(item_id) for c in coders}, 'spread': _r(spread)}
        for item_id in CHOICE_ITEMS:
            values = [c['codes'].get(nid, {}).get(item_id) for c in coders]
            values = [v for v in values if v is not None]
            spread = 1 - max(values.count(v) for v in set(values)) / len(values) if len(values) >= 2 else None
            if spread is not None:
                parts.append(spread)
            detail[item_id] = {'codes': {c['name']: c['codes'].get(nid, {}).get(item_id) for c in coders}, 'spread': _r(spread)}
        readings = session['machine'].get(nid) or {}
        out.append({'note_id': nid, 'excerpt': note['text'][:200], 'admin_unit': note.get('admin_unit'),
                    'disagreement': _r(float(np.mean(parts)) if parts else 0.0), 'items': detail,
                    'machine': {reader: reading for reader, reading in readings.items() if reading}})
    return sorted(out, key=lambda row: -(row['disagreement'] or 0))


def codes_csv(session):
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(['session_id', 'codebook_version', 'coder', 'submitted', 'note_id', 'record_id', 'item', 'value', 'score'])
    for coder in session['coders'].values():
        for note in session['notes']:
            code = coder['codes'].get(note['note_id'])
            if code is None:
                continue
            for item in CODEBOOK['items']:
                value = code.get(item['id'])
                if item['kind'] == 'multi':
                    value, score = ';'.join(value or []), ''
                elif item['kind'] == 'scale':
                    score = score_of(item['id'], value)
                    value, score = ('' if value is None else value), ('' if score is None else score)
                else:
                    score = ''
                writer.writerow([session['session_id'], session['codebook_version'], coder['name'],
                                 'yes' if coder.get('submitted_at') else 'no', note['note_id'], note.get('record_id') or '',
                                 item['id'], value, score])
    return buffer.getvalue()


# ---------------------------------------------------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------------------------------------------------

class SessionCreate(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    title: str = Field(default='', max_length=200)
    source: Literal['sample', 'journey']
    dataset_id: Optional[str] = Field(default=None, max_length=80)
    workspace: Optional[str] = Field(default=None, max_length=120)
    journey_id: Optional[str] = Field(default=None, max_length=80)


class CoderJoin(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=60)


class CodesBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    codes: dict


@router.get('', response_class=HTMLResponse, include_in_schema=False)
def page():
    return HTMLResponse(PAGE.read_text(encoding='utf-8'), headers={'Cache-Control': 'no-store'})


@router.get('/codebook')
def codebook():
    return CODEBOOK


@router.get('/samples')
def samples():
    from .sample_datasets import DATASETS
    return {'datasets': [{key: d[key] for key in ('id', 'title', 'topic', 'level', 'summary')} | {'notes': len(d['records'])}
                         for d in DATASETS]}


@router.post('/sessions', status_code=201)
def create_session(req: SessionCreate):
    if req.source == 'sample':
        if not req.dataset_id:
            raise HTTPException(422, 'Choose a sample dataset.')
        notes, machine, source = _notes_from_sample(req.dataset_id)
    else:
        if not req.workspace or not req.journey_id:
            raise HTTPException(422, 'Choose a project and a journey.')
        notes, machine, source = _notes_from_journey(req.workspace, req.journey_id)
    key = secrets.token_urlsafe(18)
    session = {'session_id': str(uuid4()), 'title': req.title or source.get('title') or 'Validation session',
               'created_at': store.now(), 'codebook_version': CODEBOOK['version'], 'source': source, 'notes': notes,
               'machine': machine, 'coders': {}, 'revealed': False, 'facilitator_key_sha256': _hash(key)}
    with _lock:
        save(session)
    return public(session, facilitator=True) | {'facilitator_key': key}


@router.get('/sessions')
def list_sessions():
    rows = []
    for file in folder().glob('*.json') if folder().exists() else []:
        try:
            session = load(file.stem)
        except HTTPException:
            continue
        rows.append({'session_id': session['session_id'], 'title': session['title'], 'created_at': session['created_at'],
                     'notes': len(session['notes']), 'coders': len(session['coders']), 'submitted': len(_submitted(session))})
    return {'sessions': sorted(rows, key=lambda row: row['created_at'], reverse=True)}


@router.get('/sessions/{session_id}')
def get_session(session_id: str, x_facilitator_key: str | None = Header(default=None)):
    session = load(session_id)
    return public(session, facilitator=_is_facilitator(session, x_facilitator_key))


@router.post('/sessions/{session_id}/coders', status_code=201)
def join(session_id: str, req: CoderJoin):
    with _lock:
        session = load(session_id)
        for coder_id, coder in session['coders'].items():
            if coder['name'].casefold() == req.name.casefold():  # rejoin from another device under the same name
                return {'coder_id': coder_id, 'name': coder['name'], 'rejoined': True}
        if len(session['coders']) >= 60:
            raise HTTPException(409, 'This session is full.')
        coder_id = str(uuid4())
        session['coders'][coder_id] = {'name': req.name, 'joined_at': store.now(), 'codes': {}, 'submitted_at': None}
        save(session)
    return {'coder_id': coder_id, 'name': req.name, 'rejoined': False}


def _coder(session, coder_id):
    coder = session['coders'].get(_check_uuid(coder_id, 'Coder'))
    if coder is None:
        raise HTTPException(404, 'Coder not found')
    return coder


def _coder_view(session, coder_id):
    coder = _coder(session, coder_id)
    body = {'coder_id': coder_id, 'name': coder['name'], 'codes': coder['codes'], 'submitted': bool(coder.get('submitted_at')),
            'of': len(session['notes'])}
    if coder.get('submitted_at'):  # blind until submitted
        body['machine'] = session['machine']
    return body


@router.get('/sessions/{session_id}/coders/{coder_id}')
def coder_state(session_id: str, coder_id: str):
    return _coder_view(load(session_id), coder_id)


@router.put('/sessions/{session_id}/coders/{coder_id}/codes/{note_id}')
def put_codes(session_id: str, coder_id: str, note_id: str, body: CodesBody):
    clean = validate_codes(body.codes)
    with _lock:
        session = load(session_id)
        coder = _coder(session, coder_id)
        if coder.get('submitted_at'):
            raise HTTPException(409, 'You already submitted; your codes are locked.')
        if note_id not in {note['note_id'] for note in session['notes']}:
            raise HTTPException(404, 'Note not found')
        coder['codes'][note_id] = clean
        save(session)
    return {'saved': note_id, 'coded': len(coder['codes']), 'of': len(session['notes']), 'codes': clean}


@router.post('/sessions/{session_id}/coders/{coder_id}/submit')
def submit(session_id: str, coder_id: str):
    with _lock:
        session = load(session_id)
        coder = _coder(session, coder_id)
        missing = [note['note_id'] for note in session['notes'] if note['note_id'] not in coder['codes']]
        if missing:
            raise HTTPException(409, f'Code every note before submitting (missing: {", ".join(missing)}).')
        if not coder.get('submitted_at'):
            coder['submitted_at'] = store.now()
            save(session)
    return _coder_view(session, coder_id)


@router.post('/sessions/{session_id}/reveal')
def reveal(session_id: str, x_facilitator_key: str | None = Header(default=None)):
    with _lock:
        session = load(session_id)
        _require_facilitator(session, x_facilitator_key)
        session['revealed'] = True
        save(session)
    return public(session, facilitator=True)


def _results_access(session_id, header_key, query_key):
    session = load(session_id)
    if not session['revealed'] and not _is_facilitator(session, header_key or query_key):
        raise HTTPException(403, 'The facilitator has not revealed the results yet.')
    return session


@router.get('/sessions/{session_id}/results')
def results(session_id: str, download: bool = False, key: str | None = Query(default=None),
            x_facilitator_key: str | None = Header(default=None)):
    body = compute_results(_results_access(session_id, x_facilitator_key, key))
    if download:
        return Response(json.dumps(body, ensure_ascii=False, indent=2), media_type='application/json',
                        headers={'Content-Disposition': f'attachment; filename="validation-{session_id[:8]}-results.json"'})
    return body


@router.get('/sessions/{session_id}/export.csv')
def export_csv(session_id: str, key: str | None = Query(default=None), x_facilitator_key: str | None = Header(default=None)):
    session = _results_access(session_id, x_facilitator_key, key)
    return Response(codes_csv(session), media_type='text/csv; charset=utf-8',
                    headers={'Content-Disposition': f'attachment; filename="validation-{session_id[:8]}-codes.csv"'})
