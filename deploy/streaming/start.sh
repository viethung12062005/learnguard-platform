#!/bin/sh
set -eu

stream_dir=/opt/learnguard/streaming
venv=/tmp/lg-stream-venv
rm -f "$venv/ready"
python -m venv "$venv"
requirements="requirements.txt"
if [ "$STREAM_ROLE" = producer ]; then
    requirements="requirements-simulator.txt"
fi
"$venv/bin/python" -m pip install --only-binary=:all: --no-cache-dir \
    --disable-pip-version-check --retries 3 --timeout 20 -r "$stream_dir/$requirements"
touch "$venv/ready"
if [ "${1:-}" = idle ]; then
    exec "$venv/bin/python" "$stream_dir/watch_requests.py"
fi
exec "$venv/bin/python" "$stream_dir/$STREAM_ROLE.py" "$@"
