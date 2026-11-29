#!/usr/bin/env python3
"""
MIKE — web interface.

A little local web app (http://127.0.0.1:8080) around the same engine that
powers the mike.py command line:

  * import a script (.txt, .md, or .docx) or paste the text directly
  * Mike lists every character he found, with fields for what you know
    about them (gender, age, race/ethnicity, accent) and a drop-down of
    every available voice
  * picking a voice speaks "I am a sample of this voice." in that voice
  * when the cast is happy, Generate runs Mike's full pipeline (POV hollow
    echo, pauses, combined track) and gives you a player for every line

Run:
    python mike_web.py            # then open http://127.0.0.1:8080
"""
import asyncio
import base64
import io
import json
import re
import sys
import threading
import xml.etree.ElementTree as ET
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import mike  # the command-line engine, reused as-is

HOST, PORT = "127.0.0.1", 8080
BASE = Path(__file__).resolve().parent
SAMPLE_DIR = BASE / "web_samples"
OUTPUT_DIR = BASE / "mike_web_output"
SAMPLE_TEXT = "I am a sample of this voice."

_voice_cache = None
_voice_lock = threading.Lock()
_generate_lock = threading.Lock()


# ---------------------------------------------------------------- voices ---
def get_voices():
    """All edge-tts voices (name/gender/locale), fetched once, cached."""
    global _voice_cache
    if _voice_cache is None:
        with _voice_lock:
            if _voice_cache is None:
                import edge_tts
                vs = asyncio.run(edge_tts.list_voices())
                _voice_cache = sorted(
                    ({"id": v["ShortName"],
                      "gender": v.get("Gender", ""),
                      "locale": v.get("Locale", ""),
                      "name": v.get("FriendlyName") or v["ShortName"]}
                     for v in vs),
                    key=lambda d: (d["locale"].split("-")[0].lower(),
                                   d["locale"], d["id"]))
    return _voice_cache


def make_sample(voice_id):
    """MP3 of SAMPLE_TEXT spoken by voice_id, generated once and cached."""
    if not re.fullmatch(r"[A-Za-z0-9\-_.]+", voice_id or ""):
        raise ValueError("bad voice id")
    SAMPLE_DIR.mkdir(exist_ok=True)
    p = SAMPLE_DIR / (re.sub(r"[^\w\-]", "_", voice_id) + ".mp3")
    if not p.exists():
        import edge_tts
        tmp = p.with_suffix(".part")
        asyncio.run(edge_tts.Communicate(SAMPLE_TEXT, voice_id).save(str(tmp)))
        tmp.replace(p)
    return p


