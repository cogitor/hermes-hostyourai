# Routing, auto-task and chat compatibility integration gates

The [CI workflow](../.github/workflows/ci.yml) holds the authoritative tag-to-commit pins:

| Row | Hermes | Command entry point |
| --- | --- | --- |
| Floor | v0.21.7, the plugin manifest minimum | Handler registered with Hermes |
| Validator | v0.22.2, the existing catalog validator host | Handler registered with Hermes |
| Previous | v1.0.6 | Hermes `plugin_command_dispatch.invoke_plugin_command` |
| Current | v1.0.7 | Hermes `plugin_command_dispatch.invoke_plugin_command` |

Every row runs `test_routing_reset.py`; the `validate` row also runs
`hermes plugins validate hostyourai --install-deps`. The regular `scripts/check.sh`
unit/lint/format/secret gate is unchanged. A separate `agent-loop (current)` job
runs only the full behavioral suite on the same current host pin. It shares the
provisioning script, not the environment, and does not rerun the routing-reset or
catalog checks. The four-host behavioral run is a pre-release check, not a second
CI matrix.

## Run the offline chat compatibility checks (R16/R17)

CI runs `chat-wire (floor)` and `chat-wire (current)` independently. Both use
the agent-loop Bubblewrap prerequisites below. Real Hermes turns reach the SDK's
serialized HTTP request, intercepted locally to simulate error 3051. No live
inference or credentials are needed. The floor checks named and bare custom
routes; current also covers overrides, mixed-case hosts and non-target controls.

```bash
bash tests_integration/run.sh v0.21.7 71d34bad1045610252eda02ee79549436896e784 legacy no chat-wire
bash tests_integration/run.sh v1.0.7 364f6582025d4c9c85690e1030924699f175b02d dispatch no chat-wire
```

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

## Run the offline agent-loop suite

On Linux with Git and Python 3.14 (`venv`/`ensurepip`), install Bubblewrap (`bwrap`)
and ensure it can create network and PID namespaces as a regular user. The CI job
uses an Ubuntu 22.04 hosted runner. Missing Bubblewrap or unavailable namespaces
fails before provisioning; do not run as root, relax the host's security policy, or
fall back to an online run.

Before release, run all four commands below from the plugin checkout. A nonzero
exit blocks release. The final command is also the one run by current-host CI.
The optional `agent-loop` argument selects only the behavioral suite; the existing
four-argument `run.sh` commands still run the routing-reset suite and, where elected,
the catalog validator.

```bash
(
  set -e
  bash tests_integration/run.sh v0.21.7 71d34bad1045610252eda02ee79549436896e784 legacy no agent-loop
  bash tests_integration/run.sh v0.22.2 d923a5eb487a17c0a68801bba9ef0f56c81040a8 legacy no agent-loop
  bash tests_integration/run.sh v1.0.6 bfc3c81caa2837c53baa6930c3c9a458b1c0acc0 dispatch no agent-loop
  bash tests_integration/run.sh v1.0.7 364f6582025d4c9c85690e1030924699f175b02d dispatch no agent-loop
)
```

To rerun without downloading anything, use an already verified clean editable
checkout and its Python 3.14 environment, with `scratch_home` pointing to an empty
disposable directory. For example, on the current pin:

```bash
env -i PATH=/usr/bin:/bin HOME="$scratch_home" HERMES_HOME="$scratch_home" TMPDIR="$scratch_home" \
  "$venv/bin/python" -I -B tests_integration/test_same_turn_agent_loop.py \
  --source "$hermes_source" --revision 364f6582025d4c9c85690e1030924699f175b02d \
  --dispatch dispatch
```

Use the workflow pin and command path for the checked-out version. The harness
rejects a dirty checkout, a wrong HEAD, wrong module origins, and `legacy` on a
host with shared dispatch. Provisioning is separate from testing: each probe gets
a separate scratch home and process, a cleared environment, a read-only checkout,
and a private network namespace with only loopback. A Python audit hook records and
blocks DNS lookups, connects, and datagram sends even when the caller catches the
exception. The two OpenRouter exercises seed invented entries in the host's metadata
and capability caches; there is no network allowlist. The parent discards child logs
and reports only fixed setup errors and sanitized assertions.

The suite drives `AIAgent.run_conversation`: the real pre-call hook, classifier
worker, provider, middleware, tool loop, retry and `/hyai` command handling all
run on Hermes. A scripted completions client supplies tool, retry and final replies;
the classifier's inference function is stubbed in these scenarios. The session switch
simulates the ID change, not a full compression. No live API calls, key-scope checks or
gateway behavior are exercised.

A full run must execute 14 methods and 30 scenario/format probes (both `off`
and `clear` in each format). The output includes the result and child time for each
probe, plus suite totals. A missing/duplicate case, failed or incomplete child,
skipped case, expected failure or unexpected success fails the run. A nonzero exit
with setup errors does **not** establish that the behavioral assertions caught a defect.
`--explore body` or `--explore headers` runs **only** the same-model/different-provider
observation; it is neither a full run nor a statement of expected behavior.

### Add a scenario

1. Write an action in `test_same_turn_agent_loop.py` and register its stable ID in
   `SCENARIOS`. Use `loop.run(...)` with `tool_reply`, `retry_reply` and `finish_reply`;
   an action on a step runs *after* the request is observed, before the reply goes
   back to Hermes. End each turn with `finish_reply()` and use no more than two
   consecutive unknown-tool rounds. Use `loop.command()` for real registered commands.
2. Add an assertion method or extend an existing one using `each_format` and record
   its scenario ID in `REQUIRED`. Assert exact request order and hints with `wires`
   (it also checks the opposite channel), with a positive control and classifier
   count when relevant. Pass only synthetic observations to the parent; do not return
   raw prompts, request kwargs, session IDs or command text.
3. Run the full command above. To validate a regression, run the same two test files
   with a disposable `git archive` of the known-bad `hostyourai/` alongside them.
   Compare case IDs and exact assertion deltas, not merely exit status. Don't leave a
   failing baseline marked as `expectedFailure` or modify production to make it pass.

## Roll the previous/current pins

When adopting a new stable upstream release, move the current release to previous and
pin the new current release in the routing-reset, agent-loop and chat-wire rows.
Update `CURRENT` in `test_chat_compatibility.py` and rerun both chat-wire rows.
Verify each tag from the official repository:

```bash
git ls-remote https://github.com/NousResearch/hermes-agent.git "refs/tags/$tag" "refs/tags/$tag^{}"
```

Use the peeled commit (`^{}`) for an annotated tag or the ref's SHA for a lightweight tag.
Keep the matrix names stable for required checks. Keep the floor tied to `requires_hermes`
and the catalog validator pin separate; don't roll either automatically. Update the table and
pre-release commands here, verify the actual dispatch API on the proposed pins, and rerun both
suites on all four rows and `scripts/check.sh` before merging. Do not repair a moved tag by
silently accepting its new SHA.
