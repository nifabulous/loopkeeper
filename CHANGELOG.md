# Changelog

All notable changes to Loopkeeper are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.6.0] - 2026-12-14

### Changed

- The dashboard review action now sits with the change context, refreshes
  authoritative evidence after completion, labels the gate as a last recorded
  outcome, and keeps durable jobs recoverable when browser tracking or the
  submission response is interrupted.
- The dashboard now uses a responsive Signal Workbench foundation with a
  repository rail, light/dark/auto themes, review-freshness signal panels,
  searchable branch tables, and scoped attention summaries.
- Change details now separate findings, history, and evidence; findings have a
  keyboard-accessible inspector with scoped safe handoff copying and links to
  human annotation actions.
- Setup, hosted pull-request evidence, investigation actions and the Guide now
  make their scope, readiness, provider separation and unavailable capabilities
  explicit.
- Dashboard polish adds skip navigation, route focus restoration, explicit busy
  state, forced-colors support and narrow-viewport refinements.

## [0.5.0] - 2026-12-13

### Added

- Hosted pull-request detail now supports read-only review/check history from
  GitHub or Azure DevOps when the matching CLI is installed and authenticated.
- Optional configured per-million-token rates add a bounded estimated cost to
  new run records and the dashboard; no pricing is inferred when rates are not
  configured.

## [0.4.0] - 2026-12-13

### Added

- The dashboard can show bounded, read-only open GitHub pull requests when the
  registered repository has a GitHub slug and an authenticated `gh` CLI. Missing
  or unavailable hosted access is reported explicitly and local branches remain
  available.
- New local review records capture bounded provider token usage when the model
  returns it, and the dashboard shows input, output and total tokens per run.
  Older run record schemas remain readable and records without provider usage
  stay explicitly unpriced.
- `loopkeeper runs prune` explicitly removes old completed run records. It
  supports dry runs, age and newest-run retention limits, confirmation, and
  preserves runs referenced by finding dispositions.

- The dashboard finding screen can re-run a committed review, record the same
  human-only dispositions as `loopkeeper findings mark`, and copy bounded
  Claude Code or Codex handoff prompts. These actions never change gate or
  arbiter authority.

- The localhost dashboard can run policy-backed triage and the four read-only
  researcher agents. Inputs are bounded operator data, manifests are locally
  caller-attested, outputs are sanitized and shown as untrusted text, and the
  existing arbiter and push gate remain the only decision authorities.
- Model-backed dashboard actions use the durable job store with a bounded
  long-running deadline; deterministic actions keep their shorter deadline.

## [0.3.0] - 2026-12-12

### Added

- Read-only localhost dashboard services and API routes: registered repositories,
  local branches, change assurance, review runs, finding detail, setup readiness
  and preview, plus the capability guide. These routes reuse the CLI's status,
  history, assurance and setup authorities and never invoke a model.
- The dashboard setup screen can preview and apply the same initialization plan
  as `loopkeeper init`. Apply requests are CSRF-protected, stale-plan checked,
  serialized with the repository setup lock, and never commit or push.
- The dashboard guide exposes triage, arbiter and researcher capabilities, and
  clearly marks `verifying-executor` unavailable until a disposable sandbox
  attestation exists.
- The change screen can run the existing deterministic arbiter through a
  CSRF-protected action route. It returns an explicit no-history result and
  never starts a model call.
- Dashboard actions now have a bounded durable job substrate with atomic JSON
  records, a small worker pool and pollable status. The arbiter action uses it;
  future model-backed actions can share the same execution boundary.
- The bundled localhost dashboard shell now includes workspace, branch, change,
  finding, setup and guide screens. It uses escaped text nodes, the existing
  per-launch token boundary and no build-time or runtime frontend dependencies.
- Bounded operational sessions: `loopkeeper sessions start|list|show|resume|cancel`.
  Sessions pause at the soft gate, stop at the hard cap or repeated stuck and
  unverifiable rounds, and never affect the arbiter or push gate. Attach a
  committed `local-review` with `--session SESSION_ID` to advance a session.
- Optional change intent can be supplied with `local-review --intent PATH`.
  Intent is bounded, untrusted advisory input and its digest is bound into the
  review configuration so changing it cannot reuse an old pass.

## [0.2.0] - 2026-12-12

### Added

- `loopkeeper local-review`: review local changes without CI. Signs a
  caller-attested manifest with a local key, reads trusted files from the merge
  base, runs the review in-process with explicit credentials (never the repo's
  `.env`), and records each run under the local state directory. `--fail-on-p1`
  and `--fail-on-p2` exit 5 when the gate fails.
