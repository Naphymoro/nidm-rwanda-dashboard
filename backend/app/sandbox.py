"""Counterfactual sandbox: rerun a journey's digital twin under a 'what if' scenario and draft messages for it.

The first scenario, 'no_stoves', asks what the study might have looked like if participants had NOT received cooking
stoves. Every change to the model inputs is a named, documented assumption returned with the result. The model itself is
not reimplemented: the baseline uses the same parameters and function the journey used (journey.model_params /
journey.simulate -> modelling.run_digital_twin), the counterfactual changes only the named inputs.

Nothing here writes to the journey: the journey file is only read (journey.load), and runs are kept in this module's
own in-memory store keyed by run id, apart from the journey's records, evidence and exports. Every output is labelled
hypothetical. Messages are rule-based (offline); they are drafts for a workshop to test, not field-tested texts.
"""
import logging
import re
import threading
from collections import OrderedDict
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from . import engine_store as store
from . import journey as journey_module
from .claude_encoder import attributed_claim
from .encoding import analyse_text, is_interviewer_question
from .modelling import UNIT_LABEL
from .schemas import ModelMode

router = APIRouter(prefix='/engine/sandbox', tags=['counterfactual sandbox'])

BANNER = ('Counterfactual sandbox — participants in this scenario did NOT receive stoves. These are model projections '
          'and draft messages, not field observations.')
MAX_RUNS = 200
_RUNS: 'OrderedDict[str, dict]' = OrderedDict()
_LOCK = threading.Lock()

# --- Scenarios ------------------------------------------------------------------------------------------------------
# Each adjustment: (name, model parameter, operation, value, allowed range for overrides, rationale).
NO_STOVE_ADJUSTMENTS = [
    ('device_cost_barrier', 'barrier_score', 'add', 0.12, (0.0, 0.4),
     'No stove was handed over, so the upfront device cost and the effort of finding a seller are still in the way.'),
    ('habit_charcoal_barrier', 'barrier_score', 'add', 0.05, (0.0, 0.3),
     'Without a stove in the kitchen, households keep cooking on charcoal or firewood; habit stays the default.'),
    ('programme_trust_drop', 'trust_score', 'subtract', 0.08, (0.0, 0.3),
     'A programme that talks about clean cooking but delivers no device reads as "another outside promise"; '
     'trust falls somewhat, not completely (health workers and leaders are still trusted).'),
    ('unanswered_rumour_risk', 'misinformation_risk', 'add', 0.15, (0.0, 0.4),
     'Rumours (gas explodes, the stove is a trick, big companies or sellers push it) are no longer answered by '
     'people\'s own safe use, so they carry more weight.'),
    ('rumour_decay_factor', 'misinformation_decay', 'multiply', 0.5, (0.0, 1.0),
     'Direct experience is the main way a rumour fades; without own use the rate at which it fades is halved.'),
    ('intervention_factor', 'intervention_strength', 'multiply', 0.6, (0.0, 1.0),
     'The stove handover was the core intervention; outreach and demonstrations remain, so the push is reduced, not removed.'),
    ('peer_demonstration_factor', 'narrative_influence', 'multiply', 0.8, (0.0, 1.0),
     'Fewer neighbours have a stove to show, so word of mouth from users is weaker.'),
    ('starting_adoption_factor', 'initial_adoption', 'multiply', 0.5, (0.0, 1.0),
     'At the start, only households that would buy a stove themselves are adopters; the given stoves are removed. '
     'Half is a placeholder to be discussed with the field team, not an estimate.'),
]
OWN_USE_REBUTTAL_WEIGHT = 1.5  # rumours that own use would have answered rank this much higher under no_stoves

