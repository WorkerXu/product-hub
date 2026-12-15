# 全品类属性抽取与分组：主对话交接文档

更新时间：2026-12-15 01:45 UTC。原主对话为 Claude Opus 5.5，因额度用尽交接。接手的模型从这里继续。文中出现「我」时指原主对话。

---

## 0. 先读这三样

1. **冻结规格** `docs/attr-spec.md`，只有用户能改。重点读：
   - 第 2 节：指标 A1–A12；
   - 第 3 节：规模预算 S1–S6；
   - 第 5 节：硬约束，即只用 9B 和 4B、不用 Embedding、不加组件；
   - 第 6 节：角色、里程碑、止损规则；
   - **第 7 节：全部用户裁定，按时间顺序排列，最后几条最新**。凡有口径疑问先查这里。
2. 本文档。
3. 当前里程碑的方案与验收包：
   - `docs/design/attr-m3-design.md`（第 12 节是评审附加要求和用户裁定）；
   - `docs/design/attr-m3-acceptance.md`（验收包）；
   - `docs/design/attr-m3-step5-recording.md`（真卡录制手册，含 calendar.json 格式）。

---

## 1. 用户的工作方式与硬规矩（必须遵守）

- **总目标**（用户原话）：「按这套工作流完整推进打通每个分类的所有属性配置到自动化提取分组的全流程实现，不再仅限于腕表，遇到需要我拍板的或者我定的再停下来问我」。准确性第一。
- **工作流**：冻结规格 → 封存测试集 → 设计 → 跨模型评审 → 实现 → 由没参与过的模型做脚本化验收 → 按里程碑 M0–M5 推进。
- **子任务模型**（2026-12-14 用户裁定）：
  - 只用 Codex 里的模型，**不用 Antigravity 模型，也不用 Claude 模型**；
  - 常规任务派 `eshetang/gpt-6.2-sol`，难任务派 `eshetang/gpt-6.3-astra`；
  - 方案评审用和设计方不同的 Codex 模型，一直是 `eshetang/gpt-6.1-terra`；
  - 实现方和验收方不能是同一个模型：现在 Astra 实现、Sol 验收。
- **回复用户**：简体中文，直给、简洁，像发 Telegram 消息，少用行内代码。
- **需要用户拍板的事一律停下来问**：口径冲突、改冻结规格、加组件或加模型、超预算、止损。问的时候给推荐选项，用 AskUserQuestion。
- **止损**（规格第 6 节）：
  - 同一类结构性问题连续 2 轮验收不收敛，就重设计该模块；
  - 只是零星缺陷，可以定点修后复验；
  - 定点修到第 3–4 轮还收不了口，停下来找用户。
- **封存隔离**：
  - 实现方和设计方不得读 india 上的 `/root/attr-sealed*/`、`/root/attr-runs/`、`/root/v4-eval/`、`/root/attr-accept-m2*/`。
  - **给实现方的返工说明绝不能引用封存题的原文片段**，连「改写成虚构」的近似写法也不行，必须另编结构相同、品牌和词都不同的例子。M1 因此验收失败过一次；M2 返工时我又犯了一次，撤回后才补救，已记在规格 §7。
  - 盲测集必须先封存再录制引擎。
- **GPU 与 Colab**：
  - 用户要求「占到 Colab 先不要关机，除非我要求关闭或者被回收」；
  - **永远不碰 `daily-cpu-highram`**；**永远不执行 `colab stop --all`**；
  - 不要为了做测试主动关掉 A100。
- **子任务说明的标准写法**：
  - 写明依据文件、范围、禁止事项和交付格式；
  - 让对方「提交到你的工作树分支，提交说明末尾加 `Co-Authored-By: GPT-6.3 Astra <noreply@openai.com>`」；
  - 主对话自己的提交末尾加本模型的署名行。
- **知识页**：维护规则见全局 CLAUDE.md：只维护目录和元数据，严禁手写正文。

---

## 2. 里程碑状态

