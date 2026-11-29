#!/usr/bin/env python3
"""
MIKE — the script reader.

Mike reads a script, assigns each character their own voice, then reads the
script aloud (as audio files) speaking every line in that character's voice.

Usage:
    python mike.py                          # open Mike's web page (browser opens itself)
    python mike.py --web                   # same, explicitly
    python mike.py script.txt              # CLI: read a file from the command line
    python mike.py script.txt -o outdir    # choose where the audio is saved
    python mike.py script.txt --chapters   # books: one audio file per chapter
    python mike.py script.txt --voice "Alice=en-US-JennyNeural" --voice "Bob=en-GB-RyanNeural"
    python mike.py script.txt --list-voices        # show all available voices

Feeding Mike from another AI (while the web page is running): any program on
this machine can hand him a story over localhost:
    POST http://127.0.0.1:8321/generate
    JSON body: {"script": "...", "output_dir": "...",
                "split_chapters": true, "pause_ms": 600}
(raw story text as the body also works). GET /status/<job> to watch progress.

Chapter splitting (--chapters or the web checkbox): a line that starts with
Prologue/Epilogue/Chapter/Part/Book/Section/Act (e.g. "Chapter 3: The Long
Road") begins a new chapter; each chapter becomes its own MP3 instead of one
huge file, and characters keep the same voice across chapters. If no such
headings exist, Mike falls back to splitting at '---' / '***' separator lines.

Script format (each line):
    Character: their line of dialogue
    CHARACTER - their line            (also works with -, —, or tab)
    (Character) inner narration       -> POV: the character's own voice,
                                          slightly slower/lower, with a soft
                                          echo tail so it sounds like it's
                                          inside their head
    (long pause), (beat), (silence)   -> real silence at that spot, not
        inside any line                     spoken out loud
    plain text lines                  -> treated as Narration (narrator voice)

If the cast is bigger than Mike's built-in pool of 12 voices, he pulls in
more English voices from Microsoft's full list so everyone still gets their
own (needs internet once).

The same works for --engine piper: any voice you tag into the script that
isn't on disk yet gets downloaded automatically, and if the cast outgrows
the local models, Mike downloads more English Piper voices until everyone
has one of their own.

Override a character's assigned voice from inside the script with:
    # voice: Alice = en-US-JennyNeural
"""
import argparse
import asyncio
import bisect
import json
import os
import re
import sys
import threading
from collections import deque
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

# Default voice pool. Mike assigns these to characters in order of first
# appearance, one per character, cycling only if the cast is huge.
# The "Multilingual" voices have noticeably better prosody (less robotic)
# than the classic Neural set, so they come first.
VOICE_POOL = [
    "en-US-AndrewMultilingualNeural", # natural male
    "en-US-AvaMultilingualNeural",    # natural female
    "en-US-EmmaMultilingualNeural",   # natural female 2
    "en-US-BrianMultilingualNeural",  # natural male 2
    "en-AU-WilliamMultilingualNeural",# Aussie male
    "en-GB-RyanNeural",               # British male
    "en-GB-SoniaNeural",              # British female
    "en-US-ChristopherNeural",        # news-style male
    "en-US-EricNeural",               # deep male
    "en-IN-PrabhatNeural",            # Indian English male
    "en-CA-ClaraNeural",              # Canadian female
    "en-IE-ConnorNeural",             # Irish male
    "en-US-AnaNeural",                # natural female (extra)
]
NARRATOR = "Narrator"
NARRATOR_VOICE = "en-US-AvaMultilingualNeural"

# Local engine: Piper (pip install piper-tts). Runs 100% offline once the
# voice models are downloaded:
#   python -m piper.download_voices en_US-lessac-medium ...
VOICE_POOL_PIPER = [
    "en_GB-alan-medium",              # British male, good for grunts/captains
    "en_US-ryan-medium",              # clear American male
    "en_US-amy-medium",               # American female
]
NARRATOR_VOICE_PIPER = "en_US-lessac-medium"

# Pacing: dialogue a touch slower than the TTS default sounds more
# conversational and less 'announcer'.
DIALOGUE_RATE = "-5%"          # edge-tts, character dialogue lines
PIPER_DIALOGUE_SCALE = 1.05    # piper equivalent (length scale > 1 = slower)

LINE_RE = re.compile(r"^(?P<name>[^\s:][^:\-—]{0,40}?)\s*(?::|—|-|\t)\s+(?P<text>.+)$")
POV_RE = re.compile(r"^\((?P<name>[^()]{1,40})\)\s+(?P<text>.+)$")
VOICE_TAG_RE = re.compile(r"^#\s*voice:\s*(.+?)\s*=\s*([\w\-]+)\s*$", re.IGNORECASE)

# Chapter headings: "Chapter 3: The Long Road", "Part Two - Dawn", "Prologue".
CHAPTER_HEAD_RE = re.compile(
    r"^\s*(?:"
    r"(?:prologue|epilogue)\b[\s.,]*$"
    r"|(?:chapter|part|book|section|act)\b\s*"
    r"\w*\s*(?:[.,:\-–—]\s*\S.*)?$"
    r")", re.IGNORECASE)
