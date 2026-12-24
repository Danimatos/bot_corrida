FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=America/Sao_Paulo

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Fallback de renovacao do cookie do TP (abordagem B): Chromium headless.
# libatomic1: o driver node do playwright precisa dela antes de qualquer
# comando (sem ela: "error while loading shared libraries: libatomic.so.1").
# --with-deps instala as demais bibliotecas de sistema do navegador.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 tzdata \
    && playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*

COPY src/ ./src/

# CLI manual da tabela de km do tenis (roda dentro do container:
#   docker compose exec treino-sync python track_leili.py )
COPY track_leili.py ./

# Pasta de estado/cache (montada como volume no compose)
RUN mkdir -p /app/data

EXPOSE 8000

CMD ["uvicorn", "src.main:app", "--host", "0.0.0.0", "--port", "8000"]
