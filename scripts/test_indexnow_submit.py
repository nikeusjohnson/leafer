import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location('indexnow', Path(__file__).with_name('indexnow_submit.py'))
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

class IndexNowTests(unittest.TestCase):
    def test_automatic_runs_never_resend_the_sitemap_on_cache_loss(self):
        pages = {'https://example.com/': '2026-12-17', 'https://example.com/a': ''}
        self.assertEqual(mod.select_urls(pages, {}, False, None), [])
        self.assertEqual(mod.select_urls(pages, pages, False, None), [])
        self.assertEqual(mod.select_urls(pages, {}, True, None), sorted(pages))
        self.assertEqual(mod.select_urls(pages, {**pages, 'https://example.com/': 'old'}, False, None),
                         ['https://example.com/'])

    def test_sitemap_excludes_images_and_decodes_entities(self):
        kind, rows = mod.parse_sitemap('''<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:image="http://www.google.com/schemas/sitemap-image/1.1"><url><loc>https://example.com/a?x=1&amp;y=2</loc><lastmod>2026-10-24</lastmod><image:image><image:loc>https://images.example/a.jpg</image:loc></image:image></url></urlset>''')
        self.assertEqual((kind, rows), ('urlset', [('https://example.com/a?x=1&y=2', '2026-10-24')]))

    def test_nested_indexes_do_not_submit_sitemaps_or_loop(self):
        pages = {'https://example.com/sitemap.xml': '<sitemapindex><sitemap><loc>https://example.com/nested.xml</loc></sitemap></sitemapindex>', 'https://example.com/nested.xml': '<sitemapindex><sitemap><loc>https://example.com/sitemap.xml</loc></sitemap><sitemap><loc>https://example.com/pages.xml</loc></sitemap></sitemapindex>', 'https://example.com/pages.xml': '<urlset><url><loc>https://example.com/a</loc></url><url><loc>https://example.com/a</loc></url></urlset>'}
        result = mod.collect_sitemap('https://example.com', ['/sitemap.xml'], lambda u: pages[u])
        self.assertEqual(result, {'https://example.com/a': ''})

    def test_off_domain_and_non_https_entries_fail_closed(self):
        for url in ['https://evil.example/a', 'http://example.com/a', 'https://example.com@evil.example/a', 'https://example.com/a#fragment']:
            with self.subTest(url=url), self.assertRaises(ValueError):
                mod.collect_sitemap('https://example.com', ['/sitemap.xml'], lambda _: '<urlset><url><loc>'+url+'</loc></url></urlset>')

    def test_xml_html_and_entities_are_rejected(self):
        for xml in ['<html>error</html>', '<urlset>', '<!DOCTYPE urlset [<!ENTITY a "x">]><urlset/>']:
            with self.subTest(xml=xml), self.assertRaises(ValueError):
                mod.parse_sitemap(xml)

    def test_robots_longest_rule_and_bot_specific_groups(self):
        robots = 'User-agent: *\nDisallow: /\nAllow: /about\nAllow: /privacy\nUser-agent: GPTBot\nAllow: /\n'
        self.assertTrue(mod.allowed_by_robots(robots, 'https://example.com/about'))
        self.assertFalse(mod.allowed_by_robots(robots, 'https://example.com/patient'))
        robots = 'User-agent: *\nAllow: /\nUser-agent: Bingbot\nDisallow: /admin*\nAllow: /admin/help$\n'
        self.assertFalse(mod.allowed_by_robots(robots, 'https://example.com/admin?x=1'))
        self.assertTrue(mod.allowed_by_robots(robots, 'https://example.com/admin/help'))
        self.assertFalse(mod.allowed_by_robots(robots, 'https://example.com/admin/help/more'))

    def test_changed_pages_and_confirmed_removals(self):
        old = {'https://example.com/a':'1','https://example.com/b':'2','https://example.com/gone':'3','https://example.com/private':'4'}
        now = {'https://example.com/a':'1','https://example.com/b':'3','https://example.com/new':''}
        changed = mod.select_urls(now, old, False, lambda u: 410 if u.endswith('/gone') else 403)
        self.assertEqual(changed, ['https://example.com/b','https://example.com/gone','https://example.com/new'])
        self.assertEqual(mod.select_urls({},old,False,lambda u:404), [])

    def test_api_batch_limit_and_pending_validation(self):
        seen=[]
        def post(body):
            seen.append(body)
            return 202
        result=mod.submit_batches('https://example.com','a'*32,['https://example.com/'+str(i) for i in range(10001)],post)
        self.assertEqual([len(b['urlList']) for b in seen],[10000,1])
        self.assertEqual(seen[0]['keyLocation'],'https://example.com/'+('a'*32)+'.txt')
        self.assertEqual(result,[202,202])

    def test_unresolved_removal_survives_until_later_404(self):
        previous={'https://example.com/keep':'1','https://example.com/gone':'1'}
        current={'https://example.com/keep':'1'}
        first=mod.select_urls(current,previous,False,lambda _:503)
        snapshot=mod.next_snapshot(current,previous,first)
        second=mod.select_urls(current,snapshot,False,lambda _:404)
        self.assertEqual(first,[])
        self.assertEqual(second,['https://example.com/gone'])
        self.assertEqual(mod.next_snapshot(current,snapshot,second),current)

    def test_failed_api_is_not_success(self):
        for status in [400,403,422,429,500]:
            with self.subTest(status=status), self.assertRaises(RuntimeError):
                mod.submit_batches('https://example.com','a'*32,['https://example.com/'],lambda _:status)

    def test_new_key_propagation_is_retried_but_rejection_is_bounded(self):
        replies=iter([403,503,200])
        self.assertEqual(mod.retry_post({},lambda _:next(replies),lambda _:None),200)
        attempts=[]
        def reject(_):
            attempts.append(403)
            return 403
        self.assertEqual(mod.retry_post({},reject,lambda _:None),403)
        self.assertEqual(len(attempts),4)

    def test_key_verification_must_match_exact_text(self):
        self.assertTrue(mod.valid_key('a'*32, 'a'*32+'\n'))
        self.assertFalse(mod.valid_key('a'*32,'<html>'+('a'*32)+'</html>'))
        self.assertFalse(mod.valid_key('short','short'))

    def test_state_is_scoped_to_origin_and_key(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'state.json'
            mod.save_state(path,'https://example.com','a'*32,{'https://example.com/':'1'})
            self.assertEqual(mod.load_state(path,'https://example.com','a'*32),{'https://example.com/':'1'})
            self.assertEqual(mod.load_state(path,'https://different.example','a'*32),{})
            self.assertEqual(mod.load_state(path,'https://example.com','b'*32),{})

if __name__ == '__main__':
    unittest.main()
