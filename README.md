# TV Python 内容源

独立存放供支持 Python Spider 的 TV 客户端使用的内容源。

## 片库

文件：[pianku.py](pianku.py)。通过 `https://4k01.pianku.online` 提供首页、分类分页、单页搜索、详情和分集播放。电影、剧集和 B站可筛选细分类。备用与自营媒体直链直接播放；腾讯、爱奇艺、优酷、芒果和 B站先尝试站内公开解析，失败时使用客户端配置的解析。

```json
{
  "key": "py_pianku",
  "name": "片库",
  "type": 3,
  "api": "https://cdn.jsdmirror.com/gh/zhhshss/tv-python-sources@source/pianku-20261207/pianku.py",
  "searchable": 1,
  "quickSearch": 1,
  "filterable": 1
}
```

部署时将分支引用替换为验证过的完整提交 SHA。解析会检查真实媒体响应并提供 HLS／DASH MIME；短期播放票据缓存 60 秒，失败解析缓存 20 秒。搜索复用建议结果，无匹配时返回空列表。同名线路合并并保留不同分集。

线路名称来自站点，「自营4K60帧」不保证所有节目都为 4K；清晰度以播放器读取的流规格为准。站点验证或请求失败会报告错误；已读取的首页、分类和详情可用本地缓存回退。服务器验证可使用已有的 WARP 出口，脚本不要求电视安装 WARP。年份、地区和排序参数未被站点接口支持，完整搜索页和网盘资源需要站点验证。

回归测试：`python3 -m unittest -v test_pianku`。文件校验值见 [SHA256SUMS.txt](SHA256SUMS.txt)。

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