SEPARATOR_RE = re.compile(r"^\s*[-*_=]{3,}\s*$")

# Standalone time markers that some novel exports sprinkle through the text
# ("3:40", "2 minutes, 7 seconds"). Whole-line only, and digits are required,
# so real prose is never touched. Mike skips these instead of reading them.
TIMESTAMP_RE = re.compile(
    r"^\[?(\d{1,2}):(\d{2})(?::\d{2})?(?:\s*[ap]\.?\s*m\.?)?\]?$"
    r"|^\d+\s*(?:hours?|hrs|minutes?|mins?|seconds?|secs?)"
    r"(?:,\s*\d+\s*(?:hours?|hrs|minutes?|mins?|seconds?|secs?))*$",
    re.IGNORECASE)

# How a character sounds when narrating from inside their own head:
# same voice file, slightly slower and a touch lower than their dialogue.
HEAD_RATE = "-8%"
HEAD_PITCH = "-2Hz"
PIPER_HEAD_SCALE = 1.15        # piper equivalent for the head-voice    


def _clean_outdir(value):
    """Normalize a user-supplied output folder.

    People paste paths wrapped in quotes, which makes Windows reject the
    folder name with WinError 123 (the literal quote chars become part of the
    path). Peel off surrounding whitespace and any matching layers of quotes."""
    if not value:
        return None
    s = str(value).strip()
    while len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        s = s[1:-1].strip()
    return s or None

# Inner-voice lines get a faint hollow tail (delays + decays, in ms and 0..1).
# Short delays at low gain blend under the voice -> 'hollow / in the head'.
# Long delays read as a discrete echo; mid-length ones sound like a stutter.
ECHO_DELAYS_MS = (65, 130)
ECHO_DECAYS = (0.22, 0.1)

# Stage directions inside a line of dialogue: parentheticals naming a pause
# become real silence in the audio instead of being read out loud.
PAUSE_DIR_RE = re.compile(r"\((?P<what>[^()]*?(?:pause|beat|silence)[^()]*)\)",
                          re.IGNORECASE)
LONG_PAUSE_MS = 1500
SHORT_PAUSE_MS = 700


def split_directions(text):
    """Split a line into ('say', text) / ('pause', ms) segments.

    (long pause) -> 1.5 s of silence, (beat)/(pause)/(silence) -> 0.7 s;
    any other parenthetical stays in the text to be spoken.
    """
    segs, pos = [], 0
    for m in PAUSE_DIR_RE.finditer(text):
        chunk = text[pos:m.start()].strip(" \t,;")
        if chunk:
            segs.append(("say", chunk))
        what = m.group("what").lower()
        segs.append(("pause", LONG_PAUSE_MS if "long" in what else SHORT_PAUSE_MS))
        pos = m.end()
    tail = text[pos:].strip(" \t,;")
    if tail:
        segs.append(("say", tail))
    return segs or [("say", text)]


# --- Speaker detection for unlabeled prose --------------------------
# When dialogue is not labeled ("Name: line"), Mike figures out who is
# speaking from speech tags around the quotes — "...," she said / He
# replied: "..." / he told her, "..." — and falls back to two-speaker
# alternation when a quote has no tag at all.

TAG_VERBS = (
    "said", "says", "asked", "asks", "replied", "replies", "answered",
    "shouted", "shouts", "cried", "muttered", "whispered", "exclaimed",
    "retorted", "grumbled", "murmured", "yelled", "sighed", "snapped",
    "remarked", "added", "continued", "told", "called", "spoke", "drawled",
)
_VERBS_ALT = "|".join(sorted(TAG_VERBS, key=len, reverse=True))
NAME_BEFORE_TAG = re.compile(
    r"\b([A-Z][a-z'\u2019-]+(?: [A-Z][a-z'\u2019-]+)?)\s*,?\s*(?:[a-z']+\s+)?(?:%s)\b" % _VERBS_ALT,
    re.IGNORECASE)
TAG_THEN_NAME = re.compile(
    r"\b(?:%s)\b\s+(?:up\s+)?(?:to\s+[A-Z][a-z']+\s+)?([A-Z][a-z'\u2019-]+(?: [A-Z][a-z'\u2019-]+)?)"
    % _VERBS_ALT, re.IGNORECASE)
# tag phrases to strip out of narration so they aren't read aloud
_TAG_CLEAN = re.compile(
    r"\b[A-Z][a-z'\u2019-]*\s*,?\s*(?:[a-z']+\s+)?(?:%s)\b(?:\s+\w+ly\b)?"
    r"|\b(?:%s)\b\s+(?:up\s+)?(?:to\s+[A-Z][a-z']+\s+)?[A-Z][a-z'\u2019-]*(?:\s+\w+ly\b)?"
    % (_VERBS_ALT, _VERBS_ALT), re.IGNORECASE)
