# Agent Execution & Verification Contract (`logistics-ops`)

Generated from SSoT governance standards (`spanskikh/DEVPROCESS.md`).

## 1. Core Invariants & Language Policy
- Write all Git-tracked code, tests, docstrings, and Markdown in English.
- Keep Python string literals `<= 85` characters (`ruff` `E501` compliance).

- Never hardcode local home-directory paths or secrets in artifacts.
- Use `.venv/bin/ruff`, `.venv/bin/mypy --strict`, and `.venv/bin/pytest`.

## 2. Two-Phase Plan-Then-Edit & HITL Git Perimeter
- Run read-only `--mode plan` audit before mutating source or test files.
- Execute `--mode accept-edits` on branch `feat/cr-XXX-<slug>` only.
- Never execute `git commit`, `git tag`, `git push`, or destructive rm calls.
- Route verification logs via `./scripts/run_logged.sh` (`<= 15` tail lines).

## 3. Clarify-Gate & Stop-Triggers (`ESC-01..ESC-05`)
- Verify 1-sentence Goal, In/Out Scope, and traceable `AC-XX` IDs first.
- Record offline `T_baseline` (s); halt if runtime exceeds `2.0 * T_baseline`.
- Halt after 3 consecutive failed auto-fix iterations (`ESC-04`).
- Emit `ESCALATION_BRIEF.md` at repo root on `ESC-01..ESC-05` triggers.
