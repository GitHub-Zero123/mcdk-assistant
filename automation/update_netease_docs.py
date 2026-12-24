# -*- coding: utf-8 -*-
"""从网易开发者新文档站同步 knowledge/ModAPI 与 knowledge/ShaderSDK（第二代）。

数据源：https://mc.163.com/newdev/docs/ （VitePress）
流水线：站点元数据取侧边栏树与页面哈希 -> 只抓有变化的页面 -> 转 Markdown -> 写入。
新站 URL 是拼音，本地路径由侧边栏的中文标题还原，与仓库既有文件名保持一致。

依赖：
    pip install requests beautifulsoup4 markdownify mdformat mdformat-gfm

用法：
    python automation/update_netease_docs.py --dry-run          # 只报告新增/变更/移除
    python automation/update_netease_docs.py                    # 同步全部章节
    python automation/update_netease_docs.py --section modapi   # 只同步一个章节
    python automation/update_netease_docs.py --channel stable   # ModAPI 强制用稳定版
    python automation/update_netease_docs.py --rebuild-index    # 写入后重建索引缓存

安全约束：任一页面抓取或转换失败时不写任何文件；待移除数量超过阈值时同样中止，
确认上游确实删除后再加 --allow-mass-delete。
"""
import argparse
import difflib
import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote, unquote, urljoin

import mdformat
import requests
from bs4 import BeautifulSoup, NavigableString, Tag
from markdownify import MarkdownConverter

REPO_ROOT = Path(__file__).resolve().parents[1]
KNOWLEDGE_ROOT = REPO_ROOT / 'knowledge'
CACHE_DIR = REPO_ROOT / '.cache_netease_docs'

DOCS_ROOT = 'https://mc.163.com/newdev/docs'
USER_AGENT = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
              '(KHTML, like Gecko) Chrome/122.0 Safari/537.36')
WORKERS = 4
MAX_STALE_RATIO = 0.1

MODAPI_TOPS = ('jiekou', 'shijian', 'meijuzhi')
# 侧边栏标题与仓库既有文件名不一致的页面（键为章节内的站点路径）
MODAPI_ALIASES = {
    'jiekou/api-suoyinbiao': '接口/Api索引表',
    'jiekou/tongyong/zujian': '接口/通用/Component',
    'jiekou/tongyong/xitong': '接口/通用/System',
    'jiekou/shiti/molang-biaodashi': '接口/实体/molang',
}
# 以稳定版为准的页面：beta 页只少不多。2026-12-24 对照 3.11 beta 与 3.10 稳定版核对：
# 通用设置缺「SettingInst 下的方法」整章，指令、控制各缺几句说明。上游补全后应移除。
MODAPI_STABLE_PAGES = {
    'jiekou/zidingyi-ui/tongyongshezhi',
    'jiekou/shijie/zhiling',
    'shijian/kongzhi',
}
SHADER_ALIASES = {'gaishu': '0-概述'}


class SyncError(RuntimeError):
    """上游异常或结果不可信；抛出时保证还没有写过知识库。"""


# ── HTML -> Markdown ────────────────────────────────────────────────

# 正文里需要补行内代码标记的写法
TYPE_CALL = r'\b(?:list|tuple|dict|set)\s*\([^)]*\)|\b(?:list|tuple|dict|set)\s*\[[^\]]*\]'
DEF_SIG = r'\bdef\s+[A-Za-z_]\w*\s*\([^)]*\)'
BRACKET_LITERAL = r'\[[^\[\]]*\]'
# 方括号里带数字/引号/波浪号的才当成字面量代码，排除 [namespace:name] 这类占位写法
BRACKET_IS_LITERAL = re.compile(r'[\d\'"~]')
TOKEN_RE = re.compile('(?:%s)|(?:%s)|(?:%s)' % (DEF_SIG, TYPE_CALL, BRACKET_LITERAL))

SKIP_PARENTS = {'pre', 'code', 'script', 'style'}
EXTERNAL_HREF = re.compile(r'^(?:[a-zA-Z][a-zA-Z0-9+.\-]*:|//|#)')
# 围栏行：站点上有「列表项里嵌代码块」的写法（`  - ```），行首会带列表标记，
# 状态跟踪必须认得它，否则围栏配对会错位、漏掉后面的代码块。
FENCE = re.compile(r'^(\s*(?:[-*+]|\d+[.)])?\s*)```')
# 只有纯缩进的围栏才适合换成占位行（带列表标记的那种交给 mdformat 自己解析）
FENCE_PLAIN = re.compile(r'^(\s*)```')
PLACEHOLDER = re.compile(r'@@MCDKCODE(\d+)@@')


