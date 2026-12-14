# Product Hub M2.5 网页批量审核、概念扩展与发布回滚设计

**设计修订稿（v3），待二次复审与用户确认。** 依据冻结规格 [attr-spec.md](../attr-spec.md)（§§5–7，含 2026-12-14 拍板的 M2.5 验收标准与 M2.5 方案评审后的三项用户裁定）与已通过验收的 M2 方案 [attr-m2-design.md](attr-m2-design.md)（§§3、6、8）。代码基线：`product-hub` 分支 `t3/attr-m25-second-design-revision`，基于 `0db542b`（v1 `5fa574c` 与 v2 `0db542b` 经跨模型家族评审 GPT-6.1 Terra 复审后，等价校验已判解决，本轮针对剩余 6 项阻断与 3 项非阻断建议做简单优先的第二次修订）；公开词表基线 `docs/attr-vocab/v3.0.9/`，M2 正式发布基线 `rel_m2_309_base`（`a1f09d6a…`）与 `rel_m2_309_cand_v1`（`9198399f…`）。

---

## 修订记录

### 第二轮修订（v2 `0db542b` → v3）

本轮坚持**简单优先**原则（能用一套机制闭合的不叠多套），逐条落实复审剩余 **6 项阻断** 与 **3 项非阻断建议**（第 1 轮阻断 3「强制等价校验」已判解决，完整保留）：

| 来源编号 | 复审阻断 / 建议摘要 | 修改章节与核心改动 |
|---|---|---|
| **二审阻断 1** | AI 审批限制可被自报身份绕过（本机默认人工、CLI 自报类型） | **§4.1、§5.2(5)–(6)、§8.3(T1)、§9.1**：收紧为单一权威规则——**仅携带有效 CSRF 会话的浏览器页面会话**（认证模式下且为非 AI 已认证用户）判为 `human`；CLI、Python 脚本、不带页面会话的 API 调用及认证模式 AI 账号一律按 `ai` 处理（受三类候选 403 硬拦截 + 批过标「待人抽查」+ 禁调抽查确认）；彻底删除 HTTP `operatorType` 与 CLI `--operator-type` 提权参数；认证模式身份未知一律 401 拒写；如实写明 `local_unauthenticated` 模式的安全边界，不宣称杜绝同机高权限进程主动绕过。 |
| **二审阻断 2** | Uvicorn 默认 `proxy_headers` 会被 nginx 转发的外部 IP 改写 peer；CSRF 未校验 subject；缺少真实反代链路测试 | **§4.2、§4.4、§5.3、§8.3(T2)、§9.2**：在 `backend/server.py` 显式传 `proxy_headers=False, forwarded_allow_ips=""` 禁用 Uvicorn 代理头改写，以**真实 TCP peer 回环 + `X-Product-Hub-Proxy-Secret`** 作为唯一代理信任依据；完整列出 nginx 5 个 `location` 需覆盖的全部身份头与转发头，并将 `deploy` 仓模板改动列为 **M5 上线改动项**（M2.5 不改 `deploy`）；CSRF 校验补齐 `subject_hash == sha256(current_authoritative_subject)`（不匹配返回 403 `csrf_subject_mismatch`）；T2 测试改为在真实本地 `nginx → Uvicorn` 链路上运行。 |
| **二审阻断 3** | 全写口统一 CSRF 会导致现有 `ProductIntelView.tsx`、`ModelServiceSettingsPanel.tsx` 写操作失效 | **§2.1、§4.4、§8.4(场景 11)、§10(Step 4)**：抽取单一共享前端封装 `web/src/productIntelApiClient.ts`（负责读取/自动获取/续期 `ph_csrf_token` Cookie、附带 `X-Product-Hub-CSRF` 与 `X-Requested-With`、403 令牌失效自动续期重试 1 次），统一替换 `ProductIntelView.tsx` 与 `ModelServiceSettingsPanel.tsx` 既有封装并复用于新审核页；附 `0db542b` 实查检索命令与 30 处既有写调用完整清单；新增现有页面（方案/属性/树节点/组/别名/模型设置及清空 Cookie 自动续期）的真实浏览器 E2E 回归。 |
| **二审阻断 4** | 预览指纹未覆盖全部会改变发布结果的状态 | **§5.2(7)–(8)、§6.2、§8.3(T5)**：删除手写维护的 `items_watermark_seq`，改为单表 `pi_profile_state_seq (profile_id, change_seq)` + SQLite 触发器，在代码实查确认被预览/发布/回滚/方案加载读取的**全部 13 张相关表**（商品、观察、组、别名、组总数、profile 配置、树节点、属性、绑定、发布、候选、新概念、维护/任务表）的 `INSERT/UPDATE/DELETE` 时自动单调递增 `change_seq`（无需逐一改写 `save_item` 等历史写入口）；`previewFingerprint` 直接绑定 `change_seq`；T5 逐类改动全部 9 类状态验证旧指纹均返回 409 `preview_stale`。 |
| **二审阻断 5** | 新概念多值路径校验与账本行为未写清；`withdrawn`/回滚再启用/同名再批与唯一约束冲突；`.concepts` 清单行数与口径不准 | **§3.1–§3.4、§6.3、§8.3(T4)**：① 多值属性 `atom_values` 与 OOV 共用统一规则命中辅助函数，逐原子执行品牌域、品类、字段、保护规则校验，明确原值（`rawValue`/`_m1OriginalSlot`）保留与账本去重计账规则，补正反例测试；② 收简为 3 态状态机（`staged`/`active`/`withdrawn`，删未用 `retired`），将 `pi_v4_profile_concepts` 唯一约束改为**部分唯一索引** `WHERE status IN ('staged', 'active')`，写清 `withdrawn`、回滚后再启用、以及后续再批同名概念复用确定性 `concept_id` 的完整状态转换与幂等规则；③ 在 `0db542b` 重跑检索命令，修正为实测 **128 行**（`product_intel/` 66 行、`tools/attr_eval/` 62 行），只陈述核对过的范围，删除「无遗漏」绝对断言。 |
| **二审阻断 6** | 大批量预览的「95% 置信 ±1.4%」无统计依据 | **§2.2(6)、§5.2(7)、§8.3(T5)、§9.1**：彻底删除「95% 置信、误差 ±1.4%」等统计误差承诺；按开发数据与 M5 60 万全量规模定量估算精确扫描/试算耗时，确立**精确优先**（≤ 20,000 件全量精确）；仅超 20,000 件切入**可复现无放回随机抽样**（`random.Random(seed).sample`），页面明示为估算、展示精确上界/样本实测结果与不保证误差上限的局限，且估算模式下新增概念的额外命中数与样例同样显式标为估算。 |
| **非阻断：截图** | 8 张截图将互斥弹层与失败状态硬塞进同一文件 | **§2.1、§8.6**：改为 **12 张无互斥真实渲染截图**，概念选择器、新建概念、保护拦截、精确预览、估算预览、校验失败+维护态、历史回滚各独立成图，明确「按互斥状态独立覆盖，不以文件数替代状态覆盖」。 |
| **非阻断：审批阻力** | 人工审批已裁定可直接决定，去掉多余阻力 | **§2.2(3)–(6)、§3.1、§3.5、§5.2(5)–(8)、§6.3**：删除 `lowFrequencyOverride`（低频显式覆盖）；普通审批/抽查/发布/回滚的理由改为**选填**；仅「批准并新建概念」要求理由**必填且不设字数下限**；保护规则与完整留痕原样保留。 |
| **非阻断：缓存改造** | 缩小缓存改造范围，不要整体改词表 18 个缓存 | **§7.2、§8.3(T6)、§8.7**：保留 `V4PublicLexicon` 内 17 个只增不删、存储不可变值的惰性字典零改动；仅加固实际跨请求共享且存在 `.clear()` / 并发重建风险的 3 处对象（`V4PublicLexicon._norm_cache` 改 `lru_cache(32768)`、`_LEXICON_CACHE` 与 `_TARGET_INDEX_CACHE` 加 `RLock`+有界 LRU、以及新增的 `ProductIntelService` 编译缓存），并明确 M2 回归（单测 + 三套封存集 + S3–S5）验证路径。 |

### 第一轮修订摘要（v1 `5fa574c` → v2 `0db542b`）

| 来源编号 | 核心修订内容（本轮延续） |
|---|---|
| **裁定 1–3** | 确立人工 vs AI 审批分工与「待人抽查」；商品图浏览器直连无 Referer + 坏图占位不加后端代理并写实风险；区分 `proxy_authenticated` 与 `local_unauthenticated` 两种启动模式与「本机未认证」留痕。 |
| **一审阻断 3** | 所有生产 HTTP/CLI 发布与回滚入口强制执行全量重建等价校验且不可关闭（`extra="forbid"` 拒绝 `verifyEquivalence`），校验通过前绝不切版本、不绑候选、不激活概念、不释维护锁；补 5 类测试（二审已判解决）。 |
| **一审阻断 4–7 & 非阻断** | 补齐新概念 6 条路径、从 `concepts.json` 只读 `retired_concepts` 建退役索引、收窄伴生规则品类/字段边界、修正封存评测边界表述、加入候选 `row_version` 乐观锁与 `candidateTransitions` 留痕、删去拼音/共现/灯箱/键盘状态机/双层懒加载、去黑话文案、明确开发脱敏副本边界与可复现性能协议（`pytest_addoption` 零新依赖）及逐套 A6/A7/A10/A12 + S5 两档回归。 |

---

## 1. 目标、边界与实测基线

### 1.1 目标与硬约束遵守

M2.5 在 M2 纯 CPU 归组、账本、离线复核队列和原地差额重算基础上，交付**网页批量审核与发布工作台**，实现图文并排审看、人工与 AI 分工治理、批量决策、受控新建方案级概念、一致性预览发布、后台进度追踪与强制等价校验回滚闭环，并全程采用**全自动浏览器端到端、性能与真实渲染截图验收**（不安排用户实操）。

| 约束来源 | M2.5 遵守方式 |
|---|---|
| 规格 §5.1–§5.2（固定 9B+4B、不用 Embedding、不加新运行时组件/服务） | 纯 CPU + SQLite + 现有 FastAPI + 现有 React 19/Arco/Tailwind 前端；不引入新模型、不用 Embedding、不新增代理服务/缓存进程/消息队列。 |
| 规格 §5.3（引擎零品类/品牌/材质硬编码） | 队列分节、概念过滤、保护规则、R6.5 与新建概念校验全部由公开词表、方案属性契约与发布快照驱动。 |
| 规格 §6 & §7（核心公开词表只读、不改 M2 指标口径） | `docs/attr-vocab/` 与 `docs/attr-spec.md` 绝对只读；新建概念严格限定为方案级（`profile_id` 作用域）且随发布快照版本化；空 `profileConcepts` 时旧发布摘要逐字节不变；固定旧发布上的 A6/A7/A10/A12 与 S3–S5 零退化。 |
| 隔离与仓库边界 | 自动化测试仅使用纯合成虚构夹具或受控本地开发脱敏副本，严禁触碰 `/root/attr-sealed*/`、`/root/attr-runs/`、`/root/v4-eval/`、`/root/attr-accept-m2/`、`/root/attr-scale/`；M2.5 不修改 `deploy` 仓库（线上 nginx/env 模板联动列为 M5 上线改动项）。 |

### 1.2 开发库实测基线（设计估算依据）

实查开发库批次 `dev_allowlist_r2`（此前只读查询统计）：

| 观测维度 | 实测基线 | 对 M2.5 设计的关键影响 |
|---|---|---|
| 候选规模 | 共 **2,111** 条候选（13 个属性，`series` 占 1,368 条，100 个不同 `brand_scope` 值含 743 条空域） | 精确匹配 2,000 候选规模的速度硬指标测试口径。 |
| 六分节分布 | 一致批准 307、一致驳回 491、分歧 253、跨品牌易混/同品牌多去向 0、预筛排除 1,007、弃权 53 | 物化索引列 `queue_section` 将 6 分节统计从全表解析 JSON（~11.35 ms）压至 < 1 ms。 |
| 代表样本与响应体量 | 100% 候选含 5 条代表样本；`representative_samples_json` 均值 **3,533 B**（最大 4,453 B） | 列表查询新增 `includeSamples=false` 瘦身模式（默认 `true` 保 M2 兼容），首屏 50 行响应体压至 ~38 KB；行展开按主键单查（SQLite 0.03–0.49 ms）。 |
| 外部图片分布（历史单次抽查） | 10,540 条 `imageRefs` 分布于 8 个外部 HTTPS 图床域名（前三大为 `oss.leixiaoan.com`、`imgs.eshetang.com`、`productimg.xbiao.com`）。单次探测时 `oss.leixiaoan.com` 带来源页 `Referer` 会返回 403，不带 `Referer` 可正常返回 | 前端图片必须带 `referrerPolicy="no-referrer"` 与原生 `loading="lazy"`；**此单次探测不代表长期稳定可用**，真实图床存在可见审核人 IP、随时限流、变更防盗链或失效风险，必须提供失败占位降级（见 §2.3）。 |
| 编译期词表加载耗时 | 公开词表 3.0.9 `concepts.json` 体积 11.0 MB（9,199 概念），现有 HTTP 路由每次决策都重读磁盘并重新编译，单次消耗 ~1–2 秒 | 仅对实际多请求共享且有并发风险的 3 处缓存对象做轻量并发加固（§7.2），把冷编译与热查询分离，并在性能测试中如实计入冷启动编译耗时。 |

---

## 2. 页面信息架构、交互流程与精简边界

### 2.1 入口定位、前端模块边界与两轮精简清单

在现有 `web/src/ProductIntelView.tsx`（「属性中心」页签）子标签栏新增第 5 个子标签 **`review`（批量审核与发布）**，复用既有设计令牌（`desktop.css` 的浅/深主题语义变量）与通用组件（`StudioButton`、`StudioSelect`、`StudioPagination`、`OperationNotice`），模块拆分如下：

- **`web/src/productIntelApiClient.ts`（新增统一共享请求封装）**：面向全部产品情报前端页面（`ProductIntelView.tsx`、`ModelServiceSettingsPanel.tsx` 与新审核页 `productIntelReviewApi.ts`），统一处理前缀、CSRF 令牌获取/续期/附加与 403 令牌失效单次自动续期重试（详见 §4.4）；
- `web/src/productIntelReviewTypes.ts`：请求/响应类型、6 分节枚举、审批状态与「待人抽查」类型、结构化拦截与并发冲突类型、异步四态类型；
- `web/src/productIntelReviewApi.ts`：基于 `productIntelApiClient.ts` 的审核域强类型封装、`AbortController` 取消与客户端幂等键生成；
- `web/src/ProductIntelReviewView.tsx`：主容器（维护态横幅、版本与发布栏、6 分节标签、筛选与排序条、表格与分页、跨页勾选状态、吸底批量操作栏）；
- `web/src/ProductIntelReviewRowDetail.tsx`：行展开 3–5 条代表商品图文并排视图、两票对比卡片、原生懒加载图片与失败占位重试；
- `web/src/ProductIntelReviewModals.tsx`：概念选择器弹层、批准并新建概念表单、发布/回滚影响预览与后台进度弹窗、历史版本与回滚弹窗（全部通过 React `createPortal(..., document.body)` 挂载）。

**两轮精简清单（保留全部验收必需能力，删去低性价比复杂度与多余阻力）**：

| 删减 / 简化项 | 轮次 | 替代能力与理由 |
|---|---|---|
| 概念选择器拼音搜索 | v2 删除 | 仅保留中/英文标准名与已有别名的 R9.1 归一化及子串搜索。 |
| 概念选择器同商品共现推荐打分 | v2 删除 | 仅置顶候选自身的建议目标（若有）+ 简单精确/前缀/子串字典序排序。 |
| 图片大图灯箱（Lightbox Portal） | v2 删除 | 展开卡片以固定 1:1 比例展示主图，原图用原生 `<a target="_blank" rel="noopener noreferrer">原图</a>`。 |
| 复杂表格键盘导航状态机 | v2 删除 | 保留浏览器原生表单 Tab 聚焦与弹层 `Esc` 关闭。 |
| 图片双层懒加载与慢加载计时器 | v2 删除 | 简化为「行未展开不拉样本 + 原生 `<img loading="lazy" decoding="async" referrerPolicy="no-referrer" />` + 固定比例占位 + 坏图占位重试」。 |
| 客户端/CLI `operatorType` 自报参数 | **v3 删除** | 改为由服务端按「有效 CSRF 浏览器会话 + 非 AI 认证身份」单一规则权威判定，根除自报提权面。 |
| 手动维护 `pi_profiles.items_watermark_seq` | **v3 删除** | 改为单表 `pi_profile_state_seq` + SQLite 触发器自动递增，覆盖全部 13 张相关表且零改动历史写入口。 |
| 「低频显式覆盖（`lowFrequencyOverride`）」与新建理由「至少 8 字」下限；普通审批/发布理由强制必填 | **v3 删除 / 放宽** | 落实人工直接决定：去掉低频额外勾选；仅新建概念理由必填（非空即可，不设字数下限）；普通审批/抽查/发布/回滚理由选填；保护规则与留痕完整保留。 |
| 词表 18 个内部缓存整体加锁改造 | **v3 缩小范围** | 17 个只增不删、存储不可变值的惰性字典保持零改动；仅加固确有 `.clear()` / 并发重建风险的 3 类共享缓存。 |
| 预览「95% 置信、误差 ±1.4%」统计承诺 | **v3 删除** | 改为精确优先（≤ 20,000 全量精确）+ 超阈值可复现随机抽样，诚实展示精确上界、样本实测与局限。 |
| `pi_v4_profile_concepts` 未使用的 `retired` 状态 | **v3 删除** | 收敛为 3 态（`staged`/`active`/`withdrawn`）+ 部分唯一索引，状态机更简洁无死锁。 |
| 强行压缩互斥状态到 8 张截图 | **v3 修正** | 拆分为 **12 张无互斥真实渲染截图**，确保每个弹层与失败状态都被真实独立截到。 |

### 2.2 核心视图线框（ASCII 草图，去除实现术语）

> 文案约定：面向用户的界面标签、按钮与提示一律使用业务中文，不出现 `profile`、`OOV`、任务 ID（`pijob_xxx`）、`drift`、`group_meta_mismatch` 等实现术语；技术编号仅收在默认折叠的「技术详情」区内供排查。

#### (1) 待审队列主视图（宽视口 1440px）

```text
+---------------------------------------------------------------------------------------------------+
| 属性中心   [当前方案: 全品类属性抽取与分组 ▼]   [生效版本: rel_m2_309_cand_v1]   当前审核人: alice |
|            (本机无认证模式此处显示徽章: [当前审核人: 本机未认证])                                    |
|---------------------------------------------------------------------------------------------------|
| [方案与字段]  [属性组与别名]  [*批量审核与发布 (53)*]  [新属性发现]  [试跑与批跑]                  |
+---------------------------------------------------------------------------------------------------+
| 版本与发布                                                                                         |
|  生效版本 rel_m2_309_cand_v1（词表 3.0.9）· 待发布 12 条（含新建概念 1 个 · 待人抽查 4 条）         |
|                                         [历史版本与回滚]   [刷新]   [预览并发布 (12)]              |
+---------------------------------------------------------------------------------------------------+
| 分节: [全部 2111] [一致批准 307] [一致驳回 491] [分歧 253] [跨品牌/多去向 0] [预筛排除 1007] [*弃权 53*] |
+---------------------------------------------------------------------------------------------------+
| [批次: 全部 ▼] [状态: 待审 ▼] [属性: 全部 ▼] [品牌: 全部 ▼] [抽查: 全部/待人抽查(4) ▼]              |
| [搜索写法或建议目标...            ] [排序: 商品数高→低 ▼] [更多筛选(票型/商品数) ▾]      [重置]     |
+---------------------------------------------------------------------------------------------------+
| [☐] | 展开 | 写法               | 品牌    | 属性     | 商品数 | 两票结论           | 建议目标     | 状态       |
|-----+------+--------------------+---------+----------+--------+--------------------+--------------+------------|
| [☑] |  ▸   | 绿水鬼             | 劳力士  | 系列     |    128 | 9B: 潜航者型       | 潜航者型     | 待人抽查   |
|     |      |                    |         |          |        | 4B: 潜航者型       |              | (AI 已批)  |
|-----+------+--------------------+---------+----------+--------+--------------------+--------------+------------|
| [☑] |  ▾   | PVD(物理气化沉积)..| 通用    | 表壳材质 |     88 | 9B: 弃权           | 精钢镀金     | 待审       |
|     |      |                    |         |          |        | 4B: 驳回           | [⚠ 规则提醒] |            |
|-----+------+--------------------+---------+----------+--------+--------------------+--------------+------------|
|     |  ▼ 展开面板（见草图 2）                                                                      |
+---------------------------------------------------------------------------------------------------+
| 第 1 / 2 页 · 共 53 条   [每页 50 条 ▼]                              [上一页] 1 2 [下一页] [跳页]  |
+---------------------------------------------------------------------------------------------------+
```

