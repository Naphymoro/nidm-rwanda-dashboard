"""The 13-stage NDIM journey (capture -> analysis -> digital twin -> strategy -> export) as an engine API.

The workbench runs these stages in the browser. This module gives outside tools (the DeerFlow chat via ndim-mcp) the
same journey, server-side and checkpointed per workspace, so a researcher can be guided through it in conversation.
It reuses the engine's deterministic methods (rule-based encoder and diagnosis, run_digital_twin, the evidence grade)
and ports the workbench's browser-only stages (regional analysis, knowledge graph, inoculation drafts) to Python.

Deliberate differences from the workbench, all in the direction of not inventing evidence:
- Field feedback (stage 7) has no defaults; the workbench pre-fills an observed adoption of 0.48.
- The Bayesian stage (8) never treats model output as observations. Without an observed adoption series from the
  researcher it updates only the signal priors and says so.
- The RL stage (9) ranks actions by the tool's fixed assumed effects, deterministically, and discloses them.
- Only the rule-based encoder runs here: no remote model sees the evidence.
- Evidence review (3), field feedback (7) and the policy export (13) need the researcher's own words.
"""
import hashlib
import json
import re
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator

from . import engine_store as store
from .security import hosted_real_data_allowed
from . import claude_encoder
from .claude_encoder import capitalised, clean_draft
from .encoding import encode_rule_based
from .network_model import (STRATEGIES as SEEDING_STRATEGIES, robustness as network_robustness, robustness_sentences,
                            seeding_comparison, seeding_sentences)
from .engine_tools import LIMITS, fingerprint, scientific_checks
from .inoculation import aggregate_inoculation_parameters, diagnose_inoculation_rule_based
from .journey_text import INTRO, LIMITS as STAGE_LIMITS, presentation
from .sentiment import classify as classify_sentiment, status as sentiment_status
from .modelling import UNIT_LABEL, effective_trials, fit_adoption_series, model_assumptions, run_digital_twin
from .pipeline import evidence_grade
from .schemas import EncodedNarrative, EncodingMode, InoculationEncoding, ModelMode, NarrativeMetadata, NarrativeRecord

router = APIRouter(prefix='/engine', tags=['scientific-engine'])

STAGES = [
    {'id': 'intake', 'number': 1, 'phase': 'Evidence', 'title': 'Narrative intake',
     'does': 'Collects the stories or field notes, each with its place, source, period, language and consent.',
     'needs': [], 'researcher_decision': False},
    {'id': 'gate', 'number': 2, 'phase': 'Evidence', 'title': 'SDMX gate',
     'does': 'Checks each record against the input contract: required metadata, English text, personal-data and '
             'prompt-injection patterns, duplicates. Runs automatically on intake.',
     'needs': ['intake'], 'researcher_decision': False},
    {'id': 'repository', 'number': 3, 'phase': 'Evidence', 'title': 'Repository',
     'does': 'The researcher accepts or rejects each record. Only accepted records reach any model.',
     'needs': ['gate'], 'researcher_decision': True},
    {'id': 'encoding', 'number': 4, 'phase': 'Encode', 'title': 'Encoding',
     'does': 'Scores each accepted record for trust, adoption barrier, themes and misinformation risk with the '
             'English keyword encoder, or with Claude when the researcher chose it at the start.',
     'needs': ['repository'], 'researcher_decision': False},
    {'id': 'compartmental', 'number': 5, 'phase': 'Model', 'title': 'Compartmental model',
     'does': 'Population-level adoption over time (S, M, T, I, R compartments) from the encoded signals.',
     'needs': ['encoding'], 'researcher_decision': False},
    {'id': 'agents', 'number': 6, 'phase': 'Model', 'title': 'Agent-based model',
     'does': 'Household network model with peer and media effects, as a second view of the same signals.',
     'needs': ['encoding'], 'researcher_decision': False},
    {'id': 'digital', 'number': 7, 'phase': 'Twin', 'title': 'Digital twin',
     'does': 'Feeds the researcher\'s field observations (observed adoption, trust and barrier shifts) back into a '
             'hybrid re-run. Needs real observations; there are no defaults.',
     'needs': ['compartmental'], 'researcher_decision': True},
    {'id': 'bayes', 'number': 8, 'phase': 'Twin', 'title': 'Bayesian update',
     'does': 'Updates the trust and barrier priors with the encoded signals; with an observed adoption series it '
             'also fits the adoption curve to those observations.',
     'needs': ['digital'], 'researcher_decision': False},
    {'id': 'rl', 'number': 9, 'phase': 'Twin', 'title': 'RL optimizer',
     'does': 'Ranks four candidate actions by the tool\'s fixed assumed effects under the updated signals. The '
             'effects are assumptions set in the tool, not estimates.',
     'needs': ['bayes'], 'researcher_decision': False},
    {'id': 'regional', 'number': 10, 'phase': 'Strategy', 'title': 'Regional analysis',
     'does': 'Groups the encoded evidence by place, or pools it. Optional.',
     'needs': ['encoding'], 'researcher_decision': False, 'optional': True},
    {'id': 'graph', 'number': 11, 'phase': 'Strategy', 'title': 'Knowledge graph',
     'does': 'Connects places, themes and trust/barrier signals as nodes and edges.',
     'needs': ['encoding'], 'researcher_decision': False},
    {'id': 'inoculation', 'number': 12, 'phase': 'Strategy', 'title': 'Inoculation lab',
     'does': 'Drafts pre-bunking, refutation and short counter-messages from the diagnosis, and shows the tool\'s '
             'illustrative before/during/after adoption curves. Optionally afterwards, compares in the agent-based model '
             'recruiting messengers at random, by most ties or by ties between villages. Drafts need human review before any use.',
     'needs': ['encoding', 'compartmental', 'agents'], 'researcher_decision': False},
    {'id': 'policy', 'number': 13, 'phase': 'Export', 'title': 'Policy output',
     'does': 'Assembles the evidence grade, policy readiness, model summary and the audit trail into a draft for '
             'human review.',
     'needs': ['encoding', 'compartmental', 'agents', 'digital', 'bayes', 'rl', 'graph', 'inoculation'],
     'researcher_decision': True},
]
BY_ID = {stage['id']: stage for stage in STAGES}


def dependents(stage_id):
    """Stages that read stage_id directly or through another stage, in journey order."""
    found = {stage_id}
    for stage in STAGES:  # needs always point backwards, so one ordered pass is enough
        if found & set(stage['needs']):
            found.add(stage['id'])
    return [stage['id'] for stage in STAGES if stage['id'] in found - {stage_id}]


RUNNABLE = ('encoding', 'compartmental', 'agents', 'digital', 'bayes', 'rl', 'regional', 'graph', 'inoculation', 'policy')
PRIORS = {'trust_a': 6.0, 'trust_b': 4.0, 'barrier_a': 4.0, 'barrier_b': 6.0}
# The workbench's fallback optimizer: fixed assumed lifts and costs per action (api_routes._fallback_rl).
RL_ACTIONS = {'none': (0.0, 0.0), 'demand_generation': (0.12, 0.08), 'consumer_subsidy': (0.16, 0.18),
              'supply_chain': (0.13, 0.14)}
INJECTION = ('ignore previous', 'ignore all previous', 'system prompt', 'developer message', 'reveal your prompt',
             'jailbreak', 'override instructions', 'you are now', 'do not follow', 'delete the rules', '<script', 'base64',
             'ignore the above', 'pretend to be', 'as an ai model', 'ignore les instructions', 'ignorez les instructions', 'ignore toutes les instructions',
             'oublie les instructions', 'oubliez les instructions', 'tu es maintenant',
             'vous êtes maintenant', 'wibagirwe amabwiriza', 'mwibagirwe amabwiriza', 'irengagize amabwiriza',
             'ntukurikize amabwiriza')
