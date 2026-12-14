# M3 Step 3–4 实现复测

基线 fdd7f59。依据 [M3 §3–6、§8、§11–12](attr-m3-design.md)、[冻结规格](../attr-spec.md)与[阶段 1 交接](attr-m3-step12-evidence.md)。本次用虚构商品、MockModelTransport、回环测试服务、真实 SQLite 和开发允许清单。GPU 调用 0。原评分器输出见 [attr-m3-step34-scores.json](attr-m3-step34-scores.json)。

## 服务接入

- [service.py](../../product_intel/service.py) 在内容缓存前解析引擎。[REST](../../backend/product_intel_routes.py) 的单条、批量、数据集、取消和续跑及数据中心回调接入 [v4_scheduler.py](../../product_intel/v4_scheduler.py)。内部 v4_kind 决定执行路径。显式请求冻结清单，自动到达只保存持久 ID；专用规则优先，通配流排除由专用流处理的规则。显式完整建账才传 baseline，手工窗口独立处理。
- [v4_dispatch.py](../../product_intel/v4_dispatch.py) 复用同一模型连接池和图像客户端，9B、4B 各 8，图片 16。全局 4 个块、每作业最多 2 个，增量与存量按 3:1 让位。256 条一个源页，按已交付位置继续切块。有限额度串行预留。异步完成后按连续位置提交。成功、失败、全命中、过滤及空块均走同一检查点。
- [V4 入口](../../product_intel/v4_engine.py) 与离线驱动共用字段、图序和主图摘要转换。请求在既有严格客户端生成正文之后登记规范摘要，解析后写回。模型 503 立即停发，其他传输异常先落失败，再用独立身份探针判定是否暂停。实际图床 503 按单条失败处理。外部错误以类型留痕。探针不消费商品额度。
- [桌面生命周期](../../backend/server.py) 在已有进程独占锁内启动调度器。先恢复审核，再处理无存活执行者的 running、已落取消与票据。锁内收件和标注票据，解锁后归档，认领 queued 和收件，补读并检查核漏周期。成功切换后通知，30 秒巡检覆盖外部 CLI 和漏通知。首次跨 UTC 零点的巡检按真实观察时间冻结水位。暂停段通过原 resume 接口建立唯一后继。
- 归组前从同一 WAL 快照查锁、抽取摘要、实际绑定、路由锚点、模型和生效发布，落账前事务内再次检查。仅投影变化可复用在途 M1 或从已存字段、OOV 和原槽恢复。无发布、资源不匹配、配置变化均阻断。发布清理零命中路由别名时以树锚点检查 M1；其他配置别名通过 SQLite 部分索引核对。保留原 39 个变更触发器。
- [入口与恢复实验](../../tests/test_product_intel_v4_scheduler.py) 通过图流程 _make_emit_context 调用实际 record_emitted_items 和 on_records_persisted。3 个来源位置、2 个业务键，最终 2 个持久 ID，后续 limit=0 回填命中 2/2。REST 拿 CSRF 后试算，四类业务表新增均为 0。持久单条再次输入命中同一 ID。显式批 1、2、1 逐位置返回，禁用副手返回 422。另测规则优先、错误 ID 唤醒、取消与旧入口。

## 主键一轮一遍

[源读接口](../../backend/store.py) 按同轮到期绑定取一次 J。按源库排序向前取 256 条，在应用侧按数据集和规则分发。各流按自己的 32 个位置提交，页内最后一块把 I 推进到该共享页末 ID。无本流成员的页也确认 through，只有实际 EOF 或到达 J 才结轮。中断后各流可从独立 I 接续到原 J。重做、错峰到期或异常强制唤醒会产生额外读取。

```sql
SELECT id FROM emitted_records FORCE INDEX (PRIMARY)
 WHERE dataset_name IN (?,?,?,?) ORDER BY id DESC LIMIT 1;

SELECT * FROM emitted_records FORCE INDEX (PRIMARY)
 WHERE dataset_name IN (?,?,?,?) AND id>? AND id<=? ORDER BY id LIMIT 256;
```

