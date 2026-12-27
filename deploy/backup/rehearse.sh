#!/usr/bin/env bash
# Rehearse a restore on the cluster (deploy/backup/README.md): restore a backup into a namespace of its own, with its own
# empty Postgres, S3 store and Redis, use the result, compare it with production, and delete the namespace again.
#
#   deploy/backup/rehearse.sh [backup name, default: latest]
#
# Needs kubectl, python3 and openssl. Production is only read: its row counts, and three of its Secrets (the pull secret, the
# backup store's login and the credential key), which are copied into the namespace and go with it. No administrator login
# for Postgres or MinIO is needed. KEEP=1 leaves the namespace, which then holds production's data: delete it yourself.
set -euo pipefail
cd "$(dirname "$0")"

BACKUP="${1:-latest}"
FROM="${FROM_NAMESPACE:-openprism}"
NS="${NAMESPACE:-openprism-rehearsal}"
if [ "$NS" = "$FROM" ]; then echo "The rehearsal needs a namespace of its own." >&2; exit 1; fi
if kubectl get namespace "$NS" >/dev/null 2>&1; then
  echo "Namespace $NS exists already. If it is left over from a rehearsal, delete it first." >&2; exit 1
fi
k() { kubectl -n "$NS" "$@"; }
prod() { kubectl -n "$FROM" "$@"; }

image="$(prod get deploy api -o jsonpath='{.spec.template.spec.containers[0].image}')"
store() {  # a plain setting of the backup job, e.g. its endpoint
  prod get cronjob backup -o json | python3 -c '
import json, sys
env = json.load(sys.stdin)["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["env"]
print(next((e.get("value", "") for e in env if e["name"] == sys.argv[1]), ""))' "$1"
}
echo "Restoring $BACKUP with $image into namespace $NS"

cleanup() {
  status=$?
  if [ "$status" != 0 ]; then
    echo "FAILED. State of the namespace:" >&2
    k get pods >&2 || true
    k get events --field-selector type=Warning >&2 || true
  fi
  if [ "${KEEP:-0}" = 1 ]; then
    echo "Kept namespace $NS. It holds production's data: kubectl delete namespace $NS"
  else
    kubectl delete namespace "$NS" --wait=true --timeout=180s
  fi
  exit "$status"
}
kubectl create namespace "$NS"
trap cleanup EXIT

# Production's Secrets go through pipes only: no value is in a command line, a file or on the screen.
copy() {  # copy <secret> [only this key]; a copied openprism-core gets a Django key of its own
  prod get secret "$1" -o json | python3 -c '
import base64, json, secrets, sys
s, only = json.load(sys.stdin), sys.argv[1:]
data = {k: v for k, v in s["data"].items() if not only or k in only}
if only:
    data["DJANGO_SECRET_KEY"] = base64.b64encode(secrets.token_hex(32).encode()).decode()
json.dump({"apiVersion": "v1", "kind": "Secret", "type": s["type"], "metadata": {"name": s["metadata"]["name"]}, "data": data}, sys.stdout)
' "${@:2}" | k create -f -
}
copy ghcr-login-secret
copy openprism-backup
copy openprism-core CREDENTIAL_ENCRYPTION_KEY
# The namespace's own stores get passwords made here, worthless once it is gone.
s3_id="GK$(openssl rand -hex 12)"
s3_secret="$(openssl rand -hex 32)"
k create secret generic openprism-app-creds --from-literal=db-password="$(openssl rand -hex 24)" \
  --from-literal=rpc-secret="$(openssl rand -hex 32)" --from-literal=s3-access-key="$s3_id" --from-literal=s3-secret-key="$s3_secret"

k apply -f rehearse-stores.yaml
k rollout status deploy/stores --timeout=300s
garage() { k exec deploy/stores -c garage -- /garage "$@" >/dev/null; }
node="$(k exec deploy/stores -c garage -- /garage node id -q | cut -d@ -f1)"
garage layout assign -z dc1 -c 20G "$node"
garage layout apply --version 1
garage bucket create openprism-restore
garage key import --yes -n restore "$s3_id" "$s3_secret"
garage bucket allow --read --write --owner openprism-restore --key "$s3_id"

wait_job() {  # follow a job until it ends; fail when it failed
  local state=""
  for _ in $(seq 1 1800); do
    state="$(k get job "$1" -o jsonpath='{range .status.conditions[?(@.status=="True")]}{.type} {end}')"
    case "$state" in *Complete*|*Failed*) break;; esac
    sleep 2
  done
  k logs "job/$1" --tail=60 || true
  case "$state" in *Complete*) ;; *) echo "Job $1 did not succeed." >&2; return 1;; esac
}

# The same job a real restore uses.
sed -e "s|__API_IMAGE__|$image|" -e "s|__BACKUP__|$BACKUP|" -e "s|__DB_HOST__|stores|" -e "s|__DB_USER__|openprism_restore|" \
    -e "s|__DB_NAME__|openprism_restore|g" -e "s|__S3_ENDPOINT__|http://stores:3900|" -e "s|__S3_BUCKET__|openprism-restore|" \
    -e "s|__BACKUP_ENDPOINT__|$(store BACKUP_S3_ENDPOINT_URL)|" -e "s|__BACKUP_BUCKET__|$(store BACKUP_S3_BUCKET)|" \
    -e "s|__BACKUP_REGION__|$(store BACKUP_S3_REGION)|" -e "s|__BACKUP_PREFIX__|$(store BACKUP_S3_PREFIX)|" \
    restore-job.yaml | k apply -f -
SECONDS=0
wait_job openprism-restore
echo "Restore: about $SECONDS s"

k create configmap rehearse --from-file=rehearse.py
sed -e "s|__API_IMAGE__|$image|" rehearse-use.yaml | k apply -f -
wait_job use

echo
echo "Rows, restored and in production now (production has moved on since the backup):"
tables=(accounts_user projects_workspace projects_membership projects_project projects_projectfile versions_projectversion comments_comment)
sql=""
for t in "${tables[@]}"; do sql+="SELECT '$t', count(*) FROM $t;"; done
count="from django.db import connection as c
for t in '${tables[*]}'.split():
    with c.cursor() as q:
        q.execute(f'SELECT count(*) FROM {t}')
        print(t, q.fetchone()[0])"
join <(k exec deploy/stores -c postgres -- psql -U openprism_restore -d openprism_restore -At -F' ' -c "$sql" | sort) \
     <(prod exec deploy/api -c api -- python manage.py shell -v 0 -c "$count" 2>/dev/null | sort) | column -t
echo
echo "The rehearsal succeeded."