SCENARIOS = {
    'no_stoves': {
        'id': 'no_stoves',
        'title': 'Participants did not receive cooking stoves',
        'description': 'What the digital twin projects, and which messages to test, if the study households had not been '
                       'given improved cookstoves / LPG stoves. The baseline is the journey as observed (stoves received).',
        'adjustments': NO_STOVE_ADJUSTMENTS,
        'ranking_rule': f'Rumours that a household\'s own use of a stove would have answered (explosion, taste, breakage, '
                        f'"trick") are weighted x{OWN_USE_REBUTTAL_WEIGHT} when choosing which to prebunk first.',
    },
}

LIMITS = [
    'Hypothetical: the study participants DID receive stoves; nothing here was observed in the field.',
    'The size of every adjustment is a documented assumption chosen for discussion, not estimated from data; change them '
    'with "overrides" and compare.',
    'The model is the journey\'s own illustrative, uncalibrated twin; time is in model days, not calendar days. The '
    'uncertainty bands cover evidence spread (and rule spread), not the uncertainty in the scenario assumptions.',
    'Rumours and barriers are found by keyword patterns in the accepted notes; a rumour a note mentions only indirectly '
    'can be missed, and a note that rejects a rumour still counts as the rumour being present.',
    'Messages are rule-based drafts (offline); they need review by the research team and testing with community members '
    'before any use. Claude is not used by the sandbox in this version.',
    'Runs are kept in memory only and are lost when the engine restarts; they are never written into the journey or its export.',
]

