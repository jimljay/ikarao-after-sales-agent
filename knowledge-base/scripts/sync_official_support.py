"""Offline --verify (default), or --fetch to compare live sources without overwriting."""
import argparse
import hashlib
import html
import json
import re
from functools import lru_cache
from pathlib import Path
from urllib.parse import urljoin
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "raw-sources"
BASE = "https://www.ikarao.com"


@lru_cache(None)
def download(url):
    with urlopen(url, timeout=20) as response:
        return response.read()


# Keep snapshot normalization aligned with extract_official_sources.py.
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


def guided(v, help_script):
    topics = literal(v,'topics')
    for key in ('orders','service'):
        topics[key] = literal(v,'topics.'+key)
    for flow, branches in literal(v,'extraBranches').items():
        for key,label in branches.items():
            topics[flow]['branches'].setdefault(key,{'label':label})
    help_units = literal(help_script,'IKARAO_HELP')
    return dict(models=literal(v, "models"), topics=topics, help=help_units)


def catalog(script):
    manuals = [dict(zip(('model','title','description','keywords'),json.loads('['+m+']')))
               for m in re.findall(r'manual\(((?:"(?:\\.|[^"\\])*",?)+)\)',script)]
    return manuals


def tutorials(r):
    groups = {i:name for _,name,ids in literal(r,'VIDEO_GROUPS') for i in ids}
    videos = [dict(id=i,title=t,group=groups[i],url='https://www.youtube.com/watch?v='+u)
              for i,t,u in literal(r,'VIDEOS')]
    return videos


def normalize(row):
    name = Path(row["path"]).stem
    s = download(row["url"]).decode()
    if name == "guided-help":
        return guided(s, download(row["help_url"]).decode())
    if name == "manuals":
        return catalog(s)
    if name == "videos":
        return tutorials(s)
    if name == "faq-routes":
        return literal(s, "FAQ_TARGETS")
    if name == "products":
        items = []
        for x in json.loads(s)["products"]:
            item = {k: x.get(k) for k in ("id", "title", "handle", "product_type", "tags")}
            item.update(url=BASE+"/products/"+x["handle"], variants=[v["title"] for v in x["variants"]])
            items.append(item)
        return items
    s = s.split("<main", 1)[1].split(">", 1)[1].split("</main>")[0].split("<footer")[0]
    if name == "faq":
        faq = json.loads(s.split('ld+json">')[1].split("</script>")[0])["mainEntity"]
        return [dict(question=x["name"], answer=clean(x["acceptedAnswer"]["text"])) for x in faq]
    links = list(dict.fromkeys(urljoin(BASE,html.unescape(x)) for x in
        re.findall(r'(?:href|src)="([^"]+)"',s) if x.startswith(('/','https://'))))
    return dict(url=row["url"], text=clean(s), links=links)


def matches(data, row, prefix=""):
    return (len(data) == row[prefix+"bytes"] and
            hashlib.sha256(data).hexdigest() == row[prefix+"sha256"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--verify", action="store_true")
    modes.add_argument("--fetch", action="store_true")
    args = parser.parse_args()
    manifest = json.loads((RAW/"manifest.json").read_text())
    pdfs, pages = manifest["pdfs"], manifest["official_pages"]
    local = list((RAW/"pdfs").glob("*.pdf"))
    errors = []
    expected = set()
    for row in pdfs + pages:
        path = ROOT / row["path"]
        is_pdf = path.suffix == ".pdf"
        if is_pdf:
            md = ROOT / row["extracted_markdown"]
            expected.add(md)
            if not md.is_file() or not matches(md.read_bytes(), row, "markdown_"):
                errors.append(f"missing or modified: {md}")
        if not is_pdf or local:
            expected.add(path)
            if not path.is_file() or not matches(path.read_bytes(), row):
                errors.append(f"missing or modified: {path}")
        if args.fetch:
            try:
                same = (matches(download(row["url"]), row) if is_pdf
                        else normalize(row) == json.loads(path.read_text()))
                if not same:
                    errors.append(f"remote change: {path.name}")
            except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
                errors.append(f"fetch/parse failed: {path.name}: {exc}")
    actual = set(local + list((RAW/"official-pages").glob("*.json")) +
                 list((RAW/"extracted-manuals").glob("*.md")))
    errors.extend(f"unlisted: {p}" for p in sorted(actual - expected))
    if not pdfs or not pages or len(expected) != len(pages) + len(pdfs)*(2 if local else 1):
        errors.append("empty or duplicate manifest entries")
    for error in errors:
        print(error)
    print(f"{len(pdfs)} manuals, {len(pages)} snapshots, {len(local)} local PDFs, {len(errors)} errors")
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