| 里程碑 | 状态 | 正式资产 |
|---|---|---|
| M0 评测基建 | 通过 | 评分器 `tools/attr_eval/`；封存集 sealed_r5（干净的 429 条）；规模集 |
| M1 全品类配置与单条抽取 | 通过（2026-12-13） | 引擎 e48fbab；封存集 sealed_r5 与确认集 confirm_v1 |
| M2 归一、分组、账本、A12 | 通过（2026-12-14，用户放宽 S5 后裁定） | 引擎 4cd2f3c；词表 3.0.9；基础发布 rel_m2_309_base（摘要 a1f09d6a…）；候选发布 rel_m2_309_cand_v1（摘要 9198399f…，含 247 条已批准别名） |
| M2.5 网页批量审核页 | 通过（2026-12-14，Sol 复验） | 8b6e550 |
| **M3 增量、并发、断点回填** | **实现已完成，正在收尾容量证据，之后交 Sol 正式验收** | 主线 090a5ac |
| M4 看图补全（A5） | 未开始 | — |
| M5 上线 | 未开始 | — |

仓库：`product-hub`。工作树 `/home/ubuntu/.t3/worktrees/agent/t3-8f0dd596-b1940bd2866c9ef8/product-hub`，分支 `t3/8f0dd596`，**HEAD 090a5ac，未推送**。推不推送要用户定，目前还没问过。

---

## 3. 当前正在进行的事（M3 收尾）

### 3.1 india 上在跑的进程（不要误杀）

- **PID 926135**：`/root/attr-dev/m3wrap.py run --work-dir /root/attr-dev/m3-capacity-smoke ...`
  - 这是原始的真卡容量录制，正在等第 2 轮源表全扫，**预计 2026-12-15 06:34 UTC 开扫**。全扫只用 CPU，第 1 轮 48.8 万条用了约 305 秒。
  - 日志在 `/root/attr-dev/m3-full2.log`。
- **PID 926127**：`/root/attr-dev/portfwd.py`，把 india 本机的 18100 转发到 18000、18101 转发到 18001。interrupt 段测「换址续跑」时用到它，其他用途没有，录制结束后可以停掉。
- 查进程用 `ps -eo pid,etime,args | grep "[m]3wrap.py run"`。
  - **坑**：`pgrep -f "某模式"` 会匹配到 ssh 命令本身，要等进程就用 `kill -0 <PID>` 循环。
  - **坑**：`pkill -f` 同样会杀掉当前 ssh 会话。

### 3.2 GPU

- 在本机执行 `colab-serve status --json` 查看（infra-util 的 CLI，在 `/home/ubuntu/.local/bin/colab-serve`）。
  - `v3-a100`：A100，跑 9B（127.0.0.1:18000），同一会话还跑 4B（18001）。经 india 的反向隧道接到 india 的同名端口。
  - `v3-l4-2`：L4，只跑 9B，**只接到这台机器的 18040，没有接到 india**。
  - `v3-l4-3`：已失效。
- india 上测试端点：`curl -s http://127.0.0.1:18000/v1/models`。

### 3.3 录制目录（india）

- `/root/attr-dev/m3-capacity-smoke`：原始完整录制，代码 348f028。当前在等 scan 第 2 轮，scan 段在 `scan/0001/`，第 1 轮汇总在 `round-1.json`。**进程结束前不要写这个目录。**
- `/root/attr-dev/m3-capacity-repair`：用代码 9a3300c 对上面目录（不含 scan）做的修复补跑。
  - stock 和 insert 的重做已完成，visual 128/128 成功。
  - 最终失败：stock 5 条、insert 1 条，都是 9B 偶发输出几万个空白导致截断，按用户裁定转人工清单。
