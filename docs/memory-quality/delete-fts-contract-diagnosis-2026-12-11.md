# HTTP 删除的全文索引故障测试契约诊断

## 复现与根因

隔离副本在 `33f88fcd` 单跑
`tests/test_record_lifecycle.py::TestDelete::test_delete_fts_failure_visible_in_response`，
得到 `1 failed`。真实调用链为 HTTP 删除入口、`delete_unaffected_source`、
`apply_deletion`、同事务的 `sync_fts`；全文索引故障向调用方传播。

旧测试仍要求索引清理失败后删除主记录并新增删除审计。这是旧单条内部删除入口的
部分成功约定，不适用于现行 HTTP 来源删除。[ADR-0109](../adr/0109-source-deletion-disposal.md)
要求主记录、全文索引和审计同事务，任一步失败整体回滚；向量只在 SQL 提交后清理。
本次仅修正过期测试，保留现有产品实现和内部兼容入口。

旧测试还在 `storage.fts` 导出位置替换 `sync_fts`，而删除服务在导入时已绑定同名引用；
服务的导入顺序会影响替换是否生效。真实数据库故障不依赖这个内部绑定位置。

## 最小验证

删除请求和回滚后的真实 SQLite 状态是本次已授权的验证入口。
测试不再替换内部 `sync_fts`：在合成数据库的 `memory_fts_content` 建立删除失败触发器，
让真实全文索引清理产生数据库错误。只有向量存储使用外部存储替身。

故障时必须返回 HTTP 500，原文、状态、版本和全文索引内容保持不变，无成功删除审计，
向量仍在且未执行清理。解除故障后，同一请求必须返回完整成功，主记录和索引均清空，
仅产生一条删除审计，向量随后清理。其他成功路径断言保持不变。

## 证据与边界

任务证据保存于 `.scratch/suggestions-closeout/evidence/lifecycle-red.txt`、
`lifecycle-green.txt` 和 `lifecycle-regressions.txt`。单项修正后为 `1 passed`；
生命周期、旧入口原子删除、衍生处置及来源审计四个文件的聚焦回归为 `81 passed`。
将四个文件完全倒序后仍为 `81 passed`，对应 `lifecycle-reversed.txt`。
代码检查、格式检查和差异空白检查均通过。

所有运行采用任务独立配置和合成数据目录，不访问个人库，不执行外部模型调用。
本次聚焦验证不能替代主程对最终候选和合并提交的完整测试。
