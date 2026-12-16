# 全品类属性抽取与分组：主对话交接文档

更新时间为 2026-12-16 15:43 UTC。**换模接手先读 §§1、3.12、3.13、5**。**M4（阻断项 0）与 M5 第 1、2 项（阻断项 0）均已独立验收通过，步骤 4（推送 `t3/8f0dd596` + `main`、更新 `/opt/deploy`、部署上线 `india` `proxy_authenticated` 模式、归档旧 v3 库并初始化全新 `v4.2` 十一槽正式方案 `prof_108a2cdad2`）已全部就位。** 当前处于 **M5 步骤 3**：因 Colab A100 暂时返回 HTTP 503，本机已按用户裁定启用持久化守护服务 `m5-a100-orchestrator.service`（`/home/ubuntu/.local/state/infra-util/tunnels/m5_zero_idle_a100_daemon.py`），每 10 分钟双账号轮询 A100，按零空转策略自动执行「首卡录完换卡前半段即投入 60.9 万回填 → 次卡到位补完异卡续跑与 `2×A100` 512 件并流吞吐实测 → 双卡并入 `v3-lb` 全速回填 → 四源回填完成后自动释放全部 GPU」。

---

## 0. 先读这三样

1. **冻结规格** `docs/attr-spec.md`，只有用户能改。重点读：
   - 第 2 节：指标 A1–A12；
   - 第 3 节：规模预算 S1–S6；
   - 第 5 节：硬约束，即只用 9B 和 4B、不用 Embedding、不加组件；
   - 第 6 节：角色、里程碑、止损规则；
   - **第 7 节：全部用户裁定，按时间顺序排列，最后几条最新**。凡有口径疑问先查这里。
2. 本文档。
3. M4 专项设计见 `docs/design/attr-m4-design.md`。配合 `docs/attr-spec-conventions.md` 和 `docs/design/attr-v4-design.md` 第 5、8、9 节阅读，预算和计分以冻结规格最新裁定和现行评分器为准。M3 既有证据索引：
   - `docs/design/attr-m3-design.md`（第 12 节是评审附加要求和用户裁定）；
   - `docs/design/attr-m3-acceptance.md`（验收包）；
   - `docs/design/attr-m3-step5-recording.md`（真卡录制手册，含 calendar.json 格式）。

---

## 1. 用户的工作方式与硬规矩（必须遵守）

- **总目标**（用户原话）：「按这套工作流完整推进打通每个分类的所有属性配置到自动化提取分组的全流程实现，不再仅限于腕表，遇到需要我拍板的或者我定的再停下来问我」。准确性第一。
- **工作流**：冻结规格 → 封存测试集 → 设计 → 跨模型评审 → 实现 → 由没参与过的模型做脚本化验收 → 按里程碑 M0–M5 推进。
- **子任务模型**（2026-12-15 用户裁定，适用于新派任务）
  - 主力用 Antigravity Gemini 4 Neon，高难度用 Gemini 4 Carbon，只有极难任务才用 Codex GPT-6.3 Astra。
  - 在跑任务由原模型继续完成。评审与设计使用不同模型，同一里程碑的实现与验收使用不同模型，验收另开会话。
- **回复用户**：简体中文，直给、简洁，像发 Telegram 消息，少用行内代码。
- **需要用户拍板的事一律停下来问**：口径冲突、改冻结规格、加组件或加模型、超预算、止损。问的时候给推荐选项，用 AskUserQuestion。
- **止损**（规格第 6 节）：
  - 同一类结构性问题连续 2 轮验收不收敛，就重设计该模块；
  - 只是零星缺陷，可以定点修后复验；
  - 定点修到第 3–4 轮还收不了口，停下来找用户。
- **封存隔离**：
  - 实现方和设计方不得读 india 上的 `/root/attr-sealed*/`、`/root/attr-runs/`、`/root/v4-eval/`、`/root/attr-accept-*/`。
  - **给实现方的返工说明绝不能引用封存题的原文片段**，连「改写成虚构」的近似写法也不行，必须另编结构相同、品牌和词都不同的例子。M1 因此验收失败过一次；M2 返工时我又犯了一次，撤回后才补救，已记在规格 §7。
  - 盲测集必须先封存再录制引擎。
- **GPU 与 Colab**（2026-12-15 最新用户裁定，取代此前常驻要求）
  - 按需申请，空闲释放。代码开发、评审、标注、禁网回放、CPU 全扫与两轮之间的等待均离线执行。
  - 真卡工作就绪后按 §3.2 启动所需的单个会话。用完确认队列排空并核实已释放。保持自动补卡关闭。
  - **永远不碰 `daily-cpu-highram`**。**永远不执行 `colab stop --all`**。
- **子任务说明的标准写法**：
  - 写明依据文件、范围、禁止事项和交付格式；
  - 让对方提交到自己的工作树分支，提交说明末尾的 Co-Authored-By 按实际执行模型署名。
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
| M3 增量、并发、断点回填 | 通过（2026-12-15，用户接受本次 S3/S4 尾延迟） | 引擎 42f0222，复验包 e5400f4，裁定 129ea95 |
| **M4 看图补全（A5）** | **通过（2026-12-16，GPT-6.3 Astra 跨家族独立验收，阻断项 0）** | 引擎 `c0acd63`（十一槽契约 `cae8f9e3…`，录制基线 `0b0b557`，验收快照 `3647eb5`），见 §3.12 |
| **M5 上线** | **步骤 1、2、4 已完成上线 `india`；步骤 3 双号零空转 A100 守护编排已启动（`m5-a100-orchestrator.service`）** | `deploy` `c8d99c2`；`product-hub` `5270120`；`india` 正式方案 `prof_108a2cdad2`（`rel_m2_309_cand_v1`） |

仓库：`product-hub`。工作树 `/home/ubuntu/.t3/worktrees/agent/t3-8f0dd596-b1940bd2866c9ef8/product-hub`，分支 `t3/8f0dd596`，尚未推送。

---

## 3. M3 结论与 M4 进度

### 3.1 首验记录（复验结果见 §3.4）

- Sol 首验时未通过，随后完成返工与复验。首验 HEAD 38bbe52，引擎 eeead15，首验和用户裁定已记入 79d9680。完整报告在本机 /tmp/attr-m3-accept.Mbb8LuMh/report.md 和 india 的 /root/attr-accept-m3-20261215.8j6BlVKo/report.md，私有明细只留原机。
- A8、A9 实录各 32/32、封存百条各 30/30。A10 零偏差、A11 原注入 18/18、S6、S3、S5、M2 封存回归通过。后端 426、评分器 46、M3 专项 111、M2.5 一键验收 22 项通过。V 完整输入和生成长度留 M4 重测。有基线循环已独立补证。
- S4 正式十万条首轮 CPU 927.069 秒，超过 900 秒。主对话在 india 同清单、相同脚本和导出上单独复测，CPU 868.392 秒，3125 块最高 128.337 ms，A10 独立核对 106114 组零偏差。证据在 /root/attr-dev/s4-diag-01/scale/。保留两轮，交 Sol 在新引擎上单独复验。
- 用户已在原会话第 371 轮确认三项裁定，见 79d9680 的规格 §7 末条。后续从 §3.4 接手。

### 3.2 GPU 与进程

- 11:04 UTC 核实模型无在途、无排队请求后已释放 v3-l4-2 和 v3-a100，隔离账号 Usage rate 为 0.00/hr。用户级临时服务 fleet-keeper 和 tunnel-watchdog 已停。原机使用 /home/ubuntu/.local/bin/attr-colab-run 按需执行单次任务，复用本机 fleet_keeper.py 的部署函数。默认申请 A100 同卡 9B＋4B，仅需 9B 时可选 --gpu L4。正常结束、命令失败、收到 TERM 均释放本次创建的会话。借用已在线会话时由其所有者负责释放。记录任务连续工作时可共用一次申请。
- 真实录制使用 `attr-colab-run -- ssh -o ControlPath=none -o ExitOnForwardFailure=yes -R 127.0.0.1:18200:127.0.0.1:18000 -R 127.0.0.1:18201:127.0.0.1:18001 india bash /root/attr-dev/已准备好的录制脚本.sh`。用实际脚本路径替换示例，先在本机或 india 准备好输入、工作目录、配置和验签。脚本在前台运行到 GPU 段退出。每次重新申请后查会话、物理 GPU、模型端点和时钟，更新会话标签。停机后复查 colab-serve status 和 usage。两轮 scan 独立运行，详见录制手册 §1。

