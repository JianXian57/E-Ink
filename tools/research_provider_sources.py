"""Download public frontend code only; no browser credentials or authenticated calls."""
import json
from pathlib import Path
import re
from urllib.parse import urljoin, urlsplit
import requests

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'output/provider_research_20261118'

def main():
    OUT.mkdir(parents=True, exist_ok=True)
    for name, origin in [('gpteam', 'https://portal.gpteamservices.com/'), ('sheepapi', 'https://sheepapi.top/')]:
        try:
            response = requests.get(origin, timeout=30)
            response.raise_for_status()
            (OUT / (name+'.html')).write_text(response.text, encoding='utf-8')
            scripts = re.findall(r'<script[^>]+src=[\"\x27]([^\"\x27]+)', response.text)
            files = []
            for index, src in enumerate(scripts):
                url = urljoin(origin, src)
                if urlsplit(url).netloc != urlsplit(origin).netloc:
                    continue
                body = requests.get(url, timeout=30)
                body.raise_for_status()
                path = OUT / (name+f'-{index}.js')
                path.write_text(body.text, encoding='utf-8')
                files.append({'url':url, 'file':path.name, 'bytes':len(body.content)})
            print(json.dumps({'provider':name,'status':response.status_code,'scripts':files}))
        except Exception as exc:
            print(json.dumps({'provider':name,'error_type':type(exc).__name__}))
    extra = [('gpteam-portal', 'https://portal.gpteamservices.com/portal/login')]
    for name, url in extra:
        response = requests.get(url, timeout=30)
        response.raise_for_status()
        (OUT / (name+'.html')).write_text(response.text, encoding='utf-8')
        for index, src in enumerate(re.findall(r'<script[^>]+src=[\"\x27]([^\"\x27]+)', response.text)):
            target = urljoin(url, src)
            if urlsplit(target).netloc != urlsplit(url).netloc:
                continue
            body = requests.get(target, timeout=30)
            (OUT / (name+f'-{index}.js')).write_text(body.text, encoding='utf-8')
            print(json.dumps({'file':name+f'-{index}.js','url':target,'status':body.status_code}))
    source = (OUT / 'sheepapi-0.js').read_text(encoding='utf-8')
    for chunk in sorted(set(re.findall(r'assets/(?:KeyUsageView|DashboardView|ApiDocumentationView|currency)[\w.-]+\.js', source))):
        body = requests.get('https://sheepapi.top/'+chunk, timeout=30)
        (OUT / ('sheepapi-'+Path(chunk).name)).write_text(body.text, encoding='utf-8')
        print(json.dumps({'file':chunk,'status':body.status_code}))

if __name__ == '__main__':
    main()
