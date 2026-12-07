import datetime as dt
import json
import re
import tempfile
import unittest
from unittest import mock
from html.parser import HTMLParser
from pathlib import Path

from src import activity, build, content, feed, news

FIXTURES = Path(__file__).parent / "fixtures"


class ContentTest(unittest.TestCase):
    def test_real_content_is_valid(self):
        data = content.load(build.SITE / "content.toml")
        self.assertIn("en", data["languages"])

    def test_missing_translation_fails(self):
        data = {"languages": ["en", "it"], "default_language": "en",
                "hero": {"title": {"en": "Hello"}}}
        with self.assertRaisesRegex(content.ContentError, "hero.title: missing it"):
            content.validate(data)

    def test_missing_ui_key_fails(self):
        data = {"languages": ["en", "it"], "default_language": "en",
                "ui": {"en": {"a": "A", "b": "B"}, "it": {"a": "A"}}}
        with self.assertRaisesRegex(content.ContentError, "ui.it: missing key 'b'"):
            content.validate(data)

    def test_localize_resolves_nested_values(self):
        tree = {"t": {"en": "Work", "it": "Progetti"}, "list": [{"x": {"en": ["a"], "it": ["b"]}}], "n": 3}
        self.assertEqual(content.localize(tree, "it", ["en", "it"]),
                         {"t": "Progetti", "list": [{"x": ["b"]}], "n": 3})


class ActivityTest(unittest.TestCase):
    UI = {
        "contributions": "{n} contributions, {days} days",
        "contributions_cell": "{n} on {date}",
        "contributions_cell_one": "1 on {date}",
        "contributions_cell_none": "none on {date}",
    }

    def setUp(self):
        self.payload = json.loads((FIXTURES / "contributions.json").read_text())

    def test_parse_and_render(self):
        cal = activity.parse(self.payload)
        days = sum(len(w) for w in cal.weeks)
        svg = activity.render_svg(cal, self.UI, "en")
        self.assertEqual(svg.count("<rect"), days)
        self.assertIn(f'aria-label="{cal.total} contributions, {cal.active_days} days"', svg)
        self.assertRegex(svg, r'class="l[0-4]"')

    def test_sunday_is_first_row(self):
        cal = activity.parse(self.payload)
        sunday = next(d for d in cal.weeks[1] if d.date.weekday() == 6)
        svg = activity.render_svg(cal, self.UI, "en")
        label = activity._format_date(sunday.date, "en")
        rect = re.search(r'<rect [^>]*y="(\d+)"[^>]*><title>[^<]*' + re.escape(label), svg)
        self.assertEqual(int(rect.group(1)), activity.TOP)

    def test_failure_returns_none(self):
        self.assertIsNone(activity.load("someone", token=None))
        self.assertIsNone(activity.load("someone", token=None, cached="/does/not/exist.json"))


class FeedTest(unittest.TestCase):
    def test_parse_sorts_rebases_and_skips_untitled(self):
        posts = feed.parse((FIXTURES / "rss.xml").read_text(), "https://blog.aleemont.dev/")
        self.assertEqual([p.title for p in posts], ["Re-learning C without an IDE", "Older post"])
        self.assertEqual(posts[0].url, "https://blog.aleemont.dev/learning-c/")

    def test_load_identifies_itself(self):
        class Response:
            text = (FIXTURES / "rss.xml").read_text()

            def raise_for_status(self):
                pass

        with mock.patch("src.feed.requests.get", return_value=Response()) as get:
            posts = feed.load("https://blog.aleemont.dev")
        self.assertTrue(posts)
        headers = get.call_args.kwargs["headers"]
        self.assertIn("aleemont", headers["User-Agent"])
        self.assertNotIn("python-requests", headers["User-Agent"])

    def test_unreachable_feed_is_empty(self):
        self.assertEqual(feed.load("https://blog.aleemont.dev", cached="/does/not/exist.xml"), [])