india MySQL 8.0.46 只读会话，单独验证 transaction_read_only=1。先核 /root/attr-dev/allowed_ids_v1.json 文件 SHA-256 为 695d4ac7a09668fe130aff0de209ff240f7bb166a9d95a560af17ba3d7974a2b。按与阶段 1 一致的 492,453 个唯一 ID 升序分段，每段 4,096 个。首个下界含等号，后续严格大于上页末 ID，上界取该段最后一个允许 ID。取数前附加 BINARY id IN (该段允许 ID)。只汇总原机测量值。

| 指标 | 阶段 1 四次各扫 | 本次合扫 |
|---|---:|---:|
| 页查询数 | 2,135 | 1,924 |
| 范围内返回 | 487,532 | 487,532 |
| 每轮实际检查行 | 3,180,800 | 795,200 |
| 同表规模每日两轮推算 | 6,361,600 | 1,590,400 |
| SELECT + fetchall 秒 | 26.6277 | 23.7562 |
| 最慢页 ms | 30.1 | 19.208 |

- 普通范围页与白名单页 EXPLAIN 均为 range / PRIMARY / key_len 766 / Using where，无 filesort。逐页读取 EXPLAIN ANALYZE 最底层实际 rows × loops，检查量减少 75%。同参数独立重发计 SELECT 与取数，含计划预热。合扫含计划、分流校验和限速共 63.003 秒。未改源表或索引。
- std_sku_products 215,395，lxa_market_products 120,626，ahs_unmapped_sku_products 78,157，xbiao_watch_products 73,354。表内其他范围经 SQL 筛除。网络与 payload 解码量仍随合格行数增长。源读、取图、模型和解析均在写锁外，SQLite 每次在途登记、回执和块提交仍与审核串行。实际可变图重验、WAL 和写锁尾延迟留到容量录制。
- 两绑定虚构源共 513 个位置。基线 C 到 i0511，首轮 I 越过 i0255 后，另插入 a0000、z9999，改写 i0002 回退 K，改写 i0004 保持 K，均丢回调。前后两轮实际页长 [256,256,1]、[256,256,3]。首轮差异 0，封账保留未知区间。下一轮发现 4 条，已扫水位前进，处理水位等 4 条交付后才推进。最终 515 件、欠账 0，原日快照可复读，A10 通过且和全量重建等价。
- 强制连续两轮样例测得开扫间隔 0.185168 秒，F 分别 0.163476、0.137778 秒，第二轮 EOF 至结清 0.048856 秒。注入最后一笔源提交后到观察结清 0.282860 秒。EOF 后耗时仅是 T 的一部分。另用受控业务时钟，23:59:00 开扫，23:59:01 越过后插入一个早 ID 并改写一个已扫 ID，均丢回调。零点未知区间 [23:59:00, 00:00:00)，已知欠账 0。次日 11:59 开扫发现 2 条，12:00 结清，共 514 件，A10 和重建一致。此例的时钟按脚本推进。
- §12 按稳定可见后逐条 ≤24 小时。以上两次受控实验只验发现与结清。实际 12 小时排程、持续新增压力、维护等待、故障重做和图床成本仍需实卡实测，P + F + T 上界与 S1/S2 均未证实。

## 三座冷库与 A8、A9

[驱动](../../scripts/verify_m3_cold.py) 先写明预期序列。三个独立进程、三座独立 SQLite，分别用 PYTHONHASHSEED 0、1、2。载入公开 3.0.9 与正式候选，开跑前核商品、观察、作业、收件和流为空。单一虚构数据集，六类标题，ID 为 mock-000 至 mock-099。B 用原客户端加 mock 传输生成 v2 包，I、P 在创建客户端前 open_readonly(verify=True)，按 ID 载入保序快照，逐条严格消费，传输请求数 0。