QUOTE_RE = re.compile(r"\u201c([^\u201d]*)\u201d|\"([^\"\n]+)\"")
_NAME_STOP = {
    "the", "and", "but", "or", "nor", "so", "then", "he", "she", "it",
    "they", "we", "you", "i", "no", "yes", "maybe", "perhaps", "well",
    "now", "after", "before", "there", "here", "what", "when", "where",
    "who", "why", "how", "if", "as", "at", "in", "on", "to", "of", "a",
    "an", "this", "that", "these", "those", "its", "his", "her", "their",
    "our", "your", "my", "mine", "yours", "hers", "theirs", "monday",
    "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
    "january", "february", "march", "april", "may", "june", "july",
    "august", "september", "october", "november", "december", "lord",
    "god", "man", "sir", "madam", "mister", "miss", "mr", "mrs", "ms",
    "dear", "once", "long", "ago", "suddenly", "meanwhile", "later",
    "soon", "finally", "indeed", "certainly", "probably", "actually",
    "really", "just", "only", "even", "still", "yet", "also",
    "however", "therefore", "thus", "hence", "very", "quite", "rather",
    "almost", "always", "never", "often", "usually", "eventually",
}


def _tag_match(window):
    """Speech-tag pattern in a window next to a quote, or None."""
    for pat in (NAME_BEFORE_TAG, TAG_THEN_NAME):
        m = pat.search(window)
        if m:
            name = m.group(1).strip("'\".,;: ")
            if len(name) > 1 and name.lower() not in _NAME_STOP:
                return m
    return None


def _clean_chunk(text):
    text = _TAG_CLEAN.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip(" \t,;:.?!")


class _ProseDetector:
    """Attributes quoted dialogue in unlabeled prose to speakers, from
    speech tags ("...,\" she said" / "He said, \"...\"") with two-speaker
    alternation as a fallback. Feed it one prose line at a time via feed();
    each call returns (speaker, text) segments in order."""

    def __init__(self):
        self.recent = deque(maxlen=2)   # last named speakers
        self.pending = ""               # narration since the last quote

    def feed(self, line):
        if not QUOTE_RE.search(line):
            self.pending = (self.pending + " " + line)[-120:]
            return [(NARRATOR, _clean_chunk(line) or line)]
        plain = QUOTE_RE.sub(lambda m: " " * len(m.group(0)), line)
        # offsets in `plain` line up with `line`; windows ignore quote contents
        segs, pos = [], 0
        for m in QUOTE_RE.finditer(line):
            inner = (m.group(1) if m.group(1) is not None else m.group(2)).strip()
            if not inner:
                continue
            before_win = (self.pending + " " + plain[pos:m.start()])[-120:]
            after_rest = plain[m.end():]
            after_sent = re.split(r"(?<=[.!?])\s", after_rest)[0][:120]
            mb, ma = _tag_match(before_win), _tag_match(after_sent)
            if mb is not None and not _plausible_name(mb.group(1)):
                mb = None
            if ma is not None and not _plausible_name(ma.group(1)):
                ma = None
            if mb is not None:
                speaker = mb.group(1).strip("'\".,;: ")
                self.pending = ""               # tag consumed
            elif ma is not None:
                speaker = ma.group(1).strip("'\".,;: ")
                after_rest = (after_rest[:ma.start()] + " "
                              + after_rest[ma.end():])
            elif len(self.recent) == 2:
                speaker = self.recent[0]        # two-hander alternation guess
                self.recent.append(speaker)
            else:
                speaker = NARRATOR
            if speaker != NARRATOR and (mb is not None or ma is not None):
                if not self.recent or self.recent[-1] != speaker:
                    self.recent.append(speaker)
            chunk = _clean_chunk(line[pos:m.start()])
            if chunk:
                segs.append((NARRATOR, chunk))
            segs.append((speaker, inner))
            pos = m.end()
            self.pending = after_rest[-120:]
        tail = _clean_chunk(line[pos:])
        if tail:
            segs.append((NARRATOR, tail))
        return segs or [(NARRATOR, line)]


_NAME_STOP = {"and", "but", "so", "then", "just", "only", "too",
              "out", "up", "down", "off", "away", "back", "over",
              "around", "about", "right", "straight", "slow", "solemn",
              "kind", "way", "bit", "heap", "lot", "most"}


def _plausible_name(name):
    words = [w.strip(".,;:!?\u0027\"") for w in name.split()]
    words = [w for w in words if w]
    if not 1 <= len(words) <= 3:
        return False
    if any(w.lower() in _NAME_STOP for w in words):
        return False
    if words[0][0].islower() and words[0].lower() != "the":
        return False
    return True


def _tagged_name(name):
    """True when a would-be 'Name:' label is really a speech tag
    ("Romeo said:" / "She whispered:") — those lines are prose, not labels."""
    words = name.split()
    return bool(words) and words[-1].lower().strip(".,;:!") in TAG_VERBS


def parse_script(path: Path):
    """Parse a script file. Returns (lines, voice_overrides, chapters)."""
    return parse_script_text(path.read_text(encoding="utf-8-sig"))


