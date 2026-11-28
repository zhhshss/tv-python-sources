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

## 游戏直播

游戏直播源位于 `packs/live-python-20261107-a09dd575/vod/game_live.py`，依赖同目录的 `game_live_protocol.py`、`game_live_stream.py` 和 `game_live_yy.py`。配置 API 时使用固定提交，并保留目录结构。

2026-11-28：斗鱼播放直接交给客户端原生播放器，去除原始 FLV 数据逐字节往返 Python 的转发开销；请求头与回看入口仍由源提供。X20 / Android 10 同房间 30 秒抽测中，直连媒体进度基本跟随实际时间；长期稳定性仍取决于直播站点。虎牙与 YY 保留现有转发、格式适配和线路逻辑。
