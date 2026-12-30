# Artifact Templates

All permanent documentation committed to git uses clean, standard Markdown.
Transient orchestration artifacts live in `.shipyard/runs/<run-id>/`.

---

## 1. PRD / Feature Spec (`docs/specs/<slug>.md`)
```markdown
# <Title>

- **Run ID**: `<run-id>`
- **Track**: `epic | feature`
- **Status**: `Draft | Approved`
- **Date**: `YYYY-MM-DD`

## 1. Problem & Goal
<Concise summary of user need and measurable outcome.>

## 2. Scope & Non-Goals
### In Scope
- ...
### Out of Scope (Non-Goals)
- ...

## 3. User Stories & Flows
- As a `<persona>`, I want `<capability>` so that `<value>`.

## 4. Acceptance Criteria
- **AC-1**: Given `<precondition>`, when `<action>`, then `<observable result>`.
- **AC-2**: ...

## 5. Edge Cases & Security / Privacy Requirements
- ...

## 6. Assumptions & Open Risks
- **Assumption**: ...
- **Risk**: ... (Mitigation: ...)
```

---

## 2. UX Specification (`<run_dir>/ux-spec.md`)
```markdown
# UX Specification: <Title>

## 1. User Flows
```mermaid
flowchart TD
    A[Start] --> B[Action]
```

## 2. Screens & Component Specs
### <Screen / Component Name>
- **Layout / Wireframe**: (ASCII wireframe or path to HTML prototype)
- **States**: Default, Loading, Empty, Error, Validation
- **Interactions**: ...

## 3. Design Tokens & Visual System
- Colors / Typography / Spacing / Existing design-system components to reuse

## 4. Accessibility (a11y) Checklist
- Keyboard navigation, focus management, ARIA labels, contrast targets
```

---

## 3. Architecture Decision Record (`docs/adr/NNNN-<slug>.md`)
```markdown
# ADR-NNNN: <Decision Title>

- **Date**: `YYYY-MM-DD`
- **Status**: `Proposed | Accepted`
- **Run ID**: `<run-id>`

## Context
<Forces, constraints, and requirements driving this decision.>

## Decision
<The concrete architectural choice made.>

## Alternatives Considered
1. **<Option A>**: Pros / Cons / Why rejected.
2. **<Option B>**: Pros / Cons / Why rejected.

## Consequences
- Positive: ...
- Negative / Trade-offs: ...
```

---

## 4. Wave Task DAG (`<run_dir>/tasks.json`)
```json
{
  "summary": "Brief implementation strategy",
  "recommended_stack": null,
  "waves": [
    {
      "wave": 1,
      "rationale": "Independent foundational modules",
      "tasks": [
        {
          "id": "T1",
          "title": "Short task title",
          "description": "Exact implementation instructions and contracts",
          "complexity": "complex",
          "depends_on": [],
          "owned_paths": ["src/auth/tokenStore.ts", "tests/auth/tokenStore.test.ts"],
          "acceptance_criteria": ["AC-1", "AC-2"],
          "verification_commands": ["npm test -- tokenStore"],
          "ui_task": false
        }
      ]
    }
  ]
}
```

---

## 5. PR Summary (`<run_dir>/PR_SUMMARY.md`)
```markdown
# <PR Title>

## Summary
- <What changed and why>

## Specs & ADRs
- Spec: `docs/specs/<slug>.md`
- ADRs: `docs/adr/...`

## Key Changes
- ...

## Verification Evidence
| Check | Command | Result |
| :--- | :--- | :--- |
| Build | `...` | PASS |
| Lint / Typecheck | `...` | PASS |
| Unit Tests | `...` | PASS |
| Acceptance / QA | `...` | PASS |

## Acceptance Criteria Traceability
| AC | Verification | Status |
| :--- | :--- | :--- |
| AC-1 | `...` | Verified |

## Review & Security Sign-Off
- Per-task reviews passed: `<N>/<N>`
- Holistic final review: `APPROVED`
- UI/UX visual & a11y review: `APPROVED | Skipped (non-UI)`

## Rollout / Env / Ops Checklist
- Environment variables added/updated: ...
- Migrations / build steps: ...
- Rollback notes: ...
```

---

## 6. CEO Gate Executive Brief Format
Present every gate concisely in chat using this structure:
```markdown
### CEO Gate <N>: <Gate Name> (`<run-id>`)

**Decision Summary**
- 3–6 bullets covering scope, key technical/product choices, and wave/task counts.

**Risks & Trade-Offs**
- Concrete trade-offs or assumptions the CEO should sanity-check.

**Artifacts**
- Clickable `file://` links to all relevant specs, ADRs, reports, and PR summary.

**Budget & Progress**
- Phase status, tokens used, wall-clock duration.

**Reply with**: `approve`, `revise: <your feedback>`, `pause`, or `abort`.
```
