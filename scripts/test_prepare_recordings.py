"""prepare_recordings.py (shrinking and splitting interview recordings) and the stitching / question-answer turn logic of
transcribe_interviews.py, offline, with synthetic audio made here (tones separated by silences). No models, no network."""
import array
import contextlib
import io
import json
import math
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / 'backend'))
import av  # noqa: E402
import prepare_recordings as prep  # noqa: E402
import transcribe_interviews as ti  # noqa: E402

RATE = 44100
TONE, GAP = 8.0, 3.0  # seconds of tone, then of silence, repeated


def pattern_pcm(total):
    """Stereo 16-bit PCM: TONE s of a 440/660 Hz tone, GAP s of silence, repeated for `total` seconds."""
    samples = array.array('h')
    period = TONE + GAP
    for i in range(int(total * RATE)):
        t = i / RATE
        value = int(9000 * math.sin(2 * math.pi * 440 * t) + 3000 * math.sin(2 * math.pi * 660 * t)) if t % period < TONE else 0
        samples.append(value)
        samples.append(value)
    if sys.byteorder == 'big':
        samples.byteswap()
    return samples.tobytes()


def write_mp3(path, total):
    """A 44.1 kHz stereo 128 kbit/s MP3, like the field recorders'."""
    pcm = pattern_pcm(total)
    path.parent.mkdir(parents=True, exist_ok=True)
    with av.open(str(path), 'w', format='mp3') as container:
        stream = container.add_stream('libmp3lame', rate=RATE)
        stream.layout = 'stereo'
        stream.bit_rate = 128000
        step = RATE * 4
        for offset in range(0, len(pcm), step):
            chunk = pcm[offset:offset + step]
            frame = av.AudioFrame(format='s16', layout='stereo', samples=len(chunk) // 4)
            frame.planes[0].update(chunk)
            frame.sample_rate = RATE
            frame.pts = offset // 4
            for packet in stream.encode(frame):
                container.mux(packet)
        for packet in stream.encode(None):
            container.mux(packet)


def in_silence(t, margin=0.1):
    period = TONE + GAP
    return TONE + margin <= t % period <= period - margin


def run(argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = prep.main(argv)
    return code, out.getvalue()


class PrepareRecordings(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix='ndim-prepare-test-'))
        cls.src = cls.tmp / 'in'
        write_mp3(cls.src / 'UHN-764_Day_1_2' / '240628_0041.mp3', 200)  # ~0.8 MB at 32k: must be split under 0.3 MB
        write_mp3(cls.src / 'ADL-765_Day_2' / '240628_0050.mp3', 30)     # small: one file
        (cls.src / 'ADL-765_Day_2' / 'notes.txt').write_text('not audio')
        (cls.src / 'consent.docx').write_bytes(b'PK\x03\x04 not audio')
        cls.out = cls.tmp / 'out'
        cls.code, cls.log = run([str(cls.src), str(cls.out), '--max-mb', '0.3'])
        cls.manifest = json.loads((cls.out / 'manifest.json').read_text())
        cls.rows = {row['original_name']: row for row in cls.manifest['interviews']}

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_runs_cleanly_and_skips_non_audio(self):
        self.assertEqual(self.code, 0, self.log)
        self.assertEqual(set(self.rows), {'240628_0041.mp3', '240628_0050.mp3'})
        self.assertIn('2 other file(s) ignored', self.log)
        outputs = sorted(p.relative_to(self.out).as_posix() for p in self.out.rglob('*') if p.is_file())
        self.assertTrue(all(p.endswith('.mp3') or p.startswith('manifest.') for p in outputs), outputs)
        self.assertTrue((self.out / 'manifest.csv').read_text().startswith('folder,original_name'))
        self.assertIn('Summary', self.log)

    def test_folder_structure_and_names(self):
        small = self.rows['240628_0050.mp3']
        self.assertEqual(small['folder'], 'ADL-765_Day_2')
        self.assertEqual([p['file'] for p in small['parts']], ['ADL-765_Day_2/240628_0050.mp3'])
        big = self.rows['240628_0041.mp3']
        n = len(big['parts'])
        self.assertEqual([p['file'] for p in big['parts']],
                         [f'UHN-764_Day_1_2/240628_0041_part{i:02d}of{n:02d}.mp3' for i in range(1, n + 1)])

    def test_mono_16k_under_limit(self):
        for row in self.rows.values():
            for part in row['parts']:
                path = self.out / part['file']
                self.assertLessEqual(path.stat().st_size, 0.3e6)
                self.assertEqual(path.stat().st_size, part['size'])
                with av.open(str(path)) as c:
                    stream = c.streams.audio[0]
                    self.assertEqual(stream.rate, 16000)
                    self.assertEqual(stream.layout.name, 'mono')

    def test_fewest_parts(self):
        big = self.rows['240628_0041.mp3']
        n = len(big['parts'])
        self.assertGreaterEqual(n, 2)
        # even at the 24 kbit/s fallback, one part fewer could not hold the recording
        self.assertGreater(big['original_duration'] * 24000 / 8, (n - 1) * 0.3e6 * 0.98)

    def test_cuts_in_silence_with_overlap(self):
        parts = self.rows['240628_0041.mp3']['parts']
        self.assertEqual(parts[0]['start'], 0.0)
        self.assertAlmostEqual(parts[-1]['end'], self.rows['240628_0041.mp3']['original_duration'], places=2)
        for a, b in zip(parts, parts[1:]):
            self.assertAlmostEqual(a['end'] - b['start'], 2.0, places=2)  # 2 s overlap in original time
            cut = (a['end'] + b['start']) / 2
            self.assertTrue(in_silence(cut), f'cut at {cut:.2f} s is not in a silence')
            even = 200 * a['part'] / len(parts)
            self.assertLessEqual(abs(cut - even), 20.0 + 1e-6)

    def test_durations_add_up(self):
        for row in self.rows.values():
            self.assertEqual(row['status'], 'ok', row.get('problems'))
            self.assertAlmostEqual(row['original_duration'], 200 if '0041' in row['original_name'] else 30, delta=0.1)
            total = sum(p['duration'] for p in row['parts']) - 2.0 * (len(row['parts']) - 1)
            self.assertAlmostEqual(total, row['original_duration'], delta=0.5)
            for p in row['parts']:
                self.assertAlmostEqual(p['duration'], p['end'] - p['start'], delta=0.1)
            self.assertEqual(len(row['sha256']), 64)
            self.assertEqual(row['original_size'], (self.src / row['original_path']).stat().st_size)

    def test_idempotent(self):
        before = {p: p.stat().st_mtime_ns for p in self.out.rglob('*.mp3')}
        code, log = run([str(self.src), str(self.out), '--max-mb', '0.3'])
        self.assertEqual(code, 0, log)
        self.assertEqual(log.count('Already done'), 2)
        self.assertEqual(before, {p: p.stat().st_mtime_ns for p in self.out.rglob('*.mp3')})
        # a changed recording is done again; the other one is not
        changed = self.src / 'ADL-765_Day_2' / '240628_0050.mp3'
        out = self.tmp / 'out_changed'
        shutil.copytree(self.out, out)
        write_mp3(changed, 20)
        future = time.time() + 5
        os.utime(changed, (future, future))
        try:
            code, log = run([str(self.src), str(out), '--max-mb', '0.3'])
            self.assertEqual(code, 0, log)
            self.assertEqual(log.count('Already done'), 1)
            rows = {r['original_name']: r for r in json.loads((out / 'manifest.json').read_text())['interviews']}
            self.assertAlmostEqual(rows['240628_0050.mp3']['original_duration'], 20, delta=0.1)
        finally:
            write_mp3(changed, 30)

    def test_single_file_when_it_fits(self):
        out = self.tmp / 'out_big_limit'
        code, log = run([str(self.src / 'UHN-764_Day_1_2'), str(out)])
        self.assertEqual(code, 0, log)
        row = json.loads((out / 'manifest.json').read_text())['interviews'][0]
        self.assertEqual([p['file'] for p in row['parts']], ['240628_0041.mp3'])
        self.assertEqual(row['bitrate'], 32000)
        self.assertAlmostEqual(row['parts'][0]['size'], 200 * 4000, delta=20000)  # ~32 kbit/s
        self.assertEqual(row['folder'], '')

    @unittest.skipUnless(shutil.which('ffmpeg'), 'ffmpeg is not installed')
    def test_ffmpeg_converter(self):
        out = self.tmp / 'out_ffmpeg'
        code, log = run([str(self.src / 'UHN-764_Day_1_2'), str(out), '--max-mb', '0.3', '--converter', 'ffmpeg'])
        self.assertEqual(code, 0, log)
        self.assertIn('Converter: ffmpeg', log)
        row = json.loads((out / 'manifest.json').read_text())['interviews'][0]
        self.assertEqual(row['status'], 'ok')
        self.assertEqual(len(row['parts']), len(self.rows['240628_0041.mp3']['parts']))

    def test_quietest_and_cut_planning(self):
        pcm = bytearray(16000 * 2 * 60)  # 60 s of silence ...
        loud = array.array('h', [12000, -12000] * 8000).tobytes()  # ... with 1 s noise bursts except at 33-34 s
        for second in range(60):
            if second != 33:
                pcm[second * 32000:(second + 1) * 32000] = loud
        self.assertAlmostEqual(prep.quietest(bytes(pcm), 20, 50, 30), 33.5, delta=0.2)
        cuts = prep.plan_cuts(bytes(pcm), 2, 1000)
        self.assertAlmostEqual(cuts[0], 33.5, delta=0.2)
        self.assertEqual(prep.part_bounds([33.5], 60.0), [(0.0, 34.5), (32.5, 60.0)])
        self.assertEqual(prep.parse_bitrate('32k'), 32000)
        self.assertEqual(prep.parse_bitrate('24'), 24000)


class Stitching(unittest.TestCase):
    PARTS = [{'start': 0.0, 'end': 62.0}, {'start': 60.0, 'end': 120.0}]

    def test_overlap_segment_kept_once(self):
        part1 = [{'start': 0.0, 'end': 10.0, 'text': 'Muraho.'}, {'start': 55.0, 'end': 60.4, 'text': 'Nteka ku makara.'},
                 {'start': 60.5, 'end': 61.4, 'text': 'Yego.'}]                       # midpoint 60.95: just before the boundary (61)
        part2 = [{'start': 0.2, 'end': 0.9, 'text': 'Makara.'},                         # 60.2-60.9: belongs to part 1
                 {'start': 1.5, 'end': 9.0, 'text': 'Gaz irahenze.'}]
        merged, notes = ti.stitch([part1, part2], self.PARTS)
        self.assertEqual([s['text'] for s in merged], ['Muraho.', 'Nteka ku makara.', 'Yego.', 'Gaz irahenze.'])
        self.assertEqual([(s['start'], s['end']) for s in merged], [(0.0, 10.0), (55.0, 60.4), (60.5, 61.4), (61.5, 69.0)])
        self.assertEqual([s['part'] for s in merged], [1, 1, 1, 2])
        self.assertTrue(any('overlap' in n for n in notes))

    def test_repeated_words_at_the_join_dropped(self):
        part1 = [{'start': 50.0, 'end': 61.8, 'text': 'Dukoresha amakara buri munsi'}]
        part2 = [{'start': 0.5, 'end': 8.0, 'text': 'buri munsi kuko gaz ihenze.'}, {'start': 9.0, 'end': 12.0, 'text': 'buri munsi'}]
        merged, notes = ti.stitch([part1, part2], self.PARTS)
        self.assertEqual([s['text'] for s in merged], ['Dukoresha amakara buri munsi', 'kuko gaz ihenze.', 'buri munsi'])
        self.assertEqual(merged[1]['start'], 60.5)
        self.assertTrue(any('2 word(s)' in n for n in notes))

    def test_single_part_unchanged(self):
        segs = [{'start': 1.0, 'end': 2.0, 'text': 'A.'}, {'start': 2.0, 'end': 3.0, 'text': 'B.'}]
        merged, notes = ti.stitch([segs], [{'start': 0.0, 'end': 3.0}])
        self.assertEqual([(s['start'], s['text']) for s in merged], [(1.0, 'A.'), (2.0, 'B.')])
        self.assertEqual(notes, [])

    def test_load_interviews_from_manifest_and_plain_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / 'a.mp3').write_bytes(b'x')
            (tmp / 'notes.txt').write_text('x')
            rows = ti.load_interviews(tmp)
            self.assertEqual([(r['id'], len(r['parts']), r['parts'][0]['start']) for r in rows], [('a', 1, 0.0)])
            (tmp / 'manifest.json').write_text(json.dumps({'overlap_seconds': 2.0, 'interviews': [
                {'interview': 'b', 'folder': 'UHN-764_Day_1_2', 'original_name': 'b.mp3', 'status': 'ok', 'parts': [
                    {'file': 'UHN-764_Day_1_2/b_part02of02.mp3', 'start': 60.0, 'end': 120.0},
                    {'file': 'UHN-764_Day_1_2/b_part01of02.mp3', 'start': 0.0, 'end': 62.0}]}]}))
            rows = ti.load_interviews(tmp)
            self.assertEqual(rows[0]['key'], 'UHN-764_Day_1_2/b')
            self.assertEqual([p['path'].name for p in rows[0]['parts']], ['b_part01of02.mp3', 'b_part02of02.mp3'])


