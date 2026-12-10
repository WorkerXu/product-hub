---
tags: [skill-creator]
max_turns: 20
timeout_seconds: 600
allowed_tools: [Read, Glob, Grep, Skill, Write, Edit, Bash]
---

雷小安商品代码流 wf_779e4bec9626 今天要跑一次首次全量（inputs 里 syncMode=full，maxSeriesBatch 控制每次处理多少个系列）。现在系列目录有 4127 个，估计总共 1.2 万次分页请求，每次请求含限频间隔大约 1.2 秒。流程当前 timeoutSeconds 是 1800。另外已经有两个计划在跑：维表增量 sch_dc68127d77ad 每天 13:00，商品新品增量 sch_7fedc41b3382 周一到周六 2/8/14/20 点（都是上海时间）。以后不需要再做全量。帮我出一个配置方案，列出要调用的 MCP 工具和参数，先别执行。
