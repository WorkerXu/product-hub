# Product Hub M2.5 网页批量审核、概念扩展与发布回滚设计

**设计稿，待方案评审（Carbon）与用户确认。** 依据冻结规格 `docs/attr-spec.md`（§§5–7，含 2026-12-14 拍板的 M2.5 验收标准）与已通过验收的 M2 方案 `docs/design/attr-m2-design.md`（§§3、6、8）。代码基线：`product-hub` 分支 `t3/8f0dd596`，提交 `d0fa04b`；公开词表基线 `docs/attr-vocab/v3.0.9/`，M2 正式发布基线 `rel_m2_309_base`（`a1f09d6a…`）与 `rel_m2_309_cand_v1`（`9198399f…`）。[冻结规格](../attr-spec.md) · [M2 方案](attr-m2-design.md)

---

## 1. 目标、边界与实测基线

### 1.1 目标与硬约束遵守

M2.5 在 M2 已实现的纯 CPU 归组、账本、离线复核队列和原地差额重算基础上，交付**网页批量审核与发布工作台**，把人工复核从离线脚本与 Markdown 短表升级为图文并排、批量决策、可控新建 profile 级概念、预览发布、实时进度与一键回滚的闭环，并全程支持**全自动浏览器端到端、性能与真实渲染截图验收**（不安排用户实操）。

| 约束来源 | M2.5 遵守方式 |
|---|---|
| 规格 §5.1–§5.2（固定 9B+4B、不用 Embedding、不加新运行时组件/服务） | M2.5 为纯 CPU + SQLite + 现有 FastAPI + 现有 React 19/Arco/Tailwind 前端；不引入新模型、不引入 Embedding、不新增独立服务/缓存进程/消息队列。 |
| 规格 §5.3（引擎零品类/品牌/材质硬编码） | 队列分节、概念过滤、保护规则、R6.5 与新建概念校验全部由公开词表、profile 属性契约与 release 快照驱动。 |
| 规格 §6 & §7（核心公开词表只读、不改 M2 指标口径） | `docs/attr-vocab/` 与 `docs/attr-spec.md` 绝对只读；新建概念严格限定为 profile 级且随发布快照版本化；空 `profileConcepts` 时旧发布摘要逐字节不变；S3–S5、A6/A7/A10/A12 口径与热路径零退化。 |
| 隔离红线 | 自动化测试仅使用虚构夹具与开发库脱敏副本，不触碰任何封存/评测目录。 |

### 1.2 开发库实测基线（设计估算依据）

实查 `india:/root/attr-dev/m2_r309/store/product_intel.db`（只读查询，批次 `dev_allowlist_r2`，开发允许清单挖掘产出）：

| 观测维度 | 实测结果 | 对 M2.5 设计的关键影响 |
|---|---|---|
| 候选规模 | 共 **2,111** 条候选（覆盖 13 个属性、`series` 占 1,368 条、100 个不同 `brand_scope` 值含 743 条空域） | 精确匹配 2,000 候选规模的速度硬指标测试口径。 |
| 六分节分布 | 一致批准 307、一致驳回 491、分歧 253、跨品牌易混/同品牌多去向 0、预筛排除 1,007、弃权 53（其中 53 条处于 `pending`） | 队列必须支持按 6 分节与 `reviewStatus` 组合切换；分节统计不能每次全表解析 `vote_detail_json`（实测 11.35 ms），应物化索引列 `queue_section`（压至 < 1 ms）。 |
| 代表样本与字节体量 | 100% 候选含 5 条代表样本；`representative_samples_json` 均值 **3,533 B**（最大 4,453 B），两票合计约 **612 B** | 列表页 50 行若内联返回样本将膨胀 ~180 KB；列表查询应新增 `includeSamples=false` 瘦身模式（默认 `true` 保 M2 兼容），展开行按主键单查（SQLite 实测 **0.03–0.49 ms**）。 |
| 外部图片分布与防盗链 | 共 **10,540** 张 `imageRefs`，**100% 为 HTTPS**（零 HTTP 混合内容），分布于 8 个域名，前三大域名占 98.8%：`oss.leixiaoan.com`（4,130）、`imgs.eshetang.com`（4,025）、`productimg.xbiao.com`（2,264）。**实测 `oss.leixiaoan.com` 带 `Referer` 头返回 HTTP 403 Forbidden，不带 `Referer` 返回 HTTP 200**；全部 8 个域名无 `Referer` 时均返回 200。 | 前端图片**必须**设置 `referrerPolicy="no-referrer"` + `loading="lazy"` + `decoding="async"`，浏览器直连即可绕开防盗链 403 且零服务端代理开销。 |
| 编译期词表加载耗时 | 公开词表 3.0.9 `concepts.json` 体积 11.0 MB（9,199 概念），现有 `POST /review/decisions` 每次请求都重读并重新 SHA-256 校验编译，单次请求平白消耗 ~1–2 秒 | 必须在 `ProductIntelService` 内增加按 `(profile_id, profile_version, release_id, release_digest)` 建键的**只读不可变内存缓存**，将概念查询压到 < 15 ms、500 条批量决定压到 < 400 ms。 |

---

## 2. 页面信息架构与交互流程

### 2.1 入口定位与前端模块边界

现有产品情报页 `web/src/ProductIntelView.tsx` 位于 `DesktopApp.tsx` 的「属性中心（`attributes`）」页签下，已有 4 个子标签：`profiles`（方案与字段）、`groups`（属性组与别名）、`discoveries`（新属性发现）、`debug`（试跑与批跑）。

M2.5 接入方式：
1. 在 `ProductIntelView.tsx` 的子标签栏新增第 5 个子标签 **`review`（批量审核与发布）**（位于「属性组与别名」旁，展示当前 profile 待审候选数徽章；同时摘要条 `cf-summary-strip` 由 4 列扩展为 5 列或将待审队列作为核心快捷入口，并支持通过 URL hash/query 或页内直达便于 E2E 定位）。
2. 为避免把已有 4,970 行的 `ProductIntelView.tsx` 继续拉长，M2.5 前端独立拆分为高内聚模块，全部复用既有设计令牌（`desktop.css` 的 `--surface` / `--fg` / `--muted` / `--line` / `--accent` / `--danger` / `--warning` / `--success`、浅/深主题 `body[data-theme="dark"]` + `body[arco-theme="dark"]`）与通用基础控件（`StudioButton`、`StudioSelect`、`StudioPagination`、`OperationNotice`）：
   - `web/src/productIntelReviewTypes.ts`：接口类型、6 分节枚举、错误拦截结构、异步四态类型；
   - `web/src/productIntelReviewApi.ts`：强类型请求封装、统一 503/409/422 解析、`AbortController` 取消与客户端幂等键生成；
   - `web/src/ProductIntelReviewView.tsx`：主容器（维护态横幅、发布条、6 分节切换、筛选/排序栏、表格与分页、跨页勾选状态）；
   - `web/src/ProductIntelReviewRowDetail.tsx`：行展开代表商品图文并排视图、两票对比卡片、图片懒加载与失败降级、大图灯箱（Portal）；
   - `web/src/ProductIntelReviewModals.tsx`：概念选择器弹层（Portal）、新建 profile 级概念弹窗（Portal）、发布预览与后台进度弹窗（Portal）、历史版本与回滚抽屉/弹窗（Portal）。

### 2.2 核心视图线框（ASCII 草图）与交互流程

#### (1) 待审队列主视图（宽视口 1440px）

```text
+---------------------------------------------------------------------------------------------------+
| 属性中心   [方案: V4 全品类属性抽取与分组配置 ▼]   [当前版本: rel_m2_309_cand_v1]  操作者: alice |
|---------------------------------------------------------------------------------------------------|
| [方案与字段]  [属性组与别名]  [*批量审核与发布 (53)*]  [新属性发现]  [试跑与批跑]                  |
+---------------------------------------------------------------------------------------------------+
| 版本与发布栏                                                                                       |
|  生效版本 rel_m2_309_cand_v1 (词表 3.0.9) · 待发布已批 12 条 (含新建概念 1 个)                     |
|                                         [历史版本与回滚]   [刷新]   [预览并发布 (12)]  <-- 唯一主入口|
+---------------------------------------------------------------------------------------------------+
| 分节标签 (按当前筛选动态计数，点击 0ms 切换):                                                       |
| [全部 2111] [一致批准 307] [一致驳回 491] [分歧 253] [跨品牌/多去向 0] [预筛排除 1007] [*弃权 53*] |
+---------------------------------------------------------------------------------------------------+
| 筛选与排序条 (高频集中；低频参数折叠进「更多筛选」):                                                |
| [批次: dev_allowlist_r2 ▼] [审态: 待审 ▼] [属性: 全部 ▼] [品牌: 全部 ▼] [搜索写法/目标...       ] |
| [排序: 商品数高→低 ▼] [更多筛选(票型/商品数区间) ▾]                                     [重置]     |
+---------------------------------------------------------------------------------------------------+
| [☐] | 展开 | 写法               | 品牌          | 属性       | 商品数 | 两票结论 (9B / 4B)       | 建议目标              | 状态 |
|-----+------+--------------------+---------------+------------+--------+--------------------------+-----------------------+------|
| [☑] |  ▸   | 绿水鬼             | 劳力士        | 系列       |    128 | 9B: 潜航者型             | 潜航者型              | 待审 |
|     |      |                    |               |            |        | 4B: 潜航者型 (一致批准)  | (series_rolex_sub...) |      |
|-----+------+--------------------+---------------+------------+--------+--------------------------+-----------------------+------|
| [☑] |  ▾   | PVD(物理气化沉积)..| (无品牌)      | 表壳材质   |     88 | 9B: 弃权                 | 精钢镀金              | 待审 |
|     |      |                    |               |            |        | 4B: 驳回                 | [⚠ 保护规则提示]      |      |
|-----+------+--------------------+---------------+------------+--------+--------------------------+-----------------------+------|
|     |  ▼ 展开面板 (见草图 2)                                                                      |
+---------------------------------------------------------------------------------------------------+
| 第 1 / 2 页 · 共 53 条   [每页 50 条 ▼]                              [上一页] 1 2 [下一页] [跳页]  |
+---------------------------------------------------------------------------------------------------+
```

窄视口（768px / 390px）适配规则：
- 版本与发布栏自动折为两行（版本信息在上，操作按钮组在下）；
- 6 个分节标签改为横向单行可滚动胶囊带（`overflow-x: auto; scrollbar-width: none`），不挤成多行巨高区块；
- 表格在 `< 900px` 下隐藏次要辅助列或转为紧凑卡片式列表行（保留勾选、写法、品牌、属性、商品数、两票结论、建议目标、展开按钮，绝不产生不可读文字挤压或整页横向溢出）。

#### (2) 行展开视图：3–5 条代表商品图文并排 + 两票详情

```text
+---------------------------------------------------------------------------------------------------+
| ▼ 候选详情: PVD(物理气化沉积)涂层   属性: 表壳材质 (case_material)   品牌: 全局   来源: oov        |
|---------------------------------------------------------------------------------------------------|
| 两票对比 (纯文本投票留痕):                                                                         |
| +---------------------------------------------+ +-----------------------------------------------+ |
| | 9B (WeMM-Ecom-9B-FP8): 弃权                 | | 4B (Qwen3-VL-4B-Instruct-FP8): 驳回           | |
| | 理由: 仅写PVD涂层，未指明基底金属材质       | | 理由: PVD为表面处理工艺，非完整表壳材质规格   | |
| | 引证: "PVD(物理气化沉积)涂层"               | | 引证: "PVD(物理气化沉积)涂层"                 | |
| +---------------------------------------------+ +-----------------------------------------------+ |
|---------------------------------------------------------------------------------------------------|
| 代表商品 (5 条，图片懒加载):                                                                       |
| +-----------------+ +-----------------+ +-----------------+ +-----------------+ +---------------+ |
| | +-------------+ | | +-------------+ | | +-------------+ | | +-------------+ | | +-----------+ | |
| | | [ 懒加载图 ] | | | | [ 懒加载图 ] | | | | [ 加载中... ] | | | | [⚠ 加载失败] | | | | [ 懒加载图]| | |
| | |   点击放大  | | | |   1/2  ▸    | | | |  骨架闪烁    | | | | [重试][原图]| | | |   点击放大 | | |
| | +-------------+ | | +-------------+ | | +-------------+ | | +-------------+ | | +-----------+ | |
| | std_sku · 腕表  | | xbiao · 腕表    | | std_sku · 腕表  | | lxa · 腕表      | | std_sku·腕表  | |
| | 字段: 表壳材质  | | 字段: 表壳材质  | | 字段: 表壳材质  | | 字段: 表壳材质  | | 字段: 表壳材质| |
| | 命中:【PVD(物理 | | 命中:【PVD(物理 | | 命中:【PVD(物理 | | 命中:【PVD(物理 | | 命中:【PVD... | |
| | 气化沉积)涂层】 | | 气化沉积)涂层】 | | 气化沉积)涂层】 | | 气化沉积)涂层】 | | 标题: MIDO... | |
| | 标题: MIDO美度..| | 标题: TISSOT... | | 标题: HAMILTON..| | 标题: RADO...   | | [展开全部字段]| |
| +-----------------+ +-----------------+ +-----------------+ +-----------------+ +---------------+ |
| 单条快捷动作 (仅作当前行快捷勾选等价操作，复用同一决策接口): [批准] [驳回] [指定概念] [新建概念]     |
+---------------------------------------------------------------------------------------------------+
```

