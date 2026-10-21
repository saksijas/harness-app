"""Composed tasks (design B, roadmap 031): the one chat orchestrator composes
a task's workflow from agents it spawns, messages and stops, while Core keeps
every invariant (the guards, budgets, the attention gate, plan approval,
publishing and PR verification).

A composed task is a task with `workflow = "composed"` and a `workflows` row
of kind `composed` (`compose/admit.py`); its own rows live in migration 25's
tables (`compose/records.py`). Everything here is behind `compose.enabled`,
off by default and refused in server mode.
"""
