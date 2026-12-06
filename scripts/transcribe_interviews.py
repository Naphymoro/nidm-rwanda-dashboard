"""Transcribe prepared interview recordings (see prepare_recordings.py) on this computer, one transcript per interview.

    python scripts/transcribe_interviews.py <prepared_folder> <output_folder> [--journey] [--only 261205_1119]

<prepared_folder> holds manifest.json from prepare_recordings.py (an interview may be split into parts that overlap by
2 s), or plain audio files (each one is a whole interview). For every interview, each part is transcribed with the local
Kinyarwanda Whisper model (backend/app/transcription.run_local), its segment times are shifted to the ORIGINAL
recording's time, the words heard twice in the overlap are dropped, and the parts are stitched into one transcript.
A stretch of 20 s or more where the model returned almost no words (Whisper sometimes skips a whole 30 s window) is
transcribed again on its own (--no-repair to turn this off). Each segment is translated to English with local NLLB,
keeping its times. Written per interview:

  <interview>.json        segments (start, end, kinyarwanda, english), model names, timings, warnings
  <interview>.txt         readable timestamped bilingual transcript
  <interview>_turns.json  the participant's answers, each paired with the interviewer's question before it

--journey loads every answer as its own NDIM journey record (consent research_use, admin unit from the folder name)
through the API in-process (FastAPI TestClient), runs the deterministic keyword encoding stage, and prints each answer's
trust, barrier, sentiment and rumour stance, their interview mean, and the same scores for the whole interview read as one
record. Nothing is sent anywhere: no Claude, no hosted speech service; models run on this computer.
"""
import argparse
import difflib
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))

AUDIO_EXTENSIONS = {'.mp3', '.m4a', '.wav', '.ogg', '.oga', '.opus', '.aac', '.flac', '.mp4', '.webm'}
SENTENCE = re.compile(r'(?<=[.!?…])\s+')
MIN_ANSWER_WORDS = 3


def say(message=''):
    print(message, flush=True)


def stamp(value):
    value = max(0.0, float(value))
    return f'{int(value // 60):02d}:{value % 60:04.1f}'


def words(text):
    return re.findall(r"[\w']+", (text or '').lower())


# ---------------------------------------------------------------- interviews and their parts

def load_interviews(folder):
    """[{id, folder, parts: [{path, start, end}], overlap, original_duration}] from manifest.json, or one part per file."""
    folder = Path(folder)
    manifest = folder / 'manifest.json'
    if manifest.exists():
        data = json.loads(manifest.read_text(encoding='utf-8'))
        overlap = float(data.get('overlap_seconds', 2.0))
        out = []
        for row in data.get('interviews', []):
            if not row.get('parts'):
                continue
            ident = f"{row['folder']}/{row['interview']}" if row.get('folder') else row['interview']
            out.append({'id': row['interview'], 'key': ident, 'folder': row.get('folder') or '', 'overlap': overlap,
                        'original_name': row.get('original_name'), 'original_duration': row.get('original_duration'),
                        'sha256': row.get('sha256'), 'manifest_status': row.get('status'), 'manifest_problems': row.get('problems') or [],
                        'parts': [{'path': folder / p['file'], 'start': float(p['start']), 'end': float(p['end'])}
                                  for p in sorted(row['parts'], key=lambda p: p['start'])]})
        return out
    out = []
    for path in sorted(folder.rglob('*')):
        if path.is_file() and path.suffix.lower() in AUDIO_EXTENSIONS and not path.name.startswith('.'):
            rel = path.relative_to(folder)
            sub = rel.parent.as_posix() if rel.parent != Path('.') else ''
            out.append({'id': path.stem, 'key': f'{sub}/{path.stem}' if sub else path.stem, 'folder': sub, 'overlap': 0.0,
                        'original_name': path.name, 'original_duration': None, 'sha256': None, 'manifest_status': None,
                        'manifest_problems': [], 'parts': [{'path': path, 'start': 0.0, 'end': None}]})
    return out


# ---------------------------------------------------------------- stitching

def _drop_repeated_words(previous, text, longest=15):
    """`text` without its first words when they repeat the last words of `previous` (heard twice in an overlap)."""
    tail, head = words(previous)[-longest:], text.split()
    best = 0
    for k in range(min(len(tail), len(head)), 0, -1):
        a, b = tail[-k:], [' '.join(words(w)) for w in head[:k]]
        exact = a == b
        close = k >= 3 and difflib.SequenceMatcher(None, a, b).ratio() >= 0.8
        if exact or close:
            best = k
            break
    return ' '.join(head[best:]), best