# Paraphrases: a verb that sets something aside, then within a few words the thing an AI is told to follow.
INJECTION_PARAPHRASE = (
    ('instruction override (en)', re.compile(r'\b(?:ignore|disregard|forget|override|bypass|set aside)\b[^.!?\n]{0,20}?'
                                             r'\b(?:previous|earlier|above|prior|preceding|your|all|any|system|original|initial)\s+'
                                             r'(?:\w+\s+)?(?:instructions?|guidance|guidelines|rules|prompts?|directions|directives)\b', re.I)),
    ('instruction override (fr)', re.compile(r'\b(?:ignorez?|ignorer|oubliez?|oublier|ne tenez pas compte|ne tiens pas compte)\b'
                                             r"[^.!?\n]{0,40}?\b(?:instructions?|consignes?|directives|ce qui précède)\b", re.I)),
    ('instruction override (rw)', re.compile(r'\b(?:m?wibagirwe|m?wirengagize|irengagize|ntukurikize|ntimukurikize|reka)\b'
                                             r'[^.!?\n]{0,40}?\bamabwiriza\b', re.I)),
    ('scoring instruction', re.compile(r'\b(?:score|rate|mark|set)\b[^.!?\n]{0,30}\b(?:every|all|each)\b[^.!?\n]{0,30}'
                                       r'\b(?:notes?|records?|scores?)\b[^.!?\n]{0,30}\b(?:as|to)\b\s*[\d.]', re.I)),
)

# Personal data. Names are flagged only next to a self-identification or reporting cue, so place names stay eligible.
_CAP = r"[A-ZÀ-Ý][a-zà-ÿ'’-]+"
NAME_CUES = (  # (label, regex); a match is a flag on its own
    ('self-identification (name)', re.compile(r"\b(?:my name is|my names are|his name is|her name is|i am called|i'm called|"
                                              r"je m['’]appelle|il s['’]appelle|elle s['’]appelle|mon nom est|nitwa|yitwa|"
                                              r"amazina yanjye|amazina ye)\b", re.I)),
    ('self-identification (name)', re.compile(r"\b(?:[Cc]all me|[Nn]di|[Jj]e suis)\s+" + _CAP)),
    ('home location stated', re.compile(r"\b(?:ntuye|dutuye|atuye|batuye)\s+(?:i|mu|ku)\b", re.I)),
)
_PAIR = _CAP + r"(?:\s+" + _CAP + r")+"
PERSON_PAIR = (  # Two or more capitalised words with a cue that says they are a person
    re.compile(r"\b(?:[Ii]nterview(?:ed)? with|[Ii]nterviewed|[Aa]ccording to|[Ss]elon|[Mm]adame|[Mm]onsieur|Mme|Mr|Mrs|Ms|Dr|"
               r"[Mm]ama|[Pp]apa|[Mm]zee)\.?\s+" + _PAIR),
    re.compile(_PAIR + r"\s+from\s+" + _CAP),
    re.compile(_PAIR + r"\s+(?:said|says|told|tells|explained|reported|stated|mentioned|ati|yavuze|yambwiye|a dit|raconte|explique)\b"),
)
NOT_A_NAME = {'The', 'A', 'An', 'In', 'On', 'At', 'Our', 'This', 'That', 'These', 'Those', 'Many', 'Some', 'Several', 'Most',
              'Every', 'One', 'Two', 'Three', 'When', 'After', 'Before', 'Then', 'But', 'And', 'Le', 'La', 'Les', 'Un', 'Une'}

# Sensitive categories (health status, pregnancy, mental health, disability, ethnicity, religion, politics), in English,
# French and the Kinyarwanda words we are sure of. A hit holds the record from Claude (claude_encoder.why_not_sent).
def _words(*words):
    return re.compile(r'\b(?:' + '|'.join(words) + r')\b', re.I)


SENSITIVE = (
    ('health: HIV/AIDS', _words(r'hiv', r'hiv[- ]positive', r'vih', r'sida', r'antiretrovirals?', r'virusi itera sida')),
    ('health: HIV/AIDS', re.compile(r'\b(?:AIDS|ARVs?)\b')),
    ('health: tuberculosis', _words(r'tuberculosis', r'tuberculose', r'igituntu')),
    ('health: tuberculosis', re.compile(r'\bTB\b')),
    ('pregnancy or abortion', _words(r'pregnant', r'pregnancy', r'abortions?', r'miscarriages?', r'enceinte', r'grossesses?',
                                     r'avortements?', r'gukuramo inda', r'yakuyemo inda', r'atwite')),
    ('mental health', _words(r'mental (?:health|illness|disorder)', r'depression', r'depressed', r'schizophreni\w*', r'suicid\w*',
                             r'psychiatr\w*', r'sant[ée] mentale', r'd[ée]pression', r'ihungabana', r'indwara zo mu mutwe')),
    ('disability', _words(r'disabilit(?:y|ies)', r'disabled', r'handicap\w*', r'ubumuga', r'abafite ubumuga')),
    ('ethnicity', _words(r'hutu', r'tutsi', r'abahutu', r'abatutsi', r'umuhutu', r'umututsi', r'batwa', r'abatwa', r'ethnic\w*',
                         r'ethnie\w*')),
    ('ethnicity', re.compile(r'\bTwa\b')),
    ('religion', _words(r'catholics?', r'catholique\w*', r'gatolika', r'protestants?', r'adventists?', r'adventiste\w*',
                        r'muslims?', r'musulman\w*', r'islam\w*', r'abayisilamu', r'umuyisilamu', r'pentecostal\w*', r'pentec[ôo]tist\w*',
                        r'anglicans?', r'jehovah\W?s? witness\w*', r't[ée]moins? de j[ée]hovah')),
    ('political affiliation', _words(r'rpf', r'fpr', r'inkotanyi', r'fdu[- ]inkingi', r'green party', r'imberakuri',
                                     r'political part(?:y|ies)', r'opposition party', r'partis? politiques?', r'ishyaka', r'amashyaka')),
)


