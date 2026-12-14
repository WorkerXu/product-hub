# Product Hub M2.5 自动化验收

基线为 c4a99c0。规格见 [attr-spec §6–7](../attr-spec.md)，测量协议见 [设计 §7、§8、§11](attr-m25-design.md)。从 product-hub 仓库根执行。验收人运行测试并逐张查看 PNG。

## 环境和入口

Linux、Python 3.12、uv、Node.js、pnpm、已有 Playwright Chromium 和中文字体。认证用例依赖 /usr/sbin/nginx 及 auth_request 模块。回环端口动态分配，默认无头运行。首次准备使用锁文件。

```bash
uv sync --frozen --extra dev
pnpm --dir web install --frozen-lockfile
```

本机使用现有 Chromium 156.0.8078.4。其他机器若 Playwright 已安装对应版本浏览器，可省掉 --browser-executable。缺少浏览器时运行 .venv/bin/playwright install chromium。

```bash
bash scripts/accept_m25.sh --browser-executable /home/ubuntu/.cache/ms-playwright/chromium_headless_shell-1248/chrome-headless-shell-linux-arm64/chrome-headless-shell
```

脚本依次运行 typecheck、build、生成基准库、审核与旧页面 E2E、性能测试。第一行输出独立目录，内含 perf.db、screens 下 12 张 PNG、pytest.log、perf.json。预期 22 passed，failures 为空。Vite 会提示主包大于 500 kB。所有自定义参数由 tests/e2e/conftest.py 注册，可追加 --headed。仅重跑性能时执行下列命令，指向全新目录。

```bash
export PYTHONHASHSEED=0
out=$(mktemp -d /tmp/m25-perf.XXXXXXXX)
.venv/bin/python scripts/build_m25_perf_db.py --mode synthetic --seed 20261214 --out "$out/perf.db"
.venv/bin/python -m pytest tests/e2e/test_m25_review_perf.py \
  --perf-db "$out/perf.db" --perf-report "$out/perf.json" \
  --browser-executable /home/ubuntu/.cache/ms-playwright/chromium_headless_shell-1248/chrome-headless-shell-linux-arm64/chrome-headless-shell -sv
```

每例由独立 Uvicorn 子进程通过真实 create_desktop_app 托管 dist-web。浏览器连接 127.0.0.1，proxy_headers=False。功能夹具复用阶段 1 虚构词表与 85 件商品，覆盖 3 个 32 条块。模型设置与试跑使用进程内的回环测试端点。性能库拷贝到临时目录后才启动服务。原库只读，构建脚本拒绝覆盖已有文件。

在 `proxy_authenticated` 模式下，`PRODUCT_HUB_PROXY_SECRET` 必须是偶数长度的随机十六进制串，至少 64 个字符，解码后至少 32 字节。缺失或格式、长度不合要求时，服务启动报错退出。手动配置时用 `openssl rand -hex 32` 生成一次，将同一串原文填入后端环境变量和 nginx 的 `X-Product-Hub-Proxy-Secret` 请求头（含 `/_internal/auth/ws-cookie` 子请求）。自动化夹具用 `secrets.token_hex(32)` 生成并传给两端。

## 规格对照

下表测试名位于 tests/e2e/test_m25_review_e2e.py，旧页面与会话在 test_product_intel_csrf_regression_e2e.py，速度在 test_m25_review_perf.py。

