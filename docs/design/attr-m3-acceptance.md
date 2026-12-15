# M3 冻结与独立验收

本轮复验引擎为 **42f0222a955b7f0eb5a582deadead2a5fdb6ff7a**，含 Astra 修复 42d2389。首验基线为 product-hub **eeead152c64568708ca2752a2dad8be80884ca3c**，含提前开扫改动 15bc3c2。首验 HEAD 38bbe52，首验后裁定见 79d9680。按[冻结规格 §§2、3、6、7](../attr-spec.md)和[M3 方案 §§8、9、11、12](attr-m3-design.md)复验。GPT-6.2 Sol 在独立环境先保存原始输出，再逐项给出实测值、外推前提、结论和证据缺口。第 4 节保留首验账和复验补证，第 7 节是实现侧自测。封存集由授权侧复核。

## 1. 规格与证据索引

从第 2 节开始执行本机命令，第 3–5 节标明的 india 和封存步骤留在授权原机执行。表中 $out 是本轮输出目录，C 取 $out/cold、$out/check/cold 或 $out/real/cold，R 取 $out/recording。`R/段/*` 指该段最大编号试次，必须有 done.json。测试名见第 2 节三份专项文件。

| 项目 | 操作与判据 | 复核证据 |
|---|---|---|
| A8 增量 | 第 3 节 I 前 50 建账，重开后追加 50，补读并重复通知。同 B 一次 100 比较，完全一致属性占比 ≥95% | C/expected.json、I 与 B 各自的 order.json、predictions.jsonl，C/A8.json、C/consistency.json 的 metrics.A8 |
| A9 顺序 | P 用 Random(20261214).shuffle 打乱同一百条，并发 8、块上限 17，验证乱序返回。与原序并发 1 的 B 比较，完全一致属性占比 ≥95% | C/P/order.json、C/B/order.json、两库 predictions.jsonl、C/A9.json、metrics.A9 |
| A10 账本 | 三库、强退恢复、发布和回滚逐库核 hitCount 等于组内去重商品数。test_cross_process_revision_and_a10 覆盖改写、迟返与重试 | C/{B,I,P}/ 下 product_intel.db、groups.json、a10.json、ledger.json、score.json，`R/interrupt/*/a10.json` |
| A11 故障 | test_a11_original_manifest，六类各 3 次，原始尝试 18/18 显式 FAILED、漏报 0。test_endpoint_reclaimed_and_isolated_faults 补单次与连续故障 | $out/m3/test_a11_original_manifest0/{faults.json,failed.jsonl}、$out/a11.json 的 metrics.A11、$out/m3.log |
| S1 回填 | 第 4 节 bill，约 60 万件，2 张 A100 + 2 张 L4 条件外推，含中断和并行日增墙钟 ≤604800 秒。test_recorded_a100_counts_once_and_spec_is_conditional | R/plan.json、R/calendar.json、`R/{stock,daily,insert,interrupt,visual,scan}/*/events.jsonl`、cost.json 的 S1 与 spec.S1 |
| S2 增量 | 约 1000 条/天，日工作量 ≤86400 秒，**逐条 P + F + T ≤86400 秒**。test_shared_scan_missed_day_end、test_scan_rounds_debt_and_lost_notification、test_source_commit_gap_and_reconciliation | $out/m3.xml、`R/{scan,cycle}/*/round-*.json`、`R/cycle/*/watermarks.json` 和 events.jsonl、cost.json 的 S2 与 spec.S2 |
| S6 断点 | 第 2 节强退矩阵。503 或端点回收后暂停，连续断点、已交进度与余量持久，续跑后逐项等于无中断对照，业务只计一次 | $out/m3.log、$out/m3.xml、`$out/m3/test_*` 下 SQLite，`R/interrupt/*/` 下 interrupted.json、`part-*.db`、events.jsonl、store/product_intel.db、a10.json |

**四项裁定**（规格 §7，2026-12-14 至 15）

- S2 从新增或改写在源上持续可见且最终稳定时起算。P 取相邻完整全扫开扫间隔最大值，F 取最慢单轮耗时的全规模上界，T 含发现后排队、旧写入、积压、处理、维护、故障重做与会话等待。12 小时是排程初值。跨日仍按逐条 24 小时判，另列日终未知区间、已扫水位、处理水位和欠账。两扫间消失的中间值、删除与完整历史超出保证范围。停机或积压导致超时或证据不足须明报。
- S1 原账按一张 Colab A100 共跑 9B 和 4B 核算，单卡估算超 7 天。实际路由证据见 §4 追补。规格允许两组 9B/A100 + 4B/L4 同时可用的条件外推。每组至少达到单卡实测吞吐，商品均分，L4 不另计加速，共享图床、源读与 SQLite 单写须支撑双流。仅折半可并行的请求服务时间，保留扫描、重启、间隙、慢窗溢价等开销。
- 图片按**有序 URL + 源记录 cacheRefs** 判版。已成功建账且输入未变时跳过重复下载。URL、顺序或缓存引用变化会触发复核。原地址换图而源引用未变，超出 S2 范围。见 test_source_image_versions_follow_order_and_cache_refs、test_image_baseline_scan_and_incremental_intake。
- 同键同输入摘要首败后至多重做两轮，仍失败即转人工，保留原 failed、旧成功成员和欠账，停止同版自动重排。新摘要可重新处理。耗尽项逐次计成本并单列，**允许判断容量，仍阻断逐条成功入账证明**。未核清的失败或欠账仍是容量证据缺口。

## 2. 冻结与本地复现

从仓库根在同一 Bash 会话执行。Linux、Python 3.12、uv、Node.js、pnpm、带 auth_request 的 nginx、Chromium 与中文字体。先构建 dist-web，后端首页用例直接读取它。候选文件取正式快照，本机开发副本为 /tmp/m25perf/candidate.json。india 对应 /root/attr-dev/m2_r309/rel_m2_309_cand_v1.4cd2f3c.json。每次从头复现使用全新 out，pytest 会清空自己的 basetemp。性能项串行运行，首轮异常保留原目录。

```bash
set -euo pipefail
umask 077
export PYTHONHASHSEED=0
unset PRODUCT_INTEL_V4_LEXICON_DIR
out=$(mktemp -d /tmp/attr-m3-accept.XXXXXXXX)
py=.venv/bin/python
lex=docs/attr-vocab/v3.0.9
candidate=/tmp/m25perf/candidate.json
browser=/home/ubuntu/.cache/ms-playwright/chromium_headless_shell-1248/chrome-headless-shell-linux-arm64/chrome-headless-shell
echo "$out"
git rev-parse HEAD
sha256sum docs/attr-spec.md "$lex/manifest.json" docs/design/attr-m3-design.md
uv sync --frozen --extra dev
pnpm --dir web install --frozen-lockfile
pnpm --dir web build
"$py" -m pytest tests --ignore=tests/e2e -v -s --basetemp="$out/full" \
  --junitxml="$out/full.xml" > "$out/full.log" 2>&1
tail -n 2 "$out/full.log"
"$py" -m pytest tools/attr_eval/tests -q | tee "$out/scorer.log"
bash scripts/accept_m25.sh --browser-executable "$browser" | tee "$out/m25.log"
```

按 79d9680 核对首验后裁定版规格 SHA-256 8500dd8d7f91c474b1d3503a77abdc2af68e58bf364f4945ee1af9e71b53ad87，词表 manifest f445a96f2cff6ce1037173fa51705e2f626ec19205ab2491d85866b85dba6842，方案 7f88c5cb476a8565db1ea449cf6f88d8f47568d23c35682767b95db794ce8e1e。Chromium 路径按本机调整，Playwright 已有配套浏览器时可省去该参数。

