FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PORT=8080
RUN apt-get update && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng tesseract-ocr-chi-sim && rm -rf /var/lib/apt/lists/*
COPY requirements.txt requirements-cloud.txt constraints-tested.txt ./
RUN pip install --no-cache-dir --only-binary=:all: -r requirements-cloud.txt -c constraints-tested.txt
RUN pip check
COPY app/ ./app/
COPY mcp_servers/ ./mcp_servers/
COPY skills/ ./skills/
COPY rules/ ./rules/
COPY knowledge-base/index/kb_index.json ./knowledge-base/index/kb_index.json
COPY knowledge-base/scripts/query_kb.py ./knowledge-base/scripts/query_kb.py
COPY scripts/sync_zoom_user_history.py ./scripts/sync_zoom_user_history.py
COPY scripts/start_chat_container.py scripts/start_chat_container.py
COPY scripts/draft_runtime_gate.py scripts/draft_runtime_gate.py
RUN --network=none python -B -m scripts.draft_runtime_gate
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8080}"]
