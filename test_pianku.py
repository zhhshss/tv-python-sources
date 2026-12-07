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
        response._content_consumed = True
        return response

    def play(self, data):
        import json
        page = "<script>var player_aaaa = " + json.dumps(data) + " ; </script>"
        with patch("pianku._get", return_value=self.response(page)), \
                patch("pianku._resolve_official", return_value=None):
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

    def test_player_decodes_maccms_unicode_escape(self):
        result = self.play({"url": "https://media.example/%u4E2D%u6587.mp4", "encrypt": 1})
        self.assertEqual(result["url"], "https://media.example/中文.mp4")

    def test_player_decodes_maccms_surrogate_pair(self):
        result = self.play({"url": "https://media.example/%uD83D%uDE00.mp4", "encrypt": 1})
        self.assertEqual(result["url"], "https://media.example/😀.mp4")

    def test_player_accepts_unpadded_base64(self):
        url = "https://media.example/film.mp4"
        encoded = base64.b64encode(url.encode()).decode().rstrip("=")
        self.assertEqual(self.play({"url": encoded, "encrypt": 2})["url"], url)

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

    def test_filters_cover_site_subcategories(self):
        filters = pianku._filters()
        self.assertIn({"n": "纪录片", "v": "35"}, filters["20"][0]["value"])
        self.assertIn({"n": "欧美剧", "v": "40"}, filters["37"][0]["value"])
        self.assertIn({"n": "国创", "v": "49"}, filters["47"][0]["value"])

    def test_filter_changes_category_request_and_cache(self):
        def api(path, params):
            return {"list": [{"id": params["tid"], "name": "样本"}], "pagecount": 1, "total": 1}
        with patch("pianku._api", side_effect=api) as request:
            plain = self.spider.categoryContent("20", "1", True, {})
            selected = self.spider.categoryContent("20", "1", True, {"category": "35"})
            self.assertNotEqual(plain["list"][0]["vod_id"], selected["list"][0]["vod_id"])
            self.assertEqual(request.call_count, 2)
            self.assertEqual(self.spider.categoryContent("20", "1", True, {"category": "35"}), selected)
            self.assertEqual(request.call_count, 2)

    def test_filter_rejects_category_from_another_parent(self):
        self.assertEqual(pianku._category_id("20", {"category": "40"}), "20")

    def test_api_failure_code_does_not_become_empty_search_results(self):
        with patch("pianku._get", return_value=self.response('{"code":0,"list":[]}')):
            with self.assertRaises(RuntimeError):
                self.spider.searchContent("样本", False)

    def test_search_empty_results_are_cached_without_fake_movies(self):
        with patch("pianku._api", return_value={"list": []}) as request:
            self.assertEqual(self.spider.searchContent("无匹配", False)["list"], [])
            self.assertEqual(self.spider.quickSearchContent("无匹配", True)["list"], [])
            self.assertEqual(request.call_count, 1)

    def test_detail_merges_duplicate_labels_without_losing_episodes(self):
        page = DETAIL.replace('data-target="playlist-2">自营4K60帧', 'data-target="playlist-2">备用线路')
        with patch("pianku._get", return_value=self.response(page)):
            vod = self.spider.detailContent(["42"])["list"][0]
        self.assertEqual(vod["vod_play_from"], "备用")
        self.assertIn("正片$pk|42|2|1", vod["vod_play_url"])
        self.assertEqual(len(vod["vod_play_url"].split("#")), 3)

    def test_media_probe_accepts_extensionless_hls_and_follows_final_url(self):
        response = self.response("#EXTM3U\n#EXTINF:5,\nsegment.ts\n")
        response.url = "https://media.example/ticket"
        session = Mock()
        session.get.return_value = response
        with patch("pianku._session", return_value=session):
            result = pianku._probe_media("https://parser.example/redirect", pianku.time.monotonic() + 5)
        self.assertEqual(result, ("application/x-mpegURL", response.url))

    def test_media_probe_rejects_html_even_when_parser_calls_it_native(self):
        session = Mock()
        session.get.return_value = self.response("<!DOCTYPE html><html><title>链接已失效</title></html>")
        with patch("pianku._session", return_value=session):
            self.assertIsNone(pianku._probe_media("https://parser.example/native", pianku.time.monotonic() + 5))

    def test_media_probe_accepts_dash_and_rejects_audio_only_dash(self):
        for attributes, expected in (
                ('contentType="video"', "application/dash+xml"),
                ('contentType="audio"', None)):
            with self.subTest(attributes=attributes):
                session = Mock()
                session.get.return_value = self.response('<MPD><AdaptationSet ' + attributes + '/></MPD>')
                with patch("pianku._session", return_value=session):
                    result = pianku._probe_media("https://media.example/manifest", pianku.time.monotonic() + 5)
                self.assertEqual(result[0] if result else None, expected)

    def test_resolver_validates_media_before_returning_direct_playback(self):
        response = {"success": True, "url": "https://parser.example/ticket", "format": "native"}
        with patch("pianku._parser_post", return_value=response), \
                patch("pianku._probe_media", return_value=("application/x-mpegURL", "https://media.example/final")):
            result = pianku._resolve_official("https://v.qq.com/x/cover/sample.html", "qq")
        self.assertEqual((result["parse"], result["jx"], result["format"]), (0, 0, "application/x-mpegURL"))
        self.assertEqual(result["url"], "https://media.example/final")
        self.assertEqual(result["header"]["Referer"], pianku.PARSER_ORIGIN)

    def test_resolver_caches_failure_and_does_not_repeat_requests(self):
        with patch("pianku._parser_post", side_effect=requests.ConnectionError("offline")) as request:
            self.assertIsNone(pianku._resolve_official("https://v.qq.com/x/cover/sample.html", "qq"))
            calls = request.call_count
            self.assertLessEqual(calls, 3)
            self.assertIsNone(pianku._resolve_official("https://v.qq.com/x/cover/sample.html", "qq"))
            self.assertEqual(request.call_count, calls)

    def test_parser_failure_preserves_platform_url_for_client_fallback(self):
        import json
        url = "https://www.bilibili.com/bangumi/play/ep123"
        page = "var player_aaaa=" + json.dumps({"url": url, "from": "bilibili"})
        with patch("pianku._get", return_value=self.response(page)), \
                patch("pianku._resolve_official", return_value=None):
            result = self.spider.playerContent("B站", "pk|42|1|1", [])
        self.assertEqual((result["parse"], result["jx"], result["url"]), (1, 1, url))

    def test_resolved_player_result_uses_short_ticket_cache(self):
        import json
        page = "var player_aaaa=" + json.dumps({"url": "https://v.qq.com/x/cover/sample.html"})
        resolved = {"parse": 0, "jx": 0, "url": "https://media.example/ticket", "format": "application/x-mpegURL"}
        with patch("pianku._get", return_value=self.response(page)), \
                patch("pianku._resolve_official", return_value=resolved):
            self.spider.playerContent("腾讯", "pk|42|1|1", [])
        self.assertEqual(pianku._CACHE["play|42|1|1"][2], pianku.RESOLVE_TTL)

    def test_source_alias_uses_exact_platform_host(self):
        self.assertEqual(pianku._source_code("https://www.iqiyi.com/v_sample.html", ""), "qiyi")
        self.assertEqual(pianku._source_code("https://media.example/", "bili"), "bilibili")
        self.assertEqual(pianku._source_code("https://qq.com.other.example/video", ""), "")

    def test_expired_deadline_stops_parser_request(self):
        with self.assertRaises(TimeoutError):
            pianku._time_left(pianku.time.monotonic() - 1)


if __name__ == "__main__":
    unittest.main()
