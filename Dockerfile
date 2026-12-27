# Runs `ds snipe` on an always-on server. See "Run it without a PC" in README.md.
FROM python:3.13-slim
WORKDIR /app
COPY pyproject.toml README.md docker-start.sh ./
COPY dexscreener_cli ./dexscreener_cli
RUN pip install --no-cache-dir .
ENV PYTHONUNBUFFERED=1
CMD ["sh", "docker-start.sh"]
