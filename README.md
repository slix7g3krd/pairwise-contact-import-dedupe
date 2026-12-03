# pairwise-contact-import-dedupe

## 领域

应用开发

## 主题

通讯录批量导入去重

## 说明

号码按统一格式、分页按游标快照、写入按指纹去重。

## 目录

- `mobile/__init__.py`
- `mobile/contactimport.py`：15 个入口，已实现六个核心动作与配套的载入 / 校验 / 构建 / 渲染 / 审计入口
- `tests/test_contactimport.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

当前状态：15 个用例全部通过。

## 修复要点

| 问题 | 修复 |
| --- | --- |
| 同一联系人带/不带国家码存两条 | `cid_number_normalize` 统一输出 E.164，指纹按归一号码计算 |
| 按偏移量分页，中途新增联系人导致错位/漏读 | `cid_paged_read` 游标携带首次读取的快照键，后续页只在快照内推进 |
| 导入中断后重启重插 | `cid_resume_dedupe` 按内容指纹跳过已写入记录，状态可跨轮次复用 |
| 部分授权仍按全量下标遍历导致越界 | `cid_permission_range` 在授权集合上迭代，反查联系人，绝不拿授权值当下标 |
| 同名即合并 | `cid_merge_similar` 要求姓名 + 号码 / 姓名 + 邮箱等至少两个字段一致 |
| 单条失败导致整批失败 | `cid_rollback` 逐条事务，单条失败只回滚该条并记录错误 |
