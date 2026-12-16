# Product Hub M3 Step 5 录制与复算

按[冻结规格 §§2、3、7](../attr-spec.md)、[设计 §§7、11、12](attr-m3-design.md)和[阶段 2 交接](attr-m3-step34-evidence.md)执行。开发录制由主对话在 india 上进行。S1 预算 604,800 秒，S2 预算 86,400 秒，同时核逐条 P + F + T。并列实测配置排程和两组卡条件外推，注明单卡 S1 超线。

## india 录制

在包含本提交的 product-hub 根目录执行，使用本项目已有的 Python 3.12 环境。示例使用本机 MySQL socket 鉴权。若实际是 TCP，去掉 M3_MYSQL_SOCKET，设置 M3_MYSQL_HOST、M3_MYSQL_PORT、M3_MYSQL_USER 和进程环境中的 M3_MYSQL_PASSWORD。无 Git 元数据的代码副本用 M3_REVISION 传入实际部署的完整 SHA。每次换端点组都用独立 M3_SESSION 值，和下文日历的 id 对齐。

```bash
export PYTHONHASHSEED=0
unset PRODUCT_INTEL_V4_LEXICON_DIR
export M3_MYSQL_SOCKET=/var/run/mysqld/mysqld.sock M3_MYSQL_USER=root
export M3_SESSION=india-pair-01
export M3_PRIMARY_URL=http://127.0.0.1:18000/v1
export M3_SECONDARY_URL=http://127.0.0.1:18001/v1
export M3_OUT=/root/attr-dev/m3-capacity-01
export M3_RELEASE=/root/attr-dev/m2_r309/rel_m2_309_cand_v1.4cd2f3c.json
m3_record() {
    .venv/bin/python -m scripts.m3_capacity run \
      --work-dir "$M3_OUT" --m2-release "$M3_RELEASE" \
      --allowed-ids /root/attr-dev/allowed_ids_v2.json \
      --engine v4 --mode record --replay-format v2 --record-db events.db \
      --use-secondary --images --strict-image-faults --chunk-size 32 --include-chunks \
      --rounds 2 --scan-interval 43200 "$@"
}
m3_record
```

默认由 3.0.9 生成完整 profile.json。已有快照可传 --profile-json。入口验证候选编译摘要 9198399f…8f5e。新计划、录制、续跑及补录仅接受 /root/attr-dev/allowed_ids_v2.json，492,300 个唯一 ID，文件 SHA-256 d2d991c6c435de5b9dc068426204d0c6e650ba5546904d98d6767c242ee6bf32。校验通过后才打开 MySQL。旧 v1 计划及其已批录制保留供离线核验。读连接使用只读会话，先核 transaction_read_only。所有源 SQL 在取数前限定 BINARY id IN，最终重读再次核 ID。脚本调用 DesktopStore 的窗口、分页及 ID 读法，跳过远端初始化与建表。所有写入都在工作目录内。

命令先打印 plan.json 和每段顺序摘要，再开始计时。预先生成清单可把 run 换成 plan，参数保持一致。默认 CLI 的 --scan-interval 为 0，连扫便于快速校准。上面的正式命令将两轮目标开扫间隔设为 43,200 秒，等待期间无需卡，账上使用实际 s₂ − s₁。扫描用共享主键行程，开发冷库首次扫会把缺基线项全部持久交接，保留欠账、扫描边界、检查行数、计划、字节数与耗时。单独的 cycle 段跑有基线的受控漏回调和差异结清。两者均计入证据。

### 2026-12-15 已批提前开扫与旧补录

348f028 计划第 2 轮提前开扫，核 scan/0001/events.jsonl 的 scan_start、scan_end 和 round-2.json 的 deviation（planned_start、actual_start、ref、revision）。两套 S2 及其 actual、high 均取 P = max(实测相邻开扫最大间隔, 43,200 秒)。常规录制沿用实测间隔。旧修复试次的来源、原编号、时序摘要、并发、配置及版本查 repair.json。用 replay 和 bill 在副本离线复核。

