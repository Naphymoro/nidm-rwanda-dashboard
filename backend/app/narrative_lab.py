"""Narrative lab, stage 1: the narratives a journey's participants tell, and the clusters of people who think alike.

Input is a narrative coding of the journey's accepted records: for each answer, the narrative it tells (statement, type,
direction toward or away from the change, a reusable label, an optional family that groups labels) and, optionally, its
arc (where the teller got it, their role in passing it on, the stage, mutation, onward spread, and a counter-seed: words
in the answer that undercut a narrative against the change, kept only when they are found word for word in the record).
The coding is uploaded by the researcher (a human coder, or Claude working from the written codebook) and kept in its own
file beside the journey; the journey itself is never changed. Without an upload, narratives are derived from the
encoding stage's themes and sentiment, and every output says so.

Clusters are of people (tellers = the records' source, e.g. one interview), not of labels: two tellers are close when
they tell the same narratives. Each cluster is described by what its members say, how much they trust and what holds
them back (the encoding stage's scores), where their stories came from, who they would listen to, and the counter-seeds
and turning points in their own words. Three graphs are drawn from the result: a cluster map, the narrative flow from
origin to pickup role, and a site x cluster heatmap. Everything here describes the coded data; it is not a sample estimate.
"""
import html
import math
from collections import Counter, defaultdict
from typing import Literal

import numpy as np
from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, Field

from . import engine_store as store
from . import journey as journey_module
from .claude_encoder import grounded

router = APIRouter(prefix='/engine', tags=['narrative lab'])

Direction = Literal['toward', 'away', 'mixed', 'neutral']
NarrativeType = Literal['personal_experience', 'hearsay', 'community_norm', 'evaluation', 'intention', 'no_narrative']
OriginSource = Literal['own_experience', 'witnessed', 'neighbour_friend', 'family', 'seller_trader', 'media_tv_radio',
                       'social_media', 'programme_government', 'community_group', 'people_say', 'unclear']
Pickup = Literal['originator', 'relay', 'believer', 'contester', 'converter']
ArcStage = Literal['origin', 'spread', 'amplification', 'contestation', 'resolution', 'settled_practice']
Mutation = Literal['generalisation', 'exaggeration', 'identity_attachment', 'moralisation', 'none']

HEARSAY = {'people_say', 'media_tv_radio', 'social_media'}
FIRST_HAND = {'own_experience', 'witnessed'}
MAX_K = 8
STABILITY_RUNS = 20
STABILITY_SHARE = 0.8
STABLE_ARI = 0.7

LIMITS = [
    'Clusters describe the coded answers of the people interviewed; they are not estimates for a wider population.',
    'One teller is one source (e.g. one interview); a source with several speakers counts once.',
    'Clusters depend on the coding and on the number of clusters; the stability score says how much they move when '
    'tellers are left out. Below 0.7, read clusters as tendencies, not groups.',
    'Narratives derived from encoding themes (when no coding was uploaded) are a weak stand-in for narrative coding.',
]