窄视口（768px / 390px）适配规则：
- 版本与发布栏折为两行（版本状态在上，操作按钮组在下）；
- 6 个分节标签转为横向单行可滚动胶囊带（`overflow-x: auto`）；
- `< 900px` 表格转为紧凑卡片式列表行，保留勾选、写法、品牌、属性、商品数、两票结论、建议目标、状态徽章与展开按钮，绝不出现整页横向滚动溢出。

#### (2) 行展开视图：3–5 条代表商品图文并排 + 两票详情

```text
+---------------------------------------------------------------------------------------------------+
| ▼ 候选详情：PVD(物理气化沉积)涂层   属性：表壳材质   品牌：通用   来源：词表外新词                   |
|   （仅当属于限文本属性时右上角显示单行淡色标签：仅文字可据，图片仅供核对实物）                        |
|---------------------------------------------------------------------------------------------------|
| 两票结论：                                                                                         |
| +---------------------------------------------+ +-----------------------------------------------+ |
| | 9B 模型：弃权                               | | 4B 模型：驳回                                 | |
| | 理由：仅写 PVD 涂层，未指明基底金属材质     | | 理由：PVD 为表面处理工艺，非完整表壳材质规格  | |
| | 原文依据："PVD(物理气化沉积)涂层"           | | 原文依据："PVD(物理气化沉积)涂层"             | |
| +---------------------------------------------+ +-----------------------------------------------+ |
|---------------------------------------------------------------------------------------------------|
| 代表商品（5 条）：                                                                                 |
| +-----------------+ +-----------------+ +-----------------+ +-----------------+ +---------------+ |
| | +-------------+ | | +-------------+ | | +-------------+ | | +-------------+ | | +-----------+ | |
| | | [ 懒加载图 ] | | | | [ 懒加载图 ] | | | | [ 加载中... ] | | | | [⚠ 无法加载] | | | | [ 懒加载图]| | |
| | |   原图 ↗    | | | |   1/2  ▸    | | | |  占位骨架   | | | | [重试][原图]| | | |   原图 ↗   | | |
| | +-------------+ | | +-------------+ | | +-------------+ | | +-------------+ | | +-----------+ | |
| | 腕表 · 标品库   | | 腕表 · 腕表之家 | | 腕表 · 标品库   | | 腕表 · 市场库   | | 腕表 · 标品库 | |
| | 字段：表壳材质  | | 字段：表壳材质  | | 字段：表壳材质  | | 字段：表壳材质  | | 字段：表壳材质| |
| | 命中：【PVD(物理| | 命中：【PVD(物理| | 命中：【PVD(物理| | 命中：【PVD(物理| | 命中：【PVD...| |
| | 气化沉积)涂层】 | | 气化沉积)涂层】 | | 气化沉积)涂层】 | | 气化沉积)涂层】 | | 标题：MIDO... | |
| | 标题：MIDO美度..| | 标题：TISSOT... | | 标题：HAMILTON..| | 标题：RADO...   | | [展开全文]    | |
| +-----------------+ +-----------------+ +-----------------+ +-----------------+ +---------------+ |
| 快捷操作：[批准] [驳回] [指定概念] [批准并新建概念]   （若为「待人抽查」项增显：[确认抽查通过]）     |
| [▸ 技术详情（候选编号与原始投票记录，默认折叠）]                                                    |
+---------------------------------------------------------------------------------------------------+
```

#### (3) 批量操作栏与保护规则拦截反馈

```text
+---------------------------------------------------------------------------------------------------+
| 已选 42 条（单次上限 500 条） [全选本页] [清空]                                                     |
| 理由（选填）：[ 备注审核理由（选填）...                       ]                                     |
|       [批准 (42)]  [驳回 (42)]  [指定到已有概念...]  [批准并新建概念...]  （选含待人抽查时：[确认抽查]）|
+---------------------------------------------------------------------------------------------------+
  * 人工审核员在页面上对全部 6 个分节均可一键直接批准、驳回、指定概念或新建概念；人工决定不进入「待人抽查」。
  * 仅当所选行全部为「同属性且同品牌作用域」时，「指定到已有概念」和「批准并新建概念」可用；
    跨属性或跨品牌勾选时禁用并提示「需勾选相同属性与品牌作用域的候选」。
  * 勾选超 500 条时前端直接阻断并提示「单次批量最多 500 条」；后端同样硬校验上限 500。

命中保护规则 / 标志花纹禁令 / 版本冲突拦截时展示结构化面板：
+---------------------------------------------------------------------------------------------------+
| ⚠ 有 2 条候选被规则拦截，整批未提交                                                               |
|  1. 「316L精钢」→ 精钢（表壳材质）：含受保护规格「316l」，目标不含该规格，禁止向上合并              |
|  2. 「双C」→ 某系列（系列 / 香奈儿）：品牌标志泛称不作系列                                          |
|                                         [取消勾选这 2 条并重新提交 (40)]     [关闭]                |
+---------------------------------------------------------------------------------------------------+
```

#### (4) 概念选择器弹层（React Portal 挂 `document.body`）

```text
+------------------------------------------------------------------------+
| 指定到已有概念                                                    [✕] |
| 范围锁定：属性 = 系列 · 品牌 = 香奈儿 · 已选 3 条                       |
|------------------------------------------------------------------------|
| [🔍 搜索标准名或已有别名...                                      ]     |
|------------------------------------------------------------------------|
| 建议目标（来自候选建议，若有）：                                        |
|  (●) Classic Flap · 经典口盖包                           [公开词表]    |
|      已有别名：CF、经典翻盖包、2.55复刻                                 |
|------------------------------------------------------------------------|
| 同范围全部概念（共 64 个，已合并等价概念）：                            |
|  ( ) Boy Chanel · 乐高包                                 [公开词表]    |
|  ( ) 19 Bag · 19手袋                                     [公开词表]    |
|  ( ) 某新增系列                                   [方案自定义·待发布]   |
|------------------------------------------------------------------------|
| 审核理由（选填）：[ 备注理由（选填）...                              ] |
|                                                [取消]   [确认指定 (3)] |
+------------------------------------------------------------------------+
```

#### (5) 批准并新建方案级概念表单（React Portal 挂 `document.body`）

```text
+------------------------------------------------------------------------+
| 批准并新建概念                                                    [✕] |
| 仅作用于当前方案，随发布生效并可回滚，不修改公开词表。                   |
|------------------------------------------------------------------------|
| 关联候选（2 条）：「示例别名甲」「示例别名乙」                          |
| 属性（锁定）：         系列                                             |
| 品牌作用域（锁定）：   香奈儿                                           |
| 新概念标准名（必填）： [ 示例独立新系列                              ] |
| 适用商品品类（默认按候选收窄）： [☑ 箱包] [☐ 腕表] [☐ 首饰] ...         |
| 适用文本字段（默认按候选收窄）： 标题、系列名（仅在选定字段生效）        |
|------------------------------------------------------------------------|
| ⚠ 相似概念提醒（同范围发现 2 个字面相近概念，请人工确认非同义/上下位）： |
|   · 已有概念甲                                    [改为指定到此概念]    |
|   · 已有概念乙                                    [改为指定到此概念]    |
|------------------------------------------------------------------------|
| 规则检查：✓ 非标志/花纹词  ✓ 非品牌名  ✓ 无精确重名  ✓ 未命中已退役概念 |
|------------------------------------------------------------------------|
| 新建理由（必填，供审计追溯）：                                          |
| [ 现有词表未收录该品牌独立产品线                                      ] |
|                                            [取消]  [确认批准并新建概念] |
+------------------------------------------------------------------------+
```

#### (6) 发布影响预览、二次确认与后台执行进度（Portal）

```text
Step 1: 只读影响预览
+------------------------------------------------------------------------+
| 发布影响预览                                                      [✕] |
| 当前版本：rel_m2_309_cand_v1  →  将生成新版本                           |
|------------------------------------------------------------------------|
| （仅当精确扫描待重算商品 > 20,000 时顶部显示琥珀色横幅：                  |
|   ⚠ 估算预览：精确扫描命中上界 62,400 件，超出 20,000 件精确试算上限，   |
|     以下变动数、分组变化与新增概念额外命中均基于 5,000 件可复现随机样本  |
|     估算，不提供误差上限保证，低频分组与低频新概念命中可能未落入样本；    |
|     最终精确结果以发布后台全量重算与强制等价校验为准）                    |
| （若待发布中含 AI 批「待人抽查」项，显示单行提示：                       |
|   ℹ 本次待发布含 4 条 AI 批准待人抽查项，建议核对后再发布）              |
|------------------------------------------------------------------------|
| 规则变更：新增 11 条 · 修改 1 条 · 新增方案自定义概念 1 个              |
| 预计影响（精确）：扫描 1,420 件 · 待重算 386 件 · 实际变动 312 件商品   |
|   （估算模式改显：精确上界 62,400 件 · 样本 5,000 件中变动 412 件 ·      |
|     估算约 5,142 件，非精确值）                                         |
| 涉及分组：新增 2 组 · 移除 1 组 · 成员数变化 14 组                      |
|------------------------------------------------------------------------|
| ★ 本次新增方案自定义概念（1 个，请重点核对额外命中范围）：              |
|   · [系列 / 香奈儿] 示例独立新系列（限品类：箱包；限字段：标题、系列名） |
|     关联候选命中：14 件 · 标准名自动规则额外命中：4 件 [查看额外命中样例]|
|     （估算模式标注：[样本估算] 样本内额外命中 2 件 · 估算约 25 件，      |
|       样例仅取自随机样本，可能遗漏低频命中商品）                         |
|------------------------------------------------------------------------|
| 涉及分组变化明细（前 50 组；估算模式仅展示样本计数并标「样本估算」）：   |
|  属性     | 分组名称               | 变化     | 原商品数 | 新商品数 | 差值 |
|  ---------+------------------------+----------+----------+----------+------|
|  系列     | 潜航者型（劳力士）     | 数量变化 |      412 |      540 | +128 |
|  系列     | 示例独立新系列 [自定义]| 新增分组 |        0 |       18 |  +18 |
|  表壳材质 | 示例旧词 [待归组]      | 清空移除 |       12 |        0 |  -12 |
|------------------------------------------------------------------------|
| 发布理由（选填）：[ 备注发布说明（选填）...                           ] |
| [☑] 我已核对影响商品数、涉及分组与新增概念影响范围，发布期间方案只读    |
|                                              [取消]  [确认后台发布]     |
+------------------------------------------------------------------------+

Step 2: 后台执行进度
+------------------------------------------------------------------------+
| 正在后台发布新版本（维护中，当前方案暂停其他修改）                       |
| 阶段 3/6：分块重算分组与计数（10 / 13 块 · 已处理 320 / 386 件商品）    |
| [██████████████████████░░░░░░░░] 78%                                   |
| ① 锁定维护 ✓  ② 扫描范围 ✓  ③ 分块重算 ⟳  ④ 计数核对  ⑤ 等价校验 ⑥ 生效 |
+------------------------------------------------------------------------+

Step 2-Fail: 等价校验未通过（不切换版本，保留维护锁）
+------------------------------------------------------------------------+
| ✕ 等价校验未通过 — 新版本未生效，方案保持只读维护以便排查或恢复          |
| 当前生效版本仍为 rel_m2_309_cand_v1 · 增量重算与全量重建发现 2 处差异    |
|  · 计数核对：通过（无账本偏差）                                         |
|  · 差异 1：系列 / 品牌甲 — 分组信息不一致 [▸ 展开技术详情]              |
|  · 差异 2：系列 / 品牌甲 — 成员商品不一致 [▸ 展开技术详情]              |
|                                  [重试本次发布]  [回滚到上一生效版本]   |
+------------------------------------------------------------------------+
```

#### (7) 历史版本与回滚 + 维护态横幅

```text
历史版本与回滚（Portal）：
+------------------------------------------------------------------------+
| 历史版本与回滚                                                    [✕] |
| 当前生效：rel_20261214_02                                               |
|------------------------------------------------------------------------|
| ● rel_20261214_02   [当前生效]   2026-12-14 14:20   操作人：alice      |
|   词表 3.0.9 · 规则 259 条 · 自定义概念 1 个 · 影响 312 件商品          |
|   理由：批次二终审通过                                                  |
|   [查看规则与概念快照]                                                  |
|------------------------------------------------------------------------|
| ○ rel_m2_309_cand_v1             2026-12-14 06:10   操作人：main_chat  |
|   词表 3.0.9 · 规则 247 条 · 自定义概念 0 个                            |
|   [查看快照]                                        [预览并回滚到此版]  |
+------------------------------------------------------------------------+

维护态持久横幅（跨子标签页头显示）：
+---------------------------------------------------------------------------------------------------+
| ⚠ 当前方案维护中（只读模式）：正在后台发布新版本（分块重算 78%）                 [查看进度]        |
+---------------------------------------------------------------------------------------------------+
  - 维护任务运行中：队列允许只读翻页与展开查看，所有勾选与写操作按钮禁用并提示「维护期间只读」。
  - 维护任务失败（校验未通过或中途中断）：页头切换为红色警告横幅，保持普通写入只读禁用，仅开放「查看详情 / 重试 / 回滚」。
```

### 2.3 外部商品图片加载与风险边界（落实用户裁定 2）

按 2026-12-14 用户裁定，M2.5 采用**浏览器直连外部图床 + 不带来源页信息 + 原生懒加载 + 失败占位降级**，**不新增后端图片代理，不新增服务端图片缓存**。

1. **适用前提与使用边界**：展示的图片均为已采集的商品图，**只供内部审核页面查看，绝不对外公开展示**。
2. **加载与懒加载实现（精简版）**：
   - 行未展开时不请求代表样本，页面 DOM 零图片节点；
   - 行展开后，每条代表商品（3–5 条）仅渲染第 1 张主图（多图提供轻量 `1/N` 切换按钮），固定 `aspect-ratio: 1 / 1` 容器防止布局抖动；
   - 标签属性固定为：`<img src={safeUrl} loading="lazy" decoding="async" referrerPolicy="no-referrer" alt={...} />`；
   - URL 白名单协议仅允许 `https://`、同源测试夹具路径（`/test-fixtures/...`）或单测用 `data:image/`，拒绝 `javascript:` 与非常规协议。
3. **加载失败占位与降级**：
   - 仅保留三态：`loading`（灰底骨架占位）→ `loaded`（正常展示，附原生 `<a target="_blank" rel="noopener noreferrer">原图</a>`）→ `error`（`onError` 触发，显示破图图标 +「图片无法加载」占位 +「重试」按钮重新挂载）；
   - 图片加载慢或失败**绝不阻塞**同卡片的文字片段、字段标签与命中词面高亮展示。
4. **已知风险（写实披露，不做长期可用承诺）**：
   - **审核人 IP 暴露**：浏览器直连会把审核人的公网/出口 IP 直接暴露给第三方图床服务器（当前仅内部审核看图场景接受此风险）；
   - **防盗链策略变更、限流与源图失效**：历史单次探测无 `Referer` 可访问**不构成长期可用保证**——外部图床随时可能启用强 `Referer`/签名校验、对单 IP 限流封禁、证书异常或原商品下架导致 403/404/超时，审核员届时通过占位提示与同卡文字片段继续判断，或按「重试 / 原图」人工确认。

### 2.4 页面通用规范逐条落地

| 规范维度 | M2.5 落地方案 |
|---|---|
| **异步四态分明** | 队列、行展开详情、概念选择器、发布预览、历史版本均由 React state 显式维护 `phase: "idle" \| "loading" \| "ready" \| "error"`。请求未完成前展示加载态/骨架，**绝不提前显示「无结果」**；`ready` 且空集时区分「当前筛选无匹配（含一键重置）」与「当前分节暂无待审候选」；`error` 显示真实原因与「重试」。 |
| **竞态防护** | 队列、展开详情、概念搜索、影响预览每次请求创建独立 `AbortController` 并递增请求代际号 `requestSeqRef.current`；条件变化时先 `abort()` 旧请求，响应返回核对 `seq === requestSeqRef.current && profileId === currentProfileId`，旧响应直接丢弃。仅关键词输入框做 150 ms 防抖，其余筛选/分节/翻页即时触发。 |
| **缓存与强制刷新** | 队列元数据与已展开详情（LRU 100 条）采用 stale-while-revalidate，按 `(profileId, batchId, activeReleaseId)` 分桶建键防串方案；页头提供「刷新」按钮强制绕过缓存；任何决策、抽查、新建概念、发布或回滚成功后立即失效相关缓存。 |
| **轮询与终态刷新分离** | 后台发布/回滚轮询（800 ms）仅管理 `pollTimerRef`；effect cleanup 只停定时器，**绝不中止**终态触发的 `refreshAllAfterJobSettled()` 后续拉取，保证任务结束后版本号、队列与维护态自动更新。 |
| **弹层 Portal 挂载** | 概念选择器、新建概念表单、发布预览与进度弹窗、历史版本弹窗及 Arco 下拉（`getPopupContainer={() => document.body}`）全部挂载到 `document.body`，杜绝容器裁切。 |
| **极简文案与去黑话** | 仅保留操作动作与必要状态，正常态不堆砌原理说明或实现术语（见 §2.2）；仅在命中规则拦截、新增方案概念额外命中、估算预览、待人抽查或维护态时展示单行风险提示。 |

---

## 3. 「批准并新建方案级概念」全路径、状态机与护栏设计

### 3.1 数据模型、版本化与标准名规则边界

核心原则：**公开词表目录（`docs/attr-vocab/`）绝对只读；方案级概念归属单个 `profile_id`，通过不可变发布快照 `pi_v4_release.snapshot_json` 实现版本化、生效与回滚。**

1. **独立命名空间与确定性 ID**：
   - 强制前缀 `pconcept_`：`pconcept_{attr_code}_{brand_slug_or_global}_{sha256_12}`，其中 `sha256_12 = sha256(f"{profile_id}|{attr_code}|{rep_brand_scope}|{norm_canonical_name}")[:12]`。
2. **当前工作登记表 `pi_v4_profile_concepts`（3 态，DDL 见 §6.3）**：
   - 仅保留 3 种状态：`staged`（已关联未发布候选、尚未在当前生效版本启用）、`active`（存在于当前 `active_release_id` 快照中生效）、`withdrawn`（既不在当前生效版本中，也无未发布已批准候选引用；保留审计行，可被回滚或同名再批复用，详见 §3.4）；
   - `staged` 状态仅审核页可见（允许后续同域候选指定到该概念），**绝不影响在线分组、账本和商品**。
3. **版本化冻结进 `pi_v4_release.snapshot_json`**：
   - 发布冻结新版本时，合并「基线快照已有 `profileConcepts`」与「本次纳入已批准候选所引用的 `staged` 概念」（若同一 `conceptId` 在基线与本次 `staged` 中均存在，以本次更新后的定义覆盖），按 `conceptId` 排序写入 `snapshot_json["profileConcepts"]`：
     ```json
     {
       "conceptId": "pconcept_series_brand_a_1a2b3c4d5e6f",
       "attrCode": "series",
       "canonicalName": "示例独立新系列",
       "normalizedCanonicalName": "示例独立新系列",
       "brandScope": "brand_a",
       "applicableCategories": ["箱包"],
       "allowedFields": ["title", "series_name"],
       "granularity": "entity",
       "provenance": "review_ui:pijob_xxx",
       "sourceCandidateIds": ["cand_001", "cand_002"],
       "createdOperator": "alice",
       "createdOperatorType": "human",
       "createdReason": "现有词表未收录该品牌独立产品线",
       "createdAt": "2026-12-14T10:00:00Z"
     }
     ```
   - **旧发布摘要零漂移铁律**：`compile_m2_release` 构造 `canonical_snapshot` 时，**仅当 `profileConcepts` 非空时才输出 `"profileConcepts"` 键**。不含方案级概念的 M2 既有发布（`rel_m2_309_base`、`rel_m2_309_cand_v1`）`release_digest` 逐字节不变。