- `/root/attr-dev/m3-cycle-baseline-01`：用 e4573ba 真卡重录的有基线循环段。`baseline_verified=true`，第一轮 319 条 0 差异，插入、改写后第二轮 2 条差异全部结清，受控时延 12.9 秒。
- 各版代码快照放在 `/root/v4-eval/code-<sha>/`，`.venv` 软链到 `/opt/product-hub/.venv`。目前最新的是 code-e4573ba；090a5ac 只多了文档，没有单独部署。
  - 部署方法：在本仓执行 `git archive --format=tar HEAD | ssh india "mkdir -p /root/v4-eval/code-$S && tar -x -C ..."`，再建 `.venv` 软链。
  - 快照里没有 git 元数据，运行录制时必须设置 `M3_REVISION=<sha>`。

### 3.4 接下来要做的（按顺序）

1. **（2026-12-15 约 02:45 UTC 已执行）第 2 轮提前开扫**：Astra 的提前开扫改动 15bc3c2 已合入，主线现为 eeead15。已用 SIGINT 让 PID 926135 安全暂停，它以 operator_pause 退出，留下分包 part-0001.db，并释放了锁。新代码部署在 india 的 /root/attr-dev/m3-code-eeead15，用 --scan-start-now 在原目录 m3-capacity-smoke 里只续跑 scan 段，日志写到 /root/attr-dev/m3-scan-02.log。跑完后会生成 scan/0001/round-2.json，退出码 0，日志里应能看到「已批偏差，P 按计划值保守核算」。之后接下面第 2 步。注意：bill 必须用 m3-code-eeead15 运行，命令写法与第 4 步相同，只是改用这个目录，并额外设置 PYTHONPATH=$PWD/actuator/src。
1. **（2026-12-15 03:29 UTC）第 2 轮全扫已完成**，退出码 0。
   - 03:22:07 开始，03:29:07 结束，F 实测约 420 秒；与第 1 轮的实际开扫间隔为 31,660 秒。成本账按已批偏差取 P = 43,200 秒。轮次文件 scan/0001/round-2.json 里已写入偏差记录。
   - **注意：第 2 轮仍然是 48.8 万条全部判为差异**，原因是 smoke 目录的 scan 库只交接差异、从不处理，库里没有任何已处理的基线。所以这两轮测不出「真实的跨时段源变更量」。
     - 有基线的情形，用 m3-cycle-baseline-01 作为证据：第一轮 0 差异，插入、改写后第二轮 2 条差异。
     - 如果要量真实跨时段变更：比较 round-1（分包 scan/0001/part-0001.db）与 round-2 的源摘要，统计源级差异条数。可以派 Astra 写一个只读统计脚本，不需要 GPU。
   - smoke 目录上的成本账（用 m3-code-eeead15，未含修复、未补日历）结果如下：
     - 单卡：S1 882,711 秒，超线；S2 2,492 秒，余量 83,908 秒；
     - 两张 A100 加两张 L4 外推：S1 504,138 秒，余量 100,662 秒；S2 1,798 秒；
     - 结论均为「未证实」，剩余缺口是日历、修复项和 V。
   - **正式成本账要在 repair 目录上出**：把 smoke 的 scan/ 复制过去，补 calendar.json，用 m3-code-eeead15 运行 bill。
