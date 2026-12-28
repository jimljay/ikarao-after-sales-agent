"""Extract a local IKARAO snapshot without executing downloaded scripts."""
import hashlib, html, json, re, subprocess, unicodedata
from pathlib import Path
from urllib.parse import urljoin
import fitz

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT/'raw-sources'
OUT = RAW/'official-pages'
CACHE = ROOT/'.snapshot'
BASE = 'https://www.ikarao.com'
DATE = '2026-12-16'


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2)+'\n', encoding='utf8')


def clean(s):
    s = re.sub(r'<(style|script|svg|template)\b.*?</\1>|<!--.*?-->', '', s, flags=re.S|re.I)
    s = re.sub(r'</?(?:h\d|p|li|tr|div|br|section|summary)\b[^>]*>', '\n', s)
    return '\n'.join(filter(None, (' '.join(line.split()) for line in
        html.unescape(re.sub('<[^>]*>', ' ', s)).splitlines())))


def literal(js,key):
    # Quote JS identifier keys only outside strings, then decode one literal.
    part = js.split(key+'=',1)[1]
    part = re.sub(r'"(?:\\.|[^"\\])*"|([{,])(\w+):', lambda m:
        m[1]+'"'+m[2]+'":' if m[1] else m[0],part.replace('!0','true').replace('!1','false'))
    return json.JSONDecoder().raw_decode(part)[0]


def support():
    def js(name):
        return (CACHE/'assets'/('ikarao-support-'+name+'.js')).read_text()
    v, r = js('v4'), js('resources')
    topics = literal(v,'topics')
    for key in ('orders','service'):
        topics[key] = literal(v,'topics.'+key)
    for flow, branches in literal(v,'extraBranches').items():
        for key,label in branches.items():
            topics[flow]['branches'].setdefault(key,{'label':label})
    help_units = literal(js('help-content'),'IKARAO_HELP')
    save(OUT/'guided-help.json',dict(models=literal(v,'models'),topics=topics,help=help_units))
    groups = {i:name for _,name,ids in literal(r,'VIDEO_GROUPS') for i in ids}
    videos = [dict(id=i,title=t,group=groups[i],url='https://www.youtube.com/watch?v='+u)
              for i,t,u in literal(r,'VIDEOS')]
    save(OUT/'videos.json',videos)
    save(OUT/'faq-routes.json',literal(r,'FAQ_TARGETS'))
    manuals = [dict(zip(('model','title','description','keywords'),json.loads('['+m+']')))
               for m in re.findall(r'manual\(((?:"(?:\\.|[^"\\])*",?)+)\)',js('search-catalog'))]
    save(OUT/'manuals.json',manuals)
    print('videos, manuals, topics, branches, help:',len(videos),len(manuals),len(topics),
          sum(len(t['branches']) for t in topics.values()),len(help_units))
    return {'v4':len(topics),'help-content':len(help_units),'resources':len(videos),
            'search-catalog':len(manuals),'faq':1,'search':1}


def manual(path,sha):
    slug = re.search('break-x[12]|shell-s[12]|micbox-pro|sparkle',path.stem.lower().replace('_','-'))[0]
    if slug=='sparkle':
        slug='sparkle-k1'
    doc = fitz.open(path)
    pages = [p.get_text() for p in doc]
    ocr = not any(map(str.strip,pages))
    if ocr:
        images = [CACHE/f'{p.number:02}.png' for p in doc]
        for p,image in zip(doc,images):
            p.get_pixmap(matrix=fitz.Matrix(2,2)).save(str(image))
        subprocess.run(['clang','-framework','Foundation','-framework','Vision',ROOT/'scripts/ocr.m','-o',CACHE/'ocr'],check=True)
        subprocess.run([CACHE/'ocr',*images],check=True)
        pages = [Path(str(i)+'.txt').read_text() for i in images]
    blocks = [f'# {slug}\n\n{path.name} | {len(doc)} pages | SHA-256 {sha}']
    if ocr:
        blocks.append('Apple Vision OCR. Verify numbers and diagram labels against the PDF.')
    for n,page in enumerate(pages,1):
        lines = []
        for line in unicodedata.normalize('NFKC',page).splitlines():
            line = re.sub(r'[\x00-\x1f\ufffd]|^[Α-Ω](?=\s|$)|4/喟9+', ' ',line)
            line = re.sub(r'\.{3,}',' … ', ' '.join(line.split()))
            if line and line!=str(n):
                lines.append(line)
        blocks.append(f'## Page {n}\n\n'+'\n'.join(lines))
    (RAW/'extracted-manuals'/f'{slug}.md').write_text('\n\n'.join(blocks)+'\n')
    print(slug,len(doc),sum(map(len,pages)))
    return len(doc)


def main():
    stage = ROOT.parent/'.crawl_staging'
    if stage.exists():
        stage.rename(CACHE)
    for p in (CACHE/'pdfs').glob('*.pdf'):
        target = RAW/'pdfs'/p.name
        if target.exists():
            raise FileExistsError(target)
        p.rename(target)
    counts = support()
    entries = []
    urls = (CACHE/'urls.txt').read_text().splitlines()
    refs = {}
    for folder,pattern in [('pages','*'),('assets','*.js'),('pdfs','*.pdf')]:
        for p in sorted(((RAW if folder=='pdfs' else CACHE)/folder).glob(pattern)):
            data = p.read_bytes()
            sha = hashlib.sha256(data).hexdigest()
            if folder=='pages':
                url = next(u for u in urls if re.sub('[/?=]','_',u[len(BASE)+1:])+
                           ('.html' if p.suffix=='.html' else '.json')==p.name)
                if p.suffix=='.json':
                    items = [{k:x.get(k) for k in ('id','title','handle','product_type','tags')} |
                             {'url':BASE+'/products/'+x['handle'],'variants':[v['title'] for v in x['variants']]}
                             for x in json.loads(data)['products']]
                    save(OUT/'products.json',items)
                    count = len(items)
                else:
                    s = data.decode().split('<main',1)[1].split('>',1)[1].split('</main>')[0].split('<footer')[0]
                    for link in re.findall(r'["\']((?:https:)?//[^"\'\s]+?\.(?:js|pdf)(?:\?[^"\'\s]*)?)["\']',s):
                        refs[link.split('?')[0].split('/')[-1]]=urljoin(BASE,html.unescape(link))
                    links = list(dict.fromkeys(urljoin(BASE,html.unescape(x)) for x in
                        re.findall(r'(?:href|src)="([^"]+)"',s) if x.startswith(('/','https://'))))
                    body = clean(s)
                    name = p.stem.removeprefix('pages_')
                    save(OUT/(name+'.json'),dict(url=url,text=body,links=links))
                    count = len(body.splitlines())
                    if name=='faqs':
                        faq = json.loads(s.split('ld+json">')[1].split('</script>')[0])['mainEntity']
                        save(OUT/'faq.json',[dict(question=x['name'],answer=clean(x['acceptedAnswer']['text'])) for x in faq])
                        count=len(faq)
                        print('FAQ',count)
            else:
                url=refs[p.name]
                count=manual(p,sha) if folder=='pdfs' else counts[p.stem.removeprefix('ikarao-support-')]
            entries.append(dict(filename=p.name,url=url,bytes=len(data),sha256=sha,fetched_at=DATE,
                                path=str(p.relative_to(ROOT)),**{('pages' if folder=='pdfs' else 'entries'):count}))
    save(RAW/'manifest.json',entries)
    print('sources',len(entries))


if __name__=='__main__':
    main()
