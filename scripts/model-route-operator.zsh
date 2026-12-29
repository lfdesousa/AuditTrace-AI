#!/usr/bin/env zsh
# PER-ROUTE UPSTREAM KEY -- operator functions for the laptop route switch.
# zsh (the operator's login shell). Source once per terminal:
#   source scripts/model-route-operator.zsh
# ORDER. The deployer first writes the NEW wrapper and the pointer (no deploy).
# Then, as ONE chain:
#   rk_pin && rk_seed && rk_files            (a step that fails stops the chain)
# Then the deployer records the manifest (rk_manifest) and runs the first deploy
# (it goes out OFF).
#   route_switch on | route_switch off       (any time after it)
# No function prints a secret. No private location is built in: set these first.
#   RK_V           values folder (route files, wrapper pointer)     -- every command
#   RK_SHARED_DIR  folder of the shared llama key (llama-api-key.txt)  -- seeding, on
#   RK_KEY_FILE    file holding the provider token                  -- seeding, on
#   RK_INPUTS      JSON file carrying the provider's ai_base_url    -- rk_files
# `route_switch off` needs RK_V only.
#
# ROLLING BACK TO A BUILD FROM BEFORE PER-ROUTE KEYS (spec gate r3 condition C1).
# A tree from before that build cannot load an object-form route: the memory
# server does not start. The deploy runner keeps stored values
# (--reset-then-reuse-values), so leaving the route files out is NOT enough.
#   1. Before the FIRST deploy of the route build, record the current Helm
#      revision in the runbook as "last revision before the route build"
#      (helm -n audittrace history audittrace --max 1).
#   2. Go back with `helm rollback audittrace <a revision from before that
#      build>`, never with an upgrade from the old tree first: rollback restores
#      that revision's stored values. Only then point the pointer file at the old
#      wrapper, without the two route files in its chain.
#   3. Before ANY later upgrade from the old tree, the live Deployment must show
#      no route prefix: `rk_live` must print `absent`.
#   4. That `helm rollback` restores the stored values is a live check: run
#      rk_live right after it.
# A null overlay is NOT a safe substitute: run twice it renders {"<prefix>": null},
# which the old build also refuses.

RK_PREFIXES=("swiss-ai/apertus" "qwen/qwen3.5-397b")
RK_ENV_NAME="AUDITTRACE_ROUTE_KEY_INFOMANIAK"
RK_FLAGS=(--route-keys-only --route-keys-check)
RK_PRESENT_LINE="route-key present: kv/audittrace/llm/routes/infomaniak"   # printed on stdout by --route-keys-check, only after Vault confirmed the path

_rk_script_ok() {   # the pinned tree's setup-vault.sh names BOTH flags. Checked as TEXT, never by running it:
  emulate -L zsh    # a script that does not know them ignores its arguments and runs IN FULL (gate r2 B1).
  local s="$RK_WT/scripts/setup-vault.sh" f
  [[ -n "$RK_WT" && -x "$s" ]] || return 1
  for f in $RK_FLAGS; do grep -v '^[[:space:]]*#' "$s" | grep -qF -e "$f" || return 1; done
}

rk_pin() {
  emulate -L zsh
  export KUBECONFIG="${RK_KUBECONFIG:-$HOME/.kube/config}"
  export AUDITTRACE_EXPECTED_NODE="${RK_NODE:-${(L)$(hostname)}}"   # Kubernetes lowercases node names
  typeset -g RK_WRAPPER="" RK_WT=""
  [[ -n "$RK_V" ]] || { print -u2 "REFUSE: set RK_V (the values folder)"; return 1; }
  typeset -g RK_DEF="$RK_V/values-laptop-infomaniak-route.yaml"
  typeset -g RK_STATE="$RK_V/values-laptop-infomaniak-route-state.yaml"
  typeset -g RK_POINTER="$RK_V/laptop-current-wrapper.path"
  [[ -r "$KUBECONFIG" ]] || { print -u2 "REFUSE: KUBECONFIG $KUBECONFIG is not readable"; return 1; }
  [[ -r "$RK_POINTER" ]] || { print -u2 "REFUSE: $RK_POINTER is missing (the deployer writes it BEFORE the operator steps, and again at every deploy)"; return 1; }
  RK_WRAPPER="$(<"$RK_POINTER")"
  [[ -x "$RK_WRAPPER" ]] || { print -u2 "REFUSE: recorded wrapper '$RK_WRAPPER' is not an executable file"; return 1; }
  local name missing=""
  for name in RK_SHARED_DIR RK_KEY_FILE RK_INPUTS; do [[ -n "${(P)name}" ]] || missing+=" $name"; done
  # RK_WT stays empty on this path, so nothing seeds; `route_switch off` only needs the wrapper.
  [[ -z "$missing" ]] || { print -u2 "REFUSE: set$missing. Seeding and 'route_switch on' are refused. 'route_switch off' still works."; return 1; }
  export SECRETS_DIR="$RK_SHARED_DIR"
  RK_WT="$(sed -n 's/^RK_WORKTREE=//p' "$RK_WRAPPER" | head -1)"
  _rk_script_ok || {
    print -u2 "REFUSE: the tree the wrapper names ('$RK_WT') has no scripts/setup-vault.sh that knows ${RK_FLAGS[*]}."
    print -u2 "        Seeding and 'route_switch on' are refused: that script would run IN FULL. 'route_switch off' still works."
    return 1; }
  print "pinned: node $AUDITTRACE_EXPECTED_NODE, wrapper $RK_WRAPPER, worktree $RK_WT"
}

