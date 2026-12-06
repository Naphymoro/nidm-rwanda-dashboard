"""Fixed wording for the 13-stage journey: what the app shows as written, so no assistant can reword it.

Live chat agents reworded these sentences in ways that changed their meaning ("adoption will reach", "the message
increases adoption slightly", "personal data removed"). The engine now owns the wording; the research assistant's
journey card and the ndim-mcp tools both show it unchanged, and the agents only explain around it.
"""
from .network_model import robustness_sentences, seeding_sentences

SATURATED = 0.9  # final adoption at or above this: the curve has little room left to show differences

LIMITS = {
    'intake': 'Records are stored as given; nothing has been scored yet.',
    'gate': 'The gate checks metadata and patterns only. It does not judge whether a record is true or representative.',
    'repository': 'Only accepted records reach any model. Decisions are frozen once encoding runs.',
    'encoding': 'Scores come from English keywords in each record: interpretations for review, not measurements of '
                'trust or barriers in a community.',
    'compartmental': 'Illustrative, uncalibrated curve computed from the keyword scores. Not a forecast.',
    'agents': 'Simulated households on an assumed network (villages of clustered neighbours), not real households or a '
              'measured network. The band shows chance across runs only; the network check compares assumed shapes, '
              'not real ones. Not a forecast.',
    'digital': 'Re-runs the hybrid model from the researcher\'s field observations. It is still uncalibrated: one '
               'observed level does not fit the model to reality, and time is in model days, not calendar days.',
    'bayes': 'The signal update treats the mean note score as observations whose weight falls when notes disagree; the '
             'cap of 12 per note is a tool convention and reader (coder) error is not included. An adoption curve is '
             'fitted only to an observed series the researcher supplied, and is reported as not fitted when the fit '
             'fails or misses the data.',
    'rl': 'The ranking is set by built-in constants (assumed lifts and costs), not by the evidence: the notes cannot '
          'change the order. No data estimated those constants. It is not advice on which action to take.',
    'regional': 'Averages of keyword scores per place. A place with one or two records says little about the place. '
                'The rule of thumb is a threshold rule, not a model result.',
    'graph': 'Links show that a place, a theme and a signal occur together in the records. They are not causal.',
    'inoculation': 'Message drafts need human review before any use with people. The before/during/after curves use a '
                   'fixed lift formula; they do not model message effects. The messenger comparison recruits simulated '
                   'households on assumed networks, with an assumed persuasion weight; it compares strategies inside the '
                   'model, not in any community, and is not advice on whom to recruit.',
    'policy': 'A draft for the research team\'s review: options for discussion, not recommendations. The evidence grade '
              'comes from the number of records, distinct places and encoder confidence only; it does not assess '
              'sampling, representativeness or coding accuracy, and no grade means the evidence is ready for policy.',
}

INTRO = ('**The journey, in six phases**\n\n'
         '1. Evidence: your field notes are stored as given, checked for metadata and personal data, and you accept or '
         'reject each one.\n'
         '2. Encode: an English keyword heuristic, or Claude if you chose it when the journey started, scores trust, '
         'barriers and themes.\n'
         '3. Model: illustrative, uncalibrated adoption curves from those scores.\n'
         '4. Twin: the model re-run from your own field observations, then a signal update and a ranking of actions under '
         'the tool\'s fixed assumptions.\n'
         '5. Strategy: place summaries, a map of which themes occur together, and message drafts for your review.\n'
         '6. Export: a policy draft of options for your team to discuss, not recommendations.\n\n'
         '**You decide at three points**\n\n'
         '- Accepting or rejecting each record (stage 3)\n'
         '- Giving your own field observations for the digital twin (stage 7)\n'
         '- Approving the policy export (stage 13)')

CLAUDE_ENCODING_LIMITS = ('Claude read the accepted notes that had research or synthetic permission and no personal-data '
                          'flag; the others keep keyword scores. Its scores are judgements with quoted evidence, not '
                          'measurements of trust or barriers in a community, and they can change from one run to the next. '
                          'Check the quotes and compare with the keyword scores before relying on them.')


