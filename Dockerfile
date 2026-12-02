FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HF_HOME=/data/hf STORAGE_DIR=/data/documents
WORKDIR /srv
COPY requirements.txt .
# CPU-only PyTorch keeps the image far smaller than the default CUDA build.
RUN pip install --no-cache-dir --extra-index-url https://download.pytorch.org/whl/cpu -r requirements.txt
COPY . .
RUN useradd --system --uid 10001 datamind && mkdir -p /data/documents /data/hf && chown -R datamind /srv /data
USER datamind
EXPOSE 8000
CMD ["sh", "-c", "alembic upgrade head && uvicorn app.main:app_factory --factory --host 0.0.0.0 --port 8000"]