1. **（2026-12-15 03:40 UTC）repair 目录已合并 scan，已写日历并跑过 bill**：
   - smoke 目录的 scan/ 已复制到 /root/attr-dev/m3-capacity-repair/scan/。
   - 日历文件 /root/attr-dev/m3-capacity-repair/calendar.json 由 /root/attr-dev/mkcal.py 生成：取 cost.json 各段 spans 里按会话的起止时间，卡型 A100，9B 和 4B 共卡，exclusive=false。
   - bill 的日志在 /root/attr-dev/m3-bill-final.log。代码目录名是完整 SHA：/root/attr-dev/m3-code-eeead152c64568708ca2752a2dad8be80884ca3c。
   - 结果：
     - subtotal：单卡 S1 741,101 秒（超线），S2 2,331 秒；两张 A100 加两张 L4 外推，S1 423,252 秒（余量约 18 万秒），S2 1,713 秒。
     - **但 wall 失真**：单卡 S1 算出 8,009,268 秒。原因是我把「录制段的起止时间」当成了 Colab 会话的可用时长，bill 于是按会话很短、频繁重启来算间隙。
   - **下一步要修正日历**：会话应填 Colab 会话 v3-a100 的真实可用区间。（更正：这张 A100 的 Colab 运行时于 2026-12-14T03:55:19Z 开机，并非从 12-12 起在线；录制全部发生在开机之后，期间没有回收。）录制用的会话名（india-a100-01/02/03/04）只是逻辑标签，应归并到同一个物理会话。
     - 独占凭据：9B 和 4B 共用同一张卡，这是事实。按手册允许同一物理 ID，卡时按并集计算。请对照 bill.py 对「服务配置或独占凭据不足」的判定条件补字段；如果 bill 要求的字段确实无法提供，就派 Astra 处理。
     - 还剩 3 个缺口：
       - 「缺有基线核漏证据」：把 m3-cycle-baseline-01 的 cycle 段证据接进来，问 Astra 怎么引用；
       - 「缺当期同范围分层」：需要授权侧的全库分层汇总，可以对全库做只读 SQL 统计；
       - 「V 真实生成长度」：这是给 M4 的预留，可以作为已知限制交给 Sol 判定。
   - 逐条入账：stock 和 insert 的终态失败已转人工清单。按用户裁定，它们不阻断容量结论，但阻断「逐条成功入账」的证明，报告时照实写。
1. **（2026-12-15 约 03:50 UTC）日历已修正，成本账已重跑（第 2 版）**：
   - 日历生成脚本是 /root/attr-dev/mkcal2.py，参数为写入时刻的 Unix 秒。三个逻辑会话标签共用同一个物理区间，即 Colab 运行时 v3-a100（GPU-a4f7db6c-ddca-d944-f382-d81c1b3aee5a）：开机 03:55:19Z，9B 就绪 04:02:31，4B 就绪 04:06:53，结束时间截在写入时刻；exclusive 和 service 都附凭据。
   - 当期分层文件是 /root/attr-dev/census_m3_20261215.json，由 /root/attr-dev/census_m3.py 只读统计四个数据集全表，population 609,049，共 14 层。
   - 失真的旧版另存为 calendar.v1-distorted.json 和 cost.v1-distorted.json。新日志是 /root/attr-dev/m3-bill-v2.log。
   - 结果（cost.json 摘要 bcf3a990…）：
     - 单卡：S1 753,836 秒，超线约 41.4 小时；S2 3,041 秒。
     - 两张 A100 加两张 L4 外推：S1 430,781 秒，余量约 48.3 小时；S2 2,423 秒。
     - S2 时延 P+F+T = 43,200 + 524 + 2,117 = 45,841 秒，余量 40,559 秒。
   - 剩余缺口只有三项，都是已知限制：V 生成长度留给 M4；有基线核漏用独立的 m3-cycle-baseline-01 证明（验收包已写明这种情形该怎么出示）；真实跨会话换卡本次没有发生。
   - 验收包第 4 节的回填栏和规格 §7 已补上这些数字。
   - **封存回归已完成（03:46 UTC），M2 没有退化**：
     - 代码部署在 /root/v4-eval/code-eeead15，脚本 /root/attr-dev/m2_final_eeead15.sh，日志 /root/attr-dev/m2_final_eeead15.log。
     - 两个发布重建后 releaseDigest 不变（a1f09d6a…、9198399f…）。
     - 三套集合在 base 与 cand 上的 preds.jsonl 和 f7c492e 逐字节相同；ledger 用 cmp_ledger 比对，差异为 0。
     - A12 候选：精度 138/142，召回 138/145。与 M1 逐条比，只有 3 条「双C」变为 MISSING（/root/attr-dev/diff_m1m2_eeead15.py）。
     - 发布与回滚演练逐组一致，A10 增量校验通过。
   - **（约 03:55 UTC）已派 Sol 做 M3 正式验收**：模型 codex eshetang/gpt-6.2-sol，xhigh，isolation 为 shared。
     - taskId：node:delegated-task:command%3Amcp%3A4a3b229f-7c02-4766-8589-70dab18d7ae7%3Adelegate-task%3A121c354e-9115-43d2-81d4-f8d258df2ed5。
     - 说明按「依据 / 证据 / 重点核查 / 禁止 / 交付」五段写成。要求 Sol 对三项证据缺口逐项判定是「已接受的已知限制」还是「阻断」，需要用户拍板的单列。
     - 输出写到 Sol 自己的目录（india 上是 /root/attr-accept-m3-<时间戳>/），不覆盖主对话的结果。
     - 结果出来后：通过就记入规格 §7，进入 M4；不通过就按止损规则定点修。