### 单独录制有基线的受控核漏

主对话在新代码目录沿用上面的环境变量、端点和 m3_record 函数。使用新的 M3_OUT 和实际会话名，有 Git 的部署让程序读取 HEAD，代码副本设置 M3_REVISION 为本次提交。只执行下列命令，保留原试次和全域扫描。退出 75 后用同一目录、同一提交重跑第一条录制命令。

```bash
export M3_OUT=/root/attr-dev/m3-cycle-baseline-01
m3_record --segments cycle --concurrency 16
.venv/bin/python -m scripts.m3_capacity replay --work-dir "$M3_OUT" --segments cycle
.venv/bin/python - "$M3_OUT" <<'PY'
import json, sys
from pathlib import Path
root = Path(sys.argv[1])
bill = json.loads((root / "cost.json").read_text())
cycle = bill["stages"]["cycle"]
print([(r["n"], r["changes"]) for r in cycle["scans"]])
print("manual", cycle["resolution"]["manual"], "controlled", cycle["controlled"])
assert bill["inputs"]["image_policy"]["baseline_verified"]
assert len(cycle["controlled"]) == 2 and all(cycle["controlled"].values())
PY
```

cycle 把 320 个允许 ID 的 payload 和 cacheRefs 复制到隔离 SQLite，先隐藏 1 个 ID，回填 319 个并完成有上限的重做。保留同一工作库全扫，期望 **319 条、0 差异**。再插入隐藏行、改写另一行、回退排序键并丢弃两个回调，下一轮期望 **320 条、2 差异**。核对 cycle/0001 下的 round-1.json、round-2.json、watermarks.json 和 events.jsonl。第一轮的稳定基线无需下载或送模，后续只处理差异；manual、debts 和处理水位须同时查看。单独 cycle 只验证差异行为，全域 F 和实际 P 取 scan 段。

### 暂停与恢复

遇到模型 503、端点不可用、SIGINT/SIGTERM 或 interrupt 段的计划中断，会保留原 SQLite 作业、检查点和已封分包，退出码 75。interrupt 在第一个满块入账后、第二个块交付前暂停。更新会话与实际地址后执行同一函数，示例假设新隧道改为 18100 和 18101。

```bash
export M3_SESSION=india-pair-02
export M3_PRIMARY_URL=http://127.0.0.1:18100/v1
export M3_SECONDARY_URL=http://127.0.0.1:18101/v1
m3_record
```

已完成段直接复用。未完成段按原库恢复 running 孤儿、queued 及暂停后继，健康检查核两个模型全名。若隧道仍为原址，可继续原地址，换址证据会标缺口。强退重启也使用原命令，以 SQLite 已提交边界为准。原始时序如有未落盘的末行，按残缺行处理。部分完成的请求保留在执行票据与 archive 事件，失去结果的尝试按 unknown 归档。完整 v2 用 record_commits 选定整次尝试。part-*.db 保留各暂停点的累计快照。

- 单段或多段执行用 m3_record --segments stock,daily --concurrency 8。独立运行正式段可显式指定 4、8、16 之一，已有冻结并发时沿用。按顺序执行 c4,c8,c16 后默认优先选错误最少、有效完成率最高的并发。
- 新建试次用 m3_record --segments daily --rerun，会保留旧编号。续跑时去掉 --rerun。每段使用最新编号复算。
- 改样本量先换新 M3_OUT，示例为 m3_record --segments stock --size stock=4096 --concurrency 8。--size 可重复，consistency 固定 100 个唯一 ID。scan 缺省覆盖全部允许 ID。缩小规模时保留缺口。
- 每次试次目录为 M3_OUT/段名/四位序号。保留 events.jsonl、events.db、store/product_intel.db、done.json，另有 round-*.json、watermarks.json、a10.json、A8.json、A9.json 及 cold-*/{B,I,P} 等适用文件。events.jsonl 采用 Unix 秒 t、单调秒 m、进程片段 part 和逐 ID 尝试号。读页、源重读、收件和交接、队列、写锁、请求登记、HTTP 首响应头与读完、usage、图像、分块、WAL、覆盖范围、维护与恢复均可回查。首响应头时刻只表征 HTTP 首响应。v2 保留原图和送模字节、原序输入、响应、异常与逐次事件。