- 展开面板加载四态：请求中显示骨架卡片（绝不先显示「暂无代表样本」）；成功有样本渲染 3–5 列并排网格（窄屏横向滑动/2 列折行）；成功但样本数为 0 显示「暂无代表商品」；失败显示错误原因与「重试」按钮。
- 规格 §1.2 限文本属性（如表壳材质、贵金属成色、尺寸等）在展开面板右上角仅当属于限文本属性时用一行淡色标签注明「仅文本可据，图片仅供核对商品实物」。

#### (3) 批量操作栏（吸底浮动条）与保护规则拦截反馈

```text
+---------------------------------------------------------------------------------------------------+
| 已选 42 条 (上限 500；支持跨页) [全选本页] [勾选前500条] [清空]                                    |
| 理由: [ 填写审核理由 (必填，至少 2 字)...                    ]                                     |
|             [批准 (42)]  [驳回 (42)]  [指定到已有概念...]  [批准并新建概念...]                     |
+---------------------------------------------------------------------------------------------------+
  * 仅当所选行全部为「同属性且同品牌作用域」时，「指定到已有概念」和「批准并新建概念」可用；
    跨属性/跨品牌勾选时自动置灰并在悬停提示「需勾选相同属性与品牌作用域的候选」。
  * 勾选行中若包含无建议目标（如部分弃权/预筛排除项）的候选，直接点击「批准」会置灰提示或由后端在 `blockedItems` 中以 `missing_suggested_target` 拦截，引导改用「指定到已有概念」或「批准并新建概念」。
  * 若勾选超 500 条，自动拦截并提示「单次批量最多 500 条」。

当提交命中保护规则 / R6.5 / 冲突拦截时，弹出或展开结构化拦截面板:
+---------------------------------------------------------------------------------------------------+
| ⚠ 有 2 条候选被保护规则拦截，整批未提交                                                           |
|  1. 「316L精钢」→ 精钢 (表壳材质): 含受保护规格标识 316l，目标概念不含该规格，禁止上位塌缩          |
|  2. 「双C」→ 某系列 (系列/香奈儿): 命中 R6.5，品牌标志泛称不作系列                                  |
|                                         [取消勾选这 2 条并重新提交 (40)]     [关闭]                |
+---------------------------------------------------------------------------------------------------+
```

#### (4) 概念选择器弹层（React Portal 挂 `document.body`）

```text
+------------------------------------------------------------------------+
| 指定到已有概念                                                    [✕] |
| 作用域锁定: 属性 = 系列 (series) · 品牌 = 香奈儿 (brand_chanel) · 已选 3 条 |
|------------------------------------------------------------------------|
| [🔍 搜索标准名、别名或拼音...                                    ]     |
|------------------------------------------------------------------------|
| 推荐候选 (基于同商品共现与字面相似度):                                  |
|  (●) Classic Flap · 经典口盖包          [推荐]  [公开词表]             |
|      已有别名: CF, 经典翻盖包, 2.55复刻...                              |
|  ( ) Boy Chanel · 乐高包                [推荐]  [公开词表]             |
|------------------------------------------------------------------------|
| 同域全部概念 (共 64 个，已按等价表折叠去重):                            |
|  ( ) 19 Bag · 19手袋                            [公开词表]             |
|  ( ) 22 Bag · 22垃圾袋                          [profile 级·待发布]    |
|  ...                                                                   |
|------------------------------------------------------------------------|
| 审核理由 (必填): [ 确认为香奈儿经典口盖包俗称                        ] |
|                                                [取消]   [确认指定 (3)] |
+------------------------------------------------------------------------+
```

#### (5) 批准并新建 profile 级概念表单（React Portal 挂 `document.body`）

```text
+------------------------------------------------------------------------+
| 批准并新建 profile 级概念                                          [✕] |
| 仅作用于当前方案，随发布生效并可回滚，不修改公开词表。                   |
|------------------------------------------------------------------------|
| 关联候选 (2 条，同域): 「流浪包小号」「Gabrielle 托特」                  |
| 属性 (锁定):           系列 (series)                                   |
| 品牌作用域 (必填):     [ 香奈儿 (brand_chanel) ▼ ] (取自候选品牌并锁定) |
| 新概念标准名 (必填):   [ Gabrielle 流浪包                            ] |
|------------------------------------------------------------------------|
| ⚠ 查重提醒 — 同域发现 2 个相似已有概念 (避免重复造概念):               |
|   · Gabrielle (series_chanel_gabrielle)         [改为指定到此概念]     |
|   · Gabrielle Hobo                              [改为指定到此概念]     |
|------------------------------------------------------------------------|
| 规则与保护校验状态:                                                     |
|   ✓ 通过 R6.5 标志/花纹检查   ✓ 通过品牌名保护   ✓ 通过受保护规格检查  |
|   (若失败此处红色高亮列出具体规则与原因，提交按钮置灰禁用)              |
|------------------------------------------------------------------------|
| 新建理由 (必填，≥ 8 字，说明为何现有词表无法覆盖):                      |
| [ 公开词表缺少该独立子系列，5件代表商品均有明确官方系列名...         ] |
|                                            [取消]  [确认批准并新建概念] |
+------------------------------------------------------------------------+
```

#### (6) 发布影响预览、二次确认与后台执行进度（Portal）

```text
Step 1: 只读影响预览 (POST /review/releases/preview)
+------------------------------------------------------------------------+
| 发布影响预览                                                      [✕] |
| 基线版本: rel_m2_309_cand_v1  →  将生成新版本 (自动编号或自定义 ID)     |
|------------------------------------------------------------------------|
| 规则变更: +11 条批准规则 · ~1 条改向 · +1 个新增 profile 级概念         |
| 预计影响: 扫描 1,420 件 · 命中重算 386 件 · 实际变动 312 件商品         |
| 涉及组:   新增 2 组 · 移除/清空 1 组 · 成员数变化 14 组                 |
|------------------------------------------------------------------------|
| ★ 本次新增 profile 级概念 (1 个，需重点复核):                           |
|   · [系列 / 香奈儿] 某新系列 (pconcept_series_chanel_a1b2c3) · 关联 2 词 |
|------------------------------------------------------------------------|
| 涉及组变化明细 (前 50 组):                                              |
|  属性     | 组名称             | 变化类型 | 原商品数 | 新商品数 | 差值  |
|  ---------+--------------------+----------+----------+----------+-------|
|  系列     | 潜航者型 (劳力士)  | 计数变化 |      412 |      540 | +128  |
|  系列     | 某新系列 [profile] | 新增组   |        0 |       18 |  +18  |
|  表壳材质 | 316L精钢 [pending] | 清空移除 |       12 |        0 |  -12  |
|------------------------------------------------------------------------|
| 发布理由 (必填): [ 批次 dev_allowlist_r2 弃权项终审发布              ] |
| [☑] 我已核对影响商品数、涉及组与新增 profile 级概念，发布期间方案只读    |
|                                              [取消]  [确认后台发布]     |
+------------------------------------------------------------------------+

Step 2: 后台执行进度 (POST /review/releases asyncExecution=true + 轮询)
+------------------------------------------------------------------------+
| 正在后台发布新版本 (维护中，方案普通读写已暂停)                         |
| 阶段 3/6: 分块重算账本 (10 / 13 块 · 已处理 320 / 386 件商品)           |
| [██████████████████████░░░░░░░░] 78%                                   |
| ① 锁定维护窗口 ✓  ② 差额扫描 ✓  ③ 分块重算 ⟳  ④ A10核账  ⑤ 等价校验 ⑥ 生效 |
+------------------------------------------------------------------------+

Step 2-Fail: 等价校验不通过 (不切换版本，保留维护锁并展示差异)
+------------------------------------------------------------------------+
| ✕ 等价校验未通过 — 新版本未生效，当前仍锁定维护态以便排查                |
| 原版本 rel_m2_309_cand_v1 未切换 · 发现 2 处增量与全量重建差异           |
|  · A10 核账: 增量 drift=0, 全量 drift=0                                |
|  · 差异 1: group_meta_mismatch:(series, brand:brand_x, 9f8a...)        |
|  · 差异 2: members_mismatch:(series, brand:brand_x, 9f8a...)           |
|                                  [重试本次发布]  [回滚到上一生效版本]   |
+------------------------------------------------------------------------+
```

#### (7) 历史版本与回滚（Portal 抽屉/弹窗）

```text
+------------------------------------------------------------------------+
| 历史版本与回滚                                                    [✕] |
| 当前生效: rel_m2_309_cand_v1                                           |
|------------------------------------------------------------------------|
| ● rel_20261214_02   [当前生效]   2026-12-14 14:20   操作者: alice      |
|   词表 3.0.9 · 规则 259 条 · profile 概念 1 个 · 摘要 8c1d2e3f...      |
|   理由: 批次 dev_allowlist_r2 弃权项终审发布 · 影响 312 商品           |
|   [查看规则与概念快照]                                                  |
|------------------------------------------------------------------------|
| ○ rel_m2_309_cand_v1             2026-12-14 06:10   操作者: main_chat  |
|   词表 3.0.9 · 规则 247 条 · profile 概念 0 个 · 摘要 9198399f...      |
|   [查看快照]                                        [预览并回滚到此版]  |
|------------------------------------------------------------------------|
| ○ rel_m2_309_base                2026-12-14 02:20   操作者: system     |
|   词表 3.0.9 · 规则 0 条 · profile 概念 0 个 · 摘要 a1f09d6a...        |
|   [查看快照]                                        [预览并回滚到此版]  |
+------------------------------------------------------------------------+
  点击「预览并回滚到此版」→ 复用同一只读影响预演弹窗 (mode="rollback")，展示将移除的规则/profile 概念
  与预计回退的商品/组明细 → 二次确认 → 后台执行回滚 + 等价校验 → 展示进度并自动刷新页面。
```

#### (8) 维护态视图（跨子标签顶部持久横幅 + 页面只读）

```text
+---------------------------------------------------------------------------------------------------+
| ⚠ 方案维护中 (只读模式)：正在执行发布任务 pijob_9a1b2c3d (阶段: 分块重算 78%)   [查看进度]         |
+---------------------------------------------------------------------------------------------------+
  - 若维护任务为 running/queued：页头显示蓝色/琥珀色维护横幅 +「查看进度」按钮；
    审核队列允许只读翻页与展开查看（allowDuringMaintenance=true），但勾选框、批量批准/驳回/指定/新建、
    发布按钮、历史回滚按钮全部禁用并提示「维护期间只读」；
    属性组与试跑等普通读写子页遇到 503 时显示统一的「维护中，暂停读写」友好态，不弹红框堆栈错误。
  - 若维护任务为 failed（例如等价校验不通过或进程中断）：页头显示红色警告横幅，说明失败原因（含校验差异入口），
    保持普通审核决定只读禁用，仅开放「查看失败详情 / 重试发布 / 回滚至上一有效版本」两个受控恢复入口。
```

### 2.3 外部图片加载、懒加载与降级策略

基于第 1.2 节对开发库 10,540 张真实图片的实测结果，采用**浏览器直连 + 无 Referer + 原生懒加载 + 卡片级失败降级**方案：

1. **怎么加载**：
   - 前端直接渲染 `<img src={url} loading="lazy" decoding="async" referrerPolicy="no-referrer" alt={...} />`。
   - 仅允许 `https://`、本测试站点相对路径（`/test-fixtures/...`）或 `data:image/`（用于单测夹具）；拒绝 `javascript:` 或非预期协议。
   - **关键依据**：实测占比 39.2% 的最大图床 `oss.leixiaoan.com` 在携带 `Referer` 时返回 `403 Forbidden`，设置 `referrerPolicy="no-referrer"` 后全部 8 个真实域名均返回 `200 OK`，且 100% 为 HTTPS，无混合内容阻塞。
2. **怎么懒加载**：
   - 双层懒加载：① 行未展开时不请求 `representativeSamples`，页面 DOM 中零图片节点；② 展开某行后，每张代表样本卡片先挂载固定 `aspect-ratio: 1 / 1` 容器，仅渲染当前主图（默认索引 0，多图提供 `1/N` 切换按钮，避免 5 样本 × 多图并发放大），结合原生 `loading="lazy"` 与视口内 `IntersectionObserver`（宽屏 5 张横排或窄屏横向滚动时，只加载进入可视区域 + 120px 缓冲区的图片）。