def parse_script_text(text: str):
    """Return (lines, overrides, chapters).
    lines = [(character, text, is_pov), ...] where is_pov marks inner-voice
    narration that must be spoken in the character's own head-voice.
    chapters = [(heading_or_None, first_line_index), ...], one entry per
    chapter; empty when the text has no chapter structure."""
    lines, overrides = [], {}
    heads = []        # (heading, first line index) from keyword headings
    seps = []         # first-line-indices right after '---' separators
    det = _ProseDetector()
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        m = VOICE_TAG_RE.match(line)
        if m:
            overrides[m.group(1).strip()] = m.group(2)
            continue
        if len(line) <= 80 and CHAPTER_HEAD_RE.match(line):
            heads.append((line, len(lines)))
            continue   # chapter marker only — Mike doesn't read headings aloud
        if SEPARATOR_RE.match(line):
            seps.append(len(lines))
            continue
        if TIMESTAMP_RE.match(line):
            continue   # time marker — skip it, don't read it aloud
        m = POV_RE.match(line)
        if m:
            lines.append((m.group("name").strip(), m.group("text").strip(), True))
            continue
        m = LINE_RE.match(line)
        if m and len(m.group("text")) > 0 and not _tagged_name(m.group("name")):
            lines.append((m.group("name").strip(), m.group("text").strip(), False))
            continue
        # plain prose: narration, plus any quoted dialogue Mike can attribute
        for sp, seg in det.feed(line):
            lines.append((sp, seg, False))
    chapters = []
    if heads:
        if heads[0][1] > 0:
            chapters.append((None, 0))   # text before the first heading
        chapters += heads
    elif seps:
        chapters = [(None, 0)] + [(None, s) for s in seps if s > 0]
    return lines, overrides, chapters


def assign_voices(lines, overrides, pool=None, narrator_voice=None):
    """Give every character a distinct voice from the pool. If the cast is
    bigger than the pool (and no extras were fetched), the overflow shares
    voices — with a warning instead of a crash."""
    pool = list(pool or VOICE_POOL)
    narrator_voice = narrator_voice or NARRATOR_VOICE
    voices, used = {}, set()
    for name, _, _ in lines:
        if name in voices:
            continue
        if name == NARRATOR:
            voices[name] = narrator_voice
            used.add(narrator_voice)          # reserve it so nobody else gets Ava too
            continue
        if name in overrides:
            voices[name] = overrides[name]
            used.add(overrides[name])         # an override is a real claim, not free
            continue
        avail = [v for v in pool if v not in used]
        if not avail:
            print(f"  (no unused voices left — {name} shares {pool[0]})")
            voices[name] = pool[0]
        else:
            voices[name] = avail[0]
        used.add(voices[name])
    return voices


async def fetch_edge_pool():
    """All English edge-tts voice IDs, straight from Microsoft (needs internet)."""
    import edge_tts
    vs = await edge_tts.list_voices()
    return [v["ShortName"] for v in vs if v["Locale"].startswith("en-")]


def _piper_local_models():
    """Voice codes of .onnx models already on disk here (built-ins first)."""
    local = sorted(p.stem for p in Path(".").glob("*.onnx"))
    ordered = [v for v in VOICE_POOL_PIPER if v in local]
    ordered += [v for v in local if v not in ordered]
    return ordered


def _fetch_piper_en_voices(quality="medium"):
    """All English Piper voice codes from HuggingFace (needs internet)."""
    import json
    from urllib.request import urlopen
    url = ("https://huggingface.co/rhasspy/piper-voices/resolve/main/"
           f"voices.json?download=true")
    with urlopen(url, timeout=30) as r:
        voices = json.load(r)
    return sorted(v for v in voices
                  if v.startswith("en_") and v.endswith("-" + quality))


def _piper_download(voice):
    """Download one Piper voice (model + config) into the current directory."""
    from piper import download_voices
    download_voices.download_voice(voice, Path("."))


def _piper_synth(text, model, out_path, length_scale):
    """Synthesize one line with local Piper (offline)."""
    import subprocess
    model_file = model if model.endswith(".onnx") else model + ".onnx"
    cmd = [sys.executable, "-m", "piper", "-m", model_file, "-f", str(out_path)]
    if length_scale != 1.0:
        cmd += ["--length-scale", str(length_scale)]
    subprocess.run(cmd, input=text.encode("utf-8"), check=True,
                   capture_output=True)


def _apply_echo(path):
    """Give a finished line file a soft echo tail (delays/decays from ECHO_*)."""
    import subprocess
    delays = "|".join(str(d) for d in ECHO_DELAYS_MS)
    decays = "|".join(str(d) for d in ECHO_DECAYS)
    filt = f"aecho=0.8:0.5:{delays}:{decays}"
    tmp = path.with_name(path.name + ".echo.tmp")
    fmt = "mp3" if path.suffix == ".mp3" else "wav"
    out_opts = (["-c:a", "libmp3lame", "-b:a", "64k"] if fmt == "mp3"
                else ["-c:a", "pcm_s16le"])
    subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(path), "-af", filt, *out_opts,
                    "-f", fmt, str(tmp)], check=True)
    tmp.replace(path)