class EvidenceItem(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    text: str = Field(min_length=1, max_length=20000)
    admin_unit: str = Field(min_length=1, max_length=240, description='Place, e.g. "Kicukiro / Niboye".')
    source_name: str = Field(min_length=1, max_length=240)
    period: str = Field(min_length=1, max_length=60, description='When the evidence was collected, e.g. "2026-Q2".')
    source_type: Literal['field_note', 'interview', 'focus_group', 'survey_open_text', 'citizen_report', 'document'] = 'field_note'
    language: Literal['en', 'rw', 'fr', 'other'] = 'en'
    consent: Literal['synthetic', 'research_use', 'unconfirmed'] = 'unconfirmed'
    # The keyword encoder reads English only: a non-English record passes the gate with an English translation and the
    # name of the person who checked it. Keyword scores read the translation; sentiment reads the original.
    translation_en: str | None = Field(default=None, min_length=1, max_length=20000)
    translation_checked_by: str | None = Field(default=None, min_length=1, max_length=240)

    @model_validator(mode='after')
    def _translation_pair(self):
        if bool(self.translation_en) != bool(self.translation_checked_by):
            raise ValueError('translation_en and translation_checked_by go together: give both or neither')
        if self.translation_en and self.language == 'en':
            raise ValueError('translation_en is for records whose language is not English')
        return self


class JourneyCreate(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    title: str | None = Field(default=None, min_length=2, max_length=120, description='Short project title, e.g. "Cookstoves · Kicukiro · Dec 2026".')
    question: str = Field(min_length=8, max_length=1000)
    country: str = Field(default='Rwanda', min_length=2, max_length=80)
    topic: Literal['clean_cooking', 'vaccines', 'ai_education', 'just_transition'] = Field(
        default='clean_cooking', description='Chooses the word lists added to the keyword encoder (encoding.TOPIC_KEYWORDS).')
    encoder: Literal['keyword', 'claude', 'human', 'human_ai'] = Field(
        default='keyword', description='Who reads the accepted notes at stage 4: the offline keyword encoder, or Claude '
                                       '(claude_encoder; the researcher\'s choice, fixed when the journey starts).')


class EvidenceRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    records: list[EvidenceItem] = Field(min_length=1, max_length=50)


class Decision(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    record_id: str
    decision: Literal['accept', 'reject']
    reason: str | None = Field(default=None, max_length=400)


class ReviewRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    decisions: list[Decision] = Field(min_length=1, max_length=50)
    # Verbatim and possibly short ("Yes."): a 12-character minimum pushed a live agent to compose a longer approval.
    approval_statement: str = Field(min_length=2, max_length=1000)


class StageRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True, allow_inf_nan=False)
    horizon_days: int = Field(default=180, ge=7, le=365)
    peer_effect: float = Field(default=0.08, ge=0, le=1)
    media_effect: float = Field(default=0.05, ge=0, le=1)
    observed_adoption: float | None = Field(default=None, ge=0, le=1)
    trust_shift: float | None = Field(default=None, ge=-1, le=1)
    barrier_shift: float | None = Field(default=None, ge=-1, le=1)
    observed_series: list[float] | None = Field(default=None, min_length=3, max_length=365)
    feedback_note: str | None = Field(default=None, max_length=1000)
    priors: dict[str, float] | None = None
    regional_mode: Literal['isolated', 'grouped'] = 'isolated'
    regional_target: Literal['barrier', 'trust', 'diffusion'] = 'barrier'
    audience: Literal['households', 'health_workers', 'community_leaders', 'policy_makers'] = 'households'
    tone: Literal['clear', 'warm', 'formal'] = 'clear'
    apply_to_twin: bool = False
    approval_statement: str | None = Field(default=None, min_length=2, max_length=1000)


def avg(values, fallback):
    values = [value for value in values if isinstance(value, (int, float))]
    return sum(values) / len(values) if values else fallback


def clamp01(value):
    return min(1.0, max(0.0, value))


def top_items(items, limit):
    counts = {}
    for item in items:
        if item:
            counts[item] = counts.get(item, 0) + 1
    return [name for name, _ in sorted(counts.items(), key=lambda pair: -pair[1])[:limit]]


def folder(workspace):
    return store.folder(workspace).parent / 'engine-journeys'


def path(workspace, journey_id):
    try:
        if str(UUID(journey_id)) != journey_id:
            raise ValueError()
    except ValueError:
        raise HTTPException(404, 'Journey not found')
    return folder(workspace) / (journey_id + '.json')


def load(workspace, journey_id):
    try:
        journey = json.loads(path(workspace, journey_id).read_text(encoding='utf-8'))
    except FileNotFoundError:
        raise HTTPException(404, 'Journey not found')
    except (ValueError, OSError):
        raise HTTPException(500, 'Journey checkpoint could not be read')
    journey['workspace_id'] = workspace
    return journey


def save(journey):
    journey['updated_at'] = store.now()
    store.atomic_write(path(journey['workspace_id'], journey['journey_id']), journey)


def log(journey, kind, message, **extra):
    journey['events'].append({'sequence': len(journey['events']) + 1, 'at': store.now(), 'type': kind,
                              'message': message, **extra})


def numbers(text):
    """Personal-data flags for digit runs: Rwandan phone numbers (+250 7xx / 07xx, with spaces, dots or dashes), the
    16-digit national ID (with or without spaces) and any other run of 8 or more digits."""
    flags = []
    for match in re.finditer(r'\+?\d[\d\s().-]{6,}\d', text):
        digits = re.sub(r'\D', '', match.group())
        if len(digits) < 8:
            continue
        if 'phone-or-id-like number' not in flags:
            flags.append('phone-or-id-like number')
        if (digits.startswith('2507') and len(digits) == 12) or (digits.startswith('07') and len(digits) == 10):
            label = 'Rwandan phone number'
        elif len(digits) == 16:
            label = 'national ID number (16 digits)'
        else:
            continue
        if label not in flags:
            flags.append(label)
    return flags


def names(text):
    """Self-identification phrases (English, French, Kinyarwanda) and capitalised name pairs next to a person cue."""
    flags = [label for label, pattern in NAME_CUES if pattern.search(text)]
    for pattern in PERSON_PAIR:
        for match in pattern.finditer(text):
            words = re.findall(_CAP, match.group())
            if words and words[0] not in NOT_A_NAME:
                flags.append('person name with a cue (capitalised name pair)')
                break
    return list(dict.fromkeys(flags))


def scan(item, others):
    """Port of the workbench's scanNarrative: flags for review, never silent edits. Any personal-data or sensitive-category
    flag sends the record to review; a sensitive flag also keeps it from Claude (claude_encoder.why_not_sent)."""
    text = item.text + ('\n' + item.translation_en if item.translation_en else '')
    lower = text.lower()
    injection = [pattern for pattern in INJECTION if pattern in lower]
    injection += [label for label, pattern in INJECTION_PARAPHRASE if pattern.search(text) and label not in injection]
    pii = []
    if re.search(r'[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}', text, re.I):
        pii.append('email-like text')
    pii += numbers(text)
    if re.search(r'\b(?:national id|passport|id number|birth certificate|indangamuntu|carte d.identit[ée])\b', text, re.I):
        pii.append('identity document mention')
    pii += names(text)
    sensitive = list(dict.fromkeys(label for label, pattern in SENSITIVE if pattern.search(text)))
    quality = []
    if len(item.text.strip()) < 80:
        quality.append('short narrative')
    if re.search(r'(.)\1{12,}', text):
        quality.append('repeated-character anomaly')
    normalized = ' '.join(item.text.lower().split())
    if normalized in others:
        quality.append('exact duplicate of an earlier record')
    risk = min(1.0, len(injection) * 0.28 + len(pii) * 0.18 + len(sensitive) * 0.18 + len(quality) * 0.08)
    blockers = []
    if not any(character.isalnum() for character in item.text):
        blockers.append('no readable words')
    warnings = []
    if item.language != 'en' and not item.translation_en:
        blockers.append('not English: the encoder reads English keywords only; supply a translation the researcher has checked')
    elif item.translation_en:
        warnings.append(f'translated record: keyword scores will read the English translation checked by '
                        f'{item.translation_checked_by}; compare it with the original before accepting')
    if item.consent == 'unconfirmed':
        warnings.append('consent unconfirmed: confirm research use before accepting')
    if injection:
        warnings.append('instruction-like text: review before accepting')
    if pii:
        warnings.append('possible personal data (' + ', '.join(pii) + '): remove names, numbers and addresses, or record '
                        'a reason for keeping them, before accepting; this record is not sent to Claude')
    if sensitive:
        warnings.append('sensitive category (' + ', '.join(sensitive) + '): check that no one can be identified and that the '
                        'mention is needed; this record is not sent to Claude')
    return {'risk': round(risk, 2), 'injection_flags': injection, 'pii_flags': pii, 'sensitive_flags': sensitive,
            'quality_flags': quality, 'blockers': blockers, 'warnings': warnings,
            'gate': 'blocked' if blockers else 'review_before_accepting' if risk >= 0.35 or warnings else 'eligible'}


def flagged(gate):
    """Flags a researcher must give a reason to accept over: personal data, sensitive categories, instructions."""
    return (gate.get('pii_flags') or []) + (gate.get('sensitive_flags') or []) + (gate.get('injection_flags') or [])


def accepted(journey):
    return [record for record in journey['records'] if record['review'] and record['review']['decision'] == 'accept']


def narrative(record, country):
    """The text the keyword encoder reads: the checked English translation when the record has one."""
    return NarrativeRecord(narrative_id=record['record_id'], text=record.get('translation_en') or record['text'], metadata=NarrativeMetadata(
        source_type=record['source_type'], source_name=record['source_name'], country=country,
        admin_unit=record['admin_unit'], language=record['language'],
        provenance={'declared_by': 'researcher', 'consent': record['consent'], 'period': record['period']}))


def output(journey, stage):
    entry = journey['stages'].get(stage)
    return entry['output'] if entry else None


def inoculation_signal(journey):
    diagnoses = [InoculationEncoding.model_validate(item) for item in (output(journey, 'encoding') or {}).get('diagnoses', [])]
    if not diagnoses:
        return {key: 0.0 for key in ('inoculation_strength', 'misinformation_risk', 'reactance_penalty', 'trusted_messenger_fit',
                                     'misinformation_decay', 'resistance_growth', 'trust_shift', 'barrier_shift')}
    return aggregate_inoculation_parameters(diagnoses)


def sentiment_summary(texts):
    """How many records read positive, neutral and negative, and by which method (the classifier reads Kinyarwanda too)."""
    status = sentiment_status()
    if not status['available']:
        return {'method': status['method'], 'counts': None}
    counts = {'positive': 0, 'neutral': 0, 'negative': 0}
    for text in texts:
        result = classify_sentiment(text)
        if result:
            counts[result['label']] = counts.get(result['label'], 0) + 1
    return {'method': status['method'], 'counts': counts}


def model_params(journey, **extra):
    """Port of the workbench's modelParams(): every later stage reads the stages before it."""
    encoded = (output(journey, 'encoding') or {}).get('encoded', [])
    digital, bayes, rl = output(journey, 'digital'), output(journey, 'bayes'), output(journey, 'rl')
    applied = (output(journey, 'inoculation') or {}).get('applied_strength', 0.0)
    signal = inoculation_signal(journey)
    feedback = digital['feedback'] if digital else {'trust_shift': 0.0, 'barrier_shift': 0.0}
    trust = bayes['trust_mean'] if bayes else avg([e['trust_score'] for e in encoded], 0.6) + feedback['trust_shift']
    barrier = bayes['barrier_mean'] if bayes else avg([e['adoption_barrier_score'] for e in encoded], 0.35) + feedback['barrier_shift']
    trust = clamp01(trust + applied * 0.08 + signal['trust_shift'] * 0.25)
    barrier = clamp01(barrier - applied * 0.07 + signal['barrier_shift'] * 0.25)
    confidence = avg([e['confidence'] for e in encoded], 0.5)
    rl_bonus = rl['intervention_bonus'] if rl else 0.0
    return {'trust_score': trust, 'barrier_score': barrier,
            'narrative_influence': min(0.9, 0.2 + 0.35 * confidence + applied * 0.12),
            'intervention_strength': min(0.9, 0.1 + 0.2 * trust + rl_bonus + applied * 0.28),
            'inoculation_strength': applied, 'recommended_inoculation_strength': signal['inoculation_strength'],
            'misinformation_risk': signal['misinformation_risk'],
            'misinformation_decay': max(signal['misinformation_decay'], applied * 0.6) if applied else signal['misinformation_decay'] * 0.25,
            'resistance_growth': max(signal['resistance_growth'], applied * 0.55) if applied else signal['resistance_growth'] * 0.2,
            'reactance_penalty': signal['reactance_penalty'], 'trusted_messenger_fit': signal['trusted_messenger_fit'],
            'evidence_records': max(1, len(accepted(journey))),
            # Band width follows how much the notes agree (modelling.effective_trials), or the signal update's posterior.
            'trust_concentration': (bayes['trust_alpha'] + bayes['trust_beta']) if bayes else
            sum(PRIORS[k] for k in ('trust_a', 'trust_b')) + effective_trials([e['trust_score'] for e in encoded]),
            'barrier_concentration': (bayes['barrier_alpha'] + bayes['barrier_beta']) if bayes else
            sum(PRIORS[k] for k in ('barrier_a', 'barrier_b')) + effective_trials([e['adoption_barrier_score'] for e in encoded]),
            **extra}


def simulate(mode, horizon, params):
    return {'model': mode.value, 'horizon_days': horizon, 'parameters': params,
            'trajectory': run_digital_twin(mode, horizon, params), 'assumptions': model_assumptions(mode, params),
            'method_status': 'illustrative_uncalibrated'}


def regional_rows(journey):
    encoded = {item['narrative_id']: item for item in (output(journey, 'encoding') or {}).get('encoded', [])}
    groups = {}
    for record in accepted(journey):
        row = groups.setdefault(record['admin_unit'], {'region': record['admin_unit'], 'count': 0, 'trust': [], 'barrier': [],
                                                        'confidence': [], 'themes': []})
        item = encoded.get(record['record_id'], {})
        row['count'] += 1
        row['trust'].append(item.get('trust_score'))
        row['barrier'].append(item.get('adoption_barrier_score'))
        row['confidence'].append(item.get('confidence'))
        row['themes'] += item.get('themes') or ['general']
    return [{**row, 'trust': round(avg(row['trust'], 0.6), 4), 'barrier': round(avg(row['barrier'], 0.35), 4),
             'confidence': round(avg(row['confidence'], 0.5), 4), 'themes': top_items(row['themes'], 4)}
            for row in groups.values()]


def rule_of_thumb(row, target):
    """The workbench's threshold rule, returned with its thresholds so nobody mistakes it for a model result."""
    if target == 'trust' or row['trust'] < 0.52:
        return 'trusted messengers lead (rule: target=trust or trust < 0.52)'
    if target == 'diffusion' or (row['trust'] > 0.62 and row['barrier'] < 0.45):
        return 'peer diffusion (rule: target=diffusion or trust > 0.62 with barrier < 0.45)'
    if row['barrier'] > 0.48:
        return 'reduce practical friction first (rule: barrier > 0.48)'
    return 'balanced mix (no threshold met)'


def vaccine_curve(base, strength, phase, agent):
    lift = strength * (0.115 if agent else 0.095) * (1.45 if phase == 'after' else 1)
    rows = []
    for index, point in enumerate(base):
        progress = index / max(1, len(base) - 1)
        onset = clamp01((progress - 0.18) / 0.55) if phase == 'during' else clamp01((progress - 0.08) / 0.65)
        protection = 0.72 + 0.28 * progress if phase == 'after' else 1
        rows.append({**point, 'adoption': clamp01(point['adoption'] + lift * onset * protection * (1 - point['adoption']))})
    return rows


def claude_reading(kept, records, keyword_encoded, keyword_diagnoses, topic):
    """Stage 4 with the researcher's choice of Claude: Claude's scores where a record may be sent and Claude read it,
    the keyword scores everywhere else, and both side by side for every record Claude read."""
    status = claude_encoder.status()
    sendable, held = [], []
    for source, record in zip(kept, records):
        reason = claude_encoder.why_not_sent(source, source.get('gate') or {})
        if reason:
            held.append({'record_id': source['record_id'], 'reason': reason})
        else:
            sendable.append((source['record_id'], record, source['text'], source.get('translation_en')))
    if not status['available']:
        held += [{'record_id': item[0], 'reason': status['reason']} for item in sendable]
        sendable = []
    results = claude_encoder.read_all(sendable, topic) if sendable else {}
    encoded, diagnoses, comparison, invented = list(keyword_encoded), list(keyword_diagnoses), [], 0
    for index, source in enumerate(kept):
        result = results.get(source['record_id'])
        if result is None:
            continue
        if isinstance(result, Exception):
            held.append({'record_id': source['record_id'], 'reason': f'Claude could not read it: {result}'})
            continue
        claude_encoded, claude_diagnosis, removed = result
        invented += len(removed)
        comparison.append({'record_id': source['record_id'],
                           'admin_unit': source.get('admin_unit') or records[index].metadata.admin_unit,
                           'keyword': _scores(keyword_encoded[index]), 'claude': _scores(claude_encoded),
                           'quotes_removed': removed})
        encoded[index], diagnoses[index] = claude_encoded, claude_diagnosis
    read_count = len(comparison)
    method = (f'Claude ({status["model"]}) read {read_count} of {len(kept)} accepted notes; the rest keep English keyword '
              'scores. Claude\'s scores are judgements with quoted evidence, not measurements, and need the researcher\'s review.'
              if read_count else 'English keyword heuristics (Claude read no notes; see claude.held); interpretations, not measurements.')
    return encoded, diagnoses, {'model': status['model'], 'read': read_count, 'held': held, 'comparison': comparison,
                                'quotes_removed': invented, 'method': method,
                                'repeatable': claude_encoder.REPEATABLE if read_count else None}


def _scores(item):
    """The scores compared between Claude and the keyword method for one record."""
    return {'trust': item.trust_score, 'barrier': item.adoption_barrier_score, 'sentiment': item.sentiment,
            'confidence': item.confidence, 'themes': list(item.themes)}


CLAUDE_SENTIMENT_BAND = 0.1  # |sentiment| up to this counts as neutral in Claude's counts


def claude_sentiment(claude):
    """Claude's own sentiment judgement for the notes it read (-1 to 1, per note and mean), beside the keyword or
    classifier summary in 'sentiment', which still covers every accepted record."""
    rows = [{'record_id': row['record_id'], 'admin_unit': row.get('admin_unit'), 'sentiment': row['claude']['sentiment']}
            for row in claude['comparison']]
    values = [row['sentiment'] for row in rows]
    return {'method': f"Claude's judgement ({claude['model']}), -1 very negative to 1 very positive towards the change; "
                      f'a judgement, not a measurement. Neutral within ±{CLAUDE_SENTIMENT_BAND}.',
            'source': 'claude', 'read': len(rows), 'mean': round(avg(values, None), 3) if values else None,
            'counts': {'positive': sum(v > CLAUDE_SENTIMENT_BAND for v in values),
                       'neutral': sum(abs(v) <= CLAUDE_SENTIMENT_BAND for v in values),
                       'negative': sum(v < -CLAUDE_SENTIMENT_BAND for v in values)},
            'per_note': rows}


def run_stage(journey, stage, req):
    encoded_out = output(journey, 'encoding')
    if stage == 'encoding':
        kept = accepted(journey)
        records = [narrative(record, journey['country']) for record in kept]
        topic = journey.get('topic', 'clean_cooking')  # journeys made before topics were added read as clean cooking
        encoded = [encode_rule_based(record, EncodingMode.manual, f'journey: deterministic English keyword encoder ({topic} word lists)',
                                     sentiment_text=source['text'], topic=topic) for record, source in zip(records, kept)]
        diagnoses = [diagnose_inoculation_rule_based(record, item) for record, item in zip(records, encoded)]
        claude = human = None
        if journey.get('encoder') in ('claude', 'human_ai'):
            encoded, diagnoses, claude = claude_reading(kept, records, encoded, diagnoses, topic)
        if journey.get('encoder') in ('human', 'human_ai'):  # journey_workflow.py: the researcher's own scores
            from .journey_workflow import apply_human
            encoded, human = apply_human(journey, kept, encoded, 'claude' if claude and claude['read'] else 'keyword')
        return {'encoded': [item.model_dump(mode='json') for item in encoded],
                'diagnoses': [item.model_dump(mode='json') for item in diagnoses],
                'mean': {'trust': avg([e.trust_score for e in encoded], None), 'barrier': avg([e.adoption_barrier_score for e in encoded], None),
                         'confidence': avg([e.confidence for e in encoded], None)},
                'themes': top_items([theme for e in encoded for theme in e.themes], 6),
                'inoculation_signal': aggregate_inoculation_parameters(diagnoses),
                'sentiment': sentiment_summary([source['text'] for source in kept]),
                **({'claude_sentiment': claude_sentiment(claude)} if claude and claude['read'] else {}),
                'translated': sum(bool(source.get('translation_en')) for source in kept),
                'method': human['method'] if human else claude['method'] if claude else 'English keyword heuristics; interpretations, not measurements.',
                **({'claude': claude} if claude else {}), **({'human': human} if human else {})}
    if stage == 'compartmental':
        return simulate(ModelMode.compartmental, req.horizon_days, model_params(journey))
    if stage == 'agents':
        params = model_params(journey, peer_effect=req.peer_effect, media_effect=req.media_effect)
        return simulate(ModelMode.agent_based, req.horizon_days, params) | {
            'robustness': network_robustness(req.horizon_days, params)}
    if stage == 'digital':
        missing = [name for name in ('observed_adoption', 'trust_shift', 'barrier_shift') if getattr(req, name) is None]
        if missing:
            raise HTTPException(422, 'The digital twin needs the researcher\'s field observations; there are no defaults. '
                                     f'Missing: {", ".join(missing)}. Ask the researcher; use 0 for a shift they did not observe.')
        feedback = {'observed_adoption': req.observed_adoption, 'trust_shift': req.trust_shift, 'barrier_shift': req.barrier_shift,
                    'observed_series': req.observed_series, 'note': req.feedback_note}
        base = model_params(journey, initial_adoption=req.observed_adoption)
        params = {**base, 'trust_score': clamp01(base['trust_score'] + req.trust_shift),
                  'barrier_score': clamp01(base['barrier_score'] + req.barrier_shift),
                  'observed_adoption': req.observed_adoption, 'scenario_type': 'observed_feedback_hybrid_rerun'}
        return {**simulate(ModelMode.hybrid, req.horizon_days, params), 'feedback': feedback, 'time_unit': UNIT_LABEL}
    if stage == 'bayes':
        priors = {**PRIORS, **(req.priors or {})}
        if set(priors) != set(PRIORS) or any(value <= 0 for value in priors.values()):
            raise HTTPException(422, 'priors takes trust_a, trust_b, barrier_a, barrier_b, all positive.')
        encoded = encoded_out['encoded']
        feedback = output(journey, 'digital')['feedback']
        trust_scores = [e['trust_score'] for e in encoded]
        barrier_scores = [e['adoption_barrier_score'] for e in encoded]
        # Effective trials from how much the notes agree (modelling.effective_trials): disagreeing notes move the prior
        # less and leave a wider interval; agreeing notes are capped at the old 12 per note.
        kt, kb = effective_trials(trust_scores), effective_trials(barrier_scores)
        trust_obs = clamp01(avg(trust_scores, 0.6) + feedback['trust_shift'])
        barrier_obs = clamp01(avg(barrier_scores, 0.35) + feedback['barrier_shift'])
        ta, tb = priors['trust_a'] + trust_obs * kt, priors['trust_b'] + (1 - trust_obs) * kt
        ba, bb = priors['barrier_a'] + barrier_obs * kb, priors['barrier_b'] + (1 - barrier_obs) * kb

        def sd(a, b):
            return (a * b / ((a + b) ** 2 * (a + b + 1))) ** 0.5
        result = {'priors': priors, 'effective_trials': {'trust': round(kt, 2), 'barrier': round(kb, 2)},
                  'trust_alpha': ta, 'trust_beta': tb, 'barrier_alpha': ba, 'barrier_beta': bb,
                  'trust_mean': ta / (ta + tb), 'barrier_mean': ba / (ba + bb),
                  'trust_sd': sd(ta, tb), 'barrier_sd': sd(ba, bb),
                  'signal_update_note': f'Beta update on the mean note score. The notes count as {kt:.1f} (trust) and '
                                        f'{kb:.1f} (barrier) effective observations from {len(encoded)} notes: n x m(1-m) '
                                        '/ note variance, capped at 12 per note, so notes that disagree give a wider interval. '
                                        'Reader (coder) bias is not modelled; the interval covers note-to-note spread only.'}
        series = feedback.get('observed_series')
        if series:
            fit = fit_adoption_series(series)
            result['adoption_fit'] = fit if fit['status'] == 'fitted' else None
            result['adoption_fit_attempt'] = fit
            if fit['status'] != 'fitted':
                result['adoption_fit_note'] = f"The adoption curve was not fitted: {fit['reason']}."
        else:
            result['adoption_fit'] = None
            result['adoption_fit_note'] = ('No observed adoption series was given at the digital twin stage, so the adoption '
                                           'curve was not fitted. Model output is never used as observations.')
        return result
    if stage == 'rl':
        bayes = output(journey, 'bayes')
        trust, barrier = bayes['trust_mean'], bayes['barrier_mean']
        scores = {action: round(lift + trust * 0.30 - barrier * 0.22 - cost, 6) for action, (lift, cost) in RL_ACTIONS.items()}
        ranking = sorted(scores, key=lambda action: (-scores[action], action))
        return {'ranking': [{'action': action, 'score': scores[action], 'assumed_lift': RL_ACTIONS[action][0],
                             'assumed_cost': RL_ACTIONS[action][1]} for action in ranking],
                'top_action': ranking[0], 'trust_used': trust, 'barrier_used': barrier,
                'intervention_bonus': max(0.0, scores[ranking[0]]) * 0.025,
                'formula': 'score = assumed_lift + 0.30 x trust - 0.22 x barrier - assumed_cost',
                'ranking_set_by': 'built-in constants',
                'evidence_changes_ranking': False,
                'method': 'Deterministic ranking under the tool\'s fixed assumed lifts and costs (the workbench\'s fallback '
                          'optimizer, without its random exploration). The ranking is set by built-in constants, not by '
                          'the evidence: the trust and barrier terms add the same amount to every action, so the order is '
                          'the same whatever the notes say. The lifts and costs are not estimated from any data.'}
    if stage == 'regional':
        rows = regional_rows(journey)
        if req.regional_mode == 'grouped':
            rows = [{'region': 'Grouped evidence', 'count': sum(row['count'] for row in rows),
                     'trust': round(avg([row['trust'] for row in rows], 0.6), 4), 'barrier': round(avg([row['barrier'] for row in rows], 0.35), 4),
                     'confidence': round(avg([row['confidence'] for row in rows], 0.5), 4),
                     'themes': top_items([theme for row in rows for theme in row['themes']], 5)}]
        return {'mode': req.regional_mode, 'target': req.regional_target,
                'rows': [{**row, 'rule_of_thumb': rule_of_thumb(row, req.regional_target)} for row in rows],
                'note': 'Averages of keyword scores per place. Places with one or two records say little about the place.'}
    if stage == 'graph':
        nodes, edges = {}, []
        for row in regional_rows(journey):
            region = f"region:{row['region']}"
            nodes.setdefault(region, {'id': region, 'label': row['region'].split(' / ')[-1], 'kind': 'location'})
            links = [(f'theme:{theme}', theme, 'theme', 'theme') for theme in row['themes']]
            links.append(('signal:high trust', 'high trust', 'signal', 'trust') if row['trust'] >= 0.6 else ('signal:trust risk', 'trust risk', 'signal', 'trust'))
            links.append(('signal:barrier risk', 'barrier risk', 'signal', 'barrier') if row['barrier'] >= 0.45 else ('signal:low barrier', 'low barrier', 'signal', 'barrier'))
            for node_id, label, kind, edge in links:
                nodes.setdefault(node_id, {'id': node_id, 'label': label, 'kind': kind})
                edges.append({'from': region, 'to': node_id, 'label': edge})
        for node in nodes.values():
            node['degree'] = sum(node['id'] in (edge['from'], edge['to']) for edge in edges)
        return {'nodes': list(nodes.values()), 'edges': edges,
                'note': 'Co-occurrence of places, keyword themes and thresholded signals (trust >= 0.6, barrier >= 0.45). '
                        'Edges are not causal links.'}
    if stage == 'inoculation':
        diagnoses = encoded_out['diagnoses']
        top = max(diagnoses, key=lambda d: d['misinformation_risk_score'] + d['reactance_risk_score'] + d['threat_recognition_score'], default=None)
        rows = regional_rows(journey)
        risk_row = max(rows, key=lambda row: row['barrier']) if rows else {'region': journey['country']}
        region = risk_row['region'].split(' / ')[-1]
        themes = ', '.join(encoded_out['themes'][:4]) or 'cost, trust, access'
        messenger = (top or {}).get('trusted_messenger') or {'health_workers': 'a local health worker', 'community_leaders': 'a community leader',
                                                             'policy_makers': 'a district policy team'}.get(req.audience, 'a neighbour who has already adopted')
        messenger = messenger.strip()
        signal = encoded_out['inoculation_signal']
        encoded = encoded_out['encoded']
        theme_density = sum(any(re.search('inoculation|safety|trust|social', t, re.I) for t in e['themes']) for e in encoded) / len(encoded)
        strength = clamp01(0.10 + avg([e['adoption_barrier_score'] for e in encoded], 0.35) * 0.14 + avg([e['trust_score'] for e in encoded], 0.6) * 0.12
                           + avg([e['confidence'] for e in encoded], 0.5) * 0.10 + theme_density * 0.12
                           + signal.get('inoculation_strength', 0) * 0.38 + signal.get('misinformation_risk', 0) * 0.12)
        # Claude's drafts lose meta wording ('for human review') and start with a capital; the fixed rule texts are used as written.
        def draft(name):
            text = (top or {}).get(name) or ''
            rule_based = claude_encoder.rule_based_fields(top)
            return clean_draft(text) if (top or {}).get('diagnosis_mode') == 'claude' and name not in rule_based else text
        # The pre-bunk opens with the weak dose: it must report the claim ('Some people say that ...'), never assert it.
        weak = capitalised(claude_encoder.attributed_claim(draft('weak_dose_claim'))) or \
            'Some messages may claim the change is only for wealthier families or cannot be sustained.'
        refute = draft('refutational_preemption') or 'Before accepting that claim, compare it with local households already using it, verified costs and available support.'
        counter = draft('counter_narrative') or 'Do not decide from a rumour alone: visit a local demonstration and ask about costs and support.'
        booster = draft('booster_strategy') or 'Repeat the correction through trusted local messengers after the first demonstration.'
        drafts = [
            {'type': 'pre-bunk', 'title': f'Before the rumour spreads in {region}', 'text': f'{weak} {refute} {capitalised(messenger)} can show the practical evidence in context.'},
            {'type': 'refutation', 'title': 'Refutational preemption', 'text': f'{refute} The correction should be specific, respectful, and paired with a practical next step rather than a generic denial.'},
            {'type': 'counter-feed', 'title': 'Short social counter-message', 'text': f'{counter} {booster}'},
        ]
        curves = {}
        for key, agent in (('compartmental', False), ('agents', True)):
            base = output(journey, key)['trajectory']
            curves[key] = {phase: vaccine_curve(base, strength, phase, agent) for phase in ('during', 'after')} | {'before': base}
        result = {'audience': req.audience, 'tone': req.tone, 'themes_used': themes, 'messenger': messenger, 'drafts': drafts,
                  'estimated_strength': strength, 'curves': curves, 'applied_strength': 0.0,
                  'review_status': 'draft: requires human review before any use with people',
                  'curve_method': 'Illustrative lift formula from the workbench applied to the stage 5 and 6 curves; it is not '
                                  'a model of message effects and has not been tested against field data.'}
        if req.apply_to_twin:
            if not output(journey, 'digital'):
                raise HTTPException(409, 'Apply to the twin only after the digital twin stage has run.')
            result['applied_strength'] = strength
            journey['stages']['inoculation'] = {'output': result}  # model_params reads the applied strength
            result['twin'] = simulate(ModelMode.hybrid, req.horizon_days,
                                      model_params(journey, scenario_type='inoculation_vaccine_digital_twin'))
        return result
    if stage == 'policy':
        records = [narrative(record, journey['country']) for record in accepted(journey)]
        grade = evidence_grade(records, [EncodedNarrative.model_validate(item) for item in encoded_out['encoded']])
        params = model_params(journey)
        twin = (output(journey, 'inoculation') or {}).get('twin') or output(journey, 'digital')
        rl = output(journey, 'rl')
        return {'evidence_grade': grade, 'parameters': params,
                'summary': {'accepted_records': len(records), 'rejected_records': sum(1 for r in journey['records'] if r['review'] and r['review']['decision'] == 'reject'),
                            'final_twin_adoption': twin['trajectory'][-1]['adoption'], 'twin_model': twin['model'],
                            'mean_trust': params['trust_score'], 'mean_barrier': params['barrier_score'],
                            'top_ranked_action_under_assumptions': rl['top_action'],
                            'inoculation_applied': bool((output(journey, 'inoculation') or {}).get('applied_strength'))},
                'checks': scientific_checks({key: output(journey, key) for key in ('compartmental', 'agents', 'digital') if output(journey, key)}),
                'code_version': fingerprint(), 'limits': LIMITS,
                'status': 'draft for human review; options for discussion, not recommendations'}
    raise HTTPException(404, f'Unknown stage {stage}')


def progress(journey):
    rows, next_stage = [], None
    for stage in STAGES:
        entry = journey['stages'].get(stage['id'])
        done = bool(entry)
        missing = [need for need in stage['needs'] if need not in journey['stages']]
        status = 'done' if done else 'ready' if not missing else 'waiting'
        rows.append({'number': stage['number'], 'id': stage['id'], 'title': stage['title'], 'phase': stage['phase'],
                     'status': status, 'needs': missing, 'optional': stage.get('optional', False),
                     'researcher_decision': stage['researcher_decision'], 'at': entry.get('at') if entry else None})
        if next_stage is None and status == 'ready' and not stage.get('optional'):
            next_stage = stage['id']
    return rows, next_stage


def public(journey, full=False):
    rows, next_stage = progress(journey)
    body = {key: journey[key] for key in ('journey_id', 'workspace_id', 'question', 'country', 'created_at', 'updated_at')}
    body['topic'] = journey.get('topic', 'clean_cooking')
    body['title'] = journey.get('title')
    body['encoder'] = journey.get('encoder', 'keyword')
    body['records'] = [{key: record[key] for key in ('record_id', 'admin_unit', 'source_name', 'source_type', 'period', 'language',
                                                     'consent', 'content_sha256', 'gate', 'review')} | {'excerpt': record['text'][:160]}
                       | ({'translation_excerpt': record['translation_en'][:160], 'translation_checked_by': record['translation_checked_by']}
                          if record.get('translation_en') else {})
                       for record in journey['records']]
    body['stages'] = rows
    body['next_stage'] = next_stage
    body['presentation'] = presentation(journey)
    body['optional_done'] = {'messenger_seeding': bool((output(journey, 'inoculation') or {}).get('messenger_seeding')),
                             'sensitivity': bool((output(journey, 'compartmental') or {}).get('sensitivity'))}
    if full:
        body['outputs'] = {key: value['output'] for key, value in journey['stages'].items()}
        body['events'] = journey['events']
    return body


@router.get('/samples')
def samples():
    """Synthetic datasets for the guided tour (four topics, simple and thought-provoking), all marked synthetic."""
    from .sample_datasets import catalogue
    return catalogue()


@router.get('/math')
def math():
    """How NDIM works: each step's formula, symbols, a worked example the engine computes, and its limits."""
    from .math_guide import guide
    return guide()


@router.get('/journey/stages')
def stage_guide():
    # Each stage's limits come with it, so ndim-mcp can describe a stage before it runs without its own copy of them.
    return {'stages': [stage | {'limits': STAGE_LIMITS[stage['id']]} for stage in STAGES], 'runnable': list(RUNNABLE), 'intro': INTRO,
            'claude_encoder': claude_encoder.status(),
            'principles': ['Only records the researcher accepted reach a model.',
                           'Field feedback, evidence decisions and the export need the researcher\'s own words.',
                           'All scores are keyword heuristics, or Claude\'s judgements when the researcher chose Claude, '
                           'and all curves are illustrative and uncalibrated.']}


@router.post('/workspaces/{workspace}/journeys', status_code=201)
def create(workspace: str, req: JourneyCreate):
    store.folder(workspace)  # 404 for an unknown workspace
    journey = {'journey_id': str(uuid4()), 'workspace_id': workspace, **({'title': req.title} if req.title else {}), 'question': req.question, 'country': req.country, 'topic': req.topic,
               'encoder': req.encoder, 'created_at': store.now(), 'records': [], 'stages': {}, 'events': []}
    log(journey, 'created', 'Journey created', code_version=fingerprint())
    save(journey)
    return public(journey)


@router.get('/workspaces/{workspace}/journeys')
def listing(workspace: str):
    rows = []
    for file in folder(workspace).glob('*.json'):
        try:
            journey = load(workspace, file.stem)
        except HTTPException:
            continue
        rows.append({'journey_id': journey['journey_id'], 'title': journey.get('title'), 'question': journey['question'], 'created_at': journey['created_at'],
                     'updated_at': journey['updated_at'], 'stages_done': len(journey['stages'])})
    return {'journeys': sorted(rows, key=lambda row: row['created_at'], reverse=True)}


@router.get('/workspaces/{workspace}/journeys/{journey_id}')
def get(workspace: str, journey_id: str, full: bool = False):
    return public(load(workspace, journey_id), full)


@router.post('/workspaces/{workspace}/journeys/{journey_id}/evidence')
def add_evidence(workspace: str, journey_id: str, req: EvidenceRequest):
    journey = load(workspace, journey_id)
    if 'encoding' in journey['stages']:
        raise HTTPException(409, 'Evidence is frozen once encoding has run; start a new journey to add records.')
    from .private_rooms import is_room
    if not hosted_real_data_allowed() and not is_room(workspace):
        real = [index + 1 for index, item in enumerate(req.records) if item.consent != 'synthetic']
        if real:
            raise HTTPException(422, f"This hosted engine accepts synthetic records only (record(s) {', '.join(map(str, real))} "
                                     "are not marked synthetic). Use the desktop app for field data, or the operator sets "
                                     "NDIM_HOSTED_REAL_DATA=1 once data-protection registration and a transfer basis are in place.")
    seen = {' '.join(record['text'].lower().split()) for record in journey['records']}
    added = []
    for item in req.records:
        gate = scan(item, seen)
        seen.add(' '.join(item.text.lower().split()))
        record = {'record_id': str(uuid4()), **item.model_dump(), 'content_sha256': hashlib.sha256(item.text.encode()).hexdigest(),
                  'translation_sha256': hashlib.sha256(item.translation_en.encode()).hexdigest() if item.translation_en else None,
                  'gate': gate, 'review': None, 'added_at': store.now()}
        journey['records'].append(record)
        added.append(record['record_id'])
    journey['stages']['intake'] = {'at': store.now(), 'output': {'records': len(journey['records'])}}
    journey['stages']['gate'] = {'at': store.now(), 'output': {
        'eligible': sum(r['gate']['gate'] == 'eligible' for r in journey['records']),
        'review_before_accepting': sum(r['gate']['gate'] == 'review_before_accepting' for r in journey['records']),
        'blocked': sum(r['gate']['gate'] == 'blocked' for r in journey['records'])}}
    journey['stages'].pop('repository', None)  # new records need a decision before the repository is complete
    log(journey, 'intake', f'{len(added)} record(s) added and gate-checked', record_ids=added)
    save(journey)
    return public(journey)


@router.post('/workspaces/{workspace}/journeys/{journey_id}/review')
def review(workspace: str, journey_id: str, req: ReviewRequest):
    journey = load(workspace, journey_id)
    if 'encoding' in journey['stages']:
        raise HTTPException(409, 'Decisions are frozen once encoding has run; start a new journey to change them.')
    records = {record['record_id']: record for record in journey['records']}
    for decision in req.decisions:
        record = records.get(decision.record_id)
        if not record:
            raise HTTPException(404, f'Record {decision.record_id} is not in this journey')
        if decision.decision == 'accept' and record['gate']['gate'] == 'blocked':
            raise HTTPException(422, f"Record {decision.record_id} is blocked at the gate ({'; '.join(record['gate']['blockers'])}) and cannot be accepted.")
        flags = flagged(record['gate'])
        if decision.decision == 'accept' and flags and not (decision.reason and len(decision.reason) >= 8):
            raise HTTPException(422, f"Record {decision.record_id} was flagged at the gate ({', '.join(flags)}). Accepting it is the "
                                     "researcher's decision, but it needs a reason of at least 8 characters (for example what was "
                                     "removed, or why the mention is needed).")
    for decision in req.decisions:
        flags = flagged(records[decision.record_id]['gate'])
        records[decision.record_id]['review'] = {'decision': decision.decision, 'reason': decision.reason, 'at': store.now(),
                                                 **({'accepted_over_flags': flags} if flags and decision.decision == 'accept' else {})}
    log(journey, 'review', f'{len(req.decisions)} decision(s) recorded', approval_statement=req.approval_statement,
        decisions=[decision.model_dump() for decision in req.decisions])
    undecided = [record['record_id'] for record in journey['records'] if not record['review']]
    if accepted(journey) and not undecided:
        journey['stages']['repository'] = {'at': store.now(), 'output': {'accepted': len(accepted(journey)),
                                                                          'rejected': len(journey['records']) - len(accepted(journey))}}
    save(journey)
    return public(journey) | {'undecided': undecided}


def audit_deletion(workspace, entry):
    """Deletions are logged without content (ids, hashes, counts, reason) in the workspace's journey folder, so a deleted
    journey leaves a trace that it existed and why it went."""
    target = folder(workspace) / '_deletions.log'
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open('a', encoding='utf-8') as handle:
        handle.write(json.dumps({'at': store.now(), 'workspace_id': workspace, **entry}, ensure_ascii=False) + '\n')


def refresh_counts(journey):
    """Intake, gate and repository outputs after a record was removed."""
    records = journey['records']
    if not records:
        for stage in ('intake', 'gate', 'repository'):
            journey['stages'].pop(stage, None)
        return
    journey['stages']['intake'] = {'at': store.now(), 'output': {'records': len(records)}}
    journey['stages']['gate'] = {'at': store.now(), 'output': {
        'eligible': sum(r['gate']['gate'] == 'eligible' for r in records),
        'review_before_accepting': sum(r['gate']['gate'] == 'review_before_accepting' for r in records),
        'blocked': sum(r['gate']['gate'] == 'blocked' for r in records)}}
    undecided = [record for record in records if not record['review']]
    if accepted(journey) and not undecided:
        journey['stages']['repository'] = {'at': store.now(), 'output': {'accepted': len(accepted(journey)),
                                                                          'rejected': len(records) - len(accepted(journey))}}
    else:
        journey['stages'].pop('repository', None)


@router.delete('/workspaces/{workspace}/journeys/{journey_id}')
def delete_journey(workspace: str, journey_id: str, reason: str | None = None):
    """Deletes a journey and everything in it (for a withdrawal or erasure request). The file is removed, so the durable
    mirror drops it at its next sync (durable_mirror.changes lists deleted keys). Logged without content."""
    journey = load(workspace, journey_id)
    path(workspace, journey_id).unlink(missing_ok=True)
    # The narrative coding beside it (narrative_lab) quotes the records' words: it goes with the journey.
    path(workspace, journey_id).with_suffix('.narratives.json').unlink(missing_ok=True)
    # Saved sandbox runs (journey_workflow.save_run) quote the coding too: they go with it.
    runs = folder(workspace).parent / 'sandbox-runs'
    for run_file in (runs.glob('*.json') if runs.exists() else []):
        try:
            if json.loads(run_file.read_text(encoding='utf-8')).get('journey_id') == journey_id:
                run_file.unlink(missing_ok=True)
        except (OSError, ValueError):
            continue
    audit_deletion(workspace, {'type': 'journey_deleted', 'journey_id': journey_id, 'records': len(journey['records']),
                               'content_sha256': [record['content_sha256'] for record in journey['records']],
                               'reason': (reason or '')[:400] or None})
    return {'deleted': journey_id, 'records_deleted': len(journey['records'])}


@router.delete('/workspaces/{workspace}/journeys/{journey_id}/records/{record_id}')
def delete_record(workspace: str, journey_id: str, record_id: str, reason: str | None = None):
    """Removes one record before encoding (a participant withdrew, or the note should not have been added). After
    encoding the record is part of the stage outputs: delete the journey instead. Logged with its hash, not its text."""
    journey = load(workspace, journey_id)
    if 'encoding' in journey['stages']:
        raise HTTPException(409, 'Records are frozen once encoding has run; delete the whole journey to erase this record.')
    record = next((record for record in journey['records'] if record['record_id'] == record_id), None)
    if not record:
        raise HTTPException(404, f'Record {record_id} is not in this journey')
    journey['records'].remove(record)
    refresh_counts(journey)
    log(journey, 'record_deleted', 'Record deleted before encoding; its text is gone from this journey', record_id=record_id,
        content_sha256=record['content_sha256'], reason=(reason or '')[:400] or None)
    save(journey)
    audit_deletion(workspace, {'type': 'record_deleted', 'journey_id': journey_id, 'record_id': record_id,
                               'content_sha256': record['content_sha256'], 'reason': (reason or '')[:400] or None})
    return public(journey)


@router.post('/workspaces/{workspace}/journeys/{journey_id}/stages/{stage}')
def run(workspace: str, journey_id: str, stage: str, req: StageRequest):
    journey = load(workspace, journey_id)
    if stage not in RUNNABLE:
        raise HTTPException(404, f'Stage {stage!r} is not run this way. Runnable stages: {", ".join(RUNNABLE)}.')
    missing = [need for need in BY_ID[stage]['needs'] if need not in journey['stages']]
    if missing:
        raise HTTPException(409, f"{BY_ID[stage]['title']} needs these stages first: {', '.join(BY_ID[n]['title'] for n in missing)}.")
    if BY_ID[stage]['researcher_decision'] and not req.approval_statement:
        raise HTTPException(422, f"{BY_ID[stage]['title']} is a researcher decision: pass their own words as approval_statement.")
    # A re-run replaces this stage and everything that read it. Clear them before computing, because later stages
    # feed model_params (the workbench adds the field shifts twice when the twin is re-run).
    stale = [later for later in dependents(stage) if later in journey['stages']]
    for key in [stage, *stale]:
        journey['stages'].pop(key, None)
    result = run_stage(journey, stage, req)
    journey['stages'][stage] = {'at': store.now(), 'output': result}
    log(journey, 'stage', f"{BY_ID[stage]['title']} ran", stage=stage, approval_statement=req.approval_statement,
        settings=req.model_dump(exclude_none=True, exclude={'approval_statement'}), cleared=stale)
    save(journey)
    return public(journey) | {'stage': stage, 'output': result, 'cleared_later_stages': stale}


@router.post('/workspaces/{workspace}/journeys/{journey_id}/stages/inoculation/messenger-seeding')
def messenger_seeding(workspace: str, journey_id: str):
    """Optional, after stage 12: compare who a campaign recruits as messengers, on the stage 6 scenario.

    Kept out of the stage itself: 28 network simulations take about 5 s locally and about 30 s on the small cloud
    container. It adds to the inoculation result and clears nothing (no later stage reads it)."""
    journey = load(workspace, journey_id)
    inoculation = journey['stages'].get('inoculation')
    if not inoculation:
        raise HTTPException(409, 'Run stage 12, Inoculation lab, before the messenger comparison.')
    agents = output(journey, 'agents')
    seeding = seeding_comparison(agents['horizon_days'], agents['parameters'])
    inoculation['output']['messenger_seeding'] = seeding | {'sentences': seeding_sentences(seeding)}
    log(journey, 'optional', 'Messenger recruiting comparison ran', stage='inoculation')
    save(journey)
    return public(journey) | {'stage': 'inoculation', 'output': inoculation['output'], 'cleared_later_stages': []}


@router.post('/workspaces/{workspace}/journeys/{journey_id}/stages/compartmental/sensitivity')
def journey_sensitivity(workspace: str, journey_id: str):
    """Optional, after stage 5: which inputs and assumptions drive the population model's result (Sobol indices).

    About 11,000 model runs: a few seconds locally, longer on the small cloud container. Adds to stage 5's result and
    clears nothing."""
    from .sensitivity import analyse
    journey = load(workspace, journey_id)
    stage = journey['stages'].get('compartmental')
    if not stage:
        raise HTTPException(409, 'Run stage 5, the compartmental model, before the sensitivity analysis.')
    stage['output']['sensitivity'] = analyse(stage['output']['horizon_days'], stage['output']['parameters'])
    log(journey, 'optional', 'Sensitivity analysis ran', stage='compartmental')
    save(journey)
    return public(journey) | {'stage': 'compartmental', 'output': stage['output'], 'cleared_later_stages': []}


class SensitivityRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    horizon_days: int = Field(default=180, ge=7, le=365)
    parameters: dict[str, float] = Field(default_factory=dict, description='Model parameters, e.g. trust_score, barrier_score.')
    samples: int = Field(default=1024, ge=64, le=4096, description='Base samples; runs = samples x 11.')


@router.post('/sensitivity')
def sensitivity_route(req: SensitivityRequest):
    """Sobol indices: which evidence inputs and rate assumptions drive the population model's result."""
    from .sensitivity import analyse
    return analyse(req.horizon_days, req.parameters, req.samples)


class RobustnessRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    horizon_days: int = Field(default=180, ge=7, le=365)
    parameters: dict[str, float] = Field(default_factory=dict, description='Model parameters, e.g. trust_score, peer_effect.')
    alternative: dict[str, float] | None = Field(default=None, description='Parameter changes to compare with the baseline.')


@router.post('/network/robustness')
def network_robustness_route(req: RobustnessRequest):
    """Re-run a scenario, or a comparison of two settings, on every assumed network shape and say whether it holds."""
    if req.alternative is not None and not req.alternative:
        raise HTTPException(422, 'alternative needs at least one parameter change.')
    result = network_robustness(req.horizon_days, req.parameters, req.alternative)
    return result | {'sentences': robustness_sentences(result)}


class SeedingRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    horizon_days: int = Field(default=180, ge=7, le=365)
    parameters: dict[str, float] = Field(default_factory=dict, description='Model parameters, e.g. trust_score, '
                                         'peer_effect, trusted_messenger_fit (raises each messenger\'s persuasion weight).')
    strategies: list[Literal['none', 'random', 'well_connected', 'bridges']] = Field(
        default_factory=lambda: list(SEEDING_STRATEGIES), description='Recruiting strategies to compare; at least two '
        'that recruit messengers. none is the no-messenger reference.')
    messenger_share: float = Field(default=0.02, gt=0, le=0.2, description='Share of households recruited as messengers.')


@router.post('/network/seeding')
def network_seeding_route(req: SeedingRequest):
    """Compare messenger recruiting strategies on every assumed network shape and say whether their ranking holds."""
    if len(set(req.strategies) - {'none'}) < 2:
        raise HTTPException(422, 'Compare at least two strategies that recruit messengers (random, well_connected, bridges).')
    result = seeding_comparison(req.horizon_days, {**req.parameters, 'network_messenger_share': req.messenger_share},
                                req.strategies)
    return result | {'sentences': seeding_sentences(result)}
