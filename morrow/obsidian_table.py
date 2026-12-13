"""PDF-style Obsidian tables, with a single American-English voice."""


import json
from pathlib import Path
import re
import secrets
import shutil
import sys
import unicodedata

from .audio import NEURAL_VOICES
from .markdown_audio import atomic_write, read_collection, text_id


CSS = """
.morrow-pdf {--file-line-width:1200px}
.morrow-pdf table {width:100%!important;table-layout:fixed;border-collapse:collapse}
.morrow-pdf table :is(td,th) {border:1px solid #85bcb2!important;padding:10px!important;white-space:normal!important;overflow-wrap:anywhere;line-height:1.6}
.morrow-pdf table th {background:#a9d8cd!important;color:#253f39!important}
.morrow-pdf th:first-child:nth-last-child(4) {width:7%}
.morrow-pdf th:nth-child(2):nth-last-child(3) {width:26%}
.morrow-pdf th:nth-child(3) {width:30%;background:#f1ca7e!important}
.morrow-pdf th:nth-child(4) {background:#e89a7b!important}
.morrow-pdf table a.external-link {display:block;background:none;padding:0;text-decoration:none;color:#218f80;font-weight:600}
.morrow-pdf td:nth-child(4) a.external-link {margin-top:8px;color:var(--text-normal);font-weight:400}
.morrow-pdf td:nth-child(4) a:first-child {margin-top:0}
.morrow-pdf td:nth-child(4) strong {color:#df695f}
.morrow-pdf td:nth-child(3) strong {color:#269e89;display:block}
"""

def clean(value):
    return "".join(ch for ch in str(value or "") if unicodedata.category(ch) != "Cf")


def cell(value):
    text = '　'.join(clean(value).splitlines())
    return re.sub(r'([\\|`*_\[\]<>~$])', r'\\\1', text)


def render_table(words, *, start, base, texts):
    def speech(text, label):
        key = text_id(text)
        texts[key] = text.strip()
        return f'[{label} ▶]({base}/play/US/{key})'

    rows = ['| 序号 | 单词 / 释义 | 助记 | 例句 |', '| :---: | --- | --- | --- |']
    for index, word in enumerate(words, start):
        spelling = word['spelling']
        main = speech(spelling, '**' + cell(spelling) + '**')
        main += ' ' + cell(word.get('phonetic_us')) + '　' + cell(word.get('interpretation'))
        notes = []
        for note in word.get('notes') or []:
            if isinstance(note, dict):
                title = '**' + cell(note['title']) + '** ' if note.get('title') else ''
                notes.append(title + cell(note.get('content')))
        examples = []
        for phrase in word.get('phrases') or []:
            if not isinstance(phrase, dict):
                continue
            en = phrase.get('en') or ''
            parts = re.split(r'(?<!\w)(' + re.escape(spelling) + r')(?!\w)', en, flags=re.I)
            label = ''.join('**'+cell(t)+'**' if i % 2 else cell(t) for i,t in enumerate(parts))
            link = speech(en, label) if en.strip() else ''
            examples.append(link + ' ' + cell(phrase.get('cn')))
        rows.append('| ' + ' | '.join([str(index), main, '　'.join(notes), '　'.join(examples)]) + ' |')
    return '\n'.join(rows)


