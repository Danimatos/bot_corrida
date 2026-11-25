FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Fallback de renovacao do cookie do TP (abordagem B): Chromium headless.
# --with-deps instala as bibliotecas de sistema que o navegador precisa.
RUN playwright install --with-deps chromium

COPY src/ ./src/

# Pasta de estado/cache (montada como volume no compose)
RUN mkdir -p /app/data

EXPOSE 8000

CMD ["uvicorn", "src.main:app", "--host", "0.0.0.0", "--port", "8000"]