3. **失败怎么降级**：
   - 渲染四态：`loading`（灰底骨架闪烁）→ `loaded`（平滑淡入，支持点击打开 React Portal 灯箱大图）→ `slow`（超过 6 秒未完成时底部浮出轻量提示「加载较慢」+「重连」但不中断当前请求）→ `error`（`onError` 触发，显示破图图标 +「图片无法加载」+「重试」按钮重新挂载带 `?retry=k` 或新建 Image 探测 +「新窗口打开」`<a target="_blank" rel="noopener noreferrer">` +「复制链接」）。
   - 图片失败绝不影响同卡片内的文字片段、字段标签与高亮词面展示。
4. **是否经后端代理或缓存，及理由**：
   - **M2.5 默认不走后端代理、不新增服务端图片缓存**，理由四点：
     1. **硬约束（规格 §5.2）**：不新增运行时代理服务或磁盘/Redis 图片缓存组件；
     2. **延迟更低**：真实图床（阿里云 OSS 杭州、乐销安、腕表之家、奢堂）均在中国大陆 CDN，后端服务器 `india` 实测回源 HEAD 耗时 1.0–1.9 秒（跨境绕路），而审核员浏览器直连 CDN 可直接命中边缘节点并复用浏览器原生 HTTP 缓存（如 `productimg.xbiao.com` 带 `Cache-Control: max-age=604800`）；
     3. **安全性**：避免在后端暴露通用 URL 抓取代理引入 SSRF / DNS Rebinding / 内网探测面；
     4. **可测试性**：自动化 E2E 与性能测试中，脱敏副本将 `imageRefs` 指向隔离测试服务器自带的本地静态夹具图端点，100% 零外网依赖且稳定复现加载成功、慢加载与 404/403 降级场景。
   - 若未来出现必须内网离线看图的新需求，可在后续里程碑作为需审批扩展增加白名单域名代理，不在 M2.5 引入。

### 2.4 页面通用规范逐条落地

| 规范维度 | M2.5 具体落地方案 |
|---|---|
| **异步状态四态分明** | 队列、行展开详情、概念选择器、发布预览、历史版本均维护显式状态机 `phase: "idle" \| "loading" \| "ready" \| "error"`（由 React state 驱动渲染，绝不依赖 ref 驱动视图）。`loading` 期间显示骨架/加载指示，**严禁在请求未完成前显示「无结果」**；`ready` 且列表为空时按是否启用筛选区分「当前筛选无匹配（含一键重置）」与「当前分节暂无待审候选」；`error` 显示真实错误原因并提供「重试」。 |
| **竞态防护** | 每次队列查询、行展开、概念搜索、预览请求均创建独立 `AbortController` 并递增请求代际号 `requestSeqRef.current`；筛选/分节/翻页切换时先 `abort()` 过时请求，响应返回时核对 `seq === requestSeqRef.current && profileId === currentProfileId`，旧响应直接丢弃，绝不覆盖新结果。搜索输入框仅做 150 ms 防抖，其余筛选/分节/翻页 0 ms 即时触发。 |
| **缓存与强制刷新** | 队列元数据（`status`/`facets`）与已展开候选详情（LRU 100 条）采用 **stale-while-revalidate**：按 `(profileId, batchId, releaseId)` 分桶建缓存键防跨方案串用；先展示仍可用数据同时后台静默刷新，顶部提供明确的「刷新」按钮强制绕过缓存；任何决定、新建概念、发布或回滚完成后立即失效相关缓存。 |
| **轮询与终态刷新分离** | 发布/回滚后台任务轮询（800 ms）仅管理 `pollTimerRef`；`useEffect` cleanup 只清除下一次轮询定时器，**绝不中止**任务进入终态（`completed`/`failed`）时发出的 `refreshAllAfterJobSettled()` 后续拉取请求（使用独立生命周期控制），保证任务结束后页面自动刷新版本号、队列与维护态，无需手动刷新。 |
| **弹层挂载（Portal）** | 所有弹层——概念选择器、新建概念表单、发布预览与进度弹窗、历史版本抽屉、图片灯箱、Arco `StudioSelect` 下拉（`getPopupContainer={() => document.body}`）——一律通过 React `createPortal(..., document.body)` 挂载，杜绝被 `.pi-card` / `.pi-table-wrap` 的 `overflow` 或祖先 `transform` 裁切。 |
| **布局层级与极简文案** | 高频动作（6 分节切换、属性/品牌筛选、勾选批量批准/驳回/指定/新建、发布主按钮）置于首屏主视图；低频筛选（票型细类、商品数上下限）收进默认折叠的「更多筛选」；原始 JSON/投票摘要 hash 放进展开详情的折叠区；每类操作仅留一个主入口。文案直接写动作与对象（如「批准」「驳回」「指定概念」「批准并新建概念」「预览并发布」），不写实现术语（不写 SQLite、OOV、chunk、SHA-256 等黑话），风险提示仅在命中保护规则/新建概念/维护态时用单行短句出现。 |
| **键盘操作与焦点管理** | 列表支持 `↑/↓` 移动行焦点、`Space` 勾选、`Enter` 展开/折叠代表商品；所有弹层打开时自动聚焦首控件、`Tab` 焦点环闭、`Esc` 关闭并把焦点归还触发按钮；提交中按钮显示加载态并禁用防双击。 |

---

## 3. 「批准并新建 profile 级概念」后端设计

### 3.1 数据模型与版本化方式

核心原则：**公开词表目录（`docs/attr-vocab/`）绝对只读，页面与任何 API 均不得改写磁盘文件；profile 级概念归属单个 `profile_id`，通过不可变发布快照 `pi_v4_release.snapshot_json` 实现版本化与回滚。**

1. **独立命名空间与确定性 ID**：
   - 所有 profile 级概念 ID 强制前缀 `pconcept_`：
     `pconcept_{attr_code}_{brand_slug_or_global}_{sha256_12}`
     其中 `sha256_12 = sha256(f"{profile_id}|{attr_code}|{rep_brand_scope}|{norm_canonical_name}")[:12]`。
   - 好处：① 从 ID 前缀即可绝对区分公开词表概念与 profile 级概念；② 同 profile 同属性同品牌域同标准名天然幂等，不会因重试造出重复概念 ID。
2. **草稿/登记表 `pi_v4_profile_concepts`**（完整 DDL 见 §6.2）：
   - 在提交「批准并新建概念」时落表，初始状态 `status = 'staged'`，`introduced_release_id = NULL`；
   - **生效边界**：在正式执行发布（`POST /review/releases`）之前，`staged` 概念**仅对审核页可见**（例如允许把后续相似候选也指定到这个刚建好的 `staged` 概念），**绝不影响在线分组、账本和商品**。
3. **版本化冻结进 `pi_v4_release.snapshot_json`**：
   - 发布冻结新版本时，汇总「基线发布快照已有的 `profileConcepts`」与「本次待发布已批准候选所引用的 `staged` `profileConcepts`」，写入新快照的 `snapshot_json["profileConcepts"]`（按 `conceptId` 字典序排列）：
     ```json
     {
       "conceptId": "pconcept_series_chanel_a1b2c3d4e5f6",
       "attrCode": "series",
       "canonicalName": "示例独立新系列",
       "normalizedCanonicalName": "示例独立新系列",
       "brandScope": "brand_chanel",
       "applicableCategories": ["箱包"],
       "granularity": "entity",
       "provenance": "review_ui:pijob_xxx",
       "sourceCandidateIds": ["cand_001", "cand_002"],
       "createdOperator": "alice",
       "createdReason": "公开词表未收录该品牌独立产品线...",
       "createdAt": "2026-12-14T10:00:00Z"
     }
     ```
   - **向后兼容零漂移铁律**：在 `compile_m2_release` 构造 `canonical_snapshot` 时，**仅当 `profileConcepts` 非空时才输出 `"profileConcepts"` 键**（与现有 `brandOnlySurfaces`、`protectedFeaturePatterns` 处理一致）。因此，所有不含 profile 概念的 M2 既有发布（`rel_m2_309_base`、`rel_m2_309_cand_v1`）的 `release_digest` **逐字节保持不变**！
   - **自动伴生规则与声明组**：发布汇编器自动为每个活跃 `profileConcept`：
     - 生成一条 `ruleKind = "official"` 的 `approvedRule`（`surface = canonicalName`，`targetConceptId = pconcept_...`，`brandScope = brand_scope`），使新概念自身标准名也能在分组阶段直接命中；
     - 生成一条 `declaredGroup`（`targetConceptId = pconcept_...`，`valueType = "coarse"` 或 `"concept"`，`scopeKey = "brand:<rep_brand>"` 或 `""`），纳入声明组目录管理与 A10 对账；
     - 同时把勾选关联的全部候选词面作为 `synonym`/`nickname` 规则指向该 `pconcept_...`。
4. **运行时隔离（绝不污染共享 `V4PublicLexicon`）**：
   - `CompiledM2Release` 新增只读字段 `profile_concepts_by_id: Mapping[str, V4ConceptEntry]`（`V4ConceptEntry` 复用现有冻结 dataclass，`export_global_key=False`，`brand_scopes=(brand_scope,)` 若非空）和统一方法：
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
   - 无 `profile_concepts_by_id` 时该方法与原 `lex.concepts.get(rep)` 等价（单次 dict lookup，O(1) 零热路径开销）；公开词表 `V4PublicLexicon` 始终保持不可变且可跨 release 安全共享。

### 3.2 与等价表、保护规则、R6.5、品牌作用域的关系

| 交互机制 | 明确契约与编译/校验逻辑 |
|---|---|
| **与公开等价表（`equivalence_map`）** | ① `pconcept_*` **严禁**出现在公开 `equivalence.json` 或 `snapshot.equivalenceTable` 的任意一侧（`compile_and_validate_equivalence_table` 显式拒绝 `pconcept_` 前缀），防止私有概念改动公开等价折叠；② 创建前强制查重：用 `lex.normalize(canonical_name, attr_code)` 与同属性同品牌域下**全部公开概念（含等价折叠后的代表概念及全部同义词）、公开已退役概念（`lex.retired_concept_ids`）、已有 active/staged profile 概念**比对，命中即硬拒绝（HTTP 409 `duplicate_concept_exists`），引导用户改为「指定到已有概念」。 |
| **与保护规则（`_passes_protected_feature_guard`）** | ① 对 `granularity in ("specific", "composite")` 属性（材质/表壳/表圈/表带材质/贵金属/机芯类型等），**逐条候选**检查候选 `rawSurface` 提取的受保护 token（牌号/成色/合金/代际，如 `316L`、`904L`、`18K`、`925`、`750`、`PVD`）必须全部包含在新概念 `canonicalName` 自身的受保护 token 集合内——彻底阻止通过新建泛化概念（如建「精钢」吞并「316L精钢」）绕过上位塌缩保护；② 若 `canonicalName` 与公开词表概念构成受保护规格上下位冲突，且批量候选含不同规格词面，直接 422 拦截并返回 `blockedItems`。 |
| **与 R6.5（品牌标志与花纹不作系列）** | 当 `attr_code == "series"` 且 `lex.has_r65` 时，对新概念的 **`canonicalName`** 以及 **每一条关联候选的 `rawSurface`** 均执行 `lex.is_r65_non_series(..., brand_concept_id=rep_brand)`；同时执行 R6.3 品牌名本身检查、R3.2 占位符检查与纯数字/型号格式检查。命中任何一条立即返回 HTTP 422（`code: "r65_non_series_blocked"`），绝不允许用「新建概念」把标志泛称或通用花纹强塞进系列。 |
| **与品牌作用域（`brandScope`）** | ① 品牌限定属性（如 `series` 或 profile `scopeAttrCodes` 含 `brand`）**强制**要求合法的在役公开品牌 ID `brandScope`，且所有关联候选必须具有完全一致的 `brandScope`（缺品牌或跨品牌直接 422）；新建概念的 `export_global_key` 恒为 `False`，组 `scopeKey = "brand:<rep_brand>"`，永不跨品牌串组；② 非品牌限定属性（如 `bag_style`, `material`, `buckle_type`）允许 `brandScope = ""`（全局）或指定品牌（仅限该品牌域命中）；③ 禁止在页面新建 `category`、`brand`、`color`（冻结 16 大类）及全部 10 个开放数值/型号属性的概念。 |

### 3.3 生命周期与回滚语义