4. **自动伴生规则与声明组的严格边界**：
   - **品类边界 `applicableCategories`**：非空必填（新建表单默认由关联候选的代表样本路由品类推导最小品类集，禁止静默留空通配全 6 品类；人工需扩大时必须在表单显式勾选）；
   - **字段边界 `allowedFields`**：默认由关联候选样本的实际来源字段结合方案字段契约（`derive_candidate_context_scope` / `sourceFieldHints`）收窄为最小合法字段集，禁止无条件放开到无关字段；
   - **品牌边界 `brandScope`**：品牌限定属性（如 `series`）强制绑定单一在役公开品牌 ID；非品牌限定属性若填写了 `brandScope`，则概念与规则均仅在该品牌域生效；
   - **自动伴生 `approvedRule`（同键去重契约）**：`ruleId = f"rule_pconcept_canon_{concept_id}"`、`ruleKind = "official"`、`surface = canonicalName`、`brandScope = brand_scope`、`applicableCategories = concept.applicableCategories`、`allowedFields = concept.allowedFields`；**若新概念的 `(attrCode, aliasScopeKey, normalizedCanonicalName)` 与某条关联候选规则同键，则合并为单条 `ruleKind = "official"` 规则（保留候选溯源），绝不产出重复键触发编译冲突**；仅当标准名不在关联候选词面内时才额外生成伴生规则；
   - **自动伴生 `declaredGroup`**：`targetConceptId = concept_id`、`valueType = "coarse" if granularity == "coarse" else "concept"`（**与 `v4_grouping._build_concept_group_entry` 严格一致**，避免 `group_code` 哈希错位）、`scopeKey = f"brand:{brand_scope}" if brand_scope else ""`。

### 3.2 新概念从编译到归组的 6 条全路径契约（含多值属性逐原子对齐，落实二审阻断 5）

`CompiledM2Release` 新增只读映射 `profile_concepts_by_id: Mapping[str, V4ConceptEntry]` 与统一解析方法：

```python
def resolve_concept(self, concept_id: str | None) -> V4ConceptEntry | None:
    rep = self.resolve_representative_concept_id(concept_id)
    if not rep:
        return None
    ent = self.lexicon.concepts.get(rep)
    if ent is not None:
        return ent
    return self.profile_concepts_by_id.get(rep)
```

以下逐条定义新概念流经的 **6 条核心路径** 的契约与精确改法：

| 路径 | 现存阻断 / 缺口 | 契约与精确改法 |
|---|---|---|
| **1. 发布编译（`v4_m2_release.py`）** | `compile_m2_release` 在 L625（`approvedRules`）、L754（`declaredGroups`）、L872（`brandOnlySurfaces`）直接查 `lex.concepts.get(...)`，会拒绝所有 `pconcept_*` 目标。 | ① 在 Step 3 与 Step 4 之间新增 **Step 3b 编译 `profileConcepts`**：校验 `pconcept_` 前缀、属性白名单、品牌作用域合法（查公开品牌）、无重名/无退役词复活、无 R6.5 违规、非空 `applicableCategories`，构造冻结 `V4ConceptEntry`（`export_global_key=False`、`brand_scopes=(rep_brand,)` 或 `()`、`surfaces=(canonical_name,)`）写入 `profile_concepts_by_id`；② L625、L754、L872 全部改为查 `lex.concepts.get(cid) or profile_concepts_by_id.get(cid)`；③ L754 编译 `declaredGroups` 时校验 `pconcept_*` 的 `valueType` 与 profile 属性粒度、`scopeKey` 与 `brandScope` 严格一致；④ `compile_and_validate_equivalence_table`（L304–375）显式拒绝 `pconcept_` 前缀出现在等价表任一侧。 |
| **2. 规则命中 — 标量与多值全对齐（`v4_grouping.py`）** | 标量/多值共 7 处（L126, L1120, L1359, L1365, L1538, L1583, L1821）直接查 `lex.concepts.get(...)`；多值属性 Case 1 中，未命中词表的 `atom_values` 未回查 `approvedRules`，且 OOV 分支（L1159）未检查 `not brand_conflicted`。 | ① 全部 7 处概念查找统一改为 `m2_release.resolve_concept(...)`；② 标量 Case 4a/4b 通过 `rules_by_key` / `rules_first_char_index` 自动命中新概念标准名规则与候选别名规则；③ **多值属性（Case 1）逐原子统一匹配契约**：抽取共享辅助函数 `_match_approved_rule_for_atom(...)`，供 `atom_values`（`lex.lookup`/`resolve_phrase` 未命中时）与 `oov_by_attr` 共同调用，**逐原子强制执行与标量完全一致的 4 道校验**：<br>• **品牌作用域**：`can_apply_brand_scoped = bool(brand_rep_cid) and not brand_conflicted`；品牌限定属性缺品牌或品牌冲突时直接拒配；先查 `f"brand:{brand_rep_cid}"`（仅当 `can_apply_brand_scoped`），非品牌限定属性再回退无域 `""`；<br>• **品类与字段上下文**：调用 `m2_release.rule_matches_context(rule, category=category, source_field=atom_src_field)`（`atom_values` 优先取原子级 `sourceField`，缺省回退 `slot.get("sourceField") or ""`；当 `rule.allowed_fields` 非空且 `atom_src_field` 为空或不匹配时返回 `False`，与标量严格一致）；<br>• **保护规则守卫**：调用 `_passes_protected_feature_guard(attr_code=code, granularity=gran, raw_surface=atom_raw, target_concept_id=rule.target_concept_id, m2_release=m2_release, extra_res=extra_pf_res)`（支持 `pconcept_*`）；<br>• **原值保留与账本行为**：修改 `attrs_out[code]` 前先将 M1 原始槽深拷贝至 `attrs_out[code]["_m1OriginalSlot"]`（保障 `restore_m1_base_attributes` 回滚无损还原），保留原 `rawValue` 不覆写；命中且 `rule.target_concept_id not in seen_atom_keys` 时，写入 `kept_values.append(rule.target_canonical_name)`、记录 `m2RuleFilledAtoms`，并生成带 `rule_id`/`rule_kind`/`alias_scope_key`/`alias_declared_in_release_id=m2_release.release_id`/`atom_value=atom_raw` 的 `_build_concept_group_entry` 加入 `active_entries`；若同商品多个原子命中同一 `target_concept_id`，通过 `seen_atom_keys` 去重（组 `hit_count` 仅 `+1`、`A10=0`）；**若任一校验不通过**，不应用规则，原 `av` 保留在 `kept_values` 且 `active_entries` 保持对齐占位 `None`，零组/零别名/零观察写入账本。 |
| **3. 保护校验（`v4_grouping.py` + `v4_review_release.py`）** | `v4_grouping.py:126` `_passes_protected_feature_guard` 与 `v4_review_release.py:342` 直接查 `lex.concepts.get(...)`，导致指向 `pconcept_*` 时返回 `None → False`。 | ① `v4_grouping.py:126` 改为 `target_ent = m2_release.resolve_concept(target_concept_id)`；目标为 `pconcept_*` 时，`lex.are_hierarchically_related` 安全返回 `False`，结构化受保护 token 检查（`surf_toks.issubset(target_toks)`）照常严格执行；② `v4_review_release.py:342` 改为先查 `rel.resolve_concept(rep_cid)`，未命中再查 `pi_v4_profile_concepts` 中当前 profile 的 `staged`/`active` 概念并构造临时 `V4ConceptEntry` 复用保护与品牌/属性校验。 |
| **4. 组目录与账本（`v4_ledger.py` + `v4_review_release.py`）** | 零成员声明组、动态组清理与组列表展示需与全量重建逐字段一致。 | ① 发布时 `profileConcepts` 伴生 `declaredGroups` 在 `_reconcile_and_audit_conn`（L1098–1147）落库 `pi_attr_groups`（`target_concept_id = pconcept_*`, `declared_in_release_id = target_release.release_id`），0 成员亦保留并计入 `pi_v4_group_totals`（与全量重建 `seed_declared_groups=True` 一致）；② `GET /groups` 透出 `isProfileConcept: target_concept_id.startswith("pconcept_")`；③ 回滚时清除不再声明的 `pconcept_*` 组 `declared_in_release_id`，自动清理 0-hit 别名与 0-hit 动态组并重算 `pi_v4_group_totals`。 |
| **5. 差额扫描与回滚（`v4_review_release.py`）** | `compute_release_diff` 未比对 `profileConcepts`；`_find_affected_item_keys_conn` 未直接反查已移除/变更的 `pconcept_*` 组。 | ① `compute_release_diff` 对比 `profileConcepts` 产出 `profileConceptsAdded`、`profileConceptsRemoved`、`profileConceptsModified`（按 `canonicalName`、`brandScope`、`applicableCategories`、`allowedFields` 签名）；② `_find_affected_item_keys_conn` 新增 **Path 1d（`fromProfileConceptGroups`）**：对 `profileConceptsRemoved`/`Modified` 通过 `pi_attr_groups.target_concept_id IN (...)` → `pi_attr_aliases` → `pi_item_observations` 反查全部成员；③ 覆盖标准名新增命中、原先无组（`MISSING`）商品、作用域增删改（Path 2b 对历史空品牌行兼容 `(canonical_brand = ? OR canonical_brand IS NULL)`）、零成员声明组与多值属性正反向回滚还原。 |
| **6. 中途失败恢复（`v4_review_release.py` + `service.py`）** | 发布在第 $k$ 个 32 条分块失败或进程重启后，部分商品已写入新 `pconcept_*` 组，但 `active_release_id` 仍为旧版。 | ① 启动初始化检测无活线程的残留 `running` 维护任务并置为 `failed`，保留 `maintenance_job_id`；② 重试发布或回滚接管时，提取中断任务 `toReleaseId` 作为 `interrupted_target_release` 与主 `diff` 合并（含 `profileConceptsRemoved/Modified`）；③ Path 3（`fromInterruptedRecovery`）拉回 `last_success_release_id IN extra_interrupted_release_ids` 的商品叠合 Path 1d；④ 经 32 条分块重算 + `_reconcile_and_audit_conn` + **强制全量重建等价校验**通过后，才原子切换版本、同步 `pi_v4_profile_concepts` 状态并释放维护锁。 |

### 3.3 `.concepts` 访问点检索清单（在 HEAD `0db542b` 重生成并逐点复核，落实二审阻断 5）

- **检索基线与确切命令**（`product-hub` 提交 `0db542b`）：
  ```bash
  git grep -nE '(\.concepts\b|getattr\([^)]*concepts)' product_intel/ backend/ scripts/ tools/
  ```
- **实测总行数**：**128 行**（`product_intel/` **66 行**，`backend/` 0 行，`scripts/` 0 行，`tools/attr_eval/` **62 行**）。另用 `git grep -nE '\[["'\'']concepts["'\'']\]' product_intel/ backend/ scripts/` 核对字典下标写法为 **0 行**。
- **核对范围说明**：下表仅陈述对上述 4 个目录执行上述正则检索命中的 128 处直接访问点的逐点复核结论，**不作「全库绝对无其他间接遗漏」的无法证明承诺**；对于通过其他辅助方法（如直接调用 `lexicon.lookup`）隐式假设公开词表的间接路径，仍以 T4 跨 32 分块正反向与全量重建等价校验作为最终兜底。

| 文件 | 实测行数 | 检出行号（HEAD `0db542b`） | 处置方式 | 原因说明 |
|---|---:|---|---|---|
| `product_intel/v4_m2_release.py` | 3 | L625, L754, L872 | **必须改造** | 改为查 `lex.concepts` + `profile_concepts_by_id`，放行 `approvedRules`/`declaredGroups`/`brandOnlySurfaces` 中的 `pconcept_*`。 |
| `product_intel/v4_m2_release.py` | 4 | L343, L348, L638, L879 | **刻意保持公开词表** | L343/348 为等价表校验（`pconcept_*` 禁入等价表）；L638/879 为公开品牌校验（`brand` 禁新建方案级概念）。 |
| `product_intel/v4_grouping.py` | 7 | L126, L1120, L1359, L1365, L1538, L1583, L1821 | **必须改造** | 全部 7 处改为 `m2_release.resolve_concept(...)`（保护规则守卫、多值属性、标量已有槽、`unverifiable` 冲突消解、跨品牌重判）。 |
| `product_intel/v4_review_release.py` | 1 | L342 | **必须改造** | 决策目标概念解析改为 `rel.resolve_concept(rep_cid)` + 当前 profile 的 `staged`/`active` `pi_v4_profile_concepts`。 |
| `product_intel/v4_review_release.py` | 1 | L622 | **刻意保持公开词表** | 仅用于等价表变更涉及父属性检测（`pconcept_*` 禁入等价表）。 |
| `product_intel/v4_review_vote.py` | 5 | L344, L351, L358, L366, L1331 | **必须改造** | 目标索引（L344–366）缓存键纳入 `profile_concepts_by_id` 并合并已生效方案概念；投票对账（L1331）改为 `m2_release.resolve_concept(agreed_target)`。 |
| `product_intel/v4_review_vote.py` | 2 | L849, L850 | **刻意保持公开词表** | 仅取公开品牌显示名（`brand` 禁新建方案级概念）。 |
| `product_intel/v4_review_miner.py` | 1 | L633 | **必须改造** | 从 `brand_only_surfaces_by_concept` 读取概念品类时改为 `m2_release.resolve_concept(cid)`。 |
| `product_intel/v4_review_miner.py` | 4 | L662, L837, L959, L1631 | **刻意保持公开词表** | L662/837/959 为公开词表跨属性/跨品牌碰撞与 R6.4 泛词检测；L1631 用于判定公开词表命中（已生效规则在前段已过滤）。 |
| `product_intel/v4_lexicon.py` | 21 | L425, L516, L573, L1192, L1199, L1234, L1236, L1245, L1416, L1436, L1477, L1572, L1682, L2065, L2076, L2098, L2207, L2222, L2263, L2619, L2620 | **刻意保持公开词表** | `V4PublicLexicon` 本体，严禁混入方案级概念以保跨方案隔离。 |
| `product_intel/v4_extractor.py` | 14 | L789, L790, L1312, L1313, L2060, L3748, L3758, L3781, L3868, L4124, L4576, L4670, L4762, L4872 | **刻意保持公开词表** | M1 抽取阶段严格钉在公开词表，不依赖方案级概念。 |
| `product_intel/v4_m2_release_builder.py` / `v4_profile.py` / `v4_scale_bench.py` | 3 | 分别 L185、L787、L1216 | **刻意保持公开词表** | 公开词表基础发布构建、初始公开词表组导入、S3 公开概念池。 |
| `tools/attr_eval/*`（`cli.py` 1、`lexicon.py` 41、`normalize.py` 1、`score.py` 1、`tests/test_a6_gating.py` 2、`tests/test_score.py` 16） | **62** | 详见检索输出 | **严禁修改** | 冻结评分器与评测工具，严格只读公开词表与公开等价表。 |
| **合计** | **128** | `product_intel/` 66（17 改 / 49 保持）+ `tools/attr_eval/` 62 | — | 与评审实测 128 行（其中评测工具 62 行）逐行一致。 |

### 3.4 方案级概念状态机、唯一约束与幂等规则（落实二审阻断 5）

为彻底消除 `withdrawn`、回滚后再启用、以及后续再批同名概念时的唯一约束死锁，将 `pi_v4_profile_concepts` 收敛为 **3 态状态机**，并将表上的无条件唯一约束替换为**部分唯一索引**（§6.3）：

```sql
CREATE UNIQUE INDEX IF NOT EXISTS uq_pi_v4_pconcepts_live_name
    ON pi_v4_profile_concepts (profile_id, attr_code, brand_scope, normalized_canonical_name)
    WHERE status IN ('staged', 'active');
```

1. **三态定义**：
   - `staged`：已创建并被至少 1 条未发布已批准候选（`review_status = 'approved' AND decided_release_id IS NULL`）引用，尚未在当前 `active_release_id` 生效；
   - `active`：存在于当前 `active_release_id` 的不可变 `snapshot_json["profileConcepts"]` 中，正在线上生效；
   - `withdrawn`：当前既不在 `active_release_id` 中生效，也无未发布已批准候选引用（从未发布被撤回，或曾发布后因回滚下线）。
2. **完整状态转换表**：

| 当前状态 | 触发事件 | 目标状态 | 精确落库与复用行为 |
|---|---|---|---|
| 不存在（`∅`） | `POST /review/concepts`（新 `idempotencyKey`） | `staged` | 按确定性规则生成 `concept_id`，插入新行（`revision = 1`, `introduced_release_id = NULL`），条件更新关联候选 `target_concept_id = concept_id`，写入 `pi_jobs`。 |
| `staged` | 同 `idempotencyKey` + 同载荷重放 | `staged`（不变） | 查 `pi_jobs (profile_id, 'v4_profile_concept_create', idempotencyKey)` 直接返回 200 `idempotentReplay: true`；同键异载荷返回 409 `idempotency_conflict`。 |
| `staged` / `active` | `POST /review/concepts`（新 `idempotencyKey`、同 `(profile, attr, brand, norm_name)`） | 不变（拒绝） | 命中部分唯一索引 / 查重，返回 **409 `duplicate_concept_exists`**（提示改用「指定到已有概念」）。 |
| `staged` | `POST /review/decisions` 将最后一条引用该概念的未发布候选驳回或改判为其他概念 | `withdrawn` | 同一 `BEGIN IMMEDIATE` 事务内检测 `NOT EXISTS (... review_status='approved' AND decided_release_id IS NULL AND target_concept_id = ?)`，自动更新 `status = 'withdrawn'`（保留审计行）。 |
| `withdrawn` | `POST /review/concepts`（新 `idempotencyKey`、再次批准同名概念） | `staged` | **复用同一个确定性 `concept_id` 行**（避免新旧 `concept_id` 在历史回滚时撞名）：原地更新 `status = 'staged'`、`canonical_name`、`applicable_categories_json`、`allowed_fields_json`、`source_candidate_ids_json`、`created_*` 字段并 `revision = revision + 1`（`introduced_release_id` 若曾发布则保留原值）；在 `pi_jobs` 留痕 `reusedWithdrawnConcept: true` 及完整前后定义。 |
| `staged` | 发布 `R_new` 通过强制等价校验 | `active` | 最终原子提交事务中，将 `R_new` 快照包含的 `profileConcepts` 全部置为 `status = 'active'`、`introduced_release_id = COALESCE(introduced_release_id, R_new)`，元数据同步为 `R_new` 快照定义。 |
| `active` | 回滚到**不含**该概念的历史版本 `R_old`（等价校验通过后） | `withdrawn`（或 `staged`） | 若当前无未发布已批准候选引用该 `concept_id`，置 `status = 'withdrawn'`（已发布候选的 `decided_release_id` 按 M2 约定保持原状不清空）；若仍有未发布已批准候选引用，则降为 `status = 'staged'`。 |
| `withdrawn` / `staged` | 回滚（重新启用）到**包含**该概念的历史版本 `R_hist`（等价校验通过后） | `active` | 因复用确定性 `concept_id`，直接以 `ON CONFLICT(concept_id) DO UPDATE` 将该行（若缺则补建）恢复为 `status = 'active'`，并严格按 `R_hist` 不可变快照同步 `canonical_name`、`applicable_categories_json`、`allowed_fields_json`；零唯一索引冲突！ |