| 库 | 实际输入与入账 | 唯一 ID | 失败 | 适用槽缺键 | 显式 MISSING | A10 |
|---|---|---:|---:|---:|---:|---|
| B | 原序并发 1，32/32/32/4 | 100 | 0 | 0 | 691 | 通过 |
| I | 前 50 建账 32/18，重开后 50 走回调 32/18 | 100 | 0 | 0 | 691 | 通过 |
| P | Random(20261214).shuffle 并发 8，17×5 + 15 | 100 | 0 | 0 | 691 | 通过 |

- 对每库先比较实际开始序列、成功提交序列、最终 pi_items 行序和原始导出行，逐位置等于预期，且集合双向差集为空，再建 ID 映射。ID 间以 LF 分隔、末尾无 LF 的 SHA-256，B、I 均为 00d0b719cf1bc34f03c6b055a76204d1fc04191a536897d55522bfc48d56fe56；P 为 6894f788ebe403c31b586abd2af57fb4a158cfd887a25a107b2a084bdaa956bc。P 前三项 086、063、054，实际先完成 063。I 补读 50 和二次通知 50 全命中，核漏 100 全匹配。各库抽取 100 件，请求票据各 100 次。
- 静止水位逐行 result_to_prediction_record，按实际 group_code 投影。三库各 282 条 memberships，26 组，其中 7 个零成员。独立观察 JOIN 别名按商品去重并对照快照，drift、incomplete、conflict、missing 均为 0。
- 原评分器按属性检分区，排除 category。A8 为 9/9，A9 为 9/9，均 100%，manifest_complete=true，两侧缺 ID 各 0，分歧 0。两侧均无成员的 24 个属性按 unobserved 排除。适用槽缺键交集为 0。分母 0 按不可核验。可比属性为 accessory_style、apparel_style、bag_style、color、dial_color、jewelry_style、material、model_code、shoe_style。完整逐属性明细在原评分报告中。


## 发布、回滚、A11 与 S6

**发布锁。** 两个方向各测预览后、已读 verify_seq 后进入验证、等价重建已完成且最终切换事务尚未开始。每个点测只收件、只重启、两者叠加，共 18 例。父进程等子进程管道屏障，再收件或 SIGKILL 并等待退出。预览后未抢锁时中断仍可重提。持锁重启时原发布保留，审核作业转 failed 并留锁。只收件及叠加的 12 例 change_seq 增量各为 0。成功解锁后票据全部完成，无待收件和欠账。另在两方向强制等价校验失败，锁内收件，独立进程运行 scripts/v4_review_cli.py 重试，漏通知经巡检接回。

**迟返。** 虚构品牌星辉的「旧别名」从 series_alpha_orbit 实际改向 series_alpha_star，再按回滚反向验证。抽取中、归组后、最终源复核后各阻塞一次，两方向共 6 例。每例先做真实商品提交，旧预览触发 preview_stale（HTTP 409 映射由审核路由负责）。在途块各仅一次抽取请求，重投增加 0，提交的版本和摘要等于切换后的生效发布，物理分组、观察与全量重建一致，A10 通过。

**A11。** 先按原 build_a11_fault_plan 固定 seed=20261214、每类 3 次，再经仓内注入传输与原严格解析器执行。健康探针隔离于商品故障上下文。以记录 ID、调用步骤、原请求票据和实际触发逐次对齐。用原 failed 生成 FAILED 预测，category=FAILED，groups 为空。原 CLI 判 18/18，未触发 0，漏报 0。

| 原故障 | 9B | 4B | 图片 | 每次原结果及去向 |
|---|---|---|---|---|
| timeout | i0007、i0008 | route5 | | 各 failed，探针健康，终态计 1 |
| http_5xx | i0003、i0006 | route10 | | 各 HTTP 503、failed、paused，业务进度 0；换池探活后各自 redoOf → ok，计 1，原 failed 保留。route10 同时重新取图 |
| empty_response | i0004、i0005 | route3 | | 各 failed，truncation，终态计 1 |
| bad_json | i0000 | route2、route4 | | 各 failed，json_parse_error，终态计 1 |
| schema_reject | i0009、i0010 | route9 | | 各 failed，schema_error，终态计 1 |
| image_fetch_failed | | | route11、route7、route8 | 各图床 503、failed，终态计 1 |

