# Product Hub M4 录制、回放与成本复算手册

按[冻结规格 §§1–7](../attr-spec.md)和已复审通过的[M4 设计 §§8–12](attr-m4-design.md)执行。沿用现有 `scripts.m3_capacity` 的 `plan → run → replay → bill` 入口，默认保持 `v4.1`，通过显式 `--visual` 启用 `v4.2` 正式持久入口与真实联合视觉请求 `V`，禁用 M3 探测预留与提前开扫特批。

- 正式模型全名：`tencent/WeMM-Ecom-9B-FP8`（主力 9B，直连端口 `18200`）与 `Qwen/Qwen3-VL-4B-Instruct-FP8`（副手 4B，直连端口 `18201`），关闭思考、温度 0、无共享代理。
- 正式配置与词表：显式 `v4.2`（`product_intel/profiles/v4/visual`），词表 `3.0.9`（清单 SHA-256 `f445a96f2cff6ce1037173fa51705e2f626ec19205ab2491d85866b85dba6842`），视觉契约摘要 `f48f6529aab970ab3d9ae4a69e6f2bb8a14f734b379b1791728c41d1a46dfa33`。
- 批准候选发布：`rel_m2_309_cand_v1`，完整 `releaseDigest` 为 `9198399ff76d3c65aae29520fa2a78c8687ba7e6caaa8fc26454dcd143608f5e`；基础对照发布 `rel_m2_309_base`（`a1f09d6a…`）。
- 开发录制范围：仅允许 `/root/attr-dev/allowed_ids_v2.json`（492,300 个唯一 ID，文件 SHA-256 `d2d991c6c435de5b9dc068426204d0c6e650ba5546904d98d6767c242ee6bf32`）。读源、重读、取图与全部重试均限域，校验失败直接拒绝连接 MySQL。

---

## 1. india 冻结、小试跑与正式录制

在包含本提交的 `product-hub` 根目录使用项目 Python 3.12 环境执行。若 MySQL 走 TCP，去掉 `M3_MYSQL_SOCKET` 并改设 `M3_MYSQL_HOST`、`M3_MYSQL_PORT`、`M3_MYSQL_USER`、`M3_MYSQL_PASSWORD`。无 `.git` 元数据时用 `M3_REVISION` 显式传入当前完整提交 SHA。每次换卡或重启服务端必须切换独立 `M3_SESSION`，与 `calendar.json` 一一对齐。

```bash
export PYTHONHASHSEED=0
unset PRODUCT_INTEL_V4_LEXICON_DIR
export M3_MYSQL_SOCKET=/var/run/mysqld/mysqld.sock M3_MYSQL_USER=root
export M3_SESSION=india-m4-a100-01
export M3_PRIMARY_URL=http://127.0.0.1:18200/v1
export M3_SECONDARY_URL=http://127.0.0.1:18201/v1
export M4_OUT=/root/attr-dev/m4-capacity-01
export M4_RELEASE=/root/attr-dev/m2_r309/rel_m2_309_cand_v1.4cd2f3c.json

m4_cap() {
  local action="$1"; shift
  .venv/bin/python -m scripts.m3_capacity "$action" \
    --visual \
    --work-dir "$M4_OUT" --m2-release "$M4_RELEASE" \
    --allowed-ids /root/attr-dev/allowed_ids_v2.json \
    --primary-url "$M3_PRIMARY_URL" --secondary-url "$M3_SECONDARY_URL" \
    --session "$M3_SESSION" \
    --engine v4 --mode record --replay-format v2 --record-db events.db \
    --use-secondary --images --strict-image-faults --chunk-size 32 --include-chunks \
    --rounds 2 --scan-interval 43200 "$@"
}
```

### 1.1 先冻结计划（零 GPU）

锁定四源分层、当期允许域范围审计（`scope_audit`）、预锁种子 `20261214`、每段 ID 顺序 SHA-256、`v4.2` 展开配置快照 `profile.json`、规划/生效发布副本 `release.json`、模型全名和配置摘要：

```bash
m4_cap plan
```

输出 `plan.json`、`plan.sha256`、`profile.json`、`release.json`。后续小试跑、正式录制与续跑均复用同一冻结身份；任何代码、配置、发布或样本变更都会被拒绝，须更换全新 `M4_OUT`。

### 1.2 先跑小段试跑并即时核对（推荐）

先跑 `cold,warm,c4,c8,c16` 核对 18200/18201 端点、真实 `V` 请求长度与 tokens、图像复用、逐尝试请求上限（`T+V≤2`、`R≤1`、`image_fetch≤1`）和单段回放：