_rk_vault() {   # _rk_vault <flag>... : ONE token prompt, one script call per flag, stops at the first failure.
  emulate -L zsh   # The token is typed, never echoed, never in history, unset on every path. Stdout of the last call: RK_LAST_OUT.
  local rc=0 f
  typeset -g RK_LAST_OUT=""
  _rk_script_ok || { print -u2 "REFUSE: the pinned tree's setup-vault.sh does not know ${RK_FLAGS[*]} (run rk_pin; nothing was called)"; return 1; }
  print -n -u2 "Vault token: "
  IFS= read -rs VAULT_TOKEN || { print -u2 "\nREFUSE: no Vault token read"; unset VAULT_TOKEN; return 1; }
  print -u2 ""
  [[ -n "$VAULT_TOKEN" ]] || { print -u2 "REFUSE: empty Vault token"; unset VAULT_TOKEN; return 1; }
  {
    for f in "$@"; do
      RK_LAST_OUT="$(VAULT_TOKEN="$VAULT_TOKEN" AUDITTRACE_ROUTE_KEY_FILES="infomaniak=$RK_KEY_FILE" "$RK_WT/scripts/setup-vault.sh" "$f")" || { rc=$?; break; }
    done
  } always { unset VAULT_TOKEN }
  return $rc
}

_rk_present() {   # the last script call printed the presence line, as a whole line (an identity, not an exit code)
  emulate -L zsh
  [[ $'\n'"$RK_LAST_OUT"$'\n' == *$'\n'"$RK_PRESENT_LINE"$'\n'* ]]
}

rk_seed() {   # shape pre-check here; the refusal of the shared key is INSIDE setup-vault.sh (A2-R20)
  emulate -L zsh
  [[ -n "$RK_KEY_FILE" && -s "$RK_KEY_FILE" ]] || { print -u2 "REFUSE: key file missing or empty (run rk_pin first)"; return 1; }
  tr -d '[:space:]' < "$RK_KEY_FILE" | LC_ALL=C grep -Eqx '[A-Za-z0-9._~+/=-]{20,512}' \
    || { print -u2 "REFUSE: the token has a character the Vault template cannot carry"; return 1; }
  _rk_vault --route-keys-only --route-keys-check || { print -u2 "NOT SEEDED. Do not deploy."; return 1; }
  _rk_present || { print -u2 "NOT SEEDED: the read-back did not confirm the path (no line '$RK_PRESENT_LINE'). Do not deploy."; return 1; }
  print "seeded and read back: kv/audittrace/llm/routes/infomaniak"
}

_rk_write_state() {   # _rk_write_state true|false : atomic, mode 600
  emulate -L zsh
  local tmp="$RK_STATE.tmp.$$" p
  ( umask 077
    { print "# THE SWITCH. Always the LAST file of the chain. Written by route_switch; do not edit by hand."
      print "memoryServer:\n  modelRoutes:"
      for p in $RK_PREFIXES; do print "    \"$p\": {enabled: $1}"; done
    } >| "$tmp" ) && mv -f "$tmp" "$RK_STATE"
}

