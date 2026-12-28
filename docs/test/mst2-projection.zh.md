[English](mst2-projection.md) · 中文

# MST/2 固定投影与组合命名空间测试

## 发布边界

应用 `m20261222_000200`、`m20261222_000300` 两个迁移后，未发布组合视图的实例仍使用原生根。通过[受信写入接口](../../src/jupiter/storage/composite_namespace.rs)调用 `Storage::stage_namespace`，传入完整的绑定集。导入仓库使用稳定的源 UUID 和 `Some(repo_id)`，原生检出使用实例 UUID 和 `None`。提交在 `scope_path` 处的树必须与声明的根一致。`source_subpath` 相对于该根，空字符串指根本身。

用 `namespace_readiness` 检查候选视图。调用 `publish_namespace` 时首次发布传 `None`，后续发布传 `Some(当前视图 ID)`。发布时会再次校验不可变绑定。源分支推进后，需显式发布新的固定视图。历史视图及其元数据保留在数据库中，可用 `target.kind = "view"` 和 `target.view_id` 解析。读取及候选校验都不会切换默认视图。

## 运行测试

在仓库根目录的 Bash 中运行。第一条测试命令检查内存中的投影和范围读取。第二条运行[路由测试](../../src/api/router/snapshot_issue18_tests.rs)，需要可访问的隔离测试数据库和 Redis。

```bash
set -a && source .env.test && set +a
CARGO_BUILD_JOBS=4 cargo test --lib -- ceres::snapshot::namespace:: ceres::snapshot::descriptor:: jupiter::storage::storage_locator:: jupiter::storage::fixed_projection::
CARGO_BUILD_JOBS=4 cargo test --lib issue18::
```

## 验收用例

测试名中的小写下划线编号与表中编号对应。部分测试共享同一组固定提交和租约。

| 编号 | 断言 |
| --- | --- |
| NS-01、NS-02 | 校验候选不会改变原生快照 ID 或公开能力字段，未发布的视图不可解析。 |
| NS-03、NS-04 | 导入范围与子路径各应用一次，最长组件前缀优先。 |
| NS-05、NS-06 | 拒绝错误的范围证明、缺失或文件子路径以及祖先文件冲突。 |
| NS-07 | 列出合成祖先并验证五种节点分类。 |
| NS-08 | 禁止移除或替换已固定的发布，拒绝过期的发布前提。 |
| NS-09、ING-02 | 更新后仍可读取历史提交。比较复用和新增的页面 ID，确认仅修改分支和祖先写入新页。 |
| NS-10、ING-03 | 两处挂载可共享页面，租约及路径可见范围相互隔离。 |
| ING-01、ING-08 | 精确范围探测失败时不发布映射。撤销定位记录后拒绝映射和分块读取。 |
| ING-04、ING-05、ING-06、ING-07 | 验证导入文件的对象、原始内容、映射、映射叶页及精确分块读取。 |
| ING-09 | 遍历每个目录和 MTP2 基数树路由，与[即时构建器](../../src/ceres/snapshot/pages.rs)逐字节比较页面、证明、条目顺序及签名游标。 |
| ING-10 | 移除导入树后仍可读取固定快照，损坏的存储段必须触发完整性错误。 |