1. **等 scan 第 2 轮跑完**：PID 926135 退出即表示完成；也可以看 `m3-full2.log` 的尾部，或 `scan/0001/round-2.json` 是否生成。
2. **把 scan 段并进修复目录**：
   - 把 `m3-capacity-smoke/scan/` 复制到 `m3-capacity-repair/scan/`。两个目录的 plan.json 摘要相同，都是 5c980a24…。
   - Astra 提醒：核对修复目录的 `plan.identity.source_image_versions`，并引用独立 cycle 证据 `m3-cycle-baseline-01`，避免 bill 判成「缺少有效基线」。如果 bill 仍然把缺基线当缺口，就派 Astra 定点处理，不要手改。
3. **写 `m3-capacity-repair/calendar.json`**，格式见录制手册第 82 行起。内容包括：
   - 卡型 A100；9B 和 4B 共用同一张卡，物理 ID 可写成 `colab:v3-a100`；
   - 会话区间：用各段 events 的 open 到 finish 时间，会话名有 india-a100-01、india-a100-02-readdress、india-a100-03-repair、india-a100-04-cycle；
   - 服务配置：vLLM、FP8；
   - 当期分层：用允许集的权重，基数约 60 万；
   - 视觉预留依据：visual/0002 实测，单次 0.7247 秒；
   - 期初欠账为 0，窗口外开销有凭据就填 0。
4. **出成本账**：在 india 执行
   `cd /root/v4-eval/code-e4573ba && PYTHONHASHSEED=0 PRODUCT_INTEL_V4_LEXICON_DIR=$PWD/docs/attr-vocab/v3.0.9 .venv/bin/python -m scripts.m3_capacity bill --work-dir /root/attr-dev/m3-capacity-repair --calendar /root/attr-dev/m3-capacity-repair/calendar.json`
   - 预期结论：单 A100 的 S1 超线，约 739,000 秒，预算是 604,800 秒；按「2 张 A100 + 2 张 L4」条件外推，S1 约 421,000 秒，余量约 51 小时；S2 两种配置余量都很大。P 取两轮全扫的实际开扫间隔，约 43,200 秒；F 约 305 秒按 60 万外推；T 取实测。
   - 如果 bill 仍列出证据缺口，逐项判断：主对话能补的就补，需要改代码的派 Astra，需要用户定的就问。
5. **把正式数字补进验收包**：`docs/design/attr-m3-acceptance.md` 中「待主对话补齐」的各项，即两轮全扫实测、卡型与日历、成本账、P/F/T、人工清单。补完提交。
6. **在 india 上重跑封存集，确认 M2 不退化**：
   - 用 `/root/attr-dev/m2_final_<sha>.sh` 模板：把 `/root/attr-dev/m2_final_556bf76.sh` 中的 `SHA=556bf76;` 替换成新 sha，生成新脚本后运行；
   - 再跑 `python3 /root/attr-runs/diff_m1m2.py`，跑之前先把里面的 `m2-eval-base309-<sha>` 改成新 sha；
   - 预期：三套集合的 A6、A7、A10、A12 与 M2 通过时一致，即 A12 候选精度 138/142、召回 138/145；与 M1 逐条比只有 3 条「双C」改为 MISSING；发布与回滚演练逐组一致。
   - 最近一次复核在 f7c492e，结果一致。e4573ba 以后改了核漏判版，必须再跑一次。
