# Specs

Every change of the software factory has its spec here, written by the requirements agent together with a
human and signed off before any code is built. Specs live in the code so agents (and humans) read them
from the repository; the factory app only records *that* and *which commit* was signed off.

Layout: `specs/<change-id>/requirements.md`, e.g. `specs/CH-2026-0001/requirements.md`.

```markdown
# CH-2026-0001: <title>

## Intent
What the human wants and why, in their words (summarised).

## Requirements
- **R1** WHEN <trigger> THE SYSTEM SHALL <response>.
- **R2** IF <unwanted condition> THEN THE SYSTEM SHALL <response>.
- **R3** THE SYSTEM SHALL <always-true property>.

## Acceptance tests
- R1: <how to verify, ideally an automated test>
- R2: …

## Out of scope
- …

## Open questions
- … (must be empty or explicitly accepted before sign-off)
```

After sign-off the spec is frozen: the build agent cannot edit `specs/`, and the factory blocks the merge
(commit status `factory/gate`) if the spec in the PR differs from the signed version.