- `loopkeeper repos list|add|remove` for the repositories local review knows.
- `loopkeeper findings mark|list` for human-only annotations on completed local
  review findings. Dispositions are stored separately and never change prompt
  memory, history, arbitration, cache reuse, or the pre-push gate.
- `loopkeeper repos remove REPO_ID --purge --yes` for an explicit,
  repository-scoped deletion of local review state. The ordinary remove command
  continues to unregister the repository while retaining its run records.
- `loopkeeper hooks install` installs a managed `pre-push` shim into the
  repository's active hooks directory. It respects `core.hooksPath`, preserves
  a custom hook unless `--force`, and never follows or replaces a symlinked one.
- `loopkeeper hooks pre-push`, run by that shim, blocks direct pushes to
  `main` (unless `ALLOW_MAIN_PUSH=1`), and blocks every pushed ref without a
  passing, untruncated committed review of that exact commit: any P1, and any
  P2 unless `ALLOW_P2_PUSH=1`. The base is the closest remote-tracking
  `main` or `master` of the pushed remote or `upstream`, by full ref name, so
  a stale local `main`, a ref named `origin/main`, or another remote's state
  cannot stand in for the target. It reuses a matching run, reviews
  otherwise, and fails closed when `loopkeeper` is missing, no base branch
  exists, the target is a URL or an unconfigured remote, its input is
  oversized, or anything else goes wrong. Pushes allowed without a review:
  commits the pushed remote already has, commits with no net change,
  deletions, and repositories with no review policy (not set up for
  Loopkeeper).
- Local review git calls ignore `git replace` objects and grafts, so a review
  always sees the commits that are pushed.
- `loopkeeper init` sets up local review in the current repository: it creates
  `.github/codex/review-policy.md` and `.github/codex/context-files.txt` from the
  packaged starters when they are missing (never overwriting, never writing
  through a symlinked folder), installs the managed pre-push hook (a custom hook,
  or a managed one with changes of its own, is left as it is and the command says
  how to chain it or that `loopkeeper hooks install` replaces it), registers the
  repository, and prints what is left to do. It never stages, commits, switches
  branch or pushes. The starter files take effect only after you commit them and
  merge them into the base branch, because reviews read them from the merge
  base. The hook refuses the push of the branch that adds the policy until it is
  merged (its review reads the policy from the merge base), so push that branch
  once with `SKIP_LOOPKEEPER_PRE_PUSH=1`; `init` says so. A tracked starter file
  that is missing from the working tree is not recreated. `--dry-run` shows the
  plan, makes the refusals a real run would, and writes nothing (not even the
  state folder); `--no-hook` skips the hook; `--json` prints the result.
- `loopkeeper status` is a readiness checklist for the repository: the policy
  and the context files at the merge base (a file only in the working tree or
  on the branch is `waiting-for-merge`; the policy and the context files must
  fit one 120,000-byte budget, as in a review), the hook, the local key, the
  state folder, the model and API key (never printed), registration, and the
  latest review, each with the next step when something is missing. It only
  reads, and an unreadable file is a row of the list, not a failure. A hook
  counts only if it is executable and is the managed one or a custom one with a
  line that runs `loopkeeper hooks pre-push`; a comment or an `echo` that
  mentions it does not. `protection` tells installed tooling from active
  protection: `active` (a merged policy and a working hook), `blocked` (the hook
  is there but the listed context files are not all at the merge base, so every
  review fails and every push is refused), `inactive` (a merged policy but no
  working hook), `waiting-for-merge` (the policy is only in the working tree, so
  the hook lets pushes through, or is committed on the branch, so the hook
  refuses its push until the policy is merged) and `unprotected` (no policy at
  the merge base). It exits 0 whatever it finds, and 2 when the directory is not
  a git work tree.
- `loopkeeper local-history` builds a Schema 1 arbiter history from a
  branch's committed local reviews, and `loopkeeper local-arbitrate` runs the
  existing arbiter on it. Every review of a commit the branch still contains
  and its base does not is used, so a merge, a detour or a merged-in base never
  hides an earlier finding. Reviews of commits that were rewritten away
  (force-push, rebase, amend, reset, branch reuse) or that are already part of
  the base are left out, and the output counts them. A truncated review that
  reported findings keeps them; a truncated newest review is an invalid round,
  as are runs that failed after the model replied. There is no decision when
  there are no reviews, when the newest review is of an older commit than one
  reviewed before it, when a commit merged in from another line was reviewed
  outside the newest review's history, or when the base has moved under the
  commit or can no longer be resolved. Every decision names the commit it was
  made for and the base and merge base it used.
