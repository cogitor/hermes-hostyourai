# R6 and auto-task real-host integration gate

The [CI workflow](../.github/workflows/ci.yml) holds the authoritative tag-to-commit pins:

| Row | Hermes | Command entry point |
| --- | --- | --- |
| Floor | v0.21.7, the plugin manifest minimum | Handler registered with Hermes |
| Validator | v0.22.2, the existing catalog validator host | Handler registered with Hermes |
| Previous | v1.0.6 | Hermes `plugin_command_dispatch.invoke_plugin_command` |
| Current | v1.0.7 | Hermes `plugin_command_dispatch.invoke_plugin_command` |

Every row runs the full integration suite; the `validate` row also runs
`hermes plugins validate hostyourai --install-deps`. The regular `scripts/check.sh`
unit/lint/format/secret gate is unchanged.

## Run locally

From the plugin checkout on Linux with Git and Python 3.14 (with `venv`/`ensurepip`),
run the same command CI uses. For example, the floor row is:

```bash
bash tests_integration/run.sh v0.21.7 71d34bad1045610252eda02ee79549436896e784 legacy no
```

Repeat with each row's `tag`, `revision`, `dispatch`, and `validate` values from CI.
The script creates and removes a separate checkout, environment and home under `TMPDIR`.
Setup needs network access to clone the public upstream tag, install uv and sync the
upstream lockfile. uv installs Hermes
editable with the tag's pinned dependencies and overrides (plain `pip install -e` does
not honor the Pillow override needed by the 1.x pins). Validation can also provision
its own isolated dependencies.

For an already provisioned editable checkout and environment, rerun the offline tests directly:

```bash
"$venv/bin/python" -I -B tests_integration/test_routing_reset.py \
  --source "$hermes_source" --revision "$revision" --dispatch "$command_path"
```

The runner checks the peeled release tag against its full SHA before checkout. The test
runner then checks the checkout's HEAD and cleanliness, and every child checks the
actual import origins of the host modules it exercises. No `PYTHONPATH` injection or
`__version__` match is used: unstamped editable installs may report a different version.
Missing required checks, skips and expected failures fail the gate. A negative control
verifies that a child rejects a mismatched source path.

Each probe loads this checkout's plugin through real Hermes discovery with a synthetic
config in a temporary home. The before controls show the host's nested merge behavior,
the configured hints on the wire and the auto classifier being reached. Both `/hyai clear`
and `/hyai off` are checked after reset, repeat and restart in both request formats. Each
later observation uses a new turn and checks that no classifier runs, no hints are sent,
and config-only options survive.

The A2/A3 checks invoke the registered user hook once and build fresh requests before
and after a synthetic session change, using the same turn ID. In both formats, the
middleware first adds cached `chat`. After `/hyai off` or `/hyai clear` it must add
nothing; after `/hyai task code` it must preserve `code`; after `/hyai policy quality`
it must preserve cached `chat` with the new policy. The tests compare the provider's
hints to the middleware output and check that the classifier ran only once.

R6 and A2/A3 stub the classifier before model I/O. The A5/A7/A8 checks instead call
the real classifier through the registered hook and inspect its task via the real
middleware. Only HTTP is intercepted; an observing wrapper calls the host's real
`get_secret` and synchronizes worker lookups for overlap and timeout cases. Each
child rejects Python network socket activity and starts with an allowlisted
environment and synthetic home. The scope probes run with automatic thread-context
inheritance disabled, so a passing result does not depend on the Python build's default.

The scope gate checks that a bound credential beats the launch environment, that
an empty routed scope and an unbound multiplexed read both send nothing and do not
start backoff, and that two overlapping multiplexed requests use their own profiles.
A blocked worker must outlive its caller's budget, keep its original identity on
completion, and leave the fallback and the next turn's hint intact. Single-profile
environment lookup must work with the real API and when its import is unavailable.
All four current pins ship `agent.secret_scope`, so only that last control masks
the module import; it is not evidence from a pre-API Hermes release. Assertions
compare fixture identity and turn labels, not classifier headers, credentials or prompts.
These probes exercise the real hook and middleware, not the full chat loop or live inference.

## Roll the previous/current pins

When adopting a new stable upstream release, move the current release to previous and
pin the new current release in the workflow. Verify each tag from the official repository:

```bash
git ls-remote https://github.com/NousResearch/hermes-agent.git "refs/tags/$tag" "refs/tags/$tag^{}"
```

Use the peeled commit (`^{}`) for an annotated tag or the ref's SHA for a lightweight tag.
Keep the matrix names stable for required checks. Keep the floor tied to `requires_hermes`
and the catalog validator pin separate; don't roll either automatically. Update this table,
verify the actual dispatch API on the proposed pins, and rerun all rows and `scripts/check.sh`
before merging. Do not repair a moved tag by silently accepting its new SHA.
