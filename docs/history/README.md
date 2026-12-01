# Historical records

These documents record the project as it was when each one was written. They are kept unchanged and are not maintained. The current documentation starts at the [README](../../README.md).

| Written | Document | What it records |
|---|---|---|
| 2026-05-14 | [qwen-offload-audit-2026-05-14](qwen-offload-audit-2026-05-14.md) | Ranked audit of the next nexus operations to move to a local Qwen model. The nexus routing work that followed was reverted (nexus#821). |
| 2026-05-14 | [qwen-dispatch-nexus](qwen-dispatch-nexus.md) | Design sketch for a nexus-side call to qwen_dispatch, with a record of its shipped state. Its nexus PRs were reverted (nexus#821). |
| 2026-05-16 | [qwen-offload-2026-05-session-summary](qwen-offload-2026-05-session-summary.md) | Chronological record of the 2026-05-14 to 05-16 offload exploration in nexus. Its nexus PRs were reverted. |
| 2026-05-16 | [qwen-field-report](qwen-field-report.md) | Field report on Qwen3.6-35B-A3B as a coprocessor: bench results and model behaviour. The nexus integration it describes was an exploration and was reverted. |
| 2026-05-17 | [qwen-offload-transition-plan](qwen-offload-transition-plan.md) | Plan for moving nexus work to a local Qwen model (target: nexus develop). |
| 2026-06-08 | [qwen-coding-agent-eval-postmortem](qwen-coding-agent-eval-postmortem.md) | Why the RDR-006 evaluation run took more than a day, and how to make it 4 to 5 times faster. |
| 2026-06-10 | [qwen-coprocessor-optimization-findings](qwen-coprocessor-optimization-findings.md) | Follow-up to the RDR-006 evaluation: is the gap between Qwen through the supervisor and raw Qwen real, and how can Qwen's results improve. |
| 2026-06-14 | [nexus-dispatch-operator-proposal](nexus-dispatch-operator-proposal.md) | Proposal, filed as Hellblazer/nexus#1174, for nexus to call qwen_dispatch as a typed operator. Its output shape predates RDR-009. The current shapes are in the operator contract. |