# --- Rumours and barriers the sandbox looks for (clean cooking) -----------------------------------------------------
# (id, kind, label, pattern, own_use_answers, technique, prebunk_refutation, counter_correction, counter_action)
TARGETS = [
    ('explosion', 'rumour', 'Gas cylinders or stoves explode',
     r'\bexplod\w*|\bexplosion|\bblow(?:s|n)? up|\bblast\b|\bcatch(?:es)? fire',
     True, 'fear appeal: one frightening (often second-hand) story is presented as what will happen to everyone',
     'Most problems with gas come from leaks, damaged hoses or valves and poor ventilation, and these can be checked: a '
     'soap-and-water leak test, the cylinder kept upright, the valve closed after cooking.',
     'Accidents can happen with any fuel, including charcoal (burns, smoke). With a leak check and a ventilated kitchen, '
     'LPG is used safely every day by many households.',
     'Come to a supervised demonstration and see the leak test done; ask the demonstrator every safety question you have.'),
    ('trick', 'rumour', 'The programme is a trick or a scam',
     r'\btrick\w*|\bscam\w*|\bcheat\w*|\bfool\w*|\bnot (?:real|genuine)|\bhidden (?:cost|price)',
     True, 'conspiracy framing: one bad experience (e.g. spare-part prices rising) is turned into a hidden plan',
     'A fair offer can be checked: a written price list, a named repair contact, warranty terms in writing, and a '
     'cooperative or sector leader who has read them.',
     'The worry often comes from real past experience, such as spare-part prices rising. The answer is to ask for '
     'written prices and support before deciding, not to assume every offer is a trick.',
     'Ask for the price list, the warranty and the repair contact in writing, and check them with a leader you trust.'),
    ('vested_interest', 'rumour', 'Big companies or sellers push (or warn against) stoves for their own profit',
     r'\bbig compan\w*|\bcompan(?:y|ies)\b|\bcharcoal sellers?|\bsellers? in the market|\btheir income|\bprofit\w*|\bbusiness(?:es)?\b',
     False, 'messenger with a stake: the people warning (or selling) gain or lose money from your choice',
     'When a claim comes from someone who earns from your choice (a seller of charcoal, or of stoves), check it with '
     'someone who does not: a health worker, a neighbour who cooks with it, a cooperative leader.',
     'Sellers have reasons to say what they say. Judge the stove by what households who use it report, and by a '
     'demonstration you can watch, not by who profits.',
     'Talk to a household that has cooked with the stove for some months before deciding.'),
    ('taste', 'rumour', 'Food tastes bad or different',
     r'\btastes?\b|\btasting|\bflavou?r\w*',
     True, 'anecdote over-generalised: one person\'s impression becomes a rule about all food',
     'Taste depends mostly on the recipe and the pot; at a cooking demonstration you can taste the same dish cooked on '
     'charcoal and on the clean stove and judge for yourself.',
     'Many families who cook with clean stoves keep their usual recipes. A side-by-side tasting lets you decide.',
     'Join a tasting at a demonstration: the same dish cooked both ways.'),
    ('breakage', 'rumour', 'The stove breaks and nobody repairs it',
     r'\bbreaks?\b|\bbroken\b|\bbreak down|\bspare parts?|\brepairs?\b|\brepairing\b',
     True, 'worst-case framing: one broken stove stands for all stoves, and the repair options are left out',
     'Before buying, ask who repairs the stove, where spare parts are sold and what they cost; a good offer names a '
     'local technician.',
     'Some stoves do break, and repair support matters. Choose a model with a named local technician and known '
     'spare-part prices.',
     'Ask the supplier for the nearest repair point and the price of the parts that wear out.'),
    ('health_poison', 'rumour', 'Gas or the stove poisons food or makes people sick',
     r'\bpoison\w*|\btoxic\b|\bmakes? (?:people|us|children) sick|\bcancer\b',
     True, 'fear appeal using health: a vague harm is claimed without a source',
     'Smoke from charcoal and firewood is the known cause of coughing and eye problems in kitchens; clean stoves are '
     'promoted because they reduce that smoke.',
     'Health workers recommend cleaner cooking because it reduces kitchen smoke, the cause of coughing in children.',
     'Ask the health worker what is known about kitchen smoke and children\'s health.'),
    ('witchcraft', 'rumour', 'The stove is linked to witchcraft or bad luck',
     r'\bwitchcraft\b|\bbad luck\b|\bcursed?\b',
     False, 'appeal to fear of the unknown', 'A stove is a tool; how it works can be shown openly at a demonstration.',
     'Anyone can watch how it works and ask questions; there is nothing hidden.', 'Attend an open demonstration.'),
    ('cost', 'barrier', 'The upfront price is too high',
     r'\bprice\w*|\bexpensive\b|\bafford\w*|\bcosts?\b|\bcannot pay',
     False, 'cost framing: only the purchase price is counted, not what is saved on fuel and time',
     'Compare the stove\'s price with what the household spends on charcoal each month, and ask about payment in '
     'instalments or savings-group financing.',
     'The price is a real barrier without a stove being provided. Spreading the cost (instalments, savings groups) and '
     'counting the fuel saved changes the comparison.',
     'Ask the cooperative or savings group about paying in instalments.'),
    ('tradition', 'barrier', 'It is not our tradition / habit of cooking on charcoal',
     r'\btradition\w*|\bnot our way|\bculture\b|\bhabit\w*|\bused to (?:cook|charcoal)',
     False, 'identity framing: changing the stove is presented as rejecting the family\'s way of life',
     'Clean cooking changes the fire, not the family\'s food or recipes; households keep their dishes.',
     'Respected families can keep their recipes and traditions while cooking with less smoke.',
     'Invite the family elder to a demonstration where a familiar dish is cooked.'),
]


class CounterfactualRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True, allow_inf_nan=False)
    journey_id: str = Field(min_length=1, max_length=64)
    scenario: str = Field(default='no_stoves', max_length=40)
    horizon_days: int | None = Field(default=None, ge=7, le=365)
    workspace_id: str | None = Field(default=None, max_length=120,
                                     description='The journey\'s workspace; when omitted every workspace is searched.')
    overrides: dict[str, float] | None = Field(default=None, description='Assumption name -> value, within its range.')


# --- Helpers --------------------------------------------------------------------------------------------------------

def find_journey(journey_id, workspace_id=None):
    """Read the journey (never written). 404 when the id is not a journey in the given (or any) workspace."""
    try:
        if str(UUID(journey_id)) != journey_id:
            raise ValueError()
    except ValueError:
        raise HTTPException(404, 'Journey not found')
    if workspace_id:
        return journey_module.load(workspace_id, journey_id)
    from .workspaces import list_workspaces
    for row in list_workspaces():
        try:
            if journey_module.path(row['workspace_id'], journey_id).exists():
                return journey_module.load(row['workspace_id'], journey_id)
        except HTTPException:
            continue
    raise HTTPException(404, 'Journey not found')