def _combine_with_ffmpeg(paths, lines, pause_ms, ext, outdir, name=None):
    """Stitch all lines into one track with ffmpeg.

    Real decode -> resample -> concat (no raw byte splicing), with exact
    silence gaps between lines; the gap after a narration line is doubled.
    """
    import subprocess
    full = outdir / (name or f"mike_full.{ext}")
    n_lines = len(paths)
    gaps = []  # seconds of silence before each line except the first
    if pause_ms > 0:
        for j in range(1, n_lines):
            ms = pause_ms * (2 if lines[j - 1][0] == NARRATOR else 1)
            gaps.append(ms / 1000.0)
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    for p in paths:
        cmd += ["-i", str(p)]
    for sec in gaps:
        cmd += ["-f", "lavfi", "-t", f"{sec:.3f}", "-i", "anullsrc=r=24000:cl=mono"]
    parts = []
    for j in range(n_lines):
        parts.append(f"[{j}:a]")
        if j < len(gaps):
            parts.append(f"[{n_lines + j}:a]")
    parts.append(f"concat=n={n_lines + len(gaps)}:v=0:a=1[a]")
    out_opts = (["-c:a", "libmp3lame", "-b:a", "64k"] if ext == "mp3"
                else ["-c:a", "pcm_s16le"])
    subprocess.run(cmd + ["-filter_complex", "".join(parts), "-map", "[a]",
                         *out_opts, str(full)], check=True)
    return full


async def _stitch_line(out_path, segs, clip_by_k, ext):
    """Join one line's spoken clips with real silence where directions asked."""
    import subprocess
    inputs, parts, n = [], [], 0
    for k, (kind, val) in enumerate(segs):
        if kind == "say":
            inputs += ["-i", str(clip_by_k[k])]
        else:
            inputs += ["-f", "lavfi", "-t", f"{val / 1000.0:.3f}",
                       "-i", "anullsrc=r=24000:cl=mono"]
        parts.append(f"[{n}:a]")
        n += 1
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *inputs,
           "-filter_complex", "".join(parts) + f"concat=n={n}:v=0:a=1[a]",
           "-map", "[a]",
           *(  ["-c:a", "libmp3lame", "-b:a", "64k"] if ext == "mp3"
               else ["-c:a", "pcm_s16le"] ),
           str(out_path)]
    subprocess.run(cmd, check=True)
    for p in clip_by_k.values():
        p.unlink(missing_ok=True)


async def read_aloud(lines, voices, outdir: Path, pause_ms: int, engine="edge",
                     chapters=None, keep_lines=False, progress=None):
    # progress(current, total, character_name) — optional callback used by the
    # web UI for live progress. Never allowed to break a run.
    def _tick(i, who):
        if progress is not None:
            try:
                progress(i, len(lines), who)
            except Exception:
                pass
    ext = "mp3" if engine == "edge" else "wav"
    outdir.mkdir(parents=True, exist_ok=True)
    for old in list(outdir.glob("*.mp3")) + list(outdir.glob("*.wav")):
        old.unlink()
    paths = []
    for i, (name, text, is_pov) in enumerate(lines, 1):
        safe = re.sub(r"[^\w]", "_", name)
        p = outdir / f"{i:03d}_{safe}.{ext}"
        label = (f"[{i:03d}] {name} (in their head, {voices[name]}): {text[:60]}" if is_pov
                 else f"[{i:03d}] {name} ({voices[name]}): {text[:60]}")
        print(label)
        _tick(i, name)
        segs = split_directions(text)
        simple = len(segs) == 1 and segs[0][0] == "say"
        if not simple:
            total = sum(ms for kind, ms in segs if kind == "pause")
            print(f"        (directions -> {total / 1000:.1f} s of real silence)")
        if engine == "edge":
            import edge_tts
            if is_pov:
                kwargs = dict(rate=HEAD_RATE, pitch=HEAD_PITCH)
            elif name != NARRATOR:
                kwargs = dict(rate=DIALOGUE_RATE)
            else:
                kwargs = {}
            clips = []
            for k, (kind, val) in enumerate(segs):
                if kind != "say":
                    continue
                out = p if simple else outdir / f"{i:03d}_seg{k}.{ext}"
                for attempt in range(5):
                    try:
                        await edge_tts.Communicate(val, voices[name], **kwargs).save(str(out))
                        break
                    except Exception as e:
                        if attempt == 4:
                            raise
                        print(f"        (retry {attempt + 1}: server hiccup, waiting...)")
                        await asyncio.sleep(2 * (attempt + 1))
                clips.append((k, out))
            # Be polite to the TTS servers: a beat between lines avoids throttling.
            if i < len(lines):
                await asyncio.sleep(1)
        else:
            length_scale = (PIPER_HEAD_SCALE if is_pov
                            else PIPER_DIALOGUE_SCALE if name != NARRATOR
                            else 1.0)
            clips = []
            for k, (kind, val) in enumerate(segs):
                if kind != "say":
                    continue
                out = p if simple else outdir / f"{i:03d}_seg{k}.{ext}"
                _piper_synth(val, voices[name], out, length_scale)
                clips.append((k, out))
        if not simple:
            await _stitch_line(p, segs, dict(clips), ext)
        if is_pov:
            _apply_echo(p)
        paths.append(p)
    if not chapters:
        # One combined file with breath-like pauses between lines; the pause
        # after a narration line is doubled so it feels like a scene breath.
        full = _combine_with_ffmpeg(paths, lines, pause_ms, ext, outdir)
        print(f"\nDone. {len(paths)} lines. Combined audio: {full}")
        return [full]
    # Chapter mode: one file per chapter; the per-line files are cleaned up
    # afterwards unless keep_lines was asked for.
    files = []
    for ci, (heading, start) in enumerate(chapters):
        end = len(lines) if ci + 1 >= len(chapters) else chapters[ci + 1][1]
        ch_paths = paths[start:end]
        if not ch_paths:
            continue
        title = re.sub(r"^(?:prologue|epilogue|chapter|part|book|section|act)\b[\s.,:\-–—]*",
                       "", heading or "", flags=re.IGNORECASE).strip()
        title = re.sub(r"^(?:\d+|[IVXLCDM]+)(?=[\s.,:\-–—])[\s.,:\-–—]*", "", title)
        title = re.sub(r"[\\/:*?\"<>|]", "", title)   # keep the filename Windows-safe
        title = re.sub(r"\s+", "_", title[:40]).strip("_-") or f"Chapter_{ci + 1}"
        fname = f"ch{ci + 1:02d}_{title}.{ext}"
        files.append(_combine_with_ffmpeg(ch_paths, lines[start:end], pause_ms,
                                          ext, outdir, name=fname))
    if not keep_lines:
        for p in paths:
            p.unlink(missing_ok=True)
    print(f"\nDone. {len(files)} chapter file(s).")
    return files


