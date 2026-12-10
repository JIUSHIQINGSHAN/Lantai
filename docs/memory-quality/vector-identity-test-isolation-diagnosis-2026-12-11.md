# 向量身份测试的收尾顺序

## 范围

基点为 `ec3846acc109764224ff81a84c713d6dc6225c63`，使用独立工作树、冻结解释器和
全新合成测试目录。只修 `tests/test_vector_identity.py` 的临时设置作用域；
未改身份保护、原文去重断言、生产配置或存量向量。

## 确定性复现

原文归一测试单跑为 7 passed，身份测试、包装测试和归一测试顺序组单跑也为
23 passed，因此仅重跑失败文件不能证明全量中的顺序问题已消失。

在同一进程内依次运行以下三个既有测试，可在未修改基点得到 2 passed、1 failed：

1. `test_verbatim_key_normalization_smoke.py::TestVerbatimIdentityKey::test_fullwidth_variant_dedups_halfwidth`
2. `test_vector_identity.py::test_mismatch_trace_states_why_keyword_fallback_was_used[model]`
3. `test_verbatim_key_normalization_smoke.py::TestVerbatimIdentityKey::test_nfd_variant_dedups`

首例建立默认模型的真实 Chroma 单例；末例在真实 `add_raw_memory` 写入链中被
`embedding identity mismatch` 拦住，与全量中三处失败的调用链一致。
去掉首例或中间例会失去这个触发条件。

## 根因与求证

中间例进入确定性评测环境后，模型名临时成为
`lantai-eval-sha256-3gram-512-v1`，再由函数级 `monkeypatch` 临时改为不匹配模型。
函数级撤销登记的旧值是评测模型。评测环境先退出、还原 `BAAI/bge-m3`；
函数级撤销随后又把评测模型写回。原来单例的物理集合仍登记默认模型，
后续向量写入被身份保护正确拒绝。这是测试设置泄漏，不是原文去重或身份保护缺陷。

为把失败直接钉在污染源，将原有外层撤销生命周期显式写成上下文，并在全部
上下文退出后断言模型恢复。保持原有错误撤销顺序时，该单例测试为 1 failed，
实际值是评测模型、期望值是原默认模型。

## 最小修正

将故意制造不匹配的撤销上下文放在评测环境内部：先撤销故意换模，
再由评测环境撤销评测模型。退出后的恢复断言保留。真实存储、身份拒绝、
关键词回退和原文去重计算均保持原样执行；外部模型继续使用确定性替身。

## 验证证据

使用解释器 `D:/AI_Cache/lantai-development/env-suggestions-codex-20261211/Scripts/python.exe`，
从收口根目录经 `.scratch/suggestions-closeout/run_checks.py --project <独立工作树>`
执行。每份日志均记录基点、完整命令和合成数据目录；日志位于收口工作树的
`.scratch/suggestions-closeout/evidence/`。

| 日志 | 结果 |
| --- | --- |
| `verbatim-red.txt` | 基点单跑归一文件：7 passed |
| `verbatim-order-red.txt` | 基点无预热顺序组：23 passed |
| `verbatim-minimal-red.txt` | 基点最小触发链：2 passed、1 failed，身份不匹配 |
| `verbatim-restore-red.txt` | 退出后恢复断言：1 failed，评测模型泄漏 |
| `verbatim-minimal-green.txt` | 修正后原最小触发链：3 passed |
| `verbatim-minimal-reverse-green.txt` | 修正后最小触发链反序：3 passed |
| `verbatim-family-green.txt` | 身份、包装、原文归一顺序组：23 passed |
| `verbatim-family-reverse-green.txt` | 同一顺序组反序：23 passed |
| `verbatim-storage-family-green.txt` | 扩大家族首跑：56 passed、2 failed，迁移路径含中文 |
| `verbatim-storage-ascii-green.txt` | 改用 ASCII 临时根目录后的同一家族：58 passed |
| `verbatim-ruff-check-green.txt` / `verbatim-ruff-format-green.txt` | 修改测试文件的检查与格式检查通过 |

扩大家族包括身份、包装、归一、Obsidian、环境隔离、嵌入比较和两组 Chroma
升级与迁移测试。首跑的两处失败来自 Windows 用户名进入 pytest 默认路径，
命中已有 ASCII 路径护栏；按开发环境规程补 `--basetemp {temp}/pytest` 后全绿，
没有修改路径护栏或相关断言。`git diff --check` 通过。

这些是专项证据；最终整合提交的完整测试另由收口流程运行，不据此宣称全量通过、
生产部署或存量向量迁移完成。