1. **草稿撤销（发布前）**：`staged` 概念尚未写入任何 `pi_v4_release`，用户可对关联候选重新执行「驳回」或「指定到已有概念」；当某 `staged` 概念不再被任何未发布 `approved` 候选引用时，后端自动将其 `pi_v4_profile_concepts.status` 置为 `withdrawn`（仍保留留痕行，不物理删除）。
2. **发布生效**：发布 `R_new` 成功后，原子事务内将本次冻结的 `staged` 概念更新为 `status = 'active'`、`introduced_release_id = R_new`，并将关联候选的 `decided_release_id` 设为 `R_new`。
3. **回滚到历史版本 `R_old`**：
   - `R_old` 的不可变快照中不包含 `R_new` 新建的 `pconcept_*`、其 `approvedRules` 与 `declaredGroups`；
   - `compute_release_diff(R_new, R_old)` 除对比 `approvedRules` 和 `declaredGroups` 外，新增对比 `profileConcepts`（产出 `profileConceptsAdded` / `profileConceptsRemoved`）；凡属于 `profileConceptsRemoved` 的组与观察都会进入 `_find_affected_item_keys_conn` 的反查范围；
   - 反向差额重算按 `R_old` 重投所有受影响商品：原先落入 `pconcept_*` 组的商品自动退回 `R_old` 下的原组或 `pending_oov` / `MISSING`；`_reconcile_and_audit_conn` 取消该组的 `declared_in_release_id` 标记并在观察引用清零后自动清理 0-hit 动态组和别名；
   - **保留审计与可前滚**：回滚不删除 `pi_v4_release` 快照、`pi_v4_profile_concepts` 登记行和 `pi_v4_review_candidate` 历史决定（严格遵守 M2 §6.2）；随后仍可随时前滚切回 `R_new`，且正反向均通过全量 CPU 重建等价校验（A10 = 0）。

### 3.4 保证封存评测不受影响的四重隔离

封存评测的真值钉在 **3.0.7**，A6/A7/A12 评分折叠使用出题方复核的 **3.0.9 等价表**。M2.5 通过四重隔离确保封存评测完全不受影响：
1. **资产只读隔离**：`docs/attr-vocab/v3/`（3.0.7）、`docs/attr-vocab/v3.0.9/`（含 `equivalence.json`）及所有封存目录在 M2.5 运行时零写权限、零写路径；`pconcept_*` 只存在于指定工作库的 SQLite。
2. **命名空间与等价表隔离**：`pconcept_*` 绝不写入公开词表或公开等价表，不影响 3.0.7/3.0.9 公开概念 ID 的任何折叠映射。
3. **发布快照不可变与摘要零漂移**：M2 已验收的冻结快照（`rel_m2_309_base`、`rel_m2_309_cand_v1`）不可篡改且空 `profileConcepts` 时摘要逐字节不变；评测进程显式传入冻结的 `--m2-release` 文件，永远不会隐式读取工作库中页面新建的 `pconcept_*`。
4. **评分器反向约束**：即使未来人工把含 `pconcept_*` 的新发布拿去离线评测，评分器仍严格对照 3.0.7 真值 + 3.0.9 公开等价表打分；`pconcept_*` 不被视为任何公开真值概念的等价体，若错误造概念抢走已有真值商品的归属，A7/A12/A2 指标会直接扣分，不会造成评分放水。

### 3.5 防滥用与防绕过审核的 6 道硬护栏

| 护栏 | 机制 | 阻断对象 |
|---|---|---|
| 1. 强绑定审核队列 | 不设独立「任意新建概念」入口；必须勾选审核队列中 ≥ 1 条同属性同品牌域候选发起；默认要求关联候选去重商品总数 ≥ 2（单件商品需额外勾选「低频特例确认」并在留痕中标记 `lowFrequencyOverride: true`） | 凭空造词、为一两条孤立噪声商品造概念 |
| 2. 属性白名单 | 服务端硬阻断 `category`、`brand`、`color`（冻结 16 大类）及全部 10 个开放数值/型号属性 | 破坏品类路由、品牌锚点、16 色口径与硬参数契约 |
| 3. 实时查重 + 硬拦截 | 表单输入时实时调用 `GET /review/concepts` 展示相似已有概念 Top 5（支持一键转「指定到已有概念」）；服务端提交时对公开词表/等价词/退役词/已有 profile 概念的 R9.1 归一化重名执行 409 硬拒绝 | 绕过概念选择、重复造同义概念、复活 R6.5 退役概念 |
| 4. 保护规则与 R6.5 联防 | 强制执行 `_passes_protected_feature_guard`、R6.5 非系列检查、R6.3 品牌名检查、R3.2 占位词检查与品牌作用域一致性检查 | 借新建概念偷渡标志/花纹词、上位塌缩、跨品牌串组 |
| 5. 理由必填 + 发布预览高亮 | 理由至少 8 字必填；在发布预览弹窗中单列「本次新增 profile 级概念」高亮区块，发布二次确认需勾选确认 | 混在大批普通同义词中夹带私货、无审计依据造词 |
| 6. 全留痕 + 随发布可回滚 | 记操作者（含服务端身份来源）、时间、理由、幂等键、基线版本与关联候选；发布前不生效，发布后支持一键回滚到任一历史版本 | 无法追溯责任人或出错无法撤回 |

---

## 4. 安全、操作者身份与完整留痕

### 4.1 操作者身份来源（复用现有会话机制）

经核查现有代码（`backend/ws_session_auth.py`、`backend/server.py:3686–3742`、`deploy/src/deploy_tool/templates.py:150–236`），Product Hub 已具备两套部署态鉴权路径：
1. **生产 / nginx 反代模式**：nginx 通过 `auth_basic` 认证用户后，仅在 `location /` 向本地 FastAPI 注入可信请求头 `X-Product-Hub-Remote-User: $remote_user`（并在无认证路径主动清空该头防伪造）；`PathRewriteMiddleware` 据此签发 HMAC-SHA256 签名的 `HttpOnly; SameSite=Lax` Cookie `ph_ws_session`（`WsSessionCookieManager`，绑定 `username` 与过期时间）。
2. **本机开发 / 离线单机测试模式**：直连 `127.0.0.1:8765`，无 nginx 反代头与签名 Cookie。

M2.5 新增统一的服务端解析函数 `resolve_review_operator(request: Request, body_operator: str | None = None) -> tuple[str, str, bool]`，返回 `(operator, operator_source, operator_locked)`，**严格按以下优先级判定**：

| 优先级 | 条件 | 最终留痕 `operator` | `operatorSource` | `operatorLocked` | 防伪造语义 |
|---|---|---|---|---|---|
| 1（最高） | 请求来自可信回环地址（`127.0.0.1` / `::1` / `testclient`）且 `X-Product-Hub-Remote-User` 非空 | 请求头值（**强制忽略请求体自填值**） | `"nginx_remote_user"` | `true` | 生产环境无法通过篡改 JSON body 冒充他人审批 |
| 2 | `Cookie: ph_ws_session` 经 `app.state.ws_cookie_auth.verify_token()` 验签通过 | Cookie 内 `username`（**强制忽略请求体自填值**） | `"ws_session_cookie"` | `true` | 反代会话续期内同样不可伪造 |
| 3（无反代鉴权时） | 请求体传入非空 `operator`（保留 M2 CLI/单测兼容，或本机无鉴权页面确认的署名） | `body_operator.strip()` | `"request_body"` | `false` | 显式标注来源为非鉴权请求体，审计可区分 |
| 4（兜底） | 无上述身份且请求体为空 | `os.environ.get("PRODUCT_HUB_DEFAULT_OPERATOR") or f"local:{getpass.getuser()}"` | `"local_default"` | `false` | 本机单人开发零配置可用且不留空操作者 |

- `GET /review/status` 将 `currentOperator`、`operatorSource`、`operatorLocked` 返回给前端；当 `operatorLocked = true` 时，前端所有表单与确认弹窗只读展示当前登录用户名，不提供编辑框。

### 4.2 保护规则与冲突拦截的结构化原因返回

改造 `submit_review_decisions` 与新增 `create_profile_concept_and_approve`：校验循环不再遇到第一条违规就中断抛泛化字符串，而是在单次事务校验中收集**全部违规候选**，若非空则整批原子回滚并抛出携带结构化明细的 `ReviewValidationError` / `ReviewConflictError`（HTTP 422 / 409）：

```json
{
  "detail": {
    "code": "review_rules_blocked",
    "message": "有 2 条候选被保护规则或作用域约束拦截，整批未提交。",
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
        "reason": "候选写法含受保护规格标识「316l」，目标概念「精钢」不包含该规格，禁止上位塌缩。",
        "meta": { "missingTokens": ["316l"] }
      }
    ]
  }
}
```

### 4.3 全操作留痕矩阵

| 操作 | `pi_jobs.dataset_name` | `pi_jobs.rule_id`（幂等/版本键） | 必填留痕字段（`job_params_json` + 业务表同步写入） |
|---|---|---|---|
| 批量决定（批准/驳回/指定） | `v4_review_decision` | `idempotencyKey` | `operator`, `operatorSource`, `decidedAt`, `reason`, `baseReleaseId`, `idempotencyKey`, `requestFingerprint`, `action`, `targetConceptId`, `candidateIds`, `updatedCount`, `unchangedCount` |
| 批准并新建 profile 级概念 | `v4_profile_concept_create` | `idempotencyKey` | 上述全部字段 + `conceptId`, `attrCode`, `canonicalName`, `brandScope`, `lowFrequencyOverride`（同时写入 `pi_v4_profile_concepts`） |
| 发布新版本 | `v4_release_publish` | `toReleaseId`（`job_params_json` 另存 `idempotencyKey` 并建幂等查找索引） | `operator`, `operatorSource`, `startedAt`, `finishedAt`, `reason`, `idempotencyKey`, `fromReleaseId`, `fromReleaseDigest`, `toReleaseId`, `toReleaseDigest`, `publishedCandidateIds`, `addedProfileConceptIds`, `scannedItems`, `affectedItems`, `actuallyChangedItems`, `memberDiff`, `countDiff`, `audit`, `equivalenceCheck`, `verificationFailed` |
| 回滚历史版本 | `v4_release_rollback` | `toReleaseId` | 同发布（`operation="rollback"`，记录回滚前后的 `fromReleaseId` → `toReleaseId`、移出/恢复的规则与 profile 概念数、`equivalenceCheck`） |

---

## 5. 后端接口清单与契约

所有接口沿用现有前缀 `/desktop/product-intel`（前端经 `PathRewriteMiddleware` 调用 `/api/actuator/desktop/product-intel/*`）。

### 5.1 接口总览（复用 / 扩展 / 新增）

| 序号 | 方法与路径 | 状态 | 核心用途 | 维护期行为 |
|---|---|---|---|---|
| 1 | `GET /review/status` | **新增** | 返回生效版本、维护任务态/实时进度、待发布数、分节计数、筛选项 facets、当前操作者身份 | **允许只读**（200） |
| 2 | `GET /review/candidates` | **已存在，向后兼容扩展** | 待审队列分页查询，支持 6 分节、属性/品牌/票型/商品数筛选与多字段排序、`includeSamples=false` 瘦身 | 默认 503；`allowDuringMaintenance=true` 时只读返回 200 |
| 3 | `GET /review/candidates/{candidate_id}` | **新增** | 单条候选完整详情（含 3–5 条代表样本图文引用、完整两票与冲突明细） | 默认 503；`allowDuringMaintenance=true` 时只读返回 200 |
| 4 | `GET /review/concepts` | **新增** | 概念选择器与新建查重接口，严格限制同属性、同品牌作用域，支持中英/拼音搜索与推荐置顶 | **允许只读**（200） |
| 5 | `POST /review/decisions` | **已存在，向后兼容扩展** | 批量批准/驳回/指定到已有概念（HTTP 上限 500 条），返回结构化拦截明细与服务端权威操作者 | **503 拒绝写** |
| 6 | `POST /review/concepts` | **新增** | 原子执行「新建 profile 级概念 + 批量批准关联候选」（上限 500 条），强制查重/R6.5/保护规则校验 | **503 拒绝写** |
| 7 | `POST /review/releases/preview` | **新增** | 只读影响预演（支持 `mode: "publish" \| "rollback"`）：零写入扫描预计改动商品数、涉及组与新增概念 | running 时 409；failed 锁定恢复预览允许只读 |
| 8 | `POST /review/releases` | **已存在，向后兼容扩展** | 冻结发布与原地重算；新增 `asyncExecution`（页面传 `true` 返回 202）、`verifyEquivalence`、`idempotencyKey`、`previewFingerprint` | running 时 409；failed 时可接管重试 |
| 9 | `GET /review/releases` | **新增** | 查看历史不可变版本列表（含规则数、profile 概念数、操作者、理由、发布统计） | **允许只读**（200） |
| 10 | `GET /review/releases/{release_id}` | **新增** | 查看指定历史版本的完整摘要（规则列表、profile 概念、与当前版本的差异摘要） | **允许只读**（200） |
| 11 | `POST /review/releases/{release_id}/rollback` | **已存在，向后兼容扩展** | 回滚到指定历史版本；新增 `asyncExecution`、`verifyEquivalence`、`idempotencyKey` | running 时 409；failed 时可接管回滚恢复 |
| 12 | `GET /jobs/{job_id}` | **已存在，字段增强** | 轮询后台发布/回滚任务进度（阶段、已处理块数/商品数、等价校验结果与差异） | **允许只读**（200） |

### 5.2 关键接口请求与响应契约