# ---------------------------------------------------------- script import ---
def extract_text(filename, data):
    """Turn uploaded bytes into plain text. .docx needs no extra package:
    it's a zip whose word/document.xml holds the paragraphs."""
    low = (filename or "").lower()
    if low.endswith(".docx"):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                xml_data = z.read("word/document.xml")
        except (zipfile.BadZipFile, KeyError):
            raise ValueError("That .docx file looks damaged.") from None
        ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        root = ET.fromstring(xml_data)
        paras = []
        for p_el in root.iter(ns + "p"):
            paras.append("".join(t.text or "" for t in p_el.iter(ns + "t")))
        return "\n".join(paras)
    if low.endswith(".doc"):
        raise ValueError("Old binary .doc isn't supported — resave the file "
                         "as .docx or .txt and try again.")
    for enc in ("utf-8-sig", "utf-8", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    raise ValueError("Couldn't read that file as text.")


def parse_upload(filename, data):
    """Uploaded script -> lines, overrides, suggested voice per character."""
    text = extract_text(filename, data)
    tmp = BASE / "_mike_import_tmp.txt"
    tmp.write_text(text, encoding="utf-8")
    try:
        lines, overrides, _chapters = mike.parse_script(tmp)  # (lines, overrides, chapters)
    finally:
        tmp.unlink()
    if not lines:
        raise ValueError("No readable lines found — make sure each line is "
                         "'Character: dialogue'.")
    suggested = mike.assign_voices(lines, overrides)
    chars = []
    for name, _, _ in lines:
        if name not in [c["name"] for c in chars]:
            chars.append({"name": name, "lines": 0, "pov": 0})
    for c in chars:
        c["lines"] = sum(1 for n, _, _ in lines if n == c["name"])
        c["pov"] = sum(1 for n, _, p in lines if n == c["name"] and p)
    return {"lines": [{"name": n, "text": t, "pov": p} for n, t, p in lines],
            "overrides": overrides,
            "characters": chars,
            "suggested": suggested}


_STATUS = {"running": False, "current": 0, "total": 0, "who": ""}

def _tick(i, total, who):
    _STATUS["current"], _STATUS["total"], _STATUS["who"] = i, total, who

def run_generation(lines, voices, pause_ms):
    with _generate_lock:
        OUTPUT_DIR.mkdir(exist_ok=True)
        tuples = [(l["name"], l["text"], bool(l.get("pov"))) for l in lines]
        missing = [n for n in {t[0] for t in tuples} if n not in voices]
        if missing:
            raise ValueError("No voice chosen for: " + ", ".join(missing))
        _STATUS.update(running=True, current=0, total=len(tuples), who="")
        try:
            asyncio.run(mike.read_aloud(tuples, voices, OUTPUT_DIR, pause_ms,
                                        engine="edge", progress=_tick))
        finally:
            _STATUS["running"] = False
    files = sorted(p.name for p in OUTPUT_DIR.glob("*.mp3")
                   if p.name != "mike_full.mp3")
    return {"files": [f"/audio/{n}" for n in files],
            "combined": "/audio/mike_full.mp3"}


# --------------------------------------------------------------- the page ---
PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8">
<title>Mike — script reader</title>
<style>
  :root { --bg:#14161c; --panel:#1d2029; --line:#2a2f3d; --text:#e8eaf0;
           --dim:#9aa3b5; --accent:#5b8cff; }
  * { box-sizing:border-box; }
  body { margin:0; background:var(--bg); color:var(--text);
         font:15px/1.5 system-ui, sans-serif; }
  header { padding:18px 24px; border-bottom:1px solid var(--line);
           display:flex; align-items:baseline; gap:12px; }
  header h1 { margin:0; font-size:20px; }
  header span { color:var(--dim); font-size:13px; }
  main { display:grid; grid-template-columns:minmax(340px, 460px) 1fr;
         gap:0; min-height:calc(100vh - 58px); }
  section { padding:20px 24px; overflow-y:auto; max-height:calc(100vh - 58px); }
  #left { border-right:1px solid var(--line); }
  h2 { font-size:13px; text-transform:uppercase; letter-spacing:.08em;
       color:var(--dim); margin:0 0 10px; }
  textarea { width:100%; height:110px; background:var(--panel); color:var(--text);
             border:1px solid var(--line); border-radius:8px; padding:10px;
             font:13px/1.4 ui-monospace, monospace; resize:vertical; }
  .row { display:flex; gap:10px; align-items:center; flex-wrap:wrap; margin-top:10px; }
  button { background:var(--accent); border:0; color:#fff; padding:8px 14px;
           border-radius:8px; font-size:14px; cursor:pointer; }
  button.secondary { background:transparent; border:1px solid var(--line);
                     color:var(--dim); }
  input[type=file] { display:none; }
  .filelabel { border:1px dashed var(--line); border-radius:8px; padding:10px 14px;
               color:var(--dim); cursor:pointer; font-size:13px; display:inline-block; }
  .filelabel:hover { border-color:var(--accent); color:var(--text); }
  .card { background:var(--panel); border:1px solid var(--line); border-radius:10px;
          padding:14px 16px; margin-bottom:12px; }
  .card h3 { margin:0 0 4px; font-size:15px; display:flex; justify-content:space-between; }
  .card .meta { color:var(--dim); font-size:12px; margin-bottom:8px; }
  .attrs { display:grid; grid-template-columns:repeat(3, 1fr); gap:6px 10px;
           margin:8px 0; }
  .attrs label { font-size:11px; color:var(--dim); display:block; }
  select, input[type=text] { width:100%; background:#12141a; color:var(--text);
          border:1px solid var(--line); border-radius:6px; padding:5px 6px;
          font-size:13px; }
  select optgroup, select option { background:#12141a; color:var(--text); }
  .voice-row { display:flex; gap:8px; align-items:center; margin-top:8px; }
  .voice-row select { flex:1; }
  .voicelabel { display:block; font-size:11px; color:var(--dim); margin:10px 0 2px; }
  audio { width:100%; margin-top:6px; }
  .line-name { font-size:12px; color:var(--dim); }
  .pov-tag { color:var(--accent); font-size:11px; }
  #status { min-height:18px; font-size:13px; color:var(--dim); margin-top:8px; }
  .err { color:#ff7b7b; }
  a.dl { color:var(--accent); font-size:13px; }
</style></head><body>
<header><h1>&#127908; Mike</h1><span>the script reader &mdash; local, at 127.0.0.1:8080</span></header>
<main>
  <section id="left">
    <h2>1 &middot; Import your script</h2>
    <label class="filelabel" for="file">Choose a file (.txt, .md, .docx)&hellip;</label>
    <input type="file" id="file" accept=".txt,.md,.docx,text/plain" onchange="importFile()">
    <div class="row"><span style="color:var(--dim);font-size:12px">&mdash; or paste it &mdash;</span></div>
    <textarea id="paste" placeholder="Captain Nova: You're late.&#10;Juno: Traffic on the ring road."></textarea>
    <div class="row">
      <button onclick="importFile()">Import file</button>
      <button class="secondary" onclick="importPaste()">Import pasted text</button>
    </div>
    <div id="status"></div>

    <h2 style="margin-top:26px">2 &middot; Cast the characters</h2>
    <div id="cast"><span style="color:var(--dim);font-size:13px">Import a script to see its characters.</span></div>
  </section>

  <section id="results">
    <h2>3 &middot; Generate</h2>
    <div class="row">
      <button id="genbtn" onclick="generate()" disabled>Generate the scene</button>
      <span style="color:var(--dim);font-size:12px">runs Mike's full pipeline (head-voice echo, pauses, combined track)</span>
    </div>
    <div id="out"></div>
  </section>
</main>

<script>
let VOICES = [];            // [{id,gender,locale,name}]
let LINES = [];             // [{name,text,pov}]
let CAST = {};              // name -> {voice, gender, locale}
const SAMPLE_AUDIO = new Audio();
const statusEl = document.getElementById("status");

function status(msg, isErr) {
  statusEl.innerHTML = msg ? '<span class="' + (isErr ? 'err' : '') + '">' + msg + '</span>' : "";
}

async function jfetch(url, opts) {
  const r = await fetch(url, opts);
  if (!r.ok) {
    let e = {};
    try { e = await r.json(); } catch (_) {}
    throw new Error(e.error || ("HTTP " + r.status));
  }
  return r.json();
}

async function init() {
  status("Loading voice list…");
  for (let i = 0; i < 4 && !VOICES.length; i++) {
    try { VOICES = await jfetch("/api/voices"); } catch (_) {}
    if (!VOICES.length) await new Promise(r => setTimeout(r, 800));
  }
  status(VOICES.length ? "" : "Couldn't load the voice list — check your internet and reload.", true);
}

function voiceOptions(selected) {
  const byLocale = {};
  for (const v of VOICES) (byLocale[v.locale] || (byLocale[v.locale] = [])).push(v);
  let html = "";
  for (const loc of Object.keys(byLocale).sort()) {
    html += '<optgroup label="' + loc + '">';
    for (const v of byLocale[loc])
      html += '<option value="' + v.id + '"' + (v.id === selected ? ' selected' : '') + '>' + v.name + ' (' + v.gender + ')</option>';
    html += '</optgroup>';
  }
  return html;
}

function importFile() {
  const f = document.getElementById("file").files[0];
  if (!f) { status("Pick a file first.", true); return; }
  const r = new FileReader();
  r.onload = () => importBytes(f.name, r.result.split(",")[1]);
  r.readAsDataURL(f);
}

function importBytes(filename, dataB64) {
  status("Importing…");
  jfetch("/api/import", {method: "POST", body: JSON.stringify({filename: filename, data: dataB64})})
    .then(buildCast)
    .catch(e => status("Import failed: " + e.message, true));
}

function importPaste() {
  const text = document.getElementById("paste").value;
  if (!text.trim()) { status("Nothing pasted.", true); return; }
  importBytes("pasted.txt", btoa(unescape(encodeURIComponent(text))));
}

async function buildCast(res) {
  if (!VOICES.length) { try { VOICES = await jfetch("/api/voices"); } catch (_) {} }
  LINES = res.lines;
  CAST = {};
  for (const c of res.characters)
    CAST[c.name] = { voice: res.suggested[c.name] || null, gender: "Any", locale: "" };
  const el = document.getElementById("cast");
  el.innerHTML = "";
  for (const c of res.characters) {
    const card = document.createElement("div");
    card.className = "card";
    card.innerHTML =
      '<h3><span>' + c.name + '</span></h3>' +
      '<div class="meta">' + c.lines + ' line' + (c.lines === 1 ? "" : "s") + (c.pov ? ' &middot; <span class="pov-tag">&#9727; ' + c.pov + ' inner-voice</span>' : "") + '</div>' +
      '<div class="attrs">' +
      '  <div><label>Gender</label><select data-a="gender"><option>Any</option><option>Female</option><option>Male</option></select></div>' +
      '  <div><label>Age</label><select data-a="age"><option>Any</option><option>Child</option><option>Young adult</option><option>Middle-aged</option><option>Senior</option></select></div>' +
      '  <div><label>Race / ethnicity</label><input type="text" data-a="race"></div>' +
      '  <div><label>Accent / locale</label><select data-a="locale"><option value="">Any</option></select></div>' +
      '</div>' +
      '<label class="voicelabel">Voice &mdash; click the list to choose; it speaks a sample</label>' +
      '<div class="voice-row"><select class="voicesel">' + voiceOptions(CAST[c.name].voice) + '</select>' +
      '  <button class="secondary" data-suggest="1">Suggest</button></div>';
    const sel = card.querySelector('[data-a=locale]');
    const locs = [];
    for (const v of VOICES) if (!locs.includes(v.locale)) locs.push(v.locale);
    for (const l of locs.sort()) sel.insertAdjacentHTML("beforeend", '<option>' + l + '</option>');
    card.querySelector('[data-a=gender]').onchange = e => { CAST[c.name].gender = e.target.value; };
    sel.onchange = e => { CAST[c.name].locale = e.target.value; };
    const vsel = card.querySelector(".voicesel");
    vsel.onchange = () => { CAST[c.name].voice = vsel.value; playSample(vsel.value); genbtnState(); };
    card.querySelector('[data-suggest]').onclick = () => suggest(c.name, card);
    el.appendChild(card);
  }
  document.getElementById("genbtn").disabled = false;
  status('Imported ' + res.lines.length + ' lines, ' + res.characters.length + ' characters. Pick voices — a sample speaks as you choose.');
}

function suggest(name, card) {
  const c = CAST[name];
  const used = new Set();
  for (const k in CAST) if (k !== name && CAST[k].voice) used.add(CAST[k].voice);
  const pool = VOICES.filter(v =>
    (c.gender === "Any" || v.gender.toLowerCase() === c.gender.toLowerCase()) &&
    (!c.locale || v.locale === c.locale) && !used.has(v.id));
  if (!pool.length) { status("No unused voice matches the gender/accent filters — widen them.", true); return; }
  const pick = pool[Math.floor(Math.random() * pool.length)];
  c.voice = pick.id;
  card.querySelector(".voicesel").value = pick.id;
  playSample(pick.id);
}

function genbtnState() {
  let ok = LINES.length > 0;
  if (ok) for (const k in CAST) if (!CAST[k].voice) ok = false;
  document.getElementById("genbtn").disabled = !ok;
}

function playSample(voiceId) {
  if (!voiceId) return;
  SAMPLE_AUDIO.src = "/api/sample?voice=" + encodeURIComponent(voiceId);
  SAMPLE_AUDIO.play().catch(() => {});
}

let pollTimer = null;
function stopPolling() {
  if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
}
async function generate() {
  const btn = document.getElementById("genbtn");
  btn.disabled = true;
  status("Generating… (one request per line, give it a moment)");
  stopPolling();
  pollTimer = setInterval(async () => {
    try {
      const s = await jfetch("/api/status");
      if (s.running && s.total)
        status("Generating… Line " + s.current + " of " + s.total + " (" + s.who + ")");
    } catch (e) {}
  }, 700);
  try {
    const voices = {};
    for (const k in CAST) voices[k] = CAST[k].voice;
    const res = await jfetch("/api/generate", {method: "POST", body: JSON.stringify({lines: LINES, voices: voices})});
    let html = '<div class="card"><h3><span>Full scene</span></h3>' +
      '<audio controls src="' + res.combined + '"></audio>' +
      '<div class="row"><a class="dl" href="' + res.combined + '" download>mike_full.mp3</a></div></div>';
    for (let i = 0; i < res.files.length; i++) {
      const l = LINES[i];
      if (!l) continue;
      html += '<div class="card"><h3><span>' + (i + 1) + '. ' + l.name + '</span>' +
        (l.pov ? '<span class="pov-tag">&#9727; in their head</span>' : '') + '</h3>' +
        '<div class="line-name">' + l.text.slice(0, 90) + (l.text.length > 90 ? "…" : "") + '</div>' +
        '<audio controls src="' + res.files[i] + '"></audio></div>';
    }
    document.getElementById("out").innerHTML = html;
    status("Done — players are above. Inner-voice lines carry the hollow echo.");
  } catch (e) {
    status("Generate failed: " + e.message, true);
  } finally {
    stopPolling();
    btn.disabled = false;
  }
}

init();
</script></body></html>
"""


# --------------------------------------------------------------- the server ---
class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json", extra=None):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj, code=200):
        self._send(code, obj)

    def _err(self, msg, code=400):
        self._json({"error": str(msg)}, code)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/":
            self._send(200, PAGE.encode(), "text/html; charset=utf-8")
        elif u.path == "/api/voices":
            try:
                self._json(get_voices())
            except Exception as e:
                self._err(f"could not fetch voices (internet?): {e}")
        elif u.path == "/api/status":
            self._json(_STATUS)
        elif u.path == "/api/sample":
            voice = parse_qs(u.query).get("voice", [""])[0]
            try:
                p = make_sample(voice)
                self._send(200, p.read_bytes(), "audio/mpeg",
                           {"Cache-Control": "public, max-age=86400"})
            except Exception as e:
                self._err(str(e))
        elif u.path.startswith("/audio/"):
            name = Path(u.path[len("/audio/"):]).name  # no traversal possible
            p = OUTPUT_DIR / name
            if p.is_file():
                self._send(200, p.read_bytes(), "audio/mpeg")
            else:
                self._err("not found", 404)
        else:
            self._err("not found", 404)

    def do_POST(self):
        u = urlparse(self.path)
        try:
            n = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self._err("bad JSON body")
        if u.path == "/api/import":
            try:
                data = base64.b64decode(body.get("data", ""))
                self._json(parse_upload(body.get("filename", "script.txt"), data))
            except ValueError as e:
                self._err(str(e))
            except Exception as e:
                self._err(f"import failed: {e}", 500)
        elif u.path == "/api/generate":
            try:
                lines = body.get("lines") or []
                voices = body.get("voices") or {}
                pause = int(body.get("pause_ms", 600))
                self._json(run_generation(lines, voices, pause))
            except ValueError as e:
                self._err(str(e))
            except Exception as e:
                self._err(f"generation failed: {e}", 500)
        else:
            self._err("not found", 404)

    def log_message(self, fmt, *args):
        sys.stderr.write("[mike-web] " + (fmt % args) + "\n")


def main():
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"Mike is listening at http://{HOST}:{PORT}")
    print("Close this terminal to stop him.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
