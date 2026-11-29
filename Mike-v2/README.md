# 🎭 Mike — the script reader

**Mike reads a story or screenplay, gives every character their own distinct voice,
and reads it aloud as audio** — one MP3 per line *and* one combined track you can
listen to like an audiobook.

Mike is a small Python program (two files, no build step) that runs entirely on
your own machine. He needs only Python, `ffmpeg`, and an internet connection for
the default Microsoft neural voices (or nothing at all if you use the local Piper
engine).

---

## What Mike can do

- **A voice per character** — auto-assigned from a pool of natural Microsoft
  "Multilingual" neural voices; big casts automatically pull in more voices so
  nobody repeats. Every assignment can be overridden from the script or the CLI.
- **Speaker detection in unlabeled prose** — feed him plain novel text with
  quoted dialogue (`\"...\", she said` / `He replied: \"...\"`) and Mike figures out
  who is speaking from the speech tags, falling back to two-speaker alternation
  when a quote has no tag at all. No labels required.
- **POV "head voice"** — lines written as `(Character) inner thought` are spoken
  in that character's own voice, slightly slower and lower, with a soft hollow
  echo tail so it sounds like it's inside their head.
- **Real pauses** — `(long pause)`, `(beat)`, `(silence)` inside any line become
  actual silence at that spot, not words spoken out loud.
- **Books mode** — `--chapters` splits long texts into one audio file per chapter
  (lines starting with *Chapter / Part / Book / Section / Act / Prologue /
  Epilogue* start a new chapter; otherwise Mike falls back to `---` / `***`
  separator lines). Characters keep the same voice across chapters.
- **Two TTS engines** — `edge` (Microsoft neural voices, online, free, default)
  and `piper` (fully local/offline; missing models are downloaded once).
- **Three ways to drive him** — a full web interface with per-character voice
  pickers and live samples, a command line, and a localhost JSON API for piping
  stories in from another program or AI.
- **Sturdy runs** — built-in retries on lines where Microsoft's servers hiccup,
  so long jobs don't die mid-book.

## Requirements

| What | Why |
|---|---|
| **Python 3.9+** (64-bit) | the program itself |
| **ffmpeg** on your PATH | hollow-echo effect + stitching lines into the combined track |
| Internet connection | only for the default `edge` engine and voice lists |

Install ffmpeg if you don't have it:

```powershell
winget install Gyan.FFmpeg        # Windows
brew install ffmpeg               # macOS
sudo apt install ffmpeg           # Linux
```

(Then open a new terminal.)

## Quick start (Windows)

1. Get this folder (clone or download it).
2. Double-click **`web.bat`** — your browser opens `http://127.0.0.1:8080`.
   *(The first run uses the `.venv` in the folder if present, otherwise your
   system Python. To create the venv once:
   `python -m venv .venv && .venv\Scripts\python -m pip install -r requirements.txt`)*
3. Paste your script (or import a `.txt` / `.md` / `.docx`), check the cast,
   click **Generate**, listen.

### Quick start (any OS, from a terminal)

```bash
python -m venv .venv                       # Windows: .venv\Scripts\activate to enter
source .venv/bin/activate                  # (Windows: .venv\Scripts\activate)
pip install -r requirements.txt

python mike_web.py                        # full web interface -> http://127.0.0.1:8080
# or the command line:
python mike.py sample_script.txt          # audio lands in mike_output/
```

## Script format

Each non-empty line of a script file is one of:

```text
Character: their line of dialogue        <- labels also work with "-", "—" or a tab
(Character) inner narration              <- POV: spoken in that character's voice,
                                             slower/lower, with the head-echo
plain text lines                         <- Narration (the narrator's voice)
Romeo said, \"A rose by any other name.\"  <- unlabeled prose: Mike detects the speaker
```

Extra syntax:

| Syntax | Effect |
|---|---|
| `(long pause)` | 1.5 s of real silence at that spot in the line |
| `(beat)` / `(pause)` / `(silence)` | 0.7 s of real silence |
| `# voice: Alice = en-US-JennyNeural` | force a character's voice (anywhere before they speak) |
| `Chapter 3: The Long Road` | starts a new chapter file when running in books mode (`--chapters`) |

A few notes:
- If the cast is bigger than Mike's built-in pool of 12 voices, he pulls more
  English voices from Microsoft's full list so everyone still gets their own.
- For Piper: any voice you tag that isn't on disk yet gets downloaded
  automatically, and if the cast outgrows the local models Mike downloads more
  English Piper voices until everyone has one of their own.
- `sample_script.txt` in this folder is a small working example; see
  `examples/book_sample_huck_finn_ch1.txt` for plain novel prose (public domain)
  to try books mode and speaker detection on.

## Command line reference

