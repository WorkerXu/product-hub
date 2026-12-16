# M3 阶段 1 实现侧复测

基线 953d526。范围见[方案 §11 Step 1–2、§12](attr-m3-design.md)及[冻结规格 §§2、3、5–7](../attr-spec.md)。合成测试用本机临时 SQLite。india 仅查开发白名单、公开词表与开发审批投影。开发数据全扫、两版发布重建都在原机执行。全程模型和图床外部请求数为 0。

## 源窗口和查询成本

india MySQL 8.0.46。按 allowed_ids_v1.json 的 record_ids 升序取全部 492,453 个 ID，四个数据集分别遍历。为保证只返回允许数据，每 4,096 个白名单 ID 划一段，段内追加 BINARY id IN (该段白名单)，首个下界含等号，之后严格大于上页末 ID。末段不足 4,096。每页最多 256 行，独立短读，使用只读会话。实际测量保留白名单筛选与全部列的读取成本。

| 数据集 | 页查询数 | 返回 | 实际检查 | SELECT 与 fetchall 秒 | 最慢页 ms |
|---|---:|---:|---:|---:|---:|
| xbiao_watch_products | 361 | 73,354 | 795,200 | 5.1128 | 26.8 |
| std_sku_products | 902 | 215,395 | 795,200 | 10.5468 | 30.1 |
| lxa_market_products | 511 | 120,626 | 795,200 | 6.2845 | 18.0 |
| ahs_unmapped_sku_products | 361 | 78,157 | 795,200 | 4.6836 | 19.1 |
| 合计 | 2,135 | 487,532 | 3,180,800 | 26.6277 | 30.1 |

另以白名单 ID 分批精确计数，492,453 个 ID 均能读到，四个指定数据集外 4,921 个，范围内计数与遍历一致。实际检查数取逐页 EXPLAIN ANALYZE 最底层主键范围迭代器的 actual rows × loops，含索引范围内被筛掉的行。SELECT 计时由 india 本机 PyMySQL 单独重发同参数语句，数据已被计划查询预热。两次读之间可能有源写入。逐页另取会话 Handler 计数。含计划查询、计数、校验与主动限速的四段计时合计 165.2937 秒。首次测第二个范围时计划解析器未识别一种计时格式，丢弃该段，用完整范围重新测量。两类 SQL 均核对计划，以下为生产路径形状。

```sql
SELECT id FROM emitted_records FORCE INDEX (PRIMARY)
 WHERE dataset_name=? ORDER BY id DESC LIMIT 1;

SELECT * FROM emitted_records FORCE INDEX (PRIMARY)
 WHERE dataset_name=? AND id>? AND id<=? ORDER BY id LIMIT 256;
```

- 四个数据集的最大 ID 走 PRIMARY 反向扫描，首末页和带白名单的范围页均为 range / PRIMARY / Using where。未见 filesort。K 快路径和 H 走 idx_emitted_records_ds_time，分别为 range 和反向覆盖读取。源库未建新索引。每个范围都须遍历自己的主键区间。同样区间日扫两轮约 636 万次范围行检查。源库其他负载和缓存温度会改变耗时。
- 合成 SQLite 主键扫描走 sqlite_autoindex_emitted_records_1 的 id 范围，K 走 idx_emitted_records_ds_time，同时间同索引时余下 ID 排序用临时 B 树。活跃作业、商品、票据、欠账、待结轮次分别命中 idx_v4_active_jobs、idx_pi_items_profile_item_key、idx_v4_inbox_job、idx_v4_inbox_debt、idx_v4_inbox_watermark。单作业和单流查主键。
- 源读取、取图、模型响应解析均在 SQLite 写事务之外。另在本机用 513 条、1 个差异测 17 个核漏块，SQLite trace 的 BEGIN IMMEDIATE 至 COMMIT 语句入口最长 1.299 ms，未包含提交刷盘。写锁仍与审核串行。无可靠版本的可变图片在核漏时产生复查，实际图床读取和重抽成本留待实卡测量。
- S2 从源现值稳定可见起算，逐条 ≤24 小时。12 小时为排程初值。以上数据只覆盖开发范围的源读取与本地样例，P + F + T 上界未证实。跨库实验在最后一次读源与 SQLite 提交之间将 A 改为 B 丢回调，首次允许 A 入账，后续完整一轮发现 B，交接成功后再扫差异为 0。原子范围限本地商品、成员、计数、票据、作业和流。

## 强退与修订

运行 `.venv/bin/python -m pytest tests/test_product_intel_v4_m3.py -q`。测试进程通过 spawn 启动独立解释器与 SQLite 连接，父进程经管道核实屏障后发 SIGKILL，等待退出，重开数据库。

| 测试 | 覆盖和实测结果 |
|---|---|
| test_checkpoint_sigkill | 补读、全过滤、空窗、核漏、全命中、offset 后 limit=37 的尾块，各在 BEGIN 前、写完 job 未 COMMIT、COMMIT 后回执前强退。再在已写观察、已改计数、已交差异各强退一次。共 21 例。提交前保持旧断点，提交后读持久确认，续跑后无重复交接和扣额。 |
| test_request_sigkill | 200、503 各测登记前、登记后发送前、发出后响应前、收到响应后写盘前、结果事务内、结果持久后暂停前。共 12 例。分别为无票、四处 unknown、保留原 ok 或 failed。恢复两次仅归档一次，重试携带 redoOf。未持久化的 503 在 A11 原清单仍计漏报。 |
| test_cross_process_revision_and_a10 | 多个独立写进程在读完基线后交错首次插入、旧返回、A→B→A、B 失败再重试、改类改值、同组换别名。重复通知命中缓存。逐次检查成功快照、seen、行版本和最近尝试。 |
| 其他用例 | 旧库迁移回滚与重复打开、三元组跨页、旧时间下界、初始 offset、过滤与剩余额度、流 owner 交接、并发续跑唯一后继、旧令牌、取消竞争、维护锁中收件及未知票据写回的序号增量 0、256 条失败封段、早于 I 的插入、回退 K、同 K 改值、超过 J、连续轮次欠账和日终快照。 |

