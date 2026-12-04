# 生命周期工作包 1：入口策略与验收记录

## 范围与安全基准

依据指定研究报告第 1、3、7、9 节及源码索引 C06/C07/C11，落实第 7.3 节入口矩阵与
第 9 节中适用本工作包的隔离事件序列。策略决策见 [ADR-0101](../adr/0101-lifecycle-entry-visibility.md)。

- 主仓库：`D:\Projects\记忆`。开工只读核对 `master...origin/master` 为 `0 0`，实时
  `git ls-remote origin refs/heads/master` 与两者均为 `c674b19e2bb4b52b3fb046f74b658527a6870699`。
  报告中“本地主干落后”的描述是旧快照，本次无需 fetch 或改动主仓库文件。
- 执行 `git -C D:\Projects\记忆 worktree add -b feat/lifecycle-wp1-visibility D:\Projects\记忆-lifecycle-wp1 master`。
  全部代码阅读、修改和测试均在新工作树。原未跟踪目录及研究报告分支的现有改动保留。
- Python：`D:\DevEnvs\lantai-lifecycle-wp1\Scripts\python.exe`，3.14.7；独立环境按
  `uv.lock` 同步 119 包，逐包匹配且 `uv pip check` 通过，可编辑安装指向新工作树。
  同步命令：`uv sync --locked --all-extras --python 3.14 --link-mode copy --cache-dir D:\AI_Cache\lantai-lifecycle-wp1-uv`，
  `UV_PROJECT_ENVIRONMENT=D:\DevEnvs\lantai-lifecycle-wp1`。未替换现有服务环境。
- 无提交、暂存、推送或发布；不改 `.gitignore`、衰减公式和默认值，不减少既有测试断言。
  `.scratch/lifecycle-wp1/` 仅保存本地规格与分诊票据。

## 逐入口核对

| 入口 | 原本一致 | 复现的差异与本次结果 |
| --- | --- | --- |
| hybrid 向量主路径 | active、用户/租户/Agent/联邦与时态过滤 | 最终分区须与主体/部署授权求交；退役不复活；返回版本、状态、视图与非当前原因 |
| BM25/FTS/LIKE 降级 | active、身份过滤与回声抑制 | 同步授权分区；历史/未来窗口不先被当前时刻门误杀；拒绝已知不相交区间 |
| 拾遗补救 | 已有状态和身份约束；不支持的时间契约禁用补救 | 增加 SQLite 真源终闸与元数据补齐；保留合法补救正对照，身份不符不放宽 |
| 认知上下文 | active、排除 superseded、用户/租户/分区 | 补 Agent 私有/完整联邦/未来起效边界、retired 过滤及失败教训租户隔离 |
| MCP search 主结果 | 时间参数和更正闸已接线 | 继承 hybrid 的结构化可见原因；显式历史保留原文，不以正文改写冒充版本库 |
| MCP search 附加摘要 | 原用户与租户范围 | 主身份完整透传；旧规则与非法探针不绕回，过滤在名额之前；历史请求不附当前摘要 |
| REST search | 更正闸、时间参数和最终分区 | 不改路由，真实入口基线锁定默认空 lanes 兼容与事件序列，继承主检索修复 |
| shell hook | 更正闸与来源 active 终检 | 不改脚本，沿用本机配置身份；真实事件序列验证撤回/归档后不注入 |
| 原子事实及挂载事实 | active 来源、事实有效期、用户/租户/来源分区 | 补事实/来源 Agent 与来源联邦、来源有效期；时间窗需共同交集，录入时间双核，附来源版本及非当前标记 |
| C11 质量评测 | 隔离种子、逐题指标与可选回答层 | 复用现有门槛并新增独立入口基线，不造总分或宣称真实模型回答已评测 |

## TDD 与兼容口径

新增基线以真实 SQLite、FTS、实体和公开函数执行；仅替换外部模型、向量等依赖。
每项负例配同场合法正对照，不以全空结果冒充隔离成功。既有
`tests/test_record_lifecycle.py` 调整了 hybrid 查询 helper 的 lane 参数以适配入口分区授权，原有断言均保留。

真实红灯包括：hybrid 分区 6 项；上下文身份 6 项、未来规则 3 项、跨租户教训和退休规则
4 项；摘要旧规则 1 项、身份 5 项、未来规则 1 项、非法探针 6 项、历史摘要 4 项、先截断
后过滤 2 项；事实来源状态 2 项、身份 5 项、时间 3 项、来源/事实不相交 2 项；窗口已知
有效期误用未知豁免 2 项。以上是分阶段红灯记录，不能相加当成互斥测试总数。

事件基线覆盖“旧偏好 → 明确更正 → 晚到旧日志 → 当前/历史/录入截止查询 → 实际撤回与
归档 → REST/hook 不再注入”，并覆盖主路径零召回时的真实补救、身份/状态组合与无答案。