class WholeInterview(unittest.TestCase):
    """transcribe_interview with fake speech and translation models: offsets, stitching, gap repair."""

    def test_parts_shifted_stitched_translated_and_gap_repaired(self):
        parts = [{'path': Path('i_part01of02.mp3'), 'start': 0.0, 'end': 62.0},
                 {'path': Path('i_part02of02.mp3'), 'start': 60.0, 'end': 120.0}]
        interview = {'id': 'i', 'key': 'i', 'folder': 'UHN-764_Day_1_2', 'overlap': 2.0, 'parts': parts, 'manifest_problems': []}
        answers = {'i_part01of02.mp3': [{'start': 1.0, 'end': 5.0, 'text': 'Muraho'}, {'start': 20.0, 'end': 50.0, 'text': 'Ok,'}],
                   'i_part02of02.mp3': [{'start': 3.0, 'end': 8.0, 'text': 'Yego cyane'}],
                   'gap_1.wav': [{'start': 0.5, 'end': 9.0, 'text': 'Dukoresha amakara'}, {'start': 10.0, 'end': 29.0, 'text': 'kuko gaz ihenze cyane'}]}
        calls, sliced = [], []

        def asr(path):
            calls.append(Path(path).name)
            return {'segments': answers[Path(path).name], 'model': 'fake-asr', 'duration': 60}

        def write_slice(path, start, end, out):
            sliced.append((path.name, start, end))
            out.write_bytes(b'RIFF')

        segments, info = ti.transcribe_interview(interview, asr, lambda text: (text.upper(), 'fake-mt'), write_slice=write_slice)
        self.assertEqual(sliced, [('i_part01of02.mp3', 20.0, 50.0)])
        self.assertEqual([(s['start'], s['end'], s['kinyarwanda'], s['english']) for s in segments], [
            (1.0, 5.0, 'Muraho', 'MURAHO'), (20.5, 29.0, 'Dukoresha amakara', 'DUKORESHA AMAKARA'),
            (30.0, 49.0, 'kuko gaz ihenze cyane', 'KUKO GAZ IHENZE CYANE'), (63.0, 68.0, 'Yego cyane', 'YEGO CYANE')])
        self.assertEqual((info['asr_model'], info['translation_model']), ('fake-asr', 'fake-mt'))
        self.assertEqual(len(info['gap_repairs']), 1)
        self.assertEqual(ti.find_gaps([{'start': 0, 'end': 30, 'text': 'one two three four five six seven eight nine ten eleven twelve'}]), [])

        with tempfile.TemporaryDirectory() as tmp:
            ti.write_outputs(Path(tmp), dict(interview, original_name='i.mp3', sha256=None, original_duration=120.0),
                             segments, info, ti.split_turns(segments, lambda s: False))
            doc = json.loads((Path(tmp) / 'i.json').read_text())
            self.assertEqual(doc['english'], 'MURAHO DUKORESHA AMAKARA KUKO GAZ IHENZE CYANE YEGO CYANE')
            self.assertIn('[01:03.0 - 01:08.0]', (Path(tmp) / 'i.txt').read_text())
            self.assertEqual(len(json.loads((Path(tmp) / 'i_turns.json').read_text())['answers']), 1)