def claude_read(journey_or_output):
    """How many notes Claude read at stage 4 (0 when the keyword encoder did all of them)."""
    output = journey_or_output
    if 'stages' in journey_or_output:
        output = (journey_or_output['stages'].get('encoding') or {}).get('output') or {}
    return (output.get('claude') or {}).get('read', 0)


MODEL_NAMES = {'compartmental': 'compartmental', 'agents': 'agent-based', 'agent_based': 'agent-based', 'hybrid': 'hybrid'}


def opening(journey):
    return (f'The journey has started with your question, exactly as you confirmed it: "{journey["question"]}" '
            f'The setting is {journey["country"]}.')


def final_adoption(trajectory):
    return round(trajectory[-1]['adoption'], 4) if trajectory else None


def curve_sentences(output):
    """The endpoint as the illustrative model's, never as a forecast, and saturation said out loud."""
    final, day = final_adoption(output['trajectory']), int(round(output['trajectory'][-1]['day']))
    name = MODEL_NAMES.get(output['model'], output['model'])
    sentences = [f'In the illustrative {name} model, adoption is {final} at model day {day} (uncalibrated).']
    if final >= SATURATED:
        sentences.append(f'Adoption ends at {final} of 1.0: the model has saturated, so this curve says little about '
                         'differences between settings.')
    return sentences


def curves_sentence(curves):
    """The one thing the before/during/after curves can support. Told not to read saturated curves as a small message
    effect, live agents still wrote "suggest marginal effects" and "increases slightly after the message"."""
    finals = {model: {phase: final_adoption(rows) for phase, rows in phases.items()} for model, phases in curves.items()}
    parts = [f"{phases['before']}, {phases['during']} and {phases['after']} ({MODEL_NAMES.get(model, model)})"
             for model, phases in finals.items()]
    sentence = ('In the illustrative models, final adoption before, during and after the message is '
                + ' and '.join(parts) + '. These gaps come from the tool\'s fixed lift formula, not from any model of how '
                'messages work, so they say nothing about what the messages would do.')
    saturated = [MODEL_NAMES.get(model, model) for model, phases in finals.items() if min(phases.values()) >= SATURATED]
    if saturated:
        sentence += f" The {' and '.join(saturated)} curves have also saturated (0.9 or more of 1.0)."
    return sentence


def stage_sentences(stage, output):
    """Sentences the app shows for a finished stage, word for word."""
    if stage == 'encoding' and claude_read(output):
        mean, claude = output['mean'], output['claude']
        return [f"Claude ({claude['model']}) read {claude['read']} of {len(output['encoded'])} accepted record(s); the rest kept "
                f"keyword scores. Mean trust {round(mean['trust'], 3)}, mean barrier {round(mean['barrier'], 3)}, mean "
                f"confidence {round(mean['confidence'], 3)}."]
    if stage == 'encoding':
        mean = output['mean']
        return [f"The keyword heuristic scored the accepted records: mean trust {round(mean['trust'], 3)}, mean barrier "
                f"{round(mean['barrier'], 3)}, mean confidence {round(mean['confidence'], 3)}."]
    if stage == 'agents':
        return curve_sentences(output) + robustness_sentences(output['robustness'])[:1]
    if stage in ('compartmental', 'digital'):
        return curve_sentences(output)
    if stage == 'bayes':
        return [output['signal_update_note'], fit_sentence(output)]
    if stage == 'rl':
        return [f"Under the tool's fixed assumed lifts and costs, the top-ranked action is {output['top_action'].replace('_', ' ')}. "
                'The order is set by built-in constants, not by the evidence.']
    if stage == 'regional':
        return [output['note']]
    if stage == 'graph':
        return [output['note']]
    if stage == 'inoculation':
        sentences = [curves_sentence(output['curves']), 'The message drafts need human review before any use with people.']
        if output.get('twin'):
            sentences += curve_sentences(output['twin'])
        if output.get('messenger_seeding'):  # setup, verdict, and the options-not-recommendations line
            seeding = seeding_sentences(output['messenger_seeding'])
            sentences += [seeding[0], seeding[1], seeding[-1]]
        return sentences
    if stage == 'policy':
        return ['This is a draft of options for the research team to discuss, not recommendations.']
    return []


