"""Shrink interview recordings so they can go back into Google Drive and be transcribed by NDIM.

Every recording is converted to 16 kHz mono MP3 at 32 kbit/s (24 kbit/s when that keeps it in one file). The speech
model resamples everything to 16 kHz mono anyway, so nothing it listens to is lost, and a 20-minute interview becomes
about 4.6 MB instead of about 19 MB. A recording still larger than --max-mb (9.5 MB by default) is cut into the fewest
parts that fit, at the quietest moment near each cut, with 2 seconds of overlap so no word is lost.

This script only reads and writes files on this computer. It never uploads anything.

Windows
  1. Install Python 3 from https://www.python.org/downloads/ (tick "Add python.exe to PATH" in the installer).
  2. Open "Command Prompt" and run:            py -m pip install av
  3. Put this file in your Downloads folder, then run (change the two folder paths):
         py "%USERPROFILE%\\Downloads\\prepare_recordings.py" "C:\\Users\\me\\Desktop\\Recordings" "C:\\Users\\me\\Desktop\\Recordings_prepared"

Mac
  1. Install Python 3 from https://www.python.org/downloads/ (or: brew install python).
  2. Open "Terminal" and run:                  python3 -m pip install av
  3. Run (tip: drag a folder onto the Terminal window to type its path):
         python3 ~/Downloads/prepare_recordings.py ~/Desktop/Recordings ~/Desktop/Recordings_prepared

Then upload the whole output folder (the per-interviewer folders, manifest.json and manifest.csv) to Google Drive.
Running it again only converts new or changed recordings. Options: --max-mb 9.5 (largest file allowed),
--bitrate 32k. If PyAV cannot be installed but ffmpeg is installed, ffmpeg is used instead.
"""
import argparse
import array
import csv
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

AUDIO_EXTENSIONS = {'.mp3', '.m4a', '.wav', '.ogg', '.oga', '.opus', '.aac', '.flac', '.mp4', '.wma', '.webm', '.amr', '.3gp'}
SAMPLE_RATE = 16000
BYTES_PER_SECOND = SAMPLE_RATE * 2  # 16-bit mono PCM
OVERLAP = 2.0          # seconds shared by consecutive parts
SEARCH = 20.0          # seconds either side of an even cut searched for the quietest moment
FALLBACK_BITRATE = 24000
TOLERANCE = 0.5        # seconds: durations must add up within this
MANIFEST_VERSION = 1


def say(message=''):
    print(message, flush=True)


# ---------------------------------------------------------------- audio back-ends (PyAV, or ffmpeg on PATH)

