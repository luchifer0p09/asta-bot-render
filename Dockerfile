FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends tzdata && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY asta_*.py asta_canon.md ./
EXPOSE 10000
CMD ["python", "-u", "asta_bot.py"]
# Force rebuild Wed Dec 30 03:01:16 IST 2026