def _num(value, digits=3):
    return round(value, digits) if isinstance(value, (int, float)) else value


def _places(journey):
    return {record['record_id']: record['admin_unit'] for record in journey['records']}


def _fastest_day(trajectory):
    steps = [(trajectory[i]['adoption'] - trajectory[i - 1]['adoption'], trajectory[i]['day']) for i in range(1, len(trajectory))]
    return int(round(max(steps)[1])) if steps else None


def _rules_sentence(last):
    """The evidence + rules band, so the evidence-only band is never read as the whole uncertainty."""
    if 'rules_lower' not in last:
        return 'It does not include doubt about the model\'s own rules, which are assumptions.'
    return (f"Letting the word-of-mouth and stop rates (hand-set rules) also be half to double their values gives an "
            f"evidence + rules band of {_num(last['rules_lower'])} to {_num(last['rules_upper'])} at the end; more notes "
            'narrow the evidence band but not this one.')


def fit_sentence(output):
    """Says 'fitted' only when the bayes stage actually fitted a curve."""
    fit = output.get('adoption_fit')
    if fit and fit.get('status') == 'fitted':
        text = (f"An adoption curve (Bass diffusion with discontinuance) was fitted to the {fit['points']} observed values you "
                f"supplied by least squares; residual RMSE {_num(fit['rmse'], 3)}.")
        if fit.get('assumptions'):
            text += ' Assumed: ' + '; '.join(fit['assumptions']) + '.'
        text += (' Its parameters are identifiable from these data.' if fit.get('identifiable') else
                 ' Its parameters are not all identifiable from these data: many parameter sets fit about as well, so read '
                 'the curve, not the parameter values.')
        return text + (' This curve is a separate, simpler model: it does not recalibrate the digital twin, whose rates '
                       'are still the tool\'s hand-set rules.')
    return output.get('adoption_fit_note') or 'No adoption curve was fitted.'


def _curve_story(output, intro):
    rows = output['trajectory']
    initial, final, day = round(rows[0]['adoption'], 4), final_adoption(rows), int(round(rows[-1]['day']))
    fastest = _fastest_day(rows)
    timing = 'at the start' if fastest is not None and fastest <= 5 else f'around model day {fastest}'
    text = (f'{intro} In this illustrative model, adoption starts at {initial} and is {final} at model day {day} '
            f'(0 means nobody, 1 means everyone); it grows fastest {timing}. Model days are not calibrated to calendar '
            'time.')
    if final >= SATURATED:
        text += (' Because it ends close to 1.0, the curve has run out of room: it cannot show differences between '
                 'settings, and a shorter time horizon would show more.')
    return text


def accepted_records(journey):
    """The records the researcher accepted (as journey.accepted, which this module cannot import)."""
    return [record for record in (journey or {}).get('records', []) if (record.get('review') or {}).get('decision') == 'accept']