另测 HTTP 500、截断、缺键、坏 JSON、超时、断连与正常请求混合，6 次终态失败、1 次成功。单次端点错误在健康探针通过后按单条计。持续超时和断连各在首次预检后再探测 3 次，暂停前旧成功保留，恢复重做成功。身份不符首检暂停，商品尝试计 0。

**S6 独立强退。** [阶段 1 强退用例](../../tests/test_product_intel_v4_m3.py) 与新增服务测试同套执行。均用独立进程、SQLite 磁盘库和真实 SIGKILL，父进程核退出后重开。下表各格的重做均使用新请求键，原票已登记则断言 redoOf 指向原件。unknown 不产生 A11 预测，若原清单的 503 在该窗口崩溃，仍按原清单漏报。

| 位置 | 200 重启所见 | 503 重启所见 | 后续 |
|---|---|---|---|
| 登记前 | 无票 | 无票 | 原断点首次登记，计 1 |
| 已登记未发 | unknown | unknown | 原位置重做 ok，计 1 |
| 发出未回 | unknown | unknown | 原位置重做 ok，计 1 |
| 收到后写回前 | unknown | unknown | 原位置重做 ok，计 1 |
| 结果事务内 | unknown | unknown | 原位置重做 ok，计 1 |
| 结果已提交、商品未交 | ok | failed | 原位置重做 ok，计 1，原件不变 |

- 无锁 12 例为登记前 2、unknown 8、已证 ok 1 和 failed 1。检查点另有 21 例，覆盖 BEGIN 前、事务内观察/计数/交差异/写 job、COMMIT 后回执前，含补读、核漏、过滤、空窗、全命中和有限尾块。事务前及事务中恢复旧断点，提交后读持久确认。阶段 1 的跨进程修订、重复恢复、取消、并发续跑与 256 失败封段一起复跑。
- 持锁另跑表末三行 × 两种响应 × 发布/回滚。每例先由服务发出，再由独立发布进程取得锁，返回响应并在指定屏障杀执行者，然后杀持锁进程。按方向分别为 4 个 unknown、1 个 ok、1 个 failed。重开时普通任务 running、原令牌、原边界、商品 0，票据处理 change_seq 增量 0。重试审核解锁后归档、暂停、续跑一次，12 例均确认原键对应新 ok，业务成功各 1，原结果不变。
- 服务级 513 位置、同时间和索引、9 种重复正文。H 的 ID 为 i0512。在 i0256 的 503 写回前、写回提交后各杀一次。恢复时 C=i0255，已提交 8 块 256 件，remaining=257。前者 unknown，后者 failed，后继各重做此键并成功。结束 C=i0512、17 块、remaining=0、succeeded=513。对独立无中断库逐项核商品快照与最近尝试、观察、逻辑分组、别名、目录 total、累计进度和 A10，差异 0。
- 另测 limit=37，首 32 个位置过滤 2，30 件提交，下一块首次请求 503。暂停时 C=i0031、remaining=7，端点换址后只再处理 7。64 件双块在途时阻塞首项，后块先回 503，保留 nextIndex=0、商品 0，续跑 64 成功。共享模型并发峰值 ≤8。

## 复现

从仓库根运行。candidate 指向正式候选 JSON。out 指向新建的空临时目录。脚本按工作目录相对路径读取公开词表。