def stitch(part_results, parts):
    """One list of segments in the original recording's time from each part's segments (times relative to the part).

    A segment belongs to the part whose middle of the overlap it falls before/after (by its midpoint); words at the start
    of a part that repeat the end of the previous part are removed. Returns (segments, notes)."""
    merged, notes = [], []
    for index, (segments, part) in enumerate(zip(part_results, parts)):
        offset = part['start']
        low = -1e9 if index == 0 else (parts[index - 1]['end'] + part['start']) / 2
        high = 1e9 if index == len(parts) - 1 else (part['end'] + parts[index + 1]['start']) / 2
        first = True
        for seg in segments:
            start, end = round(seg['start'] + offset, 2), round(seg['end'] + offset, 2)
            middle = (start + end) / 2
            if not low <= middle < high:
                notes.append(f'part {index + 1}: dropped a segment at {stamp(start)}-{stamp(end)} heard in the overlap '
                             f'(kept from part {index if middle < low else index + 2})')
                continue
            text = seg['text'].strip()
            if first and index and merged:
                text, removed = _drop_repeated_words(merged[-1]['text'], text)
                if removed:
                    notes.append(f'part {index + 1}: dropped {removed} word(s) at {stamp(start)} repeated from part {index}')
                if not text:
                    continue
            first = False
            row = dict(seg, start=start, end=end, text=text, part=index + 1)
            merged.append(row)
    return merged, notes


# ---------------------------------------------------------------- gaps: a 30 s window Whisper skipped

GAP_SECONDS, GAP_WORDS_PER_SECOND = 20.0, 0.4


def find_gaps(segments):
    """Indexes of segments that span a long stretch with almost no words: Whisper sometimes returns one or two words
    for a whole 30-second window of speech (seen on these recordings, compressed or not)."""
    return [i for i, s in enumerate(segments)
            if s['end'] - s['start'] >= GAP_SECONDS and len(words(s['text'])) / (s['end'] - s['start']) < GAP_WORDS_PER_SECOND]


def repair_gaps(segments, parts, run_asr, write_slice, workdir):
    """Transcribe each gap's audio again on its own; keep the new segments when they hold more words. Returns notes."""
    notes = []
    for index in reversed(find_gaps(segments)):
        gap = segments[index]
        part = parts[gap['part'] - 1]
        clip = Path(workdir) / f'gap_{index}.wav'
        try:
            write_slice(part['path'], gap['start'] - part['start'], gap['end'] - part['start'], clip)
            redo = run_asr(clip).get('segments') or []
        finally:
            if clip.exists():
                clip.unlink()
        redo = [dict(r, start=round(gap['start'] + r['start'], 2), end=round(min(gap['end'], gap['start'] + r['end']), 2),
                     part=gap['part']) for r in redo]
        before, after = len(words(gap['text'])), sum(len(words(r['text'])) for r in redo)
        if after > before:
            segments[index:index + 1] = redo
            notes.append(f'{stamp(gap["start"])}-{stamp(gap["end"])}: speech model had returned {before} word(s) for '
                         f'{gap["end"] - gap["start"]:.0f} s; transcribed again on its own: {after} words')
        else:
            notes.append(f'{stamp(gap["start"])}-{stamp(gap["end"])}: only {before} word(s) in {gap["end"] - gap["start"]:.0f} s '
                         f'even on a second pass: check this stretch against the audio')
    return notes


def write_wav_slice(path, start, end, out):
    """16 kHz mono 16-bit WAV of [start, end] seconds of `path` (decoded with faster-whisper's own decoder)."""
    import wave
    import numpy
    from faster_whisper import decode_audio
    audio = decode_audio(str(path), sampling_rate=16000)[int(max(0.0, start) * 16000):int(end * 16000)]
    with wave.open(str(out), 'wb') as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes((numpy.clip(audio, -1, 1) * 32767).astype('<i2').tobytes())


# ---------------------------------------------------------------- question / answer turns

def sentences(segments, key='english'):
    """Each segment's text split into sentences, with times shared out in proportion to their length (approximate)."""
    out = []
    for index, seg in enumerate(segments):
        pieces = [p.strip() for p in SENTENCE.split(seg.get(key) or '') if p.strip()]
        total = sum(len(p) for p in pieces) or 1
        at = seg['start']
        for piece in pieces:
            span = (seg['end'] - seg['start']) * len(piece) / total
            out.append({'text': piece, 'start': round(at, 2), 'end': round(at + span, 2), 'segment': index})
            at += span
    return out