def explanation(stage, output, journey):
    """Plain-language explanation of a finished stage, written by the engine from its own numbers.

    Small local models explained stages with numbers and effects no tool produced; these explanations are what the
    card shows instead, and what the assistant's corrections and fine-tuning examples are measured against."""
    outputs = {key: entry['output'] for key, entry in journey['stages'].items()}
    if stage == 'encoding' and claude_read(output):
        return claude_explanation(output, journey)
    if stage == 'encoding':
        places = _places(journey)
        rows = [(places.get(e['narrative_id'], 'a record'), e['trust_score'], e['adoption_barrier_score']) for e in output['encoded']]
        most_trust, most_barrier = max(rows, key=lambda r: r[1]), max(rows, key=lambda r: r[2])
        mean = output['mean']
        if most_trust[0] == most_barrier[0]:
            where = (f'Both trust and barrier words scored highest in {most_trust[0]} (trust {_num(most_trust[1])}, barrier '
                     f'{_num(most_barrier[2])})')
        else:
            where = (f'Trust words scored highest in {most_trust[0]} ({_num(most_trust[1])}) and barrier words highest in '
                     f'{most_barrier[0]} ({_num(most_barrier[2])})')
        themes = ', '.join(theme.replace('_', ' ') for theme in output['themes']) or 'none'
        text = (f"The English keyword heuristic read {len(rows)} accepted record(s). {where}, on a scale from 0 (none) to 1 "
                f"(strong). Across all records the average trust score is {_num(mean['trust'])}, barrier "
                f"{_num(mean['barrier'])}, with encoder confidence {_num(mean['confidence'])}. The themes found most often: "
                f'{themes}. These are counts of keywords in the text, not measurements of what people think.')
        if output.get('translated'):
            text += (f" For {output['translated']} of these record(s) the keywords were read in the English translation a "
                     'researcher checked, not in the original wording; sentiment was read in the original.')
        counts = (output.get('sentiment') or {}).get('counts')
        if counts:
            text += (f" Sentiment, read by a classifier trained on African-language tweets (it reads Kinyarwanda too): "
                     f"{counts['positive']} positive, {counts['neutral']} neutral, {counts['negative']} negative. It is a "
                     'reading for review, not a measurement of how people feel.')
        return text
    if stage == 'compartmental':
        text = _curve_story(output, 'The compartmental model treats everyone as one population moving between states: '
                                    'not yet persuaded, misinformed, truth-aligned, inoculated, and adopting.')
        last, notes = output['trajectory'][-1], len(accepted_records(journey))
        return text + (f" Its band runs from {_num(last['adoption_lower'])} to {_num(last['adoption_upper'])} at the end "
                       f"(10th to 90th percentile): how far the curve moves when trust and barrier vary as much as "
                       f"{notes} accepted note{'s' if notes != 1 else ''} allow (wider when the notes disagree). "
                       + _rules_sentence(last)) + (
                           ' Sensitivity analysis: ' + ' '.join(output['sensitivity']['sentences']) if output.get('sensitivity') else '')
    if stage == 'agents':
        net = output['assumptions']['network']
        text = _curve_story(output, f"The agent-based model simulates {net['households']} households on an assumed "
                                    f"network: {net['topology_meaning']}, with {_num(net['mean_ties'])} ties per household "
                                    'on average. Each day a household may adopt through media, through neighbours who '
                                    'already adopted' + (f", or through the abstract intervention lever (strength "
                                    f"{_num(net['intervention']['intervention_strength'])}, read as in the compartmental "
                                    'model)' if net.get('intervention', {}).get('intervention_strength') else '')
                                    + ', and may stop because of barriers.')
        last = output['trajectory'][-1]
        text += (f" Across {net['replicates']} runs with different chance events, final adoption ranges from "
                 f"{_num(last['adoption_lower'])} to {_num(last['adoption_upper'])} (10th to 90th percentile).")
        check = output['robustness']
        text += (f" The same scenario was re-run on {len(check['variants'])} assumed network shapes, this one included (clustered or "
                 'not, a few highly connected households or none, and whether one or two adopting neighbours are needed '
                 'to persuade a household). ' + ('Average adoption over the period barely changed between them, so this '
                 'level does not hinge on the network assumption.' if check['level_verdict'] == 'holds' else
                 f"Average adoption over the period was lowest with {check['lowest']} and highest with {check['highest']}, "
                 'so this level hinges on how people are actually connected, which the model does not know.'))
        if outputs.get('compartmental'):
            text += f" For comparison, the compartmental model ends at {final_adoption(outputs['compartmental']['trajectory'])}."
        return text
    if stage == 'digital':
        fb = output['feedback']
        return _curve_story(output, f"You reported an observed adoption of {fb['observed_adoption']}, a trust change of "
                                    f"{fb['trust_shift']} and a barrier change of {fb['barrier_shift']}. The digital twin "
                                    'restarted the model from your observed adoption and shifted the scores by your '
                                    'observations.') + ' ' + _rules_sentence(output['trajectory'][-1]) + (
                                    ' One observed level does not fit the model to reality.')
    if stage == 'bayes':
        trials = output.get('effective_trials') or {}
        text = (f"The signal update combined the tool's starting assumptions with the note scores, which counted as "
                f"{_num(trials.get('trust'), 1)} (trust) and {_num(trials.get('barrier'), 1)} (barrier) observations: fewer "
                f"when the notes disagree, at most 12 per note (a tool convention). Trust is now {_num(output['trust_mean'], 4)} "
                f"(SD {_num(output.get('trust_sd'), 3)}) and barrier {_num(output['barrier_mean'], 4)} (SD "
                f"{_num(output.get('barrier_sd'), 3)}); later stages use these values. The SDs cover note-to-note spread, "
                'not reader error.')
        return text + ' ' + fit_sentence(output)
    if stage == 'rl':
        ranking = '; '.join(f"{i}. {r['action'].replace('_', ' ')} ({_num(r['score'], 4)})" for i, r in enumerate(output['ranking'], 1))
        return (f"Under the tool's fixed assumed lifts and costs, the actions rank: {ranking}. Each score is "
                f"{output['formula']}, using trust {_num(output['trust_used'], 4)} and barrier {_num(output['barrier_used'], 4)}. "
                'The trust and barrier terms add the same amount to every action, so this order is set by built-in '
                'constants, not by your evidence: different notes would give the same order. No data estimated these '
                'lifts and costs; it is not advice on what to do.')
    if stage == 'regional':
        rows = '; '.join(f"{r['region']}: {r['count']} record(s), trust {r['trust']}, barrier {r['barrier']}, rule of thumb: "
                         f"{r['rule_of_thumb'].split(' (')[0]}" for r in output['rows'])
        return (f'Average keyword scores per place: {rows}. A place with one or two records says little about the place, '
                'and the rule of thumb is a threshold rule, not a model result.')
    if stage == 'graph':
        places = [n['label'] for n in output['nodes'] if n['kind'] == 'location']
        themes = [n['label'].replace('_', ' ') for n in output['nodes'] if n['kind'] == 'theme']
        signals = [n['label'] for n in output['nodes'] if n['kind'] == 'signal']
        return (f"The graph links {len(places)} place(s) ({', '.join(places)}) with {len(themes)} theme(s) "
                f"({', '.join(themes)}) and the signals {', '.join(signals)}, through {len(output['edges'])} link(s). A link "
                'means they occur together in the records; it says nothing about cause.')
    if stage == 'inoculation':
        titles = '; '.join(f"{d['type']}: {d['title']}" for d in output['drafts'])
        text = (f"Three message drafts for {output['audience'].replace('_', ' ')}, to be delivered by {output['messenger'].replace('_', ' ')}: "
                f'{titles}. They need your team\'s review before any use with people. ' + curves_sentence(output['curves']))
        seeding = output.get('messenger_seeding')
        if seeding:
            text += (f" The agent-based model was also re-run with a campaign that recruits {seeding['messengers']} of its "
                     f"{seeding['households']} simulated households as messengers: chosen at random, the households with the "
                     'most ties, or the households with the most ties to other villages (on networks without villages, '
                     'the most ties to households they share no neighbour with). Messengers use from the start and keep using; each one\'s adoption '
                     f"counts as {seeding['messenger_weight']} ordinary neighbours, from the trusted-messenger fit of "
                     f"{seeding['trusted_messenger_fit']} in the diagnosis (an assumption of the tool). "
                     + ' '.join(seeding_sentences(seeding)[1:]))
        return text
    if stage == 'policy':
        summary, grade = output['summary'], output['evidence_grade']
        warnings = ' '.join(grade.get('warnings') or [])
        return (f"The draft brings together {summary['accepted_records']} accepted and {summary['rejected_records']} rejected "
                f"record(s) from {grade.get('distinct_sites', '?')} place(s); evidence grade {grade['grade']} "
                f"({grade['readiness'].replace('_', ' ')}), which depends only on the number of records and places and on "
                f"encoder confidence. {warnings + ' ' if warnings else ''}The twin's final adoption is "
                f"{_num(summary['final_twin_adoption'], 4)} at the last model day ({summary['twin_model']} model, uncalibrated "
                f"time); and {summary['top_ranked_action_under_assumptions'].replace('_', ' ')} is the top-ranked action under "
                "the tool's built-in constants, not the evidence. It is a draft of options for your team to discuss, not "
                'recommendations.')
    return ''