3. **幂等键权威来源**：新建概念幂等性**以 `pi_jobs`（`dataset_name = 'v4_profile_concept_create', rule_id = idempotencyKey`）为唯一权威来源**，而不只查 `pi_v4_profile_concepts` 上的可变列——即使某概念后来经历了 `staged → withdrawn → staged` 多次流转，重放历史 `idempotencyKey`（同载荷）仍稳定返回当年留痕结果（200 `idempotentReplay: true`），同键异载荷一律 409 `idempotency_conflict`。

### 3.5 与等价表、保护规则、R6.5、退役概念名称及护栏边界

1. **核心契约**：
   - **公开等价表**：`compile_and_validate_equivalence_table` 显式拒绝 `pconcept_` 前缀；创建前查重覆盖同属性同品牌域全部公开概念标准名与同义词（含等价折叠成员）。
   - **已退役概念名称（只读来源）**：`V4PublicLexicon.__init__` 从 `docs/attr-vocab/<ver>/concepts.json` 只读顶层字段 `retired_concepts`（含 `concept_id`、`attr`、`original_canonical_name`、`original_surfaces`、`original_synonyms`、`brand_scope`、`rule_id`、`reason`）同步构建只读索引 `self.retired_surface_index`（绝不写入在役 `self.concepts` 或 `_exact_index`，对 M1/M2 在役匹配与旧发布摘要零影响）。新建概念命中即返回 **409 `retired_concept_resurrection_blocked`** 并展示原退役概念与原因。
   - **保护规则**：对 `granularity in ("specific", "composite")` 属性，逐条关联候选检查 `rawSurface` 的受保护 token 必须全部包含在新概念 `canonicalName` 的受保护 token 内（防借新建泛化概念绕过上位塌缩保护）。
   - **R6.5 与品牌作用域**：`attr_code == "series"` 且 `lex.has_r65` 时，对 `canonicalName` 与每条关联候选 `rawSurface` 执行 `lex.is_r65_non_series` + R6.3 品牌名 + R3.2 占位词 + 纯数字/型号检查（422 `r65_non_series_blocked`）；品牌限定属性强制单一在役公开品牌 ID；禁止页面新建 `category`、`brand`、`color` 及全部 10 个开放数值/型号属性概念。
2. **护栏能力边界与精简后的人工把关（落实非阻断：审批阻力）**：
   - **机器硬拦截**：强绑定审核队列（需勾选 ≥ 1 条同属性同品牌域候选发起；**已删除低频显式覆盖开关**）；属性白名单；R9.1 归一化精确重名拦截（公开/等价/`retired_concepts`/同方案 `staged` 与 `active` 概念）；保护规则、R6.5、品牌作用域硬拦截；新建理由**非空必填（不设字数下限）**。
   - **机器拦不住的边界（诚实交由人工把关）**：精确重名检查拦不住语义重复、近义命名、跨语种同义变体或未建父子边的上下位概念；「新建理由」与「相似概念 Top 5 提醒」仅作辅助纠错与审计追溯，不是充分保障；真正防线是人工核对相似提醒 + 发布预览核对额外命中样例 + 完整审计留痕 + 一键回滚。

### 3.6 封存评测边界与独立验证要求

1. **能保证什么（仅限「固定旧发布」可复现）**：`docs/attr-vocab/` 与封存目录绝对只读；冻结快照 `rel_m2_309_base` / `rel_m2_309_cand_v1` 不可篡改且空 `profileConcepts` 时 `release_digest` 逐字节不变；评测脚本显式传入冻结的 `--m2-release`。以上仅保证**固定旧发布**上的封存复跑 100% 可复现。
2. **不能保证什么（含新概念发布须独立验证）**：冻结评分器按 3.0.7 真值 + 3.0.9 公开等价表计分，不把 `pconcept_*` 视为任何公开概念等价体；若新概念切走了原本应落入公开概念的商品，A2/A6/A7/A12 指标必然受影响。因此任何含 `profileConcepts` 的新发布上线前必须单独做离线评估与回归验证。

---

## 4. 审批分工、身份边界、代理信任链、统一 CSRF 与审计留痕

### 4.1 审批分工与不可自报的 `operatorType` 权威判定（落实二审阻断 1）

按 2026-12-14 用户裁定与二审阻断要求，建立**单一权威规则、零自报提权参数**的审批分工机制：

1. **唯一的 `operatorType`（`"human"` / `"ai"`）判定规则**：
   - **彻底取消客户端/CLI 自报参数**：所有 HTTP 写接口请求模型启用 `extra="forbid"` 且**不含 `operatorType` 字段**（传入直接 422 `extra_forbidden`）；`scripts/v4_review_cli.py` **不提供 `--operator-type` 参数**；底层业务函数 `submit_review_decisions` / `create_profile_concept_and_approve` 默认以 `operator_type = "ai"` 运行，仅接受由 HTTP 路由层在通过权威校验后构造的内部只读会话令牌 `HumanBrowserSession` 才能进入 `human` 分支。
   - **各调用路径的权威判定矩阵**：

| 调用路径 | 部署模式 | 权威 `operatorType` | 身份缺失/未通过处理 | 留痕署名与 `authenticated` |
|---|---|---|---|---|
| **浏览器页面会话**（通过全套 CSRF 校验：`Sec-Fetch-Site` + 严格同源 + 签名 `ph_csrf_token` Cookie 匹配 `X-Product-Hub-CSRF` 且 `subject` 一致） | `proxy_authenticated`（已认证**非 AI** 账号） | **`human`** | 缺/伪造代理身份 → **401**；缺/失效/跨主体 CSRF → **403** | `operator = <remote_user>`, `authenticated = True` |
| **浏览器页面会话**（同上通过全套 CSRF 校验） | `proxy_authenticated`（账号命中 **`PRODUCT_HUB_AI_OPERATORS`**） | **`ai`**（绝不可提权为 `human`） | 缺/伪造代理身份 → **401**；缺/失效 CSRF → **403** | `operator = <ai_remote_user>`, `authenticated = True` |
| **浏览器页面会话**（同上通过全套 CSRF 校验） | `local_unauthenticated`（仅回环监听） | **`human`** | 缺/失效/跨站 CSRF → **403** | `operator = "本机未认证"`, `authenticated = False` |
| **不带有效浏览器 CSRF 会话的 HTTP API 调用** | 两种模式均适用 | **HTTP 写口直接拒写（认证模式缺身份先 401，否则 403 `csrf_*`）**；若未来内部通道放开非页面 API，默认按 **`ai`** | 绝不判为 `human` | — |
| **CLI（`scripts/v4_review_cli.py decide`）与 Python 脚本直调** | 任意环境 | **一律 `ai`**（无论 `--operator` 填什么名字，换名如 `alice` 仍强制按 `ai` 受限） | 无提权开关；非空 `operator` 仅作审计标签 | `operator = f"cli:{name}"`（或脚本名）, `authenticated = False` |

2. **认证部署对 AI 账号的要求**：
   - `proxy_authenticated` 模式下，AI 必须使用在 nginx `htpasswd` 单独开设、且登记在环境变量 `PRODUCT_HUB_AI_OPERATORS`（逗号分隔账号名单，支持前缀 `ai:`、`agent:`）中的独立 AI 账号；
   - 任何身份未知、未通过可信代理校验的请求一律返回 **401 Unauthorized** 拒绝写入。
3. **两类角色的审批权限边界**：
   - **人工（`operatorType == "human"`）**：页面上对全部 6 个分节均可直接批准、驳回、指定已有概念或批准并新建概念；`spot_check_status = 'not_required'`，无需抽查；允许调用 `POST /review/spot-check`。
   - **AI（`operatorType == "ai"`）**：
     - **三类受限候选服务端硬拦截**：在 `submit_review_decisions` 与 `create_profile_concept_and_approve` 的同一 `BEGIN IMMEDIATE` 事务中，凡候选满足以下任一条件即禁止 AI 批准/指定/新建：
       1. **分歧**：`queue_section == "disagree"`（或 `vote_status == "disagree"`）；
       2. **跨品牌易混**：`queue_section == "cross_brand_or_multi"` 且 `voteDetail` 含 `guardConflictType == "cross_brand_confusion"` 或理由前缀 `cross_brand_confusion:`；
       3. **同品牌多去向**：`queue_section == "cross_brand_or_multi"` 且 `voteDetail` 含 `guardConflictType == "same_brand_multi_target"` 或理由前缀 `same_brand_multi_target:`。
       批次内任意一条命中即**整批原子拒绝**（HTTP **403 `ai_approval_restricted_section`**，CLI 抛出 `ReviewForbiddenError` 以非零码退出），DB 零改动。
     - **AI 合法批准标「待人抽查」**：对「一致批准」等允许分节提交 `approve` 或 `assign` 成功时，服务端自动写入 `decision_operator_type = 'ai'`、`spot_check_status = 'pending_spot_check'`；AI 调用 `POST /review/spot-check` 返回 403。
4. **页面展示与人工抽查**：
   - `pending_spot_check` 行显示琥珀色「待人抽查（AI 已批）」徽章；筛选栏提供「抽查状态」下拉并展示 `pendingSpotCheckCount`；人工改判自动清除待抽查标记，也可勾选后点「确认抽查通过」调 `POST /review/spot-check` 置为 `human_verified`；发布预览单行提示未抽查项数量并在发布留痕记录。
5. **如实披露 `local_unauthenticated` 模式的安全边界**：
   - 本机无认证模式没有用户登录系统，无法在密码学意义上区分操作本机进程的是真人还是同机脚本：一个拥有本机权限的脚本或 AI 进程，理论上仍可主动调用 `GET /csrf-token` 拿取 Cookie 并伪造同源 `Origin` / `Sec-Fetch-Site` 请求头模拟浏览器会话，或通过无头浏览器操作页面，甚至直接读写本地 SQLite 文件。
   - 因此，本机无认证模式的目标是**防跨站请求伪造（CSRF）**与**防 CLI/脚本默认或误操作越权审批三类受限候选**，**绝不宣称已在无认证本机环境下杜绝同机高权限进程的主动绕过**。需要强防绕过隔离的生产与多人协作场景必须启用 `proxy_authenticated` 模式（配独立 AI 账号，禁止 AI 持有人工账号凭据与本机 DB 写权限）。

### 4.2 运行模式判定、Uvicorn 真实 TCP Peer 与 nginx 代理信任边界（落实二审阻断 2）

现有代码中存在两处导致信任链失效的根因：
1. `backend/server.py:3810` 调用 `uvicorn.run(...)` 未传 `proxy_headers=False`——Uvicorn 默认 `proxy_headers=True, forwarded_allow_ips="127.0.0.1"`，当本地 nginx 按 `deploy/src/deploy_tool/templates.py:225` 转发 `X-Forwarded-For: $http_cf_connecting_ip` 时，Uvicorn 会把 `scope["client"]` **改写为外部客户端 IP**，导致应用侧回环 peer 校验误判真实 nginx 请求；
2. `backend/server.py:3716–3742` 的 `PathRewriteMiddleware` 无条件按请求头 `X-Product-Hub-Remote-User` 签发 `ph_ws_session` Cookie。

v3 以最简单一机制彻底闭合该信任链：

1. **显式启动模式配置 `PRODUCT_HUB_AUTH_MODE`**（支持 `create_desktop_app(..., auth_mode=..., proxy_secret=...)` 注入供测试）：
   - **`proxy_authenticated`**（`india` 线上经 nginx 登录访问）：必须同时配置 `PRODUCT_HUB_PROXY_SECRET`（长度 ≥ 32 字节随机十六进制串），缺失或过短启动即 fail-closed 报错退出；所有 `/desktop/product-intel/*` 读写必须经可信代理提供权威身份，否则 **401**；
   - **`local_unauthenticated`**（本机单人开发与本地自动化默认模式）：**仅允许绑定回环地址**（`127.0.0.1`、`::1`、`localhost`），绑定 `0.0.0.0` 或非回环地址启动即 fail-closed 拒绝；完全忽略所有代理身份头与转发头，浏览器操作留痕固定标为 `operator = "本机未认证"`（`authenticated = False`）。
2. **禁用 Uvicorn 代理头改写（保证 `scope["client"]` 恒为真实 TCP Peer）**：
   - 在 `backend/server.py:main()` 中显式传参：
     ```python
     uvicorn.run(
         app,
         host=args.host,
         port=args.port,
         log_level="info",
         timeout_graceful_shutdown=3,
         proxy_headers=False,
         forwarded_allow_ips="",
     )
     ```
   - 所有集成与端到端测试拉起 `uvicorn.Config` 时同样强制 `proxy_headers=False, forwarded_allow_ips=""`；
   - 仅当 `PathRewriteMiddleware` 先验明 **① `auth_mode == "proxy_authenticated"` + ② 真实 TCP peer `scope["client"][0]` 为回环（`127.0.0.1` / `::1`，或 ASGI 单测 `testclient`）+ ③ `X-Product-Hub-Proxy-Secret` 与配置密钥经 `hmac.compare_digest` 恒定时间比对一致** 后，才将请求标记为 `trusted_proxy = True` 并采信 `X-Product-Hub-Remote-User`、`X-Forwarded-Proto`、`X-Forwarded-Host`；
   - 未通过上述校验时：所有代理身份头与转发头一律忽略，绝不签发 `ph_ws_session` Cookie；在 `proxy_authenticated` 模式下直接返回 **401**（`untrusted_proxy_header` / `authentication_required`）；`/_internal/auth/ws-cookie` 同样强制校验 `trusted_proxy == True`（防本机直连伪造 `X-Product-Hub-Auth-Enabled: 0`）；
   - 若认证模式下请求同时携带 `ph_ws_session` Cookie，额外核验签名、有效期及用户名与 `proxy_authenticated_user` 一致，任何伪造/篡改/过期/不匹配 Cookie 一律返回 **401 `invalid_session_cookie`**。
3. **nginx 需要覆盖的全部身份头与转发头（列为 M5 上线改动项，M2.5 不改 `deploy` 仓库）**：
   对照 `deploy/src/deploy_tool/templates.py`（L153–235）现有 5 个 `location` 块，M5 上线前须同步改造 `deploy/src/deploy_tool/templates.py` 与 `deployer.py`（向 `/opt/product-hub/.env` 与 nginx `0600` 权限 include 片段写入同一 `PRODUCT_HUB_PROXY_SECRET`），并按以下矩阵**在全部 5 个 `location` 中显式覆盖所有身份头与转发头**（禁止留空不写导致客户端走私）：

| 请求头 | `location /`（`auth_basic`） | `location = /_internal/auth/ws-cookie`（`internal`） | `location ~ ^/ws(?:/\|$)` | `location ~ ^/mcp(?:/\|$)` | `location = /favicon.ico` |
|---|---|---|---|---|---|
| `X-Product-Hub-Proxy-Secret` | `"<secret>"` | `"<secret>"` | `"<secret>"` | `""`（清空） | `""`（清空） |
| `X-Product-Hub-Remote-User` | `$remote_user` | `""` | `""` | `""` | `""` |
| `X-Product-Hub-Auth-Enabled` | `""` | `$ph_auth_enabled` | `""` | `""` | `""` |
| `Host` | `$http_host` | `$http_host` | `$http_host` | `$http_host` | `$http_host` |
| `X-Forwarded-Host` | `$http_host` | `$http_host` | `$http_host` | `$http_host` | `$http_host` |
| `X-Forwarded-Proto` | `https` | `https` | `https` | `https` | `https` |
| `X-Forwarded-For` | `$http_cf_connecting_ip`（非 CF 用 `$remote_addr`） | `$http_cf_connecting_ip` | `$http_cf_connecting_ip` | `$http_cf_connecting_ip` | `$http_cf_connecting_ip` |
| `X-Real-IP` | `$remote_addr` | `$remote_addr` | `$remote_addr` | `$remote_addr` | `$remote_addr` |
| `X-Original-Host` | `""` | `$http_host` | `""` | `""` | `""` |
| `X-Original-Origin` | `""` | `$http_origin` | `""` | `""` | `""` |
| `Forwarded` | `""`（防 RFC 7239 走私） | `""` | `""` | `""` | `""` |
| `Authorization` | `$ph_upstream_auth`（启 auth 时为空） | `""` | `$ph_upstream_auth` | `$http_authorization` | `""` |

### 4.3 审核与发布的授权规则（Authorization）

在 `proxy_authenticated` 模式下执行最小权限授权，由配置项驱动（零硬编码用户名）：

| 权限能力 | 覆盖接口 | 配置项 | 认证模式默认策略（fail-closed） | 本机无认证模式 |
|---|---|---|---|---|
| **`review:read`** | `GET /csrf-token`、`GET /review/status`、`GET /review/candidates[/{id}]`、`GET /review/concepts`、`GET /review/releases[/{id}]`、`GET /jobs/{id}`、`POST /review/releases/preview` | 任意已通过可信代理认证用户（可选 `PRODUCT_HUB_REVIEW_VIEWERS` 进一步限制） | 必须已认证（否则 401） | 允许 |
| **`review:decide`** | `POST /review/decisions`、`POST /review/concepts`、`POST /review/spot-check` | `PRODUCT_HUB_REVIEWERS`（逗号分隔用户名，或显式 `*`） | **未配置或不在名单内一律 403**（`forbidden_review_permission`） | 允许 |
| **`review:release`** | `POST /review/releases`、`POST /review/releases/{id}/rollback` | `PRODUCT_HUB_RELEASERS`（逗号分隔用户名，或显式 `*`） | **未配置或不在名单内一律 403**（`forbidden_release_permission`） | 允许 |

`GET /review/status` 返回当前会话权限位 `permissions: { canDecide, canCreateConcept, canSpotCheck, canRelease, canRollback }`，前端据此禁用无权按钮（后端始终强制拦截）。

### 4.4 全写接口统一 CSRF（绑定身份校验）与前端共享请求封装（落实二审阻断 2 & 3）

#### (1) 服务端统一 CSRF 校验（挂载在 `/desktop/product-intel/*` Router 全部写接口）

无论 `proxy_authenticated` 还是 `local_unauthenticated` 模式，`/desktop/product-intel/*` 下**全部状态变更写接口**（`POST`/`PUT`/`PATCH`/`DELETE`，含审核、预览、发布、回滚，以及既有方案/属性/树节点/组/别名/发现/绑定/模型设置/批跑接口）统一挂载同一 Router 级 CSRF 依赖（不可在运行期通过请求头或环境变量关闭）：

1. **`Sec-Fetch-Site` 检查**：若携带 `Sec-Fetch-Site` 且值不在 `("same-origin", "none")` 中，返回 **403 `csrf_cross_site_blocked`**；
2. **严格同源检查（`Origin` / `Referer`）**：期望源在 `trusted_proxy == True` 时取 `X-Forwarded-Proto` + `X-Forwarded-Host`（回退 `Host`），否则取 `scope["scheme"]` + `Host`；若存在 `Origin`（含 `"null"`）必须与期望源 `(scheme, host, port)` 严格相等，否则 **403 `csrf_origin_mismatch`**；无 `Origin` 但存在 `Referer` 时同理校验（403 `csrf_referer_mismatch`）；
3. **身份绑定双提交令牌签发**：
   - 使用与 `WsSessionCookieManager` 同目录独立派生密钥签发 `ph_csrf_token` Cookie（`Path=/; SameSite=Lax`，非 `HttpOnly` 供同源前端读取，HTTPS 下附 `Secure`，TTL 12 小时）；
   - 权威主体字符串 `subject`：`proxy_authenticated` 模式为 `f"proxy:{proxy_authenticated_user}"`，`local_unauthenticated` 模式为 `"local:unauthenticated"`；
   - 令牌格式：`v1.<subject_hash>.<nonce>.<exp>.<hmac>`，其中 `subject_hash = sha256(subject).hexdigest()[:32]`、`hmac = HMAC_SHA256(csrf_key, f"v1.{subject_hash}.{nonce}.{exp}")`；
   - **自动下发与按需获取**：中间件在任意 `GET`/`HEAD` 响应中，只要 `ph_csrf_token` 缺失、格式无效、临期（剩余 < 6 小时）或 **`subject_hash` 与当前权威主体不一致**，自动附带新的 `Set-Cookie: ph_csrf_token=...`；同时提供轻量只读接口 `GET /desktop/product-intel/csrf-token` 返回 `{"csrfToken": token}` 并同步刷新 Cookie。