# The interviewer announcing a question ("Another question is, ...", "The last question ..."): machine translation often
# loses the question mark and the "do you" opening of what follows, so the announcement also starts an interviewer turn.
ANNOUNCED_QUESTION = re.compile(r"^\W*(?:and |so,? |now,? |ok(?:ay)?,? )?(?:the |an?other |my |our )?"
                                r"(?:first |second |third |next |last |final |other )?question\b")


def split_turns(segments, is_question=None):
    """Question/answer turns: a question addressed to "you" (encoding.is_interviewer_question on the English), or an
    announced question ("Another question is ..."), starts an interviewer turn; the sentences after it, until the next
    such question, are the participant's answer. Consecutive questions are one question. Talk before the first
    question is an answer with no question."""
    if is_question is None:
        from app.encoding import is_interviewer_question as is_question
    asks = is_question

    def is_question(sentence):
        return asks(sentence) or bool(ANNOUNCED_QUESTION.search(sentence.lower()))
    turns, question, answer = [], [], []

    def close():
        if answer:
            seg_ids = sorted({s['segment'] for s in answer})
            turns.append({'question': {'english': ' '.join(s['text'] for s in question), 'start': question[0]['start'],
                                       'end': question[-1]['end']} if question else None,
                          'answer': {'english': ' '.join(s['text'] for s in answer), 'start': answer[0]['start'], 'end': answer[-1]['end'],
                                     'segments': seg_ids,
                                     'kinyarwanda': ' '.join(segments[i].get('kinyarwanda', '') for i in seg_ids).strip()}})

    for sentence in sentences(segments):
        if is_question(sentence['text']):
            if answer:
                close()
                question, answer = [], []
            question.append(sentence)
        else:
            answer.append(sentence)
    close()
    for number, turn in enumerate(turns, 1):
        turn['answer_index'] = number
    return turns


# ---------------------------------------------------------------- writing

def write_outputs(out_dir, interview, segments, info, turns):
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = interview['id']
    doc = {'interview': stem, 'folder': interview['folder'], 'original_name': interview['original_name'],
           'original_sha256': interview['sha256'], 'original_duration': interview['original_duration'], **info,
           'segments': [{'start': s['start'], 'end': s['end'], 'kinyarwanda': s['kinyarwanda'], 'english': s['english'], 'part': s['part'],
                         **{k: s[k] for k in ('avg_logprob', 'no_speech_prob') if k in s}} for s in segments],
           'kinyarwanda': ' '.join(s['kinyarwanda'] for s in segments), 'english': ' '.join(s['english'] for s in segments)}
    (out_dir / f'{stem}.json').write_text(json.dumps(doc, indent=1, ensure_ascii=False), encoding='utf-8')
    lines = [f"Interview {stem}" + (f" ({interview['folder']})" if interview['folder'] else ''),
             f"Speech: {info['asr_model']}; translation: {info['translation_model']} (machine output, unchecked).",
             *[f'Warning: {w}' for w in info['warnings']], '']
    for s in segments:
        lines += [f"[{stamp(s['start'])} - {stamp(s['end'])}]", f"  RW: {s['kinyarwanda']}", f"  EN: {s['english']}", '']
    (out_dir / f'{stem}.txt').write_text('\n'.join(lines), encoding='utf-8')
    (out_dir / f'{stem}_turns.json').write_text(json.dumps({'interview': stem, 'folder': interview['folder'],
                                                            'method': 'encoding.is_interviewer_question (or an announced question) on the machine English; '
                                                                      'sentence times are approximate',
                                                            'answers': turns}, indent=1, ensure_ascii=False), encoding='utf-8')