```bash
export PYTHONHASHSEED=0
.venv/bin/python -m pytest tests --ignore=tests/e2e -q
.venv/bin/python -m pytest tools/attr_eval/tests -q
.venv/bin/python -m pytest tests/test_product_intel_v4_scheduler.py -q -s --basetemp="$out/cases"
.venv/bin/python scripts/verify_m3_cold.py --m2-release "$candidate" --work-dir "$out/cold"
cold="$out/cold"
fault="$out/cases/test_a11_original_manifest0"
.venv/bin/python -c 'import json,sys; print(json.dumps(json.load(open(sys.argv[1]))["B"]))' "$cold/expected.json" > "$cold/ids.json"
.venv/bin/python -m tools.attr_eval.cli export-sqlite --db "$cold/B/product_intel.db" --out-ledger "$cold/ledger.json"
.venv/bin/python -m tools.attr_eval.cli score --lexicon docs/attr-vocab/v3.0.9 \
  --a8-run-a "$cold/I/predictions.jsonl" --a8-run-b "$cold/B/predictions.jsonl" --a8-expected-ids "$cold/ids.json" \
  --a9-run-a "$cold/B/predictions.jsonl" --a9-run-b "$cold/P/predictions.jsonl" --a9-expected-ids "$cold/ids.json" \
  --ledger "$cold/ledger.json" --fault-manifest "$fault/faults.json" --fault-predictions "$fault/failed.jsonl" \
  --out-json "$out/scores.json"
bash scripts/accept_m25.sh --browser-executable /home/ubuntu/.cache/ms-playwright/chromium_headless_shell-1248/chrome-headless-shell-linux-arm64/chrome-headless-shell
.venv/bin/python scripts/bench_m25_m2.py --m2-release "$candidate" --work-dir "$out/m2"
.venv/bin/python -m product_intel.offline_eval --engine v4 --m2-release "$candidate" \
  --chunk-size 32 --include-chunks --s3-tier-benchmark --s3-m3-checkpoints --s5-trials 0 \
  --work-dir "$out/checked" --output "$out/s3.json"
```


## 不退化

按 [M2.5 验收包](attr-m25-acceptance.md) 在 india 临时目录用当前代码重建 247 项开发审批投影并和开发侧 4cd2f3c 正式快照比对。两次核验均逐字节相同，原机临时产物已清理。

| releaseId | releaseDigest |
|---|---|
| rel_m2_309_base | a1f09d6a40a0c63b134e1b7e9528857a77ec4cee4631a0db56b6812d378be587 |
| rel_m2_309_cand_v1 | 9198399ff76d3c65aae29520fa2a78c8687ba7e6caaa8fc26454dcd143608f5e |

**S3 带 M3 检查点。** 实际分组四档，每档新建、命中、热门、改写各 20 个满块，归一开始至提交返回计 process_time。PASSIVE 在块间。原入口 320 块最高 57.701 ms，带检查点末轮 320 块最高 85.030 ms，均 0 块超过 200 ms。早一轮带检查点最高 93.300 ms。末轮 p50 斜率 +0.1677 ms/万组。查询计划中商品命中 idx_pi_items_profile_item_key，观察命中主键，组与别名按各自联合唯一索引查找，动态清理由组主键定位。

| 起始物化组 | p50 ms | p95 ms | max ms |
|---|---:|---:|---:|
| 10,000 | 34.468 | 53.628 | 58.221 |
| 50,000 | 38.128 | 69.438 | 85.030 |
| 100,000 | 39.367 | 48.849 | 54.693 |
| 200,000 | 38.433 | 49.763 | 50.479 |

**S4 本地合成回归。** scripts/bench_m25_m2.py 复制 201,280 组库启动，单进程并发 1、mock、四个虚构来源。100,000/100,000 成功，失败 0，CPU 280.375 秒，墙钟 365.152 秒。3,125 满块最高 57.886 ms。正式规模清单及持久 M3 全流程由授权验收侧另跑。

**S5。** FastAPI 到完整序列化响应，50 项/页，35 场景各 10 次。201,280 组库上分页、排除已合并搜索、默认搜索最大值 18.286、126.308、457.915 ms。在带检查点的库另建 4 组，用 merge_groups 将其中 3 组合到第一组，得 197,363 active、3,918 pending、3 merged。与 pytest 并跑时最大值 34.183、145.990、617.674 ms。默认搜索 00 中页第 4、5 次为 617.674、617.265 ms，超过 600 ms，保留为尾延迟风险。其他测试退出后，同库单进程完整重跑 35 场景各 10 次，三项最大值为 **23.850、144.924、572.112 ms**，分别在 50、200、600 ms 内。可复用下列命令在全新带检查点库上重建此项。