7. **派 Sol 做 M3 正式验收**：`eshetang/gpt-6.2-sol`，reasoningEffort 设为 xhigh，isolation 设为 shared，新会话。
   - 依据：规格（尤其第 7 节 M3 的各条裁定）、`attr-m3-design.md` 第 12 节、验收包。
   - 要求：先跑脚本出数字，再逐条判定；独立重算 A8、A9、A10、A11、S6；成本账复算；隔离审计；回归测试。
   - Sol 可以读封存集，因为它是授权验收方。
   - 写说明时可参考 M2.5 验收的写法：「依据 / 证据 / 重点核查 / 禁止 / 交付」五段，交付要写「逐项通过 / 不通过 / 不可核验」并附数字。
8. **M3 通过后**：记入规格 §7，进入 M4（看图补全，过 A5）。M4 同样走「设计（6.3 Astra）→ 评审（6.1 Terra）→ 实现（6.3 Astra）→ 验收（6.2 Sol）」。

### 3.5 M3 已有的用户裁定（详见规格 §7 最后几条）

- **S2 口径**：逐条 ≤ 24 小时，即实测 P + F + T ≤ 24 小时。只保证处理稳定下来的值，不保证每个中间版本都入账，所以不用 binlog。
- **S1**：接受「2 张 A100 + 2 张 L4」的条件外推，前提是每组卡至少达到单卡实测吞吐、商品均分、L4 不额外计加速。报告里必须写明这是外推，以及单卡超线约 37 小时这一事实。真正上线回填时要多卡。
- **图片**：按「图片地址 + 源记录 cacheRefs」判断是否变化。图床在原地址上换图，不在 S2 保证范围内。
- **重做耗尽**：同一输入经两轮有上限的重做后仍失败，转入人工处理清单，计入成本，不阻断容量结论，但仍阻断「逐条成功入账」的证明。A11 仍要求每次故障都显式记为 failed。

---

## 4. 关键路径与工具

**本机**
- 仓库：`/home/ubuntu/.t3/worktrees/agent/t3-8f0dd596-b1940bd2866c9ef8/product-hub`。本地测试用 `.venv/bin/python -m pytest ...`。
- 后端全量：`.venv/bin/python -m pytest tests --ignore=tests/e2e -q`，最近一次 425 项通过。
- 评分器：`.venv/bin/python -m pytest tools/attr_eval/tests -q`，46 项通过。
- M2.5 一键验收：`bash scripts/accept_m25.sh --browser-executable /home/ubuntu/.cache/ms-playwright/chromium_headless_shell-1248/chrome-headless-shell-linux-arm64/chrome-headless-shell`，22 项通过。

**india**（在本机执行 `ssh india`，以 root 登录）
- Python：`/opt/product-hub/.venv/bin/python`。
- MySQL `product_hub.emitted_records` 只读，约 79.5 万行。用 socket 登录：`mysql -uroot`。
- 开发允许清单：`/root/attr-dev/allowed_ids_v1.json`，492,453 个 ID，实现方可以用。
- 封存集，只有主对话和验收方能看：
  - `/root/attr-sealed-v3/sealed_r5/`：要剔除 28 条污染记录，清单在 `/root/attr-sealed-v3/adjudication/contamination_m1_feedback.json`；
  - `/root/attr-sealed-v3/confirm_v1/sealed_r3/`：当前生效的确认集版本；
  - `/root/attr-sealed-v3/a12_v1/sealed/`；
  - 排除名单：`/root/attr-sealed-v3/exclusions/eval_record_ids.json`。
