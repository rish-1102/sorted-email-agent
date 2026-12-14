# Web app image: FastAPI backend + static frontend in one service.
FROM python:3.12-slim

# Tesseract gives free OCR for photos and scanned PDFs inside the container.
RUN apt-get update \
 && apt-get install -y --no-install-recommends tesseract-ocr \
 && rm -rf /var/lib/apt/lists/*

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    EMBEDDING_BACKEND=tfidf \
    ENABLE_OCR=true \
    LLM_MAX_CONCURRENCY=1 \
    LLM_REASONING_EFFORT=low

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src ./src
COPY samples ./samples
RUN python samples/make_samples.py

# Render (and most hosts) pass the port in $PORT.
CMD ["sh", "-c", "uvicorn email_agent.api:app --host 0.0.0.0 --port ${PORT:-8000}"]