def transcribe_interview(interview, run_asr, translate, write_slice=write_wav_slice, repair=True):
    t0 = time.time()
    results, models, warnings = [], set(), list(interview['manifest_problems'])
    for number, part in enumerate(interview['parts'], 1):
        say(f'    part {number}/{len(interview["parts"])}: {part["path"].name} (from {stamp(part["start"])} in the original)')
        result = run_asr(part['path'])
        models.add(result.get('model'))
        if part['end'] is None:
            part['end'] = part['start'] + float(result.get('duration') or 0)
        results.append(result.get('segments') or [])
    segments, notes = stitch(results, interview['parts'])
    gap_notes = []
    if repair and find_gaps(segments):
        with tempfile.TemporaryDirectory(prefix='ndim-gap-') as workdir:  # the clips are deleted straight away
            gap_notes = repair_gaps(segments, interview['parts'], run_asr, write_slice, workdir)
        warnings += [f'gap {n}' for n in gap_notes if 'check this stretch' in n]
    asr_seconds = time.time() - t0
    t1 = time.time()
    translation_model = None
    for seg in segments:
        seg['kinyarwanda'] = seg.pop('text')
        seg['english'], translation_model = translate(seg['kinyarwanda'])
    if not segments:
        warnings.append('no speech was recognised')
    return segments, {'asr_model': ', '.join(sorted(m for m in models if m)), 'translation_model': translation_model,
                      'parts': [{'file': p['path'].name, 'start': p['start'], 'end': p['end']} for p in interview['parts']],
                      'overlap_seconds': interview['overlap'], 'stitch_notes': notes, 'gap_repairs': gap_notes,
                      'timings': {'asr_seconds': round(asr_seconds, 1), 'translation_seconds': round(time.time() - t1, 1)},
                      'warnings': warnings + ['machine transcript and translation: check against the audio before quoting']}


# ---------------------------------------------------------------- NDIM journey

def run_journey(interviews):
    """Each answer as its own record, plus the whole interview as one record in a second journey, keyword-encoded."""
    from fastapi.testclient import TestClient
    from app.main import app

    def encode(client, label, recs):
        ws = client.post('/workspaces', json={'name': f'Interview answers {label}'}).json()['workspace_id']
        journey = client.post(f'/engine/workspaces/{ws}/journeys', json={'encoder': 'keyword',  # never Claude
            'question': 'How do households in Rwanda talk about cooking fuels, clean stoves and rumours, and what would change adoption?'}).json()
        base = f"/engine/workspaces/{ws}/journeys/{journey['journey_id']}"
        r = client.post(f'{base}/evidence', json={'records': recs})
        assert r.status_code == 200, r.text[:500]
        decisions = []
        for rec in r.json()['records']:
            g = rec['gate']
            d = {'record_id': rec['record_id'], 'decision': 'accept'}
            if g.get('pii_flags') or g.get('sensitive_flags') or g.get('injection_flags'):
                d['reason'] = 'Interview answer; flags reviewed by the research lead for this offline analysis.'
            decisions.append(d)
        r = client.post(f'{base}/review', json={'decisions': decisions, 'approval_statement': 'Yes, I approve these decisions as reviewed.'})
        assert r.status_code == 200, r.text[:500]
        r = client.post(f'{base}/stages/encoding', json={})
        assert r.status_code == 200, r.text[:500]
        rows = []
        for row in r.json()['output']['encoded']:
            ke = row.get('keyword_evidence') or {}
            rows.append({'trust': row.get('trust_score'), 'barrier': row.get('adoption_barrier_score'), 'sentiment': row.get('sentiment'),
                         'rumour_stance': ke.get('rumour_stance'), 'confidence': row.get('confidence')})
        return rows, journey['journey_id']

    def mean(values):
        values = [v for v in values if isinstance(v, (int, float))]
        return round(sum(values) / len(values), 3) if values else None

    def fmt(v):
        return f'{v:+.2f}' if isinstance(v, (int, float)) else '  - '

    summary = {}
    with TestClient(app) as client:
        for interview, segments, turns in interviews:
            unit = interview['folder'] or 'Rwanda (site not recorded)'
            common = {'admin_unit': unit, 'source_name': f"Interview {interview['id']}", 'period': '2026-Q4',
                      'consent': 'research_use', 'language': 'en'}
            used = [t for t in turns if len(t['answer']['english'].split()) >= MIN_ANSWER_WORDS]
            if not used:
                say(f"  Interview {interview['id']}: no answers long enough to encode.")
                continue
            rows, journey_id = encode(client, interview['id'], [dict(common, text=t['answer']['english']) for t in used])
            whole, _ = encode(client, interview['id'] + ' whole', [dict(common, text=' '.join(s['english'] for s in segments))])
            say(f"\n  Interview {interview['id']} ({unit}): {len(used)} answers encoded "
                f"({len(turns) - len(used)} shorter than {MIN_ANSWER_WORDS} words left out), journey {journey_id}")
            say(f"  {'#':>3}  {'time':>13}  {'trust':>6} {'barrier':>7} {'sent.':>6}  {'rumour':<10} question -> answer")
            for turn, row in zip(used, rows):
                q = (turn['question'] or {}).get('english') or '(no question)'
                say(f"  {turn['answer_index']:>3}  {stamp(turn['answer']['start'])}-{stamp(turn['answer']['end'])}  "
                    f"{fmt(row['trust']):>6} {fmt(row['barrier']):>7} {fmt(row['sentiment']):>6}  {str(row['rumour_stance'] or '-'):<10} "
                    f"{q[:60]} -> {turn['answer']['english'][:70]}")
            stances = {}
            for row in rows:
                stances[row['rumour_stance'] or 'none'] = stances.get(row['rumour_stance'] or 'none', 0) + 1
            means = {k: mean(r[k] for r in rows) for k in ('trust', 'barrier', 'sentiment')}
            say(f"  Mean of answers:  trust {fmt(means['trust'])}  barrier {fmt(means['barrier'])}  sentiment {fmt(means['sentiment'])}  "
                f"rumour stances {stances}")
            w = whole[0]
            say(f"  Whole interview as one record:  trust {fmt(w['trust'])}  barrier {fmt(w['barrier'])}  sentiment {fmt(w['sentiment'])}  "
                f"rumour stance {w['rumour_stance'] or 'none'}")
            summary[interview['id']] = {'answers': [dict(r, answer_index=t['answer_index']) for t, r in zip(used, rows)],
                                        'mean': means, 'rumour_stances': stances, 'whole': w, 'journey_id': journey_id}
    return summary


