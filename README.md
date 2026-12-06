# TV Python 内容源

独立存放供支持 Python Spider 的 TV 客户端使用的内容源。

## 红果短剧

文件：[hongguo.py](hongguo.py)。提供分类、排行榜、搜索、详情和分集播放，已修复 deferred JSON、分页、私有缓存启动和 HTTP Range 处理。

镜像地址：

```text
https://cdn.jsdmirror.com/gh/zhhshss/tv-python-sources@main/hongguo.py
```

配置示例（实际部署可将 `main` 换为已验证的完整提交 SHA）：

```json
{
  "key": "py_hongguo",
  "name": "红果短剧",
  "type": 3,
  "api": "https://cdn.jsdmirror.com/gh/zhhshss/tv-python-sources@main/hongguo.py",
  "searchable": 1,
  "quickSearch": 1,
  "filterable": 0
}
```

源提供单页搜索建议，未提供筛选组；超长搜索词可能触发上游 HTTP 500。文件校验值见 [SHA256SUMS.txt](SHA256SUMS.txt)。

## 影探

影探提供点播分类、搜索、详情和播放，网盘线路经本地 HTTP 代理按顺序传输。默认使用 8 路并发，可通过站源 `ext` 的 `pump_w=8` 调整，允许 1–32 路。通过 `prefer_line=移动云` 可将该线路优先显示。[yingtan.py](yingtan.py)

镜像地址使用完整提交 SHA。

```text
https://cdn.jsdmirror.com/gh/zhhshss/tv-python-sources@<完整提交SHA>/yingtan.py
```

在配置的 `sites` 中添加 `key: py_yingtan`、`name: 影探`、`type: 3`，将镜像地址填入 `api`。执行 `python3 -m unittest -v test_yingtan` 可验证本地代理。