#### 1) `GET /review/status`（新增）
- **查询参数**：`profileId`（必填）、`batchId`（可选）、`reviewStatus`（可选，默认 `pending`）。
- **响应（200 OK）**：
  ```json
  {
    "profileId": "prof_4b8f5f6c89",
    "profileVersion": 1,
    "activeReleaseId": "rel_m2_309_cand_v1",
    "activeRelease": {
      "releaseId": "rel_m2_309_cand_v1",
      "releaseDigest": "9198399f...",
      "lexiconVersion": "3.0.9",
      "approvedRuleCount": 247,
      "profileConceptCount": 0,
      "createdAt": "2026-12-14T06:10:00Z"
    },
    "maintenance": {
      "inMaintenance": false,
      "maintenanceJobId": null,
      "job": null
    },
    "operator": {
      "currentOperator": "alice",
      "operatorSource": "nginx_remote_user",
      "operatorLocked": true
    },
    "pendingPublish": {
      "approvedCandidateCount": 12,
      "stagedProfileConceptCount": 1
    },
    "sectionCounts": {
      "all": 53,
      "agree_approve": 0,
      "agree_reject": 0,
      "disagree": 0,
      "cross_brand_or_multi": 0,
      "screened_out": 0,
      "abstain": 53
    },
    "facets": {
      "batches": [{ "batchId": "dev_allowlist_r2", "totalCount": 2111, "pendingCount": 53 }],
      "attrs": [{ "attrCode": "series", "label": "系列", "count": 1368, "brandScoped": true, "allowNewConcept": true }],
      "brands": [{ "brandScope": "brand_chanel", "label": "香奈儿", "count": 143 }]
    }
  }
  ```

#### 2) `GET /review/candidates`（已有扩展）
- **查询参数**：
  - 既有参数（100% 保持原义）：`profileId`（必填）、`batchId`、`attrCode`、`brandScope`（支持特殊值 `__empty__` 筛无品牌域）、`voteStatus`、`reviewStatus`（默认 `pending`，支持 `pending|approved|rejected|all`）、`candidateKind`、`limit`（默认 50，范围 1–1000）、`offset`（默认 0）。
  - 新增参数：
    - `queueSection`: `all | agree_approve | agree_reject | disagree | cross_brand_or_multi | screened_out | abstain`（默认 `all`）
    - `sortBy`: `distinct_item_count | attr_code | brand_scope | raw_surface | vote_status | updated_at`（默认 `distinct_item_count`）
    - `sortDir`: `desc | asc`（默认 `desc`）
    - `minItemCount` / `maxItemCount`: `int | None`（按商品数区间筛选）
    - `q`: `str = ""`（匹配 `raw_surface`、`normalized_surface`、`suggested_target_name`、`target_canonical_name` 子串）
    - `unpublishedOnly`: `bool = False`（当 `reviewStatus=approved` 时筛选 `decided_release_id IS NULL`）
    - `includeSamples`: `bool = True`（**默认 `True` 保持 M2 兼容**；M2.5 列表页显式传 `false`，仅返回 `sampleCount` 整数）
    - `allowDuringMaintenance`: `bool = False`（**默认 `False` 保持 M2 维护期 503**；M2.5 页面传 `true` 进入只读模式）
- **响应（200 OK，单连接只读事务 JSON 字节直出）**：
  - 保留原有全部顶层键（`candidates`, `total`, `limit`, `offset`, `summary`），新增：
    - `summary.byQueueSection`: 6 分节精确计数（基于当前除 `queueSection` 外的筛选条件）；
    - `readOnlyMaintenance: bool`、`activeReleaseId: str | null`；
    - 每条候选新增轻量字段：`queueSection`、`sampleCount`、`brandLabel`（中文/双语显示名）、`attrLabel`、`vote9bSummary`、`vote4bSummary`（精简动作+目标名+是否弃权/失败）、`guardWarning`（若存在预判保护/冲突提示）。

#### 3) `GET /review/candidates/{candidate_id}`（新增）
- **查询参数**：`profileId`（必填）、`allowDuringMaintenance: bool = False`。
- **响应（200 OK）**：返回完整单条候选对象（包含完整 `representativeSamples` 含 `fieldSnippets`、`span`、`spanCodepoints`、`imageRefs`、`sourceDataset`、`category`，以及完整 `vote9b`、`vote4b`、`voteDetail`、`isTextOnlyAttr` 布尔标志、以及前 5 条推荐目标 `quickTargetOptions`）。

#### 4) `GET /review/concepts`（新增）
- **查询参数**：`profileId`（必填）、`attrCode`（必填）、`brandScope`（可选，默认 `""`）、`q`（关键词）、`candidateId`（可选，用于基于代表样本共现置顶推荐）、`includeProfileConcepts: bool = True`、`limit`（默认 50，最大 200）。
- **响应（200 OK）**：
  ```json
  {
    "attrCode": "series",
    "brandScope": "brand_chanel",
    "requiresBrandScope": true,
    "allowNewConcept": true,
    "total": 64,
    "concepts": [
      {
        "conceptId": "series_chanel_classic_flap",
        "canonicalName": "Classic Flap",
        "surfaces": ["Classic Flap", "经典口盖包", "CF"],
        "brandScopes": ["brand_chanel"],
        "source": "public_lexicon",
        "recommended": true,
        "matchScore": 860
      },
      {
        "conceptId": "pconcept_series_chanel_a1b2c3d4e5f6",
        "canonicalName": "某新系列",
        "surfaces": ["某新系列"],
        "brandScopes": ["brand_chanel"],
        "source": "profile_staged",
        "recommended": false,
        "matchScore": 120
      }
    ]
  }
  ```

#### 5) `POST /review/decisions`（已有扩展）
- **请求体变更**：
  - `candidateIds`：HTTP 路由限制 `1 <= len(candidateIds) <= 500`（超限返回 422 `batch_size_exceeded`）；
  - `operator`：变为可选字段（生产反代由服务端权威解析覆盖；无反代鉴权时若为空由 `resolve_review_operator` 兜底）；
  - `reason`、`idempotencyKey`：继续必填；`baseReleaseId` 页面必传（用于乐观并发防漂移）。
- **校验增强**：
  - 支持 `targetConceptId` 指向当前 profile 已生效或 `staged` 的 `pconcept_*`；
  - 对 `approve` / `assign` 同步增加 R6.5 校验（`series` 候选表面与目标标准名均不得命中 R6.5）；
  - 收集全量 `blockedItems` 后统一返回 422（结构见 §4.2）；
  - 幂等语义保持：相同 `idempotencyKey` + 相同请求指纹返回 200 且 `idempotentReplay: true`；相同 `idempotencyKey` + 不同指纹返回 409 `idempotency_conflict`；过期 `baseReleaseId` 返回 409 `stale_base_release`。

#### 6) `POST /review/concepts`（新增：批准并新建 profile 级概念）
- **请求体**：
  ```json
  {
    "profileId": "prof_4b8f5f6c89",
    "candidateIds": ["cand_001", "cand_002"],
    "attrCode": "series",
    "brandScope": "brand_chanel",
    "canonicalName": "某独立新系列",
    "applicableCategories": ["箱包"],
    "allowedFields": [],
    "baseReleaseId": "rel_m2_309_cand_v1",
    "operator": "alice",
    "reason": "公开词表未收录该品牌独立产品线，5件代表商品均有官方系列标注",
    "idempotencyKey": "newc_20261214_a1b2c3d4",
    "lowFrequencyOverride": false
  }
  ```
- **核心事务逻辑**（单一 `BEGIN IMMEDIATE` SQLite 事务内原子完成）：
  1. 维护态检查（503）、幂等键检查（重放返回 200 / 冲突返回 409）、`baseReleaseId` 检查（409）；
  2. `candidateIds` 校验（1–500 条、全属该 profile、均未发布、全部同 `attrCode` 且同 `brandScope`、去重商品总数检查）；
  3. 属性白名单校验（禁 `category`/`brand`/`color`/开放值属性）；
  4. R6.5 / R6.3 / R3.2 / 纯数字型号格式校验（覆盖 `canonicalName` 与每条候选 `rawSurface`）；
  5. 精确查重校验（公开词表 + 等价表 + 3.0.9 退役词 + 同 profile 已有 `pi_v4_profile_concepts`）；
  6. 保护规则校验（细粒度属性逐条检查候选受保护 token ⊆ 新概念 `canonicalName` 受保护 token）；
  7. 写入 `pi_v4_profile_concepts`（`status = 'staged'`），更新全部关联 `pi_v4_review_candidate` 为 `review_status = 'approved'`、`target_concept_id = pconcept_...`、`target_canonical_name = canonicalName`，并写入 `pi_jobs`（`dataset_name = 'v4_profile_concept_create'`）。
- **响应（201 Created；幂等重放返回 200 OK）**：返回新建 `concept` 对象 + `decisionResult`（含 `jobId`, `processedCount`, `updatedCount`, `idempotentReplay`）。

#### 7) `POST /review/releases/preview`（新增：只读影响预演）
- **请求体**：
  ```json
  {
    "profileId": "prof_4b8f5f6c89",
    "mode": "publish",
    "baseReleaseId": "rel_m2_309_cand_v1",
    "targetReleaseId": null,
    "candidateIds": null,
    "exactPreviewMaxItems": 20000
  }
  ```
  （`mode = "rollback"` 时传 `targetReleaseId` 指定目标历史版本；`mode = "publish"` 时默认取当前 profile 全部未发布已批准候选。）
- **只读保证**：仅通过 `store._open_readonly_conn()`（`PRAGMA query_only = ON`）读数据，内存编译目标快照并执行差额扫描与分组试算，**绝不写库、不锁维护态**。
- **响应（200 OK）**：
  ```json
  {
    "mode": "publish",
    "profileId": "prof_4b8f5f6c89",
    "fromReleaseId": "rel_m2_309_cand_v1",
    "targetReleaseId": null,
    "previewFingerprint": "sha256:9f8e7d6c...",
    "requiresFullScan": false,
    "fullScanReasons": [],
    "estimated": false,
    "rulesDiff": {
      "addedCount": 11,
      "modifiedCount": 1,
      "removedCount": 0,
      "includedCandidateCount": 12
    },
    "profileConceptsDiff": {
      "added": [{ "conceptId": "pconcept_...", "attrCode": "series", "brandScope": "brand_chanel", "canonicalName": "..." }],
      "removed": []
    },
    "impact": {
      "scannedItems": 1420,
      "affectedItems": 386,
      "actuallyChangedItems": 312,
      "groupsCreatedCount": 2,
      "groupsRemovedCount": 1,
      "groupsHitDeltaCount": 14,
      "affectedGroupsTop": [
        {
          "attrCode": "series",
          "scopeKey": "brand:brand_rolex",
          "groupCode": "a9b8...",
          "canonicalName": "潜航者型",
          "changeType": "count_changed",
          "beforeHitCount": 412,
          "afterHitCount": 540,
          "delta": 128,
          "isProfileConcept": false
        }
      ]
    },
    "previewElapsedMs": 148.5
  }
  ```

#### 8) `POST /review/releases` 与 `POST /review/releases/{release_id}/rollback`（已有扩展）
- **新增可选字段**（全向后兼容 M2 现有同步调用与测试）：
  - `asyncExecution: bool = False`（Web UI 必传 `true`，获取维护锁并落库 `pi_jobs(status='running')` 后立即返回 **`202 Accepted`** + `{ jobId, status: "running", operation, fromReleaseId, toReleaseId, maintenanceJobId }`，通过 `ProductIntelService._bg_tasks` + `asyncio.to_thread` 后台执行）；
  - `verifyEquivalence: bool | None = None`（未显式传入时：`asyncExecution=true` 默认 `true`，`asyncExecution=false` 默认 `false` 以 100% 兼容 M2 既有同步路由测试；Web UI 固定传 `asyncExecution=true, verifyEquivalence=true` 且不暴露跳过校验开关；校验失败时不切换 `active_release_id`、保留 `maintenance_job_id`、在 `pi_jobs.job_params_json` 完整保存 `equivalenceCheck` 差异并置 `status='failed'`）；
  - `idempotencyKey: str | None = None`（Web UI 必传；同键同指纹返回原任务状态，同键异指纹返回 409）；
  - `previewFingerprint: str | None = None`（可选防漂移校验：发布启动前核对当前待发布候选/版本指纹是否仍与预览时一致，不一致返回 409 `preview_stale`，提醒用户重新预览！）。
- **同步模式等价校验失败状态码**：当 `asyncExecution=false` 且 `verifyEquivalence=true` 校验失败时，返回 HTTP `409 Conflict`（`code: "equivalence_verification_failed"`，附完整 `equivalenceCheck` 报告与 `jobId`，确保与 CLI 非零退出一致、不吞错误）。

#### 9) `GET /review/releases` 与 `GET /review/releases/{release_id}`（新增）
- `GET /review/releases?profileId=...&limit=50&offset=0`：按 `created_at DESC` 返回历史版本列表，每条附 `releaseId`, `parentReleaseId`, `releaseDigest`, `lexiconVersion`, `isActive`, `approvedRuleCount`, `profileConceptCount`, `operator`, `reason`, `affectedItems`, `actuallyChangedItems`, `createdAt`（关联 `pi_jobs` 提取发布操作者与理由）。
- `GET /review/releases/{release_id}?profileId=...`：返回该版本规则摘要、`profileConcepts` 列表、与当前生效版本的规则/概念增删差。

