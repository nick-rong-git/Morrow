from pathlib import Path
import json
from .markdown_audio import read_collection,text_id,atomic_write

def export(collection,folder):
    folder=Path(folder)
    catalog=json.loads((folder/'audio-catalog.json').read_text('utf8'))
    def utterance(t):
        key=text_id(t)
        assert catalog['texts'][key]==t.strip()
        return [t,key]
    rows=[]
    for n,w in enumerate(read_collection(collection),1):
        rows.append([n,utterance(w['spelling']),w.get('phonetic_us'),w.get('interpretation'),
                     [[a.get('title'),a.get('content')] for a in w['notes']],
                     [[utterance(a['en']),a.get('cn'),a.get('highlight')] for a in w['phrases']]])
    html=Path(__file__).with_name('reader.html').read_text('utf8')
    base=f"http://127.0.0.1:{catalog['port']}/{catalog['token']}"
    html=html.replace('@@BASE@@',base).replace('@@DATA@@',json.dumps(rows,ensure_ascii=False,separators=(',',':')).replace('<',r'\u003c'))
    atomic_write(folder/'Morrow.html',html.encode('utf8'))
    atomic_write(folder/'打开词表.bat','@echo off\r\ncd /d "%~dp0"\r\nstart "" "Morrow.html"\r\nchcp 65001 >nul\r\ncall "启动发音服务.bat"\r\n'.encode('utf8'))