### 定向补录原存量 5 条、插入 1 条

在 india 本次代码目录执行。使用新隔离目录，M3_REVISION 填部署完整 SHA，M3_SESSION 填实际会话名，M3_PRIMARY_URL 指向真实 9B。只探测 9B 的 /models，派发前核对原请求摘要，额外端点、取图或其他模型请求会中止。记录实际卡型、物理卡、启动/就绪/结束时间及服务配置，L4 实耗单列。

```bash
export PYTHONHASHSEED=0 PYTHONPATH="$PWD/actuator/src" PRODUCT_INTEL_V4_LEXICON_DIR="$PWD/docs/attr-vocab/v3.0.9"
export M3_MYSQL_SOCKET=/var/run/mysqld/mysqld.sock M3_MYSQL_USER=root
py=/opt/product-hub/.venv/bin/python
out=/root/attr-dev/m3-9b-redo-v2
"$py" -m scripts.m3_capacity.redo record --work-dir "$out"
```

默认从 /root/attr-dev/m3-capacity-repair 的 stock/0002 和 insert/0002 按终态失败筛选。每段先验 v2 成员，再按 ID 只读 MySQL。按原序比对 payload，在原作业配置下分别计算忽略 cacheRefs 的 legacy 与计入引用的 with_cache_refs。只接收同摘要三次已交失败、三次同请求、纯 9B 文本及 length 连续长空白。用原首轮响应禁网重放到新库，核原请求摘要和首败票据。新库配置含独立绑定 ID，其 isolated_digest 单列。两段对照完成后才开放真实重做。首次回放耗时单独留在 SQLite 尝试中。原试次、原库和原总账始终只读。

退出 75 时恢复 9B，更新端点与会话，原提交、原目录重跑 record。强退也用同一命令。两轮耗尽时写报告并退出 1，保留 manual 和欠账。两段全部成功、欠账清零、A10 通过且禁网回放一致时退出 0。离线复算沿用原始录制、v2 和候选发布，用冻结源快照和实际提交时钟，执行下列命令。

```bash
"$py" -m scripts.m3_capacity.redo verify --work-dir "$out"
```

- 核 recording/plan.json 的 identity、source、controls.first 与三次原始失败明细。逐件对照 recording/段/0001 下 events.jsonl、events.db 的全部 record_events、store/product_intel.db 的作业票据和 manual。redo.json 列出每轮解码参数、提交时刻、全部归档、A10、剩余失败和债务。原明细和补录明细分别保存。
- 补录成本按 redo.json 的 active_s（活动秒）、wall_s（各段含暂停秒数之和）、spans、gaps、requests 复核，含未交重做。真实卡时按物理卡日历区间求并集，端点 busy 仅为请求占用。核原容量时保留已计入的三次旧故障，补录的独立测量另列。
- 逐条时延用 final_commit 减原始 first_observation.t 得 original_to_success_s，含跨会话等待。首次观察取原时序最早读到、收件或开始抽取，来源见 event。redo_to_success_s 只计补录开始后至提交。成功发生在隔离库，原人工项仍在原库。对两套原账各取 T′ = max(T, 最长 original_to_success_s)，复核 P + F + T′ ≤ 86,400 秒。仍失败、缺首次观察或缺最终提交时逐条证明有缺口。源实际提交时刻未知时保留未知，单独核受控 cycle 的源提交至入账。

### 排卡参考

以下按每件 0.5–2 秒粗排时间，用首批实测更新。估时没有参与判分。双端为 9B 一张 A100 和 4B 一张 L4。图床、故障和重新排卡另计。各段独立建冷库，预热仅指模型服务。维护等待使用隔离库真实维护字段，默认持锁一秒。

