"""Çevrimdışı test dünyası: üretim run() fonksiyonuna sahte fetcher ve sahte bildirim.

Ağ ve gerçek bildirim yoktur. Her senaryo geçici veri dizininde koşar.
"""
import html
import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scraper'))
import radar_scraper as core  # noqa: E402

CASES = {c['id']: c for c in json.loads((ROOT / 'tests/fixtures/qa_cases.json').read_text(encoding='utf-8'))}
NOW = '2026-11-29T12:00:00Z'
SOURCES = {s['id']: s for s in core.OFFICIAL_SOURCES}
HOSTS = {'osym_kpss': 'https://www.osym.gov.tr/', 'yhgm_duyurular': 'https://yhgm.saglik.gov.tr/TR-',
         'sygm': 'https://sygm.saglik.gov.tr/TR-', 'saglik': 'https://www.saglik.gov.tr/TR-',
         'osym_kilavuzlar': 'https://www.osym.gov.tr/'}
BLOCK_PAGE = '<html><title>Erişim Engellendi</title><body>Erişim Engellendi</body></html>'.encode()
TR_MONTHS = core.AYLAR


def pdf_bytes(pages):
    """Bağımlılıksız küçük PDF; Türkçe harfler /Differences ile kodlanır."""
    special = ['Scedilla', 'scedilla', 'Gbreve', 'gbreve', 'Idotaccent', 'dotlessi', 'Ccedilla', 'ccedilla',
               'Odieresis', 'odieresis', 'Udieresis', 'udieresis']
    chars = 'ŞşĞğİıÇçÖöÜü'
    table = {c: 128 + i for i, c in enumerate(chars)}

    def enc(line):
        out = bytearray()
        for ch in line:
            code = table.get(ch, ord(ch) if ord(ch) < 128 else ord('?'))
            if code in (40, 41, 92):
                out.append(92)
            out.append(code)
        return bytes(out)

    n = len(pages)
    objs = [b'<< /Type /Catalog /Pages 2 0 R >>',
            ('<< /Type /Pages /Count %d /Kids [%s] >>' % (n, ' '.join(f'{4 + 2 * i} 0 R' for i in range(n)))).encode(),
            ('<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding << /Type /Encoding '
             '/BaseEncoding /WinAnsiEncoding /Differences [128 %s] >> >>' % ' '.join('/' + s for s in special)).encode()]
    for i, text in enumerate(pages):
        stream = b'BT /F1 10 Tf 14 TL 40 800 Td ' + b' '.join(b'(' + enc(l) + b') Tj T*' for l in text.split('\n')) + b' ET'
        objs.append(f'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 3 0 R >> >> '
                    f'/Contents {5 + 2 * i} 0 R >>'.encode())
        objs.append(b'<< /Length %d >>\nstream\n' % len(stream) + stream + b'\nendstream')
    out, offsets = bytearray(b'%PDF-1.4\n'), []
    for i, o in enumerate(objs):
        offsets.append(len(out))
        out += b'%d 0 obj\n' % (i + 1) + o + b'\nendobj\n'
    xref = len(out)
    out += b'xref\n0 %d\n0000000000 65535 f \n' % (len(objs) + 1)
    out += b''.join(b'%010d 00000 n \n' % o for o in offsets)
    out += b'trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n' % (len(objs) + 1, xref)
    return bytes(out)


def doc(slug, title, date, text, source='yhgm_duyurular', attachments=()):
    """attachments: [(dosya_adı, başlık, bytes | Exception)]"""
    host = HOSTS[source]
    url = f'{host}{slug}' if host.endswith('/') else f'{host}{abs(hash(slug)) % 90000 + 10000}/{slug}.html'
    return {'url': url, 'title': title, 'date': date, 'text': text, 'source': source, 'attachments': list(attachments)}


def case(case_id, slug=None, source='yhgm_duyurular', **over):
    c = {**CASES[case_id], **over}
    return doc(slug or c['id'], c['title'], c['date'], c['text'], source)