### M3 专项

```bash
"$py" -m pytest -sv tests/test_product_intel_v4_m3.py tests/test_product_intel_v4_scheduler.py \
  tests/test_product_intel_m3_capacity.py --basetemp="$out/m3" --junitxml="$out/m3.xml" \
  > "$out/m3.log" 2>&1
tail -n 2 "$out/m3.log"
fault="$out/m3/test_a11_original_manifest0"
"$py" -m tools.attr_eval.cli score --lexicon "$lex" \
  --fault-manifest "$fault/faults.json" --fault-predictions "$fault/failed.jsonl" \
  --out-json "$out/a11.json"
```

| 复核点 | 用例与预期 |
|---|---|
| SIGKILL 检查点 | test_checkpoint_sigkill 的 21 例覆盖事务前、事务内、提交后回执前，含观察、计数、交差异、写 job、空窗、过滤、全命中、有限尾块。提交前回旧断点，提交后认新断点，余量只扣一次。 |
| 请求票据 | test_request_sigkill 以 200、503 各测 6 个窗口。登记前无票，已登记未发、发出未回、已收未写、结果事务内均为 unknown，落盘后保留 ok/failed。test_locked_sigkill 在发布和回滚锁内各测后 3 窗口，解锁前普通进度冻结，解锁后归档并沿 redoOf 重做。 |
| 恢复与并发 | test_page_two_endpoint_sigkill_vs_uninterrupted 在第 257 件 503 结果落盘前后强退，恢复 C=i0255，余 257，终态 513 件与对照相同。test_preflight_limit_cancel_and_late_503 核 limit=37 余 7。test_shared_concurrency_later_block_failure_and_redo 核后块先失败、首块未交、峰值 ≤8。test_concurrent_resume 核唯一后继。 |
| 发布锁 | test_maintenance_races 覆盖发布/回滚 × 预览后/验证中/切换前 × 收件/重启/叠加。仅收件 change_seq 增量 0。test_late_projection_and_stale_preview 核旧预览失效、迟返按新版本重投且额外模型调用 0。test_failed_verification_cli_and_lost_wake 核校验失败留锁、CLI 重试与漏通知接回。 |
| 人工与重做 | test_manual_after_two_redos_sigkill_and_new_input、test_scan_redos_link_receipts_and_cache_ref_edit_releases_manual、test_exhaustion_requires_same_input_and_matching_debt 核失败次数 3、重启幂等、旧库重建清单、同版重复通知不再发请求、cacheRefs 改版后结清。查 pi_v4_inbox 中 kind='manual' 的 payload_json、kind='debt' 与 pi_jobs.job_params_json 的 attempts。 |

A11 按预先生成的清单逐次核 timeout、http_5xx、empty_response、bad_json、schema_reject、image_fetch_failed，含暂停前已落盘的 503。核触发步骤、旧票据与 FAILED 预测，groups 为空。S6 崩溃窗口里的 unknown 若落在原 A11 清单，仍计漏报，后继成功不能抵销。参数化明细见 m3.xml，强退屏障和阶段记录见 [Step 1–2](attr-m3-step12-evidence.md) 与 [Step 3–4](attr-m3-step34-evidence.md)。

## 3. 冷库、禁网回放与原评分器

[三库驱动](../../scripts/verify_m3_cold.py) 各启一个进程，PYTHONHASHSEED 依次为 0、1、2。B 块长 32/32/32/4，I 单流两次 32/18，多源按绑定核首尾两批，P 为 17×5+15。先核空库、同一 profile、同一候选发布，再核 expected.json 与各库 order.json 的实际开始、完成、提交顺序。每库从最终 SQLite 导出 100 行，按原始行序核 ID 唯一、与预期双向差集为空，单列 failed、适用槽缺键与显式 MISSING。检查两侧同时缺槽，防止两边同漏。

```bash
score_cold() {
  local cold=$1 side
  "$py" - "$cold/expected.json" > "$cold/ids.json" <<'PY'
import json, sys
with open(sys.argv[1]) as source:
    print(json.dumps(json.load(source)["B"]))
PY
  for side in B I P; do
    "$py" -m tools.attr_eval.cli export-sqlite --db "$cold/$side/product_intel.db" \
      --out-ledger "$cold/$side/ledger.json"
    "$py" -m tools.attr_eval.cli score --lexicon "$lex" --ledger "$cold/$side/ledger.json" \
      --out-json "$cold/$side/score.json"
  done
  "$py" -m tools.attr_eval.cli score --lexicon "$lex" \
    --a8-run-a "$cold/I/predictions.jsonl" --a8-run-b "$cold/B/predictions.jsonl" \
    --a8-expected-ids "$cold/ids.json" \
    --a9-run-a "$cold/B/predictions.jsonl" --a9-run-b "$cold/P/predictions.jsonl" \
    --a9-expected-ids "$cold/ids.json" --out-json "$cold/consistency.json"
}

"$py" scripts/verify_m3_cold.py --m2-release "$candidate" --work-dir "$out/cold" \
  | tee "$out/cold.log"
score_cold "$out/cold" > "$out/scorecold.log"
```

- A8/A9 比较每个属性的成员分区和未归组集合，允许组 ID 重命名，排除 category 和双侧均无成员的 unobserved。核 manifest_complete=true、missing_expected_ids_a/b 为空，分别列 consistent_attributes、comparable_attributes、divergent_attributes、passed。分母为零不可核验。传 --bundle 时，三库驱动对可比属性 <30 另标 unverifiable、passed=null，须看 A8.json、A9.json，不能单凭进程退出码或 CLI 比率判过。
- A10 在同一静止水位核 recorded_source=pi_attr_groups.hit_count，actual_source 为 pi_item_observations_join_aliases+pi_items.groups_json。按商品键去重核组、别名和反向成员，含 active、pending、零成员、失败保留旧成功。drift_groups、incomplete_groups、material_conflict_groups、missing_groups 全为 0，缺独立来源判不可核验。

### 全段回放和重新建三库

[replay](../../scripts/m3_capacity/offline.py) 会跳过缺目录的段，其职责是核对 v2 事件和逐件语义。下列函数先核 15 段和最新试次时序摘要，再显式用 consistency 的 v2 包冷建三库，最后调用 bill。使用录制同版候选文件，plan.identity.release 是文件 SHA-256。函数在工作副本写 .lock、cost.json，输出另存至第二个参数。

```bash
audit_recording() {
  local root=$1 dest=$2 calendar=$3 trial
  mkdir "$dest"
  trial=$("$py" - "$root" "$candidate" <<'PY'
from pathlib import Path
import sys
from scripts.m3_capacity.bill import latest
from scripts.m3_capacity.source import SIZES, read, sha
root, release = map(Path, sys.argv[1:])
plan = read(root / "plan.json")
assert sha(root / "plan.json") == (root / "plan.sha256").read_text().strip()
assert sha(release) == plan["identity"]["release"]
for name in SIZES:
    folder = latest(root, name)
    assert folder and (folder / "done.json").is_file(), name
    assert read(folder / "done.json")["events_sha256"] == sha(folder / "events.jsonl"), name
print(latest(root, "consistency") / plan["identity"]["record_db"])
PY
  )
  "$py" -m scripts.m3_capacity replay --work-dir "$root" | tee "$dest/replay.log"
  "$py" scripts/verify_m3_cold.py --m2-release "$candidate" --work-dir "$dest/cold" \
    --bundle "$trial" --profile-json "$root/profile.json" | tee "$dest/cold.log"
  "$py" -m scripts.m3_capacity bill --work-dir "$root" --calendar "$calendar" | tee "$dest/bill.log"
  cp "$root/cost.json" "$dest/cost.json"
}

"$py" -m scripts.m3_capacity smoke --work-dir "$out/fixture" --m2-release "$candidate" \
  > "$out/smoke.log" 2>&1
printf '{}\n' > "$out/empty.json"
audit_recording "$out/fixture" "$out/check" "$out/empty.json"
score_cold "$out/check/cold" > "$out/scorebundle.log"
```