class Arc(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    origin_source: OriginSource = 'unclear'
    pickup: Pickup = 'originator'
    arc_stage: ArcStage = 'origin'
    mutation: Mutation = 'none'
    onward: Literal['yes', 'no', 'unclear'] = 'unclear'
    counter_seed: str = Field(default='', max_length=400)
    turning_point: str = Field(default='', max_length=400)
    confidence: float = Field(default=0.5, ge=0, le=1)


class Coding(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    record_id: str = Field(min_length=1, max_length=80)
    statement: str = Field(default='', max_length=600)
    type: NarrativeType
    direction: Direction = 'neutral'
    label: str = Field(default='', max_length=120)
    family: str | None = Field(default=None, max_length=120)
    confidence: float = Field(default=0.5, ge=0, le=1)
    arc: Arc | None = None


class CodingUpload(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    coder: str = Field(min_length=1, max_length=240, description='Who coded: a person, or "Claude (<model>) with codebook X".')
    codebook: str | None = Field(default=None, max_length=240)
    codings: list[Coding] = Field(min_length=1, max_length=5000)


# --- Storage --------------------------------------------------------------------------------------------------------

def coding_path(workspace, journey_id):
    return journey_module.path(workspace, journey_id).with_suffix('.narratives.json')


def load_coding(workspace, journey_id):
    """The uploaded coding, or None."""
    import json
    try:
        return json.loads(coding_path(workspace, journey_id).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return None
    except (ValueError, OSError):
        raise HTTPException(500, 'The narrative coding file could not be read')


def record_texts(record):
    return [record.get('text'), record.get('translation_en')]


def save_coding(journey, upload: CodingUpload):
    kept = {record['record_id']: record for record in journey_module.accepted(journey)}
    ids = [c.record_id for c in upload.codings]
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    unknown = sorted(set(ids) - set(kept))
    if duplicates or unknown:
        raise HTTPException(422, {'message': 'Every coding must name a different accepted record of this journey.',
                                  'duplicates': duplicates[:20], 'not_accepted_records': unknown[:20]})
    rows, removed = [], []
    for coding in upload.codings:
        row = coding.model_dump()
        arc = row.get('arc')
        if arc and arc['counter_seed'] and not grounded(arc['counter_seed'], *record_texts(kept[coding.record_id])):
            removed.append({'record_id': coding.record_id, 'counter_seed': arc['counter_seed']})
            arc['counter_seed'] = ''
        if row['type'] != 'no_narrative' and not (row['label'] or row['statement']):
            raise HTTPException(422, f'Record {coding.record_id}: a narrative needs a label or a statement.')
        rows.append(row)
    saved = {'journey_id': journey['journey_id'], 'coder': upload.coder, 'codebook': upload.codebook,
             'saved_at': store.now(), 'codings': rows, 'counter_seeds_removed': removed}
    store.atomic_write(coding_path(journey['workspace_id'], journey['journey_id']), saved)
    return saved


# --- Narratives: uploaded, or derived from the encoding stage --------------------------------------------------------

def encoding_index(journey):
    encoding = journey_module.output(journey, 'encoding') or {}
    encoded = {e['narrative_id']: e for e in encoding.get('encoded', [])}
    diagnoses = {d['narrative_id']: d for d in encoding.get('diagnoses', [])}
    return encoded, diagnoses


def derived_codings(journey):
    """A stand-in when no coding was uploaded: one 'narrative' per record from its top theme and sentiment."""
    encoded, _ = encoding_index(journey)
    rows = []
    for record in journey_module.accepted(journey):
        item = encoded.get(record['record_id'])
        if not item:
            continue
        sentiment = item.get('sentiment') or 0.0
        theme = (item.get('themes') or ['general'])[0]
        rows.append({'record_id': record['record_id'], 'statement': '', 'type': 'evaluation',
                     'direction': 'toward' if sentiment > 0.1 else 'away' if sentiment < -0.1 else 'neutral',
                     'label': theme, 'family': theme, 'confidence': float(item.get('confidence') or 0.3), 'arc': None})
    return rows


def narratives(journey):
    """(codings, source): the uploaded coding when there is one, else the derived stand-in."""
    saved = load_coding(journey['workspace_id'], journey['journey_id'])
    if saved:
        return saved['codings'], {'source': 'uploaded_coding', 'coder': saved['coder'], 'codebook': saved.get('codebook'),
                                  'saved_at': saved['saved_at']}
    rows = derived_codings(journey)
    if not rows:
        raise HTTPException(409, 'No narratives: upload a narrative coding, or run the encoding stage first.')
    return rows, {'source': 'derived_from_encoding',
                  'note': 'No narrative coding was uploaded: each record\'s top encoding theme stands in for its narrative.'}


def family_of(row):
    return row.get('family') or row.get('label') or 'unlabelled'


def direction_of(rows):
    """A narrative's overall direction from its tellings: 'mixed' tellings count half, neutral ones not at all."""
    counts = Counter(r['direction'] for r in rows)
    scores = {'toward': counts['toward'], 'away': counts['away'], 'mixed': counts['mixed'] / 2}
    best = max(scores.values())
    if best == 0:
        return 'neutral'
    leaders = [d for d, v in scores.items() if v == best]
    return leaders[0] if len(leaders) == 1 else 'mixed'


# --- Clusters -------------------------------------------------------------------------------------------------------

def _kmeans(X, k, seed):
    from sklearn.cluster import KMeans
    return KMeans(n_clusters=k, n_init=10, random_state=seed).fit_predict(X)


def choose_k(X, k=None, seed=0):
    """The number of clusters with the best cosine silhouette (2 to 8), or the k asked for."""
    from sklearn.metrics import silhouette_score
    n = len(X)
    if n < 4:
        return 1, np.zeros(n, dtype=int), None, []
    distinct = len(np.unique(np.round(X, 6), axis=0))  # identical profiles cannot be split
    if k:
        k = max(1, min(int(k), n - 1, distinct))
        labels = _kmeans(X, k, seed) if k > 1 else np.zeros(n, dtype=int)
        score = float(silhouette_score(X, labels, metric='cosine')) if 1 < k < n and len(set(labels)) > 1 else None
        return k, labels, score, []
    tried = []
    for candidate in range(2, min(MAX_K, n - 1, distinct) + 1):
        labels = _kmeans(X, candidate, seed)
        if len(set(labels)) < 2:
            continue
        tried.append((float(silhouette_score(X, labels, metric='cosine')), candidate, labels))
    if not tried:
        return 1, np.zeros(n, dtype=int), None, []
    best = max(tried, key=lambda t: (round(t[0], 3), -t[1]))
    return best[1], best[2], best[0], [{'k': c, 'silhouette': round(s, 3)} for s, c, _ in tried]


def stability(X, labels, k, seed=0):
    """Mean adjusted Rand index between the clusters and re-clusterings of 80% subsamples (1 = identical)."""
    from sklearn.metrics import adjusted_rand_score
    n = len(X)
    if k < 2 or n < 5:
        return None
    rng = np.random.default_rng(seed)
    scores = []
    for run in range(STABILITY_RUNS):
        idx = np.sort(rng.choice(n, size=max(k + 1, int(round(STABILITY_SHARE * n))), replace=False))
        sub = _kmeans(X[idx], k, seed + run + 1)
        scores.append(adjusted_rand_score(labels[idx], sub))
    return round(float(np.mean(scores)), 3)


def layout(X):
    """2-D positions of the tellers (first two principal components), scaled to [-1, 1]."""
    n = len(X)
    if n == 0:
        return np.zeros((0, 2))
    if X.shape[1] < 2 or n < 3:
        pos = np.zeros((n, 2))
    else:
        from sklearn.decomposition import PCA
        pos = PCA(n_components=2, random_state=0).fit_transform(X)
    # A small fixed spiral keeps tellers with identical profiles from hiding each other.
    pos = pos + np.array([[0.02 * math.cos(i * 2.4), 0.02 * math.sin(i * 2.4)] for i in range(n)])
    span = np.abs(pos).max(axis=0)
    span[span == 0] = 1
    return pos / span


def _mean(values):
    values = [v for v in values if v is not None]
    return round(sum(values) / len(values), 3) if values else None


def stance_of(directions):
    toward, away = directions.get('toward', 0), directions.get('away', 0)
    if toward >= 2 * max(away, 1) or (toward and not away):
        return 'leans toward the change'
    if away >= 2 * max(toward, 1) or (away and not toward):
        return 'leans away from the change'
    return 'divided' if toward or away else 'no stance'


def clusters(journey, k=None, seed=0):
    """People clustered by the narratives they tell, with a profile per cluster and the data for the three graphs."""
    codings, source = narratives(journey)
    records = {r['record_id']: r for r in journey_module.accepted(journey)}
    encoded, diagnoses = encoding_index(journey)
    told = [c for c in codings if c['type'] != 'no_narrative' and c['record_id'] in records]
    if not told:
        raise HTTPException(409, 'The coding holds no narratives for accepted records.')
    teller_of = {}
    for c in told:
        teller_of[c['record_id']] = records[c['record_id']].get('source_name') or c['record_id']
    sources = sorted(set(teller_of.values()))
    alias = {name: f'T{i + 1:02d}' for i, name in enumerate(sources)}  # pseudonyms: source names can be personal
    families = sorted({family_of(c) for c in told})
    t_index, f_index = {s: i for i, s in enumerate(sources)}, {f: i for i, f in enumerate(families)}
    X = np.zeros((len(sources), len(families)))
    for c in told:
        X[t_index[teller_of[c['record_id']]], f_index[family_of(c)]] += max(0.1, float(c.get('confidence') or 0.5))
    norms = np.linalg.norm(X, axis=1, keepdims=True)
    Xn = X / np.where(norms == 0, 1, norms)
    k_used, labels, silhouette, tried = choose_k(Xn, k, seed)
    # k-means can leave a cluster empty when tellers have identical profiles: number the clusters that exist.
    order = {old: new for new, old in enumerate(sorted(set(int(v) for v in labels)))}
    labels = np.array([order[int(v)] for v in labels])
    k_used = len(order)
    stable = stability(Xn, labels, k_used, seed)
    pos = layout(Xn)

    site_of = {s: Counter() for s in sources}
    for c in told:
        site_of[teller_of[c['record_id']]][records[c['record_id']].get('admin_unit') or 'unknown'] += 1
    main_site = {s: site_of[s].most_common(1)[0][0] for s in sources}
    overall_share = {f: float((X[:, f_index[f]] > 0).mean()) for f in families}
    by_teller = defaultdict(list)
    for c in told:
        by_teller[teller_of[c['record_id']]].append(c)

    profiles = []
    for cid in range(k_used):
        members = [s for s in sources if labels[t_index[s]] == cid]
        rows = [c for s in members for c in by_teller[s]]
        ids = [c['record_id'] for c in rows]
        share = {f: sum(1 for s in members if X[t_index[s], f_index[f]] > 0) / len(members) for f in families}
        fam_rows = sorted(({'family': f, 'tellers_share': round(share[f], 3),
                            'lift': round(share[f] / overall_share[f], 2) if overall_share[f] else None,
                            'direction': direction_of([c for c in rows if family_of(c) == f])}
                           for f in families if share[f] > 0), key=lambda r: (-r['tellers_share'], -(r['lift'] or 0)))
        distinctive = sorted([r for r in fam_rows if r['tellers_share'] >= 0.3] or fam_rows[:1],
                             key=lambda r: -(r['tellers_share'] * (r['lift'] or 1)))
        directions = Counter(c['direction'] for c in rows)
        arcs = [c['arc'] for c in rows if c.get('arc')]
        name_families = [r['family'] for r in distinctive[:2]]
        profiles.append({
            'cluster_id': f'C{cid + 1}',
            'name': ' and '.join(f'"{f}"' for f in name_families) + ' tellers',
            'stance': stance_of(directions),
            'tellers': len(members), 'narratives': len(rows),
            'sites': dict(Counter(main_site[s] for s in members).most_common()),
            'top_narratives': fam_rows[:6],
            'directions': dict(directions),
            'trust_mean': _mean([(encoded.get(i) or {}).get('trust_score') for i in ids]),
            'barrier_mean': _mean([(encoded.get(i) or {}).get('adoption_barrier_score') for i in ids]),
            'origin_mix': dict(Counter(a['origin_source'] for a in arcs).most_common()) if arcs else None,
            'hearsay_share': round(sum(a['origin_source'] in HEARSAY for a in arcs) / len(arcs), 3) if arcs else None,
            'first_hand_share': round(sum(a['origin_source'] in FIRST_HAND for a in arcs) / len(arcs), 3) if arcs else None,
            'pickup_roles': dict(Counter(a['pickup'] for a in arcs).most_common()) if arcs else None,
            'messengers': [m for m, _ in Counter((diagnoses.get(i) or {}).get('trusted_messenger') for i in ids
                                                 if (diagnoses.get(i) or {}).get('trusted_messenger')).most_common(5)],
            'counter_seeds': [{'record_id': c['record_id'], 'family': family_of(c), 'text': c['arc']['counter_seed']}
                              for c in rows if c.get('arc') and c['arc']['counter_seed']][:12],
            'turning_points': [{'record_id': c['record_id'], 'text': c['arc']['turning_point']}
                               for c in rows if c.get('arc') and c['arc']['turning_point']][:8],
            'members': [alias[s] for s in members],
        })

    totals = X.sum(axis=0)
    hubs = []
    for f in families:
        w = Xn[:, f_index[f]] ** 2  # squared share of the teller's profile: a hub sits where the narrative is central
        if w.sum() <= 0:
            continue
        hubs.append({'family': f, 'weight': round(float(totals[f_index[f]]), 3),
                     'direction': direction_of([c for c in told if family_of(c) == f]),
                     'x': round(float((pos[:, 0] * w).sum() / w.sum()), 4), 'y': round(float((pos[:, 1] * w).sum() / w.sum()), 4)})
    points = [{'teller': alias[s], 'cluster_id': f'C{labels[t_index[s]] + 1}', 'site': main_site[s],
               'x': round(float(pos[t_index[s], 0]), 4), 'y': round(float(pos[t_index[s], 1]), 4),
               'narratives': len(by_teller[s])} for s in sources]
    flow = {'origin_to_narrative': Counter(), 'narrative_to_pickup': Counter()}
    for c in told:
        if c.get('arc'):
            flow['origin_to_narrative'][(c['arc']['origin_source'], family_of(c))] += 1
            flow['narrative_to_pickup'][(family_of(c), c['arc']['pickup'])] += 1
    heat = Counter((p['site'], p['cluster_id']) for p in points)
    sites = sorted({p['site'] for p in points})
    return {
        'journey_id': journey['journey_id'], 'narratives_from': source, 'hypothetical': False,
        'method': {'unit': 'teller (a record\'s source, e.g. one interview), pseudonymised as T01, T02, ...',
                   'features': 'per teller, the narratives (families) told, weighted by coder confidence, scaled to unit length',
                   'algorithm': 'k-means on the teller profiles; k chosen by cosine silhouette (2 to 8) unless given',
                   'stability': f'mean adjusted Rand index over {STABILITY_RUNS} re-clusterings of {int(STABILITY_SHARE * 100)}% subsamples',
                   'layout': 'first two principal components of the teller profiles; a narrative hub sits at the weighted mean of its tellers'},
        'k': k_used, 'silhouette': round(silhouette, 3) if silhouette is not None else None, 'k_tried': tried,
        'stability_ari': stable,
        'stability_note': (None if stable is None else 'stable' if stable >= STABLE_ARI else
                           f'unstable (below {STABLE_ARI}): read the clusters as tendencies, not groups'),
        'tellers': len(sources), 'narratives': len(told), 'families': len(families),
        'clusters': profiles,
        'graphs': {'map': {'points': points, 'hubs': sorted(hubs, key=lambda h: -h['weight'])},
                   'flow': {key: [{'from': a, 'to': b, 'count': n} for (a, b), n in sorted(counts.items(), key=lambda t: -t[1])]
                            for key, counts in flow.items()},
                   'heatmap': {'sites': sites, 'clusters': [p['cluster_id'] for p in profiles],
                               'cells': [{'site': s, 'cluster_id': c, 'tellers': heat[(s, c)]}
                                         for s in sites for c in [p['cluster_id'] for p in profiles]]}},
        'limits': LIMITS,
    }


# --- Graphs (server-drawn SVG) ---------------------------------------------------------------------------------------

PALETTE = ['#2f6db3', '#c0582b', '#3c8c5a', '#8a5bb5', '#b38a1e', '#2a8f97', '#b0476f', '#6b6b6b']
DIRECTION_COLOUR = {'toward': '#3c8c5a', 'away': '#b8432f', 'mixed': '#7a7a7a', 'neutral': '#9a9a9a'}


def _e(text):
    return html.escape(str(text), quote=True)


def svg_map(result, width=760):
    points, hubs = result['graphs']['map']['points'], result['graphs']['map']['hubs']
    colour = {p['cluster_id']: PALETTE[i % len(PALETTE)] for i, p in enumerate(result['clusters'])}
    legend_rows = len(result['clusters'])
    pad, top, plot_h = 60, 70, 400
    height = top + plot_h + 30 + 18 * legend_rows
    sx = lambda v: pad + (v + 1) / 2 * (width - 2 * pad - 120)
    sy = lambda v: top + (1 - (v + 1) / 2) * plot_h
    parts = [f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="Cluster map of tellers" font-family="sans-serif" font-size="12">',
             '<text x="0" y="22" font-size="16" fill="#222">Who thinks alike: tellers grouped by the narratives they tell</text>',
             '<text x="0" y="42" fill="#666">Each dot is one teller, coloured by cluster; diamonds are narratives, placed among the tellers for whom they are central</text>']
    for p in points:
        parts.append(f'<circle cx="{sx(p["x"]):.1f}" cy="{sy(p["y"]):.1f}" r="6" fill="{colour[p["cluster_id"]]}" fill-opacity="0.75">'
                     f'<title>{_e(p["teller"])} ({_e(p["cluster_id"])}, {_e(p["site"])}): {p["narratives"]} narratives</title></circle>')
    for p in result['clusters']:  # cluster id at the centre of its tellers
        mine = [q for q in points if q['cluster_id'] == p['cluster_id']]
        cx, cy = sum(sx(q['x']) for q in mine) / len(mine), sum(sy(q['y']) for q in mine) / len(mine)
        parts.append(f'<text x="{cx:.1f}" y="{cy - 12:.1f}" text-anchor="middle" font-weight="bold" font-size="14" fill="{colour[p["cluster_id"]]}" '
                     f'stroke="#fff" stroke-width="4" paint-order="stroke">{_e(p["cluster_id"])}</text>')
    placed = []
    for h in hubs[:10]:
        x, y = sx(h['x']), sy(h['y'])
        while any(abs(y - py) < 15 and abs(x - px) < 200 for px, py in placed):
            y += 15
        placed.append((x, y))
        name = h['family'] if len(h['family']) <= 34 else h['family'][:32] + '…'
        parts.append(f'<rect x="{x - 4:.1f}" y="{y - 4:.1f}" width="8" height="8" fill="{DIRECTION_COLOUR.get(h["direction"], "#777")}" transform="rotate(45 {x:.1f} {y:.1f})"/>'
                     f'<text x="{x + 8:.1f}" y="{y + 4:.1f}" fill="#222" font-size="11" stroke="#fff" stroke-width="3" paint-order="stroke">'
                     f'{_e(name)}<title>{_e(h["family"])}</title></text>')
    for i, p in enumerate(result['clusters']):
        y = top + plot_h + 30 + 18 * i
        label = f'{p["cluster_id"]} ({p["tellers"]} tellers, {p["stance"]}): {p["name"]}'
        parts.append(f'<circle cx="6" cy="{y - 4}" r="5" fill="{colour[p["cluster_id"]]}"/>'
                     f'<text x="16" y="{y}" fill="#444">{_e(label if len(label) <= 118 else label[:116] + "…")}</text>')
    parts.append('</svg>')
    return ''.join(parts)


def svg_flow(result, width=760):
    flow = result['graphs']['flow']
    left, right = flow['origin_to_narrative'], flow['narrative_to_pickup']
    if not left:
        return '<p>No arc coding: the narrative flow needs origin and pickup roles.</p>'
    cols = [Counter(), Counter(), Counter()]
    for row in left:
        cols[0][row['from']] += row['count']
        cols[1][row['to']] += row['count']
    for row in right:
        cols[2][row['to']] += row['count']
    total = sum(cols[1].values())
    top, gap, usable = 70, 6, 460
    scale = (usable - gap * max(len(c) for c in cols)) / total
    xs, node_w = [150, 400, 640], 12
    pos = []
    for col in cols:
        y, at = top, {}
        for name, n in col.most_common():
            at[name] = [y, y]  # [next outgoing offset, next incoming offset]
            y += n * scale + gap
        pos.append(at)
    height = top + usable + 30
    parts = [f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="Narrative flow" font-family="sans-serif" font-size="11">',
             '<text x="0" y="22" font-size="16" fill="#222">Where narratives come from, and who picks them up</text>',
             '<text x="0" y="42" fill="#666">Left: where the teller got it. Middle: the narrative. Right: the teller\'s role. Width: number of tellings</text>']
    families_dir = {h['family']: h['direction'] for h in result['graphs']['map']['hubs']}

    def band(x0, y0, x1, y1, w, colour, tip):
        mid = (x0 + x1) / 2
        return (f'<path d="M{x0},{y0 + w / 2:.1f} C{mid},{y0 + w / 2:.1f} {mid},{y1 + w / 2:.1f} {x1},{y1 + w / 2:.1f}" '
                f'stroke="{colour}" stroke-opacity="0.35" stroke-width="{max(w, 0.8):.1f}" fill="none"><title>{_e(tip)}</title></path>')
    for rows, a, b in ((left, 0, 1), (right, 1, 2)):
        for row in rows:
            w = row['count'] * scale
            fam = row['to'] if a == 0 else row['from']
            colour = '#2f6db3' if a == 0 and row['from'] in HEARSAY else DIRECTION_COLOUR.get(families_dir.get(fam), '#888')
            y0 = pos[a][row['from']][0]
            y1 = pos[b][row['to']][1]
            pos[a][row['from']][0] += w
            pos[b][row['to']][1] += w
            parts.append(band(xs[a] + node_w, y0, xs[b], y1, w, colour, f'{row["from"]} → {row["to"]}: {row["count"]}'))
    for ci, col in enumerate(cols):
        y, last_label = top, -1e9
        for name, n in col.most_common():
            h = n * scale
            parts.append(f'<rect x="{xs[ci]}" y="{y:.1f}" width="{node_w}" height="{max(h, 1):.1f}" fill="#555"/>')
            anchor, tx = ('end', xs[ci] - 4) if ci == 0 else ('start', xs[ci] + node_w + 4)
            ty = max(y + h / 2 + 4, last_label + 12)  # keep labels in a column apart
            last_label = ty
            text = name.replace('_', ' ')
            text = text if ci != 1 or len(text) <= 30 else text[:28] + '…'
            parts.append(f'<text x="{tx}" y="{ty:.1f}" text-anchor="{anchor}" fill="#222" stroke="#fff" stroke-width="3" '
                         f'paint-order="stroke">{_e(text)} ({n})<title>{_e(name)}</title></text>')
            y += h + gap
    parts.append(f'<text x="0" y="{height - 6}" fill="#666">Blue bands: from "people say", TV or social media. '
                 'Green: narratives toward the change; red: away; grey: mixed or neutral.</text></svg>')
    return ''.join(parts)


def svg_heatmap(result, width=760):
    heat = result['graphs']['heatmap']
    sites, cids = heat['sites'], heat['clusters']
    cells = {(c['site'], c['cluster_id']): c['tellers'] for c in heat['cells']}
    peak = max(cells.values() or [1]) or 1
    left, top, cw, rh = 200, 80, min(90, (width - 220) / max(1, len(cids))), 28
    height = top + rh * len(sites) + 30
    names = {p['cluster_id']: p['name'] for p in result['clusters']}
    parts = [f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="Sites by cluster" font-family="sans-serif" font-size="12">',
             '<text x="0" y="22" font-size="16" fill="#222">Which clusters live where</text>',
             '<text x="0" y="42" fill="#666">Tellers per site and cluster (a teller is placed at the site of most of their answers)</text>']
    for j, cid in enumerate(cids):
        parts.append(f'<text x="{left + j * cw + cw / 2:.1f}" y="{top - 10}" text-anchor="middle" fill="#444">{_e(cid)}'
                     f'<title>{_e(names.get(cid, cid))}</title></text>')
    for i, site in enumerate(sites):
        parts.append(f'<text x="{left - 8}" y="{top + i * rh + rh / 2 + 4}" text-anchor="end" fill="#222">{_e(site)}</text>')
        for j, cid in enumerate(cids):
            n = cells.get((site, cid), 0)
            parts.append(f'<rect x="{left + j * cw + 2:.1f}" y="{top + i * rh + 2}" width="{cw - 4:.1f}" height="{rh - 4}" rx="3" '
                         f'fill="#2f6db3" fill-opacity="{0.04 if n == 0 else 0.12 + 0.6 * n / peak:.2f}">'
                         f'<title>{_e(site)}, {_e(cid)}: {n} tellers</title></rect>')
            if n:
                parts.append(f'<text x="{left + j * cw + cw / 2:.1f}" y="{top + i * rh + rh / 2 + 4}" text-anchor="middle" fill="#222">{n}</text>')
    parts.append('</svg>')
    return ''.join(parts)


def graphs_page(result):
    rows = ''.join(
        f'<tr><td>{_e(p["cluster_id"])}</td><td>{_e(p["name"])}</td><td>{_e(p["stance"])}</td><td>{p["tellers"]}</td>'
        f'<td>{_e(p["trust_mean"])}</td><td>{_e(p["barrier_mean"])}</td><td>{_e(p["hearsay_share"])}</td>'
        f'<td>{_e(", ".join(p["messengers"][:2]))}</td></tr>' for p in result['clusters'])
    stab = result['stability_ari']
    source = result['narratives_from']['source'].replace('_', ' ')
    return f'''<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>NDIM narrative clusters</title>
<style>body{{font-family:sans-serif;max-width:800px;margin:24px auto;color:#222;padding:0 12px}} svg{{width:100%;height:auto;margin:18px 0}}
table{{border-collapse:collapse;font-size:13px}} td,th{{border-bottom:1px solid #ddd;padding:4px 8px;text-align:left}} .note{{color:#666;font-size:13px}}</style>
</head><body><h1>Narrative clusters</h1>
<p class="note">{result["tellers"]} tellers, {result["narratives"]} narratives in {result["families"]} groups; narratives from: {_e(source)}.
{result["k"]} clusters; silhouette {_e(result["silhouette"])}; stability {_e(stab)}{" (" + _e(result["stability_note"]) + ")" if result["stability_note"] else ""}.</p>
{svg_map(result)}{svg_flow(result)}{svg_heatmap(result)}
<table><tr><th>Cluster</th><th>Name</th><th>Stance</th><th>Tellers</th><th>Trust</th><th>Barrier</th><th>Hearsay share</th><th>Messengers</th></tr>{rows}</table>
<p class="note">{"<br>".join(_e(l) for l in result["limits"])}</p></body></html>'''


# --- Routes ---------------------------------------------------------------------------------------------------------

BASE = '/workspaces/{workspace}/journeys/{journey_id}/narratives'


@router.put(BASE + '/coding')
def put_coding(workspace: str, journey_id: str, upload: CodingUpload):
    journey = journey_module.load(workspace, journey_id)
    saved = save_coding(journey, upload)
    told = [c for c in saved['codings'] if c['type'] != 'no_narrative']
    return {'journey_id': journey_id, 'saved_at': saved['saved_at'], 'codings': len(saved['codings']), 'narratives': len(told),
            'with_arc': sum(bool(c.get('arc')) for c in told), 'counter_seeds_removed': saved['counter_seeds_removed'],
            'note': 'Counter-seeds not found word for word in their record were removed.' if saved['counter_seeds_removed'] else None}


@router.get(BASE + '/coding')
def get_coding(workspace: str, journey_id: str):
    journey_module.load(workspace, journey_id)
    saved = load_coding(workspace, journey_id)
    if not saved:
        raise HTTPException(404, 'No narrative coding uploaded for this journey')
    return saved


@router.get(BASE + '/clusters')
def get_clusters(workspace: str, journey_id: str, k: int | None = None, seed: int = 0):
    if k is not None and not 1 <= k <= MAX_K:
        raise HTTPException(422, f'k must be between 1 and {MAX_K}')
    return clusters(journey_module.load(workspace, journey_id), k, seed)


@router.get(BASE + '/graphs', response_class=HTMLResponse)
def get_graphs(workspace: str, journey_id: str, k: int | None = None, seed: int = 0):
    return HTMLResponse(graphs_page(get_clusters(workspace, journey_id, k, seed)))