class NewsTest(unittest.TestCase):
    CFG = {"phrase": "Aurora Rocketry", "exclude_domains": ["blog.aleemont.dev"], "limit": 6,
           "markets": ["it-IT"], "pinned": ["https://example.net/fred?utm_source=x"]}
    PAGE = """<html><head><title>Fallback title</title>
        <meta property="og:title" content="Fred vola - Example Net">
        <meta property="og:site_name" content="Example Net">
        <meta property="og:image" content="/img/fred.jpg">
        <meta property="article:published_time" content="2026-10-27T09:30:00+01:00">
        </head><body><meta property="og:image" content="https://evil.example/late.jpg"></body></html>"""

    def test_rss_keeps_only_real_mentions_and_unwraps_bing_links(self):
        articles = news.parse_rss((FIXTURES / "news.xml").read_text(), "Aurora Rocketry",
                                  exclude=("blog.aleemont.dev",))
        self.assertEqual([a.title for a in articles],
                         ["Il razzo Fred decolla dal campus di Forlì", "Aurora Rocketry at EuRoC 2025",
                          "Aurora Rocketry at EuRoC 2025"])
        first = articles[0]
        self.assertEqual(first.url, "https://example.org/news/forli/?id=7")  # real link, no tracking
        self.assertEqual((first.source, first.date.isoformat()), ("Example Org", "2026-10-27"))
        self.assertEqual(first.image, "https://www.bing.com/th?id=ON.ABC&pid=News")  # upgraded to https
        self.assertTrue(all(a.url.startswith("https://") for a in articles))

    def test_google_results_are_trusted_and_old_links_decoded(self):
        import base64
        legacy = base64.urlsafe_b64encode(b"\x08\x13\x22\x1ehttps://paper.example/a/forli?utm_x=1").decode().rstrip("=")
        xml = (f'<rss><channel>'
               f'<item><title>Il razzo Fred vola - Paper</title><link>https://news.google.com/rss/articles/{legacy}?oc=5</link>'
               f'<pubDate>Tue, 27 Oct 2026 08:00:00 GMT</pubDate><source url="https://paper.example">Paper</source></item>'
               f'<item><title>Altro</title><link>https://news.google.com/rss/articles/AU_yqLopaque</link></item>'
               f'</channel></rss>')
        self.assertEqual(news.parse_rss(xml, "Aurora Rocketry"), [])  # a loose engine must name the team
        articles = news.parse_rss(xml, "Aurora Rocketry", trust=True)
        self.assertEqual(articles[0].title, "Il razzo Fred vola")
        self.assertEqual(articles[0].url, "https://paper.example/a/forli")  # decoded, tracking removed
        self.assertEqual(articles[1].url, "https://news.google.com/rss/articles/AU_yqLopaque")  # left alone

    def test_merge_dedupes_and_sorts_newest_first(self):
        articles = news.parse_rss((FIXTURES / "news.xml").read_text(), "Aurora Rocketry",
                                  exclude=("blog.aleemont.dev",))
        merged = news.merge([articles], limit=10)
        titles = [a.title for a in merged]
        self.assertEqual(titles.count("Aurora Rocketry at EuRoC 2025"), 1)
        self.assertEqual(merged[0].date.isoformat(), "2026-10-27")
        self.assertEqual(len(news.merge([articles], limit=1)), 1)

    def test_page_metadata(self):
        info = news.parse_page(self.PAGE, "https://example.net/fred")
        self.assertEqual(info["title"], "Fred vola")  # the " - outlet" suffix is dropped
        self.assertEqual(info["source"], "Example Net")
        self.assertEqual(info["image"], "https://example.net/img/fred.jpg")  # relative -> absolute
        self.assertEqual(info["date"].isoformat(), "2026-10-27")

    def test_unsafe_urls_are_refused(self):
        self.assertIsNone(news.clean_url("javascript:alert(1)"))
        info = news.parse_page('<meta property="og:image" content="data:image/png;base64,AAAA">', "https://x.example/")
        self.assertIsNone(info["image"])
        self.assertEqual(news.clean_url("https://a.example/p?utm_source=x&id=2#frag"), "https://a.example/p?id=2")

    def test_load_reads_pinned_page_and_searches_with_a_descriptive_agent(self):
        class Response:
            def __init__(self, body, url):
                self.body, self.url, self.encoding = body, url, "utf-8"
                self.headers = {"content-type": "text/html; charset=utf-8"}
                self.text = body.decode()

            def raise_for_status(self):
                pass

            def iter_content(self, size):
                yield self.body

            def close(self):
                pass

        rss = (FIXTURES / "news.xml").read_bytes()

        def get(url, **kwargs):
            self.assertIn("aleemont", kwargs["headers"]["User-Agent"])
            if "bing.com/news" in url:
                return Response(rss, url)
            if url.startswith("https://example.net/fred"):
                return Response(self.PAGE.encode(), url)
            if url.startswith("https://example.org/"):
                return Response(b'<meta property="og:image" content="https://example.org/own.jpg">', url)
            raise OSError("offline")

        with mock.patch("src.news.requests.get", side_effect=get) as fetch:
            articles = news.load(self.CFG)
        urls = [a.url for a in articles]
        self.assertIn("https://example.net/fred", urls)  # pinned, tracking removed
        pinned = articles[urls.index("https://example.net/fred")]
        self.assertEqual((pinned.title, pinned.source), ("Fred vola", "Example Net"))
        forli = articles[urls.index("https://example.org/news/forli/?id=7")]
        self.assertEqual(forli.image, "https://example.org/own.jpg")  # the article's photo beats Bing's thumbnail
        self.assertFalse(any("news.google.com" in u for u in urls))  # unresolved and without a photo: left out

    def test_logos_and_default_share_images_are_not_photos(self):
        for generic in ["https://www.newsistruzione.it/images/template/logos/og-default.png",
                        "https://paper.example/static/og_default.jpg", "https://paper.example/img/placeholder.png"]:
            self.assertIsNone(news._https_image(generic), generic)
        photo = "https://paper.example/image-service/view/abc/razzo-fred.jpg?w=1200"
        self.assertEqual(news._https_image(photo), photo)

    def test_opaque_google_links_are_resolved_by_google(self):
        link = "https://news.google.com/rss/articles/CBMiTokEn?oc=5"
        page = '<c-wiz><div jscontroller="x" data-n-a-sg="SIG" data-n-a-ts="1761550000"></div></c-wiz>'
        inner = json.dumps(["garturlres", "https://paper.example/fred?utm_source=gn", 1])
        answer = ")]}'\n\n" + json.dumps([["wrb.fr", "Fbv4je", inner, None, None, None, "generic"],
                                           ["di", 42], ["af.httprm", 41, "0", 7]])

        class Response:
            def __init__(self, text):
                self.text = text

            def raise_for_status(self):
                pass

        with mock.patch("src.news.requests.get", return_value=Response(page)) as get, \
                mock.patch("src.news.requests.post", return_value=Response(answer)) as post:
            self.assertEqual(news.resolve_google(link), "https://paper.example/fred")
        self.assertEqual(get.call_args.args[0], "https://news.google.com/rss/articles/CBMiTokEn")
        sent = json.loads(post.call_args.kwargs["data"]["f.req"])[0][0]
        self.assertEqual(sent[0], "Fbv4je")
        self.assertEqual(json.loads(sent[1])[2:], ["CBMiTokEn", 1761550000, "SIG"])
        with mock.patch("src.news.requests.get", side_effect=OSError("offline")):
            self.assertEqual(news.resolve_google(link), link)  # best effort: the link stays as it was
        self.assertEqual(news.resolve_google("https://paper.example/a"), "https://paper.example/a")

    def test_only_articles_with_a_photo_are_shown_unless_pinned(self):
        found = [news.Article("Con foto", "https://a.example/1", "A", dt.date(2026, 10, 1), "https://a.example/1.jpg"),
                 news.Article("Senza foto", "https://b.example/2", "B", dt.date(2026, 10, 2))]
        pinned = news.Article("Scelto a mano", "https://c.example/3", "C", dt.date(2026, 9, 1))
        with mock.patch("src.news._pinned", return_value=[pinned]), \
                mock.patch("src.news._search_urls", return_value=[("https://search.example/rss", True)]), \
                mock.patch("src.news._get"), mock.patch("src.news.parse_rss", return_value=found), \
                mock.patch("src.news.fetch_page", return_value={}):
            articles = news.load({**self.CFG, "pinned": [pinned.url]})
        self.assertEqual([a.title for a in articles], ["Con foto", "Scelto a mano"])

    def test_cache_is_reused_until_it_is_missing(self):
        import os
        articles = news.load(self.CFG, cached=str(FIXTURES / "news.xml"))
        with tempfile.TemporaryDirectory() as tmp:
            cache = os.path.join(tmp, "new-dir", "news.json")  # the folder doesn't exist yet in CI
            with mock.patch("src.news.load", return_value=articles) as fresh:
                self.assertEqual(news.load_cached(self.CFG, cache), articles)  # looked up and saved
                self.assertEqual(news.load_cached(self.CFG, cache), articles)  # read back
            self.assertEqual(fresh.call_count, 1)
            self.assertEqual(news.read(cache), articles)
            with mock.patch("src.news.load", return_value=[]) as fresh:
                self.assertEqual(news.load_cached(self.CFG, os.path.join(tmp, "empty.json")), [])
            self.assertFalse(os.path.exists(os.path.join(tmp, "empty.json")))  # failures are not cached

    def test_everything_down_is_empty(self):
        with mock.patch("src.news.requests.get", side_effect=OSError("offline")):
            self.assertEqual(news.load(self.CFG), [])
        self.assertEqual(news.load(self.CFG, cached="/does/not/exist.xml"), [])


