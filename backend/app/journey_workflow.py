"""Workflow additions to the journey: human coding, Human + AI coding, and repeatable recipes.

Who reads the notes at stage 4 is chosen when a journey starts (journey.JourneyCreate.encoder):
  keyword   the offline English keyword reader (default)
  claude    Claude reads the notes; keyword scores are kept beside them
  human     the researcher scores each accepted note (trust, barrier, themes) before encoding runs; the models use
            those scores and the keyword scores are shown beside them for comparison
  human_ai  the researcher scores each note AND Claude reads it (keyword where Claude cannot); the models use the
            average of the two, and the agreement between them is reported

A recipe is everything needed to repeat a journey: its inputs, the researcher's decisions and human scores, and the
settings of every stage in the order they ran, with the main numbers it produced. Replaying a recipe builds a new
journey through the same routes and compares the numbers. The keyword reader and the models are deterministic (the
household network uses a fixed seed), so a keyword or human journey repeats exactly; Claude's scores repeat only
approximately (claude_encoder.REPEATABLE).
"""
from __future__ import annotations

import re
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from . import engine_store as store
from . import journey as J

router = APIRouter(prefix='/engine', tags=['scientific-engine'])

HUMAN_ENCODERS = ('human', 'human_ai')


# ---------------------------------------------------------------- human coding
class HumanCode(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True, allow_inf_nan=False)
    record_id: str
    trust: float = Field(ge=0, le=1, description='0 = no trust in the stove/programme/messenger, 1 = full trust.')
    barrier: float = Field(ge=0, le=1, description='0 = nothing stands in the way of adoption, 1 = adoption is blocked.')
    themes: list[str] = Field(default_factory=list, max_length=12)
    note: str | None = Field(default=None, max_length=600)


