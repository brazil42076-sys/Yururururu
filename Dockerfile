FROM python:3.11-slim

WORKDIR /app

RUN apt-get update && apt-get install -y \
    wget \
    gnupg \
    curl \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml .

RUN pip install --no-cache-dir flask gunicorn playwright requests pytelegrambotapi

RUN playwright install chromium && playwright install-deps chromium

COPY . .

EXPOSE 5000

CMD ["gunicorn", "--bind=0.0.0.0:5000", "--workers=1", "--timeout=120", "--keep-alive=5", "app:app"]