```bash
m4_cap run --segments cold,warm,c4,c8,c16
.venv/bin/python -m scripts.m3_capacity replay --work-dir "$M4_OUT" --segments cold,warm,c4,c8,c16
.venv/bin/python -m scripts.m3_capacity bill --work-dir "$M4_OUT" --segments cold,warm,c4,c8,c16
```

核对生成的 `segment-cold.json` … `segment-c16.json` 中的 `counts.get("over_calls", 0) == 0`、`counts.get("payload_image_violations", 0) == 0`、`requests.types.V.ok > 0`、`visual_funnel.first_attempt.pV` 和 `concurrency.json` 选出的作业并发。4/8/16 表示每份作业的并发，两个模型各自的全局配额沿用正式服务 Resources.MODEL_SLOTS。核 open.model_slots 和每次 acquire.capacity，单作业并发不能扩大端点配额。供试跑的旧版本 5783418 调整过端点配额，正式测量用修复后的新计划。

### 1.3 正式全段录制（接续同一冻结目录）

已完成段自动跳过，按顺序跑完 `consistency,stock,daily,stress,burst,insert,interrupt,cycle,scan`（不含已禁用的 M3 `visual` 探测段）：

```bash
m4_cap run
```

- `consistency`（100 件）完成后自动调用 `scripts/verify_m3_cold.py` 产出 `A8.json`、`A9.json` 与 `a10.json`。
- `cycle`（320 件隔离受控源）：先做 `319` 条基线回填与第 1 轮全扫（期望 `0` 差异），再在同一 SQLite 事务中制造漏回调 4 类变更（隐藏插入、规则改写、`cacheRefs` 变更、图像顺序或地址变更）并记录实际 `source_commit_t`，第 2 轮全扫应检出 `4` 差异并消化结清，随后对已结清记录重发完全相同的 `on_records_persisted` 重复通知，核验 100% 缓存命中、0 新增模型与取图调用。
- `scan`：全开发允许域两轮合扫，严格按 `--scan-interval 43200` 等待，**严禁使用 M3 的 `--scan-start-now` / `--deviation-ref` 特批**（CLI 与账单双向拒绝）。

### 1.4 暂停、中断与强退续录

遇到模型 503、端点失联、SIGINT/SIGTERM 或 `interrupt` 段的计划暂停时，程序先用 3A `ReplayBundle` 协议封存局部包为 `part-XXXX.db`，写 `pause` 事件，以退出码 `75` 干净退出。恢复或更换端点后，更新 `M3_SESSION` 及地址，执行同一命令续跑（**不加 `--rerun`**）：

```bash
export M3_SESSION=india-m4-a100-02
export M3_PRIMARY_URL=http://127.0.0.1:18200/v1
export M3_SECONDARY_URL=http://127.0.0.1:18201/v1
m4_cap run
```

- **干净暂停续录**：只读校验原 `part-XXXX.db` 后调用 `ReplayBundle.resume_visual_recording` 派生新的可写 `events.db`，原封存分包保持只读不变，所有历史尝试和未交前缀均完整保留在 `visual_attempts` 与 `record_events`。
- **强退 / SIGKILL 续录**：重新执行同一 `m4_cap run`；若目录存在未封存的 `events.db`，程序先通过 SQLite 备份 API 留存不可变取证副本 `crash-part-XXXX.db` 并写 `crash_recovery` 事件，再沿原尝试序号单调递增续录，绝不与未交前缀拼接；异常致命退出额外记录 `fatal` 事件。

---

## 2. 离线禁网回放与成本复算

在无 GPU、无外网的任意机器或同机离线执行：

```bash
# 全段严格禁网回放（拦截 socket.connect 与 httpx.AsyncClient.send，校验 manifest、visual_history_sha256 与逐件语义一致）
.venv/bin/python -m scripts.m3_capacity replay --work-dir "$M4_OUT"

# 单独汇总某一段并生成 segment-<name>.json
.venv/bin/python -m scripts.m3_capacity bill --work-dir "$M4_OUT" --calendar "$M4_OUT/calendar.json" --segments stock

# 全量复算 S1、S2 容量、S2 逐条 P+F+T、双组条件外推与敏感性（写入 cost.json）
.venv/bin/python -m scripts.m3_capacity bill --work-dir "$M4_OUT" --calendar "$M4_OUT/calendar.json"
```

### 2.1 所需原始时序字段

每段试次目录 `$M4_OUT/<段名>/0001/` 必须保留 `events.jsonl`、`events.db`、`store/product_intel.db`、`done.json`（及适用时的 `part-*.db`、`crash-part-*.db`、`round-*.json`、`watermarks.json`、`dup-notified.json`、`a10.json`、`A8.json`、`A9.json`）。`events.jsonl` 按单调钟 `m` 和 Unix 纪元 `t` 记录：