- 默认 `TEMPORAL_ASOF_STRICT=false` 保持：有效期外历史证据仍可软降权，但带
  `missed_soft/outside_requested_time`。严格模式单独验收报告的“仅对应有效期”目标。
- 当前主检索的过期行与上下文过期行保留兼容，原子事实执行严格有效期；差异显式记录。
- 原有图检索断言要求仍有效的被取代来源保留事实血统挂载，因此不无条件排除
  superseded 来源事实，而以严格有效期及结构化非当前标记约束。退役来源不适用此兼容，
  与撤回/归档一样在所有视图排除。
- 当前更正闸仍依赖显式 successor 链与原开关；缺指针旧行可带结构化非当前标记，
  hook 的正文护栏不会据此推测新链。显式历史参数不改写原文。
- `as_of_recorded` 是 `created_at` 截断近似，不重建就地修改前的正文；派生反思/技能的
  独立支持复核、持久摄取、进程重启和重复投递属后续工作包，本票未实现。
- 独立 `cognitive_summary` 工具完整身份接线、REST/MCP 图扩展邻居出口不在本票覆盖内。
  图扩展目前仍存在 Agent/联邦/生命周期边界待单独核定，不能宣称所有检索工具均已统一。

## 实跑方式

每次 pytest 均先执行以下环境前缀，使用新的 ASCII 临时根目录，清空宿主 `PYTHONPATH`。
测试装配进一步隔离生产数据库、Chroma 目录和模型凭据。

## 改动文件

产品代码共 8 个文件：

- `lantai/retrieval/hybrid.py`
- `lantai/retrieval/temporal.py`
- `lantai/retrieval/wanbi_retriever.py`
- `lantai/cognition/context.py`
- `lantai/cognition/tanyi.py`
- `lantai/cli/mcp.py`
- `lantai/runtime/middleware.py`
- `lantai/runtime/runwu.py`

新增 5 个测试文件：

- `tests/test_lifecycle_search_visibility.py`
- `tests/test_lifecycle_context_visibility.py`
- `tests/test_lifecycle_mcp_visibility.py`
- `tests/test_lifecycle_atomic_visibility.py`
- `tests/test_lifecycle_entry_sequence.py`

最终全量 JUnit 收集到这五个新增文件共 111 项：atomic visibility 28、context visibility 18、
entry sequence 4、MCP visibility 26、search visibility 35。

新增可随代码保留的文档：`docs/adr/0101-lifecycle-entry-visibility.md` 和本核验记录。
`routes_search.py`、`supersede.py`、`shell_hook.py` 经核验与真实出口回归后保持原实现。
另有被现有规则忽略的本地诊断和 `.scratch` 票据，不进入 Git 暂存或提交。

## 命令与结果

```powershell
$python = 'D:\DevEnvs\lantai-lifecycle-wp1\Scripts\python.exe'
$env:PYTHONPATH = ''
$env:PYTHONIOENCODING = 'utf-8'
$runTemp = 'D:\DevTemp\lantai-wp1-verify-' + [guid]::NewGuid().ToString('N')
$null = New-Item -ItemType Directory -Path $runTemp
$env:TEMP = $runTemp
$env:TMP = $runTemp
$env:TMPDIR = $runTemp
```

下列为各切片完成后的独立相关回归，覆盖有重叠，不相加计数；最终整合以全量结果为准：

