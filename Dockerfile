FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY config_db.py sync.py reset_admin_password.py ./
CMD ["python", "-u", "sync.py"]