def run_mike(script_text, outdir, pause_ms=600, engine="edge",
             split_chapters=False, keep_lines=False, cli_overrides=None,
             progress=None):
    """Run the whole pipeline on a script given as text. Returns output files."""
    lines, file_overrides, chapters = parse_script_text(script_text)
    if not lines:
        raise ValueError("No readable lines found in the script.")
    overrides = dict(cli_overrides or {})
    for k, v in file_overrides.items():
        overrides.setdefault(k, v)   # command line / API wins over script tags
    if split_chapters and not chapters:
        print("  (no chapter headings like 'Chapter 3: ...' or '---' separators "
              "found — reading it as one file)")
    if engine == "piper":
        for _n, _v in list(overrides.items()):
            if "neural" in _v.lower():
                print(f"  (skipping voice tag '{_n} = {_v}': that's an edge-tts name)")
                del overrides[_n]
        pool = [v for v in _piper_local_models() if v != NARRATOR_VOICE_PIPER]
        auto_cast = {n for n, _, _ in lines if n != NARRATOR and n not in overrides}
        # Voices that must exist on disk: every tagged one + the narrator's.
        wanted = list(dict.fromkeys(list(overrides.values())
                                    + [NARRATOR_VOICE_PIPER]))
        missing = [v for v in wanted if not Path(v + ".onnx").exists()]
        need = max(0, len(auto_cast) - len(pool))
        if missing or need:
            if need:
                print(f"  (cast needs {len(auto_cast)} voices; only {len(pool)} "
                      f"local models on disk — downloading more...)")
            if missing:
                print(f"  (voices not on disk yet: {', '.join(missing)})")
            try:
                extras = []
                if need:
                    en = _fetch_piper_en_voices()
                    skip = set(pool) | set(missing) | {NARRATOR_VOICE_PIPER}
                    extras = [v for v in en if v not in skip][:need]
                for v in missing + extras:
                    print(f"    downloading {v} ...")
                    _piper_download(v)
                pool += [v for v in extras if v != NARRATOR_VOICE_PIPER]
            except Exception as e:
                print(f"  (couldn't download extra voices: {e} "
                      f"— some characters will share)")
        voices = assign_voices(lines, overrides, pool, NARRATOR_VOICE_PIPER)
    else:
        pool = list(VOICE_POOL)
        auto_cast = {n for n, _, _ in lines if n != NARRATOR and n not in overrides}
        if len(auto_cast) > len(pool):
            print(f"  (cast needs {len(auto_cast)} voices, built-in pool has {len(pool)} — fetching extras...)")
            try:
                all_en = asyncio.run(fetch_edge_pool())
                skip = set(pool) | {NARRATOR_VOICE} | set(overrides.values())
                added = [v for v in all_en if v not in skip]
                pool += added
                print(f"  (added {len(added)} extra voices from Microsoft)")
            except Exception as e:
                print(f"  (couldn't fetch extra voices: {e} — some characters will share)")
        voices = assign_voices(lines, overrides, pool)

    print("=== Mike's cast ===")
    for name, voice in voices.items():
        print(f"  {name:20} -> {voice}")
    print()
    return asyncio.run(read_aloud(
        lines, voices, Path(outdir), pause_ms, engine,
        chapters=chapters if split_chapters else None, keep_lines=keep_lines,
        progress=progress))


# ------------------------------------------------------------------ web mode --

