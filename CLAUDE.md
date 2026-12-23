# Foundry SDLC triad: model, effort and advisory configuration

This project overrides the user-level Foundry SDLC agents with project agents in
`.claude/agents/` (project agents take precedence over `~/.claude/agents/`).
Policy lives in `.sdlc/policy.json`. The policy keys `review.codexModel`,
`review.codexEffort`, `review.maxRounds`, `advisory.*` and `audit.stageTelemetry`
require Foundry SDLC v1.4.0+ (`raosunjoy/foundry-sdlc` PR #5); older installs
ignore unknown keys.

## Models by stage

| Stage / agent | Model | Effort |
|---|---|---|
| Orchestrator (main session) | opus | session default |
| requirements-analyst | fable | high |
| solution-architect | fable | high |
| implementation-planner, test-engineer | sonnet | medium |
| build-fixer, docs-writer, release-manager | sonnet | default |
| code-reviewer | opus | high |
| failure-path-reviewer, database-reviewer | sonnet (medium); `*-strict` opus (high) on risky diffs | |
| security-reviewer, ux-reviewer | opus | high |
| Cross-model review (Codex) | gpt-6.3-astra | high |
| Advisory and decisions (Grok) | grok-4.7 | high |

Risky diffs: migrations/schema, auth, money, background jobs, integrations. For those,
run `failure-path-reviewer-strict` / `database-reviewer-strict` instead of the default reviewer.

## Orchestration

- Implementation: keep hard logic in the opus orchestrator; delegate mechanical,
  well-specified steps (boilerplate, repetitive edits, fixture data, formatting) to a
  sonnet subagent (`test-engineer`, `build-fixer`, or a general subagent with `model: sonnet`).
- Stage 1 and Stage 2 triad: Claude `fable` authors; then run the advisory layer, which
  sends the artifact to Grok and Codex `gpt-6.3-astra` in parallel and asks Grok for a
  decision synthesis:
  `node ~/tools/foundry-sdlc/scripts/grok-advisor.js --stage requirements --work <ID>`
  `node ~/tools/foundry-sdlc/scripts/grok-advisor.js --stage design --work <ID>`
  For client handovers, emails or mockups, also run `--stage drift` with `--intake <file>`.
- Review: cross-model review runs with `--round`. Rounds are capped at 2
  (`review.maxRounds`); the third round exits 4. Re-reviews get the previous Codex
  findings and verify them. After fixes, re-run only the reviewer that raised the finding.
- Tie-break: when Claude reviewers and Codex disagree on a blocking finding, or the
  round cap is hit, run `grok-advisor.js --stage tiebreak --work <ID>` and escalate to
  Sunjoy with the Grok decision.
- Telemetry: record each stage with
  `node ~/tools/foundry-sdlc/scripts/sdlc.js ledger stage --work <ID> --stage <stage> --model <model> --effort <effort> --duration-ms <ms>`.