def assumptions_for(scenario, overrides=None):
    overrides = overrides or {}
    known = {name for name, *_ in scenario['adjustments']}
    unknown = sorted(set(overrides) - known)
    if unknown:
        raise HTTPException(422, f'Unknown assumption(s): {", ".join(unknown)}. Known: {", ".join(sorted(known))}.')
    rows = []
    for name, parameter, operation, value, (low, high), rationale in scenario['adjustments']:
        used = overrides.get(name, value)
        if not low <= used <= high:
            raise HTTPException(422, f'{name} must be between {low} and {high}.')
        rows.append({'name': name, 'parameter': parameter, 'operation': operation, 'value': used, 'default': value,
                     'range': [low, high], 'overridden': name in overrides, 'rationale': rationale})
    return rows


def apply_assumptions(params, assumptions):
    out = dict(params)
    out.setdefault('initial_adoption', 0.10)  # the model's own default when the journey gave none
    for row in assumptions:
        current = float(out.get(row['parameter'], 0.0))
        value = (current + row['value'] if row['operation'] == 'add' else current - row['value']
                 if row['operation'] == 'subtract' else current * row['value'])
        out[row['parameter']] = min(1.0, max(0.0, value))
    return out


def baseline_inputs(journey, horizon):
    """The twin the journey ran: the digital stage's hybrid run with its stored parameters when it exists, else the
    population (compartmental) model on journey.model_params, as the compartmental stage does."""
    digital = journey_module.output(journey, 'digital')
    if digital and digital.get('parameters'):
        return ModelMode.hybrid, dict(digital['parameters']), horizon or digital.get('horizon_days') or 180, 'digital'
    compartmental = journey_module.output(journey, 'compartmental')
    return (ModelMode.compartmental, journey_module.model_params(journey),
            horizon or (compartmental or {}).get('horizon_days') or 180, 'compartmental')


ROW_KEYS = ('day', 'adoption', 'adoption_lower', 'adoption_upper', 'rules_lower', 'rules_upper', 'S', 'M', 'T', 'I', 'R')


def slim(trajectory):
    return [{key: round(float(row[key]), 5) for key in ROW_KEYS if key in row} for row in trajectory]


def endpoint(trajectory):
    last = trajectory[-1]
    return {key: round(float(last.get(key, last['adoption'])), 4)
            for key in ('adoption', 'adoption_lower', 'adoption_upper', 'rules_lower', 'rules_upper')}


def sentence_with(text, match):
    start = max(text.rfind('.', 0, match.start()), text.rfind('!', 0, match.start()), text.rfind('?', 0, match.start())) + 1
    ends = [i for i in (text.find('.', match.end()), text.find('!', match.end()), text.find('?', match.end())) if i != -1]
    sentence = text[start:(min(ends) + 1) if ends else len(text)].strip()
    return sentence if len(sentence) <= 200 else sentence[:197].rstrip() + '...'