| §6 / §7 条款 | 自动化入口 | 检查内容 |
|---|---|---|
| 待审队列 | test_queue_filters_and_order | 六分节计数、行六项内容、属性/品牌/票型/商品数联合过滤及双向排序，逐行比 SQLite ID |
| 状态与竞态 | test_stale_request_empty_and_retry | 延迟旧响应、加载态、最新结果、503、重试、无结果和重置 |
| 图文 | test_expand_lazy_images_and_retry | 展开前零样本图，5 卡同排、两票、词面高亮、lazy、无来源页、403 占位及重试恢复 |
| 人工与 AI | test_ai_restrictions、test_queue_themes_and_spot_check | 脚本伪报人工仍被拒，分歧、跨品牌、同品牌多目标逐项验证。AI 批准进入待人抽查，人工确认及改判，核对版本与决定前后留痕 |
| 批量 | test_cross_page_limit_and_replay | 跨页批准、选填理由、幂等重放、501 拦截、500 条驳回 |
| 指定到已有概念 | test_assign_strict_scope | 跨属性/跨品牌禁用，同域搜索过滤、批量指定和落库 |
| 保护规则与并发 | test_guards_and_conflict_resubmit | 316L 规格保护与 R6.5 同批拦截，核对整批回滚。另注入真实并发改判，409 后仅重提剩余项 |
| 新概念、发布与回滚 | test_concept_preview_publish_and_history | 重名、退役名和标志拦截，简短理由新建。精确预览 85 件、候选命中 43、标准名额外命中 42，检查样例、分组与待抽查提示。经预览 API 支持的 exactPreviewMaxItems=20 触发真实抽样分支，样本上限 5,000，85 件全部入样。检查警示、组与概念估算标记、二次确认、202 进度、版本及审计、组目录标记、双向回滚和公开词表逐文件摘要 |
| 所选发布 | test_selected_preview_rejects_drift | 选一条、改动候选使预览失效，拒绝旧指纹、重新预览、核对所选 ID 及剩余待发布数 |
| 等价失败与维护 | test_failed_verification_maintenance 两个参数 | 临时子进程执行真实重建后注入成员差异，检查原版本、维护锁、只读浏览、写按钮、503，分别走重试和回滚 |
| 方案、节点、属性 | test_profiles_attributes_nodes_and_renewal | 新建/编辑/删除、示例方案、发现开关、继承屏蔽、清 Cookie 续期 |
| 组与别名 | test_group_alias_merge_and_delete | 新建、转正、编辑、添加/删除别名、提升标准词、删除单组、合并、批删 |
| 新属性发现 | test_discovery_adopt_and_ignore | 采纳及忽略 |
| 试跑、批跑、设置 | test_single_batch_bindings_and_settings | 单条试跑、创建/编辑/切换自动触发/解除绑定、批跑至完成、保存及连接测试、清 Cookie 续期 |
| 身份与并发 CSRF | test_authenticated_identity_switch_and_concurrent_tabs、test_empty_cookie_single_renewal_across_tabs、test_renewal_retry_failure_is_visible | nginx Basic Auth 下锁定用户，过期签名和另一账号令牌各触发真实 403，逆序交付，跨标签页只续一次，重试沿用原请求。清空 Cookie 并发写、连续失败只重试一次、普通权限错误零重试 |
| 速度 | test_review_budgets | 下节 4 项硬断言 |
| 视口和主题 | test_queue_themes_and_spot_check 及图文、弹窗、拦截、发布、失败用例 | 截图矩阵见下文 |

既有页面共 28 + 2 个写调用点。测试从真实控件发起，逐次检查写接口、方法、状态、Cookie 与请求头一致，并检查关键结果。复用 tests/test_product_intel_v4_m25_nginx.py::test_nginx_auth_chain 覆盖真实 nginx → Uvicorn 审核 API、WebSocket、MCP、favicon 和伪造头。独立复跑可用 .venv/bin/python -m pytest tests/test_product_intel_v4_m25_nginx.py -v。

§11 其他回归由 tests/test_product_intel_v4_m25_review.py 提供。test_t1_* 覆盖异常分类、人工/AI 权限、改判和原子留痕。test_t3_*、test_t4_* 覆盖等价校验、多值原子拒配和去重、零成员组、槽位恢复、失败续跑及历史概念。test_t5_* 覆盖同快照指纹、触发器逐表增删改、回滚、迁移重跑、跨方案及任务进度漂移。test_t6_shared_cache_eviction 和 test_queue_cold_labels_match_compiled_release 分别核对并发缓存、冷读展示字段与编译结果。

## 性能协议与记录

本机为 Linux aarch64 Neoverse-N1，4 个逻辑 CPU、ext4、Python 3.12.3、SQLite 3.45.1。Chromium 1440×900、zh-CN，回环直连，无网络限速。报告包含 collect_runtime_environment、浏览器版本、数据库 SHA-256、启动耗时、逐次样本、请求时间和 GC 超过 20 ms 的记录。

固定种子 20261214，2,111 条待审、13 属性、1,368 条系列、100 个品牌作用域含 743 条空域。六分节按设计 §1.2 分别为 307、491、253、0、1,007、53。跨品牌/多去向的非空用例放在功能夹具。每条 5 个样本，JSON 平均 3,535 B。公开 3.0.9 配置加虚构写法和商品，带基础发布。两次构建 SHA-256 均为 f501ca826a028a8d30cdac356979c3475889f9eb1f9c936c130e9e3a36b027f7。跨 SQLite 版本的文件字节一致性未实测。