| 实跑命令（省略上述前缀） | 结果 |
| --- | --- |
| `& $python -m pytest tests/test_lifecycle_context_visibility.py tests/test_cognitive_context_read_ownership.py tests/test_cognitive_context_active_filter.py tests/test_context_supersede_guard.py tests/test_context_task_relevance_smoke.py tests/test_cognition_context_conflicts.py tests/test_opt_context_tokens_smoke.py tests/cognitive/test_context.py tests/test_failure_record_ownership.py tests/cognitive/test_failure.py tests/cognitive/test_knowledge_lifecycle.py --basetemp (Join-Path $runTemp 'pytest') -q` | 84 passed |
| `& $python -m pytest tests/test_lifecycle_mcp_visibility.py tests/test_runwu_engine_smoke.py tests/test_runwu_api_smoke.py tests/cognitive/test_cognitive_middleware.py tests/test_mcp_search_supersede_guard.py tests/test_failure_record_ownership.py tests/test_identity_convergence_wave4.py tests/test_tanyi_engine_smoke.py tests/test_tanyi_api_smoke.py tests/test_tanyi_probing_smoke.py tests/test_tanyi_injection_guard.py tests/test_tanyi_followup.py tests/test_tanyi_resolve_smoke.py tests/test_tanyi_resolution_smoke.py --basetemp (Join-Path $runTemp 'pytest') -q` | 223 passed，2 个既有 Pydantic 枚举序列化提醒 |
| `& $python -m pytest tests/test_lifecycle_search_visibility.py tests/test_lifecycle_entry_sequence.py tests/test_genglou_retrieval.py tests/test_chronos_asof_open_interval.py tests/test_valid_from_open_interval.py tests/test_e2_temporal.py --basetemp (Join-Path $runTemp 'pytest') -q` | 65 passed |
| `& $python -m pytest tests/test_lifecycle_search_visibility.py tests/test_hybrid_like_visibility_smoke.py tests/test_hybrid_none_principal.py tests/test_rest_search_supersede_guard.py tests/test_mcp_search_supersede_guard.py tests/test_genglou_retrieval.py tests/test_ticket62_readface_lifecycle_filters.py tests/cognitive/test_knowledge_lifecycle.py tests/test_shiyi_adaptive.py -q --basetemp (Join-Path $runTemp 'pytest')` | 131 passed，包含追加退役补片 |
| `& $python -m pytest tests/test_lifecycle_atomic_visibility.py tests/test_fact_validity_precision.py tests/test_graph_scope_contract.py tests/test_wanbi_retriever.py tests/test_wanbi_hybrid_smoke.py tests/test_wanbi_guanzhu_smoke.py tests/test_jigu_as_of_smoke.py tests/test_jigu_late_correction_smoke.py --basetemp (Join-Path $runTemp 'pytest') -q` | 161 passed，原六条图范围断言保留 |
| `& $python -m ruff check lantai tests scripts` | 通过 |
| `& $python -m ruff format --check lantai tests scripts` | 891 个文件已格式化 |
| `git diff --check` | 通过 |

一次时间回归命令误写了不存在的测试文件，pytest 未收集用例；已按仓库实际文件名重跑
上表 65 项。首次全量在新增事实 Agent 双核修正前主动停止，不作为全量通过证据。

现有 `scripts/run_forgetting_quality.py --check` 已在独立 `LANTAI_HOME`、`DATABASE_URL`
及假模型凭据下执行，六项门槛全部通过：陈旧命中、错字、较远错字、新值、时间顺序、
取代顺序。原始指标仍显示改写召回 0.25、旧值残留 0.9167、确定性回答命中 0.3333
（8 道计分题）；不能将门槛通过解读为零残留或回答完全正确。

最终冻结后再次实跑质量命令：

```powershell
$env:LANTAI_HOME = Join-Path $runTemp 'home'
$env:DATABASE_URL = 'sqlite:///' + (Join-Path $runTemp 'quality.sqlite3')
$env:CHROMADB_PATH = Join-Path $runTemp 'chroma'
$env:OPENAI_API_KEY = 'test-lifecycle-wp1-offline'
$env:RERANKER_API_KEY = 'test-lifecycle-wp1-offline'
& $python scripts/run_forgetting_quality.py --check
```

六项门槛与上述原始分项数值均保持一致，命令退出码为 0。两个独立审查方向已关闭
实际发现：规范方向核对报告矩阵，标准方向复核权限、区间、限额与旧参数兼容，未改测试
断言来消除回归。

最终全量于 2026-12-04 在当前工作树运行，PowerShell 使用
`$ErrorActionPreference = 'Continue'`，解释器为 Python 3.14.7。实际运行根目录为
`D:\DevTemp\lantai-wp1-full-final-f129cd4cce304c60a12137c782885afa`：

```powershell
$ErrorActionPreference = 'Continue'
$runTemp = 'D:\DevTemp\lantai-wp1-full-final-f129cd4cce304c60a12137c782885afa'
& $python -m pytest tests/ --basetemp (Join-Path $runTemp 'pytest') --junitxml (Join-Path $runTemp 'pytest-results.xml') -q
```

运行时间为 20:43:19 至 21:30:22（Asia/Shanghai），耗时 2806.79 秒（46:46），真实退出码为 0。
`pytest.log` 汇总为 **5675 passed、7 skipped、15 warnings**；JUnit XML 记录 5682 项、0 failures、
0 errors、7 skipped。运行元数据 `pytest-run.json` 记录解释器路径、`ErrorActionPreference=Continue`、
退出码 0、无 runner error，且 `codeAndTestHashChanges` 为空。

`code-hashes-before.json` 与 `code-hashes-after.json` 覆盖 14 个本次修改的源码和测试文件；两份清单
哈希一致，且逐项与当前工作区文件哈希一致，确认全量运行期间及运行结束后这些文件未变化。
日志和 JUnit XML 分别保存在上述运行目录的 `pytest.log` 与 `pytest-results.xml`。先前记录的
`lantai-wp1-full-final-3aacb985df7e48738fe6dc28d2639556` 未提供本次可核验的完整 XML 和日志，现以
本次完成运行的产物作为最终全量证据；现有记录不足以判定旧目录为何没有生成 XML。