4. **写请求四要素强制比对（补齐 subject 绑定校验）**：
   - ① Cookie `ph_csrf_token` 与请求头 `X-Product-Hub-CSRF` 均非空，且经 `hmac.compare_digest` 完全相等；
   - ② 令牌结构合法且 HMAC-SHA256 签名有效（`hmac.compare_digest`）；
   - ③ `int(exp) > now` 未过期；
   - ④ **主体绑定一致**：`hmac.compare_digest(token_subject_hash, sha256(current_authoritative_subject).hexdigest()[:32])` 为 `True`（不一致返回 **403 `csrf_subject_mismatch`**；①–③ 不通过返回 **403 `csrf_token_invalid`**）。

#### (2) 统一前端请求封装 `web/src/productIntelApiClient.ts`

新建单一共享封装模块 `web/src/productIntelApiClient.ts`，将所有产品情报前端请求统一收口到同一入口：
- **统一前缀**：固定 `API_BASE = "/api/actuator/desktop/product-intel"`（`web/vite.config.ts` 与 `backend/server.py` `PathRewriteMiddleware` 均已兼容该前缀，消除原先 `ModelServiceSettingsPanel.tsx` 用 `/desktop/product-intel` 而 `ProductIntelView.tsx` 用 `/api/actuator/desktop/product-intel` 的前缀割裂）；
- **令牌获取、续期与附加流程**：
  1. 读请求（`GET`/`HEAD`）：默认附带 `credentials: "same-origin"` 与 `cache: "no-store"`；
  2. 写请求（`POST`/`PUT`/`PATCH`/`DELETE`）：
     - 先从 `document.cookie` 解析 `ph_csrf_token`；
     - 若缺失，调用 `ensureCsrfToken()` 向 `GET /api/actuator/desktop/product-intel/csrf-token` 获取并由内存 `inFlightCsrfPromise` 做单飞去重（避免并发写重复请求）；
     - 统一附带 `credentials: "same-origin"`、`X-Product-Hub-CSRF: <token>`、`X-Requested-With: fetch`；
     - 若后端返回 **HTTP 403** 且 `detail.code` 为 `csrf_token_invalid` 或 `csrf_subject_mismatch`（例如页面挂机超 12 小时或重新登录换人，此时后端尚未改库），自动调用 `ensureCsrfToken({ forceRefresh: true })` 续期令牌后**最多重试 1 次**；仍失败则向 UI 抛出可读错误。

#### (3) 现有前端全部调用点检索清单（实查 HEAD `0db542b`，全部迁移到共享封装）

- **检索命令**（本机未装 `rg`，实测用等价 `git grep` 命令执行；有 `rg` 环境对应 `rg -n "(desktop/product-intel|product-intel)" web/` 与 `rg -n "(apiJson|piApiJson|fetch\()" web/src/ProductIntelView.tsx web/src/ModelServiceSettingsPanel.tsx`）：
  ```bash
  git grep -nE "desktop/product-intel|product-intel" web/
  git grep -nE "apiJson|piApiJson|fetch\(" web/src/ProductIntelView.tsx web/src/ModelServiceSettingsPanel.tsx
  ```
- **实测覆盖范围**：整个 `web/` 目录下仅以下 **2 个既有文件** 调用 `/desktop/product-intel/*`（共 **11 处读 + 30 处写**），全部替换为调用 `web/src/productIntelApiClient.ts`（新审核页 `productIntelReviewApi.ts` 亦基于同一封装，实现 100% 统一）：

| 文件 | 既有封装位置 | 读调用（11 处） | 写调用清单（30 处，含方法、路径与行号） | 改造动作 |
|---|---|---|---|---|
| `web/src/ProductIntelView.tsx` | L58 `API_BASE`、L455 `apiJson` | L655 `/profiles`, L677 `/profiles/{id}/tree`, L715 `/groups`, L746 `/discoveries`, L752 `/datasets`, L753 `/bindings`, L754 `/jobs`, L755 `/settings`, L824 `/groups`, L873 `/datasets/{name}/fields`（10 处） | **方案（5 处）**：L905 `POST /profiles`、L917 `PUT /profiles/{id}`、L936 `POST /profiles/example-template`、L948 `PUT /profiles/{id}`、L960 `DELETE /profiles/{id}`<br>**树节点（4 处）**：L1059 `POST /profiles/{id}/nodes`、L1089 `PUT /profiles/{id}/nodes/{nid}`、L1118 `DELETE /profiles/{id}/nodes/{nid}`、L1145 `PUT /profiles/{id}/nodes/{nid}`<br>**属性与发现（4 处）**：L1177 `POST /discoveries/{id}/adopt`、L1184 `POST /profiles/{id}/attributes`、L1211 `DELETE /profiles/{id}/attributes/{aid}`、L1437 `POST /discoveries/{id}/ignore`<br>**组与别名（9 处）**：L1234 `POST /groups`、L1256 `POST /groups/{id}/approve`、L1272 `POST /groups/{id}/aliases`、L1289 `POST /groups/{id}/promote-alias/{aid}`、L1322 `PUT /groups/{id}`、L1347 `DELETE /groups/{id}`、L1349 `POST /groups/batch-delete`、L1376 `DELETE /aliases/{aid}`、L1391 `POST /groups/merge`<br>**试跑/绑定/批跑（6 处）**：L1481 `POST /run-single`、L1531 `PUT /bindings/{id}`、L1542 `POST /bindings`、L1566 `POST /jobs/run-dataset`、L1586 `PUT /bindings/{id}`、L1598 `DELETE /bindings/{id}`（共 **28 处**） | 删除本地 `apiJson`，改为导入 `productIntelApiJson`（来自 `productIntelApiClient.ts`）。 |
| `web/src/ModelServiceSettingsPanel.tsx` | L8 `API_BASE`、L37 `piApiJson` | L108 `/settings`（1 处） | **模型设置（2 处）**：L166 `PUT /settings`、L293 `POST /settings/test`（共 **2 处**） | 删除本地 `piApiJson` 与 `/desktop/product-intel` 前缀，改为导入 `productIntelApiJson`。 |
| `web/src/productIntelReviewApi.ts`（新增） | 新建模块 | `/csrf-token`、`/review/status`、`/review/candidates[/{id}]`、`/review/concepts`、`/review/releases[/{id}]`、`/jobs/{id}` | `/review/decisions`、`/review/spot-check`、`/review/concepts`、`/review/releases/preview`、`/review/releases`、`/review/releases/{id}/rollback` | 直接基于 `productIntelApiClient.ts` 封装。 |

### 4.5 保护规则与冲突拦截的结构化原因返回

`submit_review_decisions` 与 `create_profile_concept_and_approve` 在单事务内收集**全部违规候选**后整批原子回滚，返回结构化 `blockedItems`（403 用于 AI 受限候选拦截；409 用于并发/重名/多目标冲突；422 用于保护规则/R6.5/作用域拦截）：

```json
{
  "detail": {
    "code": "review_rules_blocked",
    "message": "有 2 条候选被规则拦截，整批未提交。",
    "blockedCount": 2,
    "blockedItems": [
      {
        "candidateId": "cand_abc123",
        "rawSurface": "316L精钢",
        "attrCode": "case_material",
        "brandScope": "",
        "targetConceptId": "mat_steel",
        "code": "protected_feature_blocked",
        "ruleRef": "R_PROTECTED_TOKEN",
        "reason": "候选写法含受保护规格「316l」，目标概念「精钢」不含该规格，禁止向上合并。",
        "meta": { "missingTokens": ["316l"] }
      }
    ]
  }
}
```

### 4.6 全操作留痕矩阵（含每条候选旧/新决定）

| 操作 | `pi_jobs.dataset_name` | `pi_jobs.rule_id` | 留痕字段（`job_params_json` + 业务表同步写入） |
|---|---|---|---|
| **批量决定**（批准/驳回/指定） | `v4_review_decision` | `idempotencyKey` | `operator`, `operatorType` (`human`/`ai`), `operatorSource`, `authenticated`, `decidedAt`, `reason`（选填）, `baseReleaseId`, `idempotencyKey`, `requestFingerprint`, `action`, `targetConceptId`, `candidateIds`, `updatedCount`, `unchangedCount`, **`candidateTransitions`（每条含 `candidateId`、`beforeRowVersion`、`afterRowVersion`、`beforeDecision`、`afterDecision`）** |
| **人工抽查确认** | `v4_review_spot_check` | `idempotencyKey` | `operator`, `operatorType="human"`, `operatorSource`, `authenticated`, `checkedAt`, `reason`（选填）, `idempotencyKey`, `requestFingerprint`, **`candidateTransitions`（记录 `beforeSpotCheckStatus` → `human_verified` 与修订号）** |
| **批准并新建方案级概念** | `v4_profile_concept_create` | `idempotencyKey` | 同「批量决定」（含 `candidateTransitions`）+ `conceptId`, `revision`, `reusedWithdrawnConcept`, `beforeConceptDefinition`, `attrCode`, `canonicalName`, `brandScope`, `applicableCategories`, `allowedFields`, `reason`（非空必填） |
| **发布新版本** | `v4_release_publish` | `toReleaseId`（另存 `idempotencyKey`） | `operator`, `operatorType`, `operatorSource`, `authenticated`, `startedAt`, `finishedAt`, `reason`（选填）, `idempotencyKey`, `previewFingerprint`, **`profileChangeSeq`**, `fromReleaseId`, `fromReleaseDigest`, `toReleaseId`, `toReleaseDigest`, `publishedCandidateIds`, `addedProfileConceptIds`, `pendingSpotCheckCount`, `pendingSpotCheckCandidateIds`, `scannedItems`, `affectedItems`, `actuallyChangedItems`, `memberDiff`, `countDiff`, `audit`, `equivalenceCheck`, `verificationFailed` |
| **回滚历史版本** | `v4_release_rollback` | `toReleaseId` | 同「发布新版本」（`operation="rollback"`，含 `previewFingerprint`、`profileChangeSeq`、前后版本摘要、概念同步结果、`equivalenceCheck`） |

---

## 5. 后端接口契约、并发控制、预览估算与强制等价校验

所有接口沿用 `/desktop/product-intel` 前缀（前端经 `PathRewriteMiddleware` 统一访问 `/api/actuator/desktop/product-intel/*`）。

### 5.1 接口总览

| 序号 | 方法与路径 | 状态 | 所需权限（认证模式） | CSRF | 维护期行为 |
|---|---|---|---|---|---|
| 1 | `GET /csrf-token` | **新增** | `review:read`（登录即可） | 只读（刷新 `ph_csrf_token` Cookie） | 允许只读（200） |
| 2 | `GET /review/status` | **新增** | `review:read` | 只读（同步下发/续期 `ph_csrf_token`） | 允许只读（200） |
| 3 | `GET /review/candidates` | **扩展** | `review:read` | 只读 | 默认 503；`allowDuringMaintenance=true` 时只读 200 |
| 4 | `GET /review/candidates/{candidate_id}` | **新增** | `review:read` | 只读 | 默认 503；`allowDuringMaintenance=true` 时只读 200 |
| 5 | `GET /review/concepts` | **新增** | `review:read` | 只读 | 允许只读（200） |
| 6 | `POST /review/decisions` | **扩展** | `review:decide` | **强制校验** | **503 拒绝写** |
| 7 | `POST /review/spot-check` | **新增** | `review:decide`（仅限 `human`） | **强制校验** | **503 拒绝写** |
| 8 | `POST /review/concepts` | **新增** | `review:decide` | **强制校验** | **503 拒绝写** |
| 9 | `POST /review/releases/preview` | **新增** | `review:read` | **强制校验** | running 时 409；failed 恢复预览允许只读 |
| 10 | `POST /review/releases` | **扩展** | `review:release` | **强制校验** | running 时 409；failed 时可接管重试 |
| 11 | `GET /review/releases` | **新增** | `review:read` | 只读 | 允许只读（200） |
| 12 | `GET /review/releases/{release_id}` | **新增** | `review:read` | 只读 | 允许只读（200） |
| 13 | `POST /review/releases/{release_id}/rollback` | **扩展** | `review:release` | **强制校验** | running 时 409；failed 时可接管回滚恢复 |
| 14 | `GET /jobs/{job_id}` | **扩展** | `review:read` | 只读 | 允许只读（200） |

### 5.2 关键接口契约与并发/一致性/预览/强制校验规则

#### 1) `GET /csrf-token` 与 `GET /review/status`
- `GET /csrf-token`：无参轻量只读接口，签发或续期绑定当前权威主体的 `ph_csrf_token` Cookie 并在响应体返回 `{"csrfToken": "..."}`；
- `GET /review/status`（`profileId` 必填，`batchId`、`reviewStatus` 选填）：返回 `activeRelease`、`profileChangeSeq`、`maintenance`、`authMode`、`operator`（`currentOperator`, `operatorType`, `operatorSource`, `authenticated`, `operatorLocked`）、`permissions`、`csrfToken`、`pendingPublish`（`approvedCandidateCount`, `stagedProfileConceptCount`, `pendingSpotCheckCount`）、`sectionCounts`、`facets`（`batches`, `attrs`, `brands`）。

#### 2) `GET /review/candidates`（扩展）
- 新增筛选与排序：`queueSection`（6 分节枚举 + `all`）、`spotCheckStatus`、`decisionOperatorType`、`sortBy`（`distinct_item_count | attr_code | brand_scope | raw_surface | vote_status | updated_at`）、`sortDir`、`minItemCount`/`maxItemCount`、`q`、`unpublishedOnly`、`includeSamples: bool = True`（Web 页传 `false`）、`allowDuringMaintenance: bool = False`（Web 页传 `true` 只读）。
- 每行返回：`rowVersion`、`queueSection`、`sampleCount`、`decisionOperatorType`、`spotCheckStatus`、`spotCheckedBy`、`spotCheckedAt`、`brandLabel`、`attrLabel`、`vote9bSummary`、`vote4bSummary`、`guardWarning`。

#### 3) `GET /review/candidates/{candidate_id}`（新增）
- 按主键单查完整代表样本（3–5 条含 `fieldSnippets`、`span`、`imageRefs`、`sourceDataset`、`category`）、完整两票、当前 `rowVersion`、`isTextOnlyAttr`。

#### 4) `GET /review/concepts`（新增，精简版）
- 参数：`profileId`、`attrCode`、`brandScope`、`q`（标准名/别名子串匹配，无拼音与共现）、`suggestedConceptId`（可选，仅用于置顶）、`includeProfileConcepts: bool = True`、`limit`（默认 50，最大 200）。严格服务端按同属性同品牌域过滤，标注 `source: "public_lexicon" | "profile_active" | "profile_staged"`。

#### 5) `POST /review/decisions` 与 `POST /review/spot-check`
- **请求模型启用 `extra="forbid"`**（不接收 `operatorType`，传入即 422）；
- **批量上限**：`1 <= len(candidateIds) <= 500`；
- **理由**：`reason: str = ""` **选填**（不阻断人工一键批审；原样记录在留痕中）；
- **候选级并发控制**：HTTP 必填 `expectedRowVersions: dict[str, int]`（覆盖所有 `candidateIds`），在 `BEGIN IMMEDIATE` 事务内条件更新 `WHERE id = ? AND row_version = ? AND decided_release_id IS NULL` 并 `row_version = row_version + 1`；任一不匹配整批回滚返回 **409 `candidate_version_conflict`**；
- **AI 审批拦截**：按 §4.1，AI 角色命中三类受限候选返回 **403 `ai_approval_restricted_section`**；AI 合法批准自动写 `spot_check_status = 'pending_spot_check'`；
- **`POST /review/spot-check`**：仅允许 `operatorType == "human"`（AI 返回 403），需 `expectedRowVersions` 与 `idempotencyKey`，`reason` 选填；仅可对未发布且 `pending_spot_check` 候选置 `human_verified` 并递增 `row_version`。

#### 6) `POST /review/concepts`（批准并新建方案级概念）
- 请求模型启用 `extra="forbid"`（已删除 `lowFrequencyOverride` 与 `operatorType`）：包含 `profileId`、`candidateIds`（1–500）、`expectedRowVersions`（必填）、`attrCode`、`brandScope`、`canonicalName`、`applicableCategories`（非空必填）、`allowedFields`（可选，空时自动按关联候选收窄）、`baseReleaseId`、**`reason`（非空必填，不设字数下限）**、`idempotencyKey`。
- 单一 `BEGIN IMMEDIATE` 事务内依次校验：认证/权限/CSRF → 维护态（503）→ `pi_jobs` 幂等检查（200/409）→ `baseReleaseId`（409）→ AI 三类受限拦截（403）→ 候选存在性/同属性同品牌域/`expectedRowVersions`（409）→ 属性白名单（422）→ R6.5/R6.3/R3.2/纯数字（422）→ 查重（公开/等价/`retired_concepts`/同方案 `staged` 与 `active`，409）→ 保护规则（422）→ 新建或按 §3.4 复用 `withdrawn` 行落库 `pi_v4_profile_concepts(status='staged')` + 条件更新候选 + 写 `pi_jobs`。

#### 7) `POST /review/releases/preview`（全状态指纹 + 精确优先/可复现抽样估算，落实二审阻断 4 & 6）
- 请求体：`profileId`、`mode: "publish" | "rollback"`、`baseReleaseId`、`targetReleaseId`（回滚必填）、`candidateIds`（可选）、`exactPreviewMaxItems: int = 20000`（上限锁定 20,000）。
- **单一只读快照事务与 `previewFingerprint`（落实二审阻断 4）**：
  - 打开 `PRAGMA query_only = ON` 只读连接并 `BEGIN`（锁定同一 SQLite 读快照），计算以下 3 项规范化 SHA-256 作为 **`previewFingerprint`**：
    1. **`profileChangeSeq`**：读取 `pi_profile_state_seq.change_seq`（由 §6.2 SQLite 触发器覆盖全部 13 张相关表自动单调递增，O(1) 捕获商品、观察、组、别名、组总数、profile 配置、树节点、属性、绑定、发布、候选、新概念、维护/任务任意变更）；
    2. **`requestScope`**：`(profileId, mode, baseReleaseId, targetReleaseId, sorted_candidateIds_or_all)`（防止复用不同操作模式或不同候选子集的旧指纹）；
    3. **`compiledDigests`**：`(activeReleaseDigest, targetSnapshotStructuralDigest, lexiconManifestSha256)`（兜底进程外词表文件变更或外部显式 `releaseSnapshot` 差异）。