- 未预热冷态和正常 lifespan 预热冷态各启独立 Uvicorn 和 Chromium。前者仅在测试子进程绕开预热，首次决策计入完整编译。后者把编译耗时计入服务启动。5 轮热态复用正常进程，每轮恢复原始库、新建 BrowserContext 清除 SWR 与浏览器缓存。
- 首屏从切入页签的 click 捕获到 status 与 50 条候选可见、aria-busy=false 后双 rAF。筛选从选项 click 或 input 到新列表同样完成绘制。覆盖六节、全部、末页 offset=2100、回首页、更新时间降序、写法升降序、系列/一致/最少 500 件/品牌组合、无结果搜索和重置。无结果搜索包含 150 ms 输入防抖。
- 展开从行按钮 click 到 5 卡文本高亮，再等视口交集内主图解码、naturalWidth>0 和双 rAF。首屏零图片。**本地静态夹具不证明真实图床速度。**
- 每轮先批准 500 条，再驳回另 500 条。从 click 到 500 条结果在页面可见、操作栏清空并双 rAF。另核对后端实际处理数、ID、操作类型与非重放。请求失败、HTTP 错误、pageerror、console.error、顺序或条数不一致、可见正常图失败、任一轮任一项超过硬上限均失败。热态 p95 用 nearest rank，5 次时取最大值。

一键命令实测 22 passed in 211.51s。下表单位为 ms，热态取 5 轮。

| 项目 | 未预热冷态 | 预热后冷浏览器 | 热态 p50 | 热态 p95 / max | 硬上限 |
|---|---:|---:|---:|---:|---:|
| 队列首屏 | 313.5 | 141.7 | 141.8 | 258.7 | 1000 |
| 筛选/翻页 | 201.2 | 188.2 | 201.7 | 219.2 | 300 |
| 可见图文 | 108.7 | 77.7 | 78.0 | 124.7 | 1000 |
| 500 条批量 | 1934.6 | 644.7 | 416.8 | 677.4 | 3000 |

未预热、预热两次的服务启动分别为 2491.2 / 3819.5，首编译 1498.4 / 1398.6，浏览器启动 65.5 / 54.4。每次 5 张主图均可见，文字就绪为 76.2 / 44.6，热态最高 69.3。热态批准、驳回各自最大值为 677.4 / 299.0。

最慢操作依次为 empty 201.2 ms、empty 188.2 ms、empty 219.2 ms。empty 表示无结果搜索。含排序字段的最慢组合依次为 series + agree + raw_surface ASC 127.2 ms、updated_at DESC 110.6 ms、series + agree + raw_surface ASC 140.8 ms。第 43 页最高 60.5 ms。

曾有一次热态第 4 轮切入跨品牌空节耗时 441.1 ms，硬断言失败。随后增加请求计时和 GC 日志。复测观察到超过 200 ms 的第 2 代 GC 停顿，原超线轮缺少对应时序，原因未确认。所有轮次均按原上限计分。

## 截图自查

使用 Chromium 原始视口，直接截图，无拼接。01、02、05–12 为 1440×900。以下为本轮逐张查看记录。

| 文件 | 已核对 |
|---|---|
| 01_queue_wide_light.png | 浅色首屏，六节计数、写法到目标、待人抽查和底部批量栏、选填理由 |
| 02_queue_wide_dark.png | 深色选中行与普通行有区分，待抽查徽章、筛选和操作文字可读 |
| 03_queue_narrow_768_light.png | 768×1024，分节区、筛选折行、两条候选、操作栏换行 |
| 04_queue_narrow_390_dark.png | 390×844，卡片两票和建议目标可读，分节区横滑，整页无横向溢出 |
| 05_row_expanded_media_and_error_light.png | 5 卡并排，4 图加载、1 图失败占位及重试、两票引用和词面高亮 |
| 06_modal_concept_picker_dark.png | 深色选择器完整显示搜索框、同域列表、建议徽章和按钮 |
| 07_modal_new_concept_light.png | 品类、标题字段、相似概念提醒、单字理由和确认按钮完整 |
| 08_guard_blocked_panel_light.png | 双条拦截原因、缺失规格、整批未提交、剔除 2 条重提 1 条 |
| 09_modal_publish_preview_exact_light.png | 85 件精确计数、抽查提示、额外命中样本、分组增量和确认框 |
| 10_modal_publish_preview_estimated_light.png | 估算警示、精确上界、低频漏抽与误差局限、概念和分组均标样本估算 |
| 11_publish_fail_and_maintenance_dark.png | 页头维护条、未切版本、成员差异及回滚/重试入口同屏 |
| 12_modal_history_rollback_dark.png | 当前版、操作者及时间、规则与概念快照、旧版预览回滚入口 |

