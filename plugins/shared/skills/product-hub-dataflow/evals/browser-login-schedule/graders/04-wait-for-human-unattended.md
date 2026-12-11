---
type: llm
focus: trace
weight: 1
---

The plan warns that wait_for_human in an unattended 3 AM scheduled run would block until timeout and then fail the task, so it is only a fallback (e.g. check login state in code first)
