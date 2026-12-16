# Product Hub M4 录制、回放与成本复算手册

按[冻结规格 §§1–7](../attr-spec.md)和已复审通过的[M4 设计 §§8–12](attr-m4-design.md)执行。沿用现有 `scripts.m3_capacity` 的 `plan → run → replay → bill` 入口，默认保持 `v4.1`，通过显式 `--visual` 启用 `v4.2` 正式持久入口与真实联合视觉请求 `V`，禁用 M3 探测预留与提前开扫特批。

- 正式模型全名：`tencent/WeMM-Ecom-9B-FP8`（主力 9B，直连端口 `18200`）与 `Qwen/Qwen3-VL-4B-Instruct-FP8`（副手 4B，直连端口 `18201`），关闭思考、温度 0、无共享代理。
- 正式配置与词表：显式 `v4.2`（`product_intel/profiles/v4/visual`，11 个整物视觉槽，4 个槽配置为 `imagePolicy = never`），词表 `3.0.9`（清单 SHA-256 `f445a96f2cff6ce1037173fa51705e2f626ec19205ab2491d85866b85dba6842`），视觉契约摘要 `cae8f9e3b64f9860e274ba9e5635285cc9bce7bf742f6993262324aa39e4a5f6`。历史 15 格录制包（`f48f6529…`、`ad4b5efd…`）与 12 格录制包（`68013552…`）继续按各自冻结的 `profile.json` 回放。
- 批准候选发布：`rel_m2_309_cand_v1`，完整 `releaseDigest` 为 `9198399ff76d3c65aae29520fa2a78c8687ba7e6caaa8fc26454dcd143608f5e`；基础对照发布 `rel_m2_309_base`（`a1f09d6a…`）。
- 开发录制范围：仅允许 `/root/attr-dev/allowed_ids_v2.json`（492,300 个唯一 ID，文件 SHA-256 `d2d991c6c435de5b9dc068426204d0c6e650ba5546904d98d6767c242ee6bf32`）。读源、重读、取图与全部重试均限域，校验失败直接拒绝连接 MySQL。

---

## 1. india 冻结、小试跑与正式录制

按[规格 §7 的按需用卡裁定](../attr-spec.md)，先准备输入、验签和计划。只有实际跑模型的命令通过[交接文档 §3.2](../attr-handoff.md) 的 attr-colab-run 调用。连续的 GPU 段共用申请，命令结束后释放。离线回放、复算、抽样和 scan 直接在 CPU 上执行。记录每段真实开机、模型就绪和释放时间，换卡等待和重做按实核算。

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

完成校准后，先跑需要模型的段。程序跳过已完成段。计划中断后按 §1.4 续跑。

```bash
m4_cap run --segments consistency,stock,daily,stress,burst,insert,interrupt,cycle
```

释放 GPU 后，用同一冻结目录和代码版本单独运行两轮全扫。全扫期间不需要持有 GPU。

