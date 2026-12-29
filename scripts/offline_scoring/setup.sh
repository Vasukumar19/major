#!/bin/bash
# Official scoring on a Linux computer that has no open internet.
#
# Six cohort tasks test the `requests` library against httpbin.org. Without
# internet even the benchmark's own fixes fail there. This starts a local copy of
# httpbin.org that only the test containers can see. With it the benchmark's own
# fixes pass on 20 of 20 tasks, so a failed score really means a wrong patch.
#
# It still needs PyPI, Docker Hub and datasets-server.huggingface.co, and must run
# as root. It starts its own Docker service if none is running.
#
#   bash scripts/offline_scoring/setup.sh FOLDER
#   python scripts/run.py --dataset FOLDER/cohort.jsonl --cohort --score ...
set -e
HERE=$(dirname "$(realpath "$0")")
FOLDER=$(realpath -m "${1:?Usage: setup.sh FOLDER}")
HOST=172.17.0.1  # This computer, as seen from a container.
mkdir -p "$FOLDER/httpbin" "$FOLDER/docker"
cd "$FOLDER/httpbin"

start() { local log=$1; shift; setsid nohup "$@" > "$log" 2>&1 < /dev/null & }
answers() { python3 -I -c "import socket, sys; s = socket.socket(); s.settimeout(1); sys.exit(s.connect_ex(('$HOST', $1)))"; }

# 1. Docker. Containers ask this computer for names, and names.py knows only httpbin.org.
if ! docker info > /dev/null 2>&1; then
  start "$FOLDER/docker/log" dockerd --dns $HOST --data-root "$FOLDER/docker/data" --exec-root "$FOLDER/docker/exec" --pidfile "$FOLDER/docker/pid"
  for _ in $(seq 30); do docker info > /dev/null 2>&1 && break; sleep 1; done
fi
docker info > /dev/null
pgrep -f "names.py $HOST" > /dev/null || start names.log python3 -I "$HERE/names.py" $HOST
# One test expects that this address never answers.
iptables -C DOCKER-USER -d 10.255.255.1 -j DROP 2> /dev/null || iptables -I DOCKER-USER -d 10.255.255.1 -j DROP

# 2. The copy of httpbin.org, with a certificate from our own authority.
[ -x bin/gunicorn ] || { python3 -m venv . && ./bin/pip -q install httpbin==0.10.4 gunicorn==27.0.1; }
if [ ! -f server.pem ]; then
  openssl req -x509 -newkey rsa:2048 -nodes -days 30 -subj "/CN=PatchForge test CA" -keyout ca.key -out ca.pem 2> /dev/null
  openssl req -newkey rsa:2048 -nodes -subj "/CN=httpbin.org" -keyout server.key -out server.csr 2> /dev/null
  openssl x509 -req -in server.csr -CA ca.pem -CAkey ca.key -CAcreateserial -days 30 -out server.pem 2> /dev/null \
    -extfile <(echo "subjectAltName=DNS:httpbin.org,DNS:www.httpbin.org,DNS:www.google.co.uk")
fi
SERVE="./bin/gunicorn -k gthread --threads 16 --workers 2 --access-logfile /dev/null httpbin:app"
answers 80 || start 80.log $SERVE -b $HOST:80
answers 443 || start 443.log $SERVE -b $HOST:443 --certfile server.pem --keyfile server.key

# 3. The official records of the 20 tasks. The six `requests` tasks also trust our certificate.
python3 -I "$HERE/records.py" "$HERE/../../data/cohort_20.txt" ca.pem "$FOLDER/cohort.jsonl"
for _ in $(seq 20); do answers 80 && answers 443 && echo "Ready: use --dataset $FOLDER/cohort.jsonl" && exit 0; sleep 1; done
echo "The copy of httpbin.org does not answer; see $FOLDER/httpbin/*.log" >&2
exit 1
