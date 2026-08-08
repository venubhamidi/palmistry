#!/usr/bin/env python3
"""
Palm KB Extraction Pipeline — runs fully headless on any cloud box.
Stages: download -> extract_text -> chunk -> llm_extract (parallel workers)
        -> merge_dedupe -> safety_pass -> report
Resumable: every stage writes checkpoints; re-running skips completed work.
Usage:
    export ANTHROPIC_API_KEY=sk-ant-...
    python pipeline.py --all            # run everything
    python pipeline.py --stage extract  # run one stage
"""
import argparse, hashlib, json, os, re, sys, time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests
import yaml

ROOT = Path(__file__).parent
OUT = ROOT / "output"
RAW = OUT / "raw"; TEXT = OUT / "text"; CHUNKS = OUT / "chunks"
EXTRACTED = OUT / "extracted"; FINAL = OUT / "final"
for d in (RAW, TEXT, CHUNKS, EXTRACTED, FINAL): d.mkdir(parents=True, exist_ok=True)

CFG = yaml.safe_load((ROOT / "config" / "sources.yaml").read_text())
API_KEY = os.environ.get("ANTHROPIC_API_KEY")
MODEL = os.environ.get("KB_MODEL", "claude-sonnet-4-6")   # Sonnet for extraction quality
WORKERS = int(os.environ.get("KB_WORKERS", "4"))          # parallel "subagents"
CHUNK_TOKENS = 12000                                       # ~ chapter-sized pieces

# ---------------------------------------------------------------- stage 1: download
def _ready(src):
    """A source participates only if enabled (default true) and has a URL."""
    if not src.get("enabled", True):
        print(f"[off]  {src['id']}: disabled in sources.yaml"); return False
    if not str(src.get("url", "")).strip():
        print(f"[warn] {src['id']}: no URL configured, skipping"); return False
    return True

def download():
    for src in CFG["sources"]:
        if not _ready(src): continue
        dest = RAW / f"{src['id']}.pdf"
        if dest.exists():
            print(f"[skip] {src['id']} already downloaded"); continue
        print(f"[download] {src['id']} <- {src['url']}")
        r = requests.get(src["url"], timeout=300, headers={"User-Agent": "kb-pipeline/1.0"})
        r.raise_for_status()
        dest.write_bytes(r.content)
        print(f"  saved {len(r.content)//1024} KB")

# ---------------------------------------------------------------- stage 2: pdf -> text
def extract_text():
    """pdftotext for born-digital/indexed PDFs; ocrmypdf fallback for pure scans."""
    import subprocess
    for src in CFG["sources"]:
        pdf = RAW / f"{src['id']}.pdf"; txt = TEXT / f"{src['id']}.txt"
        if txt.exists(): print(f"[skip] text {src['id']}"); continue
        if not pdf.exists(): print(f"[warn] {src['id']}: no PDF on disk, skipping"); continue
        subprocess.run(["pdftotext", "-layout", str(pdf), str(txt)], check=False)
        if not txt.exists() or txt.stat().st_size < 50_000:  # likely image-only scan
            print(f"[ocr] {src['id']} needs OCR (this is the slow part)")
            ocred = RAW / f"{src['id']}_ocr.pdf"
            subprocess.run(["ocrmypdf", "--force-ocr", "--jobs", "4",
                            str(pdf), str(ocred)], check=True)
            subprocess.run(["pdftotext", "-layout", str(ocred), str(txt)], check=True)
        print(f"[text] {src['id']}: {txt.stat().st_size//1024} KB")

# ---------------------------------------------------------------- stage 3: chunk
def chunk():
    for src in CFG["sources"]:
        tf = TEXT / f"{src['id']}.txt"
        if not tf.exists(): print(f"[warn] {src['id']}: no text on disk, skipping"); continue
        txt = tf.read_text(errors="ignore")
        # split on chapter headings first, then size-cap
        parts = re.split(r"\n(?=CHAPTER\s+[IVXLC\d]+|Chapter\s+[IVXLC\d]+)", txt)
        pieces, buf = [], ""
        for p in parts:
            if len(buf) + len(p) < CHUNK_TOKENS * 4:  # ~4 chars/token
                buf += p
            else:
                if buf.strip(): pieces.append(buf); buf = p
        if buf.strip(): pieces.append(buf)
        for i, piece in enumerate(pieces):
            f = CHUNKS / f"{src['id']}__{i:03d}.txt"
            if not f.exists(): f.write_text(piece)
        print(f"[chunk] {src['id']}: {len(pieces)} chunks")

# ---------------------------------------------------------------- stage 4: LLM extraction (parallel)
EXTRACT_PROMPT = (ROOT / "prompts" / "extract.md").read_text()

def _call_claude(system: str, user: str, retries: int = 4) -> str:
    for attempt in range(retries):
        r = requests.post("https://api.anthropic.com/v1/messages",
            headers={"x-api-key": API_KEY, "anthropic-version": "2023-06-01",
                     "content-type": "application/json"},
            json={"model": MODEL, "max_tokens": 8000, "temperature": 0,
                  "system": system,
                  "messages": [{"role": "user", "content": user}]},
            timeout=600)
        if r.status_code == 200:
            return "".join(b.get("text", "") for b in r.json()["content"])
        if r.status_code in (429, 500, 502, 503, 529):
            wait = 2 ** attempt * 5
            print(f"  [retry] {r.status_code}, waiting {wait}s"); time.sleep(wait); continue
        raise RuntimeError(f"API error {r.status_code}: {r.text[:300]}")
    raise RuntimeError("retries exhausted")