class HumanCodes(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    coder: str = Field(min_length=2, max_length=120, description='Who scored the notes (name or initials).')
    codes: list[HumanCode] = Field(min_length=1, max_length=50)


@router.post('/workspaces/{workspace}/journeys/{journey_id}/human-codes')
def save_human_codes(workspace: str, journey_id: str, req: HumanCodes):
    journey = J.load(workspace, journey_id)
    if journey.get('encoder') not in HUMAN_ENCODERS:
        raise HTTPException(409, 'This journey does not use human coding (chosen when it started).')
    if 'encoding' in journey['stages']:
        raise HTTPException(409, 'Scores are frozen once encoding has run; start a new journey to change them.')
    known = {record['record_id'] for record in J.accepted(journey)}
    unknown = [code.record_id for code in req.codes if code.record_id not in known]
    if unknown:
        raise HTTPException(422, f'{len(unknown)} score(s) are for notes that are not accepted in this journey.')
    saved = journey.setdefault('human_codes', {'coder': req.coder, 'codes': {}})
    saved['coder'] = req.coder
    for code in req.codes:
        saved['codes'][code.record_id] = {'trust': round(code.trust, 4), 'barrier': round(code.barrier, 4),
                                          'themes': [t.strip().lower().replace(' ', '_') for t in code.themes if t.strip()][:12],
                                          'note': code.note, 'at': store.now()}
    J.log(journey, 'human_codes', f'{len(req.codes)} note(s) scored by {req.coder}',
          record_ids=[code.record_id for code in req.codes])
    J.save(journey)
    return {'coder': saved['coder'], 'codes': saved['codes'], 'scored': len(saved['codes']), 'accepted': len(known)}


def apply_human(journey, kept, encoded, machine_label):
    """Stage 4 for human / human_ai journeys: the scores the models will use, and the comparison table."""
    saved = journey.get('human_codes') or {}
    codes = saved.get('codes') or {}
    missing = [source['record_id'] for source in kept if source['record_id'] not in codes]
    if missing:
        raise HTTPException(409, f'{len(missing)} accepted note(s) have no human scores yet. Score every accepted note, '
                                 'then run encoding.')
    mode = journey.get('encoder')
    used, rows = list(encoded), []
    for index, source in enumerate(kept):
        code, machine = codes[source['record_id']], encoded[index]
        m_trust, m_barrier = machine.trust_score, machine.adoption_barrier_score
        if mode == 'human' or m_trust is None or m_barrier is None:
            trust, barrier, themes = code['trust'], code['barrier'], code['themes'] or list(machine.themes)
        else:
            trust, barrier = round((code['trust'] + m_trust) / 2, 4), round((code['barrier'] + m_barrier) / 2, 4)
            themes = list(dict.fromkeys(code['themes'] + list(machine.themes)))
        used[index] = machine.model_copy(update={
            'trust_score': trust, 'adoption_barrier_score': barrier, 'themes': themes, 'reviewer_notes': code.get('note'),
            'model_notes': f'{"human" if mode == "human" else "average of human and " + machine_label} scores'})
        rows.append({'record_id': source['record_id'], 'admin_unit': source.get('admin_unit'),
                     'human': {'trust': code['trust'], 'barrier': code['barrier'], 'themes': code['themes']},
                     machine_label: {'trust': m_trust, 'barrier': m_barrier, 'themes': list(machine.themes)},
                     'used': {'trust': trust, 'barrier': barrier}})
    diffs = [(abs(r['human']['trust'] - r[machine_label]['trust']), abs(r['human']['barrier'] - r[machine_label]['barrier']))
             for r in rows if r[machine_label]['trust'] is not None and r[machine_label]['barrier'] is not None]
    agreement = ({'trust_mean_gap': round(sum(d[0] for d in diffs) / len(diffs), 4),
                  'barrier_mean_gap': round(sum(d[1] for d in diffs) / len(diffs), 4),
                  'notes_compared': len(diffs),
                  'reading': 'Mean absolute gap between the human scores and the ' + machine_label +
                             ' scores (0 = identical, 1 = opposite). Under 0.1 is close agreement; over 0.25 means the two '
                             'read the notes differently and the notes deserve a second look.'} if diffs else None)
    method = ('Human scores by ' + saved.get('coder', 'the researcher') + ' drive the models; ' + machine_label +
              ' scores are shown beside them for comparison.' if mode == 'human' else
              'The models use the average of the human scores (' + saved.get('coder', 'the researcher') + ') and the ' +
              machine_label + ' scores; the gap between them is the agreement.')
    return used, {'mode': mode, 'coder': saved.get('coder'), 'machine': machine_label, 'comparison': rows,
                  'agreement': agreement, 'method': method}


# ---------------------------------------------------------------- recipes: repeat a journey
RECORD_FIELDS = ('text', 'admin_unit', 'source_name', 'period', 'source_type', 'language', 'consent', 'translation_en',
                 'translation_checked_by')


def digest(journey):
    """The main numbers a journey produced, for comparing a repeat with the original."""
    out = {}
    enc = J.output(journey, 'encoding') or {}
    for key in ('trust', 'barrier'):
        if (enc.get('mean') or {}).get(key) is not None:
            out[f'encoding.mean_{key}'] = round(enc['mean'][key], 4)
    for stage in ('compartmental', 'agents', 'digital'):
        trajectory = (J.output(journey, stage) or {}).get('trajectory')
        if trajectory:
            out[f'{stage}.final_adoption'] = round(trajectory[-1]['adoption'], 4)
    return out


@router.get('/workspaces/{workspace}/journeys/{journey_id}/recipe')
def recipe(workspace: str, journey_id: str):
    journey = J.load(workspace, journey_id)
    records = journey['records']
    index = {record['record_id']: i for i, record in enumerate(records)}
    created = next((e for e in journey['events'] if e.get('type') == 'created'), {})
    stages = {}
    for event in journey['events']:
        if event.get('type') == 'stage' and event.get('stage') in journey['stages']:
            stages.pop(event['stage'], None)  # a re-run replaces the earlier one; keep run order
            stages[event['stage']] = {'stage': event['stage'], 'settings': event.get('settings') or {},
                                      'approval_statement': event.get('approval_statement')}
    codes = (journey.get('human_codes') or {})
    return {
        'ndim_recipe': 1, 'made_at': store.now(), 'journey_id': journey['journey_id'],
        'code_version': created.get('code_version'), 'title': journey.get('title'), 'question': journey['question'], 'country': journey['country'],
        'topic': journey.get('topic', 'clean_cooking'), 'encoder': journey.get('encoder', 'keyword'),
        'records': [{key: record.get(key) for key in RECORD_FIELDS if record.get(key) is not None} for record in records],
        'decisions': [{'index': index[r['record_id']], 'decision': r['review']['decision'], 'reason': r['review'].get('reason')}
                      for r in records if r.get('review')],
        'human_codes': ({'coder': codes.get('coder'),
                         'codes': [{'index': index[rid], **{k: v for k, v in c.items() if k != 'at'}}
                                   for rid, c in codes.get('codes', {}).items() if rid in index]} if codes else None),
        'stages': list(stages.values()),
        'results': digest(journey),
        'repeatable': ('exactly' if journey.get('encoder', 'keyword') in ('keyword', 'human') else
                       'approximately: Claude reads the notes again and its scores can differ by about 0.1'),
    }


class Replay(BaseModel):
    model_config = ConfigDict(extra='forbid')
    recipe: dict
    workspace_id: str = 'ndim-core'


@router.post('/journeys/replay')
def replay(req: Replay):
    r = req.recipe
    if r.get('ndim_recipe') != 1:
        raise HTTPException(422, 'This is not an NDIM recipe (ndim_recipe: 1).')
    ws = req.workspace_id
    try:
        made = J.create(ws, J.JourneyCreate(title=(('Repeat: ' + r['title'])[:120] if r.get('title') else None), question=r['question'], country=r.get('country', 'Rwanda'),
                                            topic=r.get('topic', 'clean_cooking'), encoder=r.get('encoder', 'keyword')))
        jid = made['journey_id']
        added = J.add_evidence(ws, jid, J.EvidenceRequest(records=[J.EvidenceItem(**rec) for rec in r['records']]))
        ids = [record['record_id'] for record in added['records']]
        if r.get('decisions'):
            J.review(ws, jid, J.ReviewRequest(
                decisions=[J.Decision(record_id=ids[d['index']], decision=d['decision'], reason=d.get('reason'))
                           for d in r['decisions']],
                approval_statement='Repeated from a recipe: the original researcher\'s decisions.'))
        codes = r.get('human_codes')
        if codes and codes.get('codes'):
            save_human_codes(ws, jid, HumanCodes(coder=codes.get('coder') or 'recipe', codes=[
                HumanCode(record_id=ids[c['index']], trust=c['trust'], barrier=c['barrier'], themes=c.get('themes') or [],
                          note=c.get('note')) for c in codes['codes']]))
        for step in r.get('stages', []):
            settings = {k: v for k, v in (step.get('settings') or {}).items() if k in J.StageRequest.model_fields}
            if step.get('approval_statement'):
                settings['approval_statement'] = step['approval_statement']
            J.run(ws, jid, step['stage'], J.StageRequest(**settings))
    except (KeyError, IndexError, TypeError) as err:
        raise HTTPException(422, f'The recipe is incomplete or damaged ({type(err).__name__}: {err}).')
    journey = J.load(ws, jid)
    J.log(journey, 'replayed', 'Repeated from a recipe', original_journey=r.get('journey_id'), original_code=r.get('code_version'))
    J.save(journey)
    now, before = digest(journey), r.get('results') or {}
    rows = [{'item': key, 'original': before.get(key), 'repeat': now.get(key),
             'same': before.get(key) is not None and now.get(key) is not None and abs(before[key] - now[key]) < 0.0005}
            for key in sorted(set(before) | set(now))]
    return {'journey_id': jid, 'comparison': rows, 'all_same': bool(rows) and all(row['same'] for row in rows),
            'repeatable': r.get('repeatable'), 'code_changed': r.get('code_version') != (journey['events'][0].get('code_version'))}


# ---------------------------------------------------------------- editing before encoding (going back a step)
class JourneyEdit(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    title: str | None = Field(default=None, min_length=2, max_length=120)
    question: str | None = Field(default=None, min_length=8, max_length=1000)
    country: str | None = Field(default=None, min_length=2, max_length=80)
    topic: Literal['clean_cooking', 'vaccines', 'ai_education', 'just_transition'] | None = None
    encoder: Literal['keyword', 'claude', 'human', 'human_ai'] | None = None


@router.patch('/workspaces/{workspace}/journeys/{journey_id}')
def edit_journey(workspace: str, journey_id: str, req: JourneyEdit):
    """The title can change any time; the question, country, topic and reader only before encoding (they shape it)."""
    journey = J.load(workspace, journey_id)
    changes = req.model_dump(exclude_none=True)
    frozen = 'encoding' in journey['stages']
    late = [k for k in changes if k != 'title' and changes[k] != journey.get(k)]
    if frozen and late:
        raise HTTPException(409, f'{", ".join(late)} cannot change once encoding has run: make an editable copy instead.')
    before = {k: journey.get(k) for k in changes}
    journey.update(changes)
    if 'encoder' in changes and changes['encoder'] not in HUMAN_ENCODERS:
        journey.pop('human_codes', None)
    J.log(journey, 'edited', 'Analysis settings edited', before=before, after=changes)
    J.save(journey)
    return J.public(journey)


@router.get('/workspaces/{workspace}/journeys/{journey_id}/records/{record_id}')
def get_record(workspace: str, journey_id: str, record_id: str):
    journey = J.load(workspace, journey_id)
    record = next((r for r in journey['records'] if r['record_id'] == record_id), None)
    if not record:
        raise HTTPException(404, 'Note not found')
    return {key: record.get(key) for key in ('record_id', *RECORD_FIELDS)}


@router.put('/workspaces/{workspace}/journeys/{journey_id}/records/{record_id}')
def edit_record(workspace: str, journey_id: str, record_id: str, item: J.EvidenceItem):
    """Replaces a note before encoding. It is checked again at the gate, and its earlier decision and human scores are
    cleared because the text they were made on has changed."""
    journey = J.load(workspace, journey_id)
    if 'encoding' in journey['stages']:
        raise HTTPException(409, 'Notes are frozen once encoding has run: make an editable copy instead.')
    from .private_rooms import is_room
    if not J.hosted_real_data_allowed() and not is_room(workspace) and item.consent != 'synthetic':
        raise HTTPException(422, 'This hosted engine accepts synthetic records only.')
    record = next((r for r in journey['records'] if r['record_id'] == record_id), None)
    if not record:
        raise HTTPException(404, 'Note not found')
    others = {' '.join(r['text'].lower().split()) for r in journey['records'] if r['record_id'] != record_id}
    old_hash = record['content_sha256']
    record.update({**item.model_dump(), 'content_sha256': J.hashlib.sha256(item.text.encode()).hexdigest(),
                   'translation_sha256': J.hashlib.sha256(item.translation_en.encode()).hexdigest() if item.translation_en else None,
                   'gate': J.scan(item, others), 'review': None, 'edited_at': store.now()})
    (journey.get('human_codes') or {}).get('codes', {}).pop(record_id, None)
    J.refresh_counts(journey)
    journey['stages'].pop('repository', None)
    J.log(journey, 'record_edited', 'Note edited before encoding; checked again, decision cleared', record_id=record_id,
          before_sha256=old_hash, after_sha256=record['content_sha256'])
    J.save(journey)
    return J.public(journey)


@router.post('/workspaces/{workspace}/journeys/{journey_id}/copy')
def editable_copy(workspace: str, journey_id: str):
    """A new journey with the same setup, notes, decisions and human scores but no computed stages, to edit and re-run."""
    r = recipe(workspace, journey_id)
    r['stages'], r['results'] = [], {}
    r['title'] = ('Copy of ' + (r.get('title') or r['question']))[:115]
    made = replay(Replay(recipe=r, workspace_id=workspace))
    journey = J.load(workspace, made['journey_id'])
    if r.get('title'):
        journey['title'] = r['title']
        J.save(journey)
    return J.public(journey)


# ---------------------------------------------------------------- sandbox runs saved beside the journey
def _runs_dir(workspace):
    return store.folder(workspace).parent / 'sandbox-runs'  # store.folder applies the private-room check


def save_run(run):
    if not run.get('workspace_id') or not run.get('run_id'):
        return
    store.atomic_write(_runs_dir(run['workspace_id']) / f"{run['run_id']}.json", run)


@router.get('/workspaces/{workspace}/journeys/{journey_id}/sandbox-runs')
def list_runs(workspace: str, journey_id: str):
    J.load(workspace, journey_id)
    rows = []
    for path in sorted(_runs_dir(workspace).glob('*.json')):
        try:
            run = __import__('json').loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if run.get('journey_id') == journey_id:
            rows.append({k: run.get(k) for k in ('run_id', 'created_at', 'kind', 'scenario', 'context')}
                        | {'gain': (run.get('difference') or {}).get('final_adoption')})
    return {'runs': sorted(rows, key=lambda r: r['created_at'] or '', reverse=True)}


@router.get('/workspaces/{workspace}/journeys/{journey_id}/sandbox-runs/{run_id}')
def read_run(workspace: str, journey_id: str, run_id: str):
    J.load(workspace, journey_id)
    if not re.fullmatch(r'[0-9a-f-]{36}', run_id):
        raise HTTPException(404, 'Run not found')
    path = _runs_dir(workspace) / f'{run_id}.json'
    if not path.exists():
        raise HTTPException(404, 'Run not found')
    run = __import__('json').loads(path.read_text(encoding='utf-8'))
    if run.get('journey_id') != journey_id:
        raise HTTPException(404, 'Run not found')
    return run
