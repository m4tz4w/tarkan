#!/usr/bin/env bash
# Installs tarkan on a Linux host: Agent Substrate in its own kind cluster.
#
#   ./install.sh                     install, or continue an interrupted install
#   ./install.sh --check             only check the requirements
#   ./install.sh --recreate-cluster  DELETE the tarkan cluster and build it again
#
# Safe to run again: finished steps are skipped.
set -euo pipefail

# Pinned on purpose: tarkan uses substrate's internal/ packages, which can
# change in any release. Change the tag and the commit together.
SUBSTRATE_REPO=https://github.com/agent-substrate/substrate.git
SUBSTRATE_TAG=v1.1.0
SUBSTRATE_COMMIT=16a64bfcacc70d0c151d3a4be810fe87632f34a5

CLUSTER=tarkan
TARKAN_HOME=${TARKAN_HOME:-$HOME/.tarkan}
VAR=$TARKAN_HOME/var
SUBSTRATE=$VAR/substrate
SOURCE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
BIN=${TARKAN_BIN:-$HOME/.local/bin}
ROLLOUT_TIMEOUT=${TARKAN_ROLLOUT_TIMEOUT:-20m}   # slow networks need far more than 60s

# Own kubeconfig, so ~/.kube/config and its current context stay untouched.
export KUBECONFIG=$VAR/kubeconfig
export KIND_CLUSTER_NAME=$CLUSTER
CONTEXT=kind-$CLUSTER

# Markers: a step writes its own only after it fully succeeded.
CLUSTER_DONE=$VAR/.cluster-ready
SUBSTRATE_DONE=$VAR/.substrate-installed
# Worker image built from the same substrate commit; tarkan apply puts it in the pool.
WORKER_IMAGES=$VAR/worker-images.txt

step() { printf '\n==> %s\n' "$*"; }
ok()   { printf '  ok    %s\n' "$*"; }
warn() { printf '  warn  %s\n' "$*" >&2; }
die()  { printf '\nerror: %s\n' "$*" >&2; exit 1; }

cluster_exists() {
  [[ -n $(docker ps -aq --filter "label=io.x-k8s.kind.cluster=$CLUSTER") ]]
}

check_requirements() {
  step "Requirements"
  local missing=0 cmd others mem_gib go_minor
  need() { printf '  MISSING  %s\n' "$*" >&2; missing=1; }

  [[ $(uname -s) == Linux ]] || die "tarkan runs on a Linux server, this is $(uname -s)"

  for cmd in git docker go kubectl python3; do
    if command -v "$cmd" >/dev/null; then ok "$cmd"; else need "$cmd"; fi
  done

  if command -v docker >/dev/null && ! docker info >/dev/null 2>&1; then
    need "access to the docker daemon (is it running, are you in the docker group?)"
  fi
  if command -v go >/dev/null; then
    go_minor=$(go env GOVERSION | sed -nE 's/^go1\.([0-9]+).*/\1/p')
    [[ ${go_minor:-0} -ge 27 ]] || need "Go 1.27 or newer (found $(go env GOVERSION))"
  fi
  # Ubuntu ships python3 without the venv module.
  if command -v python3 >/dev/null; then
    python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || need "Python 3.11 or newer"
    python3 -c 'import venv, ensurepip' 2>/dev/null || need "python3-venv (sudo apt install python3-venv)"
  fi
  # Without KVM substrate silently installs with no microVM support.
  if [[ -e /dev/kvm ]]; then ok "/dev/kvm"; else need "/dev/kvm (virtualization enabled in BIOS?)"; fi

  [[ $missing -eq 0 ]] || die "install what is missing, then run this again"

  mem_gib=$(awk '/^MemTotal/{print int($2/1048576)}' /proc/meminfo)
  if [[ $mem_gib -ge 24 ]]; then ok "${mem_gib} GiB RAM"; else warn "${mem_gib} GiB RAM: use a smaller worker pool"; fi

  others=$(docker ps --filter label=io.x-k8s.kind.cluster \
             --format '{{.Label "io.x-k8s.kind.cluster"}}' | sort -u | grep -vx "$CLUSTER" || true)
  if [[ -n $others ]]; then
    warn "other kind clusters are running: $(echo "$others" | xargs)"
    warn "they share RAM with tarkan; to stop one without deleting it: docker stop <name>-control-plane"
  fi
}

fetch_substrate() {
  step "Substrate source ($SUBSTRATE_TAG)"
  if [[ ! -d $SUBSTRATE/.git ]]; then
    git -c advice.detachedHead=false clone -q --depth 1 --branch "$SUBSTRATE_TAG" "$SUBSTRATE_REPO" "$SUBSTRATE"
  elif [[ $(git -C "$SUBSTRATE" rev-parse HEAD) != "$SUBSTRATE_COMMIT" ]]; then
    git -C "$SUBSTRATE" fetch -q --depth 1 origin tag "$SUBSTRATE_TAG"
    git -C "$SUBSTRATE" -c advice.detachedHead=false checkout -q "$SUBSTRATE_TAG"
  fi
  [[ $(git -C "$SUBSTRATE" rev-parse HEAD) == "$SUBSTRATE_COMMIT" ]] \
    || die "$SUBSTRATE_TAG is not the expected commit $SUBSTRATE_COMMIT"
  ok "$SUBSTRATE"
}

