FROM python:3.12-slim

# poppler = pdftotext; ocrmypdf pulls tesseract + ghostscript (needed only for image-only scans)
RUN apt-get update && apt-get install -y --no-install-recommends \
    poppler-utils ocrmypdf tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*
# If you add Hindi DLI sources later, also install: tesseract-ocr-hin

WORKDIR /app
COPY . .
RUN pip install --no-cache-dir requests pyyaml

# Volume must be mounted at /app/output in Railway dashboard (checkpoints + final KB live there)
CMD ["python", "run_job.py"]
