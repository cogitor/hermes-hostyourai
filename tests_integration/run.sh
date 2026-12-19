#!/usr/bin/env bash
# Provision one pinned host and run one integration suite in a disposable environment.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

if [[ ( $# != 4 && $# != 5 ) || ! $1 =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ || ! $2 =~ ^[0-9a-f]{40}$ \
      || ! $3 =~ ^(legacy|dispatch)$ || ! $4 =~ ^(yes|no)$ \
      || ( $# == 5 && ( ! $5 =~ ^(agent-loop|chat-wire)$ || $4 != no ) ) ]]; then
  echo 'Usage: bash tests_integration/run.sh vX.Y.Z <full commit SHA> <legacy|dispatch> <yes|no: validate plugin> [agent-loop|chat-wire (no validation)]' >&2
  exit 2
fi
tag=$1 revision=$2 dispatch=$3 validate=$4 suite=${5:-routing-reset}
python=$(command -v python3)
if [[ $("$python" -I -V) != 'Python 3.14.'* ]]; then
  echo 'Integration runner requires Python 3.14' >&2
  exit 2
fi

if [[ $suite != routing-reset ]]; then
  if ! env -i PATH=/usr/bin:/bin bwrap --unshare-net --unshare-pid --die-with-parent \
    --ro-bind / / --dev /dev --proc /proc -- /usr/bin/true; then
    echo "$suite requires working Bubblewrap network and PID namespaces" >&2
    exit 1
  fi
fi

scratch=$(mktemp -d "${TMPDIR:-/tmp}/hyai-matrix.XXXXXXXX")
trap 'rm -rf -- "$scratch"' EXIT
mkdir "$scratch/home" "$scratch/tmp"
source_dir="$scratch/hermes-source"
venv="$scratch/hermes-venv"

isolated() {
  env -i HOME="$scratch/home" HERMES_HOME="$scratch/home/.hermes" TMPDIR="$scratch/tmp" \
    PATH="$venv/bin:$scratch/bootstrap/bin:$PATH" PIP_CONFIG_FILE=/dev/null GIT_TERMINAL_PROMPT=0 "$@"
}

# Clone the release tag without checking it out. Reject moved tags before building anything.
isolated git clone --quiet --depth 1 --no-checkout --branch "$tag" \
  https://github.com/NousResearch/hermes-agent.git "$source_dir"
resolved=$(isolated git -C "$source_dir" rev-parse --verify "refs/tags/$tag^{commit}")
if [[ $resolved != "$revision" ]]; then
  echo "Hermes $tag resolved to $resolved, expected $revision" >&2
  exit 1
fi
isolated git -C "$source_dir" checkout --quiet --detach "$revision"
printf 'Verified upstream %s -> %s\n' "$tag" "$revision"

# Use the release's lockfile and dependency overrides, not a fresh pip resolution.
isolated "$python" -I -m venv "$scratch/bootstrap"
isolated "$scratch/bootstrap/bin/python" -I -m pip --disable-pip-version-check install --only-binary=:all: uv==0.13.5
isolated UV_PROJECT_ENVIRONMENT="$venv" "$scratch/bootstrap/bin/uv" sync --project "$source_dir" \
  --locked --no-default-groups --no-managed-python --python "$python"

if [[ $suite != routing-reset ]]; then
  # The parent launcher's fresh home is separate from provisioning. The harness
  # launches every scenario in its own network-denied Bubblewrap sandbox.
  mkdir "$scratch/loop-home"
  entry=test_same_turn_agent_loop.py
  parent_tmp="$scratch/tmp"
  if [[ $suite == chat-wire ]]; then
    entry=test_chat_compatibility.py
    parent_tmp="$scratch/loop-home"
  fi
  env -i PATH=/usr/bin:/bin HOME="$scratch/loop-home" HERMES_HOME="$scratch/loop-home" \
    TMPDIR="$parent_tmp" "$venv/bin/python" -I -B "tests_integration/$entry" \
    --source "$source_dir" --revision "$revision" --dispatch "$dispatch"
  exit 0
fi

isolated "$venv/bin/python" -I -B tests_integration/test_routing_reset.py \
  --source "$source_dir" --revision "$revision" --dispatch "$dispatch"

if [[ $validate == yes ]]; then
  isolated "$venv/bin/hermes" plugins validate hostyourai --install-deps
fi
