#!/usr/bin/env bash
# The live server's path, with the real old image, the real new one and the real helper.
set -euo pipefail
OLD=ghcr.io/mubashiribstec/xplogent:latest
D=$PWD/inst; export XPL_BIN_DIR=$PWD/bin; H="$XPL_BIN_DIR/xplogent-docker"; export XPLOGENT_DOCKER_DIR=$D
U=http://127.0.0.1:8765
j() { python3 -c "import json,sys; d=json.load(sys.stdin); print($1)"; }
api() { curl -s -X "$1" -H "Authorization: Bearer $3" -H 'Content-Type: application/json' ${4:+-d "$4"} "$U$2"; }
code() { curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $2" "$U$1"; }
is() { [ "$1" = "$2" ] && echo "OK   $3" || { echo "FAIL $3: got '$1', wanted '$2'"; exit 1; }; }

docker pull -q $OLD; docker inspect --format 'old image revision {{index .Config.Labels "org.opencontainers.image.revision"}}' $OLD
XPL_SRC=$PWD bash get.sh --dry-run --yes --dir "$D" --mode local --model openai:gpt-4o-mini >/dev/null
KEY=$("$H" token)
sed -i "s#^XPLOGENT_IMAGE=.*#XPLOGENT_IMAGE=$OLD#" "$D/deploy/docker/.env"
"$H" start
is "$(code /auth/methods "$KEY")" 404 "this is the old version (no logins in it)"
api POST /voip/dnc "$KEY" '{"phone":"+447700900123","reason":"asked"}' >/dev/null
api PUT /voip/playbook "$KEY" '{"content":"# Ask about shifts"}' >/dev/null
api PUT /secrets "$KEY" '{"keys":{"DEEPGRAM_API_KEY":"dg-secret"}}' >/dev/null
api PATCH /config "$KEY" '{"updates":{"voip":{"company":"Acme Care"}}}' >/dev/null

echo "== update to the new image, same data"
sed -i "s#^XPLOGENT_IMAGE=.*#XPLOGENT_IMAGE=xplogent:new#" "$D/deploy/docker/.env"
"$H" start
is "$(code /status "$KEY")" 200 "today's key works after the update"
is "$(api GET /voip/playbook "$KEY" | j 'd["content"].strip()')" "# Ask about shifts" "data is still there"
S=$(curl -s -X POST -H 'Content-Type: application/json' -d "{\"key\":\"$KEY\"}" $U/auth/login | j 'd["token"]')
is "$(api POST /users "$S" '{"username":"omar","name":"Omar","role":"admin","password":"a-good-long-password"}' | j 'd["ok"]')" True "first admin made with the key"
login() { curl -s -X POST -H 'Content-Type: application/json' -d "{\"username\":\"$1\",\"password\":\"$2\"}" $U/auth/login; }
ME=$(login omar a-good-long-password | j 'd["token"]')
TEMP=$(api POST /users "$ME" '{"username":"sara","name":"Sara"}' | j 'd["password"]')
is "$(login sara "$TEMP" | j 'd["user"]["must_change"]')" True "a second person gets a temporary password"
is "$(api POST /auth/shared-key "$ME" '{"on":false}' | j 'd["shared_key"]')" False "shared key switched off"
is "$(code /status "$KEY")" 401 "the key no longer opens the dashboard"
"$H" cli voip status >/dev/null 2>&1 && echo "OK   commands on the server still work" || { "$H" cli voip status; r=$?; [ $r = 1 ] && echo "OK   commands on the server still work (checklist not complete)" || exit 1; }
for i in 1 2 3 4 5; do login omar nope >/dev/null; done
is "$(curl -s -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' -d '{"username":"omar","password":"a-good-long-password"}' $U/auth/login)" 429 "sixth try waits"
is "$(code /status "$ME")" 200 "signed-in people aren't affected"

echo "== the nightly backup arrives by itself"
for _ in $(seq 1 30); do [ "$(api GET /backups "$ME" | j 'bool(d["nightly"]["last_ok_at"])')" = True ] && break; sleep 4; done
is "$(api GET /backups "$ME" | j 'bool(d["nightly"]["last_ok_at"])')" True "made on its own after the update"
"$H" backups; "$H" backup
NAME=$(api GET /backups "$ME" | j 'd["nightly"]["last_file"]')
curl -s -H "Authorization: Bearer $ME" "$U/backups/$NAME" -o /tmp/nightly.tar.gz; ls -l /tmp/nightly.tar.gz

echo "== undo damage with 'restore latest'"
api PUT /voip/playbook "$ME" '{"content":"ruined"}' >/dev/null
"$H" restore latest
ME=$(login omar a-good-long-password | j 'd["token"]')
is "$(api GET /voip/playbook "$ME" | j 'd["content"].strip()')" "# Ask about shifts" "restored on the same server"

echo "== lose the server: empty volume, then the downloaded file"
(cd "$D/deploy/docker" && docker compose down -v >/dev/null 2>&1)
"$H" start
is "$(login omar a-good-long-password | j 'd["ok"]')" False "a new, empty server"
"$H" restore /tmp/nightly.tar.gz
ME=$(login omar a-good-long-password | j 'd["token"]')
is "$(api GET /voip/playbook "$ME" | j 'd["content"].strip()')" "# Ask about shifts" "playbook back"
is "$(api GET /config/full "$ME" | j 'd["secrets"]["DEEPGRAM_API_KEY"], d["voip"]["company"]')" "(True, 'Acme Care')" "API key and settings back"
(cd "$D/deploy/docker" && docker compose exec -T xplogent python -c "
import sqlite3; c=sqlite3.connect('/data/xplogent.db')
assert '447700900123' in str(c.execute('select * from dnc').fetchall()); print('OK   do-not-call list back,', c.execute('pragma integrity_check').fetchone()[0])")
"$H" users list; "$H" users reset-password omar
"$H" users shared-key on; is "$(code /status "$KEY")" 200 "shared key back on from the server"

echo "== go back to the old version if needed"
sed -i "s#^XPLOGENT_IMAGE=.*#XPLOGENT_IMAGE=$OLD#" "$D/deploy/docker/.env"
"$H" start
is "$(api GET /voip/playbook "$KEY" | j 'd["content"].strip()')" "# Ask about shifts" "the old version still opens the data"
echo "== leave a clean new one for the pictures"
(cd "$D/deploy/docker" && docker compose down -v >/dev/null 2>&1)
sed -i "s#^XPLOGENT_IMAGE=.*#XPLOGENT_IMAGE=xplogent:new#" "$D/deploy/docker/.env"
"$H" start; echo "$KEY" > /tmp/key
