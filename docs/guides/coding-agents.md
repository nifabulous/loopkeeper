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