| 段名 | 负载 | 预计墙钟 | GPU |
|---|---|---|---|
| plan | 开发允许域分层、清单冻结 | 1–6 分钟 | 0 |
| cold / warm | 16 / 64 件 | 10–40 秒 / 0.5–2.5 分钟 | 双端 |
| c4 / c8 / c16 | 同批各 96 件 | 各 1–4 分钟 | 双端 |
| consistency | 100 件开发录制，三次禁网回放 | 1–4 分钟另加约 1–3 分钟 CPU | 录制双端，回放 0 |
| stock | 3,072 件四源并发回填，连续 256+ 成功件窗口 | 26–103 分钟 | 双端 |
| daily | 最近 1,000 件，原到达顺序、100ms 分桶，默认压缩到 60 秒内投递 | 9–34 分钟 | 双端 |
| stress | 1,000 件，偏有图、混合类、稀字段与长标题 | 9–34 分钟 | 双端 |
| burst | 一次暴露 256 件，由补读消费 | 2–9 分钟 | 双端 |
| insert | 256 件，主源首块后插入其余源回调 | 2–9 分钟 | 双端 |
| visual | 128 张主图，普通与长值域、512/1,536 输出配额交替 | 2–9 分钟 | 9B，4B 仅身份检查 |
| interrupt | 128 件，含未提交块重做 | 2–6 分钟加实际换卡 | 双端 |
| cycle | 320 件局部受控源，基线、两轮、插入、改写、漏回调与差异消化 | 8–32 分钟 | 双端 |
| scan | 每轮全开发域、4 绑定合扫、冷库交接 | 每轮暂留 10–90 分钟，正式两次开扫间隔约 12 小时 | 0 |

冻结按排序后的允许 ID 每 4096 个限定一个主键区间，保留逐 ID 二进制白名单，仅读 id、dataset_name、payload_json、emitted_at、record_index。来源品类取父类、类目或腕表之家来源提示，记录实际路由迁移。存量按来源和来源品类比例系统抽样，稀疏层优先。清单锁定各绑定 K 序，并行完成序见逐块日志。daily 用 emitted_at 排序和模拟投递节奏，源提交真值仅取 cycle 的隔离 SQLite COMMIT。实际 M1 输入正文来自同一允许记录。判版由引擎按有序 URL 和源 cacheRefs 执行，旧参数 --source-image-versions 仅作兼容。源引用未变的图床换图在 S2 保证范围外。

每个输入摘要最多另开两轮终态失败清单。前一次同摘要已提交的 9B 文本失败须同时有 finish_reason=length、连续至少 128 个空白字符（含混排换行、制表和空格），才在下一轮加 frequency_penalty。第 1、2 轮分别用 0.25、0.5，保持严格 JSON Schema、原提示、温度和 1,536 token 预算。其他故障沿用首轮配置。逐次失败保留在原作业，redoOf 关联上次失败票据。清单和轮次同事务入队，断点接回未提交块。成本账 stages.<段>.retries 按轮列出件数、成功恢复数、最终失败数和活动秒数。整窗已含重做实耗，S2.T 还核对 T_retry 和首次发现至成功提交的时延上界。耗尽后查 inputs.manual_review 和 S1/S2.per_item_blockers，原库可查 pi_v4_inbox 中 kind='manual' 的 payload_json。核实同摘要失败和欠账归属后单列人工项，保留逐条成功入账缺口。新摘要自动清出旧清单。

visual 通过 V4 的合并看图入口使用三个虚构白名单槽，一次请求携带主图、目标区域、观察枚举和严格 JSON Schema。框、可见性、混淆标志和枚举必填。合法弃权计服务完成，格式错误保留失败。仅成功响应的实际 usage 用于输入、输出覆盖，配额上限不能证明生成长度。探测结果仅用于容量账。

## 离线核对

```bash
.venv/bin/python -m scripts.m3_capacity replay --work-dir "$M3_OUT"
.venv/bin/python -m scripts.m3_capacity bill --work-dir "$M3_OUT" --calendar "$M3_OUT/calendar.json"
```

