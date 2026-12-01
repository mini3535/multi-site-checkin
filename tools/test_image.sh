#!/bin/sh
set -eu

# Run the same loaded-image smoke gate for pull requests and releases.
# AUTOSIGN_IMAGE is supplied by the workflow and points at the locally loaded image.
: "${AUTOSIGN_IMAGE:?Set AUTOSIGN_IMAGE to the locally loaded image}"
sh setup.sh --loaded
sh manage.sh address > /tmp/autosign-address.txt
grep -Fx '网页链接：http://localhost:8080/login' /tmp/autosign-address.txt
docker compose run --rm --no-deps --pull never -T app \
  python -m unittest discover -s tests -q
curl --fail --silent --show-error --max-time 15 http://127.0.0.1:8080/healthz
curl --fail --silent --show-error --max-time 15 http://127.0.0.1:8080/login -o /tmp/autosign-login.html
test -s /tmp/autosign-login.html
