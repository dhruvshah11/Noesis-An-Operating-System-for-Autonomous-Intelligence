#!/usr/bin/env bash
# =====================================================================
# Noesis on Jetson: one command to check the install and run the evaluation
# =====================================================================
#   ./test.sh                      # same as ./test.sh check
#   ./test.sh check                # is everything up? how fast is the model?
#   ./test.sh quick-eval           # 5 HumanEval tasks through Noesis (~5-10 min)
#   ./test.sh eval                 # full HumanEval: baseline + Noesis + comparison
#   ./test.sh eval mbpp            # the same for MBPP
#
# Results are copied to deploy/jetson/eval-results/ and a log is written
# next to them. Long runs keep going if the terminal closes when started as:
#   nohup ./test.sh eval > eval.log 2>&1 &
# =====================================================================
set -uo pipefail
cd "$(dirname "$0")"

say()  { printf '\033[1;34m[noesis]\033[0m %s\n' "$*"; }
ok()   { printf '  \033[1;32m✓\033[0m %s\n' "$*"; }
bad()  { printf '  \033[1;31m✗\033[0m %s\n' "$*"; FAILED=1; }
die()  { printf '\033[1;31m[noesis]\033[0m %s\n' "$*" >&2; exit 1; }
FAILED=0

[ -f .env ] || die "No .env here: run ./setup.sh first."
set -a; . ./.env; set +a
API_PORT=${API_PORT:-8000}
WEB_PORT=${WEB_PORT:-3000}
API=http://127.0.0.1:${API_PORT}
command -v python3 >/dev/null || die "python3 is required (it ships with JetPack)."

# Use sudo for docker until the user's docker group membership is active.
if docker info >/dev/null 2>&1; then
  DOCKER=(docker)
else
  say "Your user cannot use Docker in this terminal yet; using sudo (log out and back in to fix that)."
  DOCKER=(sudo docker)
fi
dc() { "${DOCKER[@]}" compose --env-file .env "$@"; }

# Read one value from a JSON document on stdin: json_get 'data.checks.llm.status'
json_get() {
  python3 -c '
import json, sys
try:
    v = json.load(sys.stdin)
    for k in sys.argv[1].split("."):
        v = v[k]
    print(v)
except Exception:
    print("")
' "$1"
}

ensure_up() {
  if ! curl -fsS "${API}/health/livez" >/dev/null 2>&1; then
    say "Noesis is not answering; starting it…"
    dc up -d >/dev/null || die "Could not start the containers: ${DOCKER[*]} compose --env-file .env logs backend"
    for _ in $(seq 1 60); do curl -fsS "${API}/health/livez" >/dev/null 2>&1 && break; sleep 2; done
    curl -fsS "${API}/health/livez" >/dev/null 2>&1 || die "The backend did not start: ${DOCKER[*]} compose --env-file .env logs --tail 60 backend"
  fi
}

cmd_check() {
  say "Checking Noesis on this board"
  ensure_up
  local states
  states=$(dc ps --format '{{.Service}} {{.State}}' 2>/dev/null)
  for svc in backend frontend; do
    if grep -q "^${svc} running" <<<"$states"; then ok "${svc} container running"; else bad "${svc} container not running"; fi
  done

  local ready
  ready=$(curl -fsS "${API}/health/readyz" 2>/dev/null || true)
  [ "$(json_get data.checks.sql.status <<<"$ready")" = pass ] && ok "database" || bad "database: $(json_get data.checks.sql.error <<<"$ready")"
  local llm_status llm_detail
  llm_status=$(json_get data.checks.llm.status <<<"$ready")
  llm_detail=$(json_get data.checks.llm.detail <<<"$ready")
  if [ "$llm_status" = pass ]; then ok "model: ${llm_detail}"; else bad "model: ${llm_detail:-no answer}"; fi

  if curl -fsS -o /dev/null "http://127.0.0.1:${WEB_PORT}/"; then ok "dashboard answers on port ${WEB_PORT}"; else bad "dashboard does not answer on port ${WEB_PORT}"; fi

  # Time a short generation straight from Ollama (first call also loads the model).
  local model="${CHAT_MODEL:-qwen2.5-coder:3b}" out
  out=$(curl -fsS --max-time 300 http://127.0.0.1:11434/api/chat \
        -d "{\"model\":\"${model}\",\"messages\":[{\"role\":\"user\",\"content\":\"Write a Python one-liner that reverses a string s.\"}],\"stream\":false,\"options\":{\"num_predict\":48}}" 2>/dev/null || true)
  if [ -n "$out" ]; then
    python3 - "$out" <<'PY'
import json, sys
d = json.loads(sys.argv[1])
n, ns = d.get("eval_count", 0), d.get("eval_duration", 0)
if not (d.get("message") or {}).get("content"):
    print("  \033[1;31m✗\033[0m the model returned an empty answer")
    sys.exit(1)
if ns:
    load = d.get("load_duration", 0) / 1e9
    print(f"  \033[1;32m✓\033[0m model answers: {n / (ns / 1e9):.1f} tokens/s (model load {load:.1f}s)")
else:
    print("  \033[1;32m✓\033[0m model answers")
PY
    [ $? = 0 ] || FAILED=1
  else
    bad "Ollama did not generate with ${model} (is it pulled? ollama list)"
  fi

  local ip
  ip=$(hostname -I 2>/dev/null | awk '{print $1}')
  echo
  if [ "$FAILED" = 0 ]; then
    say "All good. Open http://${ip:-localhost}:${WEB_PORT} in a browser (phone or laptop on the same Wi-Fi)."
  else
    say "Something is wrong (see ✗ above). Send this output and: ${DOCKER[*]} compose --env-file .env logs --tail 60 backend"
    exit 1
  fi
}

