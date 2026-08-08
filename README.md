# Palm KB Extraction Pipeline

Converts public-domain palmistry texts (Benham 1900, Cheiro 1894, + Indian references) into a
structured, safety-filtered, fully audited rules knowledge base (~800-1500 fragments expected).

## Why this runs with your laptop OFF
The pipeline is a plain Python script with checkpointing. Run it on any always-on machine:

**Option A — cheapest ($5 VM: DigitalOcean/Lightsail/EC2 t3.small):**
```bash
sudo apt install -y python3-pip poppler-utils ocrmypdf
pip install requests pyyaml
export ANTHROPIC_API_KEY=sk-ant-...
nohup python3 pipeline.py --all > run.log 2>&1 &   # survives SSH disconnect
tail -f run.log                                     # check progress anytime
```

**Option B — GitHub Actions (no server at all):**
Push this folder to a private repo, add ANTHROPIC_API_KEY as a repo secret, and use a workflow
that runs `python pipeline.py --all` (6h job limit is plenty). Artifacts = your KB files.

Every stage checkpoints to `output/`; if anything dies, re-run the same command and it resumes
where it stopped. The parallel extraction stage is the "subagents" layer — KB_WORKERS env var
controls fan-out (default 4; rate limits permitting, 8 is fine).

## Stages
1. **download** — fetches PDFs from config/sources.yaml (fill in the two empty URLs first —
   locate the exact archive.org file links for Cheiro and Sen, since item pages != file URLs)
2. **text** — pdftotext; falls back to OCR (ocrmypdf) for image-only scans like the DLI files.
   OCR of a 600-page scan takes ~1-2 hours on 4 cores. Hindi sources need `--language hin`
   tesseract data if you add them.
3. **chunk** — chapter-aware splitting (~12k tokens/chunk; Benham → roughly 50-60 chunks)
4. **extract** — parallel Claude calls with prompts/extract.md. Validates YAML, retries once.
5. **merge** — dedupes on (feature, meaning_core) hash, merges source citations
6. **safety** — regex banned-list triage → LLM reframe/drop pass → re-verified with the regex
   before anything enters kb_v1.yaml. BANNED originals are preserved in the audit trail.
7. **report** — counts by category/sentiment

## Cost & time estimate (Benham alone)
~55 chunks × (~14k in + ~4k out tokens) on Sonnet ≈ a few dollars of API usage; wall-clock
~30-45 min with 4 workers. Add Cheiro + one Indian text: still under $15 total. Verify current
per-token pricing at docs.claude.com before running at scale.

## Outputs
- `output/final/kb_merged.yaml` — raw merged extraction (audit copy, includes BANNED originals)
- `output/final/kb_v1.yaml`     — safety-filtered runtime KB, every fragment `verified: false`

## What still needs a human
1. Fill the two empty source URLs in config/sources.yaml
2. Spot-check ~30 random fragments against the book pages (source field gives chunk provenance)
3. Consultant review pass → flip `verified: true`
4. Author Hindi fragment variants (never machine-translate at runtime)

## Legal note
Benham/Cheiro are public domain. The Sen source is in-copyright and is configured
reference-only: the extractor is instructed to take ideas, fully rewritten. Keep it that way.

## Deploying on Railway (recommended for you)
1. Push this folder to a GitHub repo (private is fine) and create a Railway project from it —
   Railway auto-detects the Dockerfile and railway.json (restart policy NEVER is preset so the
   finished job doesn't loop).
2. In the service settings, attach a **Volume** with mount path `/app/output` (5 GB is ample).
   Checkpoints and final KB files live there, so redeploys resume instead of restarting.
3. Add service variable `ANTHROPIC_API_KEY`. Optional: `KB_WORKERS` (default 4),
   `KB_MODEL` (default claude-sonnet-4-6).
4. Deploy. Watch progress in the service Logs tab — every stage and chunk prints status.
5. When logs show PIPELINE COMPLETE, pull results from your machine:
   `railway volume files download /final/kb_v1.yaml ./kb_v1.yaml`
   (or use the interactive `railway volume browse`).
Notes: OCR of scanned DLI books inside the container is CPU-heavy — Benham's IAPSOP copy avoids
this (already text-indexed), so consider running Benham-only first as your validation pass.
The job exits when done; a stopped service accrues no compute cost.
# palmistry