```bash
m4_cap run --segments scan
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
m4_cap run --segments consistency,stock,daily,stress,burst,insert,interrupt,cycle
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

- 尝试与请求串联：`job`、`block`、`position`、`input_digest`、`revision`、`attempt`、`step`（`route`/`text_extract`/`image_fetch`/`visual`）、`ordinal`、`receipt_ref`、`request_digest`、`schema_name`、`payload_has_image`、`pixels`。同一 ID 的新 `input_digest` 按独立输入版本分别入首试分母与有效完成数，不误算作重做。
- 队列、资源槽与屏障：`queue`/`acquire`/`release`（含 `resource`、`capacity`、`active`、`peak`、`wait`、`hold`）、`block_wait`/`block_release`（全局 4 块上限）、`writer`/`writer_release`、`commit`（`ids`、`input_digests`、`barrier_s`、`groupingCpuMs`、`earlyGroupingCpuMs`、`ledgerCommitWallMs`、`walCheckpoints`、`visual_applied`、`visual_applied_versions`）。正式容量流（`stock`/`daily`/`stress`/`insert`/`burst`/`interrupt`/`cycle`）按实际事件 `capacity` 与 `peak` 核验不超过正常 v4.2 调度器上限（`9B/4B <= 8`、`image <= 16`、`block <= 4`）；校准段 `c4`/`c8`/`c16` 单列报告。
- 响应、无响应失败与未提交前缀：`send`、`headers`、`end`、`http`、`input_tokens`、`output_tokens`、`visual_tokens`（仅端点实报时记录，缺证不填 0）、`finish_reason`、`truncated`、`complete`（含 `calls`、`routed_category`、`image_triggered`、`visual` 逐槽决策）、`abort`、`unfinished` 和 `archive`（含 `unknown`/`unsent`/`redo`）。对有 `send` + `failed receipt`（或 `abort`）但无 HTTP `response` 的传输失败，账单按真实已发请求计入 `requests.types[kind]`、`busy`、首试 `pV` 及 15 格漏斗 `sent`/`visual_failed`，绝不把技术失败当作未发；漏斗严格拆分 `model_answered`、`answered`（视觉裁决通过）、`applied`（最终投影采用）与 `not_applied`（被文本/别名遮盖或保护规则拦截）；并同步核对 v2 `events.db` 的 `visual_attempts` 未提交前缀数。

### 2.2 `calendar.json` 格式与硬件/双组证据核对

双组外推禁止凭 `independent_endpoints: true` 布尔值或自由文本 `basis` 放行并行，必须提供可复算的 `dual_pair_evidence`：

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
        "price": 1.5,
        "service": "vllm-9b:18200 direct, tp=1, gpu-mem=0.65, log=/path/to/9b.log"
      },
      "4B": {
        "type": "A100",
        "id": "gpu-a100-01",
        "start": 1765760000,
        "end": 1765780000,
        "exclusive": true,
        "price": 1.5,
        "service": "vllm-4b:18201 direct, tp=1, gpu-mem=0.25, log=/path/to/4b.log"
      }
    }
  ],
  "dual_pair_evidence": {
    "phase_barrier": true,
    "endpoints": {
      "pair_0": {
        "primary": "http://pair0-a100:18200/v1",
        "secondary": "http://pair0-l4:18201/v1",
        "card_9b": "gpu-a100-pair0",
        "card_4b": "gpu-l4-pair0"
      },
      "pair_1": {
        "primary": "http://pair1-a100:18200/v1",
        "secondary": "http://pair1-l4:18201/v1",
        "card_9b": "gpu-a100-pair1",
        "card_4b": "gpu-l4-pair1"
      }
    },
    "shared_quota": {
      "concurrency_limit": null,
      "blocks_global": 4,
      "blocks_per_job": 2,
      "writer_slots": 1,
      "image_slots": 16,
      "rate_limits": {}
    },
    "isolated_batches": [
      {
        "stream": "stock",
        "lane": "both",
        "batch_n": 256,
        "wall_s": 64.0,
        "source_stage": "stock",
        "source_events_sha256": "<segment-stock.json 中的 sha256>",
        "phases": [
          {"kind": "prep", "domain": "shared", "duration_s": 5.0, "barrier": true},
          {"kind": "T", "domain": "model", "duration_s": 30.0, "barrier": true},
          {"kind": "vprep", "domain": "shared", "duration_s": 4.0, "barrier": true},
          {"kind": "V", "domain": "model", "duration_s": 21.0, "barrier": true},
          {"kind": "commit", "domain": "shared", "duration_s": 4.0, "barrier": true}
        ]
      }
    ],
    "shared_contention": {
      "mode": "dual_stream_replay",
      "sample_items": 512,
      "single_stream_shared_s": 13.0,
      "dual_stream_shared_s": 26.0,
      "scan_contention_factor": 1.0,
      "scan_handover_overhead_s": 0.0,
      "observed_peak_blocks": 4,
      "observed_peak_writer": 1,
      "covers_burst": true,
      "covers_slow_image": true,
      "covers_lock_wait": true,
      "covers_scan_and_insert": true,
      "evidence_sha256": "<双流共享竞争实测报告 SHA-256>"
    }
  },
  "population": 609049,
  "layers": {
    "std_sku_products/腕表": 120609
  },
  "census_source": "india MySQL 只读全表实时统计（获取时间 UTC + SQL 记录）",
  "scan_basis": "开发允许域两轮 PK 实查行数与全库行数线性外推依据",
  "backlog_source": "录制起算日实时欠账核对记录",
  "carry": 0,
  "clock_error_s": 0.05,
  "scan_downtime_s": 0,
  "scan_start_delay_s": 0,
  "visual_basis": "正式 v4.2 混合流实测最大合法输入/输出长度与大像素覆盖说明",
  "visual_input": 1200,
  "visual_output": 240,
  "visual_pixels": 200704,
  "extra_seconds": {
    "maintenance": 0,
    "retry": 0,
    "blocking": 0,
    "catchup": 0,
    "close": 0
  }
}
```