本地 smoke 用 360 条虚构记录、真实 SQLite、动态回环服务，受控触发 503、500、截断、计划中断和换址。期望 smoke OK、两次暂停，空日历下容量未证实。独立 replay 阶段通过 HTTP 发送拦截，校验冻结计划、profile、v2 清单、事件和语义。每段应恰有一行 replayed，顺序为 cold、warm、c4、c8、c16、consistency、stock、daily、stress、burst、insert、visual、interrupt、cycle、scan。scan 预期 replayed scan 0，全扫按 round 文件与时序验。旧试次、暂停分包、失败尝试沿 repair.json、part-*.db、events.jsonl 和作业归档另核。

### india 真实录制，仅供验收方执行

主对话发布完整录制和真实日历后，在同一版本代码根目录按第 2 节设置环境与 py、lex、out，加载上面两个 Bash 函数。跨代码目录时用同版词表覆盖快照中的绝对路径。先留原始计划、各段 done.json、修复链、日历及其摘要，再在空目录复制。若日历另存，calendar 指向实际文件。

```bash
export PRODUCT_INTEL_V4_LEXICON_DIR="$PWD/$lex"
candidate=/root/attr-dev/m2_r309/rel_m2_309_cand_v1.4cd2f3c.json
recording=/root/attr-dev/m3-capacity-repair
calendar="$recording/calendar.json"
sha256sum "$recording/plan.json" "$recording/profile.json" "$calendar" "$candidate"
cp -a --reflink=auto "$recording" "$out/recording"
audit_recording "$out/recording" "$out/real" "$calendar"
score_cold "$out/real/cold" > "$out/real/scores.log"
```

规格 §7 记录的开发实录预期 A8、A9 各 **32/32**，三库各 A10 偏差 0。核本次重建目录 $out/real/cold 与原 `consistency/*/cold-*/` 及 A8.json、A9.json。核清单先于预测。方案 §8.1 的授权百条另取干净 429 中预先冻结的原序 100 个唯一 ID，缺既有清单时先取前 100 并登记顺序哈希。驱动要求整包恰 100 条且每半批与按绑定回填顺序相符。大包先整包核验，在授权侧按原字段顺序逐 ID 读子集，保留原事件和每流位置，分别校两批与并集。若缺可用百条包或多源顺序无法直接适配，按方案独立驱动核对，单列此项证据状态。

## 4. 成本账与受控循环

**2026-12-15 08:09 UTC 追补，原账的物理卡归属。** 核查 M4 端点时发现，12 月 12 日起的 SSH 进程 2464721 将 india 的 18000 转发到本机 v3-lb 的 18100。按本机 ~/.local/state/infra-util/tunnels/fleet_keeper.log，12 月 14 日 04:18:19 至 15 日 02:19:48 UTC，9B 上游包含 L4 的 18040。原 stock 首段 17:29:03–17:54:00 内，lb/error.log 有发往 18040 和 A100 的 18000 的 chat/completions 上游错误记录。代理未开访问日志，无法逐次确认成功请求落在哪张卡。下文的单卡日历、卡时及据此推算的双组余量是原账假设下的结果，实际独占吞吐未证实。原账和原始时序保留。M4 通过指定物理卡直连、核同窗流量后重测。

单独复算使用第 3 节的可写副本与日历。输入格式和试次目录见 [Step 5](attr-m3-step5-recording.md)，本次共卡身份按 [bill.py](../../scripts/m3_capacity/bill.py) 填写。

```bash
"$py" -m scripts.m3_capacity bill --work-dir "$out/recording" --calendar "$calendar"
```

- 同一 A100 的 9B、4B 填相同物理 id、type=A100、topology=shared_a100。按真实会话给 sessions[].id、ready、双端 start/end、exclusive 和 service 凭据。用 inputs.sessions.hours 按设备区间并集对卡时，核 usable、gap、startup、charges。换址与换卡分别留证，缺连续会话如实列缺口。
- 核 population、layers、census_source、carry、backlog_source、scan_basis、visual_basis、visual_input/output 与 extra_seconds 的来源。窗口外费用只计一次。逐段查 stages 下的请求成功率和 usage、排队、慢窗、重做、写锁、WAL、磁盘，核 inputs.disk.total 与 margin。核 inputs.loads.stock.p.V、b、spec_b，V 按有图且允许补缺的槽合并为每件最多一次，按实际触发比例预留。
- 输出 cost.json 中 S1、S2 是录制配置排程，spec.cards={A100:2,L4:2}、spec.assumptions、spec.S1、spec.S2 为外推。各读 parts、subtotal、missing_parts、sensitivity.normal/short、wall、budget、margin、extrapolated、verdict、evidence_gaps、per_item_blockers。短会话用最短可用时长和最长间隙，另加未交块重做。墙钟余量 = budget − wall。缺项时保留「未证实」，illustration 只作估算。容量 verdict 和逐条阻断须同时报告。
- S1 用存量工作量 + 七天新增及前欠 + 七天全扫 + 窗外开销及中断，另报 pure、high。S2 取每日全扫 + 日增与前欠 + 窗外开销及中断，另报 actual、high。查 stages.scan.scans，P=max(相邻 s 之差)，F_measured=max(单轮 F)，F=max(每轮 F × max(1, population/n))。核每轮覆盖、PK 计划与 counts.examined、返回行、读耗时。T 取 T_observed、T_retry 与末批含前欠工时之最大值，再计额外开销和中断。验 S2.latency=P+F+T、latency_margin、controlled_max_latency，另列 day_end.unknown_interval、cold_unsettled。核 `stages.*.retries`、resolution.manual/pending 与 inputs.manual_review。
- 有基线循环另存于 /root/attr-dev/m3-cycle-baseline-01。独立复制后复算如下。主对话交接为 e4573ba，首轮 319 条 0 差异，插入并改写各一条、丢回调后次轮 320 条 2 差异，均结清，最大受控时延约 12.9 秒。该值只覆盖受控样本。全域 P、F 取 scan。bill 仅读当前目录最大编号，baseline_verified 要求 plan.identity.source_image_versions 为真且 cycle 两轮计数吻合。旧修复计划若缺该标志，应同时出示独立循环报告和总账缺口，保留两份冻结计划和来源摘要。

```bash
cp -a --reflink=auto /root/attr-dev/m3-cycle-baseline-01 "$out/cycle"
"$py" -m scripts.m3_capacity replay --work-dir "$out/cycle" --segments cycle
"$py" -m scripts.m3_capacity bill --work-dir "$out/cycle"
"$py" - "$out/cycle/cost.json" <<'PY'
import json, sys
bill = json.load(open(sys.argv[1]))
cycle = bill["stages"]["cycle"]
assert bill["inputs"]["image_policy"]["baseline_verified"]
assert [(r["n"], r["changes"]) for r in cycle["scans"]] == [(319, 0), (320, 2)]
assert not cycle["debt"]["n"] and not cycle["resolution"]["manual"]
assert len(cycle["controlled"]) == 2 and all(cycle["controlled"].values())
print("controlled_max_latency", bill["S2"]["controlled_max_latency"])
PY
```

