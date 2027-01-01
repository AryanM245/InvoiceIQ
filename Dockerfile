FROM python:3.11-slim
WORKDIR /srv
RUN apt-get update && apt-get install -y --no-install-recommends poppler-utils tesseract-ocr util-linux && rm -rf /var/lib/apt/lists/*
COPY backend/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY backend/app app
COPY backend/alembic alembic
COPY backend/alembic.ini backend/hosted.py ./
COPY frontend/dist/index.html public/
COPY frontend/dist/assets public/assets
RUN useradd --create-home invoice && install -d -m 700 -o invoice /srv/.local

ENV DATABASE_URL=sqlite:////srv/.local/demo.db IQ_DEMO_DATABASE=dedicated
CMD ["sh","-ec","chown invoice:invoice /srv/.local && chmod 700 /srv/.local && exec runuser -u invoice -- python -B hosted.py"]