def _code_language(el):
    for cls in el.get('class') or []:
        if cls.startswith('language-'):
            return cls[len('language-'):]
    return ''


class _Converter(MarkdownConverter):
    def convert_pre(self, el, text, parent_tags):
        if not text:
            return ''
        lang = _code_language(el) or self.options['code_language']
        # 代码正文原样保留；顶层代码块在闭合围栏前留一个空行，与既有文档一致
        tail = '' if el.find_parent('li') is not None else '\n'
        return '\n```%s\n%s%s```\n' % (lang, text, tail)


def _normalize_code_blocks(node):
    """VitePress 把语言写在外层 div 上，正文是 Shiki 高亮碎片；还原成普通 <pre>。"""
    for wrapper in node.select('div[class*="language-"]'):
        pre = wrapper.find('pre')
        if pre is None:
            continue
        plain = Tag(name='pre')
        lang = _code_language(wrapper)
        if lang not in ('', 'text', 'txt'):
            plain['class'] = ['language-' + lang]
        plain.string = pre.get_text().rstrip('\n') + '\n'
        wrapper.replace_with(plain)


def _resolve_links(node, url, keep_links):
    """图片补全为绝对地址；站内链接按章节要求补全或退化成纯文本。"""
    for img in node.select('img[src]'):
        img['src'] = urljoin(url, img['src'])
    for a in node.find_all('a'):
        href = a.get('href')
        if href and EXTERNAL_HREF.match(href):
            continue
        if href and keep_links:
            a['href'] = urljoin(url, href)
        else:
            a.unwrap()


def _inject_code_spans(node):
    """给 list(...) / tuple(...) / [0,1] / def f(...) 之类写法套上 <code>。"""
    for text_node in list(node.find_all(string=True)):
        parent = text_node.parent
        if parent is None or parent.name in SKIP_PARENTS:
            continue
        text = str(text_node)
        spans = []
        for m in TOKEN_RE.finditer(text):
            token = m.group(0)
            if token.startswith('[') and not BRACKET_IS_LITERAL.search(token):
                continue
            if spans and m.start() < spans[-1][1]:
                continue
            spans.append((m.start(), m.end()))
        if not spans:
            continue
        pieces, pos = [], 0
        for start, end in spans:
            if start > pos:
                pieces.append(NavigableString(text[pos:start]))
            code = Tag(name='code')
            code.string = text[start:end]
            pieces.append(code)
            pos = end
        if pos < len(text):
            pieces.append(NavigableString(text[pos:]))
        for piece in reversed(pieces):
            text_node.insert_after(piece)
        text_node.extract()


def _prepare(html, url, keep_links):
    node = BeautifulSoup(html, 'html.parser').select_one('.vp-doc')
    if node is None:
        raise SyncError('页面缺少 .vp-doc 正文容器')
    for a in node.select('a.header-anchor'):
        a.decompose()
    _normalize_code_blocks(node)
    _resolve_links(node, url, keep_links)
    _inject_code_spans(node)
    return node


def _dedent_tables(text):
    """列表项内部的表格不额外缩进（缩进会让 mdformat 把表格踢出列表项）。"""
    return '\n'.join(l.lstrip(' ') if re.match(r'^ {1,4}\|', l) else l
                     for l in text.split('\n'))


def _strip_line_trailing(text):
    """去掉行尾空格，避免 mdformat 把 <br> 渲染成硬换行反斜杠。"""
    out, in_fence = [], False
    for line in text.split('\n'):
        if FENCE.match(line):
            in_fence = not in_fence
        out.append(line if in_fence else line.rstrip())
    return '\n'.join(out)


