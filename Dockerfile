FROM python:3.12-slim
# WITH_SPEECH=1 добавляет распознавание речи. Оно нужно только обработчику.
ARG WITH_SPEECH=0
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
WORKDIR /srv
COPY pyproject.toml ./
COPY blik ./blik
# Сборка torch для процессора: обычная тянет за собой гигабайты библиотек для видеокарты
RUN if [ "$WITH_SPEECH" = "1" ]; then \
      pip install --no-cache-dir --extra-index-url https://download.pytorch.org/whl/cpu ".[speech]"; \
    else pip install --no-cache-dir .; fi
RUN useradd --uid 1000 --create-home blik && mkdir -p /data /models && chown blik /data /models
USER blik
ENV BLIK_SETTINGS=/etc/blik/settings.toml HF_HOME=/models PYTHONUNBUFFERED=1
CMD ["python", "-m", "blik", "serve", "--host", "0.0.0.0"]