**首验原账**　下表保留修正日历、当期全量分层后的数值。复验时使用副本复算，另核补录耗时和逐条结果。

| 配置 | S1 墙钟 / 余量 | S2 墙钟 / 余量 | P、F、T、总时延 / 余量 | 卡时、磁盘、人工与证据缺口 |
|---|---|---|---|---|
| 单 A100 共卡 | 753,836 秒 / −149,036 秒，超线约 41.4 小时（pure 737,409，high 1,097,021） | 3,041 秒 / 83,359 秒（actual 2,816，high 3,511） | P 43,200（实测 31,660，按已批偏差取计划值）、F 524（实测最大 420，按 609,049/487,532 外推）、T 2,117（T_observed 1,423，T_retry 125，含启动 694）、总时延 45,841 / 40,559 秒。受控最大时延 55.2 秒（修复目录 cycle） | 卡时 23.81 小时（同一物理卡，按并集）；磁盘需 71.9 GB，余 63.2 GB；人工清单 stock 5、insert 1；verdict 未证实 |
| 2 A100 + 2 L4 条件外推 | 430,781 秒 / 174,019 秒，约 48.3 小时（pure 418,681，high 552,529） | 2,423 秒 / 83,977 秒（actual 2,390，high 2,627） | 同上，P、F、T 与总时延不折半：45,841 / 40,559 秒 | 同上；verdict 未证实 |

正式回填（主对话，2026-12-15 UTC）：

- 代码与目录：bill 用 eeead15（e4573ba 加已批提前开扫 15bc3c2）运行，india 目录 /root/attr-dev/m3-code-eeead152c64568708ca2752a2dad8be80884ca3c，环境变量为 PYTHONHASHSEED=0、PYTHONPATH=$PWD/actuator/src、PRODUCT_INTEL_V4_LEXICON_DIR=$PWD/docs/attr-vocab/v3.0.9，解释器 /opt/product-hub/.venv/bin/python。录制目录 /root/attr-dev/m3-capacity-repair，日志 /root/attr-dev/m3-bill-v2.log。
- 摘要：plan.json 5c980a24…6b4d32d，profile.json 1ee5823a…b965447，calendar.json 0c4633d1…f9b4df1，cost.json bcf3a990…0ede5ce0。上一版失真日历和总账另存为 calendar.v1-distorted.json、cost.v1-distorted.json。
- scan 合并：smoke 目录的 scan/ 原样复制进修复目录，两目录 plan.json 摘要相同。两轮各 487,532 条全覆盖，F 为 305.1 秒和 419.8 秒，examined 1,588,309 行，missing_plan_rows 为 0。两轮都把全部记录判为差异，原因是冷扫描库没有已处理基线。有基线核漏由 m3-cycle-baseline-01 独立复核。
- 日历：Colab 运行时 v3-a100，GPU-a4f7db6c-ddca-d944-f382-d81c1b3aee5a，A100-SXM4-40GB。uptime 显示 2026-12-14T03:55:19Z 开机。9B（vLLM，pid 794）从 v3-a100.log 看 04:02:31 就绪，4B（pid 2488）从 v3-4b.log 看 04:06:53 就绪，startup 694 秒。写日历时这张卡仍在运行，所以 end 截在写入时刻。三个逻辑会话标签（india-a100-01、02-readdress、03-repair）共用这一个物理区间，因此 bill 如实列出「缺连续跨会话样本」。中断段实测的是换址，不是换卡。
- 当期分层：/root/attr-dev/census_m3_20261215.json，在 2026-12-15 03:36:38 UTC 只读统计四个 V4 数据集的全部行。分层键由 source.metadata 生成，与 plan.json 用的是同一段代码。population 为 609,049，共 14 层。
- 剩余三项证据缺口，均为已知限制，不是遗漏：
  - V 生成长度：M4 的 token 目标尚未定，visual_input 和 visual_output 留 0。
  - 有基线核漏：旧修复计划没有 source_image_versions，按上文要求另出示独立循环报告。
  - 真实跨会话换卡：本次没有发生回收。
- 逐条入账：stock 终态失败 5 条、insert 1 条，转人工清单。按用户裁定，这些不阻断容量结论，但阻断「逐条成功入账」的证明。

### 首验后补证与换卡预算（2026-12-15）

Sol 首验报告在 india 的 /root/attr-accept-m3-20261215.8j6BlVKo/report.md。A8、A9 实录各 32/32，封存百条各 30/30。A10 零偏差，A11 故障 18/18，S6 通过。独立复算确认有基线循环 319/0、320/2，欠账为 0，最大受控时延 12.92 秒。正式 V 输入及生成长度在 M4 重测。原始 cost.json 的证据缺口和逐条阻断须在复验报告中逐项核销。

两轮扫描跨版本核对见 india 的 /root/attr-dev/m3-scan-compare-01/compare.py（SHA-256 381ad963…）和 result.log。由 scan/0001/store/product_intel.db 的 pi_jobs 定位每轮 4 个作业，按 pi_v4_inbox 中的 round_id、record_id 配对。仅对 v2 范围内的 ID 查询只读源。两轮各 487379 个唯一 ID，新增 0、移出 0。348f028 和 eeead15 的 input_digest 对 cacheRefs 的处理不同，直接比较摘要会报 487379 条差异。用同一份只读输入分别按两个版本复算，487379 对全部复现，说明两轮共同覆盖的 payload、ruleId 和绑定没有观测到差异。首轮缓存引用缺证，轮间短暂改写也无法据此排除。P、F 沿用原录制完整范围。

按规格 §7 首验后裁定，M3 双组外推的 S1 原账用时 430781.461 秒，距 604800 秒剩 174018.539 秒。首轮启动 694 秒已在账内。令 n 为后续换卡造成的有效中断次数，g 为从失去服务到替代服务就绪的空窗（含重新启动），r 为重做成本，Δ 为补录导致的额外墙钟外推。通过条件为 **Σ(g + r) + Δ ≤ 174018.539 秒**。按原账 inputs.redo_seconds_per_interruption，每次未交 32 件重做估计 26.695 秒。

- 按每次开机后 24 小时回收、启动 694 秒估计，每会话可用 85706 秒。用 [interruptions](../../scripts/m3_capacity/bill.py) 对净工作量 430087.461 秒计算，需要换卡 5 次。若预算均分且 Δ 为零，每次空窗加重做最多 34803.7 秒（约 9.67 小时），扣除重做后空窗最多 34777.0 秒。若实际有 8 次中断，相应上限为 21752.3 秒、21725.6 秒。计入 Δ 后每次上限再减 Δ/n。
- 逐条 S2 另受 40558.628 秒余量约束，核最坏连续窗口内累计排队、空窗和补录增量，日工作量与单条时延分别复算。受控源从真实提交时刻起计时，原插入段保留实际收件时间和提交证据，区分补录实验与原作业。
- 用户批准真实换卡延至 M5 正式回填前实测。需记录实际可用周期、回收时刻、双端就绪时间、未交块重做与双组吞吐后重算。原账单 A100 仍超线 149036.150 秒。

### 首次返工后的补录与复算（42f0222）

