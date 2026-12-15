FROM apache/airflow:3.4.0-python3.12
USER 50000
COPY requirements.txt /tmp/lg-requirements.txt
RUN pip install --no-cache-dir --no-deps --only-binary=:all: -r /tmp/lg-requirements.txt