DIFFERENCE = 0.15  # |Claude - keyword| trust or barrier at or above this: the note is named in the explanation
MAX_NAMED = 8  # notes named one by one before the rest are counted


def _gap(row, key):
    claude, keyword = (row.get('claude') or {}).get(key), (row.get('keyword') or {}).get(key)
    return round(abs(claude - keyword), 6) if isinstance(claude, (int, float)) and isinstance(keyword, (int, float)) else 0.0


def _held_sentence(held, places):
    """Which notes kept keyword scores, by place, grouped by the reason Claude did not read them."""
    by_reason = {}
    for row in held:
        by_reason.setdefault(row['reason'], []).append(places.get(row['record_id'], 'a record'))
    parts = '; '.join(f"{', '.join(where)} ({reason})" for reason, where in sorted(by_reason.items()))
    return f' {len(held)} record(s) kept their keyword scores: {parts}.'


def _differences(comparison, places):
    """Every note where Claude and the keyword method differ by DIFFERENCE or more on trust or barrier, with its place."""
    far = sorted((row for row in comparison if max(_gap(row, 'trust'), _gap(row, 'barrier')) >= DIFFERENCE),
                 key=lambda row: -(_gap(row, 'trust') + _gap(row, 'barrier')))
    if not far:
        return (f' On all {len(comparison)} note(s) Claude read, its trust and barrier scores are within {DIFFERENCE} of the '
                'keyword scores.')
    named = '; '.join(f"{places.get(row['record_id']) or row.get('admin_unit') or 'a record'} (trust {_num(row['claude']['trust'])} against "
                      f"{_num(row['keyword']['trust'])}, barrier {_num(row['claude']['barrier'])} against "
                      f"{_num(row['keyword']['barrier'])})" for row in far[:MAX_NAMED])
    more = f', and {len(far) - MAX_NAMED} more note(s)' if len(far) > MAX_NAMED else ''
    close = len(comparison) - len(far)
    return (f' Claude and the keyword method differ by {DIFFERENCE} or more on {len(far)} of the {len(comparison)} note(s) '
            f"Claude read (Claude's score first): {named}{more}." + (f' On the other {close} they are within {DIFFERENCE}.' if close else '')
            + ' Read those notes yourself to see which reading fits.')


