# Review policy

Loopkeeper reviews are advisory. A person decides whether to change, merge or
deploy code. Edit this file for your project, then commit it and merge it into
your base branch: reviews read it from there, not from your working tree.

## Categories

- functional
- security
- tests
- maintainability

## Severity

- **P1:** likely security defect, data loss, or incorrect behavior users will hit.
- **P2:** a real defect with limited impact, or risky code without a test.
- **P3:** a low-risk improvement.

## Lifecycle

Report a finding as NEW the first time, OPEN while it is still present, and
RESOLVED once, with evidence from the diff.

## Data handling

Do not copy secrets, credentials or personal data into findings. Refer to them
by file and line instead.
