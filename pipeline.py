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
import argparse, hashlib, json, os, re, shutil, sys, time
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
        got = txt.stat().st_size if txt.exists() else 0
        # OCR only when yield is poor RELATIVE to the PDF (image-only scans yield ~0 text
        # from big files). Threshold tunable; a small but text-rich PDF must NOT trigger OCR.
        min_ratio = float(os.environ.get("KB_MIN_TEXT_RATIO", "0.005"))  # 0.5% of PDF bytes
        if got < pdf.stat().st_size * min_ratio:
            if shutil.which("ocrmypdf") is None:
                if got > 0:
                    print(f"[warn] {src['id']}: low text yield and ocrmypdf missing — "
                          f"using {got//1024} KB as-is; install ocrmypdf for scanned books")
                else:
                    raise RuntimeError(f"{src['id']}: no text extracted and ocrmypdf not "
                                       f"installed — cannot proceed with this source")
            else:
                print(f"[ocr] {src['id']} low text yield ({got//1024} KB) — running OCR (slow)")
                ocred = RAW / f"{src['id']}_ocr.pdf"
                subprocess.run(["ocrmypdf", "--force-ocr", "--jobs", "4",
                                str(pdf), str(ocred)], check=True)
                subprocess.run(["pdftotext", "-layout", str(ocred), str(txt)], check=True)
        print(f"[text] {src['id']}: {txt.stat().st_size//1024} KB")