class _Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hrefs, self.ids = [], set()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "id" in attrs:
            self.ids.add(attrs["id"])
        if tag == "a" and attrs.get("href"):
            self.hrefs.append(attrs["href"])


class BuildTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.out = Path(cls.tmp.name) / "site"
        cls.pages = build.build(cls.out, offline=True,
                                activity_json=str(FIXTURES / "contributions.json"),
                                feed_xml=str(FIXTURES / "rss.xml"),
                                news_xml=str(FIXTURES / "news.xml"))

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_pages_for_every_language(self):
        for page in ["index.html", "it/index.html", "work/aurora-rocketry/index.html", "it/work/lamp/index.html", "404.html"]:
            self.assertIn(page, self.pages)
        for extra in ["CNAME", "sitemap.xml", "robots.txt", "assets/style.css", "assets/favicon.svg"]:
            self.assertTrue((self.out / extra).exists(), extra)

    def test_languages_and_sections(self):
        en = (self.out / "index.html").read_text()
        it = (self.out / "it" / "index.html").read_text()
        self.assertIn('<html lang="en">', en)
        self.assertIn('<html lang="it">', it)
        self.assertIn("Altre cose che ho costruito", it)
        self.assertIn('class="heatmap"', en)
        self.assertIn("Re-learning C without an IDE", en)

    def test_internal_links_resolve(self):
        for rel in self.pages:
            parser = _Links()
            parser.feed((self.out / rel).read_text())
            for href in parser.hrefs:
                if not href.startswith("/"):
                    continue
                path, _, anchor = href.partition("#")
                target = self.out / path.lstrip("/")
                if path.endswith("/") or path == "":
                    target = target / "index.html"
                self.assertTrue(target.exists(), f"{rel}: broken link {href}")
                if anchor:
                    ids = _Links()
                    ids.feed(target.read_text())
                    self.assertIn(anchor, ids.ids, f"{rel}: missing anchor {href}")

    def test_images_exist_and_have_alt_text(self):
        for rel in self.pages:
            html = (self.out / rel).read_text()
            for tag in re.findall(r"<img [^>]*>", html):
                self.assertRegex(tag, r'alt="[^"]+"', f"{rel}: image without alt text")
                for src in re.findall(r'(/assets/img/[^" ,]+)', tag):
                    self.assertTrue((self.out / src.lstrip("/")).exists(), f"{rel}: missing {src}")

    def test_favicons_for_search_results(self):
        self.assertTrue((self.out / "favicon.ico").exists())
        html = (self.out / "index.html").read_text()
        for href in ["/favicon.ico", "/assets/icon-192.png", "/assets/favicon.svg", "/assets/apple-touch-icon.png"]:
            self.assertIn(f'href="{href}"', html)
            self.assertTrue((self.out / href.lstrip("/")).exists(), href)

    def test_robots_hides_cvs_and_points_to_sitemap(self):
        robots = (self.out / "robots.txt").read_text()
        self.assertIn("Disallow: /curriculum-vitae/", robots)
        self.assertIn("Disallow: /one-page-cv/", robots)
        # The landing pages stay crawlable so their noindex meta is seen.
        self.assertIn("Allow: /curriculum-vitae/$", robots)
        self.assertIn("Allow: /one-page-cv/$", robots)
        self.assertIn("Sitemap: https://aleemont.dev/sitemap.xml", robots)

    def test_structured_data_and_previews(self):
        for rel in self.pages:
            html = (self.out / rel).read_text()
            image = re.search(r'<meta property="og:image" content="https://aleemont\.dev(/[^"]+)"', html)
            self.assertTrue(image and (self.out / image.group(1).lstrip("/")).exists(), f"{rel}: og:image")
            blocks = re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)
            if rel == "404.html":
                self.assertEqual(blocks, [])
                self.assertIn('<meta name="robots" content="noindex">', html)
                continue
            self.assertEqual(len(blocks), 1, rel)
            graph = json.loads(blocks[0])["@graph"]
            person = next(n for n in graph if n["@type"] == "Person")
            self.assertEqual(person["name"], "Alessandro Monticelli")
            if "/work/" in rel:
                self.assertTrue(any(n["@type"] == "BreadcrumbList" for n in graph), rel)

    def test_titles_and_descriptions_fit_search_results(self):
        for rel in self.pages:
            if rel == "404.html":
                continue
            html = (self.out / rel).read_text()
            title = re.search(r"<title>(.*?)</title>", html).group(1)
            desc = re.search(r'<meta name="description" content="(.*?)">', html).group(1)
            self.assertLessEqual(len(title), 60, f"{rel}: title is {len(title)} characters")
            self.assertTrue(120 <= len(desc) <= 160, f"{rel}: description is {len(desc)} characters")
            for tag in ("twitter:title", "twitter:description"):
                self.assertIn(f'<meta name="{tag}"', html, f"{rel}: {tag}")

    def test_sitemap_has_lastmod_and_language_alternates(self):
        sitemap = (self.out / "sitemap.xml").read_text()
        self.assertEqual(sitemap.count("<url>"), 6)
        self.assertRegex(sitemap, r"<lastmod>\d{4}-\d{2}-\d{2}</lastmod>")
        self.assertIn('hreflang="it" href="https://aleemont.dev/it/work/lamp/"', sitemap)
        self.assertIn('hreflang="x-default" href="https://aleemont.dev/work/lamp/"', sitemap)

    def test_llms_txt_lists_projects_without_cvs(self):
        text = (self.out / "llms.txt").read_text()
        self.assertTrue(text.startswith("# Alessandro Monticelli"))
        self.assertIn("(https://aleemont.dev/work/lamp/)", text)
        self.assertNotIn("curriculum-vitae", text)
        self.assertNotIn("one-page-cv", text)

    def test_press_coverage_on_the_aurora_page_only(self):
        for rel, heading in [("work/aurora-rocketry/index.html", "In the news"),
                             ("it/work/aurora-rocketry/index.html", "Sui giornali")]:
            html = (self.out / rel).read_text()
            self.assertIn(f'id="news-title">{heading}</h2>', html)
            self.assertIn('<a href="https://example.org/news/forli/?id=7" rel="noopener noreferrer" target="_blank">'
                          'Il razzo Fred decolla dal campus di Forlì</a>', html)
            self.assertIn('referrerpolicy="no-referrer"', html)
            self.assertRegex(html, r'<a href="https://news\.google\.com/search\?q=%22Aurora\+Rocketry%22&amp;hl=(it-IT|en-US)[^"]*"[^>]*>'
                                   + ("Show more" if heading == "In the news" else "Mostra altri"))
            self.assertNotIn("javascript:", html)
        self.assertIn("27 Ott 2026", (self.out / "it/work/aurora-rocketry/index.html").read_text())
        self.assertNotIn('id="news"', (self.out / "work/lamp/index.html").read_text())
        sitemap = (self.out / "sitemap.xml").read_text()
        today = dt.datetime.now(dt.timezone.utc).date().isoformat()
        self.assertIn(f"<loc>https://aleemont.dev/work/aurora-rocketry/</loc>\n    <lastmod>{today}</lastmod>", sitemap)

    def test_offline_build_drops_optional_sections(self):
        with tempfile.TemporaryDirectory() as tmp:
            build.build(Path(tmp), offline=True)
            html = (Path(tmp) / "index.html").read_text()
        self.assertNotIn('class="heatmap"', html)
        self.assertIn('id="writing"', html)
        with tempfile.TemporaryDirectory() as tmp:
            build.build(Path(tmp), offline=True)
            self.assertNotIn('id="news"', (Path(tmp) / "work/aurora-rocketry/index.html").read_text())


if __name__ == "__main__":
    unittest.main()