- 尝试与请求串联：`job`、`block`、`position`、`input_digest`、`revision`、`attempt`、`step`（`route`/`text_extract`/`image_fetch`/`visual`）、`ordinal`、`receipt_ref`、`request_digest`、`schema_name`、`payload_has_image`、`pixels`。
- 队列、资源槽与屏障：`queue`/`acquire`/`release`（含 `resource`、`capacity`、`active`、`peak`、`wait`、`hold`）、`block_wait`/`block_release`（全局 4 块上限）、`writer`/`writer_release`、`commit`（`barrier_s`、`groupingCpuMs`、`earlyGroupingCpuMs`、`ledgerCommitWallMs`、`walCheckpoints`、`visual_applied`）。
- 响应与结果：`send`、`headers`、`end`、`http`、`input_tokens`、`output_tokens`、`visual_tokens`（仅端点实报时记录，缺证不填 0）、`finish_reason`、`truncated`、`complete`（含 `calls`、`image_triggered`、`visual` 逐槽决策）和 `archive`（含 `unknown`/`unsent`/`redo`）。

### 2.2 `calendar.json` 格式与硬件证据核对

```json
{
  "timezone": "Asia/Shanghai",
  "topology": "shared_a100",
  "sessions": [
    {
      "id": "india-m4-a100-01",
      "ready": 1765760060,
      "9B": {
        "type": "A100",
        "id": "gpu-a100-01",
        "start": 1765760000,
        "end": 1765780000,
        "exclusive": true,
        "service": "vllm-9b:18200 direct, tp=1, gpu-mem=0.65, log=/path/to/9b.log"
      },
      "4B": {
        "type": "A100",
        "id": "gpu-a100-01",
        "start": 1765760000,
        "end": 1765780000,
        "exclusive": true,
        "service": "vllm-4b:18201 direct, tp=1, gpu-mem=0.25, log=/path/to/4b.log"
      }
    }
  ],
  "dual_pair_isolation": {
    "independent_endpoints": true,
    "shared_quota_limit": null,
    "clock_error_s": 0.05,
    "basis": "两组 A100+L4 各自独立部署 9B/4B，无共享代理或共用限额；单卡分次实测与本机共享段双流压测记录见附件"
  },
  "population": 609049,
  "layers": {
    "std_sku_products/腕表": 120609
  },
  "census_source": "india MySQL 只读全表实时统计（获取时间 UTC + SQL 记录）",
  "scan_basis": "开发允许域两轮 PK 实查行数与全库行数线性外推依据",
  "backlog_source": "录制起算日实时欠账核对记录",
  "carry": 0,
  "visual_basis": "正式 v4.2 混合流实测最大合法输入/输出长度与大像素覆盖说明",
  "visual_input": 1200,
  "visual_output": 240,
  "extra_seconds": {
    "maintenance": 0,
    "retry": 0,
    "blocking": 0,
    "catchup": 0,
    "close": 0
  }
}
```

**硬件证据核对与缺口说明**：

1. **物理卡并集卡时**：同卡共驻（`shared_a100`，`9B.id == 4B.id`）只按物理卡时间区间并集计一次卡时，不重复计费；异卡（`a100_l4`）分别计 A100 与 L4 并集卡时。`exclusive` 必须有独立服务日志或 nvidia-smi 独占凭据，否则计入 `shared_hours` 并标缺口。
2. **双组隔离凭据**：`dual_pair_isolation.independent_endpoints` 与 `basis` 缺失时，双组外推自动退回保守串行并标 `未证实`；若存在共享名额上限（如 `shared_quota_limit: 1`），排程引擎强制按实际名额串行，绝不对在途时长折半。
3. **已知可登记缺口**：若仅单会话完成录制（缺第二真实换卡会话），`sessions` 缺连续跨会话间隙样本，成本账按规格 §7 照实报告缺口，并给出 `normal`/`short` 敏感性与可容忍换卡次数/空窗上界；真实换卡实测留至 M5 正式回填前。

### 2.3 单卡分次测量方法（§11.3）

在仅有单张 A100 时，按两步获取两组条件外推所需的全部原始依据：

