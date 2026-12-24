import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'automation'))
import update_netease_docs as sync

URL = sync.DOCS_ROOT + '/api/jiekou/a.html'


def page(body):
    return '<div class="vp-doc x"><div>%s</div></div>' % body


def item(text, link=None, items=None):
    node = {'text': text}
    if link:
        node['link'] = link
    if items:
        node['items'] = items
    return node


def leaves_for(*versions):
    """versions: (站点前缀, 版本号)，每个通道带一篇接口文档。"""
    leaves = {}
    for prefix, version in versions:
        leaves[prefix + 'gengxinxinxi/' + version] = ['M', '更新信息', version]
        leaves[prefix + 'jiekou/wupin'] = ['M', '接口', '物品']
    return leaves


class ConversionTests(unittest.TestCase):
    def test_shiki_code_block_keeps_language_and_indentation(self):
        md = sync.html_to_markdown(page(
            '<h1>T <a class="header-anchor" href="#t">\u200b</a></h1>'
            '<div class="language-python vp-adaptive-theme"><button class="copy"></button>'
            '<span class="lang">python</span><pre class="shiki"><code>'
            '<span class="line"><span>def</span><span> f():</span></span>\n'
            '<span class="line"><span>    return 1</span></span></code></pre></div>'), URL)
        self.assertEqual(md, '# T\n\n```python\ndef f():\n    return 1\n\n```\n')

    def test_links_are_resolved_or_flattened_per_section(self):
        html = page('<p><a href="/newdev/docs/api/b.html">B</a><img src="/x.png"></p>')
        self.assertNotIn('b.html', sync.html_to_markdown(html, URL))
        kept = sync.html_to_markdown(html, URL, keep_links=True)
        self.assertIn('[B](https://mc.163.com/newdev/docs/api/b.html)', kept)
        self.assertIn('(https://mc.163.com/x.png)', kept)

    def test_missing_body_is_an_error(self):
        with self.assertRaises(sync.SyncError):
            sync.html_to_markdown('<main></main>', URL)


class LineBreakTests(unittest.TestCase):
    def test_collapsed_text_keeps_local_layout_and_real_changes_apply(self):
        before = '# T\n\n- 参数，\n  失败时返回None。\n\n| a | 旧 |\n'
        after = '# T\n\n- 参数， 失败时返回None。\n\n| a | 新 |\n'
        self.assertEqual(sync.keep_line_breaks(before, after),
                         '# T\n\n- 参数，\n  失败时返回None。\n\n| a | 新 |\n')

    def test_changed_words_and_indentation_are_not_hidden(self):
        self.assertEqual(sync.keep_line_breaks('- 甲\n  乙\n', '- 甲 丙\n'), '- 甲 丙\n')
        self.assertEqual(sync.keep_line_breaks('if x:\n  y()\n', 'if x:\n    y()\n'),
                         'if x:\n    y()\n')


class SiteTests(unittest.TestCase):
    def test_metadata_and_sidebar(self):
        site = {'themeConfig': {'sidebar': {'/api/': [
            item('ModAPI', items=[item('接口', items=[
                item('<b>物品</b>', '/api/jiekou/wupin.html'),
                item('外链', 'https://example.com/a')])])]}}}
        hashes = {'api_jiekou_wupin.md': 'H1'}
        script = 'window.__VP_HASH_MAP__=JSON.parse(%s);window.__VP_SITE_DATA__=f(JSON.parse(%s));' % (
            json.dumps(json.dumps(hashes)), json.dumps(json.dumps(site)))
        got_hashes, got_site = sync.parse_metadata(script)
        self.assertEqual(sync.collect_leaves(got_site),
                         {'/api/jiekou/wupin': ['ModAPI', '接口', '物品']})
        self.assertEqual(sync.page_hash(got_hashes, '/api/jiekou/WuPin'), 'H1')
        with self.assertRaises(sync.SyncError):
            sync.page_hash(got_hashes, '/api/none')
        for broken in ('', 'window.__VP_HASH_MAP__=JSON.parse(oops)'):
            with self.assertRaises(sync.SyncError):
                sync.parse_metadata(broken)


@contextlib.contextmanager
def quiet():
    with contextlib.redirect_stdout(io.StringIO()) as out:
        yield out


class MappingTests(unittest.TestCase):
    def pages(self, leaves, channel='auto'):
        with quiet():
            return sync.modapi_pages(leaves, channel)

    def test_auto_channel_compares_versions_numerically(self):
        beta, stable = '/api/ModAPI-Beta/', '/api/'
        newer = leaves_for((stable, '3.9'), (beta, '3.10'))
        self.assertEqual(self.pages(newer), {'接口/物品': beta + 'jiekou/wupin'})
        self.assertEqual(self.pages(newer, 'stable'), {'接口/物品': stable + 'jiekou/wupin'})
        released = leaves_for((stable, '3.11'), (beta, '3.11'))
        self.assertEqual(self.pages(released), {'接口/物品': stable + 'jiekou/wupin'})

    def test_aliases_navigation_and_stable_pages(self):
        beta, settings = '/api/ModAPI-Beta/', 'jiekou/zidingyi-ui/tongyongshezhi'
        leaves = {
            beta + 'gengxinxinxi/3.11': ['M', '更新信息', '3.11'],
            beta + 'jiekou/tongyong/zujian': ['M', '接口', '通用', '组件'],
            beta + 'shijian': ['M', '事件', '索引'],
            beta + 'meijuzhi': ['M', '枚举值', '索引'],
            beta + settings: ['M', '接口', '自定义UI', '通用设置'],
            '/api/' + settings: ['M', '接口', '自定义UI', '通用设置'],
        }
        self.assertEqual(self.pages(leaves), {
            '接口/通用/Component': beta + 'jiekou/tongyong/zujian',
            '枚举值/索引': beta + 'meijuzhi',
            '接口/自定义UI/通用设置': '/api/' + settings,
        })

    def test_shader_paths_regain_numeric_prefix(self):
        self.assertEqual(sync.shader_pages({
            '/api/ShaderSDK/gaishu': ['ShaderSDK', '概述'],
            '/api/ShaderSDK/api-cankao/3-shuxing': ['ShaderSDK', 'API参考', '属性'],
        }, None), {'0-概述': '/api/ShaderSDK/gaishu',
                   'API参考/3-属性': '/api/ShaderSDK/api-cankao/3-shuxing'})

    def test_unsafe_or_duplicate_targets_are_rejected(self):
        for entries in ([('a/../b', '/x')], [('a:b', '/x')], [('a//b', '/x')],
                        [('接口/A', '/x'), ('接口/a', '/y')]):
            with self.assertRaises(sync.SyncError):
                sync._build_map(entries)