def create_table_bundle(collection, destination, *, port=8766):
    if not 1024 <= port <= 65535:
        raise ValueError("发音服务端口须为 1024-65535。")
    words = read_collection(collection)
    destination = Path(destination).resolve()
    for folder in ('单词', '分册', '工具', '.obsidian/snippets'):
        (destination / folder).mkdir(parents=True, exist_ok=True)
    catalog_file = destination / 'audio-catalog.json'
    token = json.loads(catalog_file.read_text(encoding='utf-8'))['token'] if catalog_file.exists() else secrets.token_hex(16)
    base = f'http://127.0.0.1:{port}/{token}'
    texts, names, sections = {}, [], []
    front = '---\ncssclasses: [morrow-pdf]\ntags: [morrow, English]\n---\n\n'
    count = sum(bool(str(p.get('en') or '').strip()) for word in words for p in word.get('phrases', []) if isinstance(p, dict))
    intro = (f'# Morrow 原版词卡\n\n{len(words)} 词 · {count} 条例句 · 美音 Jenny\n\n'
             '先运行同目录「启动发音服务.bat」，在阅读视图点英文或旁边的 ▶ 打开美音播放页。\n\n')
    for index, word in enumerate(words, 1):
        slug = re.sub(r'[<>:"/\\|?*\[\]\x00-\x1f#^]', '_', str(word['spelling'])).strip(' .')[:65] or 'word'
        names.append(f'morrow-{index:04d}-{slug}')
        sections.append(render_table([word], start=index, base=base, texts=texts))
    for index, (name, section) in enumerate(zip(names, sections)):
        navigation = ['[[Morrow词卡目录|目录]]']
        if index:
            navigation.append(f'[[单词/{names[index-1]}|← 上一个]]')
        if index+1 < len(names):
            navigation.append(f'[[单词/{names[index+1]}|下一个 →]]')
        body = front + ' · '.join(navigation) + '\n\n' + section + '\n'
        atomic_write(destination / '单词' / (name + '.md'), body.encode('utf-8'))
    booklet_links, all_tables = [], []
    for offset in range(0, len(words), 50):
        number = offset // 50 + 1
        end = min(offset + 50, len(words))
        name = f'Morrow表格-{number:03d}'
        table = render_table(words[offset:end], start=offset+1, base=base, texts=texts)
        nav = ['[[Morrow词卡目录|目录]]']
        if number > 1:
            nav.append(f'[[分册/Morrow表格-{number-1:03d}|← 上一册]]')
        if end < len(words):
            nav.append(f'[[分册/Morrow表格-{number+1:03d}|下一册 →]]')
        content = front + ' · '.join(nav) + f'\n\n# {offset+1:04d}–{end:04d}\n\n' + table + '\n'
        atomic_write(destination / '分册' / (name+'.md'), content.encode('utf-8'))
        booklet_links.append(f'| [[分册/{name}\\|第 {number:02d} 册]] | {offset+1:04d}–{end:04d} |')
        all_tables.append(f'## {offset+1:04d}–{end:04d}\n\n' + table)
    full = front + intro + '\n\n'.join(all_tables) + '\n'
    atomic_write(destination / 'Morrow完整词卡.md', full.encode('utf-8'))
    index = (front + intro + '[[Morrow完整词卡|打开完整表格]] · [[使用说明|使用说明]]\n\n'
             '| 分册 | 单词范围 |\n| --- | --- |\n' + '\n'.join(booklet_links) + '\n')
    atomic_write(destination / 'Morrow词卡目录.md', index.encode('utf-8'))
    catalog = {'version': 1, 'token': token, 'port': port, 'voices': {'US': NEURAL_VOICES['US']},
               'layout': 'markdown-table', 'word_count': len(words), 'example_count': count, 'texts': texts,
               'text_source': 'MaiMemo collection snapshot', 'audio_provider': 'Microsoft Edge neural TTS'}
    atomic_write(catalog_file, json.dumps(catalog, ensure_ascii=False, indent=2).encode('utf-8'))
    from . import markdown_audio
    shutil.copyfile(Path(markdown_audio.__file__), destination / '工具/serve_audio.py')
    launcher = ('@echo off\r\nsetlocal\r\nchcp 65001 >nul\r\ncd /d "%~dp0"\r\n'
                f'if exist "{sys.executable}" (\r\n "{sys.executable}" "工具\\serve_audio.py" --serve-md-audio "%CD%"\r\n'
                ') else (\r\n py -3 "工具\\serve_audio.py" --serve-md-audio "%CD%"\r\n)\r\npause\r\n')
    atomic_write(destination / '启动发音服务.bat', launcher.encode('utf-8'))
    atomic_write(destination / '工具/requirements.txt', b'edge-tts>=7.3.1\n')
    atomic_write(destination / '.obsidian/snippets/morrow-pdf.css', CSS.encode('utf-8'))
    atomic_write(destination / '.obsidian/appearance.json', b'{"enabledCssSnippets":["morrow-pdf"]}\n')
    atomic_write(destination / '.obsidian/app.json', b'{"readableLineLength":false,"defaultViewMode":"preview"}\n')
    guide = ('# 使用说明\n\n'
             '1. 把本文件夹作为 Obsidian 仓库打开，或放入现有仓库。\n'
             '2. 双击「启动发音服务.bat」，保持服务运行。\n'
             '3. 在阅读视图打开 [[Morrow完整词卡]]，或从 [[Morrow词卡目录]] 进入每 50 词一册的表格。\n\n'
             '版式按 PDF 的「序号、单词/释义、助记、例句」四列排版，保留绿/黄/橙表头、网格及例句目标词高亮。'
             '表格使用原生 Markdown。彩色样式需要启用随包提供的 CSS 片段。\n\n'
             '单词和例句旁的 ▶ 链接只播放美音 Jenny（en-US-JennyNeural），与 Morrow 例句的首选美音相同。'
             '点击英文或 ▶ 会打开播放页；若浏览器未自动播放，再点播放页中的 ▶ 即可。没有其他口音入口。\n\n'
             '首次播放需要联网生成 MP3，以后复用运行中服务资料文件夹 audio/US 的缓存。'
             '这仍是本机桌面方案，需保持发音服务运行。原版文字、例句和助记没有改写。\n\n'
             '若放入已有仓库后页面过窄，可在 Obsidian 设置中关闭「缩减栏宽」，或把本包的 .obsidian/snippets/morrow-pdf.css '
             '放入该仓库的 snippets 目录并启用。把本文件夹作为新仓库打开时，已配置好宽表格样式。\n')
    atomic_write(destination / '使用说明.md', guide.encode('utf-8'))
    return catalog