def _shield_code(text):
    """普通围栏代码块换成占位行，避免 mdformat 改写代码正文。

    列表项里的围栏（`  - ```）不适合占位——替换会丢掉列表标记——整体交给
    mdformat 处理；但配对扫描必须认得它，否则后面的围栏会全部错位。
    """
    lines = text.split('\n')
    out, blocks = [], []
    i = 0
    while i < len(lines):
        if not FENCE.match(lines[i]):
            out.append(lines[i])
            i += 1
            continue
        j = i + 1
        while j < len(lines) and not FENCE.match(lines[j]):
            j += 1
        if j >= len(lines):
            out.extend(lines[i:])
            break
        plain = FENCE_PLAIN.match(lines[i])
        if plain:
            indent = plain.group(1)
            blocks.append((indent, lines[i:j + 1]))
            out.append('%s@@MCDKCODE%d@@' % (indent, len(blocks) - 1))
        else:
            out.extend(lines[i:j + 1])
        i = j + 1
    return '\n'.join(out), blocks


def _restore_code(text, blocks):
    out = []
    for line in text.split('\n'):
        m = PLACEHOLDER.search(line)
        if not m:
            out.append(line)
            continue
        old_indent, block = blocks[int(m.group(1))]
        new_indent = line[:len(line) - len(line.lstrip(' '))]
        for bl in block:
            if bl.strip() == '':
                out.append('')
            elif bl.startswith(old_indent):
                out.append(new_indent + bl[len(old_indent):])
            else:
                out.append(new_indent + bl.lstrip(' '))
    return '\n'.join(out)


def _compact_tables(text):
    """去掉单元格对齐补齐，并把分隔行统一成 | --- |。"""
    out, in_fence, prev_is_table = [], False, False
    for line in text.split('\n'):
        if FENCE.match(line):
            in_fence = not in_fence
            out.append(line)
            prev_is_table = False
            continue
        if not in_fence and line.strip().startswith('|'):
            body = [c.strip() for c in line.strip().split('|')][1:-1]
            if prev_is_table and body and all(
                    re.fullmatch(r':?-{2,}:?', c) for c in body):
                line = '| ' + ' | '.join('---' for _ in body) + ' |'
            else:
                line = '| ' + ' | '.join(body) + ' |'
            prev_is_table = True
        else:
            prev_is_table = False
        out.append(line)
    return '\n'.join(out)


def _collapse_spaces(text):
    """正文里连续空格压成一个（代码块内保持原样）。"""
    out, in_fence = [], False
    for line in text.split('\n'):
        if FENCE.match(line):
            in_fence = not in_fence
            out.append(line)
            continue
        if in_fence:
            out.append(line)
            continue
        out.append(re.sub(r'(?<=\S) {2,}(?=\S)', ' ', line))
    return '\n'.join(out)


def html_to_markdown(html, url, keep_links=False):
    raw = _Converter(heading_style='ATX', bullets='-').convert(
        str(_prepare(html, url, keep_links)))
    raw = _dedent_tables(raw)
    raw = _strip_line_trailing(raw)
    shielded, blocks = _shield_code(raw)
    formatted = mdformat.text(shielded, extensions={'gfm'},
                              options={'wrap': 'keep', 'number': False})
    out = _restore_code(formatted, blocks)
    out = _compact_tables(out)
    out = _collapse_spaces(out)
    out = re.sub(r'\n{3,}', '\n\n', out)
    return out.strip() + '\n'


# ── 站点元数据 ──────────────────────────────────────────────────────

_session = requests.Session()
_session.headers['User-Agent'] = USER_AGENT


def fetch_text(url):
    last_err = None
    for attempt in range(4):
        if attempt:
            time.sleep(attempt)
        try:
            resp = _session.get(url, timeout=(6, 15))
            if resp.status_code == 200:
                return resp.content.decode('utf-8')
            last_err = 'HTTP %d' % resp.status_code
            if resp.status_code == 404:
                break
        except (requests.RequestException, UnicodeDecodeError) as exc:
            last_err = repr(exc)
    raise SyncError('抓取失败 %s: %s' % (unquote(url), last_err))


def parse_metadata(script):
    """解析 VitePress 的 metadata.*.js，返回 (页面哈希表, 站点数据)。"""
    def load(name):
        pos = script.find(name)
        start = script.find('JSON.parse(', pos)
        if pos < 0 or start < 0:
            raise SyncError('站点元数据缺少 %s' % name)
        text, _ = json.JSONDecoder().raw_decode(script[start + len('JSON.parse('):])
        return json.loads(text)

    try:
        return load('__VP_HASH_MAP__'), load('__VP_SITE_DATA__')
    except ValueError as exc:
        raise SyncError('站点元数据格式已变化：%s' % exc)