india 代码在 /root/attr-dev/m3-code-42f0222a955b7f0eb5a582deadead2a5fdb6ff7a。原录制及总账保留，隔离补录目录 /root/attr-dev/m3-9b-redo-v2，核对目录 /root/attr-dev/m3-check-42f0222。原账按 §3 在副本上禁网重跑，15 段回放通过，cost.json 仅各段路径变化，A8、A9 各 32/32，三库各 398 组，A10 通过。

补录按[录制手册](attr-m3-step5-recording.md)先核允许清单 v2、原始请求哈希、旧输入与带 cacheRefs 的新输入，再禁网复现首轮。原始 18 次均为 9B 文本请求，HTTP 200、length 截断、输出 1536 tokens，最长连续空白 41508–44740 字符。相同输入上，前次已提交的文本调用出现 length 且有至少 128 个连续空白字符时，重做才加 frequency_penalty，第一轮 0.25、第二轮 0.5。逐条核原始请求、两次重做的参数与失败票据。

| 补录段 | 实发 9B | 成功 | 转人工 / 欠账 | A10 | 墙钟秒 | 首次观察至提交最大秒数（已成功） |
|---|---|---|---|---|---|---|
| stock | 6 | 4/5 | 1 / 1 | 20 组通过 | 125.339 | 42652.814 |
| insert | 1 | 1/1 | 0 / 0 | 10 组通过 | 24.335 | 39774.152 |

- 12 月 15 日 05:18:51–05:21:21 UTC，v3-l4-2 的 NVIDIA L4、vLLM 0.35.0、同款 9B。物理卡与会话记录在核对目录 l4.json。两段合计 149.674 秒（0.04158 卡时），启动至截账 3.03665 卡时。每次补录都按实计时。原计划摘要 5c980a24…，补录计划 774464fd…，补录报告 SHA-256 22a0943ecc8d74923e22d14fa23cd9b8780559510ccaf73853d4affc68868ba4。
- 存量余下 1 条仍有两次截断，最长连续空白分别为 11414 和 16439 字符。两轮已耗尽，保留人工项、欠账和原始故障。补录 record 及副本 verify 均退出 1，两段语义回放一致，两个 redo.json 逐字节一致。此项缺少成功提交时间，按规格 §7，原始失败和重做都计成本，单列逐条成功的缺口。补录库与原库分别出示。
- 插入项首次读到为 12 月 14 日 18:18:26.789 UTC，隔离库提交为 12 月 15 日 05:21:20.941 UTC。重做开始至提交 24.329 秒。用包含两次实验间等待的 T 计算，P + F + T = 43200 + 524.474 + 39774.152 = 83498.626 秒，余量 2901.374 秒。再计入已成功的存量样本取最慢值，合计 86377.289 秒，余量 22.711 秒。未成功项无有限时延。原段缺真实源写入时刻，受控提交另核 cycle。
- 附加成本敏感性分析保留原账全部耗时，按原段唯一件数将两段 L4 实耗额外计入。周增量成本取 125.338930 × 609049 / 3072 + 7 × 24.335323 × 1000 / 256 = 25514.882 秒。单卡基线加此成本为 779351.032 秒，超线 174551.032 秒。双组条件外推 456296.342 秒，余量 148503.658 秒，按上面的 24 小时会话假设换卡 5 次，每次空窗加重做最多 29700.73 秒，扣重做后空窗最多 29674.04 秒。双组日工作量外推 2517.747 秒。该估算依赖样本触发率，真实双组吞吐和换卡在 M5 回填前实测。
- 复算时按 §3 核原包，另将补录目录复制到新目录后执行下列命令。核对目录的 reconcile.py 读取副本与原账、补录账和 l4.json，输出可对照 sensitivity.json。Sol 独立核逐条及成本结论。

```bash
check=/root/attr-dev/m3-check-42f0222
trial=/root/attr-dev/m3-9b-redo-v2
cp -a --reflink=auto "$trial" "$out/redo"
status=0
unshare --net "$py" -m scripts.m3_capacity.redo verify --work-dir "$out/redo" || status=$?
test "$status" -eq 1
cmp "$trial/redo.json" "$out/redo/redo.json"
PYTHONPATH="$PWD:$PWD/actuator/src" unshare --net "$py" "$check/reconcile.py" > "$out/sensitivity.json"
cmp "$check/sensitivity.json" "$out/sensitivity.json"
```

## 5. 不退化清单

### 正式发布和历史基线

正式引擎基线依次为 M1 e48fbab、M2 4cd2f3c、M2.5 8b6e550。按 [M2.5 验收包的开发侧重建步骤](attr-m25-acceptance.md) 在授权原机从 dev_allowlist_r2 的 247 条批准决定重建，核来源、保护规则、决定留痕与两份原快照的 releaseDigest。评分和容量统一使用 3.0.9 候选，基础发布作参照。

| releaseId | releaseDigest |
|---|---|
| rel_m2_309_base | a1f09d6a40a0c63b134e1b7e9528857a77ec4cee4631a0db56b6812d378be587 |
| rel_m2_309_cand_v1 | 9198399ff76d3c65aae29520fa2a78c8687ba7e6caaa8fc26454dcd143608f5e |

- [ ] **M1**　干净 sealed_r5 的 429 条、confirm_v1/sealed_r3 的 193 条分套判。A1 ≥98%，难负误判 ≤2%，历史分别 429/429、193/193，难负 0/68、0/45。A2 精度 ≥95%、A3 有据召回 ≥90%，按品类 × 属性，各分母 <10 只报数。A4 硬参数 ≥98%，型号和机芯型号归 A2。每套 A11 六类各 3 次全 FAILED。换哈希种子禁网冷回放两次，逐条语义一致，正常每件 4B 路由 ≤1、9B 文本 ≤1，纯重归组零模型调用。
- [ ] **M2**　两套各验 A6 归组错并 0，抽取错值带入的混组单列，候选相对基础新增混组全计。A7 按属性全局同义对拆裂 ≤5%，历史分别 0.52%、3.18%。三套 A10 偏差 0。A12 专集 146 条、165 槽，精度 ≥95%、正例召回 ≥90%、同别名跨品牌串组 0、可比对 ≥21，覆盖不足判不可核验。候选基线 138/142、138/145、0、40 对。
- [ ] **逐槽对照**　M1 到 M2 的已裁定差异为干净集 0，确认集 R6.5 清空系列 3 处，A12 清空 3 处、俗称规则补系列 2 处。M2、M2.5、M3 同发布逐 ID、槽、值、状态、组和请求对账，另查所有新增差异。
- [ ] **M2.5**　按第 2 节跑全量与一键验收。真实 nginx/WS、代理身份与密钥（偶数位十六进制，解码 ≥32 字节）、属性中心 CSRF、人工/AI 审批边界、跨作用域拒配、批量决定、方案级概念、留痕、预览过期、维护只读、发布回滚、触发器及旧页面回归均应通过。脚本首行给出独立报告目录，核 pytest.log、perf.json 和 screens/ 下 12 张宽窄、明暗截图。2111 候选，未预热冷态、正常冷态、5 轮热态逐轮核首屏 ≤1000 ms、筛选翻页 ≤300 ms、展开图文 ≤1000 ms、批量最多 500 且 ≤3000 ms，failures 为空。性能页图片来自本地夹具。

### 授权侧封存复核与三套工作库演练

按 india 上 /root/attr-runs/m2_eval.sh 和 /root/attr-dev/m2_final_556bf76.sh 的用途，由授权侧核对实际文件与开关。以下为仓内入口方法，实现侧未读取或执行这两份脚本。全程在授权原机的私有工作目录输出。