def _tr_date(iso):
    y, m, d = iso.split('-')
    return f'{int(d)} {TR_MONTHS[int(m) - 1]} {y}'


class World:
    def __init__(self, *docs, broken=()):
        self.pages, self.calls = {}, []
        broken = set(broken)
        for sid, src in SOURCES.items():
            mine = [d for d in docs if d['source'] == sid]
            rows = []
            for d in mine:
                title = html.escape(d['title'], quote=True)
                if src['parser'] == 'osym_list':
                    day = my = ''
                    if d['date']:
                        dd, mm, yy = _tr_date(d['date']).split()
                        day = f'<span class="duyuru-list-day">{dd}</span><span class="duyuru-list-my">{mm} {yy}</span>'
                    rows.append(f'<a class="duyuru-list-item" title="{title}" href="{d["url"]}">{day}{my}</a>')
                else:
                    cell = ''
                    if d['date']:
                        y, m, dd = d['date'].split('-')
                        cell = f'<td class="date">{dd}.{m}.{y}</td>'
                    rows.append(f'<table><tr data-id="1"><td><a title="{title}" href="{d["url"]}">{title}</a></td>{cell}</tr></table>')
            if sid in broken:
                self.pages[src['url']] = core.FetchError('HTTP 503')
            else:
                self.pages[src['url']] = (('<html><body>' + ''.join(rows) + '</body></html>').encode(), 'text/html')
        for d in docs:
            links = ''.join(f'<a href="{d["url"].rsplit("/", 1)[0]}/{n}" title="{html.escape(t)}">{html.escape(t)}</a>'
                            for n, t, _ in d['attachments'])
            stamp = f'<span class="sayfa_tarih_bilgisi">{_tr_date(d["date"])}</span>' if d['date'] else ''
            body = ''.join(f'<p>{html.escape(p)}</p>' for p in d['text'].split('\n'))
            page = (f'<html><body><main><h1>{html.escape(d["title"])}</h1>{stamp}'
                    f'<div class="pages_content">{body}{links}</div></main></body></html>')
            self.pages[d['url']] = (page.encode(), 'text/html')
            for name, _, payload in d['attachments']:
                u = f'{d["url"].rsplit("/", 1)[0]}/{name}'
                if isinstance(payload, Exception):
                    self.pages[u] = payload
                elif payload.startswith(b'%PDF'):
                    self.pages[u] = (payload, 'application/pdf')
                else:
                    self.pages[u] = (payload, 'text/html')

    def __call__(self, url):
        self.calls.append(url)
        v = self.pages.get(url)
        if v is None:
            raise core.FetchError('HTTP 404')
        if isinstance(v, Exception):
            raise v
        return {'url': url, 'content': v[0], 'content_type': v[1]}


class Sandbox:
    """Geçici veri dizini + sahte bildirim kutusu."""

    def __init__(self, registry=True, baseline=True):
        self.dir = Path(tempfile.mkdtemp(prefix='eberadar-qa-'))
        if registry:
            shutil.copy(ROOT / 'data/future_hospitals.json', self.dir / 'future_hospitals.json')
        self.sent = []
        if baseline:
            self.run(World())

    def close(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def notifier(self, message):
        self.sent.append(message)
        return True

    def run(self, world, now=NOW, **kw):
        kw.setdefault('notify', True)
        kw.setdefault('notifier', self.notifier)
        return core.run(self.dir, fetcher=world, now=now, **kw)

    def read(self, name):
        return json.loads((self.dir / name).read_text(encoding='utf-8'))

    def records(self):
        feed, arch = self.read('radar_feed.json'), self.read('official_archive.json')
        return feed['items'] + arch['records'] + arch['rejected_records']

    def record(self, d):
        hits = [r for r in self.records() if d['url'] in r['urls']]
        if len(hits) != 1:
            raise AssertionError(f'{d["title"]}: URL için {len(hits)} kayıt (1 bekleniyordu)')
        return hits[0]