class SyncTests(unittest.TestCase):
    """main() 全流程：网络换成内存站点，知识库换成临时目录。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.modapi = self.root / 'knowledge' / 'ModAPI'
        self.modapi.mkdir(parents=True)
        self.names = ['页%02d' % i for i in range(20)]
        for name in self.names:
            self.put(name, '旧')
        for attr, value in (('KNOWLEDGE_ROOT', self.root / 'knowledge'),
                            ('CACHE_DIR', self.root / 'cache')):
            patcher = patch.object(sync, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.fetch = Mock(side_effect=lambda url: page('<h1>T</h1><p>%s</p>' % ('新内容' * 20)))

    def put(self, name, text):
        path = self.modapi / '接口' / (name + '.md')
        path.parent.mkdir(exist_ok=True)
        path.write_text(text, encoding='utf-8')

    def snapshot(self):
        return {p.name: p.read_bytes() for p in self.modapi.rglob('*.md')}

    def run_main(self, names, *args, digest='H1'):
        links = [item(n, '/api/jiekou/p%s' % n[1:]) for n in names]
        site = {'themeConfig': {'sidebar': [item('ModAPI', items=[item('接口', items=links)])]}}
        hashes = {'api_jiekou_p%s.md' % n[1:]: digest for n in names}
        with patch.object(sync, 'load_site', return_value=(hashes, site)), \
             patch.object(sync, 'fetch_text', self.fetch), quiet() as out:
            code = sync.main(['--section', 'modapi', *args])
        return code, out.getvalue()

    def test_empty_sidebar_aborts_untouched_even_with_override(self):
        before = self.snapshot()
        for args in ((), ('--allow-mass-delete',)):
            self.assertEqual(self.run_main([], *args)[0], 1)
            self.assertEqual(self.snapshot(), before)

    def test_mass_delete_requires_override(self):
        before = self.snapshot()
        for args in ((), ('--dry-run',)):
            code, out = self.run_main(self.names[:17], *args)
            self.assertEqual(code, 1)
            self.assertIn('接口/页19', out)
            self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.run_main(self.names[:17], '--allow-mass-delete')[0], 0)
        self.assertEqual(len(self.snapshot()), 17)

    def test_small_delete_is_listed_by_dry_run_then_applied(self):
        before = self.snapshot()
        code, out = self.run_main(self.names[:18], '--dry-run')
        self.assertEqual(code, 0)
        self.assertIn('- 接口/页18', out)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.run_main(self.names[:18])[0], 0)
        self.assertEqual(len(self.snapshot()), 18)

    def test_single_page_failure_writes_nothing(self):
        before, good = self.snapshot(), self.fetch.side_effect

        def flaky(url):
            if url.endswith('p07.html'):
                raise sync.SyncError('offline')
            return good(url)
        self.fetch.side_effect = flaky
        self.assertEqual(self.run_main(self.names)[0], 1)
        self.assertEqual(self.snapshot(), before)

    def test_cache_follows_upstream_hash_and_second_run_is_clean(self):
        self.assertEqual(self.run_main(self.names)[0], 0)
        self.assertEqual(self.fetch.call_count, 20)
        self.assertIn('变更 0', self.run_main(self.names)[1])
        self.assertEqual(self.fetch.call_count, 20)
        self.run_main(self.names, digest='H2')
        self.assertEqual(self.fetch.call_count, 40)

    def test_vanished_heading_is_reported(self):
        self.put('页00', '# T\n\n## GoneApi\n\n旧\n')
        self.assertIn('接口/页00: GoneApi', self.run_main(self.names, '--dry-run')[1])


class RebuildIndexTests(unittest.TestCase):
    def test_only_build_directory_is_updated(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build = root / 'build' / 'x64-msvc-release'
            exe = build / 'tools' / 'mcdk-index-compiler' / 'mcdk-index-compiler.exe'
            (root / 'install' / 'x64-msvc-release').mkdir(parents=True)
            with patch.object(sync, 'REPO_ROOT', root), quiet(), \
                 patch.object(sync.subprocess, 'check_call') as run:
                with self.assertRaises(sync.SyncError):
                    sync.rebuild_index()
                exe.parent.mkdir(parents=True)
                exe.touch()
                sync.rebuild_index()
            run.assert_called_once()
            command = run.call_args.args[0]
            self.assertEqual(command[command.index('--output-dir') + 1], str(build))


if __name__ == '__main__':
    unittest.main()