replay 可附 --segments stock,visual，逐件验摘要、请求序列、事件耗尽和 M1 语义。网络发送被拦截。consistency 段自动使用 [三库驱动](../../scripts/verify_m3_cold.py) 和原 score_a8_or_a9，I 先分绑定回填 50，重开后追加 50 再补读和重复通知，B 一次 100，P 固定打乱种子 20261214、并发 8、块 17。各库共用正式判版，校验顺序、账本和 A10。原评分门槛 95%，可比属性不足 30 输出 unverifiable、passed=null、原因与逐属性明细。

bill 无日历也会输出 cost.json。下例为字段示意，时间为 india Unix 秒，替换为实际会话与有出处的汇总。sessions 每组记录一对卡，覆盖各段 open 到 finish 或 pause，至少含中断前后真实组。不同 GPU 用实际物理标识。ready 取双端均就绪时刻；price 为可选小时单价。service 填精度、服务启动配置和可追溯记录。layers 键和 plan.json 一致，提供当期全范围汇总。visual_input、visual_output 填有凭据的 M4 预留输入和生成 token 目标。extra_seconds 只填每一账期窗口外的实测额外开销。

```json
{
  "timezone": "Asia/Shanghai",
  "sessions": [{
    "id": "india-pair-01",
    "ready": 110,
    "9B": {"type":"A100","id":"device-a","start":100,"end":1500,"exclusive":true,"service":"actual log"},
    "4B": {"type":"L4","id":"device-b","start":102,"end":1510,"exclusive":true,"service":"actual log"}
  }],
  "population": 600000,
  "layers": {},
  "carry": 0,
  "census_source": "",
  "backlog_source": "",
  "scan_basis": "",
  "visual_basis": "",
  "visual_input": 0,
  "visual_output": 0,
  "extra_seconds": {"maintenance":0,"retry":0,"blocking":0,"catchup":0,"close":0}
}
```

- stages 包括窗口、分层和逐槽统计，R 纯文与带图、T、V 的时长、排队、峰值、端点重叠与分桶速率。q 以成功解析请求除以该类请求服务区间并集。各层 p 用实际调用次数。分层重算把相邻成功提交间隔均摊给该块新完成 ID，按层内均值重加权。b 取整段、慢窗和重加权中的较慢值，串加按实测缺项比例预留的 V 成本，再与 d4、d9 取大。另算每件 R、T、V 各一次的压力账。
- S1.wall 计完整并行压力，pure 另列错峰纯回填。S2.wall 为两轮或指定更密周期的 W2，S2.latency 为 P + F + T。F_measured 是开发轮最慢实耗，F 按逐轮全规模比取慢值。稳定引用复验额外下载量为零。T 计末轮整批、前欠、维护、会话、重做和实际发现至提交上界。L = D − F − T。日终未知区间单列，逐条 24 小时判定遵照 §12。
- spec 为两组卡条件外推。两组同时可用，每组至少达到实测单卡吞吐，商品均分，L4 不额外计加速。按设计 §7.3 只对可并行服务时间折半，扫描、非请求开销和会话间隙照计。单卡实测排程与外推分别报告预算差额。
- inputs.sessions 按设备对占用区间求并集。按双卡可用交集计算会话，normal 用可用长度和间隙中位数，short 用最短可用段和最长间隙。每中断一次加一次间隙与未交件数乘中断段保守单价。墙钟为活动秒数加重启增量，缺会话时只报活动秒估算。磁盘包括工作库增长、重建副本、图片包、积压和 WAL 峰值。缺目标卡、会话、视觉覆盖或外推证据时即使有数字也报未证实。

## 本机回环自测

```bash
PYTHONHASHSEED=0 .venv/bin/python -m scripts.m3_capacity smoke \
  --work-dir /tmp/m3-capacity-new --m2-release /tmp/m25perf/candidate.json
```

使用全新目录。夹具由虚构数据、SQLite、回环 HTTP 图片和本地 mock OpenAI 接口组成。覆盖 503、500、计划暂停、切换端口、原库续跑、严格禁网回放、原评分器、成本等式及证据缺口。正式卡型、会话和容量仍由主对话在 india 采集。