WEB_PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>Mike</title>
<style>
 body{background:#14161a;color:#e8e6e3;font-family:Segoe UI,Arial,sans-serif;max-width:900px;margin:2rem auto;padding:0 1rem}
 h1{font-weight:300} textarea{width:100%;height:260px;background:#1d2026;color:#e8e6e3;border:1px solid #333;border-radius:6px;font-family:Consolas,monospace;padding:.6rem;box-sizing:border-box}
 input[type=text]{background:#1d2026;color:#e8e6e3;border:1px solid #333;border-radius:6px;padding:.5rem;width:100%;box-sizing:border-box}
 button{background:#4a7dff;color:white;border:0;border-radius:6px;padding:.6rem 1.2rem;font-size:1rem;cursor:pointer}
 pre{background:#0d0f13;border:1px solid #262a31;border-radius:6px;padding:.8rem;height:240px;overflow:auto;font-size:.85rem;white-space:pre-wrap}
 label{display:block;margin:.7rem 0 .3rem} a{color:#8ab4ff} code{background:#1d2026;padding:.1rem .3rem;border-radius:3px}
</style></head><body>
<h1>Mike <small style="font-weight:300">— the script reader</small></h1>
<p>Paste a script or story below. Format: <code>Character: line</code>, plain lines are narration,
<code>(Name)</code> lines are inner thoughts. Chapters start with a line like <code>Chapter 3: Title</code>.</p>
<label>Story / script</label><textarea id="ta" placeholder="Chapter 1: Dawn&#10;Captain Nova: We're out of fuel.&#10;The engines coughed and died."></textarea>
<label>Save audio to (folder)</label><input type="text" id="od" placeholder="web_output (next to mike.py)">
<label><input type="checkbox" id="ch" checked style="width:auto"> Split into one audio file per chapter</label>
<button onclick="go()">Read it aloud</button>
<p id="st"></p><pre id="log"></pre><ul id="files"></ul>
<details><summary>Feeding Mike from another AI (HTTP)</summary>
<pre>POST http://127.0.0.1:PORT/generate
  JSON body: {"script": "the story text",
              "output_dir": "C:/Users/you/Desktop/audio",
              "split_chapters": true,
              "pause_ms": 600}
or POST the raw story text as the body (no JSON needed).
Then GET /status/JOBID until state is \"done\"; files[] lists the audio.</pre></details>
<script>
let job=null,timer=null;
const st=document.getElementById("st"),logEl=document.getElementById("log"),filesEl=document.getElementById("files");
function go(){
 st.textContent="Sending to Mike..."; logEl.textContent=""; filesEl.innerHTML="";
 fetch("/generate",{method:"POST",headers:{"Content-Type":"application/json"},
  body:JSON.stringify({script:document.getElementById("ta").value,
   output_dir:document.getElementById("od").value||undefined,
   split_chapters:document.getElementById("ch").checked})})
 .then(r=>r.json()).then(j=>{
   if(j.error){st.textContent="Error: "+j.error;return;}
   job=j.job;poll();
 }).catch(e=>st.textContent="Request failed: "+e);
}
function poll(){
 fetch("/status/"+job).then(r=>r.json()).then(j=>{
  logEl.textContent=j.log; logEl.scrollTop=logEl.scrollHeight;
  if(j.state==="running"){timer=setTimeout(poll,1000);return;}
  clearTimeout(timer);
  if(j.state==="error")st.textContent="Mike hit a snag: "+j.error;
  else{st.textContent="Done! Your audio files:";
   filesEl.innerHTML=j.files.map(f=>'<li><a href="'+f.url+'" download>'+f.name+'</a></li>').join("");}
 });
}
</script></body></html>
"""


class _Job:
    def __init__(self, jid):
        self.id = jid
        self.state = "running"      # running | done | error
        self.log_lines = []
        self.files = []
        self.error = None
        self.outdir = Path(".")
        self.script_text = ""
        self.split_chapters = False
        self.pause_ms = 600
        self.lock = threading.Lock()


JOBS = {}
_job_seq = [0]
_jobs_lock = threading.Lock()


class _Tee:
    """stdout that also records lines into a job's log (last 300 kept)."""
    def __init__(self, job):
        self.job = job
        self._buf = ""
        self._real = None

    def _target(self):
        if self._real is None:
            real = getattr(sys, "__stdout__", None) or sys.stdout
            if real is None:  # detached process with no console at all
                real = open(os.devnull, "w", encoding="utf-8")
            self._real = real
        return self._real

    def write(self, s):
        if not s:
            return 0
        try:
            self._target().write(s)
        except Exception:
            pass  # a dead console must never kill a generation
        self._buf += s
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            with self.job.lock:
                self.job.log_lines.append(line)
                if len(self.job.log_lines) > 300:
                    del self.job.log_lines[:len(self.job.log_lines) - 300]
        return len(s)

    def flush(self):
        try:
            self._target().flush()
        except Exception:
            pass


def _job_worker(job):
    import contextlib
    try:
        with contextlib.redirect_stdout(_Tee(job)):
            files = run_mike(job.script_text, job.outdir,
                             pause_ms=job.pause_ms, engine="edge",
                             split_chapters=job.split_chapters)
        with job.lock:
            job.files = [str(f) for f in files]
            job.state = "done"
    except Exception as e:
        with job.lock:
            job.error = str(e) or repr(e)
            job.state = "error"


def _new_job(script_text, outdir, split_chapters, pause_ms=600):
    with _jobs_lock:
        _job_seq[0] += 1
        job = _Job(f"j{_job_seq[0]}")
        JOBS[job.id] = job
    job.outdir = Path(outdir)
    job.script_text = script_text
    job.split_chapters = bool(split_chapters)
    job.pause_ms = int(pause_ms or 600)
    threading.Thread(target=_job_worker, args=(job,), daemon=True).start()
    return job.id


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/":
            page = WEB_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)
        elif u.path.startswith("/status/"):
            job = JOBS.get(u.path.rsplit("/", 1)[-1])
            if job is None:
                return self._json({"error": "unknown job"}, 404)
            with job.lock:
                payload = {
                    "state": job.state,
                    "error": job.error,
                    "log": "\n".join(job.log_lines[-150:]),
                    "files": [{"name": Path(f).name,
                               "url": "/file?path=" + quote(str(f))}
                              for f in job.files],
                }
            self._json(payload)
        elif u.path == "/file":
            q = parse_qs(u.query)
            p = Path(q.get("path", [""])[0]).resolve()
            allowed = any(
                str(p).startswith(str(Path(j.outdir).resolve()) + os.sep)
                for j in JOBS.values())
            if not allowed or not p.is_file():
                return self._json({"error": "not found"}, 404)
            data = p.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type",
                             "audio/mpeg" if p.suffix == ".mp3"
                             else "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        if urlparse(self.path).path != "/generate":
            return self._json({"error": "unknown endpoint — POST a story to /generate"}, 404)
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        ctype = (self.headers.get("Content-Type") or "").lower()
        payload = {}
        if "json" in ctype:
            try:
                payload = json.loads(body.decode("utf-8"))
            except Exception as e:
                return self._json({"error": f"bad JSON: {e}"}, 400)
        else:
            payload["script"] = body.decode("utf-8-sig", "replace")
        script = (payload.get("script") or "").strip()
        if not script:
            return self._json({"error": "no story text — send {\"script\": \"...\"}"}, 400)
        outdir = _clean_outdir(payload.get("output_dir")) or str(Path(__file__).resolve().parent / "web_output")
        try:
            jobid = _new_job(script, outdir,
                             bool(payload.get("split_chapters", True)),
                             int(payload.get("pause_ms") or 600))
        except Exception as e:
            return self._json({"error": str(e)}, 500)
        self._json({"job": jobid})


def start_web(port=8321, open_browser=True):
    srv = None
    for p in range(port, port + 10):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", p), _Handler)
            break
        except OSError:
            continue
    if srv is None:
        sys.exit("No free port found for Mike's web page.")
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    print(f"Mike's web page is up at {url}   (Ctrl+C to stop)")
    if open_browser:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


def main():
    ap = argparse.ArgumentParser(description="Mike reads your script with a voice per character.")
    ap.add_argument("script", nargs="?",
                    help="path to the script text file (omit to open Mike's web page)")
    ap.add_argument("--web", action="store_true",
                    help="start Mike's web page; your browser opens it automatically")
    ap.add_argument("--port", type=int, default=8321, help="web port (default: 8321)")
    ap.add_argument("-o", "--out", default="mike_output", help="output folder (default: mike_output)")
    ap.add_argument("-v", "--voice", action="append", default=[],
                    metavar='"Name=voiceId"', help="force a character's voice")
    ap.add_argument("--list-voices", action="store_true", help="print available voices and exit")
    ap.add_argument("--pause", type=int, default=600,
                    help="silence between lines in the combined file, ms "
                         "(default: 600; doubled after narration lines)")
    ap.add_argument("--engine", choices=["edge", "piper"], default="edge",
                    help="TTS engine: edge = Microsoft neural (online), "
                         "piper = fully local (offline)")
    ap.add_argument("--chapters", action="store_true",
                    help="books: one audio file per chapter instead of one combined file")
    ap.add_argument("--keep-lines", action="store_true",
                    help="with --chapters, keep the individual line files too")
    args = ap.parse_args()

    if args.list_voices:
        if args.engine == "piper":
            local = set(_piper_local_models())
            print("on disk here:")
            for v in sorted(local):
                print(f"  {v}")
            try:
                en = _fetch_piper_en_voices()
                print("\ndownloadable English (medium):")
                for v in en:
                    mark = "  (already here)" if v in local else ""
                    print(f"  {v}{mark}")
            except Exception as e:
                print(f"\n(couldn't fetch the remote list: {e})")
        else:
            import edge_tts
            vs = asyncio.run(edge_tts.list_voices())
            for v in vs:
                if v["Locale"].startswith("en-"):
                    print(f"{v['ShortName']:28} {v['Gender']:6} {v['Locale']}")
        return

    overrides = {}
    for item in args.voice:
        name, _, voice = item.partition("=")
        if not voice:
            sys.exit(f"Bad --voice '{item}', expected Name=voiceId")
        overrides[name] = voice

    if args.web or not args.script:
        start_web(args.port)
        return

    text = Path(args.script).read_text(encoding="utf-8-sig")
    outdir_cli = _clean_outdir(args.out) or "mike_output"
    run_mike(text, outdir_cli, pause_ms=args.pause, engine=args.engine,
             split_chapters=args.chapters, keep_lines=args.keep_lines,
             cli_overrides=overrides)


if __name__ == "__main__":
    main()