class Turns(unittest.TestCase):
    SEGMENTS = [
        {'start': 0.0, 'end': 10.0, 'kinyarwanda': 'rw0', 'english': 'Hello. Do you use charcoal?'},
        {'start': 10.0, 'end': 20.0, 'kinyarwanda': 'rw1', 'english': 'Yes, I use charcoal every day. It is cheap.'},
        {'start': 20.0, 'end': 30.0, 'kinyarwanda': 'rw2', 'english': 'Have you heard that gas explodes? Tell me what you heard.'},
        {'start': 30.0, 'end': 40.0, 'kinyarwanda': 'rw3', 'english': 'People say gas explodes. Why would I pay for gas?'},
    ]

    def test_answers_paired_with_their_question(self):
        turns = ti.split_turns(self.SEGMENTS)
        self.assertEqual([(t['question'] or {}).get('english') for t in turns],
                         [None, 'Do you use charcoal?', 'Have you heard that gas explodes? Tell me what you heard.'])
        self.assertEqual([t['answer']['english'] for t in turns],
                         ['Hello.', 'Yes, I use charcoal every day. It is cheap.', 'People say gas explodes. Why would I pay for gas?'])
        self.assertEqual([t['answer_index'] for t in turns], [1, 2, 3])
        self.assertEqual(turns[1]['answer']['kinyarwanda'], 'rw1')
        self.assertEqual(turns[1]['answer']['segments'], [1])
        self.assertEqual((turns[1]['answer']['start'], turns[1]['answer']['end']), (10.0, 20.0))
        # times are shared out within a segment by sentence length
        self.assertEqual(turns[0]['answer']['start'], 0.0)
        self.assertLess(turns[0]['answer']['end'], 5.0)
        self.assertGreater(turns[1]['question']['start'], 2.0)

    def test_question_without_you_is_the_participants(self):
        turns = ti.split_turns([{'start': 0, 'end': 5, 'kinyarwanda': 'x', 'english': 'Why would I pay for gas? It costs too much.'}])
        self.assertEqual(len(turns), 1)
        self.assertIsNone(turns[0]['question'])

    def test_announced_question_starts_a_turn(self):
        turns = ti.split_turns([{'start': 0, 'end': 9, 'kinyarwanda': 'x', 'english':
                                 'Gas is fine. Another question is, there are stories people tell about gas. Gas can explode.'}])
        self.assertEqual([((t['question'] or {}).get('english'), t['answer']['english']) for t in turns],
                         [(None, 'Gas is fine.'), ('Another question is, there are stories people tell about gas.', 'Gas can explode.')])

    def test_question_with_no_answer_is_not_a_turn(self):
        turns = ti.split_turns([{'start': 0, 'end': 5, 'kinyarwanda': 'x', 'english': 'Yes. Do you cook with gas?'}])
        self.assertEqual([t['answer']['english'] for t in turns], ['Yes.'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