## 可选外部图床诊断

使用本地权限 0600 的 HTTPS URL 字符串 JSON 数组，输出仅含主机、耗时和结果。可在一键命令后追加 --measure-live-images --live-image-urls-file "$urls" 输出 perf.live.json。单独运行时可用以下公网占位图样例。

```bash
out=$(mktemp -d /tmp/m25-images.XXXXXXXX)
urls="$out/urls.json"
(
  umask 077
  cat > "$urls" <<'JSON'
["https://placehold.co/180x180.png?text=Bag+01","https://dummyimage.com/256x256/47736a/ffffff.png&text=Bag+02","https://placehold.co/320x320.png?text=Bag+03","https://dummyimage.com/400x400/91613e/ffffff.png&text=Bag+04","https://placehold.co/500x500.png?text=Bag+05"]
JSON
)
.venv/bin/python scripts/bench_m25_live_images.py --urls-file "$urls" --out "$out/live.json" \
  --browser-executable /home/ubuntu/.cache/ms-playwright/chromium_headless_shell-1248/chrome-headless-shell-linux-arm64/chrome-headless-shell
```

India 端缺少 Chromium，使用同一脚本 --http-only 从原机读取开发库候选中三个业务图床各 3 个无查询串的 HTTPS 地址，顺序直连，httpx 下载并用 Pillow 解码，全程不发送 Referer。9/9 成功，p50 1,097.8 ms，最慢 5,391.0 ms。oss.leixiaoan.com、imgs.eshetang.com、productimg.xbiao.com 各自最高 5,391.0、1,457.5、1,503.7 ms。临时地址文件留在原机测完即删。另用本机 Chromium 对两个公网占位图服务的 5 张虚构图做脚本自测，5/5 解码成功。外链结果仅作参考。

## M2 回归

```bash
export PYTHONHASHSEED=0
out=$(mktemp -d /tmp/m25-regression.XXXXXXXX)
candidate=/tmp/m25perf/candidate.json
.venv/bin/python -m pytest tests --ignore=tests/e2e -q
.venv/bin/python -m pytest tools/attr_eval/tests -q
.venv/bin/python scripts/bench_m25_m2.py --m2-release "$candidate" --work-dir "$out/m2"
```

前两项本机结果为 304 passed in 457.08s 和 46 passed in 64.81s。第三项传入正式候选发布 JSON 及尚不存在的目录。本机复用了阶段 1 已有的 /tmp/m25perf/candidate.json，脚本校验实际编译摘要。输出 s3.json、s4.json、s5.json。10 万条虚构输入与阶段 1 同 SHA-256。阶段 B 默认方案加载 v3 配置，显式传入的候选发布绑定 3.0.9。

采用阶段 B 实际分组账本与 FastAPI 序列化路径，测单请求墙钟时间。S3、S4 以 CPU 时间判定。

| 检查 | 本机结果 | 上限 |
|---|---|---|
| S3 | 1 万、5 万、10 万、20 万组各 80 块，四档 p50 32.371、36.614、35.182、38.589 ms。20 万组 p95 49.185、max 50.186 ms。全 320 块最大 50.281 ms，p50 斜率 +0.2685 ms/万组 | 每 32 条 ≤200 ms |
| S4 | 单进程 mock，10 万条全部成功，CPU 293.581 s，墙钟 409.087 s。账本提交 56.740 s。3,125 块最大 65.574 ms，0 块超线 | CPU ≤900 s |
| S5 | 201,280 组，35 场景，每场景 10 次。分页、排除已合并搜索、默认含已合并搜索复测最大值分别为 18.306、131.459、491.036 ms | 50、200、600 ms |

