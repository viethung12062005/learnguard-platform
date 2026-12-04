#!/usr/bin/env bash
set -euo pipefail

usage() { printf 'Usage: demo-evidence.sh last-runs [--json] | prod-release\n'; }
fail() { printf '[demo-evidence] %s\n' "$1" >&2; exit 1; }
action="${1:-}"
case "$action" in
  -h|--help) [[ $# == 1 ]] || fail "Invalid arguments."; usage; exit 0 ;;
  last-runs) [[ $# == 1 || ( $# == 2 && "$2" == --json ) ]] || fail "Invalid arguments." ;;
  prod-release) [[ $# == 1 ]] || fail "Invalid arguments." ;;
  *) usage >&2; exit 2 ;;
esac
base="${LG_BASE:-/opt/learnguard}"
live="$base/deploy/digitalocean"
env_file="$live/.env"
get_env() { [[ ! -r "$env_file" ]] || awk -v key="$1" 'index($0,key "=")==1 {print substr($0,length(key)+2); exit}' "$env_file"; }
data_root="${LG_DATA_ROOT:-$(get_env LG_DATA_ROOT)}"
data_root="${data_root:-$base/data}"
[[ "$data_root" == /* && "$data_root" != / ]] || fail "Invalid data root."
if [[ "$action" == last-runs ]]; then
  runs="$(docker exec lg-airflow-scheduler airflow dags list-runs learnguard_drift_retrain --output json 2>/dev/null)" || fail "Cannot list Airflow runs."
  LG_EVIDENCE_RUNS="$runs" python3 - "$data_root" "${2:-}" <<'PYCODE'
import hashlib, json, os, re, sys
from pathlib import Path
root = Path(sys.argv[1])
art = root / 'artifacts-demo'
names = ('baseline_no_drift', 'gradual_covariate_drift', 'new_semester_cohort', 'corrupted_feed_quarantine', 'rejected_challenger_guard')
missing = 'not found'
def load(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
def records():
    try:
        for line in (art / 'pipeline-runs/history.jsonl').read_text().splitlines():
            try:
                record = json.loads(line)
                if isinstance(record, dict): yield record
            except ValueError: pass
    except OSError: pass
    latest = load(art / 'pipeline-runs/last_run.json')
    if isinstance(latest, dict): yield latest
history = list(records())
try:
    runs = json.loads(os.environ['LG_EVIDENCE_RUNS'])
    if not isinstance(runs, list): raise ValueError()
except ValueError:
    sys.exit('Cannot parse Airflow runs.')
result = []
for name in names:
    candidates = []
    for run in runs:
        if not isinstance(run, dict): continue
        rid = run.get('run_id', '')
        if not isinstance(rid, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', rid): continue
        if run.get('state') not in ('success', 'failed') or not run.get('end_date'): continue
        quality = load(art / 'data-quality' / (rid + '.json'))
        manifest = load(root / 'lake/manifests' / (rid + '.json'))
        if not any(isinstance(v, dict) and v.get('sim_run_id') == rid and v.get('scenario') == name for v in (quality, manifest)): continue
        candidates.append(run)
    row = dict.fromkeys(('dag_run_id', 'state', 'start_date', 'end_date', 'worker_run_id', 'drift_decision', 'pipeline_outcome', 'champion_changed', 'failed_gates'), missing)
    row['scenario'] = name
    if candidates:
        run = max(candidates, key=lambda r: str(r['end_date']))
        for key, source in (('dag_run_id','run_id'), ('state','state'), ('start_date','start_date'), ('end_date','end_date')):
            row[key] = run.get(source) or missing
        token = hashlib.sha256(('learnguard_drift_retrain:' + run['run_id']).encode()).hexdigest()[:20]
        pattern = re.compile(r'^af-' + token + r'-(?:drift_check|retrain)-[0-9]+$')
        matches = [r for r in history if isinstance(r.get('run_id'), str) and pattern.fullmatch(r['run_id'])]
        if matches:
            rec = max(matches, key=lambda r: str(r.get('finished_at', '')))
            row['worker_run_id'] = rec['run_id']
            decision = rec.get('drift_status')
            if decision in ('NO_DRIFT', 'DRIFT_RETRAIN_RECOMMENDED', 'DATA_QUALITY_OR_SEMANTIC_FAILURE'):
                row['drift_decision'] = decision
            outcome = rec.get('outcome')
            if outcome in ('detect_only', 'skipped', 'retrained', 'rejected', 'failed'):
                row['pipeline_outcome'] = outcome
            if outcome in ('detect_only', 'rejected'):
                row['champion_changed'] = 'false'
            elif outcome == 'retrained':
                row['champion_changed'] = 'true'
            if rec.get('outcome') == 'rejected':
                gates = []
                for gate in ('data', 'ml', 'behavioral'):
                    card = load(art / 'evaluations' / rec['run_id'] / ('eval_' + gate + '.json'))
                    if isinstance(card, dict) and any(isinstance(c, dict) and c.get('status') == 'fail' for c in card.get('checks', [])): gates.append(gate)
                row['failed_gates'] = ', '.join(gates) or missing
    result.append(row)
if sys.argv[2] == '--json': print(json.dumps(result))
else:
    for row in result:
        print(' | '.join(f'{k}={v}' for k, v in row.items()))
PYCODE
  exit $?
fi
accounts="${LG_APP_ACCOUNTS:-$live/.app-accounts}"
[[ -r "$accounts" ]] || fail "Cannot read advisor accounts."
want="$(get_env SEED_ADVISOR_EMAIL)"; want="${want:-advisor@learnguard.vn}"
email='' password=''
while IFS=: read -r e p || [[ -n "$e" ]]; do
  [[ -z "$e" || "$e" == \#* || -z "$p" ]] && continue
  if [[ -z "$email" || "$e" == "$want" ]]; then email="$e"; password="$p"; fi
  [[ "$e" != "$want" ]] || break
done < "$accounts"
[[ -n "$password" ]] || fail "Advisor account not found."
host="$(get_env SERVER_NAME)"; host="${host:-${LG_DEMO_HOST:-}}"
port="$(get_env HTTP_PORT)"; port="${port:-80}"
if [[ -n "${LG_DEMO_BASE_URL:-}" ]]; then api="${LG_DEMO_BASE_URL%/}"
elif [[ "$(get_env ENABLE_TLS)" == true && "$host" =~ ^[a-zA-Z0-9][a-zA-Z0-9.-]*$ ]]; then api="https://$host"
else api="http://127.0.0.1:$port"; fi
login="$(jq -nr --arg e "$email" --arg p "$password" '"data = " + ({email:$e,password:$p}|tojson|tojson)' | curl -fsS -K - --max-time 15 -H 'Content-Type: application/json' "$api/api/auth/login" 2>/dev/null)" || fail "Advisor login failed."
token="$(jq -er '.access_token // .token | select(type == "string" and length > 0)' <<< "$login" 2>/dev/null)" || fail "Advisor login returned no token."
response="$(jq -nr --arg token "$token" '"header = " + ("Authorization: Bearer " + $token | tojson)' | curl -fsS -K - --max-time 15 "$api/api/predictions?limit=1" 2>/dev/null)" || fail "Prediction request failed."
total="$(jq -er '.total | select(type == "number" and . >= 0)' <<< "$response" 2>/dev/null)" || total='not found'
release="$(jq -er '.current_release.release_id | select(type == "string" and test("^[A-Za-z0-9._-]+$"))' "$data_root/artifacts/model-releases/active_release.json" 2>/dev/null)" || release='not found'
printf 'timestamp=%s release_id=%s prediction_total=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$release" "$total"