def load_site():
    home = fetch_text(DOCS_ROOT + '/')
    found = re.search(r'["\']([^"\'\s]+/metadata\.[\w-]+\.js)["\']', home)
    if not found:
        raise SyncError('首页未找到 VitePress 元数据脚本')
    return parse_metadata(fetch_text(urljoin(DOCS_ROOT + '/', found.group(1))))


def collect_leaves(site):
    """展开侧边栏，返回 {站点路径: [各级标题]}，路径形如 /api/jiekou/xxx。"""
    leaves = {}

    def walk(items, trail, base):
        for item in items:
            item_base = item.get('base', base)
            titles = trail + [re.sub(r'<[^>]*>', '', item.get('text', '')).strip()]
            link = item.get('link')
            if link and not re.match(r'[a-z]+:|//', link):
                path = re.sub(r'\.(?:html|md)$', '', unquote(item_base + link))
                leaves.setdefault(path, titles)
            walk(item.get('items', []), titles, item_base)

    sidebar = site.get('themeConfig', {}).get('sidebar') or {}
    for group in sidebar.values() if isinstance(sidebar, dict) else [sidebar]:
        if isinstance(group, dict):
            walk(group.get('items', []), [], group.get('base', ''))
        else:
            walk(group, [], '')
    return leaves


def page_hash(hashes, path):
    # 哈希表的键是全小写，而页面 URL 区分大小写
    value = hashes.get((path.strip('/').replace('/', '_') + '.md').lower())
    if not value:
        raise SyncError('页面哈希表缺少 %s' % path)
    return value


# ── 页面映射 ────────────────────────────────────────────────────────


def _build_map(entries):
    """entries 为 (本地相对路径, 站点路径)；拒绝非法文件名和重名（忽略大小写）。"""
    pages, seen = {}, {}
    for rel, path in entries:
        for part in rel.split('/'):
            if part in ('', '.', '..') or part != part.strip() \
                    or re.search(r'[\\:*?"<>|\x00-\x1f]', part):
                raise SyncError('无法用作文件名：%s（%s）' % (rel, path))
        if rel.casefold() in seen:
            raise SyncError('两个页面映射到同一文件 %s：%s、%s'
                            % (rel, seen[rel.casefold()], path))
        seen[rel.casefold()] = path
        pages[rel] = path
    return pages


def latest_version(leaves, prefix):
    pattern = re.compile(re.escape(prefix) + r'gengxinxinxi/(\d+)\.(\d+)$')
    versions = [tuple(map(int, m.groups())) for m in map(pattern.match, leaves) if m]
    return max(versions, default=(0, 0))


def modapi_prefix(leaves, channel):
    """auto：beta 版本号高于稳定版才用 beta，避免稳定版发布后仍停在旧 beta。"""
    beta, stable = '/api/ModAPI-Beta/', '/api/'
    if channel == 'auto':
        newer = latest_version(leaves, beta) > latest_version(leaves, stable)
        channel = 'beta' if newer else 'stable'
    prefix = beta if channel == 'beta' else stable
    print('ModAPI 通道：%s %d.%d' % ((channel,) + latest_version(leaves, prefix)))
    return prefix


def modapi_pages(leaves, channel):
    prefix = modapi_prefix(leaves, channel)
    entries = []
    for path, titles in leaves.items():
        rel = path[len(prefix):]
        if not path.startswith(prefix) or rel.split('/')[0] not in MODAPI_TOPS:
            continue
        # 单级路径只是导航页；枚举值目录页例外，仓库里有对应文档
        if '/' not in rel and rel != 'meijuzhi':
            continue
        if rel in MODAPI_STABLE_PAGES and '/api/' + rel in leaves:
            path = '/api/' + rel
        entries.append((MODAPI_ALIASES.get(rel) or '/'.join(titles[1:]), path))
    return _build_map(entries)


def shader_pages(leaves, _channel):
    prefix = '/api/ShaderSDK/'
    entries = []
    for path, titles in leaves.items():
        if not path.startswith(prefix):
            continue
        rel = path[len(prefix):]
        parts = titles[1:]
        # 仓库文件名带排序前缀，新站只在 URL 里保留了它
        number = re.match(r'\d+-', rel.split('/')[-1])
        if number:
            parts = parts[:-1] + [number.group(0) + parts[-1]]
        entries.append((SHADER_ALIASES.get(rel) or '/'.join(parts), path))
    return _build_map(entries)