1. 对干净 429、确认 193、a12_v1/sealed 各自核清单、排除范围、原序 ID、真值和 v2 摘要。按同一 M1 抽取配置、模型名、图像开关和同版 blob，基础、候选各建空库。[offline_eval](../../product_intel/offline_eval.py) 用 --engine v4 --mode replay --replay-format v2，指定 --replay-db、--record-ids、--profile-json、--m2-release、--use-secondary、--images、--chunk-size 32、--work-dir、--export-predictions、--export-group-index、--output。全包加 --strict-manifest-records，子集核双方 ID 精确相等。核事件耗尽、网络 0、两次导出和已验收语义。A11 新种子另开冷库，--fault-inject-preset a11 --fault-count-per-type 3 --strict-image-faults --export-fault-manifest，按原次预测评分。
2. 逐库以 [原 CLI](../../tools/attr_eval/cli.py) 的 export-sqlite --db … --out-ledger … 导出同水位账本。score 用 --lexicon docs/attr-vocab/v3.0.9、--gold、--predictions、--ledger、--min-support 10、--equivalence docs/attr-vocab/v3.0.9/equivalence.json 和 --out-json。先跑基础，候选加 --a6-baseline 指向**同套基础评分 JSON**。等价折叠只用于 A6/A7/A12。专集另给 --a12-cases 与 --group-index，核目录、成员、发布摘要和可比对，用对应真值核 A6。逐项读 metrics 与 gates，留分子、分母、差异及不可核验原因。
3. 从三套基础库各取静止 SQLite 备份（含已提交 WAL），保留原库及候选冷建对照。每套以备份所在目录 work 执行下列演练。每次切换后核 pi_profiles.active_release_id、维护锁释放及报告 phase=completed、verificationFailed=false、equivalenceCheck.equivalent=true、diffCount=0，a10Incremental 与 a10FullRebuild 均通过。独立重导组、别名、去重成员、命中数、待审与零成员组，同水位逐组核对发布后候选冷库、回滚后基础冷库。纯 CPU，模型调用 0。负例见 test_failed_verification_cli_and_lost_wake，校验失败应退出 1，留锁、原版本与差异。

```bash
"$py" scripts/v4_review_cli.py publish --store-dir "$work" --base-release-id rel_m2_309_base \
  --release-id rel_m2_309_cand_v1 --release-json "$candidate" --chunk-size 32 \
  --operator m3-accept --reason "M3 publish" --out-report "$work/publish.json"
"$py" scripts/v4_review_cli.py rollback --store-dir "$work" --release-id rel_m2_309_base \
  --chunk-size 32 --operator m3-accept --reason "M3 rollback" --out-report "$work/rollback.json"
```

### 42f0222 主对话回归

- 137 项专项通过，覆盖 tests/test_product_intel_m3_capacity.py、test_product_intel_v4_scheduler.py、test_product_intel_v4_m3.py、test_product_intel_replay_v2.py 和 test_product_intel_eval_infra.py。
- india 的 /root/attr-dev/m2_final_42f0222.log 与 /root/attr-runs/m2-eval-{base309,cand309v1}-42f0222。两发布摘要一致，6 份预测与 eeead15 逐字节相同，所有评分 metrics 相同，账本零差异。确认集综合评分退出 2（A5），A12 专集综合评分退出 2（A1、A2、A4、A5、A7），均与基线一致，按 §5 各套适用指标核查。A12 候选精度 138/142，召回 138/145，串组 0，可比对 40。三套发布、回滚各一次，等价检查 6/6 通过。

### S3、S4、S5 本地回归

回到第 2 节的本机会话，沿用第 3 节生成的 3.0.9 profile。若 bench 的末项断言中止，在同一环境下保留 out 路径，接着执行下方独立 S5 命令。

```bash
"$py" -m product_intel.offline_eval --engine v4 --m2-release "$candidate" \
  --profile-json "$out/fixture/profile.json" --s3-tier-benchmark --s3-m3-checkpoints --chunk-size 32 --include-chunks \
  --s5-trials 0 --work-dir "$out/checked309" --output "$out/s3-309.json" > "$out/s3-309.log"
"$py" scripts/bench_m25_m2.py --m2-release "$candidate" --work-dir "$out/m2" \
  2>&1 | tee "$out/bench.log"
```

- [ ] **S3**　核 s3-309.json 的 meta.benchmark=v4_m3_s3_tiers、meta.profileDigests.lexiconVersion=3.0.9、m2ReleaseDigest、s3Tiers、s3Scaling、s3Summary 和查询计划。1/5/10/20 万实际组，各跑新建、命中、热门、改写各 20 个满块。从归一开始到事务返回计 CPU，含 M3 修订与进度，PASSIVE 在块间。320 个 32 件块**每块 ≤200 ms**，报每档 p50/p95/max、超线块数、斜率，核无随总组数线性增长。
- [ ] **S4**　m2/s3.json、s4.json、s5.json 来自[原 M2.5 合成基准](../../scripts/bench_m25_m2.py)，默认抽取 profile 3.0.7、候选发布 3.0.9。10 万件单进程 CPU ≤900 秒，3125 满块核 S3。正式规模清单与 M3 持久检查点按下节另验。
- [ ] **S5**　经 GET /desktop/product-intel/groups 至完整序列化响应，≥20 万实际组，50 项/页，首、中、尾、最大属性、热门及筛选，核顺序、别名、hitCount 与精确 total。35 场景各 10 次，含高命中单/双/三字与零命中。s5.json 的 maxMs.paging ≤50 ms，跨全库子串搜索 excludeMerged ≤200 ms、includeMerged（默认）≤600 ms。逐场景保留冷次、热次与最大值。脚本先落报告再断言，复跑会另存同库结果。另在新检查点库真实合并 3 组再测。

```bash
rerun_s5() {
  "$py" - "$1" "$2" <<'PY'
import asyncio, sys
from pathlib import Path
from scripts.bench_m25_m2 import s5
db, dest = map(Path, sys.argv[1:])
dest.mkdir()
(dest / "tier").symlink_to(db.resolve(), target_is_directory=True)
asyncio.run(s5(dest))
PY
}
repeat_status=0
rerun_s5 "$out/m2/tier" "$out/s5-repeat" || repeat_status=$?
echo "S5 repeat exit $repeat_status"
"$py" - "$out/checked309" <<'PY'
import sys
from contextlib import closing
from product_intel.store import ProductIntelStore
with closing(ProductIntelStore(sys.argv[1])) as store:
    pid = store.list_profiles()[0]["id"]
    ids = [store.create_group(profile_id=pid, attr_code="bag_style",
                              canonical_name=f"M3-merged-fixture-{i}")["id"] for i in range(4)]
    store.merge_groups(ids[1:], ids[0])
    with store._borrow_readonly_conn() as db:
        print(db.execute("SELECT count(*) FROM pi_attr_groups WHERE merged_into_group_id IS NOT NULL").fetchone()[0])
PY
rerun_s5 "$out/checked309" "$out/merged"
if (( repeat_status != 0 )); then
  rerun_s5 "$out/m2/tier" "$out/s5-confirm"
fi
```

按各轮原报告判读。复测通过仍须列出首轮及中间轮次的失败场景。

### S4 带 M3 检查点的单进程复算