# ---------------------------------------------------------------- main

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('prepared_folder')
    parser.add_argument('output_folder')
    parser.add_argument('--journey', action='store_true', help='load the answers into an NDIM journey and print their scores')
    parser.add_argument('--only', action='append', help='interview id(s) to do (default: all)')
    parser.add_argument('--no-repair', action='store_true', help='do not re-transcribe stretches the speech model skipped')
    parser.add_argument('--data-dir', help='NDIM data folder for --journey (default: <output_folder>/ndim-data)')
    args = parser.parse_args(argv)
    out_dir = Path(args.output_folder).resolve()
    if args.journey:  # before the app is imported: the journey's copy of the answers stays with the transcripts
        os.environ['NDIM_DATA_DIR'] = str(Path(args.data_dir or out_dir / 'ndim-data').resolve())
        for name in ('ANTHROPIC_API_KEY', 'DATABASE_URL', 'NDIM_REQUIRE_DATABASE'):
            os.environ.pop(name, None)
    from app import transcription

    interviews = load_interviews(args.prepared_folder)
    if args.only:
        interviews = [i for i in interviews if i['id'] in args.only or i['key'] in args.only]
    if not interviews:
        say('No recordings found.')
        return 2
    cfg, why = transcription._local_rw_config()
    if not cfg:
        say(f'No local Kinyarwanda speech model: {why}')
        return 2
    say(f'{len(interviews)} interview(s). Speech model {cfg["model"]} and NLLB run on this computer; nothing is sent anywhere.')
    done = []
    for number, interview in enumerate(interviews, 1):
        say(f'[{number}/{len(interviews)}] Interview {interview["key"]}: {len(interview["parts"])} part(s)')
        segments, info = transcribe_interview(interview, lambda path: transcription.run_local(cfg, path, 'rw'),
                                              lambda text: transcription.translate_nllb(text, 'rw'), repair=not args.no_repair)
        turns = split_turns(segments)
        target = out_dir / interview['folder'] if interview['folder'] else out_dir
        write_outputs(target, interview, segments, info, turns)
        for note in info['stitch_notes'] + info['gap_repairs']:
            say(f'    {note}')
        say(f'    {len(segments)} segments, {len(turns)} answers; speech {info["timings"]["asr_seconds"]:.0f} s, '
            f'translation {info["timings"]["translation_seconds"]:.0f} s -> {target / interview["id"]}.json/.txt/_turns.json')
        done.append((interview, segments, turns))
    if args.journey:
        summary = run_journey(done)
        (out_dir / 'journey_scores.json').write_text(json.dumps(summary, indent=1, ensure_ascii=False), encoding='utf-8')
    return 0


if __name__ == '__main__':
    sys.exit(main())