#### 10) `GET /jobs/{job_id}`（已有增强）
- 保持原有字段不变，新增从 `job_params_json` 透出的结构化只读字段：`phase`、`chunksProcessed`、`totalChunks`、`scannedItems`、`affectedItems`、`actuallyChangedItems`、`fromReleaseId`、`toReleaseId`、`verificationFailed`、`equivalenceCheck`、`operator`、`operatorSource`、`reason`、`idempotencyKey`。

### 5.3 统一错误码表

| HTTP | `detail.code` | 触发场景 | 前端处理 |
|---:|---|---|---|
| 404 | `not_found` | profile、候选、版本或任务不存在 | 提示对象不存在并提供返回/刷新 |
| 409 | `stale_base_release` | 提交时的 `baseReleaseId` 与当前 `activeReleaseId` 不一致（别人刚发布/回滚） | 提示「版本已变更」，一键刷新到最新基准版本 |
| 409 | `preview_stale` | 预览后待发布候选或版本已变化，与 `previewFingerprint` 不符 | 自动提示重新获取影响预览 |
| 409 | `idempotency_conflict` | 同一 `idempotencyKey` 提交了不同载荷 | 提示操作冲突，重置幂等键后由用户重审确认 |
| 409 | `maintenance_already_running` | 已有运行中发布/回滚任务时再次发起发布/回滚 | 自动切换到当前运行任务的进度视图 |
| 409 | `duplicate_concept_exists` | 新建概念标准名与公开词表/等价词/退役词/已有 profile 概念重复 | 高亮展示已存在概念，一键转为「指定到此概念」 |
| 409 | `same_key_multi_target_conflict` | 同批或与未发布已批候选对同一 `(attr, brand, surface)` 指定了不同目标 | 列出冲突候选与原目标 |
| 409 | `already_published_immutable` | 试图改写已随历史版本发布的候选决定 | 提示已发布不可修改，引导通过新批次或回滚处理 |
| 409 | `equivalence_verification_failed` | 同步发布/回滚等价校验不通过（异步模式在 `GET /jobs/{id}` 报 `verificationFailed: true`） | 保持维护态不切换版本，展示差异列表与「重试 / 回滚」入口 |
| 422 | `review_rules_blocked` | 保护规则（`protected_feature_blocked` / `hierarchy_collapse_blocked`）、`r65_non_series_blocked`、`brand_scope_required`、`brand_scope_mismatch`、`brand_only_surface_without_brand`、`cross_attribute_target`、`retired_concept_blocked`、`missing_suggested_target` | 展示逐条 `blockedItems` 中文原因，提供「取消勾选拦截项并重提」 |
| 422 | `batch_size_exceeded` | 单次 `candidateIds` 超过 500 条 | 提示上限 500 条 |
| 422 | `disallowed_new_concept_attr` | 试图对 `category`/`brand`/`color`/开放值属性新建概念 | 表单拦截并提示该属性不允许新建概念 |
| 503 | `profile_maintenance` | 维护期间访问普通读写口或写决策口（附 `maintenanceJobId`） | 页面自动切入只读维护态，展示维护横幅与进度入口 |

---

## 6. 数据模型变更与索引设计

在 M2 已落地的表结构上做最小增量扩展（全部通过 `store._migrate_schema_conn` 幂等迁移，兼容既有 SQLite 库）：

### 6.1 `pi_v4_review_candidate` 增量列与复合索引

新增两列（由统一纯函数 `classify_review_queue_section(vote_status, suggested_action, vote_detail)` 计算，写入与迁移回填完全一致）：
- `queue_section TEXT NOT NULL DEFAULT 'abstain'`：取值枚举严格为 6 个分节：`'agree_approve'`, `'agree_reject'`, `'disagree'`, `'cross_brand_or_multi'`, `'screened_out'`, `'abstain'`（将 `abstain` 及未完成票型如 `missing_vote`/`failed`/`pending` 统一落入 `'abstain'` 分节并在界面通过「票型」标签与筛选器明确区分，确保 0 条记录漏出队列）。
- `sample_count INTEGER NOT NULL DEFAULT 0`：代表样本数量，避免列表瘦身查询解析 `representative_samples_json`。

新增索引（补足 2,000+ 候选下全部筛选、排序与分节计数路径）：
```sql
CREATE INDEX IF NOT EXISTS idx_pi_v4_cand_sec_cnt
    ON pi_v4_review_candidate (profile_id, review_status, queue_section, distinct_item_count DESC, id ASC);

CREATE INDEX IF NOT EXISTS idx_pi_v4_cand_sec_attr_brand
    ON pi_v4_review_candidate (profile_id, review_status, queue_section, attr_code, brand_scope, distinct_item_count DESC, id ASC);

CREATE INDEX IF NOT EXISTS idx_pi_v4_cand_batch_sec
    ON pi_v4_review_candidate (profile_id, batch_id, review_status, queue_section, distinct_item_count DESC, id ASC);

CREATE INDEX IF NOT EXISTS idx_pi_v4_cand_unpub_approved
    ON pi_v4_review_candidate (profile_id, review_status, decided_release_id);
```

迁移回填规则（单事务内幂等执行）：仅当 `queue_section` 或 `sample_count` 列首次添加时，扫描既有行计算 `queue_section` 与 `json_array_length(representative_samples_json)` 并回填；后续 `mine`、`import-votes` 写入时直接填好。

### 6.2 新增表 `pi_v4_profile_concepts`

```sql
CREATE TABLE IF NOT EXISTS pi_v4_profile_concepts (
    concept_id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL REFERENCES pi_profiles(id) ON DELETE CASCADE,
    attr_code TEXT NOT NULL,
    canonical_name TEXT NOT NULL,
    normalized_canonical_name TEXT NOT NULL,
    brand_scope TEXT NOT NULL DEFAULT '',
    applicable_categories_json TEXT NOT NULL DEFAULT '[]',
    granularity TEXT NOT NULL DEFAULT 'coarse',
    status TEXT NOT NULL DEFAULT 'staged',   -- 'staged' | 'active' | 'withdrawn' | 'retired'
    source_candidate_ids_json TEXT NOT NULL DEFAULT '[]',
    low_frequency_override INTEGER NOT NULL DEFAULT 0,
    created_operator TEXT NOT NULL,
    created_operator_source TEXT NOT NULL DEFAULT 'request_body',
    created_reason TEXT NOT NULL,
    created_idempotency_key TEXT NOT NULL,
    created_base_release_id TEXT,
    introduced_release_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (profile_id, attr_code, brand_scope, normalized_canonical_name)
);

CREATE INDEX IF NOT EXISTS idx_pi_v4_pconcepts_scope
    ON pi_v4_profile_concepts (profile_id, attr_code, brand_scope, status);

CREATE INDEX IF NOT EXISTS idx_pi_v4_pconcepts_idem
    ON pi_v4_profile_concepts (profile_id, created_idempotency_key);
```

### 6.3 `pi_jobs` 幂等查找索引与 `pi_v4_release` 兼容扩展

- `pi_jobs` 新增复合索引加速幂等重放与历史发布留痕反查：
  ```sql
  CREATE INDEX IF NOT EXISTS idx_pi_jobs_profile_ds_rule
      ON pi_jobs (profile_id, dataset_name, rule_id, created_at DESC);
  ```
- `pi_v4_release` 表结构**零改列**，仅在 `snapshot_json` 中按需写入可选字段 `"profileConcepts": [...]`（空时不写键，旧发布摘要零漂移）。

---

## 7. 性能预算拆解与优化方案（2,000 候选基线）

### 7.1 四条速度硬指标预算拆解

| 硬指标（规格 §6） | 端到端环节拆解 | 设计预算 | 实测依据与关键保障 |
|---|---|---:|---|
| **1. 队列首屏 ≤ 1,000 ms**（按 2,000 候选，首屏 50 条） | 并行发起 `GET /review/status`（8 ms）+ `GET /review/candidates?includeSamples=false&limit=50`（6 ms）；本地/内网 RTT（40 ms）；JSON 解析与 state 更新（15 ms）；React 渲染 50 行 + 6 分节 + 筛选条（80 ms）；Layout & Paint（50 ms）；余量（150 ms） | **≤ 350 ms**（硬上限 1,000 ms） | ① `includeSamples=false` 把响应体从 ~190 KB 压至 ~38 KB；② `queue_section` 覆盖索引让 6 分节统计从 11.4 ms 降到 < 1 ms；③ 单连接只读事务 JSON 字节直出（同 M2 S5）；④ 零首屏图片请求。 |
| **2. 切换筛选、翻页 ≤ 300 ms**（按 2,000 候选） | SQLite 复合索引过滤 + 分节计数 + 单次 JSON 序列化（6 ms）；RTT（25 ms）；AbortController 取消旧请求 + memo 行组件差量渲染（35 ms）；Layout & Paint（25 ms）；余量（30 ms） | **≤ 120 ms**（硬上限 300 ms） | ① 4 条复合索引覆盖分节/属性/品牌/批次/排序；② 下拉与分页 0 ms 触发（仅关键词输入 150 ms 防抖）；③ `React.memo` 稳定行组件，翻页不重渲染外层页壳与筛选条。 |
| **3. 展开代表商品图文 ≤ 1,000 ms**（3–5 条代表商品，图片懒加载） | 详情主键查询 `GET /review/candidates/{id}`（SQLite 实测 0.03–0.49 ms，RTT 25 ms，约 4 KB）+ 文本卡片立即渲染（40 ms）→ **文字 70 ms 内可见**；3–5 张图片并行 `loading="lazy"` + `referrerPolicy="no-referrer"` 直连加载（本地夹具 40–100 ms / 真实 CDN 250–650 ms）；前端 LRU 100 缓存二次展开 **< 20 ms** | 文字 **≤ 100 ms**，图文就绪 **≤ 700 ms**（硬上限 1,000 ms） | ① 单样本默认仅加载第 1 张主图，固定 1:1 比例容器零布局抖动；② `no-referrer` 消除 `oss.leixiaoan.com` 403 重试浪费；③ 坏图/慢图独立降级，绝不阻塞卡片就绪。 |
| **4. 单次批量最多 500 个，结果返回 ≤ 3,000 ms** | 请求反序列化与 500 行主键批查（5 ms）；预查同 profile 未发布已批冲突键（3 ms）；**基于缓存编译态**执行 500 条保护规则/R6.5/品牌域校验（120 ms）；单笔 `BEGIN IMMEDIATE` 事务 `executemany` 更新 500 行 + 写 `pi_jobs`（40 ms）；响应序列化 + RTT + 前端状态刷新（100 ms）；余量（180 ms） | **≤ 450 ms**（硬上限 3,000 ms） | **最核心优化**：在 `ProductIntelService` 增加不可变编译态缓存（§7.2），消除当前每次请求重读 11 MB `concepts.json` 的 ~1.5 s 瓶颈！500 条单事务批量写实测仅数十毫秒。 |

### 7.2 服务端编译态不可变缓存（关键性能保障）

- **问题发现**：当前 `backend/product_intel_routes.py` 调用 `submit_review_decisions` 时未传入已编译的 `compiled` 和 `m2_release`，导致每次 HTTP 决策都会触发 `load_v4_profile_from_store` → 重读磁盘 11 MB `concepts.json` 并全量 SHA-256 校验与建索引。
- **方案**：在 `ProductIntelService` 内维护受 `threading.Lock` 保护的小容量 LRU 缓存（最大 4 项，纯 Python `OrderedDict`，零外部组件）：
  1. `_compiled_profile_cache[(profile_id, profile_version, lexicon_dir)] -> CompiledV4Profile`；
  2. `_compiled_release_cache[(profile_id, release_id, release_digest)] -> CompiledM2Release`。
- **失效与安全**：`CompiledV4Profile`、`V4PublicLexicon`、`CompiledM2Release` 均为只读不可变对象；任何 profile 版本变更或 `active_release_id` 切换自然命中新 key，不存在脏读或跨版本串用。启动冷编译仅发生一次，之后概念搜索（`GET /review/concepts`）< 15 ms，500 条批量决策 < 300 ms。

---

## 8. 自动化测试、真实截图核查与 M2 回归计划

严格遵守规格 §6（2026-12-14 用户裁定）：**验收只用自动化，由验收方（Sol）直接运行浏览器 E2E 测试、性能测试并核对真实渲染截图，不安排用户实操。**

### 8.1 与规格第 6 节 M2.5 验收标准逐条对照