SECTIONS = {
    'modapi': {'dir': 'ModAPI', 'pages': modapi_pages,
               'keep_links': False, 'source': None, 'prune': True},
    # README.md 等为手工维护资料，因此不自动删除
    'shadersdk': {'dir': 'ShaderSDK', 'pages': shader_pages,
                  'keep_links': True, 'source': 'ShaderSDK', 'prune': False},
}


# ── 抓取与写入 ──────────────────────────────────────────────────────


def page_url(path):
    return DOCS_ROOT + quote(path) + '.html'


def fetch_page(path, digest):
    """按上游内容哈希缓存：哈希不变直接复用，变化后自动重新抓取。"""
    stem = path.strip('/').replace('/', '__')
    cached = CACHE_DIR / ('%s@%s.html' % (stem, digest))
    if cached.exists():
        return cached.read_text(encoding='utf-8')
    html = fetch_text(page_url(path))
    if 'vp-doc' not in html:
        raise SyncError('页面缺少正文容器：%s' % path)
    CACHE_DIR.mkdir(exist_ok=True)
    partial = cached.with_suffix('.tmp')
    partial.write_text(html, encoding='utf-8')
    os.replace(partial, cached)
    return html


def convert_pages(section, pages, hashes):
    def fetch(item):
        rel, path = item
        try:
            return rel, path, fetch_page(path, page_hash(hashes, path)), None
        except SyncError as exc:
            return rel, path, None, str(exc)

    converted, errors = {}, []
    with ThreadPoolExecutor(WORKERS) as pool:
        for rel, path, html, error in pool.map(fetch, sorted(pages.items())):
            if error:
                errors.append(error)
                continue
            try:
                markdown = html_to_markdown(html, page_url(path), section['keep_links'])
            except SyncError as exc:
                errors.append('%s: %s' % (rel, exc))
                continue
            if len(markdown) < 40:
                errors.append('%s: 转换结果过短' % rel)
                continue
            if section['source']:
                markdown += '\n来源：[%s](%s)\n' % (section['source'], page_url(path))
            converted[rel] = markdown
    if errors:
        raise SyncError('%d 个页面失败：\n  %s' % (len(errors), '\n  '.join(errors)))
    return converted


def keep_line_breaks(before, after):
    """新站 HTML 会把段内换行压成空格；文字相同而仅换行不同时，保留本地的多行排版。"""
    def squash(lines):
        return ''.join(''.join(lines).split())

    old, new, out = before.split('\n'), after.split('\n'), []
    matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag != 'replace':
            out.extend(new[j1:j2])
            continue
        pos = i1
        for line in new[j1:j2]:
            target, kept = squash([line]), None
            for start in range(pos, i2):
                if not target or not old[start].strip():
                    continue
                end = start + 1
                while end < i2 and len(squash(old[start:end])) < len(target):
                    end += 1
                if end - start > 1 and squash(old[start:end]) == target:
                    kept, pos = old[start:end], end
                    break
            out.extend(kept or [line])
    return '\n'.join(out)


def headings(text):
    text = re.sub(r'```.*?```', '', text, flags=re.S)
    return {h.strip() for h in re.findall(r'^#{2,3} (.+)$', text, re.M)}


def plan_section(name, leaves, hashes, channel, allow_mass_delete):
    """只读：抓取、转换并与本地比较。结果不可信时抛 SyncError。"""
    section = SECTIONS[name]
    root = KNOWLEDGE_ROOT / section['dir']
    pages = section['pages'](leaves, channel)
    if not pages:
        raise SyncError('%s：侧边栏未发现任何页面（章节下线或站点改版）' % name)

    local = {p.relative_to(root).as_posix()[:-len('.md')] for p in root.rglob('*.md')}
    stale = sorted(local - set(pages)) if section['prune'] else []
    if len(stale) > len(local) * MAX_STALE_RATIO and not allow_mass_delete:
        raise SyncError('%s：待移除 %d / %d 篇，超过安全阈值；确认上游确实删除后再加 '
                        '--allow-mass-delete\n  %s'
                        % (name, len(stale), len(local), '\n  '.join(stale)))

    writes, old_heads, new_heads = {}, {}, set()
    for rel, markdown in convert_pages(section, pages, hashes).items():
        path = root / (rel + '.md')
        before = path.read_text(encoding='utf-8') if path.exists() else None
        if before is not None:
            markdown = keep_line_breaks(before, markdown)
            old_heads.update((h, rel) for h in headings(before))
        new_heads |= headings(markdown)
        if before != markdown:
            writes[rel] = (before, markdown)
    # 标题在整个章节里都找不到了：可能是接口下线，也可能是上游漏了内容
    lost = sorted((rel, h) for h, rel in old_heads.items() if h not in new_heads)
    return {'name': name, 'root': root, 'total': len(pages),
            'writes': writes, 'stale': stale, 'lost': lost}