独立 A10 用观察 JOIN 别名对商品键去重，分别核组和别名，再用商品快照反查物理组。另用原评分器 export-sqlite --out-ledger 与 score --ledger 复核 513 条合成库（含改组、同组换别名、失败保留旧成功），5 组、6 个别名。drift、incomplete、conflict、missing 均为 0。强退后另查 integrity_check、foreign_key_check 和目录计数。

## 不退化复测

按 [M2.5 验收包](attr-m25-acceptance.md)重建 247 项开发审批投影，两版与原机 4cd2f3c 正式快照逐字节核对 releaseDigest。

| 发布 | SHA-256 |
|---|---|
| rel_m2_309_base | a1f09d6a40a0c63b134e1b7e9528857a77ec4cee4631a0db56b6812d378be587 |
| rel_m2_309_cand_v1 | 9198399ff76d3c65aae29520fa2a78c8687ba7e6caaa8fc26454dcd143608f5e |

```bash
export PYTHONHASHSEED=0
.venv/bin/python -m pytest tests --ignore=tests/e2e -q
.venv/bin/python -m pytest tools/attr_eval/tests -q
bash scripts/accept_m25.sh --browser-executable /home/ubuntu/.cache/ms-playwright/chromium_headless_shell-1248/chrome-headless-shell-linux-arm64/chrome-headless-shell
.venv/bin/python scripts/bench_m25_m2.py --m2-release "$candidate" --work-dir "$out/m2"
.venv/bin/python -m product_intel.offline_eval --engine v4 --m2-release "$candidate" \
  --chunk-size 32 --include-chunks --s3-tier-benchmark --s3-m3-checkpoints \
  --work-dir "$out/checked" --output "$out/s3.json" --s5-trials 0
```

candidate 为验收包中的正式候选文件，out 为新的临时目录。S3 按归一开始至提交返回计 CPU，计入事务内修订核对、触发器和进度。预先冻结清单，PASSIVE 检查点在块间。

| 带 M3 检查点的组数 | 满块 | p50 ms | p95 ms | max ms |
|---:|---:|---:|---:|---:|
| 10,000 | 80 | 34.296 | 44.736 | 45.127 |
| 50,000 | 80 | 36.938 | 46.900 | 49.245 |
| 100,000 | 80 | 39.039 | 48.368 | 49.164 |
| 200,000 | 80 | 37.586 | 49.379 | 57.776 |

- 四种负载各 20 块，320 块超线 0，p50 斜率 +0.1503 ms/万组。早一轮最大 74.192 ms。原 M2 入口 320 块最高 61.556 ms，超线 0。
- 原 M2 S4 本机合成回归从 201,280 组库复制启动，单进程 mock 10 万条全部成功，CPU 290.788 秒，墙钟 414.740 秒。3,125 满块最高 54.043 ms。正式规模集由授权侧另验。
- S5 在 201,280 组库上跑 35 场景 × 10 次，分页、排除合并搜索、默认搜索最大 19.044、150.728、550.591 ms。另在带检查点库新建 4 组并实际合并其中 3 组，201,281 个非合并组。与 pytest 并行的首轮分别为 18.870、225.486、505.080 ms，单字热查一次超过 200 ms。同库独立进程完整重跑为 21.336、123.939、440.199 ms。保留首轮超线作为尾延迟风险。
- 后端 362 passed in 504.39s，含本阶段新增 47 例（单跑 47 passed in 95.91s）。M2.5 一键验收 22 passed in 237.71s，原评分器 46 passed in 73.35s。冻结请求的 mock 录制与严格回放、请求不可变性测试在后端套件中。

## Step 3–4 接入契约

1. 调度器以内部 v4_kind 识别作业。用 scope_for 与 extraction_config 冻结实际字段、编译摘要、模型角色、采样和图像策略。自动回调 receive 只传持久 ID，解锁后 admit_next。显式输入 freeze_manifest，窗口 start_window，只有完整建账指定 baseline。以 active_jobs 发现未完段，claim 领 queued。托管方确认旧执行者退出后才可 read_run 并 stop(orphan=True)。
2. read_page 每页 256，按页内未消费后缀 prepare_block。每次至多 32 个源位置，按 needed 去重，结果附对应 inputDigest，传给 finalize_and_persist_v4_chunk 的 checkpoint。提交后用返回的 cursor 接下一块，按 outcomes 回填原序。空窗也提交。只有源页读尽才传空列表。发布变化先从原 M1 证据重投，配置变化停在原断点。
3. 每次模型和取图调用先等 register 提交，再发送，解析一次后 finish。端点暂停、取消、崩溃、封段由同一套票据归档。冲突时先收拢在途，stop(retry_block=True) 归档，再按原 C 重读和重切。暂停后用 resume 取唯一后继并重新 claim。S6 的 unknown 不产生 A11 预测。
4. 线上入口分派、双重发布校验、定时唤醒、共享并发、端点健康探测和整链恢复调度按后续步骤接入。上线前保留原 M2.5 维护锁与全部 39 个变更触发器。