- 公开词表：`/root/attr-public/v3`（3.0.7，真值按它标注）、`v3.0.8`、`v3.0.9`（当前使用）；俗称清单 `/root/attr-public/drafts/nickname_surfaces_3.0.9.json`。
- M2 评测脚本：`/root/attr-runs/m2_eval.sh`，参数是 `<code_sha> <release_json> <tag>`。
  - 设了 `A6B=/root/attr-runs/m2-baseline-309-<sha>` 时，A6 会与基线发布比对。
  - A12 用 3.0.9 词表打分。
- M2 发布：`/root/attr-dev/m2_r309/`。含 `rel_m2_309_base.<sha>.json`、`rel_m2_309_cand_v1.<sha>.json`，以及审批库 `store/`（profile prof_4b8f5f6c89，批次 dev_allowlist_r2）。
- 规模集：`/root/attr-scale/scale_ids.json`，10 万个 ID。

**子任务派发**（T3 工具）
- 用 `mcp__t3-code__delegate_task`：实现和设计任务把 isolation 设为 worktree，评审和验收设为 shared。
- target 写法：`{"providerInstanceId":"codex","model":"eshetang/gpt-6.3-astra","options":{"reasoningEffort":"xhigh"}}`。
- 对方完成后会发通知。合并方法：`git merge --no-ff <对方分支> -m "merge: ..."`。
- Bash 后台等待单次最长 2 小时。等长任务要在 india 上用 `kill -0 PID` 循环，并设置 `run_in_background`，再配合 `t3_background_wait`。

---

## 5. 待办（不阻塞当前里程碑）

- **M5 上线前必须做**：
  - india 的 nginx 部署配置：代理共享密钥和身份头，改动在 deploy 仓库的模板里；
  - 用户确定审核者和发布者名单，并开设 AI 独立账号；
  - 属性中心以外模块的 CSRF 防护；
  - 推送决策。
- **性能尾延迟排查**：
  - M2.5 筛选偶发 441 ms、609 ms、321 ms，上限 300 ms；
  - S5 含已合并组的搜索偶发 616 ms、1179 ms，上限 600 ms；
  - 都出现在和其他测试并跑时，单独复测都通过；怀疑与服务端 GC 停顿有关。
- **9B 偶发输出几万个空白导致截断**（约 0.2%）：要修就得改 9B 请求，需用户决定。
- **M2 留下的边角问题**：
  - 别名标记漂移，只影响性能；
  - 日文片假名旁的短词边界；
  - 修饰词窗口可能误拦相邻的合法系列；
  - A12 集里有意没修的 4 个抽取错误：中英混写的子系列名识别不出、MCM 别名冲突、枕头包款式。
- **词表待办**：首饰的 3 个口径问题——多金属色要不要算「拼色」、主石没写时取哪颗、「银粉色」这类连写色怎么取。
- **M3 真实跨会话换卡没有实测**，只测了换地址。Colab 回收 A100 时可以顺带补测，但不要主动关卡。

---

## 6. 经验与坑

- 用 ssh 加 heredoc 跑 Python 时引号经常出错：复杂脚本先在本机 scratchpad 写好，`scp` 到 india 再执行。
- 在 india 上跑长任务要用 `nohup ... < /dev/null &`；要看 Python 当前卡在哪，用 SIGUSR1 打印线程栈，包装脚本是 `/root/attr-dev/m3wrap.py`。
- 新版评测 CLI 已经去掉 `--verify-equivalence`，发布和回滚一律强制校验。演练脚本用的是 `/root/attr-dev/m2_final_<sha>.sh`，里面已经删掉了这个参数。
- A12 必须用 3.0.9 词表打分，评分器要求打分词表与发布一致。clean429 和 confirm193 用 3.0.7 打分。
- 并跑测试时性能项容易出现偶发超线。正式测速要单独跑，不要和别的测试同时跑。
- 已有的记忆文件也可参考，主要是封存字面量、盲测集先封存、模型策略、M2 待办：`/home/ubuntu/.claude/projects/-home-ubuntu--t3-worktrees-agent-t3-8f0dd596-b1940bd2866c9ef8/memory/`。