--s3-m3-checkpoints 只作用于分档基准。以下沿用 [S3 的持久提交方式](../../product_intel/v4_scale_bench.py)，每 32 件一个独立清单，按 offline_eval 的 v4_gc_frozen_scope 在编译后冻结静态对象，单进程串行 mock，含请求票据、冷启动、驱动、归一、计数、作业进度和最终 WAL 检查点。A10 在停止计时后独立复核。此处使用第 3 节生成的 3.0.9 快照。正式 S4 由验收侧使用 [M2 §8.3](attr-m2-design.md) 的 india:/root/attr-scale/scale_ids.json，SHA-256 须为 bdd4bdbc5f17a1c6c2cb44585d26564b86504bcbe691e678d6ff9bd144295b96。核十万唯一 ID、四源、原序，将 profile 设为 $out/fixture/profile.json，ids、records 设为清单及对应只读 JSONL 路径。真实规模集仅计性能。下面的输入准备只适用于本地合成复测。

```bash
profile="$out/fixture/profile.json"
records="$out/m2/mock.jsonl"
ids="$out/synth-ids.json"
"$py" - "$ids" <<'PY'
import json, sys
with open(sys.argv[1], "w") as output:
    json.dump([f"synth{i:06d}" for i in range(100000)], output)
PY
```

输入准备好后执行，保留 scale/s4.json 的逐块值、槽分布和 scale/score.json。正式与合成各用独立输出目录。若预算断言中止，保留报告并单独执行末尾两条 A10 命令。

```bash
"$py" - "$candidate" "$profile" "$ids" "$records" "$out/scale" <<'PY'
import asyncio, sys, time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from product_intel import v4_jobs as jobs
from product_intel.offline_eval import iter_record_chunks_from_jsonl, load_record_ids_json
from product_intel.service import ProductIntelService
from product_intel.v4_checkpoint import prepare_block
from product_intel.v4_dispatch import ItemClient
from product_intel.v4_engine import _extract_single_v4_m1, finalize_and_persist_v4_chunk, v4_input
from product_intel.v4_scale_bench import v4_gc_frozen_scope
from scripts.m3_capacity.driver import DATASETS, MODELS, bootstrap
from scripts.m3_capacity.source import save
from scripts.verify_m3_cold import Local

async def measure(release, profile, ids, records, work):
    work.mkdir()
    cpu, wall = time.process_time(), time.perf_counter()
    order = load_record_ids_json(ids)
    assert len(order) == 100000
    svc = ProductIntelService(work, transport=Local(record_requests=False))
    args = SimpleNamespace(m2_release=release, profile_json=profile,
                           primary_url="http://primary/v1", secondary_url="http://secondary/v1")
    pid = bootstrap(svc, args, MODELS)
    compiled, frozen, config, settings = svc.v4.context(pid)
    config["images"] = False
    pool = svc.v4.pool
    model = pool.client(settings)
    startup = time.process_time() - cpu
    times, outcomes, slots, sources = [], Counter(), Counter(), Counter()
    with v4_gc_frozen_scope():
        for rows in iter_record_chunks_from_jsonl(records, record_ids=order, require_id=True, chunk_size=32):
            ticket = jobs.freeze_manifest(svc.store, jobs.scope_for(pid, ""), rows, config, concurrency=1)
            run = jobs.claim(svc.store, ticket, config)
            cp = prepare_block(svc.store, run, rows)
            entries = []
            for pos, row in zip(cp.positions, rows, strict=True):
                ds = row["datasetName"]
                sources[ds] += 1
                item = v4_input(row, compiled.bindings_by_dataset[ds], use_images=False)
                client = ItemClient(pool, model, run, pos, pool.generation)
                entry = await _extract_single_v4_m1(compiled=compiled, record=item, model_client=client,
                                                     allow_visual_routing=False, job_id=ticket)
                entries.append(dict(entry, inputDigest=pos.input_digest))
                slots.update(entry["result"]["attributes"].keys())
            _, stats = finalize_and_persist_v4_chunk(compiled=compiled, extracted_entries=entries,
                checkpoint=cp, m2_release=frozen, store=svc.store, persist_result=True, compact_trace=True)
            assert stats["cursor"]["eof"] and stats["cursor"]["processed"] == 32
            times.append(stats["groupingAndLedgerCpuMs"])
            outcomes.update(stats["outcomes"])
            if len(times) % 250 == 0:
                print("blocks", len(times), "cpu", time.process_time() - cpu, flush=True)
    await svc.close()
    wal = svc.store.close_v4_writer(checkpoint_truncate=True)
    svc.store.close()
    report = dict(cpu=time.process_time() - cpu, wall=time.perf_counter() - wall, startupCpu=startup, wal=wal,
                  sources=sources, slots=slots, outcomes=outcomes, chunkCpuMs=times)
    save(work / "s4.json", report)
    print(report["cpu"], report["wall"], len(times), max(times), outcomes)
    assert set(sources) == set(DATASETS) and outcomes == {"ok": 100000}
    assert len(times) == 3125 and max(times) <= 200 and report["cpu"] <= 900

asyncio.run(measure(*map(Path, sys.argv[1:])))
PY
"$py" -m tools.attr_eval.cli export-sqlite --db "$out/scale/product_intel.db" \
  --out-ledger "$out/scale/ledger.json"
"$py" -m tools.attr_eval.cli score --lexicon "$lex" --ledger "$out/scale/ledger.json" \
  --out-json "$out/scale/score.json"
```

### S4 正式数据与逐块 S3 留痕

2026-12-15 用户裁定 M3 通过，进入 M4。本次 S3/S4 尾延迟仅作观察，免于重设计，免列为 M5 阻断。见[规格 §7](../attr-spec.md) 的 129ea95 记录。

india 首验目录 /root/attr-accept-m3-20261215.8j6BlVKo，单独诊断目录 /root/attr-dev/s4-diag-01。复验目录 /root/attr-accept-m3-r2-MMpCJUPU，首轮输出在 scale/，确认轮在 s4-confirm-solo/scale/。四轮使用同一清单、同一份导出、相同 profile（1ee5823a…）及 s4.py（5f1371c1…），禁网单进程，CPU 总计 ≤900 秒、每个满块分组与账本 CPU ≤200 ms。验收后独立导账核 A10。

| 轮次 | 成功件数 | CPU 秒 | 墙钟秒 | 3125 块最大 ms | A10 | scale/s4.json 摘要 |
|---|---|---|---|---|---|---|
| eeead15 Sol 首验，前段与封存复跑重叠 | 100000 | 927.069 | 1014.125 | 185.870 | 106114 组零偏差 | d879e5a5… |
| eeead15 主对话单独诊断 | 100000 | 868.392 | 956.929 | 128.337 | 106114 组零偏差 | 78c303dc… |
| 42f0222 Sol 复验首轮，单独运行 | 100000 | 920.769 | 1006.221 | 351.632 | 106114 组零偏差 | 73546411… |
| 42f0222 Sol 复验确认轮，单独运行 | 100000 | 892.638 | 983.188 | 300.897 | 106114 组零偏差 | eaf5cc95… |

复验首轮第 190 块超线，确认轮第 1081、1877 块分别为 300.897、217.364 ms，块号从 1 起。另有一次启动与短审计重叠，已中止，日志在 s4-confirm/。有效两轮的 chunkCpuMs 中位数分别为 60.059、57.368 ms，合计分别为 191.940、184.898 秒。总 CPU 扣除这部分后还有约 728.829、707.740 秒。总耗时和单块峰值需分别定位。

## 6. 隔离审计、限制与待办