def find_targets(journey, encoding):
    """Which rumours and barriers the accepted notes mention, with an excerpt, the notes' diagnoses and a priority."""
    diagnoses = {d['narrative_id']: d for d in encoding.get('diagnoses', [])}
    found = {}
    for record in journey_module.accepted(journey):
        text = record.get('translation_en') or record['text']
        stances = {r['sentence'].strip(): r['stance'] for r in analyse_text(text).get('rumours', [])}
        diagnosis = diagnoses.get(record['record_id'], {})
        for target in TARGETS:
            # The participant's words only: a match inside the interviewer's question ("have you heard stories
            # about the taste of the food?") is not evidence that the rumour is around.
            match = next((m for m in re.finditer(target[3], text, re.IGNORECASE)
                          if not is_interviewer_question(sentence_with(text, m))), None)
            if not match:
                continue
            entry = found.setdefault(target[0], {'target': target, 'records': [], 'excerpts': [], 'risks': [],
                                                 'messengers': [], 'drafts': [], 'stances': []})
            entry['records'].append(record['record_id'])
            excerpt = sentence_with(text, match)
            entry['excerpts'].append(excerpt)
            entry['stances'].append(next((s for sent, s in stances.items() if sent and sent in excerpt.lower()), None))
            entry['risks'].append(float(diagnosis.get('misinformation_risk_score') or 0.3))
            if diagnosis.get('trusted_messenger'):
                entry['messengers'].append(diagnosis['trusted_messenger'].strip())
            if diagnosis:
                entry['drafts'].append({key: diagnosis.get(key) for key in (
                    'threat_type', 'weak_dose_claim', 'refutational_preemption', 'counter_narrative', 'booster_strategy')})
    rows = []
    for key, entry in found.items():
        target = entry['target']
        risk = sum(entry['risks']) / len(entry['risks'])
        weight = OWN_USE_REBUTTAL_WEIGHT if target[4] else 1.0
        rows.append({**entry, 'id': key, 'priority': round(len(entry['records']) * (1 + risk) * weight, 3),
                     'mean_misinformation_risk': round(risk, 3), 'own_use_would_answer': target[4]})
    return sorted(rows, key=lambda row: (-row['priority'], row['id']))


def messenger_for(entry):
    names = [m for m in entry['messengers'] if m and m != 'community conversation']
    if names:
        return max(set(names), key=names.count)
    return 'a trained local demonstrator (a community health worker or cooperative leader)'


def build_messages(targets, limit=5):
    prebunks, counters = [], []
    for rank, entry in enumerate(targets[:limit], 1):
        (key, kind, label, _pattern, own_use, technique, preempt, correction, action) = entry['target']
        messenger = messenger_for(entry)
        # Prefer a sentence the reader marked as a rumour (reported, spreading, endorsed...) as the evidence excerpt.
        excerpt = next((e for e, stance in zip(entry['excerpts'], entry['stances']) if stance), entry['excerpts'][0])
        draft = entry['drafts'][0] if entry['drafts'] else {}
        claim = label[0].lower() + label[1:]
        weak = (attributed_claim(claim) + '.') if kind == 'rumour' else f'Some families say {claim.split(" / ")[0]}.'
        no_stove_line = (' Without a stove of your own you cannot yet check this against your own cooking, so watch a '
                         'demonstration and ask the people who use one.' if own_use else '')
        forewarning = ('A claim is going around that may reach you. Some will try to persuade you with it; here is how to '
                       'think about it before you hear it.' if kind == 'rumour' else
                       f'A common reason families give for not switching: {label[0].lower() + label[1:]}.')
        common = {'target_id': key, 'target_kind': kind, 'target': label, 'rank': rank, 'messenger': messenger,
                  'records_mentioning': len(entry['records']), 'evidence_excerpt': excerpt,
                  'hypothetical': True, 'status': 'draft_for_workshop_testing', 'method': 'rule_based'}
        prebunks.append({**common, 'id': f'prebunk-{key}', 'type': 'prebunk',
                         'forewarning': forewarning,
                         'weakened_dose': weak,
                         'technique_exposure': f'The technique: {technique}.',
                         'refutational_preemption': preempt + no_stove_line,
                         'booster': draft.get('booster_strategy') or f'Repeat through {messenger} and a follow-up demonstration.',
                         'engine_draft': draft or None,
                         'text': f'{forewarning} {weak} The technique: {technique}. {preempt}{no_stove_line}'})
        counters.append({**common, 'id': f'counter-{key}', 'type': 'counter_narrative',
                         'acknowledge': (f'Many people have heard that {label[0].lower() + label[1:]}, and it is reasonable to '
                                         'want to be sure.' if kind == 'rumour' else
                                         f'"{label}" is a real concern, especially without a stove provided.'),
                         'correction': correction,
                         'alternative_explanation': f'Why the claim spreads: {technique}.',
                         'call_to_action': action,
                         'engine_draft': (draft or {}).get('counter_narrative'),
                         'text': (f'Many people have heard that {label[0].lower() + label[1:]}. {correction} {action}'
                                  if kind == 'rumour' else f'{label} — {correction} {action}')})
    return prebunks, counters