```text
python mike.py                          # open Mike's web page (browser opens itself)
python mike.py script.txt               # read a file from the command line
python mike.py script.txt -o outdir     # choose where the audio is saved
python mike.py script.txt --chapters    # books: one MP3 per chapter
python mike.py script.txt --keep-lines  # with --chapters, keep per-line files too
python mike.py script.txt --voice "Alice=en-US-JennyNeural"   # force a voice (repeatable)
python mike.py script.txt --list-voices # browse every available voice
python mike.py script.txt --pause 800   # silence between lines in the combined file (ms)
python mike.py script.txt --engine piper# fully local/offline engine
python mike.py --web --port 9000        # web page on another port
```

Output: one `NNN_Character.mp3` per line **plus** `mike_full.mp3`, the whole
script stitched together with natural pauses between lines (longer pause after
narration). With `--chapters` you get one file per chapter instead.

## The web interface (`mike_web.py`)

Double-click `web.bat` (or `python mike_web.py`) and open `http://127.0.0.1:8080`.

- **Import** your script by choosing a file (`.txt`, `.md`, `.docx`) or pasting it.
- Mike lists every character with fields for what you know about them (gender,
  age, accent…) and a **drop-down of every voice**. Picking a voice speaks a
  sample so you can hear it; the **Suggest** button auto-picks a fitting unused
  voice. Every character gets a distinct voice by default.
- When the cast is happy, hit **Generate the scene** — Mike runs his full
  pipeline (POV hollow echo, pauses, combined track). Audio lands in
  `mike_web_output/` next to the folder, with a player for every line on the page.

## Feeding Mike from another program or AI

While Mike's simple web/API server is running (`python mike.py`, port **8321**):

```bash
curl -X POST http://127.0.0.1:8321/generate \
     -H "Content-Type: application/json" \
     -d '{"script": "Alice: Hello there.\nBob: Hi Alice.", "output_dir": "out", "pause_ms": 600}'
```

- JSON body: `{"script": "...", "output_dir": "...", "split_chapters": true, "pause_ms": 600}`
  (raw story text as the body works too).
- The response gives you a job id; poll `GET /status/<job>` to watch progress.

This is the intended way to pipe a story out of any other AI/program straight
into audio, with no human in the loop.

## Engines

| | `edge` (default) | `piper` |
|---|---|---|
| Where it runs | Microsoft's servers (free, needs internet) | fully local & offline |
| Quality | excellent neural prosody | very good, lighter models |
| Voices | hundreds of Microsoft neural voices | Piper voice models, auto-downloaded from HuggingFace on first use |
| Install | included in `requirements.txt` | add `piper-tts` to your environment |

Switch with `--engine piper` (CLI) — the web page uses `edge`.

## Project layout

```
mike.py            Mike himself: engine + parser + speaker detection + CLI + simple web/API mode
mike_web.py        the full web interface (import, cast editor, voice pickers)
sample_script.txt  a small example script to try
examples/          sample book text for books mode / speaker detection
requirements.txt   Python dependencies (edge-tts; piper-tts optional)
run.bat            Windows launcher for command-line runs
web.bat            Windows launcher for the web interface
```

## Troubleshooting

- **"No audio was received"** — Microsoft's servers occasionally hiccup; Mike
  retries each line automatically. If a run still fails, just rerun it.
- **Echo/combined file not working** — `ffmpeg` isn't on your PATH. Install it
  (see Requirements) and open a new terminal.
- **Weird folder-name error when I paste an output path** — Mike now strips
  stray quotes from pasted paths; if you still hit it, type the path without
  surrounding quotes.
- **Port already in use** — run `python mike.py --web --port 9000` (or edit
  `PORT` at the top of `mike_web.py`).

## Ideas / contributing

Mike is intentionally small and readable — two files, standard library plus one
package. If you want to help, good first targets:

- **More engines** — a clean adapter for XTTS, Coqui, Bark, or ElevenLabs would
  slot into `read_aloud()`'s engine switch.
- **Emotion tags** — `(angry)`, `(whisper)` style directions mapped to SSML
  prosody (rate/pitch/volume) in the edge engine.
- **Longer-context speaker tracking** — the current detector remembers the last
  two named speakers; a sliding window or per-scene cast would improve long prose.
- **Multilingual casts** — voice pools are English-only right now.
- **Progress UI / job queue** in `mike_web.py` (the API already reports progress).
- **Docker image / HuggingFace Space** so it runs with zero local setup.
- **Tests** — `test_speakers.py` (Romeo & Juliet benchmark) is a good pattern:
  known-truth text in, score attribution out.

Pull requests and issues are welcome. Keep the two-file layout; if a feature
needs more than ~100 lines of its own, discuss it in an issue first.

## License

MIT — see `LICENSE`. Microsoft/Piper voice models are governed by their own
licenses (see microsoft/edge-tts and rhasspy/piper on GitHub). Sample book text
is public domain (Mark Twain).
