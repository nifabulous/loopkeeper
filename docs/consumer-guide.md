# Loopkeeper consumer guide

Loopkeeper is consumed through immutable reusable-workflow calls or the
provider-neutral CLI. Copy one of the files under `examples/github/`, replace
the `example-org/loopkeeper` fixture slug and the 40-hex release SHA, then
review the resulting permissions before enabling the workflow.

## PR review

For the normal setup, use `pr-review-posting-caller.yml`. It calls the
`.github/workflows/pr-review-posting.yml` entrypoint, requests
`pull-requests: write`, and posts the complete review comment by default.
Set `post_comments: false` to keep the run artifact-only, or use
`pr-review-caller.yml` when the caller should request only
`contents: read`, `actions: read`, `checks: read`, `issues: read`, and
`pull-requests: read`.

Both entrypoints require `issues: read`. The eligibility probe reads the
pull request's timeline to establish who applied the approval label, and that
timeline is served by the issues API. A caller that omits the scope does not
degrade gracefully: a reusable workflow may not request a permission its
caller withheld, so GitHub rejects the run with `startup_failure` before any
job begins, and no review is produced or reported.

The read-only entrypoint remains available as the least-privilege option. The
posting entrypoint's default is deliberately scoped to that explicit posting
caller; selecting the read-only entrypoint never grants write permission.

### Reviewing pull requests from forks

Same-repository pull requests are reviewed automatically. A fork is reviewed
only when a maintainer or admin applies the `loopkeeper-approved` label.

The label is not itself the authorization — GitHub labels are not protected and
anyone with triage permission can apply one. Loopkeeper checks the *actor who
applied the currently effective label* and requires their current repository
`role_name` to be exactly `maintain` or `admin`. A Write-role contributor
cannot authorize a fork, and removing the label or downgrading that actor's
role withdraws the approval on the next run.

The shipped templates listen for `labeled` and `unlabeled` so approval and
revocation both trigger a fresh evaluation. Keep those trigger types if you
adapt a template.

If the eligibility probe cannot read the evidence it needs, it fails closed and
the fork is not reviewed. See the fork-authorization section of
[`docs/github-adapter.md`](github-adapter.md) for the full contract.

The caller owns all triggers. The reusable workflow accepts only
`workflow_call`, resolves the consumer default-branch SHA from GitHub, and
checks out the consumer and Loopkeeper repositories into separate directories.
When a completed CI run is associated with multiple pull requests, the caller
fans out one matrix job per still-open PR whose current head matches the run
SHA. It re-fetches each PR before selection and refuses to guess if any target
cannot be verified; it never chooses only the first association.
The shipped caller templates intentionally omit schedules because a scheduled
event has no single PR or issue target; add a scheduler only if it enumerates
and dispatches explicit targets.
The `loopkeeper_sha` in the `uses:` pin and the input must be the same full
commit SHA. A `consumer_trusted_sha` is an optional diagnostic hint, never a
replacement for forge resolution.

Review runs publish a bounded job summary with the event, PR head, evidence
state, coverage state, artifact availability, and writer action. The uploaded
review artifact also contains `review-metadata.json` and `trailer.json`.
`trailer.json` records whether the model emitted a valid Schema-2 trailer;
`MALFORMED-TRAILER` is intentionally fail-closed and must be resolved before
expecting an automated arbiter disposition. Use these fields when diagnosing a
deferred direct run or a later exact-head CI replacement.

Set `ci_workflow_name` and `ci_workflow_file` to the workflow's display name and
file name (for example `CI` and `ci.yml`). Loopkeeper resolves the display name
through the bounded `/actions/workflows` API response before probing runs; it
does not compare those two strings directly. A missing, ambiguous, inactive,
truncated, or stale CI result takes the current-head fallback review path.

For a generic CI consumer, install the exact package release (`loopkeeper==0.6.0`)
from a trusted package index and run `examples/ci/generic-review.sh` or
`examples/ci/generic-triage.sh` with a caller-attested manifest.

## Local review

Install the released package in the consumer environment, then run
`loopkeeper init` and commit the starter policy and context files yourself.
`loopkeeper local-review` records reviews outside the work tree, and the
installed pre-push hook checks every pushed ref. A failed gate exits `5`.
When the push target is not `origin`, pass the same target explicitly, for
example `loopkeeper local-review --remote upstream`, so the hand-run review
uses the hook's target base.

Finding annotations are intentionally separate from review authority. To record
one, select a finding from a completed run:

```text
loopkeeper findings mark --repo PATH --run RUN_ID --finding FINDING_ID \
  --as fixed|accepted-risk|false-positive [--file FILE --category CATEGORY] \
  [--note TEXT]
loopkeeper findings list --repo PATH --json
```

Annotations are for human context only. They do not close findings, change
review memory, alter history, or affect the arbiter or push gate. If a finding
ID appears more than once in a run, provide both `--file` and `--category`.

Run records are append-only until you explicitly prune them. Preview and then
confirm an age-based cleanup like this:

```text
loopkeeper runs prune --repo PATH --older-than 30 --dry-run --json
loopkeeper runs prune --repo PATH --older-than 30 --yes
```

The newest run is retained by default, and runs referenced by finding
dispositions are retained. Use `--keep N` to change the newest-run retention.

When a provider returns token counters, new run records and the dashboard's
run history show input, output and total tokens. Providers that omit usage leave
the field unset; Loopkeeper does not invent a cost without a pricing contract.

To opt into estimates, set both rates as integer microdollars per million
tokens (for example, `1500000` is $1.50 per million):

```json
{"schema":1,"input_cost_per_million_usd_micros":1500000,"output_cost_per_million_usd_micros":6000000}
```

The estimate is recorded in microdollars and is advisory, not a billing
statement.

The repository branch screen also attempts a read-only GitHub pull-request
lookup through the locally authenticated `gh` CLI. It never writes to GitHub;
if `gh` is unavailable, unauthenticated, or the repository is not a GitHub
owner/name, the dashboard reports that hosted data is unavailable and continues
to show local branches.

Azure DevOps repositories are supported through the read-only `az repos pr`
commands when their `origin` URL is an Azure DevOps URL and the CLI is
authenticated. Hosted review history remains display-only; Loopkeeper does not
post comments, approve, merge or update checks.

Sessions are bounded operational coordination. They can pause for a human at
the soft gate, stop at the hard cap, and be cancelled without changing the
review history or push decision:

```text
loopkeeper sessions start --repo PATH --branch NAME --head REV --json
loopkeeper local-review --repo PATH --committed --session SESSION_ID --json
loopkeeper local-review --repo PATH --committed --intent PATH --json
loopkeeper sessions list --repo PATH --json
loopkeeper sessions show --repo PATH --session SESSION_ID --json
loopkeeper sessions resume --repo PATH --session SESSION_ID --json
loopkeeper sessions cancel --repo PATH --session SESSION_ID --json
```

Session state is advisory metadata. A session cannot bypass a fresh review,
close a P1, or authorize a protected push.

Removing a repository normally unregisters it while retaining its local runs:

```text
loopkeeper repos remove REPO_ID
```

To delete that repository's local state, use the explicit confirmation pair:

```text
loopkeeper repos remove REPO_ID --purge --yes
```

Purge is repository-scoped and cannot be combined with an unchecked or partial
confirmation. It does not remove the repository checkout, Git history, user
configuration, or trust keys.

## Issue triage

The issue examples follow the same split. The read-only caller uses the
`issue-triage-readonly.yml` reusable entrypoint and requests `issues: read`; the
posting caller uses `issue-triage.yml` and requests `issues: write`. Keeping the
write-capable entrypoint out of the read-only call is required because GitHub
validates every job permission in a cross-repository reusable workflow before
it evaluates a conditional writer. Issue comments use an issue-content
fingerprint and authenticated bot author, so a changed issue revision is a new
artifact and cannot reuse a PR review marker.

## Agent execution

The agent example is dispatch-only and artifact-oriented. Agent definitions are
read from a trusted Loopkeeper checkout and task text is passed as untrusted
input. It does not execute repository code or grant a model shell/network
capability. `verifying-executor` remains refused until a separately attested
sandbox dispatcher is supplied.

## Secrets and writes

The reusable workflows declare only the `model_api_key` secret. It is scoped to
the model invocation step and is never copied into artifacts. Comment and issue
writes require `LOOPKEEPER_OPERATOR=1` inside the adapter; read-only workflows
leave that variable unset or set to `0`. A reusable workflow cannot elevate a
caller's permissions, so keep the read-only and posting caller files separate.

## Release checklist

- Replace the fixture slug and release SHA in every `# LOOPKEEPER-TEMPLATE`
  caller before publication.
- Verify the `uses:` SHA and `loopkeeper_sha` input are identical and point at
  the reviewed release commit.
- Run `pytest`, `tests/github/test_automation.sh`, and the staged dogfood gates.
- Enable posting only on a disposable consumer first; keep automatic gap issue
  creation disabled until the real-PR gate has passed.