def report(plan):
    added = sum(1 for before, _ in plan['writes'].values() if before is None)
    print('[%s] 共 %d 篇：新增 %d，变更 %d，移除 %d' % (
        plan['name'], plan['total'], added, len(plan['writes']) - added, len(plan['stale'])))
    for rel, (before, after) in sorted(plan['writes'].items()):
        if before is None:
            print('  + %s' % rel)
            continue
        diff = list(difflib.unified_diff(before.splitlines(), after.splitlines(),
                                         n=0, lineterm=''))[2:]
        print('  ~ %s (+%d -%d)' % (rel, sum(line.startswith('+') for line in diff),
                                    sum(line.startswith('-') for line in diff)))
    for rel in plan['stale']:
        print('  - %s' % rel)
    if plan['lost']:
        print('  注意：以下标题已从整个章节消失，请确认是接口下线而不是上游漏了内容')
        for rel, heading in plan['lost']:
            print('    %s: %s' % (rel, heading))


def apply_plan(plan):
    root = plan['root']
    for rel, (_, markdown) in plan['writes'].items():
        path = root / (rel + '.md')
        path.parent.mkdir(parents=True, exist_ok=True)
        # 仓库既有文档为 CRLF（core.autocrlf=true）
        with open(path, 'w', encoding='utf-8', newline='\r\n') as f:
            f.write(markdown)
    for rel in plan['stale']:
        (root / (rel + '.md')).unlink()
    if plan['writes'] or plan['stale']:
        # 索引指纹只看顶层目录 mtime，原地改内容不会让缓存失效
        os.utime(root, None)


def rebuild_index():
    """只更新本地 build 目录；分发包由 GitHub 工作流构建，不在这里处理。"""
    build = REPO_ROOT / 'build' / 'x64-msvc-release'
    exe = build / 'tools' / 'mcdk-index-compiler' / 'mcdk-index-compiler.exe'
    if not exe.exists():
        raise SyncError('未找到 mcdk-index-compiler：%s' % exe)
    subprocess.check_call([str(exe), '--output-dir', str(build),
                           '--dicts-dir', str(REPO_ROOT / 'dicts'),
                           '--knowledge-dir', str(KNOWLEDGE_ROOT)])
    print('索引缓存已更新：%s' % build)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--section', choices=sorted(SECTIONS), action='append',
                        help='只同步指定章节，可重复；默认全部')
    parser.add_argument('--channel', choices=('auto', 'beta', 'stable'), default='auto',
                        help='ModAPI 版本通道；auto 取版本号更高的一方')
    parser.add_argument('--dry-run', action='store_true', help='只报告，不写知识库')
    parser.add_argument('--allow-mass-delete', action='store_true',
                        help='允许移除数量超过安全阈值')
    parser.add_argument('--rebuild-index', action='store_true', help='写入后重建索引缓存')
    args = parser.parse_args(argv)

    try:
        hashes, site = load_site()
        leaves = collect_leaves(site)
        # 全部章节都通过检查后才开始写
        plans = [plan_section(name, leaves, hashes, args.channel, args.allow_mass_delete)
                 for name in dict.fromkeys(args.section or SECTIONS)]
    except SyncError as exc:
        print('同步中止，未修改知识库：%s' % exc)
        return 1

    for plan in plans:
        report(plan)
    if args.dry_run:
        print('dry-run：未写入知识库')
        return 0
    for plan in plans:
        apply_plan(plan)
    if args.rebuild_index:
        try:
            rebuild_index()
        except (SyncError, subprocess.CalledProcessError) as exc:
            print('文档已写入，但索引重建失败：%s' % exc)
            return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