rk_files() {   # the definition (ships OFF) and the state file (OFF unless it already exists)
  emulate -L zsh
  local url p
  [[ -n "$RK_V" ]] || { print -u2 "REFUSE: run rk_pin first"; return 1; }
  url="$(jq -r '[.. | .ai_base_url? | strings][0] // ""' "$RK_INPUTS")" || { print -u2 "REFUSE: cannot read the inputs file"; return 1; }
  [[ "$url" =~ '^https://api\.infomaniak\.com/2/ai/[0-9]+/openai/v1$' ]] || { print -u2 "REFUSE: unexpected ai_base_url; no file written"; return 1; }
  mkdir -p "$RK_V" || return 1
  ( umask 077
    { print "# The route DEFINITION. Ships OFF; the state file after it decides."
      print "memoryServer:\n  modelRoutes:"
      for p in $RK_PREFIXES; do print "    \"$p\": {base_url: \"$url\", api_key_env: $RK_ENV_NAME, enabled: false}"; done
      print "  modelRouteKeys:\n    $RK_ENV_NAME: {vaultPath: llm/routes/infomaniak, vaultKey: api_key}"
    } >| "$RK_DEF" ) || return 1
  [[ -e "$RK_STATE" ]] || _rk_write_state false || return 1
  print "written: $RK_DEF (definition, off) and $RK_STATE ($(rk_state))"
}

rk_state() {   # what the state file says: on | off | mixed | missing
  emulate -L zsh
  [[ -r "$RK_STATE" ]] || { print missing; return; }
  local t f
  t=$(grep -c 'enabled: true}' "$RK_STATE"); f=$(grep -c 'enabled: false}' "$RK_STATE")
  if (( t == ${#RK_PREFIXES} && f == 0 )); then print on; elif (( f == ${#RK_PREFIXES} && t == 0 )); then print off; else print mixed; fi
}

rk_live() {   # what the LIVE Deployment says, without any token: on | off | absent | mixed | unknown (C1: `absent` before an old tree's upgrade)
  emulate -L zsh   # absent = none of the prefixes is a route there (a tree from before this build); unknown = the read failed
  local doc json
  doc="$(kubectl --kubeconfig "$KUBECONFIG" -n audittrace get deploy audittrace-memory-server -o json 2>/dev/null)" || { print unknown; return; }
  json="$(print -r -- "$doc" | jq -r '[.spec.template.spec.containers[].env[]? | select(.name=="AUDITTRACE_MODEL_ROUTES") | .value][0] // "{}"' 2>/dev/null)" || { print unknown; return; }
  print -r -- "$json" | jq -r --args '[$ARGS.positional[] as $p | .[$p]] | if all(. == null) then "absent" elif all(. != null and .enabled == true) then "on" elif all(. != null and .enabled == false) then "off" else "mixed" end' $RK_PREFIXES 2>/dev/null \
    || print unknown
}

_rk_helm_status() {   # the release status, read-only and VALUES-FREE: `helm history` prints revision, status, chart, description.
  emulate -L zsh      # Never `helm get`; never `helm status -o json` (it carries the supplied values).
  local out
  out="$(helm --kubeconfig "$KUBECONFIG" -n audittrace history audittrace --max 1 -o json 2>/dev/null)" || { print unknown; return; }
  print -r -- "$out" | jq -r '.[-1].status // "unknown"' 2>/dev/null || print unknown
}

_rk_se_count() {   # model-route ServiceEntries in the namespace; "unknown" when the read fails (a failed read is never a zero)
  emulate -L zsh
  local out
  out="$(kubectl --kubeconfig "$KUBECONFIG" -n audittrace get serviceentry -o name 2>/dev/null)" || { print unknown; return; }
  print -r -- "$out" | grep -c '/model-route-'
}

_rk_se_expected() {   # on: one per distinct https host of the definition file; off: 0
  emulate -L zsh
  [[ "$1" == on ]] || { print 0; return; }
  sed -n 's|.*base_url: "https://\([^/:"]*\).*|\1|p' "$RK_DEF" | sort -u | grep -c .
}

route_switch() {
  emulate -L zsh
  local want wrc=0 rollout=complete live se helm exp
  case "$1" in on) want=true;; off) want=false;; *) print -u2 "usage: route_switch on|off"; return 2;; esac
  # Re-read the wrapper pointer (gate r3 C2): an open terminal must not re-deploy the previous
  # build. `on` stops when the pin refuses; `off` continues with the wrapper it has just read.
  rk_pin >&2 || [[ "$1" == off ]] || return 1
  [[ -x "$RK_WRAPPER" && -r "$RK_DEF" ]] || { print -u2 "REFUSE: run rk_pin first (and rk_files once)"; return 1; }
  if [[ "$1" == on ]]; then   # an ON route whose Vault path is missing stalls the Vault Agent and fails the rollout
    { _rk_vault --route-keys-check && _rk_present } \
      || { print -u2 "REFUSE: the route key is not confirmed in Vault; the state file is unchanged ($(rk_state))"; return 1; }
  fi
  _rk_write_state $want || { print -u2 "REFUSE: cannot write $RK_STATE"; return 1; }
  print "state file now says: $(rk_state). Deploying with the recorded wrapper (works from a failed release too)."
  "$RK_WRAPPER" || wrc=$?
  # The wrapper's exit code alone is NOT evidence of success (A3-R32): the facts read below are.
  kubectl --kubeconfig "$KUBECONFIG" -n audittrace rollout status deploy/audittrace-memory-server --timeout=180s >/dev/null 2>&1 || rollout=incomplete
  live="$(rk_live)"; se="$(_rk_se_count)"; helm="$(_rk_helm_status)"; exp="$(_rk_se_expected $1)"
  [[ "$1" == off && "$live" == absent ]] && live="off"   # no such route at all is off
  if (( wrc == 0 )) && [[ "$rollout" == complete && "$live" == "$1" && "$se" == "$exp" && "$helm" == deployed ]]; then
    print "ROUTE ${1:u} CONFIRMED (live Deployment env: $live; rollout complete; model-route ServiceEntries: $se of $exp expected; helm status: $helm)."
    return 0
  fi
  print -u2 "ROUTE ${1:u} NOT CONFIRMED. wrapper exit: $wrc; rollout: $rollout; live Deployment env: $live (wanted $1); model-route ServiceEntries: $se (wanted $exp); helm status: $helm (wanted deployed)."
  print -u2 "The state file says $(rk_state), so every later deploy keeps that choice."
  [[ "$1" == off ]] && print -u2 "Run 'route_switch off' again. If it is not confirmed twice: revoke the provider token at the provider (the one stop that does not depend on the cluster), then repair the release."
  return 1
}