**硬件、排程与条件达标核对口径**：

1. **就绪区间覆盖、物理卡并集与费率校验**：每段非扫描实录必须完全落在对应会话的**就绪区间** `[ready, end]` 内（`ready > span.start` 直接判缺口）。同卡共驻（`shared_a100`，`9B.id == 4B.id`）只按物理卡并集计一次卡时；同卡跨会话重叠会被显式拦截并同时报告 `raw_hours` / `overlap_hours` 与并集 `hours`；同卡费率须非负有限且跨会话一致，缺部分费率时不生成伪总价。
2. **单物理会话与禁止同卡换址冒充换卡**：若仅单次物理会话完成录制，账单按规格 §7 明确报告缺口（真实换卡留至 M5 正式回填前补测），并输出 `margin_only` 及 `gap_600s`/`gap_1800s`/`gap_3600s` 参数化中断敏感性与可容忍换卡次数。若两次会话使用相同物理卡 ID（仅换 URL/端口或重启），账单明确拒绝将其算作真实换卡（`real_card_swaps == 0`），绝不掩盖换卡缺口。
3. **可复算双组隔离与退回串行**：`dual_pair_evidence` 须同时满足（a）`pair_0` 与 `pair_1` 的主副端点和物理卡完全不相交；（b）`shared_quota.concurrency_limit` 为 `null` 或 `>= 2`、`blocks_global <= 4`、`blocks_per_job <= 2`、`writer_slots == 1`；（c）各容量流均有 `isolated_batches`，其 `source_events_sha256` 与对应 `segment-<name>.json` 的 `sha256` 一致，且声明的 `model` 时长不超过原始实录非共享/GPU 并集上界、`shared` 时长不低于原始共享操作下界、总时长不低估原始慢窗；（d）`shared_contention` 覆盖突发、慢图、锁等待及核漏/增量插队且 `observed_peak_blocks <= 4`、`observed_peak_writer == 1`。任一项缺失、矛盾或 `concurrency_limit == 1` 时，双组自动退回保守串行并判 `未证实`。
4. **M4 核漏、大像素、无重复计费与条件达标前提**：M4 要求计划与实测相邻全扫开扫间隔均 `>= 43200s`（禁用 M3 提前开扫特批），`F` 与 `P` 计入同跑竞争系数、交接开销及停机/扫描间隔；正式 `V` 须覆盖 `visual_pixels`（默认 `200704 px`）且无缺像素记录；`extra_seconds`（含 `blocking`、`maintenance` 等）在 S1、S2 容量与 S2 `T_scheduled` 中均只计一次，绝不重复叠加。仅当全部实测段完整、正常调度器资源上限合规、真实跨物理卡换卡与可复算 `dual_pair_evidence` 齐全、全部 `batch_windows` 回算（`backcheck`）通过且 S1（含 7 日到达时序同跑）与 S2（容量及 `P+F+T`）均未超预算时，双组方可判 `条件达标`（仅限已覆盖负载范围，非无条件保证）。

### 2.3 主对话单卡分次实测与离线复算方法（§11.3）

在仅有单张 A100 时，按既定批准条件分四步生成并复算 `calendar.json`。

