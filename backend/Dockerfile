# base: Python deps + ffmpeg (evidence clip compression)
FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg libportaudio2 libegl1 libgles2 libgl1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

# test: `docker compose --profile test run --rm tests`
FROM base AS test
COPY requirements-dev.txt .
RUN pip install -r requirements-dev.txt
RUN pip install opencv-python-headless==4.13.0.92 numpy==2.2.6 Pillow==11.3.0
COPY . .
CMD ["pytest", "-p", "no:cacheprovider"]

# runtime: what Railway builds (last stage)
FROM base AS runtime
RUN apt-get update \
    && apt-get install -y --no-install-recommends openssl redis-server \
    && rm -rf /var/lib/apt/lists/*
COPY requirements-vision.txt prepare_vision_models.py container-start.sh ./
RUN pip install torch==2.10.0 --index-url https://download.pytorch.org/whl/cpu \
    && pip install -r requirements-vision.txt \
    && pip uninstall -y opencv-contrib-python \
    && pip install --force-reinstall --no-deps opencv-python-headless==4.13.0.92 \
    && python prepare_vision_models.py \
    && python -c "import cv2; import mediapipe as mp; options=mp.tasks.vision.FaceLandmarkerOptions(base_options=mp.tasks.BaseOptions(model_asset_path='/opt/proctorai/face_landmarker.task'),output_facial_transformation_matrixes=True); mp.tasks.vision.FaceLandmarker.create_from_options(options).close()"
COPY app ./app
COPY templates ./templates

RUN useradd --system --uid 10001 --no-create-home proctorai
USER proctorai

# Railway injects PORT. X-Forwarded-For is parsed by the app itself
# (TRUSTED_PROXY_HOPS), so uvicorn's own proxy-header handling stays off.
CMD ["sh", "/app/container-start.sh"]
