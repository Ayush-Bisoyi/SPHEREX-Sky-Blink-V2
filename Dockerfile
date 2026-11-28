FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PORT=8000 SKYBLINK_DB=/data/skyblink.db
WORKDIR /app
COPY requirements.txt requirements-pg.txt ./
RUN pip install --no-cache-dir -r requirements.txt -r requirements-pg.txt
COPY . .
RUN mkdir -p /data && useradd -m app && chown -R app /data /app
USER app
VOLUME /data
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import os,urllib.request;urllib.request.urlopen('http://localhost:'+os.environ.get('PORT','8000')+'/health')"
CMD ["sh", "-c", "python -m uvicorn app:app --host 0.0.0.0 --port ${PORT}"]