1. **汇总单卡原始批窗口与摘要**：先执行 `bill --segments stock,daily,stress,insert,burst` 产出各段 `segment-<name>.json`，直接读取其中的 `sha256`、`batch_windows`（含每窗 `wall`、`gpu_union`、`gpu_4b_union`、`gpu_9b_union`、`gpu_t_union`、`gpu_v_union`、`shared_ops`、`u_shared`、`u_model`）及 `resources`（核对 `9B/4B <= 8`、`image <= 16`、`block <= 4`），按实测相位填写入 `dual_pair_evidence.isolated_batches`（单卡分次同构填 `lane: "both"`；若按分路分别测量两批异构流则分别填 `lane: "pair_0"` 与 `lane: "pair_1"`）。
2. **本机双流共享竞争实测（零额外 GPU）**：在 `india` 本机以已录制的 `events.db` 或本地回环定时端点驱动双并发工作流，同时压测共享 MySQL 源读、图床下载、前置与最终归组 CPU、票据写锁、SQLite 单写、WAL 检查点及 `insert`/核漏竞争，核验全局块峰值 `<= 4`、单写峰值 `== 1`，将实测样本数、单/双流共享段耗时、核漏竞争系数/交接开销及报告 SHA-256 写入 `dual_pair_evidence.shared_contention`（若双流共享耗时超过单流 2 倍，账单自动按实测比值上浮共享段与 `F`）。
3. 将双流实测报告保存到日历同目录的 `shared-contention.json`，顶层包含 shared_contention 中除 evidence_sha256 外的各个测量字段，另保留运行命令与原始时序索引。将文件实际 SHA-256 写入日历的 evidence_sha256。账单会复核文件摘要与各测量字段，缺失或不符则退回串行并报告未证实。可执行入口为 `python -m scripts.m3_capacity.contention`（先核验 `plan`/`profile`/`release`/`done`/`events.jsonl`/v2 `events.db` 与允许清单再读记录；未实测的外网图床慢图与外部 MySQL 保持缺口，严禁冒充实测）：

```bash
# 2.3a 正式模式禁网小试（如已完成校准 c16）或存量 stock 本机定时回放，产出 shared-contention.json 与独立原始日志
unshare --net .venv/bin/python -m scripts.m3_capacity.contention \
  --work-dir "$M4_OUT" --segment c16 --driver timed_replay \
  --allowed-ids /root/attr-dev/allowed_ids_v2.json \
  --output "$M4_OUT/shared-contention-c16.json"

unshare --net .venv/bin/python -m scripts.m3_capacity.contention \
  --work-dir "$M4_OUT" --segment stock --sample-items 512 --driver timed_replay \
  --allowed-ids /root/attr-dev/allowed_ids_v2.json \
  --output "$M4_OUT/shared-contention.json"

# 2.3b india 只读 MySQL 并发源读与全扫竞争实测（仍禁止外网模型/图床请求；外网慢图/限流另附 --external-evidence 核验）
.venv/bin/python -m scripts.m3_capacity.contention \
  --work-dir "$M4_OUT" --segment stock --sample-items 512 --driver timed_replay --source mysql \
  --allowed-ids /root/attr-dev/allowed_ids_v2.json \
  --output "$M4_OUT/shared-contention.json"

# 2.3c 完全禁网独立复算与篡改/越额/缺证核验（输出 ok=true 后再将 shared-contention.sha256 写入 calendar.json）
unshare --net .venv/bin/python -m scripts.m3_capacity.contention \
  --recompute "$M4_OUT/shared-contention.json"
```

   本机无真实数据时仅限用 `--synthetic` 对本地合成回环产物做非正式烟测（产物显式标 `synthetic=true`、`formal_eligible=false`，禁止写入正式日历）。
4. **离线全量复算与自检**：执行 `.venv/bin/python -m scripts.m3_capacity bill --work-dir "$M4_OUT" --calendar "$M4_OUT/calendar.json"`，核查 `cost.json` 中 `inputs.dual_pair_evidence_audit.verified`、`inputs.calibration`（与正式流分离）、`inputs.stream_bounds.<stream>.backcheck`、`S1.concurrent_timeline`、`S2.per_item_timeline` 与 `evidence_gaps`。若当前仅单次物理会话，保留照实报告的换卡缺口与参数化敏感性，真实换卡在 M5 正式回填前补测。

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
# M4 v4.2 一键合成回环（14 段正式流、503/500/计划暂停、ReplayBundle 续录、4类变更 cycle + 重复通知、禁网回放、可复算分段排程账单与缺证反例校验）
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