- **精确扫描耗时估算与「精确优先 + 诚实估算」策略（落实二审阻断 6）**：
  - **耗时估算依据**（基于 M2 实测 S4 10 万条全流程 600.9 CPU 秒，其中纯 CPU 归组 + 账本写入 ~2.0–2.5 ms/件；只读预览不做 M1 抽取、不做 SQLite 写入，纯内存 `restore_m1_base_attributes + apply_v4_m2_grouping` 约 **0.5–1.5 ms/件**）：
    - **开发库与常规增量审核**（待重算命中 `affectedUpperBound` 通常在 100–20,000 件）：精确扫描（Path 1a/1d 索引反查 < 50 ms；单品牌/单品类 Path 2a/2b 约 0.1–1 s）+ 全量精确试算 2,000 件约 **1–3 秒**、10,000 件约 **5–15 秒**、20,000 件约 **10–30 秒**，完全满足交互预览等待预期；
    - **M5 60 万商品极端全局变更**（例如换词表触发 `requiresFullScan` 或放开无品牌无品类全局规则，使 `affectedUpperBound` 达 10 万–60 万件）：全量只读试算 60 万件需 **5–15 分钟**，必然超出交互预览与 nginx 超时预算。
  - **执行策略（彻底删除「95% 置信 ±1.4%」承诺）**：
    1. **优先全部精确（`affectedUpperBound <= exactPreviewMaxItems`，默认 20,000）**：
       - `estimated = false`，对全部 `affected_keys` 做 100% 精确试算；
       - 返回精确 `affectedItems`、`actuallyChangedItems`、`affectedGroupsTop`（前 50 组精确前后数），以及 `profileConceptsDiff.added` 每项的精确 `matchedFromSelectedCandidatesCount`、`extraMatchedByCanonicalRuleCount`、`extraMatchedSampleItems`（最多 5 条脱敏样例，标记 `isEstimated: false`）。
    2. **仅超 20,000 件切入可复现随机抽样估算（`estimated = true`）**：
       - **精确上界**：`affectedUpperBound = len(affected_keys)`（精确扫描结果，非估算）；
       - **可复现随机抽样**：以 `sampleSeed = int(previewFingerprint[:16], 16)` 初始化 `random.Random(sampleSeed)`，对 `affected_keys` 做**无放回随机抽样** `sampleSize = min(5000, affectedUpperBound)`（消除按 `item_key` 排序的数据源/品类聚集周期偏差，且同快照下重复预览结果 100% 可复现）；
       - **诚实展示结果与局限（不给置信区间/误差上限承诺）**：
         - 返回 `sampleSize`、`sampleSeed`、`sampleChangedCount`、`estimatedChangedItems = round(affectedUpperBound * sampleChangedCount / sampleSize)`，页面标明「样本估算，不提供误差上限保证」；
         - `affectedGroupsTop` 仅返回样本实测计数 `sampleBeforeCount`、`sampleAfterCount`、`sampleDelta` 并标 `isEstimated: true`（不放大伪装全库精确值）；
         - **新增概念额外命中同步标成估算**：`profileConceptsDiff.added` 每项显式标记 `isEstimated: true`，返回 `sampleMatchedFromSelectedCandidatesCount`、`sampleExtraMatchedByCanonicalRuleCount`、`estimatedExtraMatchedByCanonicalRuleCount` 以及标明来自样本的 `extraMatchedSampleItems`，页面提示「低频新概念命中可能未落入样本」；
         - 响应携带 `estimationLimitations` 明示局限（不提供误差上限保证、低频分组与低频新概念命中可能漏检，最终结果以后台全量重算与强制等价校验为准）。

#### 8) `POST /review/releases` 与 `POST /review/releases/{release_id}/rollback`（全状态原子校验 + 不可绕过等价校验）
- **请求模型严格收紧（`extra="forbid"`）**：
  - `previewFingerprint: str`（必填，缺失 422 `preview_fingerprint_required`）；
  - `idempotencyKey: str`（必填）；
  - `reason: str = ""`（选填）；
  - `asyncExecution: bool = True`；
  - 彻底不包含 `verifyEquivalence` 与 `operatorType`（传入直接 422 `extra_forbidden`）。
- **生产全入口强制等价校验（不可绕过，延续一审已通过设计）**：HTTP 同步/异步与 CLI 生产入口一律强制执行 `verify_release_equivalence_against_full_rebuild`；公开函数移除关闭参数；仅无对外暴露的内部私有 `_execute_in_place_recompute` 保留纯底层单测哨兵参数。
- **加锁冻结时的原子一致性校验**：在 Step 1 单一 `BEGIN IMMEDIATE` 事务（与抢占 `maintenance_job_id` 原子绑定）内，重新读取 `pi_profile_state_seq.change_seq`、编译目标快照并重算 `current_fingerprint`；若 `current_fingerprint != req.previewFingerprint`，立即 **`ROLLBACK`**（绝不落库快照、绝不置维护锁）返回 **409 `preview_stale`**（附 `currentProfileChangeSeq`）。
- **绝不提前切换版本铁律**：32 条分块重算、`_reconcile_and_audit_conn` 与全量重建等价校验全部通过前，`active_release_id`、`decided_release_id`、`pi_v4_profile_concepts.status` 均保持原状，维护锁不释放；校验失败时同步返 **409 `equivalence_verification_failed`**、异步置 `pi_jobs.status='failed'` + `verificationFailed=true`，均保留维护锁待重试或回滚。

#### 9) `GET /review/releases`、`GET /review/releases/{release_id}` 与 `GET /jobs/{job_id}`
- 透出 `operatorType`、`authenticated`、`previewFingerprint`、`profileChangeSeq`、`pendingSpotCheckCount`、`phase`、`chunksProcessed`、`totalChunks`、`verificationFailed`、`equivalenceCheck`。

### 5.3 统一错误码表

| HTTP | `detail.code` | 触发场景 | 前端处理 |
|---:|---|---|---|
| 401 | `authentication_required` / `untrusted_proxy_header` / `invalid_session_cookie` | 认证模式缺失/错填代理密钥、非回环真实 peer、缺失用户头、或伪造/过期/不匹配 Cookie | 提示「登录已失效或未认证」，引导重新登录 |
| 403 | `forbidden_review_permission` / `forbidden_release_permission` | 已认证用户不在 `REVIEWERS` / `RELEASERS` 名单 | 禁用对应按钮并提示无权限 |
| 403 | `ai_approval_restricted_section` / `ai_spot_check_forbidden` | AI 账号/CLI 试图批准/指定/新建三类受限候选，或 AI 调用抽查确认 | 展示拦截明细，提示需由人工审批 |
| 403 | `csrf_cross_site_blocked` / `csrf_origin_mismatch` / `csrf_referer_mismatch` / `csrf_token_invalid` / `csrf_subject_mismatch` | 跨站写请求、缺失/过期/篡改 CSRF 令牌、或令牌 `subject` 与当前权威身份不一致 | `csrf_token_invalid` / `csrf_subject_mismatch` 由统一封装自动续期并重试 1 次；仍失败提示刷新重试 |
| 404 | `not_found` | 方案、候选、版本或任务不存在 | 提示对象不存在并刷新 |
| 409 | `candidate_version_conflict` | 候选 `rowVersion` 已被其他审核人修改 | 高亮冲突候选与最新状态，一键刷新 |
| 409 | `stale_base_release` | `baseReleaseId` 与当前生效版本不一致 | 提示版本已变更，刷新最新基准 |
| 409 | `preview_stale` | 预览后 13 张相关表任一状态变更导致 `profileChangeSeq` / 指纹不符 | 提示数据已变化，一键重新预览 |
| 409 | `idempotency_conflict` | 同 `idempotencyKey` 提交不同载荷 | 提示操作冲突并重新确认 |
| 409 | `maintenance_already_running` | 发布/回滚并发抢锁失败 | 自动切至当前运行任务进度视图 |
| 409 | `duplicate_concept_exists` / `retired_concept_resurrection_blocked` | 新建概念与公开/等价/同方案 `staged` 或 `active` 精确重名，或命中 `retired_concepts` | 展示已存在概念（一键转指定）或退役原因 |
| 409 | `same_key_multi_target_conflict` / `already_published_immutable` | 同键多目标冲突或修改已发布候选 | 列出冲突候选 |
| 409 | `equivalence_verification_failed` | 同步发布/回滚等价校验未通过（异步在 `GET /jobs/{id}` 报 `verificationFailed: true`） | 保持维护态不切版本，展示差异与「重试 / 回滚」 |
| 422 | `review_rules_blocked` / `batch_size_exceeded` / `disallowed_new_concept_attr` / `reason_required` / `preview_fingerprint_required` / `expected_row_versions_required` / `extra_forbidden` | 保护规则/R6.5/作用域拦截、超 500 条、非法属性、新建概念缺理由、缺必填指纹/修订号、传入禁止字段（`verifyEquivalence`/`operatorType`） | 展示结构化中文原因与一键剔除重提 |
| 503 | `profile_maintenance` | 维护期间访问普通读写口或审核写接口 | 切入只读维护态，展示维护横幅与进度入口 |

---

## 6. 数据模型变更、触发器变更序号与索引设计

全部通过 `store._migrate_schema_conn` 幂等迁移，向后兼容既有 SQLite 库。

### 6.1 `pi_v4_review_candidate` 增量列与索引

新增 7 列（带安全默认值与单事务幂等回填）：
- `queue_section TEXT NOT NULL DEFAULT 'abstain'`：6 分节枚举 `'agree_approve' | 'agree_reject' | 'disagree' | 'cross_brand_or_multi' | 'screened_out' | 'abstain'`；
- `sample_count INTEGER NOT NULL DEFAULT 0`：代表样本数；
- `row_version INTEGER NOT NULL DEFAULT 1`：候选级乐观并发修订号；
- `decision_operator_type TEXT`：`'human' | 'ai' | NULL`；
- `spot_check_status TEXT NOT NULL DEFAULT 'not_required'`：`'not_required' | 'pending_spot_check' | 'human_verified'`；
- `spot_checked_by TEXT`、`spot_checked_at TEXT`：人工抽查确认留痕。

新增 5 条索引（`idx_pi_v4_cand_sec_cnt`、`idx_pi_v4_cand_sec_attr_brand`、`idx_pi_v4_cand_batch_sec`、`idx_pi_v4_cand_unpub_approved`、`idx_pi_v4_cand_spot_check`，定义同 v2）。

### 6.2 每方案单调变更序号表 `pi_profile_state_seq` 与 SQLite 触发器（落实二审阻断 4）

采用独立 2 列 `WITHOUT ROWID` 序号表 + 触发器，**零递归风险**、**无需逐个改造 `save_item` 等历史写入口**，自动覆盖全部会改变预览或发布结果的状态：

```sql
CREATE TABLE IF NOT EXISTS pi_profile_state_seq (
    profile_id TEXT PRIMARY KEY,
    change_seq INTEGER NOT NULL DEFAULT 0
) WITHOUT ROWID;
```

迁移初始化时对 `pi_profiles` 已有方案执行 `INSERT OR IGNORE INTO pi_profile_state_seq (profile_id, change_seq) SELECT id, 1 FROM pi_profiles;`。

#### 相关表全量盘点（代码检索核对 `product_intel/store.py` 全部 18 张既有表 + 1 张新增表 = 19 张）

检索命令（基线 `0db542b`）：对 `v4_review_release.py`、`v4_profile.py`、`v4_ledger.py`、`v4_grouping.py`、`v4_m2_release.py` 逐表核对引用：

**A. 纳入触发器监控的全部 13 张相关表（只要预览/发布/回滚/方案加载/核账读取即纳入）**：

| # | 表名 | 所属状态类别 | 读取位置（代码核对） | 触发器动作 |
|---:|---|---|---|---|
| 1 | `pi_items` | 商品（源字段/OOV/属性/组/水位） | `v4_review_release.py`（Path 0/1c/2a/2b/3、重算、审计、全量重建）、`v4_ledger.py` | `AFTER INSERT/UPDATE/DELETE` 递增 `change_seq` |
| 2 | `pi_item_observations` | 商品-别名观察（`WITHOUT ROWID`） | `v4_review_release.py`（Path 1a/1b/1c/1d、核账、等价对比）、`v4_ledger.py` | `AFTER INSERT/UPDATE/DELETE` 递增 `change_seq` |
| 3 | `pi_attr_groups` | 分组目录与 `hit_count`/声明组 | `v4_review_release.py`、`v4_profile.py`（路由锚点组）、`v4_ledger.py` | `AFTER INSERT/UPDATE/DELETE` 递增 `change_seq` |
| 4 | `pi_attr_aliases` | 别名、组指向与配置别名 | `v4_review_release.py`（Path 1a/1b/1c、清理、核账）、`v4_profile.py`、`v4_ledger.py` | `AFTER INSERT/UPDATE/DELETE` 递增 `change_seq` |
| 5 | `pi_v4_group_totals` | 分组总数汇总（`WITHOUT ROWID`） | `v4_review_release.py`（核账与等价对比）、`v4_ledger.py` | `AFTER INSERT/UPDATE/DELETE` 递增 `change_seq` |
| 6 | `pi_profiles` | 方案配置、`active_release_id`、`maintenance_job_id` | `v4_review_release.py`、`v4_profile.py`、`v4_ledger.py` | `AFTER INSERT` 建行；`AFTER UPDATE` 递增；`AFTER DELETE` 删行 |
| 7 | `pi_tree_nodes` | 品类路由树与 `route_group_id` 锚点 | `v4_profile.py`、`v4_review_release.py`（清理与等价排除锚点）、`v4_ledger.py` | `AFTER INSERT/UPDATE/DELETE` 递增 `change_seq` |
| 8 | `pi_attributes` | 属性定义、粒度、作用域与 `_v4Meta` | `v4_profile.py`（`export_v4_snapshot_from_store`） | `AFTER INSERT/UPDATE/DELETE` 递增 `change_seq` |
| 9 | `pi_dataset_bindings` | 数据集绑定与字段契约 | `v4_profile.py`（`export_v4_snapshot_from_store`） | `AFTER INSERT/UPDATE/DELETE` 递增 `change_seq` |
| 10 | `pi_v4_release` | 不可变发布快照表 | `v4_review_release.py`（基线/目标/中断发布编译）、`v4_ledger.py` | `AFTER INSERT/UPDATE/DELETE` 递增 `change_seq` |
| 11 | `pi_v4_review_candidate` | 待审/已审候选决定与抽查状态 | `v4_review_release.py`（构建待发布规则与回写） | `AFTER INSERT/UPDATE/DELETE` 递增 `change_seq` |
| 12 | `pi_v4_profile_concepts` | 新增：方案级概念 `staged`/`active`/`withdrawn` | `v4_review_release.py`（构建/校验/同步方案级概念） | `AFTER INSERT/UPDATE/DELETE` 递增 `change_seq` |
| 13 | `pi_jobs` | 维护与中断恢复任务状态/参数 | `v4_review_release.py`（中断 `toReleaseId` 恢复与幂等） | `AFTER INSERT/UPDATE/DELETE` 递增 `change_seq` |

- **触发器标准模板**（共 39 个触发器，在 `_migrate_schema_conn` 中幂等重建）：
  - 对 12 张子表（含 `profile_id` 列）：
    - `AFTER INSERT`：`UPDATE pi_profile_state_seq SET change_seq = change_seq + 1 WHERE profile_id = NEW.profile_id;`
    - `AFTER UPDATE`：递增 `NEW.profile_id`，且若 `OLD.profile_id != NEW.profile_id` 同时递增 `OLD.profile_id`；
    - `AFTER DELETE`：`UPDATE pi_profile_state_seq SET change_seq = change_seq + 1 WHERE profile_id = OLD.profile_id;`（若方案被级联删除，行已不存在则安全空操作，绝不触发 FK 报错）。
  - 对 `pi_profiles`：
    - `AFTER INSERT`：`INSERT OR IGNORE INTO pi_profile_state_seq (profile_id, change_seq) VALUES (NEW.id, 1);`
    - `AFTER UPDATE`：`INSERT INTO pi_profile_state_seq (profile_id, change_seq) VALUES (NEW.id, 1) ON CONFLICT(profile_id) DO UPDATE SET change_seq = change_seq + 1;`
    - `AFTER DELETE`：`DELETE FROM pi_profile_state_seq WHERE profile_id = OLD.id;`
- **对 S3/S4 性能开销实测评估**：在 SQLite 3.45.1 上实测每 32 条块写入 320 条观察并触发 320 次 `WITHOUT ROWID` 单行主键 `UPDATE`，增量仅 **~0.68 ms/块**（10 万条 / 3,125 块合计约 **~2.1 秒**），相对 S3 200 ms 与 S4 900 秒预算可忽略不计，仍将在 §8.7 S3/S4 回归中实测锁定。

**B. 经代码核对不被预览/发布/回滚读取的 6 张表（不挂触发器）**：
- `pi_settings`（模型服务配置）、`pi_discoveries`（未采纳的新属性发现）、`pi_value_cache` / `pi_semantic_edges` / `pi_concept_cards` / `pi_taxonomy_edges`（V3 遗留表）。

### 6.3 新增表 `pi_v4_profile_concepts`（部分唯一索引，落实二审阻断 5 & 非阻断精简）

```sql
CREATE TABLE IF NOT EXISTS pi_v4_profile_concepts (
    concept_id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL REFERENCES pi_profiles(id) ON DELETE CASCADE,
    attr_code TEXT NOT NULL,
    canonical_name TEXT NOT NULL,
    normalized_canonical_name TEXT NOT NULL,
    brand_scope TEXT NOT NULL DEFAULT '',
    applicable_categories_json TEXT NOT NULL DEFAULT '[]',
    allowed_fields_json TEXT NOT NULL DEFAULT '[]',
    granularity TEXT NOT NULL DEFAULT 'coarse',
    status TEXT NOT NULL DEFAULT 'staged',   -- 'staged' | 'active' | 'withdrawn'
    revision INTEGER NOT NULL DEFAULT 1,
    source_candidate_ids_json TEXT NOT NULL DEFAULT '[]',
    created_operator TEXT NOT NULL,
    created_operator_type TEXT NOT NULL DEFAULT 'human',
    created_operator_source TEXT NOT NULL DEFAULT 'local_unauthenticated',
    created_authenticated INTEGER NOT NULL DEFAULT 0,
    created_reason TEXT NOT NULL,
    created_idempotency_key TEXT NOT NULL,
    created_base_release_id TEXT,
    introduced_release_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 仅对在役或待发布（staged/active）概念强制重名唯一，允许 withdrawn 复用与回滚再启用
CREATE UNIQUE INDEX IF NOT EXISTS uq_pi_v4_pconcepts_live_name
    ON pi_v4_profile_concepts (profile_id, attr_code, brand_scope, normalized_canonical_name)
    WHERE status IN ('staged', 'active');

CREATE INDEX IF NOT EXISTS idx_pi_v4_pconcepts_scope
    ON pi_v4_profile_concepts (profile_id, attr_code, brand_scope, status);

CREATE INDEX IF NOT EXISTS idx_pi_v4_pconcepts_idem
    ON pi_v4_profile_concepts (profile_id, created_idempotency_key);
```

### 6.4 `pi_jobs` 索引与 `pi_v4_release` 兼容扩展

```sql
CREATE INDEX IF NOT EXISTS idx_pi_jobs_profile_ds_rule
    ON pi_jobs (profile_id, dataset_name, rule_id, created_at DESC);
```

`pi_v4_release` 零改列，仅在 `snapshot_json` 按需写入 `"profileConcepts"`（空时不写键，旧发布摘要逐字节不变）。

---

## 7. 性能预算拆解与缩小范围的并发缓存加固

### 7.1 四项速度硬指标预算拆解（2,000 候选基线）

| 硬指标（规格 §6） | 端到端环节预算拆解（热态 / 冷态） | 设计目标 | 关键保障 |
|---|---|---:|---|
| **1. 队列首屏 ≤ 1,000 ms**（2,000 候选，首屏 50 条） | 并行 `GET /review/status`（8 ms）+ `GET /review/candidates?includeSamples=false&limit=50`（6 ms）+ 本地 RTT（10–40 ms）+ JSON 解析与 React 50 行渲染（80 ms）+ Layout/Paint（50 ms） | 热 ≤ 250 ms；冷 ≤ 700 ms（硬上限 1,000 ms） | `includeSamples=false` 瘦身至 ~38 KB；`queue_section` 复合索引；首屏零图片请求；服务 lifespan 预热词表并独立记录启动耗时。 |
| **2. 切换筛选、翻页 ≤ 300 ms**（含最慢筛选排序与末页） | 复合索引过滤 + 分节计数 + 单次 JSON 序列化（6–25 ms）+ RTT（10–25 ms）+ AbortController 取消旧请求 + `React.memo` 差量渲染（45 ms）+ Paint（25 ms） | 最慢组合 ≤ 150 ms（硬上限 300 ms） | 5 条复合索引覆盖高频组合；2,111 候选全量排序极小（< 5 ms）；下拉与分页 0 ms 触发。 |
| **3. 展开代表商品图文 ≤ 1,000 ms**（3–5 条代表商品，可见图片懒加载） | `GET /review/candidates/{id}` 主键单查（< 1 ms）+ RTT（10–25 ms）+ 文本卡片渲染（40 ms）→ **文字 ≤ 80 ms 可见**；可见主图原生 `loading="lazy"` + `no-referrer` 加载（本地夹具 40–100 ms） | 文字 ≤ 100 ms；本地夹具可见图就绪 ≤ 400 ms（硬上限 1,000 ms） | 每条代表样本默认仅加载第 1 张主图；固定 1:1 容器零回流；仅等待视口内可见图片；坏图独立占位降级不阻塞。 |
| **4. 单次批量最多 500 个，结果返回 ≤ 3,000 ms** | 500 条主键批查与 `row_version` 校验（6 ms）+ 冲突预查（3 ms）+ 命中编译态缓存执行 500 条保护规则/R6.5/品牌域校验（120 ms）+ 单事务 `executemany` 条件更新 500 行 + 触发器 + `pi_jobs` 留痕（55 ms）+ RTT 与 UI 刷新（100 ms） | 热 ≤ 460 ms；冷 ≤ 2,200 ms（硬上限 3,000 ms） | 共享编译缓存消除每次请求重读 11 MB `concepts.json` 的 ~1.5 s 瓶颈；单事务批量更新。 |

