# Changelog

All notable changes intended for public releases will be documented here.

The first public preview is `v0.2.0-alpha.1`. Package metadata reports
`0.2.0` while the public API and provider support remain Alpha.

## Unreleased

### Goal execution and providers

- Added live route selection across provider, model, and agent runtime facts.
- Added bounded Worker handoff after eligible provider failures, with a
  persisted factual handoff and the original permission ceiling.
- Added provider state and route contracts for DeepSeek, Gemini, Muse,
  CodeBuddy, and Doubao. Availability still depends on each user's installed
  CLI and account capability.
- Improved evidence-based evaluation and Control Center visibility for the
  current Worker, route, and handoff history.

### Workspace integration

- Improved the Classic CC launcher and Auto display for direct provider use
  and goal execution.
- Added regression tests for route selection, provider state, and handoff.

## v0.2.0-alpha.1 — 2026-11-21

### Productization

- Reframed the project as an AI coordination layer with honest maturity labels.
- Added current-status, vision, architecture, personal AI manager, roadmap,
  demo, visual design, contribution, security, marketing, and launch documents.
- Added GitHub homepage quick start, architecture diagram, product preview, and
  explicit public-release gates.

### Existing runtime highlights

- Bounded offline orchestration with planning, routing, review, approval,
  retry, resume, cancellation, and reporting.
- Managed Git worktree isolation and provider/workspace preflight.
- Adaptive project launcher and bundled workflow/component validation.

### Release preparation

- Added a PASS/WARNING/BLOCKED release audit and candidate checklist.
- Added isolated installation timing, expected output, wheel-entry checks, and
  explicit clean-clone/version-alignment blockers.
- Added GitHub bug, feature, security, and pull-request templates, a Code of
  Conduct, and a wheel-install readiness workflow.
- Normalized the Personal AI Manager, AI Project Manager, and Customer
  Intelligence official demo specifications with synthetic inputs and honest
  limitations.
- Added the four-phase public release plan for private review,
  `v0.2.0-alpha.1`, community feedback, and a later stable contract.