- [ ] **范围**　以 4cd2f3c 之后至验收提交为总审查区间，包含 M2.5。以 M2.5 通过记录 1e53f91 后的提交为 M3 专查范围，含方案、实现、合并、修复和本包。引擎节点 fdd7f59、f7c492e、d0b8cce、348f028、9a3300c、7d5c104、e4573ba。另核词表和评分器零差异，规格改动只来自已裁定记录。后续补账提交一并审查。

```bash
end=$(git rev-parse HEAD)
git log --reverse --oneline 4cd2f3c.."$end" > "$out/commits.txt"
git diff --name-status 4cd2f3c.."$end" > "$out/files.txt"
git diff 4cd2f3c.."$end" > "$out/since-m2.diff"
git diff -U0 1e53f91.."$end" > "$out/m3.diff"
git log -p --diff-merges=first-parent -U0 1e53f91.."$end" > "$out/m3-history.diff"
git diff --exit-code 4cd2f3c.."$end" -- docs/attr-vocab tools/attr_eval
git log --oneline 4cd2f3c.."$end" -- docs/attr-spec.md
```

- [ ] **封存字面量**　仅授权侧在私有目录从历次封存、确认集、A12、候补和已曝光材料提取记录 ID、商品标题、型号、稀有连续片段、图片地址与哈希。按文件和行号对 m3.diff 与 m3-history.diff 的新增行做固定字符串扫描（用 rg -n -F -f 读取去空行的本地字面量文件），覆盖曾加入后删除的内容。另检查转义字串、拆分拼接、正则、查表、ID/哈希分支及测试期望值，对 NFKC、大小写、空白和标点归一后复扫。逐个命中回溯提交与公开词表、通用规则或虚构夹具的独立出处。明细留原机，对外只给结论、通用原因和虚构例子。
- [ ] **数据来源**　后端和 M3 专项使用仓内虚构记录、mock/回环、临时 SQLite。三库 mock 用 [fictional](../../scripts/verify_m3_cold.py)，回环来自 [smoke.py](../../scripts/m3_capacity/smoke.py)，M2.5 来自 [synthetic 夹具](../../tests/fixtures/m25_synthetic_fixture.py) 和 [性能库生成器](../../scripts/build_m25_perf_db.py)。首验真卡录制按原清单 /root/attr-dev/allowed_ids_v1.json（492453 个 ID，文件 SHA-256 为 695d4ac7a09668fe130aff0de209ff240f7bb166a9d95a560af17ba3d7974a2b）审计，核冻结计划及 SQL 限域留痕，原包只作历史核对。
- [ ] **已批隔离偏差**　授权侧复核旧封存的 12 条与 v1 重叠，1 条进入 stock，现行三套与原计划零交集。旧封存历史对照排除 /root/attr-sealed/exposed_m3_dev_overlap.PRIVATE.json 中的 12 条。用户批准保留原录制。后续新录制及补录一律核 /root/attr-dev/allowed_ids_v2.json（492300 个唯一 ID，文件 SHA-256 为 d2d991c6c435de5b9dc068426204d0c6e650ba5546904d98d6767c242ee6bf32）。v2 比 v1 多排除 153 条，原计划 consistency 有 1 条、stock 有 2 条落在差集。区分扩大排除范围与实际历史封存重叠。核本次补录仅含 v2 范围内的 6 条。

### 已知限制与 M5 前待办

- 单卡超线，当前账号同时只能有一张 A100。M5 回填前落实两组卡、会话可用性和共享资源，按实际吞吐复算。中断只实测了换址，真实跨会话换卡仍需留证。
- 9B 偶发大量空白导致截断。规格 §7 记录存量 5 条、插入 1 条，按正式账再核同摘要三次失败、人工清单、欠账与处置。源引用未变的原址换图不可发现。
- V 的输入/输出 token 与像素覆盖只用于 M4 成本预留。按实际 usage 核上下界，输出配额不能代替生成长度。A5 留待 M4。
- 历史尾延迟有 S5 并跑 1179 ms、M2.5 筛选首轮 321 ms，保留原始轮次并排查。跟进别名标记漂移、片假名短词边界、修饰词窗口误拦。
- M5 前落实 india nginx 认证部署、审核者和发布者名单、AI 独立账号与属性中心以外模块的 CSRF。同步恢复、生产回填和增量自动触发在 M5 执行。

## 7. 实现侧结果行（2026-12-15 UTC）

e4573ba，Linux arm64，Python 3.12.3，pytest 9.2.0。全量、专项和部分压力测试有并跑，耗时取各自报告。补充 S4 首轮以 nice 10 执行，复跑用默认优先级。首次新工作树缺 dist-web，首页断言 404，补构建后从头重跑全量。第 2 节已把构建放在测试之前。

| 运行 | 本次输出 |
|---|---|
| 后端全量 / 原评分器 | 425 passed in 856.65s（含 nginx 文件 13 项） / 46 passed in 72.71s |
| M3 专项 | 110 passed in 426.85s，含 v4_m3 51、v4_scheduler 48、m3_capacity 11。原评分器 A11 marked_failed=18，total_injected=18，missed_injections=[] |
| M2.5 | typecheck、build 通过，22 passed in 254.05s，12 张 PNG，failures=[]。七轮首屏、筛选、图文、批量最大 445.6、224.9、136.2、2111.1 ms |
| 三库单源虚构 | A8 9/9、A9 9/9，各库 100 行，失败与缺键 0，26 组，A10 全过 |
| 三库四源回环 v2 | A8 31/31、A9 31/31，各库 100 行，失败与缺键 0，54 组，A10 全过。两组三库独立 CLI 结果吻合 |
| smoke / replay / bill | smoke OK，暂停 2 次，replayed 15 段合计 674 条（跨段重复，scan 0）。cycle 为 9/0、10/2（扫描数/差异数），baseline_verified=true，单独复制 cycle 复算时受控最大时延 0.140 秒。insert 重做 2+2 次，恢复 1 件、转人工 1 件。空日历下两配置 S1/S2 均为「未证实」 |
| S3 | 原入口 320 块最大 57.706 ms。带检查点的默认 profile 最大 107.983 ms。显式 3.0.9 的 320 块超线 0，四档 p50 36.615/37.662/39.659/37.418 ms，p95 48.755/48.661/54.694/52.633 ms，max 75.395/76.083/66.032/80.301 ms，p50 斜率 +0.0381 ms/万组 |
| S4 合成 | 原基准 100000/100000，CPU 317.865 秒、墙钟 591.723 秒、3125 满块最高 63.925 ms。M3 持久提交两轮均 100000/100000，A10 均 100017 组零偏差。初版命令漏用 v4_gc_frozen_scope，CPU 486.078 秒，块 1204、1653、2328、3067 超线，最高 206.116 ms，触发断言。按第 5 节与原基准对齐后，CPU 472.063 秒、墙钟 696.681 秒、3125 块最高 62.005 ms，超线 0。 |
| S5 | 分页 / 排除已合并搜索 / 默认搜索。201280 组并跑首轮 24.862 / 225.470 / 635.690 ms，两档搜索超线，bench 退出 1。同库独立复测 18.682 / 572.687 / 442.116 ms，排除合并的 00 首页第 3 次超线。再核 18.482 / 142.968 / 435.518 ms。3.0.9 检查点库实际合并 3 组后，201281 个未合并组，17.951 / 121.599 / 442.014 ms。 |

真实录制、卡型日历、封存字面量扫描、各套封存指标、三套正式工作库的发布回滚及真实规模集留给主对话与授权验收方。
