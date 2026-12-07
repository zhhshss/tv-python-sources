import base64
import unittest
from unittest.mock import Mock, patch
from urllib.parse import quote

import requests

import pianku


DETAIL = """
<title>样本详情介绍-片库</title>
<div class="detail-poster"><img src="/poster.jpg"></div>
<div class="detail-meta"><span>分类：喜剧片</span><span>地区：美国</span>
<span>年份：2026</span><span>语言：英语</span></div>
<div class="detail-meta"><span>导演：导演甲</span></div>
<div class="detail-meta"><span>主演：演员甲,演员乙</span></div>
<div class="detail-desc"><h3>剧情简介</h3><p>甲 &amp; 乙</p></div>
<span data-target="playlist-1">备用线路</span>
<span data-target="playlist-2">自营4K60帧</span>
<div class="source-pane" id="playlist-1"><div>
<a href="/vodplay/42-1-1.html" title="第1集">第1集</a>
<a href="/vodplay/42-1-2.html" title="第2集">第2集</a>
</div></div>
<div class="source-pane" id="playlist-2"><div>
<a href="/vodplay/42-2-1.html" title="正片">正片</a>
</div></div>
"""


class PiankuTest(unittest.TestCase):
    def setUp(self):
        pianku._CACHE.clear()
        self.spider = pianku.Spider()
        self.spider.init()

    def response(self, text="", code=200):
        response = requests.Response()
        response.status_code = code
        response._content = text.encode("utf-8")
        response.encoding = "utf-8"
        response.url = pianku.BASE + "/"
        return response

    def play(self, data):
        import json
        page = "<script>var player_aaaa = " + json.dumps(data) + " ; </script>"
        with patch("pianku._get", return_value=self.response(page)):
            return self.spider.playerContent("备用", "pk|42|1|1", [])

    def test_detail_keeps_actor_director_and_episode_groups(self):
        with patch("pianku._get", return_value=self.response(DETAIL)):
            vod = self.spider.detailContent(["42"])["list"][0]
        self.assertEqual(vod["vod_actor"], "演员甲,演员乙")
        self.assertEqual(vod["vod_director"], "导演甲")
        self.assertEqual(vod["vod_area"], "美国")
        self.assertEqual(vod["vod_year"], "2026")
        self.assertEqual(vod["vod_pic"], pianku.BASE + "/poster.jpg")
        self.assertEqual(vod["vod_content"], "甲 & 乙")
        self.assertEqual(vod["vod_play_from"], "备用$$$自营4K60帧")
        self.assertEqual(vod["vod_play_url"], "第1集$pk|42|1|1#第2集$pk|42|1|2$$$正片$pk|42|2|1")

    def test_empty_detail_does_not_poison_cache(self):
        with patch("pianku._get", return_value=self.response("<title>片库</title>")):
            with self.assertRaises(ValueError):
                self.spider.detailContent(["42"])
        self.assertNotIn("detail|42", pianku._CACHE)

    def test_player_accepts_nested_json_and_semicolon(self):
        result = self.play({"url": "https://media.example/video.m3u8?token=x",
                            "encrypt": 0, "extra": {"url": "ignored"}})
        self.assertEqual(result["parse"], 0)
        self.assertEqual(result["jx"], 0)
        self.assertEqual(result["header"]["Referer"], pianku.BASE + "/")

    def test_player_decodes_url_and_base64(self):
        url = "https://media.example/video.mp4?q=中文"
        for encrypt in (1, 2):
            with self.subTest(encrypt=encrypt):
                pianku._CACHE.clear()
                encoded = quote(url, safe="")
                if encrypt == 2:
                    encoded = base64.b64encode(encoded.encode()).decode()
                self.assertEqual(self.play({"url": encoded, "encrypt": encrypt})["url"], url)

    def test_platform_page_uses_configured_parsers(self):
        result = self.play({"url": "https://v.qq.com/x/cover/sample.html", "from": "qq"})
        self.assertEqual((result["parse"], result["jx"]), (1, 1))

    def test_invalid_player_address_is_rejected(self):
        for url in ("javascript:alert(1)", "", "//media.example/video.m3u8"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.play({"url": url})

    def test_search_encodes_keyword_once_and_stops_after_first_page(self):
        session = Mock()
        session.get.return_value = self.response('{"list":[{"id":42,"name":"样本","pic":"/p.jpg"}]}')
        with patch("pianku._session", return_value=session):
            result = self.spider.searchContent("中文 & 测试", False, "1")
            self.assertEqual(result["list"][0]["vod_pic"], pianku.BASE + "/p.jpg")
            self.assertEqual(session.get.call_args.kwargs["params"]["wd"], "中文 & 测试")
            self.assertEqual(self.spider.searchContent("中文 & 测试", False, "2")["list"], [])
            self.assertEqual(session.get.call_count, 1)

    def test_category_preserves_pagination_and_stale_cache(self):
        data = {"pagecount": 3, "total": 41, "list": [{"vod_id": 42, "vod_name": "样本"}]}
        with patch("pianku._api", return_value=data):
            result = self.spider.categoryContent("20", "2", False, {})
        self.assertEqual((result["page"], result["pagecount"], result["total"]), (2, 3, 41))
        pianku._CACHE["cat|20|2"] = (0, pianku._CACHE["cat|20|2"][1], 0)
        with patch("pianku._api", side_effect=RuntimeError("network")):
            self.assertEqual(self.spider.categoryContent("20", "2", False, {})["list"], result["list"])

    def test_challenge_is_reported_without_retry_or_empty_results(self):
        session = Mock()
        session.get.return_value = self.response("<title>Just a moment...</title>", 403)
        with patch("pianku._session", return_value=session):
            with self.assertRaisesRegex(RuntimeError, "验证"):
                self.spider.searchContent("样本", False)
        self.assertEqual(session.get.call_count, 1)

    def test_http_failure_is_not_a_successful_empty_catalog(self):
        session = Mock()
        session.get.return_value = self.response("missing", 404)
        with patch("pianku._session", return_value=session):
            with self.assertRaisesRegex(RuntimeError, "网络请求失败"):
                self.spider.categoryContent("20", "1", False, {})
        self.assertEqual(session.get.call_count, 1)

    def test_home_subtitle_does_not_treat_category_as_year(self):
        page = '<a href="/voddetail/42.html" title="甲 &amp; 乙"><img src="/p.jpg"><p class="subtitle">动漫 / 2023</p></a>'
        vod = pianku._home_html(page)[0]
        self.assertEqual(vod["vod_name"], "甲 & 乙")
        self.assertEqual(vod["vod_year"], "2023")
        self.assertEqual(vod["vod_area"], "")

    def test_invalid_episode_id_cannot_construct_a_request(self):
        with patch("pianku._get") as get:
            self.assertEqual(self.spider.playerContent("", "pk|../|1|1", [])["url"], "")
            get.assert_not_called()

    def test_missing_poster_stays_empty(self):
        self.assertEqual(pianku._vods([{"id": 42, "name": "样本"}])[0]["vod_pic"], "")

    def test_spider_exposes_sdk_loading_and_playback_hooks(self):
        self.assertEqual(self.spider.getDependence(), [])
        self.assertFalse(self.spider.isVideoFormat("https://media.example/video.mp4"))
        self.assertFalse(self.spider.manualVideoCheck())
        self.assertEqual(self.spider.localProxy({}), [404, "text/plain", ""])


if __name__ == "__main__":
    unittest.main()