def claude_explanation(output, journey):
    places, claude, mean = _places(journey), output['claude'], output['mean']
    text = (f"Claude ({claude['model']}) read {claude['read']} accepted record(s) and scored each for trust, barriers, "
            'themes and misinformation, quoting the words it relied on.' +
            (_held_sentence(claude['held'], places) if claude['held'] else '') +
            f" Across all records the average trust score is {_num(mean['trust'])}, barrier {_num(mean['barrier'])}, with "
            f"confidence {_num(mean['confidence'])}.")
    if claude['comparison']:
        text += _differences(claude['comparison'], places)
    if claude.get('quotes_removed'):
        text += (f" {claude['quotes_removed']} quote(s) Claude gave were not in the notes; they were removed and those records' "
                 'confidence lowered.')
    return text + ' These are judgements for your review, not measurements of what people think.'


def presentation(journey):
    """Everything the app shows as written: the intro, the opening and, per finished stage, its sentences and limits."""
    stages = {}
    for stage, entry in journey['stages'].items():
        computed = stage not in ('intake', 'gate', 'repository')
        stages[stage] = {'limits': LIMITS[stage],
                         'sentences': stage_sentences(stage, entry['output']) if computed else [],
                         'explanation': explanation(stage, entry['output'], journey) if computed else ''}
        if claude_read(journey):
            # Later stages read the encoded scores, which are now Claude's for the notes it read.
            if stage == 'encoding':
                stages[stage]['limits'] = CLAUDE_ENCODING_LIMITS
            else:
                stages[stage] = {key: _claude_words(value) for key, value in stages[stage].items()}
    return {'intro': INTRO, 'opening': opening(journey), 'stages': stages}


def _claude_words(value):
    if isinstance(value, list):
        return [_claude_words(item) for item in value]
    return value.replace('keyword scores', 'encoded scores').replace('keyword themes', 'encoded themes') if isinstance(value, str) else value