def top_messages(prebunks):
    return prebunks[:3]


def summary_text(scenario, assumptions, base_end, cf_end, prebunks, counters, mode, changed):
    diff = cf_end['adoption'] - base_end['adoption']
    top = top_messages(prebunks)
    change = {name: f'{row["baseline"]:.2f} to {row["counterfactual"]:.2f}' for name, row in changed.items()}
    lines = [
        f'Hypothetical scenario: {scenario["title"].lower()}. The journey\'s {mode} model was rerun with '
        f'{len(assumptions)} stated changes: barrier {change.get("barrier_score")}, trust {change.get("trust_score")}, '
        f'misinformation risk {change.get("misinformation_risk")}, starting adoption {change.get("initial_adoption")}, '
        'with weaker outreach, word of mouth and rumour fading.',
        f'Projected final adoption falls from {base_end["adoption"]:.0%} (as observed, stoves received) to '
        f'{cf_end["adoption"]:.0%} ({diff * 100:+.1f} points; evidence band {cf_end["adoption_lower"]:.0%}-'
        f'{cf_end["adoption_upper"]:.0%}), in uncalibrated model days.' if diff <= 0 else
        f'Projected final adoption changes from {base_end["adoption"]:.0%} to {cf_end["adoption"]:.0%} '
        f'({diff * 100:+.1f} points), in uncalibrated model days.',
    ]
    if top:
        lines.append('Top messages to test at the workshop: ' + '; '.join(
            f'({i}) prebunk "{m["target"]}"' for i, m in enumerate(top, 1)) + ' (each has a matching counter-narrative).')
    else:
        lines.append('No rumour or barrier from the sandbox\'s list was found in the accepted notes, so no messages were drafted.')
    lines.append('These are projections and drafts for discussion, not observations: the participants did receive stoves.')
    return ' '.join(lines)


def store_run(run):
    """Kept in memory for the session, and on disk beside the journey (journey_workflow.save_run) so it outlives a restart
    and sits under the same access rules as the journey's project."""
    try:
        from .journey_workflow import save_run
        save_run(run)
    except Exception as err:  # never lose the answer because the copy could not be written
        logging.getLogger(__name__).warning('sandbox run not saved to disk: %s', err)
    with _LOCK:
        _RUNS[run['run_id']] = run
        while len(_RUNS) > MAX_RUNS:
            _RUNS.popitem(last=False)


# --- Routes ---------------------------------------------------------------------------------------------------------

@router.get('/scenarios')
def scenarios():
    return {'hypothetical': True, 'banner': BANNER, 'limits': LIMITS,
            'scenarios': [{'id': s['id'], 'title': s['title'], 'description': s['description'],
                           'ranking_rule': s['ranking_rule'], 'default': s['id'] == 'no_stoves',
                           'assumptions': assumptions_for(s)} for s in SCENARIOS.values()]}


