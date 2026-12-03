# pairwise-contact-import-dedupe

## 领域

应用开发

## 主题

通讯录批量导入去重

## 说明

号码按统一格式、分页按游标快照、写入按指纹去重。

## 目录

- `mobile/__init__.py`
- `mobile/contactimport.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_contactimport.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
