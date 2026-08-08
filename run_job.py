#!/usr/bin/env python3
"""Railway job entrypoint: runs the full pipeline once, then exits 0.
With restartPolicyType NEVER, the container stops when done. All state lives on the
volume at /app/output, so a crashed/redeployed run resumes from checkpoints."""
import sys, time, traceback
import pipeline

ORDER = ["download", "text", "chunk", "extract", "merge", "safety", "report"]

def main():
    start = time.time()
    if not pipeline.API_KEY:
        print("FATAL: ANTHROPIC_API_KEY env var not set in Railway service variables")
        sys.exit(1)
    for name in ORDER:
        print(f"\n{'='*20} STAGE: {name} {'='*20}", flush=True)
        try:
            pipeline.STAGES[name]()
        except Exception:
            traceback.print_exc()
            print(f"\nStage '{name}' failed. State is checkpointed on the volume — "
                  f"fix the issue (check logs above) and redeploy; the run will resume here.")
            sys.exit(1)
    mins = (time.time() - start) / 60
    print(f"\nPIPELINE COMPLETE in {mins:.1f} min.")
    print("Download results with:")
    print("  railway volume files download /final/kb_v1.yaml ./kb_v1.yaml")
    print("  railway volume files download /final/kb_merged.yaml ./kb_merged.yaml")

if __name__ == "__main__":
    main()
