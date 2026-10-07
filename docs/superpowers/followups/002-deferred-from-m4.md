# 002 — Items deferred from M4

**Status:** idea
**Added:** 2026-10-05. The source is the M4 execution record ("Open items for M4L, M4b and M5" and "Final review and fix wave").

Each item below can become its own follow-up file when it is picked up.

- **PR reviewer bot.** This is a separate milestone: review PRs that Switchboard did not open.
- **Reviewer-fix.** The spec section 6.7 deferral. The reviewer applies a small mechanical correction itself. Harness limited this to 3 files and 50 lines.
- **Auto-merge.** Out of scope so far. Revisit once there is enough live history of delivered PRs.
- **Per-account OS users within one runtime.** Today all accounts of a runtime share one worker user.
- **Agent-config gate gaps** (M4 final security review M8). The gate misses files that `CLAUDE.md` imports with `@path`, and edits made through a symlink that already existed at base.
- **macOS validation sandbox.** It is best effort today: allow-default with denials. Move to a deny-default profile, or run validation in a VM or container on the Mac.
- **Validation `step_id` in `ValidationOut`.** The timeline currently infers which step a validation belongs to.
- **Suite speed.** The full suite takes 7-13 minutes. Consider `pytest-xdist`.

**Draft plans (agent-written, not reviewed):** [plans/followups/README.md](../plans/followups/README.md)