@router.post('/counterfactual')
def counterfactual(req: CounterfactualRequest):
    scenario = SCENARIOS.get(req.scenario)
    if not scenario:
        raise HTTPException(422, f'Unknown scenario "{req.scenario}". Known: {", ".join(SCENARIOS)}.')
    journey = find_journey(req.journey_id, req.workspace_id)
    encoding = journey_module.output(journey, 'encoding')
    if not encoding or not encoding.get('encoded'):
        raise HTTPException(409, 'The sandbox needs the journey\'s encoding stage (stage 4) to have run on accepted records.')
    assumptions = assumptions_for(scenario, req.overrides)
    mode, base_params, horizon, source_stage = baseline_inputs(journey, req.horizon_days)
    cf_params = {**apply_assumptions(base_params, assumptions), 'scenario_type': f'counterfactual_{scenario["id"]}'}
    baseline = journey_module.simulate(mode, horizon, base_params)
    projected = journey_module.simulate(mode, horizon, cf_params)
    base_end, cf_end = endpoint(baseline['trajectory']), endpoint(projected['trajectory'])
    targets = find_targets(journey, encoding)
    prebunks, counters = build_messages(targets)
    changed = {name: {'baseline': round(float(base_params.get(name, 0.10 if name == 'initial_adoption' else 0.0)), 4),
                      'counterfactual': round(float(cf_params[name]), 4)}
               for name in sorted({row['parameter'] for row in assumptions})}
    run = {
        'run_id': str(uuid4()), 'created_at': store.now(), 'hypothetical': True, 'banner': BANNER,
        'journey_id': journey['journey_id'], 'workspace_id': journey['workspace_id'], 'scenario': scenario['id'],
        'scenario_title': scenario['title'],
        'model': {'mode': mode.value, 'baseline_from_stage': source_stage, 'horizon_days': horizon, 'time_unit': UNIT_LABEL,
                  'method_status': 'illustrative_uncalibrated',
                  'function': 'journey.simulate -> modelling.run_digital_twin (the journey\'s own twin)',
                  'uncertainty_note': baseline['assumptions'].get('note')},
        'assumptions': assumptions, 'ranking_rule': scenario['ranking_rule'], 'parameters_changed': changed,
        'baseline': {'label': 'As observed (participants received stoves)', 'hypothetical': False,
                     'final': base_end, 'trajectory': slim(baseline['trajectory'])},
        'counterfactual': {'label': 'Counterfactual: participants did NOT receive stoves', 'hypothetical': True,
                           'final': cf_end, 'trajectory': slim(projected['trajectory'])},
        'difference': {'final_adoption': round(cf_end['adoption'] - base_end['adoption'], 4),
                       'final_adoption_lower': round(cf_end['adoption_lower'] - base_end['adoption_lower'], 4),
                       'final_adoption_upper': round(cf_end['adoption_upper'] - base_end['adoption_upper'], 4),
                       'note': 'Counterfactual minus baseline at the last model day. The bands are each run\'s own '
                               '10th-90th percentile; the difference of bands is not a band of the difference.'},
        'targets': [{'id': t['id'], 'kind': t['target'][1], 'label': t['target'][2], 'records_mentioning': len(t['records']),
                     'mean_misinformation_risk': t['mean_misinformation_risk'], 'own_use_would_answer': t['own_use_would_answer'],
                     'priority': t['priority'], 'stances': [s for s in t['stances'] if s], 'excerpts': t['excerpts'][:3]}
                    for t in targets],
        'prebunks': prebunks, 'counter_narratives': counters,
        'limits': LIMITS,
    }
    run['top_messages'] = [m['id'] for m in top_messages(prebunks)]
    run['summary'] = summary_text(scenario, assumptions, base_end, cf_end, prebunks, counters, mode.value, changed)
    store_run(run)
    return run


@router.get('/runs')
def runs(journey_id: str | None = None):
    with _LOCK:
        rows = [run for run in _RUNS.values() if not journey_id or run['journey_id'] == journey_id]
    return {'hypothetical': True, 'banner': BANNER,
            'runs': [{key: run[key] for key in ('run_id', 'created_at', 'journey_id', 'scenario')}
                     | {'final_adoption_difference': run['difference']['final_adoption']} for run in reversed(rows)]}


@router.get('/runs/{run_id}')
def get_run(run_id: str):
    with _LOCK:
        run = _RUNS.get(run_id)
    if not run:
        raise HTTPException(404, 'Sandbox run not found (runs are kept in memory until the engine restarts)')
    from .private_rooms import require
    require(run.get('workspace_id') or '')
    return run
