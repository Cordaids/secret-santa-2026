FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir gunicorn==23.0.0
COPY app.py run.py style.css ./
ENV PORT=8000 HTTPS_ONLY=1 SANTA_DB=/data/santa.sqlite3
EXPOSE 8000
CMD ["sh", "-c", "exec gunicorn --bind 0.0.0.0:${PORT} --workers 2 --threads 2 --timeout 600 app:app"]
