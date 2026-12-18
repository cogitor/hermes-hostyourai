#!/usr/bin/env bash
# Provision and exercise one CI matrix row in a disposable environment.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

if [[ $# != 4 || ! $1 =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ || ! $2 =~ ^[0-9a-f]{40}$ \
      || ! $3 =~ ^(legacy|dispatch)$ || ! $4 =~ ^(yes|no)$ ]]; then
  echo "Usage: bash tests_integration/run.sh vX.Y.Z <full commit SHA> <legacy|dispatch> <yes|no: validate plugin>" >&2
  exit 2
fi
tag=$1 revision=$2 dispatch=$3 validate=$4
python=$(command -v python3)
if [[ $("$python" -I -V) != 'Python 3.14.'* ]]; then
  echo 'R6 matrix requires Python 3.14' >&2
  exit 2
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
isolated "$venv/bin/python" -I -B tests_integration/test_routing_reset.py \
  --source "$source_dir" --revision "$revision" --dispatch "$dispatch"

if [[ $validate == yes ]]; then
  isolated "$venv/bin/hermes" plugins validate hostyourai --install-deps
fi