### 7.2 缩小范围的并发缓存加固（落实非阻断：缓存改造）

经逐行核查 `product_intel/v4_lexicon.py` 与 `v4_review_vote.py`，**不对 `V4PublicLexicon` 整体做缓存改造**：
- **保持零改动的 17 个惰性字典缓存**：`_ancestors_cache`、`_descendants_cache`、`_brand_surfaces_cache`、`_surface_scan_cache` 等 17 个缓存均只在 miss 时本地构造不可变值（`tuple`/`frozenset` 或冻结后不再修改的 dict）再做单次赋值 `self._xxx_cache[ck] = res`，**从不调用 `.clear()`、`.pop()` 或原地修改已存入容器**；在 CPython 下对幂等只读查询无破坏风险，保持原样避免触碰 M1/M2 热路径。
- **仅加固实际跨请求共享且确有并发风险的 3 类对象**：
  1. **`V4PublicLexicon._norm_cache`（`v4_lexicon.py:297, 635, 691–693`）**：原实现满 32,768 条时执行 `self._norm_cache.clear()`，多线程并发读写存在竞态与整表清空抖动 → **仅此一处**替换为 CPython C 层线程安全的有界 `functools.lru_cache(maxsize=32768)` 包装函数（无整表 `.clear()` 抖动、热路径免 Python 层全局锁）。
  2. **模块级共享缓存 `v4_lexicon._LEXICON_CACHE`（L2645）与 `v4_review_vote._TARGET_INDEX_CACHE`（L337, L418–420）**：前者并发冷请求会重复解析 11 MB `concepts.json` 且无容量上限；后者满 8 条无锁 `.clear()` → 各加一把 `threading.RLock` + `OrderedDict` 有界 LRU 淘汰（上限 4 / 8 项，逐条淘汰不整表 `.clear()`）。
  3. **M2.5 新增的 `ProductIntelService` 编译缓存**：仅用于避免 HTTP 审核请求重复反序列化方案与发布快照——编译方案缓存（`RLock`，上限 4，键含 `(profile_id, profile_version, profile_updated_at, lexicon_manifest_sha256)`，配置写回调时显式清除旧项）与编译发布缓存（`RLock`，上限 8，键含 `(profile_id, release_id, release_digest, lexicon_manifest_sha256)`）；提供 `service.clear_v4_caches()` 供冷启动基准测试清空上述 3 类缓存。
- **M2 回归验证方式**：① `T6` 8 线程并发压测 `normalize()`（> 32,768 不同输入触发 LRU 淘汰）+ `load_v4_public_lexicon` + `_get_release_target_index`，验证零异常与单线程逐条一致；② 全量通过 M1/M2 pytest 与旧发布摘要回归；③ 授权侧执行 §8.7 三套封存集逐套回归（`sealed_r5`/`confirm_v1/sealed_r3`/`a12_v1`）及 S3/S4/S5 实测对比，专门确认 `_norm_cache` 改 `lru_cache` 与 SQLite 触发器对 S3/S4 热路径无劣化。

---

## 8. 自动化测试、可复现性能方案、无互斥截图与 M2 回归计划

严格遵守规格 §6（2026-12-14 用户裁定）：**验收只用自动化，由验收方（Sol）运行浏览器 E2E 测试、性能测试并核对真实渲染截图，不安排用户实操。**

### 8.1 与规格第 6 节及第 7 节用户裁定逐条对照

| 编号 | 规格 §6 / §7 条款 | 对应设计章节 | 自动化验证方式 |
|---|---|---|---|
| 1 | 6 分节待审队列 + 按属性/品牌/票型/商品数筛选排序 + 行 6 项字段 | §2.2(1)、§5.2(2)、§6.1 | 浏览器 E2E 逐节切换、组合筛选排序与空态重置 + 截图 01–04 |
| 2 | 审批分工（仅有效 CSRF 浏览器非 AI 会话算人工；CLI/脚本/AI 账号按 AI 禁批三类受限项并标「待人抽查」） | §4.1、§5.2(5)、§6.1 | 后端 T1（CLI/脚本/AI 账号 403、禁自报提权、401 身份未知）+ E2E「待人抽查」与人工抽查流 |
| 3 | 展开并排查看 3–5 条代表商品文字片段与图片（直连无 Referer、原生懒加载、坏图占位、不加代理） | §2.2(2)、§2.3、§5.2(3) | E2E 验证 3–5 卡并排、词面高亮、`loading="lazy"`、`referrerPolicy="no-referrer"`、坏图占位重试 + 截图 05 |
| 4 | 批量勾选一键批准、驳回、指定到已有概念（限同属性同品牌域，无多余审批阻力） | §2.2(3)/(4)、§5.2(4)/(5) | E2E 跨页多选、选填理由一键提交、同域过滤断言、500 上限 + 截图 06 |
| 5 | 批准并新建方案级概念（随发布生效、可回滚；多值逐原子对齐；`withdrawn`/回滚再启用/同名再批；核心词表不改） | §3 全节、§5.2(6)、§6.3 | 后端 T4（多值正反例、状态机与部分唯一索引、跨 32 块正反向含中途失败）+ E2E 闭环 + 截图 07；断言 `docs/attr-vocab/` SHA-256 零变 |
| 6 | 页面发布和回滚：精确优先预览/超阈值随机抽样估算→二次确认后台执行与进度→强制等价校验不过不生效展差异→查历史回滚 | §2.2(6)/(7)、§5.2(7)–(9) | 后端 T3（5 类强制校验）+ T5（9 类状态触发器防漂移与估算契约）+ E2E 闭环 + 截图 09–12 |
| 7 | 安全：真实 `nginx → Uvicorn` 代理信任链、身份绑定 CSRF、统一前端封装兼容现有页面、保护原因、维护只读、全留痕 | §4.2–§4.6 | 后端 T2（真实本地 nginx 链路）+ E2E 场景 11（现有页面全写操作 CSRF 回归与续期）+ 截图 08/11 |
| 8 | 速度硬指标（2,000 候选）：首屏 ≤ 1s、筛选/翻页 ≤ 300ms、展开图文 ≤ 1s、500 批量 ≤ 3s | §7、§8.5 | 独立可复现性能脚本冷/热多轮实测 + 最慢筛选排序组合硬断言 |
| 9 | 交互四态分明、防旧请求覆盖新结果、真实浏览器宽/窄视口与浅/深主题截图 | §2.4、§8.4、§8.6 | E2E 网络延迟竞态注入 + 12 张无互斥真实渲染截图逐张核查 |

### 8.2 测试数据制备与开发脱敏副本边界

严禁读取任何封存/评测目录（`/root/attr-sealed*/`、`/root/attr-runs/`、`/root/v4-eval/`、`/root/attr-accept-m2/`、`/root/attr-scale/`）。提供两套定位清晰、权限分离的数据集：

1. **纯合成确定性夹具（可入库、默认自动化验收主力，零真实商品风险）**：
   - **功能夹具 `tests/fixtures/m25_synthetic_fixture.py`**（`seed=20261214`）：全虚构品牌与商品，覆盖全部 6 分节（含 `cross_brand_or_multi`、`disagree`、`abstain`、AI 已批「待人抽查」）、保护规则/R6.5/退役概念拦截用例、**≥ 80 件虚构商品**（跨 3 个 32 条分块，包含标量与多值属性正反例、原先无组 `MISSING` 商品、标准名额外命中商品、零成员声明组、作用域变更商品），以及本地测试服务器托管的静态 SVG 正常图/慢图/403 坏图；
   - **2,111 候选性能基准库生成脚本 `scripts/build_m25_perf_db.py --mode synthetic --seed 20261214 --out /tmp/m25_perf_synth_2111.db`**：纯代码生成 2,111 条虚构候选，复刻开发库 `dev_allowlist_r2` 的属性分布（13 属性、`series` 占 65%）、品牌分布（100 品牌含空域）、6 分节比例、每条 5 条代表样本与均值 ~3.5 KB 文本长度分布，图片指向本地静态夹具图端点。任何机器一键复现**逐字节一致的 SHA-256**。
2. **开发库脱敏副本（可选增强压测，受控本地使用，不入库、不外发）**：
   - 可选 `--mode from-dev-db --source-db <dev_db> --out <local_0600_db>`：保留候选词面、分布、两票、截断文本片段（≤ 160 字符）与图片数量结构（URL 全写本地夹具）；单向加盐哈希替换 `itemKey`/`sourceRecordId`/`crossProductKey`，剔除全部真实外链及非属性业务字段；
   - 写实披露残留间接识别风险（不属于匿名公开集），严禁入库或外发，仅存本地受控目录（父目录 `0700`、DB `0600`），用毕删除。

### 8.3 后端单元、安全（真实 nginx 链）、并发、新概念与强制校验集成测试矩阵

新建 `tests/test_product_intel_v4_m25_*.py`，逐项覆盖全部阻断测试要求：

| 测试组 | 对应阻断 | 必须覆盖的具体用例 |
|---|---|---|
| **T1. 审批分工与防自报绕过** | 二审阻断 1 | ① CLI（`v4_review_cli.py decide`）与 Python 直调无论传何 `--operator`（含 `alice`），均强制按 `ai` 处理：批「分歧 / 跨品牌易混 / 同品牌多去向」三类候选全部拒绝（非零退出 / 异常）、批「一致批准」自动标 `spot_check_status='pending_spot_check'`；CLI 传 `--operator-type` 报参数错误；② HTTP 请求体传 `operatorType: "human"` → 422 `extra_forbidden`；③ `proxy_authenticated` 下 AI 账号（`PRODUCT_HUB_AI_OPERATORS`）即使持有有效 CSRF 会话仍强制判为 `ai`，批三类受限候选返回 403 `ai_approval_restricted_section`，调 `POST /review/spot-check` 返回 403 `ai_spot_check_forbidden`；④ 认证模式未知身份写入 → 401；⑤ 人工有效 CSRF 浏览器会话（认证非 AI 用户 / 本机无认证）在全部 6 分节一键直批（可不填理由）成功、`spot_check_status='not_required'`，且可调 `POST /review/spot-check` 置 `human_verified`。 |
| **T2. 真实 `nginx → Uvicorn` 代理信任链、身份绑定 CSRF 与授权** | 二审阻断 2 | **在真实本地 `nginx` → `uvicorn(proxy_headers=False)` 链路执行**（本机 `/usr/sbin/nginx` 非 root 临时配置起在 `127.0.0.1:<free_port>`，含 `auth_basic` 与 §4.2 全量覆盖头；仅当主机无 `nginx` 二进制时回退等价 TCP 反代夹具，且 Linux 验收机强制断言真 `nginx` 已运行）：① 经 nginx 带外部 `X-Forwarded-For: 203.0.113.10` + Basic Auth `alice` → Uvicorn 看到真实 TCP peer `127.0.0.1` + 密钥匹配，放行并签发绑定 `proxy:alice` 的 `ph_ws_session` 与 `ph_csrf_token`，写请求成功；② 外部走私伪造 `X-Product-Hub-Remote-User` / `X-Product-Hub-Proxy-Secret` / `X-Product-Hub-Auth-Enabled` → 被 nginx 覆盖清空或 401 拦截；③ 绕过 nginx 直连 Uvicorn 回环端口伪造头（无/错密钥）→ 401 且零 `Set-Cookie`，直连 `/_internal/auth/ws-cookie` 伪造 `Auth-Enabled: 0` → 401；④ **CSRF 主体绑定校验**：将 `alice` 的合法 `ph_csrf_token` 放到 `bob` 的已认证会话提交写请求 → 403 `csrf_subject_mismatch`；跨站 `Origin` / `Origin: null` / `Sec-Fetch-Site: cross-site` / 缺失或篡改或过期令牌 → 403；⑤ 伪造/过期/跨用户 `ph_ws_session` Cookie → 401；⑥ 授权 fail-closed（空名单/不在 `REVIEWERS`/`RELEASERS`）→ 403；⑦ 维护态写口 → 503；⑧ 非回环 `local_unauthenticated` 或认证模式缺密钥 → 启动拒绝。 |
| **T3. 强制等价校验不可绕过** | 一审阻断 3（保留） | ① 同步/异步 HTTP 与 CLI 发布/回滚全部强制执行 `verify_release_equivalence_against_full_rebuild`；传 `verifyEquivalence: false` → 422 `extra_forbidden`；② 校验/分块注入失败 → 不切 `active_release_id`、不绑 `decided_release_id`、不激活 `pconcept_*`；③ 失败后保留 `maintenance_job_id`（普通读写 503）；④ 重试发布过校验后才切换与释锁；⑤ 失败锁状态下直接回滚到 `R_old` 并过校验释锁，与 `R_old` 全量重建一致。 |
| **T4. 新概念全路径、多值正反例与 `withdrawn` 状态机** | 二审阻断 5 | ① **多值属性正反例**：正例（未命中词表的 `atom_values` 及 OOV 原子命中 `pconcept_*`，品类/字段/品牌/保护规则均满足）→ 更新 `value`/`values`、保留 `rawValue` 与 `_m1OriginalSlot`、写入账本且双原子命中同概念时组 `hit_count` 仅 `+1`（`A10=0`）、回滚无损还原；反例逐项测错品类、错字段/空字段、缺品牌/品牌冲突/错品牌、受保护 token 缺失（如 `316L` → 非 `316L`）→ 原值不动、槽位对齐 `None`、零账本写入；② **状态机与部分唯一索引**：创建（`staged`）→ 全撤候选（自动 `withdrawn`）→ 新幂等键再批同名（`withdrawn → staged` 复用 `concept_id`、`revision=2`）→ 重放旧幂等键（200 `idempotentReplay=true`）→ 发布 `R2`（`active`）→ 回滚 `R2 → R1`（`withdrawn`）→ 回滚重新启用 `R1 → R2`（`active` 恢复 `R2` 定义）→ 再回滚 `R1` → 新建同名概念扩大品类并发布 `R3`（`active`）→ 在 `staged`/`active` 态尝试新键重名创建 → 409 `duplicate_concept_exists`；③ 跨 3 个 32 条分块（≥ 80 商品）正反向、标准名额外命中、`MISSING` 商品、零成员声明组、第 2 块失败恢复与退役概念名称拦截全过等价校验。 |
| **T5. 触发器驱动 `previewFingerprint` 全状态覆盖、并发与估算模式** | 二审阻断 4 & 6 | ① **9 类状态逐一漂移测试**：预览拿 `previewFingerprint` 后，分别单独改动：(a) `pi_items`（分别测 `commit_v4_chunk` 与既有 `store.save_item`）、(b) `pi_item_observations`、(c) `pi_attr_groups`/`pi_v4_group_totals`、(d) `pi_attr_aliases`、(e) `pi_profiles`/`pi_tree_nodes`/`pi_attributes`/`pi_dataset_bindings`、(f) `pi_v4_release`、(g) `pi_v4_review_candidate`、(h) `pi_v4_profile_concepts`、(i) `pi_jobs`（维护/恢复状态），**9 项变更后用旧指纹调发布/回滚必须全部返回 409 `preview_stale` 且不留维护锁**；缺指纹 → 422；② 候选并发改判（409 `candidate_version_conflict` + `candidateTransitions` 留痕）、幂等重放（200/409）、双线程 `Barrier` 竞争发布（1 胜 1 败 409）；③ **估算预览契约**（如 `exactPreviewMaxItems=20` 跑 80+ 件）：返回 `estimated=true`、精确 `affectedUpperBound`、同快照两次预览 `sampleSeed` 与抽样结果完全一致、分组与 `profileConceptsDiff.added`（额外命中数与样例）均带 `isEstimated=true` 且无 95% 置信误差字段。 |
| **T6. 缩小范围的并发缓存压测** | 非阻断：缓存 | 8 线程并发高密度调用 `V4PublicLexicon.normalize()`（> 32,768 不同词面触发 `lru_cache` 淘汰）、`load_v4_public_lexicon()`、`_get_release_target_index()` 与 `ProductIntelService` 编译缓存，断言零异常、输出与单线程逐条一致、profile 变更后编译缓存立即失效。 |

### 8.4 浏览器端到端测试方案（含现有页面 CSRF 回归，落实二审阻断 3）

沿用既有 `playwright>=1.49.0` 与 `pytest>=8.3.0`（零新增 pip/npm 依赖），在 `tests/e2e/conftest.py` 通过 `pytest_addoption(parser)` 注册全部参数（`--screenshot-dir`、`--perf-db`、`--perf-report`、`--headed`、`--browser-executable`、`--measure-live-images`、`--live-image-urls-file`）。

**统一可复现运行命令**：
```bash
# 1. 前端静态检查与构建（FastAPI 托管 dist-web/）
cd web && pnpm typecheck && pnpm build && cd ..

# 2. 后端单元、安全（含真实 nginx 链）、并发、新概念与 M2 回归
PYTHONHASHSEED=0 pytest tests/test_ws_session_auth.py \
  tests/test_product_intel_v4_m2*.py \
  tests/test_product_intel_v4_m25_*.py -q

# 3. 真实浏览器 E2E 测试（含现有页面 CSRF 回归）+ 生成 12 张无互斥真实截图
PYTHONHASHSEED=0 pytest tests/e2e/test_m25_review_e2e.py \
  tests/e2e/test_product_intel_csrf_regression_e2e.py \
  --screenshot-dir /tmp/m25-accept-screenshots -v

# 4. 生成固定 2,111 候选合成基准库并运行可复现性能验收
PYTHONHASHSEED=0 python scripts/build_m25_perf_db.py \
  --mode synthetic --seed 20261214 --out /tmp/m25_perf_synth_2111.db
PYTHONHASHSEED=0 pytest tests/e2e/test_m25_review_perf.py \
  --perf-db /tmp/m25_perf_synth_2111.db \
  --perf-report /tmp/m25-perf-report.json -v

# 5. （可选，有公网审核网络时按需运行）真实外部图床加载耗时与失败率诊断
python scripts/bench_m25_live_images.py \
  --urls-file /tmp/sample_live_image_urls.json \
  --out /tmp/m25-live-images-report.json
```

**11 组核心真实浏览器 E2E 必测场景**：
1. 队列首屏、6 分节计数切换、行 6 项字段完整、筛选与升降序排序；
2. 组合筛选竞态注入（`page.route` 延迟旧请求 600 ms，断言加载态不误报空结果且旧响应不覆盖新结果）；
3. 行展开 3–5 条代表商品图文并排、词面高亮、`<img loading="lazy" referrerpolicy="no-referrer">` 验证、坏图占位与重试恢复；
4. 「待人抽查」徽章显示、按抽查状态筛选、人工确认抽查通过与改判；
5. 跨页批量勾选一键批准/驳回（无需填理由）、CSRF 请求头携带验证、500 上限前端阻断、幂等重放与并发改判 409 提示；
6. 概念选择器严格同属性同品牌域隔离、跨属性/品牌勾选时按钮禁用；
7. 保护规则 & R6.5 拦截结构化面板与「取消勾选拦截项并重提」；
8. 批准并新建方案级概念闭环（重名与退役词拦截 → 填简短非空理由即可合法新建、无低频额外勾选 → 预览查看额外命中商品与样例 → 后台发布生效 → 组目录可见自定义标记 → 回滚后消失、再回滚重新启用、`docs/attr-vocab/` SHA-256 零变）；
9. 发布预览（精确模式 + 估算模式横幅与「样本估算」标识）、202 后台进度条、终态自动刷新与等价校验失败注入（不切版本、保留维护锁、展示差异、重试与回滚恢复）；
10. 维护态只读横幅（队列可只读浏览、写按钮禁用、直调写口 503）与认证模式用户锁定 / 本机「本机未认证」徽章展示；
11. **现有页面统一 CSRF 写操作回归（`tests/e2e/test_product_intel_csrf_regression_e2e.py`，落实二审阻断 3）**：在真实浏览器中经统一封装 `productIntelApiClient.ts` 完整操作既有页面——① 方案创建/编辑/删除；② 树节点与属性新增/编辑/删除；③ 属性组创建/批准/编辑/删除与别名添加/删除；④ 模型设置面板（`ModelServiceSettingsPanel`）保存配置（`PUT /settings`）与测试连接（`POST /settings/test`）；⑤ 在浏览器中清空 `ph_csrf_token` Cookie 后再次触发写操作，验证封装自动调 `GET /csrf-token` 续期并成功完成写入。