- **端口更正（12 月 15 日）**　india:18000 经本机 18100 的 v3-lb 分流，M3 原账的 A100 独占假设缺少逐请求证据，详见 M3 验收包 §4。历史成本数按原假设保留。M4 性能录制要直连指定物理卡、核请求数和同窗其他流量。
- 07:33:52 UTC，v3-a100 已重新就绪。08:04 核实 A100-SXM4-40GB，GPU-c3b1e282-fa39-9d8f-63ff-988c3f934a97，启动 07:22:23，9B/4B 共用本机 SSH 进程 3947696 的 18000/18001。08:09 临时测试两端均返回指定模型。录制时在本机单独建立 `ssh -o ControlPath=none -o ExitOnForwardFailure=yes -N -R 127.0.0.1:18200:127.0.0.1:18000 -R 127.0.0.1:18201:127.0.0.1:18001 india`，在 india 指定 18200、18201 对应的 /v1 地址，使用前后核物理 ID、启动时间、模型与流量。临时测试连接已结束。

- 录制进程 926135 已暂停退出，提前全扫进程 966578 已正常完成。原临时转发 926127 只供换址实验，补录走实际模型端点。
- 历史记录：12 月 15 日 04:01 UTC 的 v3-a100 曾降为 CPU，当时由 fleet_keeper 自动恢复。该自动补卡服务现已停用。
- 05:18–05:21 UTC，india:18000 经 v3-lb 接到 v3-l4-2 的 9B（本机 18040，NVIDIA L4，vLLM 0.35.0），4B 端点离线。补录实际 7 次请求全部为 9B 文本。主对话已在补录前后核对物理卡，记录见 m3-check-42f0222/l4.json。

### 3.3 已冻结的 india 证据

- 录制根目录 /root/attr-dev/。m3-capacity-smoke 是 348f028 原录制，m3-capacity-repair 是 9a3300c 修复补跑并已合入 scan 的正式账目录。plan.json 5c980a24…、profile.json 1ee5823a…、calendar.json 0c4633d1…、cost.json bcf3a990…。离线复算使用副本。旧版失真账另存为 calendar.v1-distorted.json 和 cost.v1-distorted.json。
- 第二轮已按用户裁定在 03:22:07 UTC 提前开扫。两轮各 487532 条，305.10 / 419.83 秒，间隔 31659.77 秒，P 取 43200 秒。scan/0001/round-2.json 和事件流有偏差记录。冷库只交接差异。两轮摘要用不同图片口径，主对话已在 m3-scan-compare-01 按两套规则回算 v2 范围 487379 对，全部对上。第一轮缺 cacheRefs 证据。独立 m3-cycle-baseline-01 已验证 319 条零差异，插入和改写后 320 条两处差异，全部结清，最大受控时延 12.92 秒。
- 账本基线用 m3-code-eeead152c64568708ca2752a2dad8be80884ca3c，mkcal2.py 生成日历，census_m3_20261215.json 全库 609049 条、14 层。启动 694 秒，同一物理会话按并集计卡时。单 A100 的 S1 为 753836 秒，超出约 41.4 小时。双组条件外推 430781 秒，余量 174018.539 秒。S2 双组日工作量 2423 秒，P + F + T 约 43200 + 524 + 2117 = 45841 秒。首验预算、换卡次数与补证算法见验收包 §4。
- 旧录制 stock/0002 有 5 条、insert/0002 有 1 条同输入三次截断。6 条均属 v2，3 次请求登记摘要逐条相同，旧包输入正文和顺序与只读源一致。旧作业 inputDigest 不含 cacheRefs，现行判版包含，补录按两个版本留痕。原插入项第一次收件时间为 2026-12-14 18:18:26.806 UTC。保留初次失败、补录结果、最终提交时刻与两轮重做上限，单列诊断等待和实验用时。
- 封存回归基线为 /root/v4-eval/code-eeead15 和 /root/attr-dev/m2_final_eeead15.sh、同名 .log、diff_m1m2_eeead15.py。两个发布摘要不变，三套 base/cand 预测与 f7c492e 逐字节相同，账本零偏差。A12 候选精度 138/142、召回 138/145，跨品牌串组 0，发布和回滚 6/6 逐组等价。

### 3.4 M3 返工与复验（已完成）

