FROM node:24-slim AS web
WORKDIR /web
COPY apps/web/package.json apps/web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY apps/web/ ./
# The web mapper imports the shared taxonomy via its repository-root path.
COPY contracts/ /contracts/
# Shared legal-question classifier and parity fixture use repository-root paths.
COPY services/answers/legal_question_classifier.json /services/answers/legal_question_classifier.json
COPY tests/fixtures/legal_question_sensitivity.json /tests/fixtures/legal_question_sensitivity.json
# Vitest's 5 s test timeout is too tight for jsdom suites on constrained Docker build hosts.
RUN npm test -- --testTimeout=30000 && npm run build

FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends fonts-dejavu-core poppler-utils tesseract-ocr tesseract-ocr-eng && rm -rf /var/lib/apt/lists/*
COPY requirements.txt requirements.lock ./
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/playwright
RUN useradd --create-home --uid 10001 mjobs && mkdir -p /data/documents /run/mjobs-database /opt/playwright \
    && pip install --no-cache-dir -r requirements.lock \
    && python -m playwright install --with-deps chromium \
    && chown -R mjobs:mjobs /data /app /opt/playwright /run/mjobs-database \
    && chmod 700 /run/mjobs-database
COPY --chown=mjobs:mjobs . .
COPY --from=web --chown=mjobs:mjobs /web/dist /app/apps/web/dist
USER mjobs