create_cluster() {
  step "Cluster '$CLUSTER' and registry localhost:5001"
  # create-kind-cluster.sh deletes a cluster of the same name without asking,
  # so it must never run while ours exists, unless that was requested.
  if cluster_exists && [[ $RECREATE -eq 0 ]]; then
    [[ -f $CLUSTER_DONE ]] || die "cluster '$CLUSTER' exists, but its setup did not finish.
       To delete it and start over: $0 --recreate-cluster"
    kubectl --context "$CONTEXT" get --raw=/readyz >/dev/null \
      || die "cluster '$CLUSTER' does not answer. If it is stopped: docker start $CLUSTER-control-plane"
    ok "already there"
    return
  fi
  rm -f "$CLUSTER_DONE" "$SUBSTRATE_DONE" "$WORKER_IMAGES"
  (cd "$SUBSTRATE" && hack/create-kind-cluster.sh)
  touch "$CLUSTER_DONE"
  ok "created"
}

install_substrate() {
  step "Substrate in the cluster (first run takes a while)"
  if [[ -f $SUBSTRATE_DONE && $(<"$SUBSTRATE_DONE") == "$SUBSTRATE_COMMIT" ]]; then
    ok "already installed"
    return
  fi
  (cd "$SUBSTRATE" && go run ./cmd/ate-setup deploy ate-system \
    --no-dev-env --kind --kind-cluster-name "$CLUSTER" --context "$CONTEXT" \
    --rollout-timeout "$ROLLOUT_TIMEOUT" \
    --credential-provider '{"name":"k8s.io"}' \
    --ingress-allowed-spiffe-ids spiffe://cluster.local/ns/ate-system/sa/atenet-client)
  echo "$SUBSTRATE_COMMIT" > "$SUBSTRATE_DONE"
  ok "installed"
}

build_worker_image() {
  step "Worker image"
  # The first line records the substrate commit the images were built from.
  if [[ -f $WORKER_IMAGES && $(head -1 "$WORKER_IMAGES") == "# $SUBSTRATE_COMMIT" ]]; then
    ok "already built: $(sed -n 's/^ateworker-microvm: //p' "$WORKER_IMAGES")"
    return
  fi
  local out
  out=$(cd "$SUBSTRATE" && go run ./cmd/ate-setup publish worker-images \
    --no-dev-env --kind --kind-cluster-name "$CLUSTER" --context "$CONTEXT")
  grep -q '^ateworker-microvm: .*@sha256:' <<<"$out" \
    || die "ate-setup printed no ateworker-microvm image:
$out"
  { echo "# $SUBSTRATE_COMMIT"; grep '^ateworker-' <<<"$out"; } > "$WORKER_IMAGES"
  ok "$(sed -n 's/^ateworker-microvm: //p' "$WORKER_IMAGES")"
}

install_tools() {
  step "kubectl-ate"
  mkdir -p "$BIN"
  (cd "$SUBSTRATE" && GOBIN=$BIN go install ./cmd/kubectl-ate)
  ok "$BIN/kubectl-ate"
  case ":$PATH:" in
    *":$BIN:"*) ;;
    *) warn "$BIN is not in PATH; add to ~/.bashrc: export PATH=\"$BIN:\$PATH\"" ;;
  esac
}

install_cli() {
  step "tarkan CLI"
  if [[ ! -f $SOURCE/pyproject.toml ]]; then
    warn "skipped: run install.sh from a clone of the tarkan repo to get the CLI"
    return
  fi
  [[ -x $VAR/venv/bin/pip ]] || python3 -m venv "$VAR/venv"
  # Editable: after a git pull the CLI is up to date without reinstalling.
  "$VAR/venv/bin/pip" install -q --disable-pip-version-check -e "$SOURCE"
  ln -sf "$VAR/venv/bin/tarkan" "$BIN/tarkan"
  ok "$BIN/tarkan"
  TARKAN_HOME=$TARKAN_HOME "$BIN/tarkan" init
}

install_dispatcher() {
  step "dispatcher"
  # Its go.mod finds substrate at ../../.tarkan/var/substrate.
  if [[ ! $SOURCE/../.tarkan/var/substrate -ef $SUBSTRATE ]]; then
    warn "skipped: the tarkan clone must be in the same directory as .tarkan"
    return
  fi
  go -C "$SOURCE/dispatcher" build -o "$BIN/dispatcher" .
  ok "$BIN/dispatcher"
}

RECREATE=0
case ${1:-} in
  "") ;;
  --check) check_requirements; exit 0 ;;
  --recreate-cluster) RECREATE=1 ;;
  -h|--help) sed -n '2,8s/^# \{0,1\}//p' "$0"; exit 0 ;;
  *) die "unknown option: $1 (see --help)" ;;
esac

check_requirements
mkdir -p "$VAR"
fetch_substrate
create_cluster
install_substrate
build_worker_image
install_tools
install_cli
install_dispatcher

step "Done"
echo "  To use this cluster in your shell:"
echo "    export KUBECONFIG=$KUBECONFIG"
echo "    kubectl get pods -n ate-system"