1. 已合入 Astra 定点修复 42d2389，合并提交 42f0222。已部署归档到 india 的 /root/attr-dev/m3-code-42f0222a955b7f0eb5a582deadead2a5fdb6ff7a 和 /root/v4-eval/code-42f0222。首轮请求原样保留。仅针对同输入长空白截断的重做加频率惩罚。新录制强制 v2。
2. 真实补录完成，原始目录 /root/attr-dev/m3-9b-redo-v2，复核目录 /root/attr-dev/m3-check-42f0222。stock 4/5 成功，1 条仍截断，已用尽上限、转人工，欠账 1。insert 1/1 成功，首次读到至隔离库提交 39774.152 秒，欠账 0。record 与 verify 均退出 1，重算报告逐字节相同。**保留这两份证据，不能给同版再加重做。** 详见验收包 §4。原账和补录分开，核对目录 reconcile.py 可复算敏感性分析。增量 P+F+T 余 2901.374 秒，取所有已成功样本最慢值时余 22.711 秒，人工项无成功时间。按两段实耗比例额外计入后双组外推 456296.342 秒，余 41.25 小时。按 5 次换卡，每次空窗与重做预算约 8.25 小时。
3. 137 项专项全部通过，旧录制 15 段禁网回放成功，三库重建 A8/A9 各 32/32、A10 各 398 组零偏差。主对话已用 m2_final_42f0222.sh 完成三套封存回归，6 份预测与 eeead15 逐字节相同，评分 metrics 与账本无差异，两发布摘要不变，发布与回滚等价 6/6。确认集与 A12 专集综合退出 2 的分项同基线，见验收包 §5。
4. [M3 正式复验 · 42f0222 重做、隔离、容量与 S4（Sol）](t3-thread://v2/f3ce4067-0748-4161-bdab-8cbed9ba50c5/thread:delegated-task:command%3Amcp%3A3de599de-a6b8-4178-a162-6385894fb569%3Adelegate-task%3A8a70b54f-6c6d-45c5-9f31-d6635ff003d5) 已完成，快照 e5400f4。报告在本机 /tmp/attr-m3-accept-r2.ItGG9A5k/report.md 与 india /root/attr-accept-m3-r2-MMpCJUPU/report.md，摘要均为 aa6b3bd8…。封存隔离、A8–A11、S5、S6 和回归通过。S1 双组条件外推通过，S2 在实测范围内通过。剩余 1 条存量转人工，计入成本并保留欠账，属于历史回填。后端 431、专项 137、评分器 46、M2.5 一键验收 22 项全过。
5. 复验唯一未过项为正式规模性能。两轮在 india 单独禁网运行，CPU 920.769 / 892.638 秒，超 200 ms 的满块各 1 / 2 个，峰值 351.632 / 300.897 ms，两轮 A10 各 106114 组零偏差。原始数据在复验目录 scale/ 与 s4-confirm-solo/scale/，全部轮次见验收包 §5。用户裁定接受本次尾延迟，直接判 M3 通过并进入 M4，已记入规格 §7（129ea95）。

### 3.5 M3 已有的用户裁定（详见规格 §7 最后几条）

- **S2 口径**：逐条 ≤ 24 小时，即实测 P + F + T ≤ 24 小时。只保证处理稳定下来的值，不保证每个中间版本都入账，所以不用 binlog。
- **S1**：2 张 A100 + 2 张 L4 条件外推，每组至少达到单卡实测吞吐，商品均分，L4 不额外计加速。报告须列单卡超线和双组空窗余量。按原账估计 5 次换卡时，平均每次空窗加重做最多 9.67 小时，补录增量另扣。真实换卡在 M5 正式回填前实测。
- **图片**：按「图片地址 + 源记录 cacheRefs」判断是否变化。图床在原地址上换图，不在 S2 保证范围内。
- **重做耗尽**：同一输入经两轮有上限的重做后仍失败，转入人工处理清单，计入成本，不阻断容量结论，但仍阻断「逐条成功入账」的证明。A11 仍要求每次故障都显式记为 failed。

### 3.6 M4 当前断点

1. 设计 7d6bba7，容量修订 754e848 合入 1703440，Terra 复审记录 7652f93。阶段 2 合入 e8a60d5，3A 合入 a6feaf3，3B 返工合入 7317356。图文别名修复 45c7293 合入 f5599cb，调试组 64 件已复用响应包完成落库复核，详见 §3.10。提示校准 c75ff28 合入 e890776，主对话补正四形提示为 6bb67a9。当前接点见 §3.11，独立验收预留 Carbon 新会话。
2. A5 按品类 × 属性查看 tools/attr_eval/score.py 的 cells。可判样本至少 10 条时逐格查精度 ≥90%，少于 10 条只报数。覆盖率单列，缺预测和不可判定要如实列出。总评状态可能掩盖单格无预测。按规格 §1.2 核全部 6 个品类 15 个允许视觉槽，关注分槽证据、文本优先及启用看图后的 S1/S2 实际成本。
3. 新开发录制只用 allowed_ids_v2.json。已只读核对旧 dev_pool_v4.json 的 195 个 ID 均在 v2 之外。盲测只在既有封存完成后由授权侧按冻结输入和程序录制。设计和实现仅用公开规格、虚构材料和允许范围的开发数据。
4. aece9ba 已按 Terra 意见澄清两项既有规则。表带按公开附录 R2.2 和当前配置，图上仅金属、皮革、橡胶、织物，具体规格须有文本或结构化依据。主对话按规格 §§4、6、7 和 M0 §§6–7，在独立受限目录先核签封和排除项，再为既定正式范围录制新包。设计和实现方隔离，开发清单严禁混入封存 ID。
5. 阶段 1 的 c6160bc 已合入 24c0cd0。主对话复现并修复了表单清空数值下限后旧值被恢复的问题（58a085c）。原样保存、清空、覆写、新旧版 API 和 SQLite 回读均已核对，TypeScript 类型检查及 97 项本地测试通过。默认 v4.1，显式 v4.2 只开放准入试算。阶段 2 基线为 58a085c。
6. 07:19 UTC 主对话用 india 的 42f0222、source.allowed 和 metadata 对 v2 清单及原四源绑定做只读预检。492300 个允许 ID 中，四源命中 487379 条，485488 条有图片引用，覆盖 14 个来源与类目组合。lxa 的配饰类仅 116 条，另有混合来源须按实物路由。以上是取图前的供抽样统计，正式抽样另锁种子、顺序、去重和留出。v4.1 本机默认 3.0.7 和显式 3.0.9 均展开 15 个 on_missing 槽，抽取策略摘要 a6b2e04d…，两者都可加载正式候选 9198399f…。
7. 复审实测要求见方案 §§11–12。要按真实调度器的资源槽位、配额与块屏障复核排程。独占 14 秒、共享 18 秒是合成反例。混合流、慢窗和逐条时延的证据不足时标未证实。正式 A5、启用视觉后的 S1/S2 待实测。
8. india 的 /root/attr-dev/m4-code-58a085c227e3d9489c3834e5eef1caa98ab5cf5f 为第一阶段代码归档。/root/attr-dev/m4-check-58a085c/{compiled,replay}.log 记录禁网复核，v4.2 视觉契约 f48f6529…、bundleDigest 890dbceb…，15 格共 165 个可答枚举和 16 个弃权枚举，两份正式发布原文件直接加载，规则 1079/1326，摘要 a1f09d6a…/9198399f…。与 v4.1 的路由和六类文本请求契约逐项相同。旧录制 15 段 6628 条禁网回放全部通过，含跨段重复。

### 3.7 M4 阶段 2 试算证据

- 主线 e8a60d5 已接 v4.2 单条、批量及离线试算，持久写入等待 3A。主对话本机 151 项测试通过，india 禁网回放 M3 历史 15 段共 6628 件通过。代码归档 /root/attr-dev/m4-code-e8a60d5e6bd8c0b4ec4440e33534d82475a06e71。
- india 试算根目录 /root/attr-dev/m4-p2-pilot-e8a60d5，私有协议验证包。规则、种子、顺序、SQL 限域记录见 rules.json、freeze.py、plan.json（26a381b1…）。先验开发清单 v2，按哈希抽子集，14 个来源类目各取 2 件有图引用商品，另取 2 件无图对照。后续开发调参与独立留出剔除本批 ID 及相关图像摘要。仅验证请求及回放，未标注，不作 A5 或容量验收。
- 08:47 UTC 按 §3.2 直连同一 A100（GPU-c3b1e282…），v4.2、候选 9198399f… 同时作为规划和试算发布。显式给完整模型名 tencent/WeMM-Ecom-9B-FP8 和 Qwen/Qwen3-VL-4B-Instruct-FP8。并发 8，30/30 成功，六品类均有覆盖，处理墙钟 34.115 秒。4B 路由 11 次（其中带图 10），9B 文本 28 次、视觉 20 次，服务端请求数及输入输出 token 与逐次 usage 相等。22 张不同原图，8 件路由与补图复用首图。视觉 1、2、3 槽分别 8、6、6 个请求，输入 625–1133、输出 89–295 tokens，最大 200704 px。
- 38 个视觉请求槽中 26 个符合规则并导出组码，弃权 12 个（目标框过小 7、主体歧义 3、无框 1、明确弃权 1）。record.db 摘要 3bb36cb4…，两个哈希种子 29、71 禁网回放均 30/30 语义一致，预测与录制逐字节一致（1264be00…）。preflight.py、before.json、after.json、audit.py、audit.json 为核验依据。授权侧在目标代码根执行 `bash /root/attr-dev/m4-p2-pilot-e8a60d5/replay-check.sh`，输出另存全新目录。

### 3.8 M4 阶段 3A 持久化与恢复

- india 代码归档位于 /root/attr-dev/m4-code- 后接完整提交号。a6feaf3 的主对话验证目录 /root/attr-dev/m4-3a-a6feaf3，旧包见 §3.7。replay.sh 在禁网空库用 1931、4861 两个种子，规划固定候选发布，落库各用基础和候选。四轮均 30/30 语义一致，同发布预测逐字节一致，候选与原试算预测相同。原包 SHA-256 3bb36cb4…。
- drill.sh 只在基础库副本演练发布和回滚，均有 1 条实际变化，强制等价检查、增量与全量 A10 均通过。audit2.py 复核四轮和两个切换后库，均 146 组、186 条成员、26 个图值、22 件用图，证据摘要逐件一致，重导预测、逻辑组、成员及发布快照与对应冷库一致。初版 audit.py 将候选单独冷建时缺失的父发布本地外键与发布后库直接比较而失败。复核时按各库已安装的父发布验证外键，并对比完整快照中的 parentReleaseId 和发布摘要。
- 主对话通过 3A 正式服务重放发现 CPU 路由重复计数，32fa94f 已修复。service2.py 在 32fa94f 归档禁网执行，记录见 service2.log。首次 30 件有 19 次 CPU 路由、11 次 4B、28 次文本、20 次看图、22 次实际取图记录。重开后 30/30 缓存命中，上述计数全为 0。两轮预测与试算相同，A10 零偏差。3A 用旧协议禁网回放 15 段 6628 件通过。
- 本机 M4、v2 回放、评测基建与 M3 容量回归共 177 项通过。四源合成百件验证在 /tmp/m4-3a-main.uTxynrgE/cold，A8、A9 各 30/30，三库 A10 各 41 组、578 条成员、零偏差。以上用于验证实现。正式 A5 与含真实视觉的 S1/S2 仍待后续实测。

### 3.9 M4 阶段 3B 校准、返工与待测

- 首轮 5783418 在 india 的 /root/attr-dev/m4-calibration-5783418。直连 18200/18201，冷启动 16 件、预热 64 件、三档各 96 件，跨段重复共 96 个唯一 ID。预热有 1 次 V 传输错误，重做恢复。5 段 368 次商品处理均成功，禁网回放一致。9B 发出 637、收到 636 个响应，4B 115 个响应，与服务端请求成功数、输入输出 token 数一致。该版 c16 试验将每端全局槽位提高到 16，测得 1.618 件/秒，不能据此推算正式服务吞吐。
- b21f9c1 保留全局每端 8 个槽位，4/8/16 只调单作业并发。校准后在 concurrency.json 冻结。修复 cycle 一次读 319 条超过接口 256 限制及日增同一时刻突发过大。合成实跑 cycle 319/0、320/4，重复通知零重调；同一时刻 320 条日增全部完成。两段均零欠账，禁网回放一致。修后 14 段回环、38 项容量与持久化测试、规模入口双模式专项通过，本机临时目录 /tmp/m4-3b-main.pDCPpeJ0。
- 复测代码 /root/attr-dev/m4-code-b21f9c1a5528024122f89006930c4aa8a2b352e5，目录 /root/attr-dev/m4-calibration-b21f9c1。计划 f2a8bec6…，按原序同样本，12 月 15 日 10:36–10:43 UTC 直连 A100，两个端点峰值均为 8。五段合计 368 次处理、96 个唯一 ID，全部成功，重做 0，按段禁网回放一致。作业并发 4/8/16 各 96 条，分别 117.349/95.813/90.664 秒，选 16，1.059 条/秒。verify-calibration.py 独立核步骤票据、输入和请求摘要、端点上限及 before.json/after.json。R 带图 114、T 341、V 295，服务端请求及 token 差额匹配。V 输入 513–1145、输出 99–294 tokens。尚缺 R 纯文的校准样本及正式流，A5 与整库容量均待核。按修订后提交重建计划，勿直接跨 SHA 续录。
- 规模入口见 docs/design/attr-m4-recording.md §3 与 scripts/m3_capacity/scale.py。按 M3 正式清单和原四源导出运行，单进程、禁网、每 32 件一个持久作业，分别核禁图与合成带图、计时后独立 A10。已做本地小样本验证，正式 S3–S5 在冻结版上单独运行。授权侧原规模导出为 india 的 /root/attr-accept-m3-20261215.8j6BlVKo/scale-records.private.jsonl（c4eba831…）。
- Neon 的 87528da 已合入 7317356。本机 175 项及 14 段合成回环通过。india 的 /root/attr-dev/m4-3b-7317356/recheck.py 与 recheck.log 对两轮历史校准逐段离线复算，首轮 V 296 发、295 成功，计入无响应传输失败。修正配置复测 V 295/295，M3 历史 S1/S2 墙钟与时延差额 0。缺窗口、无隔离依据、同卡换址、过早核漏均判未证实。
- ee82a14 核验各非扫描段会话时序、实际用到的资源峰值和容量、隔离批原始 SHA-256、双流核漏竞争和交接开销。正式 bill 读取日历旁的 shared-contention.json，核文件摘要和声明字段。证据缺失或矛盾时双组退回串行，标未证实。37 项容量与规模测试、M4 14 段合成回环通过，A8/A9 各 31/31、A10 通过。真实双流竞争需另测。

### 3.10 M4 开发集抽样与留出

- india 私有目录 /root/attr-dev/m4-dev-a5-r1。按设计 §10.1，以开发清单 v2 抽取。prepare.py 先锁规则、种子 20261215-development-M4-A5-r1、哈希序和候补，再读绑定字段和首图。manifest.json SHA-256 422c3c2c28e1e82b38e5ec11e990c25ea722f0d8edc4929e39c0d3acd12bf9a0。verify.py 与 verify.log 已核输入摘要、范围、顺序和分组，与 30 件试算及两版容量计划各业务段的记录 ID 和已取原图哈希零交集。
- 主对话选择 128 件，debug 与 holdout 各 64 件。每组自然抽样 24 件、按六个来源品类各加抽 6 件、无图对照 4 件。四源均有覆盖，120 张不同原图。覆盖 14 个源层中的 13 个，ahs 的小层「箱包」未抽到；真实低质门拒绝尚缺样本。按实际售卖物复核，来源类目仅用于分层。
- 主对话已先按字段、正向原图与 R2.1/R2.2 标注开发 A5，再运行调试。标注文件为上述目录下 a5.tsv、labels.py、gold-a5.jsonl（aaa40084…）、labels.lock.json（d1cdaf0f…）。128 条中排除一条无图内部索引，调试 64 件、留出 63 件。现有服装款式、首饰款式缺少可判视觉正例，其他小样本按实际分母报告。留出组尚未送模。正式 A5 仅用冻结封存集。
- 11:00 UTC 调试组在 india /root/attr-dev/m4-3b-7317356/debug-01。直连 A100，原始响应 64/64 已提交，硬件计数见 before.json、after.json。第二块落库因五金颜色图文代表概念不一致产生别名冲突，录制 CLI 退出 1。原 record.db 未封，SHA-256 dfde591e…；recover.py 已核对 v2 白名单、原序和各次提交，并在副本上封包。recovered-v2.db（1fbff90b…）已核对 64 条输入、图哈希和完整性。后续使用该副本禁网重放，保留原错误日志和库。
- 11:26 UTC，主对话在 india 的 /root/attr-dev/m4-3b-7317356/dev-cpu-audit 下用 f5599cb 完成禁网复核。目录名为完整 SHA，内有 cand/base 两发布、各 1931/4861 两种子，规划发布均为候选。4 次各 64/64 语义匹配、246 组、392 成员、255 别名、A10 零偏差。同发布预测和别名字节一致，扣除物理组 ID、profile ID 后逻辑组与成员一致。对照 7317356 的 debug-dry-old-01，仅 3 条五金颜色逻辑组码改变，属性预测一致。金色图文合一组 3 件。一次合并回归进程收到 TERM，分开重跑 M4 引擎 146 项、M4 容量和 M2 共 63 项全部通过。
- 开发调试诊断见上述各目录 audit.json、diagnostic.json。自然 24 件可判 26 槽，答 20 对 19。加抽 36 件可判 34 槽，答 30 对 27。无图 4 件视觉池无作答，三层 MISSING 误填均 0。共 42 次 V，83 个请求槽，采用 60 槽，其中可判视觉池 50 槽。五金色可判 11、答 3 对 3，另外 8 个框过小。表盘颜色 2/4、形状 7/8、鞋色 5/6，均低于 10 个可判样本。服装款式无视觉池，首饰款式支持数 0。错答集中于反差小盘、偏色和内圈透视、鞋底饰边混入主体。另有源标题指向手镯的隐藏式腕表路由分歧，三个腕表槽均不可判。留出组尚未送模。
- 节约积分的复测流程。先把新 SHA 归档部署到 india，进入归档设置 M3_REVISION、PYTHONPATH。令 scripts=/root/attr-dev/m4-3b-7317356/dev-cpu-audit。在 CPU 运行 unshare --net /opt/product-hub/.venv/bin/python "$scripts/prepare.py" "$scripts/新批次名"，校验 v2、原录制、标注锁、契约和实际旧请求差异。预计 16 件受影响，余 48 件沿用旧预测作开发对照。正式容量另用最终版完整实录。
- 本机命令为 attr-colab-run -- python3 /tmp/m4-cost-audit.s1z2WYsP/direct.py 完整SHA 新批次名 debug。由 direct.py 实取物理卡 UUID 和启动时间，前台运行 india 的 gpu-only.sh，按轮保存 before/after 指标。已在 CPU 验脚本及模拟参数，真卡启停待实际推理任务验证。释放后禁网回放，再用 target-audit.py 开发集目录 录制目录 回放目录、compare.py 录制目录 回放目录 核对。提示冻结后才执行 holdout，留出禁反调。旧版 dev-run.sh 含历史硬件信息，后续使用新入口。

---

### 3.11 换模接手清单（2026-12-15 11:50 UTC）

**当前状态**

- 用户刚要求换模型交接，已停止本轮真卡重试。主工作树与分支见 §2，仅本地提交。当前开发代码固定为 `6bb67a90b8e4998d467f3049d7dae76de5a7c0aa`，交接文档的后续提交不能替换这批输入绑定的 SHA。india 已验归档并展开在 /root/attr-dev/m4-code- 加上述完整 SHA，Python 为 /opt/product-hub/.venv/bin/python。
- 尚待回传的独立工作树任务为 [M4 容量取证 · 离线双流共享资源实测工具（Neon）](t3-thread://v2/f3ce4067-0748-4161-bdab-8cbed9ba50c5/thread:delegated-task:command%3Amcp%3Af91129c4-a314-4826-a28a-6eca570d02c2%3Adelegate-task%3Aa9c346b9-52ee-4c2d-b706-85164d862895)。原任务完成会通知主对话，沿用原任务；不要轮询、打断或重复派发。交付时审查基线 f5599cb 的差异，关注真实双流时序、资源上限与单写、缺证和模拟输入隔离，复核后本地合并。可用已完成的 b21f9c1 校准 c16 做 CPU 试跑。该工具独立于本批真卡复测。
- Neon 的三槽改动仅涉及腕表盘色、内缘形状、鞋面主色。主对话发现“其余形状弃权”易误伤圆形和酒桶形，6bb67a9 补齐四形描述，复跑提示与视觉裁决 88 项全过。视觉契约 ad4b5efd3c3c81e33d25276f50c37e3d057a791e3257452495dda248f1860241，bundleDigest 6e13e6258eca2eba92accf2e4b02029b9d6223fb7ba2dbdecbe61938acfe7394。旧包继续用各自 profile.json。
- india 的 /root/attr-dev/m4-3b-7317356/dev-cpu-audit/r2-6bb67a9 是本轮私有工作目录。prepare.py 已核允许集 v2、标签锁、发布、输入、图摘要和实际请求差异。旧 42 个 V 中 16 个请求改变，定向重跑这 16 件，其他 48 件仅作开发对照。留出 63 件已锁定。debug、holdout 两目录均只有 identity.json、profile.json、input.jsonl，均未送模。identity.json 摘要依次为 8d4a9eec388e9ddf58e9809a3045fbf1d5ff2027c48919258260c9256c19c9d6 和 7397201de4528846b945782c97137c9ceacabdc022ebc337e123076e75d6c5c1。复用现有目录，prepare.py 带目录参数会新建目录。
- 本机 11:45、11:47 UTC 的两次前台启动均在分配 v3-a100 时返回 503，未进入 india 录制。11:50 已核 v3-a100、v3-l4-2 均释放，使用率 0.00/hr，两个守护均 inactive，无后台补卡或重试。按需包装器通过模拟，尚待真实成功启停。旧日志在 ~/.local/state/infra-util/tunnels/fleet_keeper.log。

**下一步按顺序执行**

1. 在本机检查上面的目录与版本，确认目标段仍未录制、18200/18201 可用，再前台运行下面的命令。已锁定本轮提示，两段可连续共用一张卡。若已有一段成功，只传剩余段。端点或落库失败先查对应 record.log、record.db、before/after 和已提交响应，按 §3.10 复用证据，避免重复送模。申请 503 时按当前任务退避，主机自动补卡保持关闭。

```bash
rev=6bb67a90b8e4998d467f3049d7dae76de5a7c0aa
runner=/home/ubuntu/.local/state/infra-util/tunnels/attr-m4-direct-6bb67a9.py
COLAB_CLI_ASSIGN_RETRIES=1 COLAB_CLI_RETRY_BACKOFF=30 attr-colab-run -- python3 "$runner" "$rev" r2-6bb67a9 debug holdout
```

2. runner 为 §3.10 的 direct.py 持久副本，SHA-256 926f42e2914dc5c4bf98a6afbd01165140df33bd938cb3f42f2cb8f4badf4b3b。自动取物理卡 UUID、启动时间并直连，调用 gpu-only.sh。任务退出后查 colab-serve status 和 usage 确认释放。随后本机执行下列命令，回放在 india 禁网 CPU 中完成。

```bash
ssh india bash /root/attr-dev/m4-3b-7317356/dev-cpu-audit/r2-6bb67a9/replay.sh debug holdout
```

3. replay.sh 和 metrics-audit.py 已通过语法检查，尚待真实新包验证。按模型事件对账服务端请求、token 和图片摘要，核两种子语义、预测、别名、逻辑组与 A10。查看各段 replay-1931/score.log、audit.json、diagnostic.json 和 debug/replay-1931/comparison.json，按 §3.6 逐格核对并如实写覆盖损失。control-64 仅是旧包脚本自检的符号链接目录，旧 identity 缺 profile_sha 导致自检 KeyError，旧包原件保留。新版 identity 有该字段。留出只作验证，禁止据此反调配置。
4. 开发验证后按设计 §§10–12 和录制手册锁定最终代码，重建正式容量计划。14 段真实录制、双流共享竞争、独占证据、两轮全扫、S1/S2 成本和逐条时延、S3–S5 规模复核仍待做。全扫间隔 43200 秒，单独用 CPU 跑。正式封存 429、193、146 与百件先验签，再由授权侧独立录制，交未参与实现的 Carbon 新会话验收。M4 尚未通过，M5 未开始。遇到规格冲突、超预算或止损按 §1 交用户裁定。

---

### 3.12 M4 预验收全量证据与正式验收索引（2026-12-16 10:50 UTC）

**代码版本与契约摘要**
- 最终引擎代码提交：`c0acd637c683212a3f33446e6287f3f4ebbfb9d1`（`c0acd63`，已展开在 india `/root/attr-dev/m4-code-c0acd637c683212a3f33446e6287f3f4ebbfb9d1` 与 `/root/v4-eval/code-c0acd63`）。
- 十一槽录制提交：`0b0b5572f1582602d4f6b373e0bd319e36bf2342`（`0b0b557`，与 `c0acd63` 的配置、提示词、Schema、请求哈希及抽取/归组语义 100% 等价；`0b0b557..c0acd63` 仅含 `contention.py` 排队计时修正、`Scheduler._scan` 独立 `scan_pages=Semaphore(1)` 防饥饿及 `v4_attempts`/`v4_visual_admission`/`v4_visual_completion`/`v4_jobs`/`v4_lexicon`/`llm_replay` 纯内部 CPU 加速；已在 `/root/attr-runs/m4-sealed-0b0b557/parity_c0acd63/parity.json` 完成 `c0acd63` 对 `0b0b557` 全部四套封存包共 12 轮冷库禁网回放对账，预测逐字节 SHA-256 100% 一致、逻辑组完全等价、`zero_semantic_drift=true`）。
- `v4.2` 十一槽契约：`visual_contract.digest = cae8f9e3b64f9860e274ba9e5635285cc9bce7bf742f6993262324aa39e4a5f6`，`bundleDigest = 93bcf21a6ddca7eb641acafb2a8eb96e488baef9791bec590245125e7ef62f86`，`extractionPolicyDigest = dfa7f91bf3515ea994bc444e7924232fa33aaf8382cbc0b990d95c8994a79109`；`v4.1` 抽取策略摘要 `a6b2e04d…` 与 `domains.json` `71043eb7…` 保持零改动，15 格与 12 格历史冻结 `profile.json` 完全向后兼容。

**在线 Colab GPU 保护红线（验收必读）**
- 主账号 `v3-l4-2`（本机 `127.0.0.1:18040/v1`，NVIDIA L4 `GPU-4afed622-c7f4-e759-58ce-7f5369f363d5`，承载 `tencent/WeMM-Ecom-9B-FP8`）与副账号 `b-l4-4b`（本机 `127.0.0.1:18091/v1`，NVIDIA L4 `GPU-4645b489-e531-9198-65b2-a70ff02efefd`，承载 `Qwen/Qwen3-VL-4B-Instruct-FP8`）按用户 2026-12-16 指令保持在线。**验收全流程均为纯离线/禁网回放与本地/india CPU 复算，严禁关停、重启或释放任何 Colab 会话，严禁触碰 `daily-cpu-highram`。**

**india 正式证据路径**
1. **开发集与独立留出集门禁（G1）**：`/root/attr-dev/m4-3b-7317356/dev-cpu-audit/r4-0b0b557`（含 `hardware.json`、`gate_passed.json`、`debug` 64 件、`holdout` 63 件、Prometheus `before.json`/`after.json` token 精确对账、双种子字节级一致禁网回放，`failed_cells: []`，`hm: 0`）。
2. **封存集录制与纯 CPU 预检（G3 / A1–A12）**：`/root/attr-runs/m4-sealed-0b0b557`（先封存验签 `preseal_audit.json` SHA-256 `4a11bca0d2b20eb3b0395ac59e8e268fbb0929524f9ff4583edd01e491b73f26`，双 L4 硬件记录 `hardware.json`，四套包 `clean429`、`confirm193`、`a12_146`、`cold100` 全程 `0` 失败记录；预检汇总 `/root/attr-runs/m4-sealed-0b0b557/precheck_cpu/summary.json`）：
   - `clean429`：`A1 429/429 (100.00%, HN 0/68)`、`A2 53/53`、`A3 53/53`、`A4 150/152 (98.68%)`、`A5 pass`（4 个门禁格全过，其中活跃视觉格 `腕表.strap_material 17/18 = 94.44%`、`首饰/饰品.gemstone 14/14 = 100%`）、`A6 pass (0)`、`A7 pass (1.52%)`、`A10 pass (0)`、`A11 pass (18/18)`，双种子回放逐字节一致，发布与回滚同水位全量重建逐组等价；
   - `confirm193`：`A1 193/193 (100.00%, HN 0/45)`、`A2 41/41`、`A3 41/41`、`A4 74/74 (100.00%)`、`A6 pass (0)`、`A7 pass (4.00%)`、`A10 pass (0)`、`A11 pass (18/18)`，活跃视觉门禁格 `腕表.strap_material 8/8 = 100%`；4 个配置视觉弃权槽（含 `首饰/饰品.color`）核验 `source="image"` 预测均为 `0` 条，`首饰/饰品.color` 格内 7 条纯文本/派生预测 `5/7` 与 M3 正式验收 `/root/attr-accept-m3-r2-MMpCJUPU/sealed-cand/confirm/score_confirm193.json` 逐字节一致（按规格 §7 最新裁定核验）；
   - `a12_146`：`A12 pass`（候选发布精度 `138/142 = 97.18%`，召回 `138/145 = 95.17%`，跨品牌串组 `0`，可比对 `40/21`），`A6/A10` 通过，发布与回滚逐组等价；
   - `cold100`：`scripts/verify_m3_cold.py` 三种顺序 `B/I/P` 独立冷库 `A8 30/30`、`A9 30/30`、`A10 pass`。
3. **容量录制、双流共享竞争与正式成本账（S1 / S2 / S6）**：`/root/attr-dev/m4-capacity-11252b6`（按规格 §7 裁定保守复用 12 槽版 13 段 A100 实录 + 两轮精确 43,200.003 秒间隔纯 CPU `scan`，14 段禁网 `replay` 全部通过）：
   - 全量分层统计 `census_m4_20261216.json`（SHA-256 `a9695886…`，只读 MySQL 四源共 `609,049` 条、14 层）；
   - 外网图床双流慢图实测 `external-image-cdn.jsonl` + `external-evidence.json`（160 次并发 HTTPS 取图，峰值 2.634s，慢图 50 张，0 次 429）；
   - 真实调度器双流竞争与只读 MySQL 并发核漏实测 `shared-contention.json`（代码 `e7f6957`，SHA-256 `2f5aa12ed8eda1d93ac49f66564f54b10fb3c77200fcfc63ba30beaa47e3be45`，510 有效样本，`shared_uplift = 1.041382`，`scan_contention_factor = 1.541947`，`observed_peak_blocks = 4`，`observed_peak_writer = 1`，四项覆盖全真，禁网 `--recompute` 零报错零缺口）；
   - 日历 `calendar.json`（SHA-256 `23200c0c75c71311a8284cfbedbe82309c90fadc3b3a83c8bc404700ffe7e9a3`）与正式账单 `cost.json`（SHA-256 `c6a4810cbd53dbd20c74f22cc132fdc55c73ca87b101bcb1abbf7e6dce02819f`）：`dual_pair_evidence_audit.verified = true`（`errors = []`），单 A100 `S1 = 683,194.51s`（超 7 天约 21.8 小时），**`2A100+2L4` `spec.S1 = 474,213.94s`（5.49 天 ≤ 7 天，正向余量 `+130,586.06s = +36.27 小时`）**，**`2A100+2L4` `spec.S2 = 2,873.53s`（47.9 分钟 ≤ 24 小时，余量 `+83,526.47s`）**，仅剩 M3 已批留待 M5 正式回填前实测的真实跨物理卡换卡空窗缺口及 2 条已耗尽两轮重做上限转人工的存量记录。
4. **独享规模基准（S3 / S4 / S5）**：`/root/attr-dev/m4-scale-c0acd63`（代码 `c0acd63`，汇总 `summary.json`）：
   - `S3`（`s3.json`）：10k/50k/100k/200k 四档 × 四类负载共 320 个满块，峰值 `64.582 ms <= 200 ms`，`0` 超线；
   - `S5`（`s5.json`）：201,280 组真实 FastAPI 15 个场景，`0` 超线（浏览筛选峰值 `<= 50 ms`，全库关键词搜索 `<= 200 ms`）；
   - `S4`（`no-images/` 与 `images/`）：两轮各 100,000 条（3,125 块）100% 成功，归组 + 账本逐块 CPU 精确求和 `207.669s` / `218.915s`、单块峰值 `152.436 ms` / `169.722 ms`（合计 6,250 块 `0` 块超 200 ms），独立 `A10` 均 `pass`（106,084 / 100,178 组零偏差），全流程单核进程 CPU 为禁图 `974.214s`、带图 `1,429.036s`（`V = 53,829`，`applied = 57,413`），已按规格 §7 最新用户裁定确认。
5. **M4 跨家族正式独立验收结论（已通过，阻断项 0）**：
   - 子任务线程：`[M4 正式独立验收 · 全量脚本化复算与隔离审计（Astra xhigh）](t3-thread://v2/f3ce4067-0748-4161-bdab-8cbed9ba50c5/thread:delegated-task:command%3Amcp%3Afe2ea9ca-d4c8-4e4b-ac2b-e790c7e180af%3Adelegate-task%3A5c5d2ea2-69e6-4b4c-83a4-b1a43fbe8421)`（验收快照 `3647eb5`，引擎 `c0acd63`）。
   - 正式报告：本机 `/tmp/attr-m4-accept.S2P1oPFi/report.md` 与 india `/root/attr-accept-m4-20261216.Ta9Q4LGP/report.md`（权限均为 `0700`，逐字节一致，SHA-256 `2b3f9413d45ca6e70c343f21ad431935b46ad828585b2885980f77a71924519b`）。
   - 核验覆盖：A1–A12（含分步扩展 A11 26/26 与 4 个弃权槽相对 M3 共 489 槽零差异）、S1–S6（含 S2 逐条 `P+F+T = 46,851.529s <= 86,400s` 及破坏双组证据自动退回串行负向校验）、发布与回滚 6/6 全量重建等价、§5 六条硬约束与防过拟合 diff 审计、20 组封存交集全 0、历史 15/12 槽回放兼容、后端 638 项 + 评分器 46 项 + 前端类型/构建 + M2.5 E2E 22 项全部通过。两项非阻断观察（`clean429` A5 `hallucinated_on_missing=2` 已计入精度分母；`S4` 逐块求和精确值 `207.669 / 218.915s`）已记入 §5 待办。

### 3.13 M5 上线准备第 1、2 项本地实现与待独立验收索引（2026-12-16 13:20 UTC）

1. **执行顺序与单账号裁定（见 `docs/attr-spec.md` §7 末条）**：
   - 严格按 **`1 + 2 → 4 → 3`** 推进：两台历史 L4 已自动回收归零，步骤 3 前**不申请任何 Colab GPU**；第 1、2 项未通过独立验收且未经用户确认前，**严禁 `git push` 或改动线上 `india`**。
   - `india` 现有 `/etc/nginx/site-auth/product-hub.htpasswd` 为单一账号 `admin`；用户明确裁定线上沿用单一登录账号 `admin`（`PRODUCT_HUB_REVIEWERS=admin`、`PRODUCT_HUB_RELEASERS=admin`、`PRODUCT_HUB_AI_OPERATORS=""`）。
2. **事项 1（`deploy` 仓库，Neon 实现，已合入本地 `t3/8f0dd596` `c8d99c2607405ebaa1bf9d2252058c47fea52845`）**：
   - `src/deploy_tool/templates.py`：落实 `attr-m25-design.md` §4.2 的 5 个 `location` × 12 个请求头全量显式覆盖矩阵（防客户端请求头走私）、CF 回退客户端 IP `map`、单文件字符类可选包含 `/etc/nginx/site-auth/product-hub.proxy-secret[.]conf`（`0600` 密钥片段）及 `validate_nginx_config` 逐 `location` 12 头静态强制校验。
   - `src/deploy_tool/{config.py,cli.py,deployer.py}` 与 `ops.yaml`：新增 `--auth-mode`（`ops.yaml` 发布 `india` 显式设为 `proxy_authenticated` fail-closed，缺 `.htpasswd` 直接拒发）、`reviewers=admin`、`releasers=admin`、`ai_operators=""`；目标主机本地幂等复用或生成 32 字节（64 位偶长 hex）`PRODUCT_HUB_PROXY_SECRET`，原子 `0600` 写入 `<target_dir>/.env`（保留既有无关变量）与 nginx `0600` 密钥片段（零日志/DeployPlan 泄露）；`clear-auth` 在 `proxy_authenticated` 下默认拒删；本地/远端健康探测与 `status` 自动附带代理密钥与用户头并强制校验无头回环 `/desktop/bootstrap` 返回 HTTP 401，修复远端 `verify_public_https` 开启 Basic Auth 时的 401 判定。`deploy` 全量测试 `90 passed`。
3. **事项 2（`product-hub` 仓库，Neon 实现，已合入本地 `t3/8f0dd596` `4665446abf656c0d67eaa70692934045988c12f8`）**：
   - `backend/review_auth.py` & `backend/server.py`：`ReviewAuth.dispatch` 对全站全部非豁免 HTTP 写请求统一强制四要素 CSRF 校验（`Sec-Fetch-Site`、同源 `Origin`/`Referer`、`ph_csrf_token` 双提交匹配、签名/过期/主体绑定），新增全局 `GET /desktop/csrf-token`；进程内 `mcp_client` 经 `_InternalMcpASGITransport` 注入不可伪造进程内存对象哨兵，保障 `proxy_authenticated` 与 `local_unauthenticated` 下 `/mcp` 读写工具可用并硬拦截 `/desktop/product-intel/review*`（403 `mcp_review_forbidden`）。
   - `mcp-server/product_hub_mcp/client.py` & `scripts/migrate_lxa_to_code_flows.py`：进程外 HTTP 写请求自动获取并缓存 CSRF Cookie/Header，遇 403 自动刷新重试 1 次。
   - `web/src/csrfClient.ts`、`web/src/productIntelApiClient.ts`、`web/src/*`（15 文件）与 `web/orchestrator/src/*`（12 文件）：统一收口到共享 `csrfFetch`（`navigator.locks` 单飞续期、同步读取兼容 `keepalive: true` 与 SSE/二进制流），除 `csrfClient.ts` 外全前端零裸 `fetch(`，并重新构建 `dist-web/`。
   - 自检门禁：后端非 E2E `647 passed`、评分器 `46 passed`、前端 `typecheck + build` 通过、M2.5 一键验收与新增非属性中心 Chromium E2E `23 passed`。
4. **第 1、2 项正式独立验收结论（已通过，阻断项 0）**：
   - 子任务线程：`[M5 第 1、2 项正式独立验收（deploy 代理认证 + Product Hub 全站 CSRF · Carbon）](t3-thread://v2/f3ce4067-0748-4161-bdab-8cbed9ba50c5/thread:delegated-task:command%3Amcp%3Afdb8e083-d88a-4903-9486-5d19532cf58a%3Adelegate-task%3A4e963100-9c01-4f85-bab2-cca788498766)`（快照 `00bd811` / `c8d99c2`）。
   - 正式报告：`/tmp/m5-items12-accept.geNV7vpO/report.md`（权限 `0600`，SHA-256 `72c504ab260c7d4464cfc99f00a3968b7c9f639c63d87d44d018ddea36b97d51`）。
   - 核验覆盖：`product_intel`/`docs/attr-vocab`/`tools/attr_eval` 零字节改动、5×12 矩阵共 60 格逐项核对、OpenAPI 全部 141 个非 MCP 写路由 × 2 路径 = 282 次无令牌请求 100% 403 零篡改、105 个 TS/TSX 文件零违规裸 `fetch`、真实 `/usr/sbin/nginx + uvicorn(proxy_headers=False)` 跨仓库端到端攻防联调（含单账号 `admin` 权限、非属性中心 CSRF、WebSocket 101 升级、匿名 `/mcp` 读写工具及 11 种审核路径穿越拦截、`deploy_tool` 健康检查与无头 401 反测）、`deploy` 90 项 + `product-hub` 647 项 + 评分器 46 项 + 前端 `tsc --noEmit` + 独占 `accept_m25.sh` 23 项及四项测速全部通过。两项非阻断观察（`dist-web/` 被 `.gitignore` 忽略、部署前由 `deploy-tool` 自动执行 `pnpm build`；`ensure_csrf_token` 裸 Router 回退分支仅服务离线单测）已记录。
5. **步骤 4（推送 `main` 与正式部署上线 `india`）已完成，步骤 3（双号零空转 A100 编排）已就位运行**：
   - `deploy`（`c8d99c2`）与 `product-hub`（`5270120`）已推送 `t3/8f0dd596` 并合入推送 `main`；本机 `/opt/deploy` 与 `india:/opt/product-hub` 均已更新，`india` `proxy_authenticated` 模式、公网 HTTPS Basic Auth 401、公网 `/mcp` 200 及 Colab Codex 插件已在线验活。
   - `india` 旧 v3 库已归档至 `/opt/product-hub/data/backups/v3-archive-20261216T144641Z/`；全新干净 `product_intel.db` 已初始化正式 `v4.2` 十一槽全品类方案 `prof_108a2cdad2`（生效发布 `rel_m2_309_cand_v1`，四源绑定全部启用，`engineMode="v4"`）；补测冻结目录为 `india:/root/attr-dev/m5-prebackfill-5270120/`。
   - 本机用户态守护服务 `m5-a100-orchestrator.service`（脚本 `/home/ubuntu/.local/state/infra-util/tunnels/m5_zero_idle_a100_daemon.py`，日志 `m5_orchestrator.log`，状态 `m5_orchestrator_state.json`，补测报告 `m5_step3_report.json`）已启用运行，每 10 分钟双账号轮询 A100 并自动衔接异卡切换、双组并流吞吐实测、60.9 万正式存量回填与完工自动释卡。

---

## 4. 关键路径与工具

**本机**
- 仓库：`/home/ubuntu/.t3/worktrees/agent/t3-8f0dd596-b1940bd2866c9ef8/product-hub`。本地测试用 `.venv/bin/python -m pytest ...`。
- 后端全量：`.venv/bin/python -m pytest tests --ignore=tests/e2e -q`，M3 复验 431 项通过。
- 评分器：`.venv/bin/python -m pytest tools/attr_eval/tests -q`，46 项通过。
- M2.5 一键验收：`bash scripts/accept_m25.sh --browser-executable /home/ubuntu/.cache/ms-playwright/chromium_headless_shell-1248/chrome-headless-shell-linux-arm64/chrome-headless-shell`，22 项通过。

**india**（在本机执行 `ssh india`，以 root 登录）
- Python：`/opt/product-hub/.venv/bin/python`。
- MySQL `product_hub.emitted_records` 只读，约 79.5 万行。用 socket 登录：`mysql -uroot`。
- 新录制用 `/root/attr-dev/allowed_ids_v2.json`，492300 个唯一 ID，文件 SHA-256 d2d991c6c435de5b9dc068426204d0c6e650ba5546904d98d6767c242ee6bf32。比 v1 排除 153 条。v1 仅供原录制离线复核。
- 封存集，只有主对话和验收方能看：
  - `/root/attr-sealed-v3/sealed_r5/`：要剔除 28 条污染记录，清单在 `/root/attr-sealed-v3/adjudication/contamination_m1_feedback.json`；
  - `/root/attr-sealed-v3/confirm_v1/sealed_r3/`：当前生效的确认集版本；
  - `/root/attr-sealed-v3/a12_v1/sealed/`；
  - 排除名单：`/root/attr-sealed-v3/exclusions/eval_record_ids.json`。
  - 历史封存与旧清单重叠的 12 条均已登记在 `/root/attr-sealed/exposed_m3_dev_overlap.PRIVATE.json`，历史对照须排除。用户批准保留原录制，1 条进入原存量段，现行三套与原计划交集为 0。
- 公开词表：`/root/attr-public/v3`（3.0.7，真值按它标注）、`v3.0.8`、`v3.0.9`（当前使用）；俗称清单 `/root/attr-public/drafts/nickname_surfaces_3.0.9.json`。
- M2 评测脚本：`/root/attr-runs/m2_eval.sh`，参数是 `<code_sha> <release_json> <tag>`。
  - 设了 `A6B=/root/attr-runs/m2-baseline-309-<sha>` 时，A6 会与基线发布比对。
  - A12 用 3.0.9 词表打分。
- M2 发布：`/root/attr-dev/m2_r309/`。含 `rel_m2_309_base.<sha>.json`、`rel_m2_309_cand_v1.<sha>.json`，以及审批库 `store/`（profile prof_4b8f5f6c89，批次 dev_allowlist_r2）。
- 规模集：`/root/attr-scale/scale_ids.json`，10 万个 ID。

**子任务派发**（T3 工具）
- 用 T3 的 delegate_task。实现和设计任务把 isolation 设为 worktree，评审和验收设为 shared。
- Neon 主力任务的 target 为 `{"providerInstanceId":"antigravity","model":"gemini-4-neon"}`。
- Carbon 高难度任务的 target 为 `{"providerInstanceId":"antigravity","model":"gemini-4-carbon"}`。
- 仅极难任务使用 `{"providerInstanceId":"codex","model":"eshetang/gpt-6.3-astra","options":{"reasoningEffort":"xhigh"}}`。
- 对方完成后会发通知。合并方法：`git merge --no-ff <对方分支> -m "merge: ..."`。
- 按 delegate_task 返回的 next 处理。子任务完成会自动唤醒主对话。

---

## 5. 待办（不阻塞当前里程碑）

- **M5 步骤 3 自动守护跟进**（步骤 1、2、4 已全部上线完成）：
  - 查看编排守护进度：`systemctl --user status m5-a100-orchestrator.service`、`cat ~/.local/state/infra-util/tunnels/m5_orchestrator_state.json`、`tail -f ~/.local/state/infra-util/tunnels/m5_orchestrator.log`；
  - 异卡切换与 `2×A100` 双组吞吐报告落盘位置：本机 `~/.local/state/infra-util/tunnels/m5_step3_report.json` 与 `india:/root/attr-dev/m5-prebackfill-5270120/m5_step3_report.json`。
- **S3/S4 观察项**　确认轮 CPU 892.638 秒、3125 块中位数 57.368 ms，两个慢块 217.364 / 300.897 ms。用户已接受本次偏差，仅留观察，免于重设计，免列为 M5 阻断。
- **性能尾延迟排查**：
  - M2.5 筛选偶发 441 ms、609 ms、321 ms，上限 300 ms；
  - S5 含已合并组的搜索偶发 616 ms、1179 ms，上限 600 ms；
  - 都出现在和其他测试并跑时，单独复测都通过；怀疑与服务端 GC 停顿有关。
- **M2 留下的边角问题**：
  - 别名标记漂移，只影响性能；
  - 日文片假名旁的短词边界；
  - 修饰词窗口可能误拦相邻的合法系列；
  - A12 集里有意没修的 4 个抽取错误：中英混写的子系列名识别不出、MCM 别名冲突、枕头包款式。
- **词表待办**：首饰的 3 个口径问题——多金属色要不要算「拼色」、主石没写时取哪颗、「银粉色」这类连写色怎么取。
- **M5 正式回填前**实测真实跨物理卡换卡、双组吞吐与重做（假设 5 次换卡，每次空窗加重做预算约 7.255 小时；S6 已实测换址及断点恢复），并跟进 M4 容量存量段 2 条已耗尽两轮重做转人工的欠账（增量人工欠账为 0）。
- **M4 验收观察项（非阻断）**：跟踪 `clean429` 上 A5 的 2 次看图误填（均已计入精度分母）、小样本 `report_only` 视觉格及 `S4` 逐块求和精确值（`207.669 / 218.915s`）。

---

## 6. 经验与坑

- 用 ssh 加 heredoc 跑 Python 时引号经常出错：复杂脚本先在本机 scratchpad 写好，`scp` 到 india 再执行。
- 在 india 上跑长任务要用 `nohup ... < /dev/null &`；要看 Python 当前卡在哪，用 SIGUSR1 打印线程栈，包装脚本是 `/root/attr-dev/m3wrap.py`。
- 新版评测 CLI 已经去掉 `--verify-equivalence`，发布和回滚一律强制校验。演练脚本用的是 `/root/attr-dev/m2_final_<sha>.sh`，里面已经删掉了这个参数。
- A12 必须用 3.0.9 词表打分，评分器要求打分词表与发布一致。clean429 和 confirm193 用 3.0.7 打分。
- 并跑测试时性能项容易出现偶发超线。正式测速要单独跑，不要和别的测试同时跑。
- 已有的记忆文件也可参考，主要是封存字面量、盲测集先封存、模型策略、M2 待办：`/home/ubuntu/.claude/projects/-home-ubuntu--t3-worktrees-agent-t3-8f0dd596-b1940bd2866c9ef8/memory/`。
