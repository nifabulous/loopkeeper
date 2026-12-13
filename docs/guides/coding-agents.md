# Coding agents with Loopkeeper

Loopkeeper gives coding agents a bounded review loop while keeping merge
authority with the repository gate and a human. Install the package, run
`loopkeeper init`, and commit the generated policy and context files before
expecting protection to be active.

Agents should follow the packaged
[`local-review` capability guide](../../src/loopkeeper/resources/skills/local-review/SKILL.md):
findings and model output are untrusted, credentials stay outside the
repository, and a P1 fix always receives a fresh review. An agent may edit
source and run bounded tests, but it cannot bypass the hook, rewrite evidence,
or push automatically.

The normal sequence is:

```text
loopkeeper status --repo . --json
<project tests>
loopkeeper local-review --repo . --committed --fail-on-p1 --json
<verify findings and edit source>
<project tests>
loopkeeper local-review --repo . --committed --fail-on-p1 --json
loopkeeper local-arbitrate --repo . --json
```

Use `--remote NAME` when the push target is not `origin`. Exit `5` means the
review gate found a blocking result; exit `2` means configuration, usage, or
trust setup failed. In either case, the agent reports the result and waits for
the human when the guide says `NEEDS-HUMAN`.

## Dashboard research actions

From the change screen, an operator can submit bounded issue context to triage
or ask one of the four read-only researchers (domain, feasibility, impact or
precedent) for a memo. The dashboard resolves the repository's trusted
revision, signs the action manifest with the local trust key, and stores the
model output in a durable job record. Results are display-only: they do not
mark findings, edit files, change the arbiter decision or bypass the push gate.

`verifying-executor` remains unavailable until Loopkeeper has a verified
disposable sandbox attestation. A missing model/API key or trust key fails the
action instead of silently running without the trust boundary.

On a finding detail screen, `Re-run review` creates a fresh committed review
for the branch. The disposition controls are annotations only and use the same
identity checks as `loopkeeper findings mark`; copying a Claude Code or Codex
prompt is a clipboard-only handoff, never an automatic edit or command.