1. **独立模型批测量**：在独占单张 A100（18200/18201 直连，无共享代理）上，按固定商品分路依次运行两组混合批（或完整 `stock`/`daily`/`stress` 流），记录每批从放行到排空的 `wall`、物理卡 `(send, end)` 并集 `gpu_union` 以及共享操作区间 `shared_ops`；账单按 `u_shared = min(wall, max(wall - gpu_union, shared_ops))`、`u_model = wall - u_shared` 保守分解，并对全部实测窗、慢窗与重做窗做覆盖回算（`backcheck`），任何低估直接阻断。
2. **共享宿主段双流竞争实测**：使用已录制的 `events.db` 或定时回放驱动，在 `india` 本机以双倍并发/双工作流同时压测共享源读、图床下载、前置与最终归组 CPU、票据写锁、SQLite 单写与 WAL 检查点（含 `insert` 突发与维护锁），将实测最慢共享段耗时与时钟误差 `clock_error_s` 写入 `calendar.json`，验证共享段串加界覆盖双流竞争。

---

## 3. 正式规模对照命令（S3 / S4 / S5）

在 india 的隔离归档目录执行，使用独立空目录。S4 使用 M3 同一份四源只读导出，设置环境变量 SCALE_RECORDS 指向其实际路径。按正式清单 SHA-256 锁定 100000 个唯一 ID 与原序。每 32 件一个作业，带步骤票据与持久检查点，逐块记录前置文本投影、分组和账本合计 CPU，计时含冷启动与最终 WAL 检查点，计时结束后独立核 A10。禁图对照沿用 M3 的输入条件，带图组用同一份数据及合成图、模拟模型核视觉增量。两组分别保留原结果。以下命令在预算断言失败时仍会留下报告供核对。

```bash
PROFILE="$M4_OUT/profile.json"
REL="$M4_RELEASE"
export PYTHONPATH="$PWD:$PWD/actuator/src" PYTHONHASHSEED=0
scale_out=$(mktemp -d /root/attr-dev/m4-scale.XXXXXXXX)
echo "$scale_out"

# S3 四档（1/5/10/20 万组）× 四类负载（启用 M3 条件提交检查点）+ 20 万组 S5
PYTHONHASHSEED=0 .venv/bin/python -m product_intel.offline_eval \
  --engine v4 --mode mock --profile-json "$PROFILE" --m2-release "$REL" \
  --s3-tier-benchmark --s3-m3-checkpoints --s3-tiers 10000,50000,100000,200000 \
  --s3-chunks-per-workload 20 --chunk-size 32 --wal-synchronous FULL \
  --work-dir "$scale_out/tier" --keep-work-dir --output "$scale_out/s3.json"

# S4 单进程，单作业并发 1，3125 块。各输出目录含 s4.json 和 a10.json。
: "${SCALE_RECORDS:?请指定已导出的规模集 JSONL}"
sha256sum /root/attr-scale/scale_ids.json "$SCALE_RECORDS"
for mode in no-images images; do
  unshare --net .venv/bin/python -m scripts.m3_capacity.scale \
    --profile-json "$PROFILE" --m2-release "$REL" \
    --record-ids /root/attr-scale/scale_ids.json --records-jsonl "$SCALE_RECORDS" \
    "--$mode" --work-dir "$scale_out/$mode"
done

# S5 二十万组真实 FastAPI 浏览/筛选（<=50ms）与全库 q 搜索（排除已合并 <=200ms，默认 <=600ms）
PYTHONHASHSEED=0 .venv/bin/python -m product_intel.offline_eval \
  --engine v4 --s5-benchmark-only --preseeded-work-dir "$scale_out/tier" \
  --s5-page-size 50 --s5-trials 10 --output "$scale_out/s5.json"
```

---

## 4. A5 分格与不退化验收入口（按角色隔离）

按[冻结规格 §6](../attr-spec.md)与[设计 §10](attr-m4-design.md)严格隔离角色：**开发侧录制校验只使用 `allowed_ids_v2.json` 开发数据，绝不读取任何封存目录**；独立验收由授权方在独立受限目录提供已签封的 `v2` 包与真值，交未参与 M4 实现的独立验收模型在新会话复算。

### 4.1 独立验收冷回放与 A1–A7 / A10 / A12 逐格计分（授权侧）

每套集合（`sealed_r5` 排除已曝光后 429 件、`confirm_v1/sealed_r3` 193 件、`a12_v1` 146 件）各换两个 `PYTHONHASHSEED`（例如 `0` 和 `1`）与空目录执行两次。核对逐件语义和预测 JSONL 逐字节一致。独立建库的 profile_id 和 physical_group_id 由 SQLite 工作库分配，组索引按逻辑组码、作用域、状态、命中数、成员、发布版本及摘要核对；父发布外键按本库安装历史另验，原快照的 parentReleaseId 须一致。