class PyAVBackend:
    def __init__(self):
        import av  # noqa: F401  (pip install av)
        self.av = av
        self.name = f'PyAV {av.__version__}'

    def decode(self, path):
        """The whole recording as 16 kHz mono signed 16-bit PCM bytes."""
        av = self.av
        out = bytearray()
        with av.open(str(path)) as container:
            if not container.streams.audio:
                raise ValueError('no audio track')
            stream = container.streams.audio[0]
            resampler = av.AudioResampler(format='s16', layout='mono', rate=SAMPLE_RATE)
            for frame in container.decode(stream):
                frame.pts = None  # let the resampler follow the samples, not timestamps from a damaged file
                for piece in resampler.resample(frame):
                    out += bytes(piece.planes[0])[:piece.samples * 2]
            for piece in resampler.resample(None):
                out += bytes(piece.planes[0])[:piece.samples * 2]
        return bytes(out)

    def encode(self, pcm, path, bitrate):
        av = self.av
        with av.open(str(path), 'w', format='mp3') as container:
            stream = container.add_stream('libmp3lame' if 'libmp3lame' in av.codecs_available else 'mp3', rate=SAMPLE_RATE)
            stream.layout = 'mono'
            stream.bit_rate = bitrate
            step = BYTES_PER_SECOND  # one second at a time
            for offset in range(0, len(pcm), step):
                chunk = pcm[offset:offset + step]
                frame = av.AudioFrame(format='s16', layout='mono', samples=len(chunk) // 2)
                frame.planes[0].update(chunk)
                frame.sample_rate = SAMPLE_RATE
                frame.pts = offset // 2
                for packet in stream.encode(frame):
                    container.mux(packet)
            for packet in stream.encode(None):
                container.mux(packet)


class FFmpegBackend:
    def __init__(self, exe):
        self.exe = exe
        self.name = f'ffmpeg ({exe})'

    def decode(self, path):
        run = subprocess.run([self.exe, '-nostdin', '-v', 'error', '-i', str(path), '-vn', '-ac', '1', '-ar', str(SAMPLE_RATE),
                              '-f', 's16le', '-'], capture_output=True)
        if run.returncode != 0 or not run.stdout:
            raise ValueError(run.stderr.decode('utf-8', 'replace').strip()[-300:] or 'ffmpeg could not read it')
        return run.stdout

    def encode(self, pcm, path, bitrate):
        run = subprocess.run([self.exe, '-nostdin', '-v', 'error', '-y', '-f', 's16le', '-ar', str(SAMPLE_RATE), '-ac', '1', '-i', '-',
                              '-c:a', 'libmp3lame', '-b:a', str(bitrate), '-f', 'mp3', str(path)], input=pcm, capture_output=True)
        if run.returncode != 0:
            raise ValueError(run.stderr.decode('utf-8', 'replace').strip()[-300:])


def pick_backend(prefer=None):
    if prefer != 'ffmpeg':
        try:
            return PyAVBackend()
        except ImportError:
            if prefer == 'pyav':
                raise
    exe = shutil.which('ffmpeg')
    if exe:
        return FFmpegBackend(exe)
    raise SystemExit('Neither PyAV nor ffmpeg is available. Install PyAV with:  python -m pip install av  '
                     '(on Windows:  py -m pip install av)  and run this again.')


# ---------------------------------------------------------------- helpers

def parse_bitrate(text):
    text = str(text).strip().lower()
    value = float(text[:-1]) * 1000 if text.endswith('k') else float(text)
    if value < 8000:
        value *= 1000  # "32" means 32k
    return int(value)


def seconds(pcm):
    return len(pcm) / BYTES_PER_SECOND


def clock(value):
    value = int(round(value or 0))
    return f'{value // 3600}:{value % 3600 // 60:02d}:{value % 60:02d}' if value >= 3600 else f'{value // 60}:{value % 60:02d}'


def mb(size):
    return f'{size / 1e6:.1f} MB'


def sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for block in iter(lambda: handle.read(1 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


def quietest(pcm, lo, hi, target, frame=0.05, window=0.3):
    """The time (seconds) in [lo, hi] at the centre of the quietest `window`, the closest to `target` on a tie."""
    lo, hi = max(0.0, lo), min(seconds(pcm), hi)
    if hi - lo < window:
        return min(max(target, lo), hi)
    samples = array.array('h')
    start_byte = int(lo * SAMPLE_RATE) * 2
    samples.frombytes(pcm[start_byte:int(hi * SAMPLE_RATE) * 2])
    if sys.byteorder == 'big':
        samples.byteswap()
    size = int(frame * SAMPLE_RATE)
    energy = [sum(x * x for x in samples[i:i + size]) for i in range(0, len(samples) - size + 1, size)]
    span = max(1, int(round(window / frame)))
    sums, running = [], sum(energy[:span])
    for i in range(0, len(energy) - span + 1):
        if i:
            running += energy[i + span - 1] - energy[i - 1]
        sums.append(running)
    # Near-quietest windows (within 2x the quietest, or below a whisper level), grouped into quiet stretches: the cut
    # goes in the middle of the longest stretch (a real pause), the one nearest the target on a tie.
    floor = max(2 * min(sums), span * size * 30 ** 2)
    runs, current = [], []
    for i, value in enumerate(sums):
        if value <= floor:
            current.append(i)
        elif current:
            runs.append(current); current = []
    if current:
        runs.append(current)

    def centre(run):
        return lo + ((run[0] + run[-1]) / 2 + span / 2) * frame

    best = max(runs, key=lambda run: (len(run), -abs(centre(run) - target)))
    return centre(best)


def plan_cuts(pcm, parts, max_part_seconds):
    """Cut times (seconds) for `parts` parts: the quietest moment within SEARCH of each even boundary, kept so that no
    part runs longer than max_part_seconds (overlap included) when that is possible."""
    total = seconds(pcm)
    cuts, previous = [], 0.0
    for i in range(1, parts):
        even = total * i / parts
        lo = max(even - SEARCH, previous + OVERLAP + 1.0)
        hi = even + SEARCH
        # this part must fit, and so must the parts after it
        hi = min(hi, previous + max_part_seconds - OVERLAP)
        lo = max(lo, total - (parts - i) * (max_part_seconds - OVERLAP))
        if lo > hi:  # cannot satisfy every limit: take the nearest allowed time (the size check adds a part if needed)
            lo = hi = max(hi, previous + OVERLAP + 1.0)
        cut = quietest(pcm, lo, hi, even)
        cuts.append(round(cut, 3))
        previous = cut
    return cuts


def part_bounds(cuts, total):
    edges = [0.0] + cuts + [total]
    bounds = []
    for i in range(len(edges) - 1):
        start = 0.0 if i == 0 else max(0.0, edges[i] - OVERLAP / 2)
        end = total if i == len(edges) - 2 else min(total, edges[i + 1] + OVERLAP / 2)
        bounds.append((round(start, 3), round(end, 3)))
    return bounds


def slice_pcm(pcm, start, end):
    return pcm[int(round(start * SAMPLE_RATE)) * 2:int(round(end * SAMPLE_RATE)) * 2]


def encode_to(backend, pcm, path, bitrate):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.partial')
    try:
        backend.encode(pcm, temporary, bitrate)
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()
    return path.stat().st_size


# ---------------------------------------------------------------- one recording

def convert(backend, source, out_dir, stem, bitrate, max_bytes, log=say):
    """Convert one recording. Returns (entry fields, problems)."""
    pcm = backend.decode(source)
    total = seconds(pcm)
    if total < 0.5:
        raise ValueError('it has no audio (or under half a second)')
    single = out_dir / f'{stem}.mp3'
    size = encode_to(backend, pcm, single, bitrate)
    used = bitrate
    if size > max_bytes and bitrate > FALLBACK_BITRATE:
        size24 = encode_to(backend, pcm, single, FALLBACK_BITRATE)
        if size24 <= max_bytes:
            log(f'      {mb(size)} at {bitrate // 1000} kbit/s is over the limit; {mb(size24)} at 24 kbit/s fits in one file.')
            size, used = size24, FALLBACK_BITRATE
        else:
            encode_to(backend, pcm, single, bitrate)  # keep the better quality for splitting
    planned = [{'file': single, 'start': 0.0, 'end': round(total, 3), 'size': size}]
    if size > max_bytes:
        single.unlink()
        rate = size / total
        # Fewest parts: start from what the size says, and add one only when a part does not fit.
        def try_split(parts, at_bitrate, byte_rate):
            max_part_seconds = max_bytes * 0.98 / byte_rate
            bounds = part_bounds(plan_cuts(pcm, parts, max_part_seconds), total)
            files = []
            for index, (start, end) in enumerate(bounds, 1):
                path = out_dir / f'{stem}_part{index:02d}of{parts:02d}.mp3'
                files.append({'file': path, 'start': start, 'end': end,
                              'size': encode_to(backend, slice_pcm(pcm, start, end), path, at_bitrate)})
            if all(f['size'] <= max_bytes for f in files):
                return files
            for f in files:
                f['file'].unlink()
            return None

        low = min(used, FALLBACK_BITRATE)
        rate_low = rate * low / used
        # Fewest parts first (24 kbit/s when that saves a part), then the better quality when the count is the same.
        parts = max(2, math.ceil(total * rate_low / (max_bytes * 0.98)))
        while True:
            if parts > 999 or total / parts < 3 * OVERLAP:
                raise ValueError(f'--max-mb {max_bytes / 1e6:g} is too small for this recording')
            planned = None
            if (total / parts + OVERLAP) * rate <= max_bytes * 0.98:
                planned = try_split(parts, used, rate)
            if planned is None and low < used:
                planned = try_split(parts, low, rate_low)
                if planned:
                    used = low
            if planned:
                break
            parts += 1
        log(f'      Too large for one file: cut into {len(planned)} parts at quiet moments '
            f'({", ".join(clock(p["end"] - OVERLAP / 2) for p in planned[:-1])}), 2 s overlap.')
    # verify: every output decodes, durations add up
    problems, length = [], 0.0
    for part in planned:
        try:
            got = seconds(backend.decode(part['file']))
        except Exception as exc:  # noqa: BLE001
            problems.append(f'{part["file"].name} does not decode ({type(exc).__name__}: {str(exc)[:120]})')
            got = 0.0
        part['duration'] = round(got, 3)
        length += got
        if abs(got - (part['end'] - part['start'])) > TOLERANCE:
            problems.append(f'{part["file"].name} lasts {got:.2f} s, expected {part["end"] - part["start"]:.2f} s')
        if part['size'] > max_bytes:
            problems.append(f'{part["file"].name} is {mb(part["size"])}, over the {max_bytes / 1e6:g} MB limit')
    covered = length - OVERLAP * (len(planned) - 1)
    if abs(covered - total) > TOLERANCE:
        problems.append(f'the parts add up to {covered:.2f} s but the original lasts {total:.2f} s')
    return {'original_duration': round(total, 3), 'bitrate': used, 'parts': planned, 'covered_duration': round(covered, 3)}, problems


# ---------------------------------------------------------------- folder walk, manifest

def find_recordings(root, skip_dir):
    found, skipped = [], []
    for folder, dirs, files in os.walk(root):
        folder = Path(folder)
        dirs[:] = sorted(d for d in dirs if not d.startswith('.') and (folder / d).resolve() != skip_dir)
        for name in sorted(files):
            if name.startswith('.') or name.startswith('~$'):
                continue
            path = folder / name
            (found if path.suffix.lower() in AUDIO_EXTENSIONS else skipped).append(path)
    return found, skipped


def load_manifest(out_root):
    try:
        data = json.loads((out_root / 'manifest.json').read_text(encoding='utf-8'))
        return {row['original_path']: row for row in data.get('interviews', [])}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def up_to_date(entry, source, stat, settings, out_root):
    if not entry or entry.get('status') != 'ok' or entry.get('settings') != settings:
        return False
    if entry.get('original_size') != stat.st_size or abs(entry.get('original_mtime', 0) - stat.st_mtime) > 1:
        return False
    for part in entry.get('parts', []):
        path = out_root / part['file']
        if not path.exists() or path.stat().st_size != part['size']:
            return False
    return True


def write_manifest(out_root, entries, settings, backend_name):
    data = {'manifest_version': MANIFEST_VERSION, 'created_by': 'prepare_recordings.py', 'updated': time.strftime('%Y-%m-%d %H:%M:%S'),
            'audio': {'format': 'mp3', 'sample_rate': SAMPLE_RATE, 'channels': 1}, 'overlap_seconds': OVERLAP,
            'settings': settings, 'converter': backend_name,
            'note': 'Part start/end are seconds in the ORIGINAL recording; consecutive parts share overlap_seconds.',
            'interviews': entries}
    temporary = out_root / 'manifest.json.partial'
    temporary.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding='utf-8')
    os.replace(temporary, out_root / 'manifest.json')
    with open(out_root / 'manifest.csv', 'w', newline='', encoding='utf-8') as handle:
        writer = csv.writer(handle)
        writer.writerow(['folder', 'original_name', 'original_size_bytes', 'original_duration_s', 'sha256', 'status',
                         'part', 'parts', 'output_file', 'start_s', 'end_s', 'output_size_bytes', 'output_duration_s', 'problems'])
        for e in entries:
            for i, p in enumerate(e.get('parts') or [{}], 1):
                writer.writerow([e['folder'], e['original_name'], e['original_size'], e.get('original_duration'), e.get('sha256'),
                                 e['status'], i if p else '', len(e.get('parts') or []), p.get('file', ''), p.get('start', ''),
                                 p.get('end', ''), p.get('size', ''), p.get('duration', ''), '; '.join(e.get('problems') or [])])


def main(argv=None):
    parser = argparse.ArgumentParser(description='Shrink interview recordings to 16 kHz mono MP3 (and split very long ones) '
                                                 'so they can be uploaded to Google Drive. Nothing is uploaded.')
    parser.add_argument('input_folder')
    parser.add_argument('output_folder')
    parser.add_argument('--max-mb', type=float, default=9.5, help='largest output file, in MB (default 9.5)')
    parser.add_argument('--bitrate', default='32k', help='MP3 bitrate (default 32k)')
    parser.add_argument('--converter', choices=['auto', 'pyav', 'ffmpeg'], default='auto', help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):  # a Windows console may not show every character of a file name
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(errors='replace')

    in_root, out_root = Path(args.input_folder).expanduser().resolve(), Path(args.output_folder).expanduser().resolve()
    if not in_root.is_dir():
        say(f'The input folder does not exist: {in_root}')
        return 2
    if out_root == in_root:
        say('Please choose an output folder different from the input folder.')
        return 2
    bitrate, max_bytes = parse_bitrate(args.bitrate), int(args.max_mb * 1e6)
    backend = pick_backend(None if args.converter == 'auto' else args.converter)
    settings = {'bitrate': bitrate, 'max_mb': args.max_mb}
    out_root.mkdir(parents=True, exist_ok=True)

    recordings, skipped = find_recordings(in_root, out_root)
    say(f'Input:  {in_root}')
    say(f'Output: {out_root}')
    say(f'Found {len(recordings)} recording(s); {len(skipped)} other file(s) ignored. Converter: {backend.name}. '
        f'Target: 16 kHz mono MP3 at {bitrate // 1000} kbit/s, at most {args.max_mb:g} MB per file. Nothing is uploaded.')
    if skipped:
        say('  Ignored (not audio): ' + ', '.join(str(p.relative_to(in_root)) for p in skipped[:8]) + (' ...' if len(skipped) > 8 else ''))
    previous = load_manifest(out_root)
    entries, rows, failures = [], [], 0
    started = time.time()
    for number, source in enumerate(recordings, 1):
        rel = source.relative_to(in_root)
        folder = rel.parent.as_posix() if rel.parent != Path('.') else ''
        stat = source.stat()
        say(f'[{number}/{len(recordings)}] {rel.as_posix()} ({mb(stat.st_size)})')
        old = previous.get(rel.as_posix())
        if up_to_date(old, source, stat, settings, out_root):
            say('      Already done (output is up to date): skipped.')
            entries.append(old)
            rows.append((rel.as_posix(), stat.st_size, old.get('original_duration'), sum(p['size'] for p in old['parts']), len(old['parts']), 'up to date'))
            continue
        if old:  # changed: take away the old outputs first
            for part in old.get('parts', []):
                (out_root / part['file']).unlink(missing_ok=True)
        entry = {'interview': source.stem, 'folder': folder, 'original_name': source.name, 'original_path': rel.as_posix(),
                 'original_size': stat.st_size, 'original_mtime': stat.st_mtime, 'sha256': sha256(source), 'settings': settings}
        t0 = time.time()
        try:
            result, problems = convert(backend, source, out_root / folder, source.stem, bitrate, max_bytes)
        except Exception as exc:  # noqa: BLE001  one bad file must not stop the rest
            failures += 1
            entry.update({'status': 'failed', 'problems': [f'could not convert: {type(exc).__name__}: {str(exc)[:200]}'], 'parts': []})
            say(f'      PROBLEM: could not convert this file ({type(exc).__name__}: {str(exc)[:200]}).')
            entries.append(entry)
            rows.append((rel.as_posix(), stat.st_size, None, 0, 0, 'FAILED'))
            continue
        parts = [{'file': p['file'].relative_to(out_root).as_posix(), 'part': i, 'of': len(result['parts']), 'start': p['start'],
                  'end': p['end'], 'size': p['size'], 'duration': p['duration']} for i, p in enumerate(result['parts'], 1)]
        entry.update({'original_duration': result['original_duration'], 'bitrate': result['bitrate'], 'parts': parts,
                      'covered_duration': result['covered_duration'], 'status': 'problem' if problems else 'ok', 'problems': problems})
        entries.append(entry)
        out_size = sum(p['size'] for p in parts)
        for problem in problems:
            say(f'      PROBLEM: {problem}')
        failures += bool(problems)
        say(f'      {clock(result["original_duration"])} long: {mb(stat.st_size)} -> {mb(out_size)} in {len(parts)} file(s) '
            f'at {result["bitrate"] // 1000} kbit/s, checked{" with problems" if problems else " OK"} ({time.time() - t0:.0f} s).')
        rows.append((rel.as_posix(), stat.st_size, result['original_duration'], out_size, len(parts), 'PROBLEM' if problems else 'OK'))
        write_manifest(out_root, entries, settings, backend.name)  # progress survives an interruption
    write_manifest(out_root, entries, settings, backend.name)

    say('')
    say('Summary')
    width = max([len(r[0]) for r in rows] + [9])
    say(f'  {"Recording".ljust(width)}  {"Length":>8}  {"Before":>9}  {"After":>9}  {"Files":>5}  Status')
    for name, before, duration, after, count, status in rows:
        say(f'  {name.ljust(width)}  {clock(duration) if duration else "-":>8}  {mb(before):>9}  {mb(after) if after else "-":>9}  {count:>5}  {status}')
    before, after = sum(r[1] for r in rows), sum(r[3] for r in rows)
    say(f'  Total: {mb(before)} -> {mb(after)} ({len(rows)} recording(s), {time.time() - started:.0f} s).')
    say(f'  Manifest: {out_root / "manifest.json"} (and manifest.csv)')
    if failures:
        say(f'  {failures} recording(s) had problems: see PROBLEM lines above and the "problems" column of manifest.csv.')
        return 1
    say('  All outputs decoded and their durations match the originals. Upload the output folder to Google Drive.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