# For the deployer (A3-R33). The chain is ONE list; the guard and the runner both receive exactly that list.
#   rk_manifest <chain files except the state file, in order>      -> the text to record (stdout)
#   rk_run_chain <worktree> <chart tree id> <manifest> <runner command...> -- <chain files, state file last>
rk_manifest() {
  emulate -L zsh
  local f
  for f in "$@"; do [[ "$f" == /* && -r "$f" ]] || { print -u2 "REFUSE: '$f' is not an absolute, readable path"; return 1; }; done
  sha256sum -- "$@"
}

rk_chain_guard() {   # rk_chain_guard <worktree> <chart tree id> <manifest> <chain files...>
  emulate -L zsh
  local wt="$1" tree="$2" manifest="$3"; shift 3
  local live got n=$#
  live="$(git -C "$wt" rev-parse "HEAD:charts/audittrace" 2>/dev/null)" || { print -u2 "REFUSE: $wt is not a checkout with charts/audittrace"; return 1; }
  [[ "$live" == "$tree" ]] || { print -u2 "REFUSE: chart CONTENT differs from the deployed one (tree $live, recorded $tree)"; return 1; }
  [[ -z "$(git -C "$wt" status --porcelain -- charts/audittrace)" ]] || { print -u2 "REFUSE: uncommitted change under charts/audittrace"; return 1; }
  (( n >= 2 )) || { print -u2 "REFUSE: the chain is too short"; return 1; }
  [[ "${@[n]}" == *-route-state.yaml && "${@[n-1]}" == *-infomaniak-route.yaml ]] \
    || { print -u2 "REFUSE: the route definition and the state file must be the LAST two files, state last"; return 1; }
  [[ -r "${@[n]}" && -r "$manifest" ]] || { print -u2 "REFUSE: the state file or the manifest is missing"; return 1; }
  got="$(rk_manifest "${@[1,n-1]}")" || { print -u2 "REFUSE: a chain file is missing or not an absolute path"; return 1; }
  [[ "$got" == "$(<"$manifest")" ]] \
    || { print -u2 "REFUSE: the chain given is not the recorded chain (names, order and content are compared as one text)"; return 1; }
}

rk_run_chain() {
  emulate -L zsh
  local wt="$1" tree="$2" manifest="$3"; shift 3
  local -a cmd chain
  local i=${@[(i)--]} f
  (( i <= $# )) || { print -u2 "usage: rk_run_chain <worktree> <tree id> <manifest> <runner command...> -- <chain files...>"; return 2; }
  cmd=("${@[1,i-1]}"); chain=("${@[i+1,-1]}")
  rk_chain_guard "$wt" "$tree" "$manifest" "${chain[@]}" || return 1
  for f in "${chain[@]}"; do cmd+=(--values "$f"); done
  ( cd "$wt" && "${cmd[@]}" )
}