def _extract_one(chunk_file: Path) -> Path:
    out = EXTRACTED / (chunk_file.stem + ".yaml")
    if out.exists(): return out
    src_id, idx = chunk_file.stem.split("__")
    user = (f"SOURCE_ID: {src_id}\nCHUNK_INDEX: {idx}\n\n"
            f"---BEGIN SOURCE TEXT---\n{chunk_file.read_text()}\n---END SOURCE TEXT---")
    raw = _call_claude(EXTRACT_PROMPT, user)
    raw = re.sub(r"^```ya?ml\s*|```\s*$", "", raw.strip(), flags=re.M)
    try:
        yaml.safe_load(raw)  # validate before writing
    except yaml.YAMLError:
        raw = _call_claude(EXTRACT_PROMPT,
                           user + "\n\nYour previous output was invalid YAML. Output ONLY valid YAML.")
        raw = re.sub(r"^```ya?ml\s*|```\s*$", "", raw.strip(), flags=re.M)
        yaml.safe_load(raw)
    out.write_text(raw)
    return out

def llm_extract():
    files = sorted(CHUNKS.glob("*.txt"))
    todo = [f for f in files if not (EXTRACTED / (f.stem + ".yaml")).exists()]
    print(f"[extract] {len(todo)}/{len(files)} chunks remaining, {WORKERS} workers")
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {pool.submit(_extract_one, f): f for f in todo}
        for fut in as_completed(futures):
            f = futures[fut]
            try: fut.result(); print(f"  [ok] {f.stem}")
            except Exception as e: print(f"  [FAIL] {f.stem}: {e}")

# ---------------------------------------------------------------- stage 5: merge + dedupe
def merge_dedupe():
    all_frags, seen = [], {}
    for f in sorted(EXTRACTED.glob("*.yaml")):
        data = yaml.safe_load(f.read_text()) or {}
        for frag in data.get("fragments", []):
            key = hashlib.md5(json.dumps(
                {"feature": frag.get("feature"), "meaning_core": frag.get("meaning_core")},
                sort_keys=True).encode()).hexdigest()[:12]
            if key in seen:
                seen[key]["sources"] = sorted(set(seen[key].get("sources", [])
                                                  + frag.get("sources", [])))
            else:
                frag["kb_id"] = f"KB-{len(all_frags):04d}"
                seen[key] = frag; all_frags.append(frag)
    out = FINAL / "kb_merged.yaml"
    out.write_text(yaml.safe_dump({"version": "raw-merged", "count": len(all_frags),
                                   "fragments": all_frags}, allow_unicode=True, width=100))
    print(f"[merge] {len(all_frags)} unique fragments -> {out}")

# ---------------------------------------------------------------- stage 6: safety pass
SAFETY_PROMPT = (ROOT / "prompts" / "safety_reframe.md").read_text()
BANNED = [r"\bdeath\b", r"\bdie(s|d)?\b", r"\bfatal", r"\bsuicide", r"\bdisease\b",
          r"\billness\b", r"\binsan", r"\bmadness\b", r"\baccident", r"\bdivorce",
          r"\bwidow", r"\bruin\b", r"\bbankrupt", r"\bmurder", r"\bcriminal\b",
          r"\bdeform", r"\bparaly", r"\bepilep", r"\btumor", r"\bcancer\b"]

def safety_pass():
    data = yaml.safe_load((FINAL / "kb_merged.yaml").read_text())
    clean, needs_reframe = [], []
    for frag in data["fragments"]:
        text = json.dumps(frag).lower()
        (needs_reframe if any(re.search(b, text) for b in BANNED) else clean).append(frag)
    print(f"[safety] {len(clean)} clean, {len(needs_reframe)} need reframing")
    reframed = []
    for i in range(0, len(needs_reframe), 20):  # batch reframes
        batch = needs_reframe[i:i+20]
        raw = _call_claude(SAFETY_PROMPT, yaml.safe_dump({"fragments": batch}, width=100))
        raw = re.sub(r"^```ya?ml\s*|```\s*$", "", raw.strip(), flags=re.M)
        reframed += (yaml.safe_load(raw) or {}).get("fragments", [])
        print(f"  reframed batch {i//20 + 1}")
    # verify reframes are actually clean now; drop any that still trip
    final_frags = clean + [f for f in reframed
                           if not any(re.search(b, json.dumps(f).lower()) for b in BANNED)]
    dropped = len(reframed) - (len(final_frags) - len(clean))
    out = FINAL / "kb_v1.yaml"
    out.write_text(yaml.safe_dump({"version": "1.0-unverified", "count": len(final_frags),
                                   "note": "ALL fragments verified:false until consultant review",
                                   "fragments": final_frags}, allow_unicode=True, width=100))
    print(f"[safety] final KB: {len(final_frags)} fragments ({dropped} dropped) -> {out}")

# ---------------------------------------------------------------- stage 7: report
def report():
    data = yaml.safe_load((FINAL / "kb_v1.yaml").read_text())
    by_cat, by_sent = {}, {}
    for f in data["fragments"]:
        by_cat[f.get("category", "?")] = by_cat.get(f.get("category", "?"), 0) + 1
        by_sent[f.get("sentiment", "?")] = by_sent.get(f.get("sentiment", "?"), 0) + 1
    print(json.dumps({"total": data["count"], "by_category": by_cat,
                      "by_sentiment": by_sent}, indent=2))

STAGES = {"download": download, "text": extract_text, "chunk": chunk,
          "extract": llm_extract, "merge": merge_dedupe, "safety": safety_pass,
          "report": report}

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", choices=STAGES); ap.add_argument("--all", action="store_true")
    a = ap.parse_args()
    if not API_KEY and (a.all or a.stage in ("extract", "safety")):
        sys.exit("Set ANTHROPIC_API_KEY")
    for name, fn in STAGES.items():
        if a.all or a.stage == name:
            print(f"\n===== STAGE: {name} ====="); fn()