S5 复用 15 个标准场景，额外测试 q 为 a、00、G01 的首、中、末页及零命中，分别显式排除已合并和省略参数走默认路径。阶段 B 生成库有 active 与 pending 组，含已合并测的是接口默认执行路径。首次联跑默认搜索 G01 中页出现一次 615.736 ms，触发硬断言，其余两档最大值为 17.908、120.739 ms。上表为同库重启进程完整重跑 35 场景的结果。另建同规模库再测三档最高 24.683、153.166、470.607 ms。以下命令保留原始结果并独立复测 S5。

```bash
mv "$out/m2/s5.json" "$out/m2/s5-first.json"
.venv/bin/python - "$out/m2" <<'PY'
import asyncio
from pathlib import Path
import sys
from scripts.bench_m25_m2 import s5
asyncio.run(s5(Path(sys.argv[1])))
PY
```

## 开发侧重建两个正式发布

仅在有权读取开发审批与公开昵称清单的工作区运行。将当前 Git 版本中的 product_intel、actuator/src、scripts/build_m2_release.py、tools/attr_eval 及 docs/attr-vocab/v3.0.9 导出到权限 0700 的独立临时目录，从该目录执行以下命令。使用阶段 1 的只读离线开发库，按 247 条已批准决定所需字段投影，临时库和产物仅在原机处理，完成即清理。

```bash
set -eu
umask 077
export PYTHONPATH="$PWD:$PWD/actuator/src"
p=/opt/product-hub/.venv/bin/python
$p - <<'PY'
from product_intel.store import ProductIntelStore
import sqlite3
store=ProductIntelStore("store")
with sqlite3.connect("file:store/product_intel.db",uri=True) as c:
    c.execute("ATTACH DATABASE 'file:/root/attr-dev/m2_r309/store/product_intel.db?mode=ro&immutable=1' AS dev")
    keys="id,profile_id,batch_id,attr_code,brand_scope,normalized_surface,raw_surface,distinct_item_count,suggested_rule_kind,review_status,target_concept_id,target_canonical_name,rule_kind,applicable_categories_json,allowed_fields_json,decision_operator,created_at,updated_at"
    c.execute("PRAGMA foreign_keys=OFF")
    cur=c.execute(f"""INSERT INTO main.pi_v4_review_candidate({keys}) SELECT {keys} FROM dev.pi_v4_review_candidate
        WHERE profile_id='prof_4b8f5f6c89' AND batch_id='dev_allowlist_r2' AND review_status='approved' AND target_concept_id IS NOT NULL""")
    assert cur.rowcount == 247
store.close()
PY
for id in rel_m2_309_base rel_m2_309_cand_v1
do
    args=()
    if [ "$id" = rel_m2_309_cand_v1 ]
    then
        args=(--parent-release-id rel_m2_309_base --approved-batch-id dev_allowlist_r2
              --store-dir store --profile-id prof_4b8f5f6c89 --batch-id dev_allowlist_r2)
    fi
    $p scripts/build_m2_release.py --release-id "$id" --lexicon-dir docs/attr-vocab/v3.0.9 \
        --equivalence docs/attr-vocab/v3.0.9/equivalence.json \
        --allowed-equivalence-exception shape_rectangular:shape_rectangle \
        --nickname-surfaces /root/attr-public/drafts/nickname_surfaces_3.0.9.json \
        "${args[@]}" --out "$id.json" > "$id.log"
done
$p - <<'PY'
import json
for rid,expected in {
 'rel_m2_309_base':'a1f09d6a40a0c63b134e1b7e9528857a77ec4cee4631a0db56b6812d378be587',
 'rel_m2_309_cand_v1':'9198399ff76d3c65aae29520fa2a78c8687ba7e6caaa8fc26454dcd143608f5e',
}.items():
 doc=json.load(open(rid+'.json'))
 old=json.load(open('/root/attr-dev/m2_r309/'+rid+'.4cd2f3c.json'))
 print(rid,doc['releaseDigest'],doc['releaseDigest']==old['releaseDigest']==expected)
 assert doc['releaseDigest']==old['releaseDigest']==expected
PY
```

期望两次比较均为 True。实测两版 releaseDigest 与 4cd2f3c 正式快照逐字节一致。封存集 A6、A7、A10、A12 交由授权验收侧分集执行。账号名单、AI 独立凭据及数据库写权限由部署侧落实。