```bash
LEX=docs/attr-vocab/v3.0.9
PRIMARY="tencent/WeMM-Ecom-9B-FP8"
SECONDARY="Qwen/Qwen3-VL-4B-Instruct-FP8"

run_projection() {
  local tag="$1" rel_path="$2"
  PYTHONHASHSEED="$SEED" .venv/bin/python -m product_intel.offline_eval \
    --engine v4 --mode replay --replay-format v2 --replay-db "$BUNDLE" \
    --strict-manifest-records --profile-json "$PROFILE" --visual-plan-release "$CAND" \
    --m2-release "$rel_path" --use-secondary --images --strict-image-faults \
    --default-model "$PRIMARY" --advanced-model "$SECONDARY" --chunk-size 32 \
    --work-dir "$OUT/$tag" --keep-work-dir --include-chunks --output "$OUT/$tag.run.json" \
    --export-predictions "$OUT/$tag.jsonl" --export-group-index "$OUT/$tag.groups.json"
  .venv/bin/python -m tools.attr_eval.cli export-sqlite \
    --db "$OUT/$tag/product_intel.db" --out-ledger "$OUT/$tag.ledger.json"
}

run_projection base "$BASE"
run_projection cand "$CAND"

# 基础发布对照与候选发布正式打分（含 A1-A4、A5 15格逐格明细、A6 基线差分、A7、A10）
.venv/bin/python -m tools.attr_eval.cli score --lexicon "$LEX" --equivalence "$LEX/equivalence.json" \
  --min-support 10 --gold "$GOLD" --predictions "$OUT/base.jsonl" \
  --ledger "$OUT/base.ledger.json" --out-json "$OUT/base.score.json"

.venv/bin/python -m tools.attr_eval.cli score --lexicon "$LEX" --equivalence "$LEX/equivalence.json" \
  --min-support 10 --gold "$GOLD" --predictions "$OUT/cand.jsonl" \
  --ledger "$OUT/cand.ledger.json" --a6-baseline "$OUT/base.score.json" \
  --out-json "$OUT/cand.score.json" --out-md "$OUT/cand.score.md"
```

- **A5 15 格复核**：读取 `$OUT/cand.score.json` 中 `metrics.A5.cells`（键为「真值品类.属性」），逐格核对 `support`、`answered`、`correct`、`coverage_num`、`hallucinated_on_missing`、`excluded_unverifiable` 与精确整数卡线 `100 * correct >= 90 * answered`（`support >= 10` 且 `answered > 0`），保留 `no_prediction` / `report_only` 原状态，不以 CLI 退出码代替分格结论。
- **A12 专集**：使用相同 `run_projection` 产出预测、组索引与账本后，传 `--a12-cases`、`--predictions`、`--group-index`、`--ledger`、`--equivalence` 给 `tools.attr_eval.cli score`。
- **A8 / A9 既定百件冷库**：
  ```bash
  .venv/bin/python scripts/verify_m3_cold.py \
    --bundle "$BUNDLE_100" --profile-json "$PROFILE" --m2-release "$CAND" --work-dir "$OUT/cold-100"
  ```
- **A11 分步骤故障注入**：对 `route`、`text_extract`、`visual` 与 `image_fetch` 分步清单运行 `--fault-manifest-in` 与 `--strict-image-faults`，再以 `tools.attr_eval.cli score --fault-manifest ... --fault-predictions ...` 核 100% 显式 `FAILED`。

---

## 5. 一键本地合成回环与回归测试

使用全新空目录，零外网、零 GPU、零真实数据，全链路验证真实 `ProductIntelService` 录制 → 暂停/续录 → 禁网回放 → 分段排程成本账与 A8/A9/A10：

```bash
# M4 v4.2 一键合成回环（14 段正式流、503/500/计划暂停、ReplayBundle 续录、4类变更 cycle + 重复通知、禁网回放、分段排程账单）
PYTHONHASHSEED=0 .venv/bin/python -m scripts.m3_capacity smoke --visual \
  --work-dir /tmp/m4-capacity-smoke --m2-release /tmp/m25perf/candidate.json

# 兼容回归：原 M3 v4.1 默认回环
PYTHONHASHSEED=0 .venv/bin/python -m scripts.m3_capacity smoke \
  --work-dir /tmp/m3-capacity-smoke --m2-release /tmp/m25perf/candidate.json

# 单元与集成回归测试
.venv/bin/pytest \
  tests/test_product_intel_m3_capacity.py \
  tests/test_product_intel_m4_capacity.py \
  tests/test_product_intel_v4_m4_admission.py \
  tests/test_product_intel_v4_m4_completion.py \
  tests/test_product_intel_v4_m4_persistence.py
```
