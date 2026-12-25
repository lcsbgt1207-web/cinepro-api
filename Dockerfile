FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PORT=8080
WORKDIR /app

COPY requirements.lock .
RUN pip install --no-cache-dir --only-binary=:all: --require-hashes -r requirements.lock

COPY app.py .

# Utilisateur sans droits : si l'appli est compromise, elle reste dans le conteneur.
RUN useradd --create-home --uid 10001 appuser && install -d -o appuser -m 700 /data
ENV CACHE_DB=/data/seances.db
USER appuser

EXPOSE 8080
CMD ["sh", "-c", "exec gunicorn app:app --bind 0.0.0.0:${PORT} --workers 2 --timeout 60"]