| 序号 | 规格 §6 M2.5 验收条款 | 本方案对应设计 | 自动化验收方式 |
|---|---|---|---|
| 1 | 待审队列按 6 节（一致批准、一致驳回、分歧、跨品牌易混或同品牌多去向、预筛排除、弃权）分节 | `queue_section` 物化列 + 6 个分节标签与实时计数（§2.2(1)、§6.1） | E2E 逐个切换 6 分节核对计数与行归属 + 截图 |
| 2 | 可按属性、品牌、票型、商品数筛选和排序 | `GET /review/candidates` 全量筛选与排序白名单 + 索引（§5.2(2)、§6.1） | E2E 组合筛选、升降序与空结果重置断言 |
| 3 | 每行显示写法、品牌、属性、商品数、两票结论、建议目标 | 表格列契约与 `vote9bSummary`/`vote4bSummary`（§2.2(1)、§5.2(2)） | E2E DOM 断言 + 宽/窄视口真实截图核查 |
| 4 | 展开即可并排查看 3–5 条代表商品的文字片段与图片（懒加载 + 外部图降级） | `GET /review/candidates/{id}` + 并排图文卡片 + `loading="lazy"` + `referrerPolicy="no-referrer"` + 坏图降级（§2.2(2)、§2.3） | E2E 验证展开并排 3–5 卡、高亮词面、懒加载属性、坏图降级重试、灯箱 Portal + 截图 |
| 5 | 勾选多行一键批准、驳回、指定到已有概念（只列同属性同品牌作用域） | 吸底批量操作栏 + `GET /review/concepts` 服务端硬过滤 + `POST /review/decisions`（§2.2(3)(4)、§5.2(4)(5)） | E2E 测跨页多选、批量批准/驳回、跨品牌概念隔离断言、跨属性禁用断言 |
| 6 | 批准并新建 profile 级概念（填标准名与品牌作用域，随发布生效、可回滚；核心词表不改） | `pi_v4_profile_concepts` + `POST /review/concepts` + `snapshot.profileConcepts` + 6 道护栏（§3） | E2E 走通查重拦截→R6.5/保护拦截→合法新建→发布生效→回滚失效；断言 `docs/attr-vocab/` SHA-256 零变动 |
| 7 | 页面直接发布和回滚：预览影响商品数和组 → 二次确认后台执行显示进度 → 等价校验不过不生效并展示差异 → 查历史版本并回滚 | `POST /review/releases/preview` + `asyncExecution=true` 202 后台任务 + `GET /jobs/{id}` 轮询 + 差异展示 + 历史版本面板（§2.2(6)(7)、§5.2(7)–(10)） | E2E 走通正常发布、注入等价校验失败（断言不切版本+展示差异+保留维护锁）、历史回滚与等价复核 + 截图 |
| 8 | 安全：保护规则拦截显示原因；维护期间页面只读并提示；全留痕操作者、时间、理由、前后版本、幂等键 | 结构化 `blockedItems` + 维护态横幅与写禁用 + `resolve_review_operator` + `pi_jobs` 完整留痕（§4） | E2E 测保护规则拦截展示与剔除重提、维护态 503 与只读展示、反代 header 覆盖防伪造、查 DB 留痕字段全齐 |
| 9 | 速度硬指标（2,000 候选）：首屏 ≤ 1s、筛选/翻页 ≤ 300ms、展开图文 ≤ 1s、500 批量 ≤ 3s | 索引 + 列表瘦身 + 编译态不可变缓存（§7） | 独立性能自动化脚本在 2,000+ 候选脱敏副本上冷/热多轮实测并硬断言四项指标 |
| 10 | 交互状态分明、防旧请求覆盖新结果、真实浏览器截图覆盖宽/窄视口与浅/深主题 | 异步四态 + AbortController/代际校验 + 轮询与终态刷新分离 + Portal + 截图矩阵（§2.4、§8.5） | E2E 注入网络延迟验证加载态不误报空结果与竞态拦截；自动生成全矩阵截图供核查 |

### 8.2 测试数据制备（严禁触碰任何封存数据）

准备两套完全独立、可复现的测试数据集，**严禁读取** `india:/root/attr-sealed*/`、`/root/attr-runs/`、`/root/v4-eval/`、`/root/attr-accept-m2/`、`/root/attr-scale/`：

1. **虚构功能夹具（`tests/fixtures/m25_synthetic_fixture.py`，代码生成、确定性种子）**：
   - 使用全新虚构品牌（如 `brand_alpha`、`brand_beta`，绝不复用真实封存题），覆盖：
     - 全部 6 个分节（含 `cross_brand_or_multi`、`disagree`、`abstain`、`agree_approve`、`agree_reject`、`screened_out`）；
     - 保护规则拦截用例（细粒度材质含 `316L`→泛化材质、上下位塌缩）与 R6.5 标志/花纹拦截用例；
     - 80 件虚构商品入库 `pi_items`（确保发布预览与 32 条分块差额重算跨多块执行，支持正常发布、注入等价校验失败、新建 `pconcept_*` 生效与回滚恢复验证）；
     - 本地测试服务器托管的静态 SVG/PNG 样本图（正常图、延迟 200ms 模拟图、403/404 坏图）。
2. **2,000+ 候选开发数据脱敏副本（性能压测集）**：
   - 提供可重复执行的离线脱敏脚本 `scripts/export_m25_sanitized_dev_fixture.py`：
     - 只读源库 `india:/root/attr-dev/m2_r309/store/product_intel.db` 的 `dev_allowlist_r2`（2,111 条真实候选）；
     - 脱敏规则：① 将所有 `itemKey`、`sourceRecordId`、`crossProductKey` 单向哈希替换为 `san_item_<hash10>`；② 将 `representativeSamples[*].imageRefs` 的外部 URL 重写为本地测试服务器的确定性静态图 URL（`/test-fixtures/img/<bucket>.svg`，保留原始每条 3–5 张图的数量分布和文本长度分布）；③ 构造全部 6 个分节的待审态视图（将样本 `review_status` 重置为 `pending` 以便完整压测 2,111 条待审队列及 500 条批量审批，并注入少量虚构 `cross_brand_or_multi` 条目确保 6 节均非空）；④ 校验生成库不含任何真实外部域名或原始商品 ID，输出固定 SHA-256 清单供验收方（Sol）复核。

### 8.3 浏览器端到端测试方案（复用仓库已有 `pytest` + `playwright`）

**工具选择**：直接复用仓库 `actuator/pyproject.toml` 已声明且已安装的 **Python `playwright>=1.49.0`** + `pyproject.toml` 已声明的 **`pytest`**，驱动真实无头 Chromium / `google-chrome`，**零新增任何 npm 或 pip 依赖**。

**运行方式（验收方一键执行）**：
```bash
# 1. 构建前端静态产物（FastAPI 直接托管 dist-web/，无需额外常驻 Vite 进程）
cd web && pnpm typecheck && pnpm build && cd ..

# 2. 运行后端单元测试 + M2 回归
pytest tests/test_product_intel_v4_m2*.py tests/test_product_intel_v4_m25_*.py -q

# 3. 运行 M2.5 真实浏览器 E2E 测试并输出全套截图
pytest tests/e2e/test_m25_review_e2e.py \
  --screenshot-dir /tmp/m25-accept-screenshots \
  --headless -v

# 4. 运行 2,000+ 候选性能压测（需指定脱敏副本 SQLite 路径）
pytest tests/e2e/test_m25_review_perf.py \
  --sanitized-db /tmp/m25_dev_sanitized_2111.db \
  --perf-report /tmp/m25-perf-report.json \
  --headless -v
```

**隔离测试 Harness**：pytest session fixture 自动在 `tmp_path` 复制夹具 SQLite，随机绑定 `127.0.0.1:<free_port>` 启动隔离 `uvicorn`（加载 `create_desktop_app(data_dir=..., dist_dir=REPO/"dist-web")` + 测试专用的本地图片静态路由与可选故障/延迟注入中间件），测试结束后干净回收子进程。

**12 组 E2E 必测场景**：
1. **队列首屏与 6 分节切换**：验证 6 节计数准确、行 6 项字段完整、排序切换（商品数升/降、属性、品牌）正确。
2. **组合筛选与竞态防覆盖**：通过 `page.route` 人为延迟第一次请求 600ms、快速切第二次筛选（0ms 延迟），断言加载态不误报「无结果」，且第一次慢响应返回后**绝不覆盖**第二次结果。
3. **行展开图文并排、懒加载与坏图降级**：展开行验证 3–5 条代表商品卡片并排显示、命中词面高亮、`<img loading="lazy" referrerpolicy="no-referrer">` 属性齐全、坏图显示降级占位且点击「重试」后切换为成功图、点击主图打开挂载在 `document.body` 的灯箱且 `Esc` 关闭归还焦点。
4. **键盘操作与无障碍焦点**：走通 `↓/↑`、`Space` 勾选、`Enter` 展开、弹层 `Tab` 环闭与 `Esc` 关闭。
5. **批量批准 / 驳回与幂等重放**：跨页勾选多行，批量批准与驳回，核对 `pi_jobs` 留痕（操作者、时间、理由、基线版本、幂等键），并重放同幂等键验证零重复写。
6. **概念选择器严格作用域隔离**：选品牌 A 系列候选，断言弹层仅列品牌 A 的系列概念、绝不出现品牌 B 或其他属性概念；勾选跨属性/跨品牌行时断言按钮禁用。
7. **保护规则 & R6.5 拦截反馈与一键剔除重提**：混合勾选正常候选 + `316L` 上位塌缩候选 + R6.5 标志词候选提交，断言 422 整批未提交、弹窗逐条显示中文拦截原因，点击「取消勾选拦截项并重提」后合法项成功提交。
8. **批准并新建 profile 级概念闭环**：测试重名查重阻断 → R6.5 阻断 → 合法新建 `pconcept_*`（验证 `staged` 态不改变在线分组）→ 发布预览高亮显示新增概念 → 后台发布生效 → 组目录可见新概念组且带 `profile 级` 标记 → 回滚到发布前版本后新概念组消失、`docs/attr-vocab/` 文件哈希零改动。
9. **发布预览、后台进度与自动刷新**：确认预览返回精确改动商品数与组明细，二次确认后返回 202、页面显示分阶段进度条，任务 `completed` 后**不手动刷新**自动更新生效版本号与待发布计数。
10. **等价校验失败处理**：通过测试钩子注入一次等价校验失败，断言 `active_release_id` 不切换、保留维护锁、页面展示具体 `diffs` 明细并提供「重试发布 / 回滚」恢复入口，随后点击重试/回滚成功解除维护锁。
11. **维护态只读与 503 保护**：人为置入运行中维护锁，断言审核页顶部显示维护横幅、队列可只读翻页与展开、所有写按钮禁用，且直调 `POST /review/decisions` 与 `GET /groups` 返回 HTTP 503。
12. **操作者身份权威校验**：带可信回环 `X-Product-Hub-Remote-User: prod_reviewer` 请求（同时在 JSON body 伪造 `operator: "spoofed"`），断言页面锁定显示 `prod_reviewer` 且 `pi_jobs` 留痕写入 `prod_reviewer`（`operatorSource = "nginx_remote_user"`）。

### 8.4 性能自动化基准测试方案（`test_m25_review_perf.py`）

基于 2,111 条脱敏开发候选库，在真实 Chromium 内通过 `performance.now()` 测量完整用户感知端到端墙钟耗时（从点击/导航触发到目标 DOM 渲染完成且网络空闲，冷次 + 5 次热次分别记录 `cold`、`p50`、`p95`、`max`，并落盘 JSON 报告）：

| 测量项 | 测量起止点 | 断言门槛 |
|---|---|---:|
| 队列首屏 | 打开属性中心并切换至「批量审核与发布」→ 6 分节计数与前 50 行首屏表格完成渲染（`requestAnimationFrame` 后） | `cold` 与 `max` 均 **≤ 1,000 ms** |
| 切换筛选 | 依次切换分节、按属性（`series`）、按品牌（`brand_chanel`）、按商品数排序、关键词过滤 → 表格更新完成 | 全部场景 `max` **≤ 300 ms** |
| 翻页 | 第 1 页 → 第 2 页 → 末页（第 43 页）→ 返回第 1 页 | 全部场景 `max` **≤ 300 ms** |
| 展开代表商品图文 | 展开未缓存行 → 5 条代表商品卡片文字片段与 5 张本地夹具图 `img.complete && naturalWidth > 0` | `cold` 与 `max` 均 **≤ 1,000 ms** |
| 批量 500 条决策 | 选中 500 条合法候选提交批量驳回 + 另一组 500 条提交批量批准（含预热与冷测）→ 接口返回且前端成功提示渲染 | 全部场景 `max` **≤ 3,000 ms** |

### 8.5 真实渲染截图核查矩阵

实现方自查与验收方（Sol）终验均须生成并**逐张视觉核查**以下截图（确保无文字截断/重叠、无弹层被裁切、浅/深主题对比度清晰、窄屏无横向溢出）：

