# 全品类属性抽取与分组：主对话交接文档

更新时间为 2026-12-15 09:55 UTC。新派任务按 §1 的模型分工执行。M4 当前断点见 §3.6，阶段 2 实录与 3A 写库核验见 §§3.7–3.8。录制前先核 §3.2 的端口更正。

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
- **GPU 与 Colab**：
  - 用户要求「占到 Colab 先不要关机，除非我要求关闭或者被回收」；
  - **永远不碰 `daily-cpu-highram`**；**永远不执行 `colab stop --all`**；
  - 不要为了做测试主动关掉 A100。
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
| **M4 看图补全（A5）** | **阶段 3A 已合入，Neon 实现 3B 中** | 设计快照 1703440，3A 引擎 a6feaf3，计数修复 32fa94f |
| M5 上线 | 未开始 | — |

仓库：`product-hub`。工作树 `/home/ubuntu/.t3/worktrees/agent/t3-8f0dd596-b1940bd2866c9ef8/product-hub`，分支 `t3/8f0dd596`，尚未推送。

---

## 3. M3 结论与 M4 进度

### 3.1 首验记录（复验结果见 §3.4）

- Sol 首验时未通过，随后完成返工与复验。首验 HEAD 38bbe52，引擎 eeead15，首验和用户裁定已记入 79d9680。完整报告在本机 /tmp/attr-m3-accept.Mbb8LuMh/report.md 和 india 的 /root/attr-accept-m3-20261215.8j6BlVKo/report.md，私有明细只留原机。
- A8、A9 实录各 32/32、封存百条各 30/30。A10 零偏差、A11 原注入 18/18、S6、S3、S5、M2 封存回归通过。后端 426、评分器 46、M3 专项 111、M2.5 一键验收 22 项通过。V 完整输入和生成长度留 M4 重测。有基线循环已独立补证。
- S4 正式十万条首轮 CPU 927.069 秒，超过 900 秒。主对话在 india 同清单、相同脚本和导出上单独复测，CPU 868.392 秒，3125 块最高 128.337 ms，A10 独立核对 106114 组零偏差。证据在 /root/attr-dev/s4-diag-01/scale/。保留两轮，交 Sol 在新引擎上单独复验。
- 用户已在原会话第 371 轮确认三项裁定，见 79d9680 的规格 §7 末条。后续从 §3.4 接手。

### 3.2 GPU 与进程

- **端口更正（12 月 15 日）**　india:18000 经本机 18100 的 v3-lb 分流，M3 原账的 A100 独占假设缺少逐请求证据，详见 M3 验收包 §4。历史成本数按原假设保留。M4 性能录制要直连指定物理卡、核请求数和同窗其他流量。
- 07:33:52 UTC，v3-a100 已重新就绪。08:04 核实 A100-SXM4-40GB，GPU-c3b1e282-fa39-9d8f-63ff-988c3f934a97，启动 07:22:23，9B/4B 共用本机 SSH 进程 3947696 的 18000/18001。08:09 临时测试两端均返回指定模型。录制时在本机单独建立 `ssh -o ControlPath=none -o ExitOnForwardFailure=yes -N -R 127.0.0.1:18200:127.0.0.1:18000 -R 127.0.0.1:18201:127.0.0.1:18001 india`，在 india 指定 18200、18201 对应的 /v1 地址，使用前后核物理 ID、启动时间、模型与流量。临时测试连接已结束。

- 录制进程 926135 已暂停退出，提前全扫进程 966578 已正常完成。原临时转发 926127 只供换址实验，补录走实际模型端点。
- v3-a100 原两模型共卡。2026-12-15 04:01 UTC 本机 fleet_keeper 检测到其已降为 CPU，开始自动申请 A100。查看 ~/.local/state/infra-util/tunnels/fleet_keeper.log 与 colab-serve status --json，再在 india 上核 18000、18001 的 /v1/models。经本机 v3-lb 转发，india 监听端口不代表后端卡型。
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

1. 设计 7d6bba7，容量修订 754e848 合入 1703440，Terra 复审通过记录 7652f93。阶段 2 合入 e8a60d5。Astra 的 3A（56b6ca7）已合入 a6feaf3 并完成 §3.8 核验。已派 [M4 阶段 3B · 真实混合负载录制、容量复算与验收工具（Neon）](t3-thread://v2/f3ce4067-0748-4161-bdab-8cbed9ba50c5/thread:delegated-task:command%3Amcp%3A3de599de-a6b8-4178-a162-6385894fb569%3Adelegate-task%3A2cdf6a4d-ad80-4b68-8c17-a8a6bf371be6)，基线 a6feaf3。交付时合并主线的 32fa94f，核查缓存/重复位置与当次真实调用、实际 V 与 T 分步、跨会话未交前缀、全段禁网回放、共享配额反例和缺证判定。按 §12 由主对话做开发标注、真卡录制与冻结，预留 Carbon 新会话独立验收。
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

- **M5 上线前必须做**：
  - india 的 nginx 部署配置：代理共享密钥和身份头，改动在 deploy 仓库的模板里；
  - 用户确定审核者和发布者名单，并开设 AI 独立账号；
  - 属性中心以外模块的 CSRF 防护；
  - 推送决策。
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
- **M5 正式回填前**实测真实跨会话换卡、双组吞吐与重做。S6 已实测换址及断点恢复。

---

## 6. 经验与坑

- 用 ssh 加 heredoc 跑 Python 时引号经常出错：复杂脚本先在本机 scratchpad 写好，`scp` 到 india 再执行。
- 在 india 上跑长任务要用 `nohup ... < /dev/null &`；要看 Python 当前卡在哪，用 SIGUSR1 打印线程栈，包装脚本是 `/root/attr-dev/m3wrap.py`。
- 新版评测 CLI 已经去掉 `--verify-equivalence`，发布和回滚一律强制校验。演练脚本用的是 `/root/attr-dev/m2_final_<sha>.sh`，里面已经删掉了这个参数。
- A12 必须用 3.0.9 词表打分，评分器要求打分词表与发布一致。clean429 和 confirm193 用 3.0.7 打分。
- 并跑测试时性能项容易出现偶发超线。正式测速要单独跑，不要和别的测试同时跑。
- 已有的记忆文件也可参考，主要是封存字面量、盲测集先封存、模型策略、M2 待办：`/home/ubuntu/.claude/projects/-home-ubuntu--t3-worktrees-agent-t3-8f0dd596-b1940bd2866c9ef8/memory/`。