- Review memory: a committed `local-review` sends the model the findings
  earlier reviews of the change left open (id, severity, file, category and,
  when the model gave one, a short note) in an untrusted `open-findings` block,
  so the model can report each as `OPEN` or `RESOLVED` with evidence. The set
  is the one `local-arbitrate` holds open: reviews of other branches, of
  rewritten-away commits and of commits already in the base are not included.
  A finding the model leaves out is still an accounting gap and the decision is
  `NEEDS-HUMAN`. Open findings are required input: if they do not fit (16,000
  bytes), or any run record of the repository is corrupt, the review stops before the
  model is asked and is recorded as an error, not as a round. Rounds the history
  schema rejects for good (a finding listed as `RESOLVED` twice) give no memory: the
  branch stays reviewable, though `local-history` still exits 2. Drafts (`branch`
  and `staged` modes) get no memory. The first review of a change sends the
  same prompt as before.
- `local-review --dry-run` reports `open_findings` and refuses what a real run
  would refuse.
- A manifest's `untrusted.open_findings` file may hold nothing but compact finding
  records, one ASCII JSON object per line (`id`, `sev`, `file`, `cat` and an optional
  `note` of at most 300 bytes, within the trailer's own length limits); any other line is
  a configuration error, so the block cannot carry anything but findings.
- Run record version 2. Every new run record carries `config`: the effective,
  non-secret review configuration (provider style and URL, model, reasoning
  effort, output limits, and the review protocol version) and a deterministic
  `sha256` fingerprint of exactly that. Equivalent configurations give equal
  fingerprints (an unset API URL and the default URL, letter case, a default
  port and a trailing slash). API keys never enter it, and user info in an API
  URL (`https://user:token@host`) is stripped from it and redacted from the
  recorded error text. Version 1 records stay readable and are never
  rewritten; a version this Loopkeeper does not know, or a record whose
  `config` or fingerprint is wrong, is an error naming its `run.json`. The
  request timeout is not part of the configuration (it can fail a request, not
  change its answer). `local-review --dry-run` reports `config_fingerprint`. An older
  Loopkeeper reads a version 2 record as corrupt, so downgrading stops its hook.
- The pre-push hook reuses a passing review of a commit only when its recorded
  configuration equals the one the review about to run would have: a review by
  one model cannot authorize a push that needs another, changing a material
  setting reviews again, and a version 1 record or an unknown configuration (no
  model bound) never counts, so the first push after upgrading reviews each
  branch once. Review history is not split by the configuration: version 1
  records and reviews by other models stay in a branch's history.
- `local-review --branch NAME` records the branch a run belongs to; the
  pre-push hook passes the pushed branch, so hook reviews appear in its
  history.
- `attestation.sign_caller_attestation`, `review_output.summarize_trailer`, and
  `cli.run_review` with an explicit `ModelConfiguration`.

### Changed

- The review prompt allocates its 120,000-byte input by priority instead of
  equal shares, for `loopkeeper review` as well as local review: open findings
  of earlier reviews first (required), then the diff, then the metadata (which
  keeps up to 16,000 bytes ahead of the diff), then optional sections. A diff
  up to 100,000 bytes is now carried whole where it was cut at about half of
  the input before.
- The prompt renderer returns a coverage report (`Prompt.coverage`): every
  trusted and untrusted section, whether it was complete, cut or omitted, and
  any open-finding ids that did not fit. `local-review` records
  `diff_truncated` from it, and `workspace.prompt_sections_cut` is removed.
  `local-review` no longer sets the metadata's `diffTruncated` when only the
  prompt cut the diff; the prompt's own truncation marker says so.
- A trusted policy section over 50,000 bytes (the loader accepts 100,000), or
  instructions over 100,000 bytes, used to be cut silently while the run was
  recorded as complete. `loopkeeper review`, `loopkeeper triage` and
  `local-review` now fail with a configuration error (exit 2) before the model
  is asked, naming the section. Policies that fit are unaffected.
- The deterministic arbiter now waits for five consecutive rounds before
  citing `STUCK-P1` (up from three), and permits five consecutive
  unverifiable rounds before citing `UNVERIFIABLE-ROUND-CAP` on the next round.
- Arbiter disposition comments are append-only. Each distinct PR/head/decision
  event receives its own immutable comment, while an exact retry is suppressed
  by a canonical SHA-256 decision fingerprint; historical comments are never
  edited in place.
- PR-review callers now fan out `workflow_run` completions across every
  associated open PR whose current head matches the run SHA. The reusable
  workflow receives an explicit PR number per matrix job and no longer relies
  on the first association in the event payload.

### Fixed

- History parsing kept a valid round's validation but dropped its explicit
  trailer, so a history written by `render_history` and read back lost its
  findings and could arbitrate an open P1 to `MERGE-CLEAN`.
- `local-review` recorded a diff over about 60 KB as untruncated although the
  review prompt, which gives the metadata and the diff equal halves of its
  120,000-byte input, cut it. Such runs (and runs whose file lists were cut)
  are now recorded as truncated, so the pre-push hook blocks them instead of
  passing a partial review.
- The pre-push hook passed a commit on an older clean review even when a newer
  review of the same commit found a P1 or was invalid. The newest review now
  decides; runs that failed before the model answered are passed over. A run
  that failed after the model replied is recorded as `error-after-reply` and
  counts as the newest review, so the hook reviews the commit again. Reviews
  are matched on the merge base, so `--base main` and
  `--base refs/remotes/origin/main` count as the same base when they give the
  same merge base.
- Run IDs follow the order runs were created even if the clock steps back,
  and a stray file or folder in the runs directory no longer blocks reviews.
- `local-review`'s default base is now the first of `refs/remotes/origin/main`,
  `refs/remotes/origin/master`, `refs/heads/main` and `refs/heads/master`, so a
  stale local `main` no longer pulls merged work into the review, a ref named
  `origin/main` cannot shadow the base, and the pre-push hook can reuse a hand
  review. Manual reviews and the hook now share the remote-aware closest-base
  resolver, including fork `upstream` tracking branches. Pass
  `local-review --remote NAME` when the push target is not `origin`.
- Repository purge now takes the per-repository review lock before renaming
  state, so it cannot delete a review that is still writing its run record.
- Hook setup detection now tokenizes shell commands before looking for the
  Loopkeeper invocation, so separators or `then` inside quoted strings do not
  count as a working pre-push gate.

## [0.1.1] - 2026-09-01

Patch release following the staged dogfood gate. The package behaviour is
unchanged; this release carries the production-ready workflow fix and the
corresponding evidence record.

### Fixed

- Model output is sanitized under the same redaction profile as the inputs it
  was derived from. Every input pass in both adapters names `code-review`,
  while the three output passes took the default `payments` profile, so a
  commit SHA in review prose had the nine-digit run inside it replaced by an
  account placeholder. The SHA is what binds a review to the commit it
  reviewed: a corrupted one cannot be compared against `git log`, and the same
  value stayed intact in the comment marker two lines below it, so the
  substitution protected nothing. `sanitize_review_output` and `render_comment`
  now take a profile, `loopkeeper.review_output --sanitize` accepts
  `--profile`, and both adapters pass `code-review`. The default stays
  `payments`, so a caller that does not choose is unaffected. No redaction rule
  was changed: the `code-review` profile already protected hexadecimal digests.
- A pull request can no longer lose its review to its own read-only run. The
  review concurrency group was keyed on repository and pull request alone, so
  the `pull_request_target` run and the `workflow_run` run shared it with
  `cancel-in-progress: true`. On a small change, where CI finishes before the
  read-only run has started reviewing, the fallback run cancelled the
  CI-evidenced one; the survivor produced no artifact, its writer skipped, and
  the pull request received no review at all while every check reported green.
  The review group now carries the event. The writer group deliberately does
  not, so results still serialize across events and the evidence rules decide
  which survives -- a fallback review never overwrites published CI evidence.
  Both reviews may now run for the same head, which costs one extra model call.
- The prompt no longer describes a defanged source placeholder in a way that
  invites reviewing it as source. `[source-placeholder-literal]` replaces any
  bracketed uppercase token the source contained, so untrusted content cannot
  forge a redaction placeholder -- the control is unchanged. The note ended
  "remains reviewable evidence", which is true and reads as an invitation: a
  reviewer met a list literal repeating a bracketed constant, rewritten by the
  defang into text that no longer parses, took it for the file's own content,
  and filed a P1 against correct Python. The note now says the token is a
  substitution and carries the same prohibition the redaction note carries.
- The per-file patch budget is allocated by actual patch size instead of being
  divided by the changed-file count. Dividing made each file's allowance a
  function of how wide the pull request was: a 21-file change whose entire diff
  was 122,450 bytes against a 300,000-byte share still had its two largest
  files truncated while four fifths of the allowance went unused, and those are
  the files most worth reading. Allocation is now max-min fair -- a diff that
  fits is delivered whole, and one that overflows is bounded with the largest
  patches absorbing it while small ones stay intact. The total granted cannot
  exceed the budget share by construction, so the aggregate guard, which exits
  4 rather than degrading, stays unreachable.
- A review triggered by a re-run of the consumer's CI is now published. The
  review side exempts `workflow_run` from the already-reviewed short-circuit so
  a re-run re-reviews the same head; the writer then suppressed the result as a
  duplicate, exited success, and recorded `no_change`. A completed review whose
  findings contradicted the published comment was discarded while every job
  reported green. A second CI-evidenced review of the same head now replaces the
  published comment in place, provided it comes from a newer CI run. One comment
  per head is unchanged; a fallback review still never overwrites published CI
  evidence.
- The evidence marker records the CI run identity a review was produced from,
  as `<!-- loopkeeper-evidence:ci:<run id>:<attempt> -->`. Same-head CI
  replacement compares it, so a replay of the published run and an older run
  finishing late are both withheld. A GitHub re-run keeps the run id and
  increments the attempt, so both are compared; ordering by run id alone would
  read a re-run as a repeat and discard it. Comments published before the field
  existed still parse, and unknown identity publishes rather than withholds.
  The identity is read from the caller's own `workflow_run` payload, so no
  caller change is required; `ci_run_id` and `ci_run_attempt` are optional
  inputs for callers that want to pass it explicitly.
- `upsert_review_comment` publishes a review that replaces a current-head
  comment. `REPLACE_CURRENT` had no branch, so the library path wrote nothing
  and returned success. Duplicate reconciliation also returned without applying
  the incoming review, discarding it whenever duplicate current-head comments
  happened to exist; it now decides on the surviving comment and applies that.
- Every outcome of the writer now names the rule that produced it.
  `no_change` and "comment state is already current" asserted that nothing had
  changed, which was false whenever a newer review had been withheld. The
  suppression paths are now `suppressed_weaker_evidence` and
  `suppressed_repeat_fallback`, and each prints why.
- Isolated read-only and posting PR-review concurrency groups so a CI-backed
  posting run cannot cancel the read-only review (or be cancelled by it).
- Recorded the approved Stage A and disposable-write Stage B dogfood evidence,
  including exact-head CI replacement and duplicate-comment reconciliation.

## [0.1.0] - 2026-08-31

Loopkeeper is the standalone extraction of Relay's review-loop
harness: a provider-neutral, bounded, sanitized, trust-separated model-call
loop with a pure deterministic arbiter. Pull-request review is one reference
consumer, alongside issue triage and headless agent execution.

This is the first public release of Loopkeeper. There is no migration path
from an earlier version, and no compatibility fallback is carried for
pre-release behaviour.

### Added

- **Release hardening.** CI now enforces the explicit Ruff baseline, and the
  release workflow separates artifact construction from human-approved PyPI
  publication using job-scoped OIDC trusted publishing with checksum and
  provenance verification.
- **Deterministic arbiter.** A pure decision function — no environment,
  filesystem, subprocess, network, or model access — that reads the history of
  review rounds and returns a disposition in first-match rule order:
  `CLEAN`, `STUCK-P1`, `EXHAUSTED-NOVELTY`, `SOFT-GATE`, `HARD-CAP`,
  `MALFORMED-TRAILER`, `ACCOUNTING-GAP`, `AMBIGUOUS-IDENTITY`, `ORPHAN-STATE`.
  The model's verdict is advisory; the arbiter owns the disposition.
- **Trust separation.** Trusted control-plane material (policy, contract,
  reference files) is read from git objects at a forge-verified revision.
  Untrusted content is sanitized, then wrapped in delimiters it cannot forge —
  delimiter-shaped runs in the content are defanged, and bounded wrapping never
  truncates away a closing fence.
- **Bounded execution.** Explicit byte and token ceilings on input, output,
  response bodies, policy sections, context files, and per-file patches;
  bounded pagination in place of unbounded `--paginate`; deadline-aware
  transport that never retries an established response.
- **Provider-neutral transport.** Stdlib-only HTTP supporting both the
  Responses and Chat Completions wire styles, with the model id, wire style,
  and endpoint bound through `LOOPKEEPER_*` settings rather than code.
- **Schema-2 reviewer trailer.** A machine-readable output contract, preserved
  through sanitization and truncation so a bounded review stays parseable.
  Malformed output fails closed rather than reading as a clean result.
- **Consumer-defined policy categories.** A policy declares its own canonical
  category slugs under a single `## Categories` section, validated by the same
  grammar as Schema-2 finding identifiers. Any other section is preserved
  verbatim in source order. Generic core carries no product vocabulary.
- **Caller attestation for non-GitHub CI.** HMAC-SHA256 over a canonical
  manifest digest bound to repository, head SHA, and trusted revision. The
  protected key file is resolved from the environment only, never from a
  manifest, and is verified before any model invocation.
- **GitHub adapter.** Bash orchestration plus pinned reusable workflows for
  pull-request review and issue triage. Every write requires
  `LOOPKEEPER_OPERATOR=1`. Comment state is a serialized same-head machine:
  fallback evidence is replaced in place by exact-head CI evidence, duplicates
  are rewritten as superseded rather than deleted, and the head is re-read
  immediately before publication.
  Read-only issue triage has its own reusable entrypoint so cross-repository
  callers never load a write-capable job during artifact-only runs.
- **Headless agent runner** with five trusted agent definitions.
- **Zero runtime dependencies.** Pure standard library, Python 3.10–3.12.

### Security

- The consumer checkout is verified against the forge-confirmed default-branch
  tip before any trusted read, in both the review and triage adapters. There is
  no fallback to `HEAD`.
- The reviewed repository is never placed on `sys.path`, and every embedded
  Python block receives shell values through `argv` rather than interpolation,
  so a consumer repository cannot shadow trusted modules in a job holding write
  permission.
- Manifest path confinement fails closed on unexpected errors.
- The fork-eligibility job requests `issues: read`, and every caller grants it.
  The read-only issue-triage entrypoint contains no writer job; posting uses a
  separate write-capable entrypoint. This avoids GitHub rejecting an
  artifact-only cross-repository call at startup while preserving the
  least-privilege boundary.
- Package resources are read as content rather than as filesystem paths, which
  a zipimported install cannot provide.
- The account rule no longer requires word boundaries. `\b\d{8,}\b` never
  matched inside an alphanumeric token, so an identifier survived by being
  wrapped in letters -- the same evasion as wrapping a card in hex. The rule now
  redacts strictly more than before and never less.
- The generic redactor declares every placeholder it substituted, and both the
  Python CLI and GitHub adapters carry that provenance into the model prompt.
  Previously the shell adapters discarded the metadata entirely, so a redacted
  value reached the model with nothing to distinguish it from the file's own
  content and was reported as a defect in the reviewed code. Placeholder-shaped
  text supplied by the source is now visibly defanged into a separate,
  reviewable marker, so an attacker cannot borrow the trusted shape of a real
  substitution. Redaction strength is unchanged: no rule was relaxed.
- GitHub review and triage now select a dedicated `code-review` redaction
  profile. It preserves benign source sizes, IDs, timestamps, and hash-like
  literals while retaining broad payment redaction in the default `payments`
  profile.

### Known limitations

- Reviews are advisory evidence. A human owns every merge, release, and deploy
  decision, and `MALFORMED-TRAILER` is deliberately fail-closed to a human.
- Trailer compliance is a property of the configured model, not of the
  transport. A model or provider swap must be re-verified against a real
  review before it is trusted.
- When a diff exceeds the evidence budget, the review states the coverage
  limitation and must not be read as exhaustive.
- Callers handling payment messages should keep the default `payments` profile;
  callers handling source evidence should select `code-review`. The latter uses
  contextual account/card cues and preserves hash-like literals, so profile
  selection is part of the trust-boundary contract rather than an incidental
  formatting choice.

[Unreleased]: https://github.com/nifabulous/loopkeeper/compare/v0.6.0...HEAD
[0.6.0]: https://github.com/nifabulous/loopkeeper/releases/tag/v0.6.0
[0.5.0]: https://github.com/nifabulous/loopkeeper/releases/tag/v0.5.0
[0.3.0]: https://github.com/nifabulous/loopkeeper/releases/tag/v0.3.0
[0.2.0]: https://github.com/nifabulous/loopkeeper/releases/tag/v0.2.0
[0.1.1]: https://github.com/nifabulous/loopkeeper/releases/tag/v0.1.1
[0.1.0]: https://github.com/nifabulous/loopkeeper/releases/tag/v0.1.0
