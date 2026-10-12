FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# atlas.db (itinerary_items, audit_log, and the LangGraph checkpointer's
# tables for in-flight interrupts) is never baked into the image —
# .dockerignore excludes *.db*. Its location comes from ATLAS_DB_PATH;
# docker-compose.yml sets it to /data/atlas.db on the atlas_data named volume
# so data survives container replacement. Without that variable it falls back
# to /app/atlas.db in the container's writable layer (lost on replacement).
# Tables are created by main.py's lifespan at startup.
#
# Still single-writer SQLite: do not scale this service to >1 replica.

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health')"

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