run_eval() {  # run_eval <benchmark> <system> [extra args...]
  local bench=$1 system=$2; shift 2
  say "Running ${bench} · ${system} $* (progress below; ✓ = task passed)"
  dc exec -T backend python scripts/eval_codegen.py --benchmark "$bench" --system "$system" --temperature 0 --outdir /app/eval "$@"
}

copy_results() {
  mkdir -p eval-results
  dc cp backend:/app/eval/. ./eval-results/ >/dev/null && say "Results copied to $(pwd)/eval-results/"
}

print_summary() {  # print_summary <file>
  python3 - "$1" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
lo, hi = d.get("pass_at_1_ci95", [0, 0])
passed = round(d["pass_at_1"] * d["tasks"])
print(f"  {d['system']:<9} {passed}/{d['tasks']} tasks passed  pass@1 = {d['pass_at_1']:.1%}  (95% CI {lo:.1%}–{hi:.1%})  model {d['model']}  {d['wall_time_s'] / 60:.0f} min")
if not d.get("valid_for_reporting"):
    print("            (subset run: not for reporting)")
PY
}

cmd_quick_eval() {
  ensure_up
  run_eval humaneval noesis --limit 5 || die "The evaluation failed (see above)."
  copy_results
  echo; print_summary eval-results/humaneval_noesis_summary.json
  say "Smoke test done. If it looks right, run the full evaluation: ./test.sh eval"
}

cmd_eval() {
  local bench=${1:-humaneval}
  case "$bench" in humaneval|mbpp) ;; *) die "Unknown benchmark '${bench}': use humaneval or mbpp." ;; esac
  ensure_up
  mkdir -p eval-results
  local log
  log="eval-results/${bench}_$(date +%Y%m%d-%H%M).log"
  say "Full ${bench} evaluation: baseline first, then Noesis. This takes hours on a Jetson; log: ${log}"
  {
    run_eval "$bench" baseline || die "The baseline run failed (see above)."
    run_eval "$bench" noesis || die "The Noesis run failed (see above)."
    dc exec -T backend python scripts/eval_compare.py "/app/eval/${bench}_baseline_summary.json" "/app/eval/${bench}_noesis_summary.json" "/app/eval/${bench}_compare.json"
  } 2>&1 | tee "$log"
  [ "${PIPESTATUS[0]}" = 0 ] || exit 1
  copy_results
  echo; say "Results"
  print_summary "eval-results/${bench}_baseline_summary.json"
  print_summary "eval-results/${bench}_noesis_summary.json"
  echo
  say "Send these files to Claude: $(pwd)/eval-results/${bench}_baseline_summary.json, ${bench}_noesis_summary.json, ${bench}_compare.json"
}

case "${1:-check}" in
  check) cmd_check ;;
  quick-eval) cmd_quick_eval ;;
  eval) cmd_eval "${2:-humaneval}" ;;
  -h|--help|help) sed -n '2,14p' "$0" ;;
  *) die "Unknown command '$1'. Use: check | quick-eval | eval [humaneval|mbpp]" ;;
esac