| 编号 | 截图文件名 | 视口 | 主题 | 检查重点 |
|---|---|---|---|---|
| 01 | `01_queue_wide_light.png` | 1440×900 | 浅色 | 6 分节、工具栏对齐、行 6 项信息密度、发布主入口 |
| 02 | `02_queue_wide_dark.png` | 1440×900 | 深色 | 深色语义变量、徽章/状态点对比度、无白底刺眼区块 |
| 03 | `03_queue_narrow_768_light.png` | 768×1024 | 浅色 | 平板窄视口分节横滑、工具栏折行、行信息可读无挤压 |
| 04 | `04_queue_narrow_390_dark.png` | 390×844 | 深色 | 手机窄视口无整页横向滚动溢出 |
| 05 | `05_row_expanded_media_light.png` | 1440×900 | 浅色 | 展开 5 条代表商品图文并排、词面高亮、两票对比卡片 |
| 06 | `06_row_expanded_img_error_dark.png` | 1440×900 | 深色 | 坏图降级占位（重试/原图按钮）与同卡文字完好共存 |
| 07 | `07_hover_and_batch_bar_light.png` | 1440×900 | 浅色 | 行悬停状态 + 吸底批量操作栏 + 跨属性禁用提示 |
| 08 | `08_concept_picker_portal_dark.png` | 1440×900 | 深色 | Portal 概念选择器不被表格容器裁切、推荐置顶与同域过滤 |
| 09 | `09_new_concept_form_dup_warn_light.png` | 1440×900 | 浅色 | 新建 profile 级概念表单 + 相似已有概念查重提醒 + 规则校验态 |
| 10 | `10_guard_blocked_error_light.png` | 1440×900 | 浅色 | 保护规则/R6.5 拦截结构化错误明细 + 一键剔除重提 |
| 11 | `11_publish_preview_modal_light.png` | 1440×900 | 浅色 | 影响预览弹窗（改动商品/涉及组表 + 新增 profile 概念高亮） |
| 12 | `12_publish_progress_and_eq_fail_dark.png` | 1440×900 | 深色 | 后台进度条 / 等价校验失败差异清单 + 重试与回滚按钮 |
| 13 | `13_release_history_rollback_light.png` | 1440×900 | 浅色 | 历史版本时间线、当前生效标记、回滚预览入口 |
| 14 | `14_maintenance_readonly_wide_dark.png` | 1440×900 | 深色 | 维护态页头横幅、只读表格、写按钮禁用视觉状态 |

### 8.6 M2 已验收指标回归验证方案

M2.5 修改了后端 `store.py`、`v4_m2_release.py`、`v4_grouping.py`、`v4_review_release.py`、`service.py` 与 `product_intel_routes.py`，必须执行三级回归确保 M2 指标零退化：
1. **单测与快照不可变回归（开发侧 & 验收侧均跑）**：
   - 全量通过现有 `tests/test_product_intel_v4_m1.py`、`tests/test_product_intel_v4_m2_*.py`、`tests/test_attr_eval_suite.py`、`tests/test_ws_session_auth.py`；
   - 新增专测断言：加载 `rel_m2_309_base` 与 `rel_m2_309_cand_v1` 快照编译后的 `release_digest` 与 M2 验收记录完全一致；`GET /groups` 及未传 `allowDuringMaintenance` 的 `GET /review/candidates` 在维护态仍返回 503；`POST /review/releases` 不传 `asyncExecution` 仍同步返回 200。
2. **纯 CPU 规模与分页回归（验收方 Sol 在授权侧运行）**：
   - 用既有 `v4_scale_bench` 在同一 20 万组压测库与 10 万条规模集上回归 S3（32 条块 ≤ 200 ms）、S4（10 万条 ≤ 15 分钟 CPU）、S5（分页 ≤ 50 ms；全库 `q` 排除已合并 ≤ 200 ms、含已合并 ≤ 600 ms），确认引入 `resolve_concept` 对热路径零劣化。
3. **封存口径与回滚等价回归（验收方 Sol 在授权侧运行）**：
   - 使用冻结的 `rel_m2_309_base` / `rel_m2_309_cand_v1` 在授权侧抽验冷回放一致性，核对 A6 = 0、A7 ≤ 5%、A10 = 0、A12 精度 ≥ 95% / 召回 ≥ 90% / 跨品牌串组 = 0 无变化；
   - 在虚构夹具库验证含 `profileConcepts` 的发布与回滚均通过 `verify_release_equivalence_against_full_rebuild`（`diffCount == 0`，`A10 == 0`）。

---

## 9. 风险评估与「需用户批准」事项清单

### 9.1 主要风险与缓解措施

| 风险 | 影响 | 缓解措施 |
|---|---|---|
| 大规模商品库（如未来 60 万条全量回填后）执行发布影响预览或全量重建等价校验耗时较长 | 预览接口或等价校验耗时拉长，维护窗口变长 | ① 预览接口设 `exactPreviewMaxItems = 20,000` 保护阈值，超过时先精确返回差额扫描上界 + 抽样试算并标注 `estimated: true`，保证预览响应可控；② 后台发布支持 202 异步 + 实时阶段进度条，不阻塞 HTTP 连接；③ 常规仅新增几条品牌限定俗称时，差额扫描按 `(profile_id, canonical_brand)` 索引命中，仅扫描单品牌子集。 |
| 外部图片 CDN 偶发限流、证书异常或图链失效 | 审核员看不到某张图 | `referrerPolicy="no-referrer"` + 懒加载 + 仅加载主图 + 6 秒慢加载提示 + 坏图独立降级（重试 / 新窗口打开 / 复制 URL）+ 文字片段始终完整可读。 |
| 服务进程在后台发布中途重启/崩溃 | `pi_profiles.maintenance_job_id` 仍指向 `running` 任务导致锁死 | 服务启动初始化（`ProductIntelService.__init__` / startup）时检测残留的 `running` 维护任务（无对应活线程）自动标为 `failed`（`error_message = "server_restarted_during_maintenance"`），保留 `maintenance_job_id` 供用户在页面通过「重试发布」或「回滚」安全恢复。 |
| 多审核员并发操作同一批候选或同时点发布 | 覆盖他人决定或基于旧版本发布 | ① 决策与发布均校验 `baseReleaseId`（409 `stale_base_release`）；② 发布前支持校验 `previewFingerprint`（409 `preview_stale`）；③ 单写连接 `BEGIN IMMEDIATE` 原子抢占 `maintenance_job_id`，并发第二个发布直接 409 并切至进度视图。 |

### 9.2 「需用户批准」事项清单

**本设计默认方案不新增任何运行时服务、进程、模型或必须安装的前端/后端依赖**（全部复用现有 FastAPI、SQLite、React 19、Arco Design、Tailwind、zustand 以及仓库已安装的 Python `playwright` + `pytest`）。

唯一需单列提请用户决定的**可选测试依赖增强项**如下：

| 编号 | 事项 | 用途与收益 | 不用它的替代方案（默认推荐） |
|---|---|---|---|
| **A-1（可选）** | 在 `web/package.json` 的 `devDependencies` 中新增 `vitest` 与 `@vitest/browser`（前端组件级浏览器测试框架） | 便于在前端侧独立运行组件级单测（如状态机、竞态取消、表格/表单纯前端交互隔离测试），并贴合通用前端规范中的组件级浏览器测试建议。 | **零新增依赖方案（默认采用）**：静态检查沿用现有 `pnpm typecheck` + `pnpm build`；组件交互、竞态、键盘焦点、浅/深主题、宽/窄视口真实渲染截图与四项性能硬指标，**全部由仓库已安装的 Python `pytest` + `playwright` 驱动真实 Chromium 端到端覆盖**，完全满足规格 §6 自动化验收要求，且无需修改 `web/package.json`。 |
| **A-2（备选，默认不启用）** | 仅当未来要求“内网无外网浏览器也必须加载外部商品图”时，在现有 FastAPI 增加白名单域名只读图片代理端点（带受限磁盘 LRU 缓存） | 解决浏览器无法直连外网图床或未来某图床强制校验特殊 Referer 的极端环境。 | **浏览器直连方案（默认采用，无需批准）**：经实测全部 8 个真实图床均为 HTTPS 且设置 `referrerPolicy="no-referrer"` 后 100% 返回 200，零新增服务端攻击面与跨境代理延迟。 |

---

## 10. 分步实现计划（共 6 步）

| 步骤 | 改动范围 | 核心内容 | 可验证产物与通过标准 |
|---|---|---|---|
| **Step 1：数据模型迁移与编译态缓存** | `product_intel/store.py`、`product_intel/v4_m2_release.py`、`product_intel/v4_grouping.py`、`product_intel/service.py` | ① `pi_v4_review_candidate` 增加 `queue_section`、`sample_count` 列及 4 条复合索引与幂等迁移；② 新增 `pi_v4_profile_concepts` 表与 `pi_jobs` 索引；③ `CompiledM2Release` 支持 `profileConcepts`（空时不写键保旧摘要零漂移）与 `resolve_concept`；④ `ProductIntelService` 增加不可变编译态缓存及启动残留维护任务恢复检测。 | 新增单测验证迁移幂等、旧发布 `rel_m2_309_base`/`cand_v1` 摘要逐字节不变；既有 M2 全套 pytest 100% 通过。 |
| **Step 2：新建概念、结构化拦截与操作者鉴权** | `product_intel/v4_review_release.py`、`product_intel/schemas.py`、`backend/product_intel_routes.py` | ① 实现 `resolve_review_operator`（nginx 头 + 签名 Cookie 权威覆盖）；② 扩展 `submit_review_decisions`（500 上限、R6.5 校验、全量结构化 `blockedItems`）；③ 实现 `create_profile_concept_and_approve`（6 道护栏）与 `GET /review/concepts`（严格同域过滤 + 相似推荐）；④ 实现 `GET /review/status`、`GET /review/candidates` 扩展瘦身直出、`GET /review/candidates/{id}`。 | 后端 API pytest 覆盖全部错误码（404/409/422/503）、反代头防伪造、6 道新建概念护栏与 500 批量压测（后端耗时 < 500 ms）。 |
| **Step 3：只读预览、异步后台发布与历史回滚** | `product_intel/v4_review_release.py`、`product_intel/service.py`、`backend/product_intel_routes.py` | ① 实现只读 `preview_review_release`（`publish` 与 `rollback` 双模式）；② 扩展 `publish_review_release` / `rollback_review_release` 支持 `profileConcepts` 差额扫描与回滚清理、分阶段进度回写 `pi_jobs`、幂等键与 `previewFingerprint` 校验；③ 路由支持 `asyncExecution=true` 返回 202 与后台线程执行，以及 `GET /review/releases[/{id}]` 与 `GET /jobs/{id}` 进度/校验差异透出。 | 后端集成测试跑通「新建概念 → 预览 → 异步发布 → 等价校验 → 历史查询 → 回滚预览 → 异步回滚 → 等价校验」及「注入等价校验失败不切版本并恢复」，A10 = 0。 |
| **Step 4：前端审核队列、展开图文与批量操作** | `web/src/productIntelReviewTypes.ts`、`productIntelReviewApi.ts`、`ProductIntelReviewView.tsx`、`ProductIntelReviewRowDetail.tsx`、`ProductIntelView.tsx`、`desktop.css` | 实现「批量审核与发布」子页：6 分节、筛选/排序、异步四态与 AbortController/代际防竞态、SWR 缓存与强制刷新、行展开 3–5 条代表商品图文并排（`no-referrer` + 懒加载 + 坏图降级 + Portal 灯箱）、键盘导航、吸底批量操作栏与保护规则拦截反馈。 | `cd web && pnpm typecheck && pnpm build` 零错误零警告；可在本地启动页面完整浏览与操作。 |
| **Step 5：前端弹层闭环（概念选择/新建/发布/历史/维护态）** | `web/src/ProductIntelReviewModals.tsx`、`ProductIntelReviewView.tsx`、`ProductIntelView.tsx`、`desktop.css` | 实现全部 Portal 弹层：概念选择器、新建 profile 级概念（含实时查重与规则提示）、发布/回滚影响预览、二次确认与后台进度轮询（轮询清理与终态刷新分离）、等价校验失败差异展示、历史版本抽屉、跨子页维护态持久横幅与只读降级、浅/深主题与宽/窄视口响应式样式。 | `cd web && pnpm typecheck && pnpm build` 通过；所有弹层经真实浏览器核验挂在 `document.body` 且无裁切。 |
| **Step 6：自动化 E2E、性能测试、截图自查与 M2 回归** | `tests/fixtures/m25_synthetic_fixture.py`、`scripts/export_m25_sanitized_dev_fixture.py`、`tests/e2e/test_m25_review_e2e.py`、`tests/e2e/test_m25_review_perf.py` | ① 生成虚构夹具与 2,111 条开发脱敏副本；② 编写并跑通 12 组真实浏览器 E2E 与 4 项性能硬指标测试；③ 产出并逐张视觉自查 14 张宽/窄视口 × 浅/深主题 × 悬停/弹层/异常截图；④ 全量回归既有 M1/M2 pytest 与 `release_digest` 不变量检查，打包交付给验收方（Sol）复验。 | 全部 pytest/E2E/性能断言 100% 通过、14 张真实截图逐张核查无瑕疵、`docs/attr-vocab/` 零改动。 |