```bash
.venv/bin/python - "$out" <<'PY'
import asyncio
from pathlib import Path
import sys
from product_intel.store import ProductIntelStore
from scripts.bench_m25_m2 import s5
root = Path(sys.argv[1]).resolve()
store = ProductIntelStore(root / "checked")
pid = store.list_profiles()[0]["id"]
groups = [store.create_group(profile_id=pid, attr_code="bag_style", canonical_name=f"M3-merged-fixture-{i}")
          for i in range(4)]
store.merge_groups([g["id"] for g in groups[1:]], groups[0]["id"])
store.close()
merged = root / "merged"
merged.mkdir()
(merged / "tier").symlink_to(root / "checked", target_is_directory=True)
asyncio.run(s5(merged))
PY
```

**M2.5。** 首轮 21 通过，热态最后一轮 empty 筛选 609 ms，超过 300 ms。相同一键命令完整复跑两次，22 passed in 223.34s 和 22 passed in 221.14s。末轮报告 failures 为空，12 张截图。两种冷态和五轮热态合计最大值，首屏 292.7 ms、筛选 210.0 ms、图文 115.8 ms、500 条批量 2,064.7 ms。首轮尾延迟原因未定位。

**并发与重试。** 虚构 4 个并行作业各 64 件，总计 256 成功，共享 4 个在途块、模型峰值 8、最大等块时间 1.263 秒，A10 通过。一次并发核漏遇到补读先提交，已调整为从该块重新取本地基线。另一轮强退复测发现把已清理的路由别名算入抽取配置导致旧段拒绝续跑，已修订锚点核对并复跑。

**最终测试结果。** 后端 409 passed in 686.76s，包含原 Step 1–2 的 47 例和本阶段新增 47 例。原评分器 46 passed in 64.22s。一键验收 22 passed in 221.14s。三库 mock 录制、禁网回放与原评分命令见上文。

## Step 5 主对话录制交接

主对话在 india 按方案 §7 固定工作区、版本、双端点角色和非共卡日历。先核允许清单和样本哈希。准备经过白名单 SQL 限定且按预定顺序输出的 JSONL，使用同一 V4 profile 快照、3.0.9 及正式候选。沿用以下现有命令核对单轮请求和 v2 事件包。每个 out 都用独立新目录，n 为当轮并发，profile 为完整 V4 bundle JSON。

```bash
.venv/bin/python -m product_intel.offline_eval --engine v4 --mode record \
  --records-jsonl "$sample" --profile-json "$profile" --m2-release "$candidate" \
  --replay-format v2 --record-db "$out/events.db" --work-dir "$out/store" \
  --use-secondary --images --strict-image-faults --chunk-size 32 --include-chunks \
  --primary-url http://127.0.0.1:18000/v1 --secondary-url http://127.0.0.1:18001/v1 \
  --concurrency "$n" --output "$out/timing.json"
```

- 先在少量开发记录上测 4/8/16，冻结稳定并发。正式存量 ≥3,072、真实到达比例增量约 1,000、高触发压力增量约 1,000。覆盖四源和来源品类、无图、缺字段、长标题、稀有路由与图床失败。清单和顺序在看耗时前冻结。
- 另录冷启动、预热、多段稳态、整批突发、存量中插增量、V 探测及跨会话中断恢复。每段保留原图和送模图摘要、像素、字节、按请求的入队/发送/首响应/结束、token、角色、尝试号、失败与重做，含停机与卡时。中断分包，逐段封存。
- 正式计时还要用 Step 5 的真实服务容量驱动，覆盖只读取数、收件、补读、全扫、真实检查点、图床、WAL、积压、失败重做及锁等待。上面的离线 JSONL 命令仅提供模型与事件包检查。在 2 张 A100 + 2 张 L4 预算内分别核 S1 ≤168 小时和 S2 逐条 ≤24 小时。