# ---------------------------------------------------------------- stage 3: chunk
def _split_text(txt: str, limit: int) -> list:
    """Chapter-aware if headings exist; always size-safe regardless.
    1) split on chapter-ish headings (case-insensitive, tolerant of leading spaces)
    2) hard-split any oversized part at paragraph boundaries
    3) coalesce small parts up to the limit"""
    parts = re.split(r"\n(?=\s*CHAPTER\s+[IVXLC\d]+)", txt, flags=re.IGNORECASE)
    sized = []
    for p in parts:
        while len(p) > limit:
            cut = p.rfind("\n\n", limit // 2, limit)   # prefer paragraph boundary
            if cut == -1:
                cut = p.rfind("\n", limit // 2, limit)  # else line boundary
            if cut == -1:
                cut = limit                              # else hard cut
            sized.append(p[:cut]); p = p[cut:]
        if p.strip(): sized.append(p)
    merged, buf = [], ""
    for p in sized:
        if len(buf) + len(p) <= limit:
            buf += p
        else:
            if buf.strip(): merged.append(buf)
            buf = p
    if buf.strip(): merged.append(buf)
    return merged

def chunk():
    total = 0
    for src in CFG["sources"]:
        tf = TEXT / f"{src['id']}.txt"
        if not tf.exists(): print(f"[warn] {src['id']}: no text on disk, skipping"); continue
        txt = tf.read_text(errors="ignore")
        pieces = _split_text(txt, CHUNK_TOKENS * 4)  # ~4 chars/token
        if not pieces:
            raise RuntimeError(f"{src['id']}: chunker produced 0 chunks from "
                               f"{len(txt)//1024} KB of text — refusing to continue")
        for i, piece in enumerate(pieces):
            f = CHUNKS / f"{src['id']}__{i:03d}.txt"
            if not f.exists(): f.write_text(piece)
        print(f"[chunk] {src['id']}: {len(pieces)} chunks")
        total += len(pieces)
    if total == 0:
        raise RuntimeError("No chunks produced from any source — nothing to extract")

# ---------------------------------------------------------------- stage 4: LLM extraction (parallel)
EXTRACT_PROMPT = (ROOT / "prompts" / "extract.md").read_text()

def _call_claude(system: str, user: str, retries: int = 4) -> str:
    for attempt in range(retries):
        r = requests.post("https://api.anthropic.com/v1/messages",
            headers={"x-api-key": API_KEY, "anthropic-version": "2023-06-01",
                     "content-type": "application/json"},
            json={"model": MODEL, "max_tokens": 16000, "temperature": 0,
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

def _extract_text_block(src_id: str, idx: str, text: str, depth: int = 0) -> list:
    """Extract fragments from a text block; on invalid/truncated YAML, retry once,
    then bisect the text and recurse (handles output-token truncation on dense chapters)."""
    user = (f"SOURCE_ID: {src_id}\nCHUNK_INDEX: {idx}\n\n"
            f"---BEGIN SOURCE TEXT---\n{text}\n---END SOURCE TEXT---")
    for attempt in (1, 2):
        raw = _call_claude(EXTRACT_PROMPT, user if attempt == 1 else
                           user + "\n\nYour previous output was invalid YAML. Output ONLY valid YAML.")
        raw = re.sub(r"^```ya?ml\s*|```\s*$", "", raw.strip(), flags=re.M)
        try:
            return (yaml.safe_load(raw) or {}).get("fragments", [])
        except yaml.YAMLError:
            continue
    if depth >= 3 or len(text) < 2000:
        raise RuntimeError(f"{src_id}__{idx}: unparseable even after bisection")
    mid = text.rfind("\n\n", len(text) // 3, 2 * len(text) // 3)
    if mid == -1: mid = len(text) // 2
    print(f"  [split] {src_id}__{idx}: output truncated/invalid, bisecting "
          f"({len(text)//1024} KB -> 2x ~{len(text)//2048} KB)")
    return (_extract_text_block(src_id, idx + "a", text[:mid], depth + 1)
            + _extract_text_block(src_id, idx + "b", text[mid:], depth + 1))

def _extract_one(chunk_file: Path) -> Path:
    out = EXTRACTED / (chunk_file.stem + ".yaml")
    if out.exists(): return out
    src_id, idx = chunk_file.stem.split("__")
    frags = _extract_text_block(src_id, idx, chunk_file.read_text())
    out.write_text(yaml.safe_dump({"fragments": frags}, allow_unicode=True, width=100))
    return out

def llm_extract():
    files = sorted(CHUNKS.glob("*.txt"))
    todo = [f for f in files if not (EXTRACTED / (f.stem + ".yaml")).exists()]
    print(f"[extract] {len(todo)}/{len(files)} chunks remaining, {WORKERS} workers")
    failures = []
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {pool.submit(_extract_one, f): f for f in todo}
        for fut in as_completed(futures):
            f = futures[fut]
            try: fut.result(); print(f"  [ok] {f.stem}")
            except Exception as e:
                print(f"  [FAIL] {f.stem}: {e}"); failures.append(f.stem)
    if failures:
        raise RuntimeError(f"{len(failures)} chunk(s) failed extraction: {failures} — "
                           f"redeploy to retry just these (completed chunks are checkpointed)")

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
    if not all_frags:
        raise RuntimeError("0 fragments extracted — check extraction stage logs before merging")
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
        frag.setdefault("sentiment", "neutral"); frag.setdefault("category", "other")
        text = json.dumps(frag).lower()
        # flag on EITHER the extractor's semantic BANNED tag OR a regex term hit —
        # euphemistic phrasings carry the tag without tripping the wordlist
        flagged = (frag.get("sentiment") == "BANNED"
                   or any(re.search(b, text) for b in BANNED))
        (needs_reframe if flagged else clean).append(frag)
    print(f"[safety] {len(clean)} clean, {len(needs_reframe)} need reframing")

    REFRAMED = OUT / "reframed"; REFRAMED.mkdir(parents=True, exist_ok=True)

    def _reframe(frags, depth=0):
        """Reframe a batch; retry on invalid YAML, then bisect, like extraction."""
        user = yaml.safe_dump({"fragments": frags}, allow_unicode=True, width=100)
        for attempt in (1, 2):
            raw = _call_claude(SAFETY_PROMPT, user if attempt == 1 else
                               user + "\n\nYour previous output was invalid YAML. Output ONLY valid YAML.")
            raw = re.sub(r"^```ya?ml\s*|```\s*$", "", raw.strip(), flags=re.M)
            try:
                return (yaml.safe_load(raw) or {}).get("fragments", [])
            except yaml.YAMLError:
                continue
        if depth >= 3 or len(frags) <= 1:
            raise RuntimeError(f"reframe failed for fragment(s): "
                               f"{[f.get('kb_id') for f in frags]}")
        mid = len(frags) // 2
        print(f"  [split] reframe batch of {len(frags)} -> {mid} + {len(frags)-mid}")
        return _reframe(frags[:mid], depth + 1) + _reframe(frags[mid:], depth + 1)

    reframed, BATCH = [], 10
    for i in range(0, len(needs_reframe), BATCH):
        batch = needs_reframe[i:i+BATCH]
        key = hashlib.md5(json.dumps(sorted(str(f.get("kb_id", j))
              for j, f in enumerate(batch, i))).encode()).hexdigest()[:12]
        ck = REFRAMED / f"batch_{key}.yaml"
        if ck.exists():
            reframed += (yaml.safe_load(ck.read_text()) or {}).get("fragments", [])
            print(f"  [skip] reframe batch {i//BATCH + 1} (checkpointed)"); continue
        out_frags = _reframe(batch)
        ck.write_text(yaml.safe_dump({"fragments": out_frags}, allow_unicode=True, width=100))
        reframed += out_frags
        print(f"  reframed batch {i//BATCH + 1}/{(len(needs_reframe)+BATCH-1)//BATCH}")
    # verify reframes are clean in USER-FACING fields only; original_claim is the audit
    # trail and legitimately retains the source's banned wording — never scan it here.
    def _user_facing_clean(f):
        visible = " ".join(str(f.get(k, "")) for k in ("interpretation", "meaning_core")).lower()
        return not any(re.search(b, visible) for b in BANNED)
    kept = [f for f in reframed
            if f.get("sentiment") != "DROPPED" and str(f.get("interpretation", "")).strip()
            and _user_facing_clean(f)]
    final_frags = clean + kept
    dropped = len(reframed) - len(kept)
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