### 8.5 可复现性能基准测试协议

`tests/e2e/test_m25_review_perf.py` 基于固定 2,111 候选合成基准库（输出 DB SHA-256 与 `v4_scale_bench.collect_runtime_environment()` 环境元数据）执行测量：
- **冷态（Cold）**：全新独立 `uvicorn(proxy_headers=False)` 子进程（缓存全空）+ 全新 Chromium 与无缓存 `BrowserContext`，独立记录 `serverStartupMs`、`firstLexiconCompileMs`、`browserLaunchMs`，分别测未预热首请求与 lifespan 预热后冷浏览器首屏；
- **热态（Warm）**：复用进程，每次清前端 SWR 缓存连测 5 轮，记录 `p50`/`p95`/`max`；
- **四项硬指标与最慢组合**：
  1. **队列首屏**（切入页签 → `status` + `candidates` 返回且双 `rAF` 绘制完成）：`cold` 与 `max` 均 **≤ 1,000 ms**；
  2. **切换筛选、翻页**（6 分节互切、最慢深分页末页第 43 页 `offset=2100`、最慢非索引排序 `raw_surface ASC` + 多条件组合、`updated_at DESC`、无结果搜索重置）：全部场景 `cold` 与 `max` 均 **≤ 300 ms**；
  3. **展开代表商品图文**（记录 `textReadyMs` 与视口内可见主图 `visibleImagesReadyMs`；**明确标注本地静态夹具不证明真实外部图床速度**）：`cold` 与 `max` 均 **≤ 1,000 ms**；
  4. **批量 500 条决策**（冷后端首次 500 条批准 + 热态 500 条批准/驳回）：`cold` 与 `max` 均 **≤ 3,000 ms**。
- **失败口径**：任一请求异常、未捕获 `pageerror`/`console.error`、行顺序/条数不符、正常夹具可见图 `naturalWidth === 0` 或任一硬指标超线即 FAIL。

### 8.6 无互斥的 12 张真实渲染截图核查矩阵（落实非阻断：截图）

**核查铁律：互斥弹层与独立失败状态必须各自单独截图，绝不为了压缩文件数而把互斥状态合并到同一文件名，也不能拿文件数替代状态覆盖核查。** 实现方自查与验收方（Sol）终验均须生成并逐张视觉核查以下 12 张真实截图：

| 编号 | 截图文件名 | 视口 | 主题 | 独立覆盖状态与检查重点 |
|---|---|---|---|---|
| 01 | `01_queue_wide_light.png` | 1440×900 | 浅色 | 宽视口队列首屏：6 分节计数、行 6 项字段、「待人抽查」徽章、吸底批量操作栏（选填理由） |
| 02 | `02_queue_wide_dark.png` | 1440×900 | 深色 | 深色语义变量、徽章/状态对比度、无刺眼白块 |
| 03 | `03_queue_narrow_768_light.png` | 768×1024 | 浅色 | 平板窄视口分节横滑、筛选栏折行、内容可读无挤压 |
| 04 | `04_queue_narrow_390_dark.png` | 390×844 | 深色 | 手机窄视口深色卡片行、无整页横向溢出 |
| 05 | `05_row_expanded_media_and_error_light.png` | 1440×900 | 浅色 | 行展开 5 条代表商品图文并排、词面高亮、两票对比与坏图占位重试（天然同屏并排） |
| 06 | `06_modal_concept_picker_dark.png` | 1440×900 | 深色 | **独立截概念选择器弹层**：Portal 挂 `document.body` 无裁切、同属性同品牌域列表、搜索框 |
| 07 | `07_modal_new_concept_light.png` | 1440×900 | 浅色 | **独立截新建概念弹窗**：品类/字段边界、相似概念提醒、无低频额外勾选、简短非空理由 |
| 08 | `08_guard_blocked_panel_light.png` | 1440×900 | 浅色 | **独立截保护规则/R6.5 拦截面板**：逐条结构化中文原因与「取消勾选拦截项并重提」 |
| 09 | `09_modal_publish_preview_exact_light.png` | 1440×900 | 浅色 | **独立截精确发布预览弹窗**：精确变动数、分组明细、新增概念额外命中样例、待人抽查提示 |
| 10 | `10_modal_publish_preview_estimated_light.png` | 1440×900 | 浅色 | **独立截估算预览弹窗**：琥珀色估算横幅（精确上界/样本数/无误差保证局限）、分组与新增概念均标「样本估算」 |
| 11 | `11_publish_fail_and_maintenance_dark.png` | 1440×900 | 深色 | **独立截等价校验失败与维护态**：页头红色只读维护横幅 + 校验失败差异展示 +「重试 / 回滚」（天然同屏） |
| 12 | `12_modal_history_rollback_dark.png` | 1440×900 | 深色 | **独立截历史版本与回滚弹窗**：版本清单、快照查看与「预览并回滚到此版」入口 |

### 8.7 M2 固定旧发布与 S3–S5 回归实测计划

因 M2.5 改动了 `v4_lexicon.py`（仅只读退役名称索引与 `_norm_cache`/`_LEXICON_CACHE` 局部加固）、`v4_m2_release.py`、`v4_grouping.py`、`v4_review_release.py`、`store.py`（`pi_profile_state_seq` 触发器）与路由层，验收方（Sol）在授权侧执行以下**逐套、逐档**回归并完整记录数字：

1. **旧发布不可变摘要回归**：全量通过 `test_product_intel_v4_m1.py`、`test_product_intel_v4_m2_*.py`、`test_attr_eval_suite.py`、`test_ws_session_auth.py`；断言 `rel_m2_309_base`（`a1f09d6a…`）与 `rel_m2_309_cand_v1`（`9198399f…`）的 `release_digest` 逐字节不变。
2. **固定旧发布逐套评测回归（逐套独立汇报，不得仅报合并数）**：
   - **干净封存集 `sealed_r5`（429 条）**：A6（= 0，候选相对基础新增混组 = 0）、A7（≤ 5%）、A10（= 0）；
   - **盲测确认集 `confirm_v1/sealed_r3`（193 条）**：A6（= 0，新增混组 = 0）、A7（≤ 5%）、A10（= 0）；
   - **俗称专用集 `a12_v1`（146 条）**：A6（= 0）、A10（= 0）、A12（精度 ≥ 95%、召回 ≥ 90%、跨品牌串组 = 0、可比对数 ≥ 21）。
3. **纯 CPU 规模与分页回归（重点验证 `_norm_cache` 改 `lru_cache` 与 SQLite 触发器对热路径零劣化）**：
   - **S3**：20 万组下每 32 条块分组 + 账本 CPU 耗时 **≤ 200 ms**（记 p50/p95/max 与斜率）；
   - **S4**：10 万条规模集单进程 CPU 总耗时 **≤ 15 分钟**，3,125 块中 0 块超 200 ms；
   - **S5（逐档记录两档阈值）**：20 万组下浏览/筛选分页 **≤ 50 ms**；全库 `q` 子串搜索：**排除已合并组 ≤ 200 ms**，**含已合并组（接口默认）≤ 600 ms**。

---

## 9. 风险评估与需用户拍板事项

### 9.1 主要风险与缓解措施

| 风险 | 影响 | 缓解措施 |
|---|---|---|
| `local_unauthenticated` 模式无登录身份 | 同机具备本机权限的脚本/进程可主动拿取 CSRF Cookie 伪造同源头、驱动浏览器或直改本地 SQLite | 如实界定本机模式仅防跨站（CSRF）与 CLI/脚本默认越权；多人协作与线上环境强制启用 `proxy_authenticated`（独立 AI 账号、隔离凭据与 DB 文件权限）。 |
| 外部图床可见审核人 IP、随时变更防盗链/限流/失效 | 审核员看不到部分图片或加载慢 | 仅内部审核页直连无 `Referer`（不对外展示）；单图失败展示占位与「重试 / 原图」，绝不阻塞文字判断；提供可选真实图床诊断脚本。 |
| M5 60 万商品极端全局变更预览超交互时长 | 同步全量试算需 5–15 分钟导致超时 | ≤ 20,000 件全部精确；超 20,000 件切入可复现随机抽样（5,000 件），明示精确上界、样本实测与无误差上限保证的局限，新增概念额外命中同步标估算；真正全量重算与校验由后台异步发布完成。 |
| 人工新建语义重复或上下位概念 | 精确重名检查无法拦截，造成分组拆裂 | 表单相似概念提醒引导转指定 + 强制收窄品类/字段边界 + 预览高亮新增概念与额外命中样例 + 审计留痕与随时一键回滚。 |
| 后台发布中途崩溃或重启 | 维护锁残留导致方案锁死 | 启动自动检测无活线程的残留 `running` 任务置为 `failed` 并保留维护锁，引导页面「重试」或「回滚」按并集差额安全恢复并过强制等价校验。 |

### 9.2 需用户拍板的事项（仅列确需用户决定的项）

本设计零新增运行时服务、模型、后端图片代理或 pip/npm 依赖；`deploy` 仓库的 nginx 模板与 `.env` 联动改动归入 **M5 上线阶段**（M2.5 阶段不改 `deploy` 仓库，仅在本地测试中用真实本地 `nginx` 验收全链路）。唯一需用户在 **M5 上线部署 `india` 前**拍板的配置项：

| 编号 | 事项 | 说明与影响 | 默认建议 |
|---|---|---|---|
| **U-1（M5 上线前拍板）** | **确认 `india` 认证部署（`proxy_authenticated`）的线上权限与 AI 独立账号名单** | 认证模式默认 fail-closed：需在 M5 部署 `india` 时指定 `PRODUCT_HUB_REVIEWERS`、`PRODUCT_HUB_RELEASERS` 名单，并为 AI 单独开设 `htpasswd` 账号填入 `PRODUCT_HUB_AI_OPERATORS`（与人工账号物理隔离）。 | 建议在 M2.5 验收通过后、M5 修改 `deploy` 模板上线前由用户拍板具体用户名列表（M2.5 实现与本地验收不阻塞）。 |

---

## 10. 分步实现计划（共 6 步）

| 步骤 | 改动范围 | 核心内容 | 可验证通过标准 |
|---|---|---|---|
| **Step 1：数据迁移、触发器变更序号、退役索引与局部缓存加固** | `product_intel/store.py`、`product_intel/v4_lexicon.py`、`product_intel/v4_m2_release.py`、`product_intel/v4_grouping.py`、`product_intel/v4_review_vote.py`、`product_intel/v4_review_miner.py`、`product_intel/service.py` | ① `pi_v4_review_candidate` 加 7 列与 5 索引；新建 `pi_profile_state_seq` 与覆盖 13 张表的 39 个 SQLite 触发器；新建 `pi_v4_profile_concepts`（3 态 + 部分唯一索引）与 `pi_jobs` 索引；② `V4PublicLexicon` 只读解析 `retired_concepts` 建退役索引，仅将 `_norm_cache` 改 `lru_cache(32768)`、`_LEXICON_CACHE` 与 `_TARGET_INDEX_CACHE` 加 `RLock`+LRU（其余 17 个缓存零改动）；③ 按 §3.3 核对清单的 17 处改造支持 `profileConcepts` 与 `resolve_concept`，并落实多值属性逐原子统一匹配辅助函数与原值/账本契约；④ `ProductIntelService` 编译缓存与启动残留任务恢复检测。 | 迁移幂等、T6 并发压测通过、旧发布摘要逐字节不变、T4 多值正反例通过。 |
| **Step 2：代理信任链、身份绑定 CSRF、授权与防绕过审批分工** | `backend/server.py`、`backend/ws_session_auth.py`、`backend/product_intel_routes.py`、`product_intel/schemas.py`、`product_intel/v4_review_release.py`、`scripts/v4_review_cli.py` | ① `uvicorn.run` 禁用 `proxy_headers=False, forwarded_allow_ips=""`；实现 `PRODUCT_HUB_AUTH_MODE`、真实回环 TCP peer + `X-Product-Hub-Proxy-Secret` 与加固 `PathRewriteMiddleware` 及 `/_internal/auth/ws-cookie`；② 实现 `GET /csrf-token` 与全写口统一 CSRF（含 `subject_hash` 绑定校验）及 `review:read`/`decide`/`release` 授权；③ 落实单一 `operatorType` 权威判定（删 HTTP `operatorType` 与 CLI `--operator-type`，CLI/脚本/AI 账号强制按 `ai` 受限）；④ 升级 `submit_review_decisions`（500 上限、`rowVersion`、选填理由、`candidateTransitions`）与实现 `create_profile_concept_and_approve`（非空理由不设字数下限、无 `lowFrequencyOverride`、3 态与 `withdrawn` 复用）；⑤ 实现 `GET /review/status`、`GET /review/candidates[/{id}]`、`GET /review/concepts`、`POST /review/spot-check`。 | T1、T2（真实本地 `nginx → Uvicorn` 链路）、既有 `test_ws_session_auth.py` 适配全通过。 |
| **Step 3：只读预览、全状态指纹校验与不可绕过等价校验发布/回滚** | `product_intel/v4_review_release.py`、`product_intel/service.py`、`backend/product_intel_routes.py`、`scripts/v4_review_cli.py` | ① 实现单快照只读 `preview_review_release`（绑定 `pi_profile_state_seq.change_seq` 的 `previewFingerprint`、精确优先 ≤ 20,000、超阈值可复现随机抽样且新增概念额外命中同步标估算、零置信区间承诺）；② 发布/回滚生产全入口强制等价校验（`extra="forbid"` 拒 `verifyEquivalence`）、`BEGIN IMMEDIATE` 原子比对 `previewFingerprint`、Path 1d 新概念组反查、回滚同步 `pi_v4_profile_concepts` 3 态与中途失败恢复；③ 实现 202 异步后台执行、`GET /review/releases[/{id}]` 与 `GET /jobs/{id}`；同步适配既有 `test_product_intel_v4_m2_phase_c.py` 走新安全与指纹契约。 | T3（5 类强制校验）、T4（状态机与跨 32 分块正反向含中途失败）、T5（9 类状态逐一防漂移与估算契约）全通过。 |
| **Step 4：统一前端 CSRF 封装、既有页面迁移与审核主队列** | `web/src/productIntelApiClient.ts`、`web/src/ProductIntelView.tsx`、`web/src/ModelServiceSettingsPanel.tsx`、`web/src/productIntelReviewTypes.ts`、`productIntelReviewApi.ts`、`ProductIntelReviewView.tsx`、`ProductIntelReviewRowDetail.tsx`、`desktop.css` | ① 实现共享 `productIntelApiClient.ts`（令牌读取/自动获取/续期/403 单次重试），迁移 `ProductIntelView.tsx`（28 处写）与 `ModelServiceSettingsPanel.tsx`（2 处写）全部调用点；② 实现「批量审核与发布」子页：6 分节、筛选排序、「待人抽查」徽章与筛选、异步四态与竞态防护、SWR 缓存与强制刷新、行展开 3–5 条图文并排（`no-referrer` + 原生 `loading="lazy"` + 坏图占位重试）、吸底批量操作栏（选填理由）与结构化拦截/409 冲突反馈。 | `cd web && pnpm typecheck && pnpm build` 零错零警告；既有页面写操作全部经共享封装携带 CSRF。 |
| **Step 5：前端弹层闭环与维护态降级** | `web/src/ProductIntelReviewModals.tsx`、`ProductIntelReviewView.tsx`、`ProductIntelView.tsx`、`desktop.css` | 实现全部 Portal 弹层：精简概念选择器、新建概念（无低频开关、简短非空理由、相似提醒、品类/字段边界）、精确/估算发布与回滚预览弹窗（诚实估算横幅与新增概念样本估算标识）、202 后台进度轮询（清理与终态刷新分离）、等价校验失败差异展示与重试/回滚、历史版本弹窗、维护态横幅与浅/深主题宽/窄视口适配。 | `cd web && pnpm typecheck && pnpm build` 通过；全部弹层挂 `document.body` 无裁切。 |
| **Step 6：自动化 E2E（含现有页面 CSRF 回归）、可复现性能、12 张无互斥截图与 M2 回归** | `tests/e2e/conftest.py`、`tests/fixtures/m25_synthetic_fixture.py`、`scripts/build_m25_perf_db.py`、`scripts/bench_m25_live_images.py`、`tests/e2e/test_m25_review_e2e.py`、`tests/e2e/test_product_intel_csrf_regression_e2e.py`、`tests/e2e/test_m25_review_perf.py` | ① 随测试注册全部 pytest 参数（零新依赖）；② 跑通 11 组真实浏览器 E2E（含现有页面全部写操作与清空 Cookie 自动续期回归）并逐张自查 12 张无互斥真实渲染截图；③ 在 2,111 合成基准库上跑通冷/热与最慢组合性能硬断言；④ 全量回归 M1/M2 pytest 与旧发布摘要，交付验收方（Sol）在授权侧执行逐套 A6/A7/A10/A12 与 S3–S5 两档阈值终验。 | 全部 pytest/E2E/性能断言通过、12 张无互斥真实截图逐张核查通过、`docs/attr-vocab/`、`docs/attr-spec.md` 与 `deploy` 仓零改动。 |

## 11. 评审附加的实现与验收要求（GPT-6.1 Terra 第三次评审，2026-12-14）

CSRF 范围按用户裁定，只覆盖属性中心，即 `/desktop/product-intel/*`、审核页，以及现有 ProductIntelView、ModelServiceSettingsPanel 共 30 处写调用。其他模块记入待办，在 M5 前处理。以下要求由实现方落实、验收方逐条核查：

1. **代理与既有入口兼容**：§4.2「未经可信代理则 401」按路由边界实现。nginx 表中 `/mcp` 和 favicon 刻意清空了代理密钥，不能被全局 401 误伤。用真实 nginx 分别验证审核 API、WebSocket、MCP、favicon，以及伪造身份头。
2. **CSRF 并发续期**：§4.4 的 GET 自动续期须覆盖以下情形：同时过期、响应乱序、多标签页、换账号、清空 Cookie、并发写。不得出现重试后误报成功，或重复提交。
3. **指纹与实际输入同快照**：预览所用的 profile、候选、发布和商品数据，必须来自同一读快照。发布加锁后重算指纹时，不得使用过期的编译缓存。要逐表测试 INSERT、UPDATE、DELETE，以及迁移重跑、回滚和跨 profile 修改。
4. **触发器与重算事务**：差额重算、失败回滚、恢复时，变更序号须随事务一起提交或回滚。任务进度会频繁更新 pi_jobs，可能导致预览频繁过期，这种情况也要覆盖。按规格完整复测 S3–S5，不能用局部测量代替。
5. **新概念与账本**：覆盖多值命中与拒配、重复原子去重、原槽恢复、零成员声明组、失败恢复、历史版本重新启用，并逐组比对商品成员和 hitCount。
6. **大批量预览**：抽样前的输入顺序必须稳定。页面要明确标出估算，并提示低频组可能未被抽中，不得把样本数显示成全量精确数。
7. **审批分工与留痕**：验证以下情形——三类受限候选，以及分类缺失或异常时的处理；AI 批准后进入待人抽查；人工改判；批量操作的原子回滚；完整记录改判前后的决定。认证部署须隔离 AI 与人工的凭据和数据库写权限。
8. **页面验收**：规格第 6 节要求的以下内容，都要由验收方自动化验证：队列、图文、批量操作、发布与回滚、四项速度指标、宽窄视口与浅深主题截图。

