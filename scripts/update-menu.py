#!/usr/bin/env python3
"""Download and validate the education center's weekly menu PDFs."""
import datetime as dt
import hashlib
import html
import io
import json
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo
from pypdf import PdfReader
from pypdf.errors import PdfReadError

ROOT = Path(__file__).resolve().parent.parent / 'dist'
BOARD = 'https://www.mma.go.kr/educenter/board/boardList.do?mc=mma0001927&gesipan_id=230'
ORIGIN = 'https://www.mma.go.kr'
DATE = re.compile(r'(20\d\d)\s*[.\-/]\s*(\d{1,2})\s*[.\-/]\s*(\d{1,2})\s*\.?\s*[~～-]\s*(?:(20\d\d)\s*[.\-/]\s*)?(\d{1,2})\s*[.\-/]\s*(\d{1,2})')
ALLERGENS = {'난류','우유','메밀','땅콩','대두','밀','고등어','게','새우','돼지고기','복숭아','토마토','아황산류','호두','닭고기','쇠고기','소고기','오징어','조개류','잣'}

class MenuValidationError(ValueError):
    """The source cannot supply a verified menu for this week."""


def official_post(url):
    parts = urllib.parse.urlsplit(url)
    query = urllib.parse.parse_qs(parts.query)
    return (parts.scheme == 'https' and parts.netloc == 'www.mma.go.kr'
            and parts.path == '/educenter/board/boardView.do'
            and query.get('gesipan_id') == ['230']
            and len(query.get('gsgeul_no', [])) == 1
            and re.fullmatch(r'[0-9]+', query['gsgeul_no'][0]))


def fetch(url):
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 weekly-menu/1.0'})
    with urllib.request.urlopen(req, timeout=40) as response:
        return response.read()

def posts(markup):
    for href, title in re.findall(r'<a\s+href="([^"]*boardView\.do\?[^"]+)"[^>]*>(.*?)</a>', markup, re.S):
        title = re.sub(r'<[^>]+>', '', html.unescape(title)).strip()
        match = DATE.search(title)
        if '식단표' not in title or not match:
            continue
        y, m, d, ey, em, ed = match.groups()
        start = dt.date(int(y), int(m), int(d))
        endyear = int(ey) if ey else int(y) + (int(em) < int(m))
        end = dt.date(endyear, int(em), int(ed))
        if start <= end and (end - start).days <= 6:
            yield start, end, urllib.parse.urljoin(BOARD, html.unescape(href))

def parse_pdf(blob, start, end):
    if not blob.startswith(b'%PDF-'):
        raise MenuValidationError('Attachment is not a PDF')
    reader = PdfReader(io.BytesIO(blob))
    days = []
    for page in reader.pages[1:]:
        text = page.extract_text()
        heading = re.search(r'(\d{1,2})\s*/\s*(\d{1,2})\s*\(([월화수목금])\).*?알레르기', text)
        if not heading:
            continue
        month, day = map(int, heading.group(1, 2))
        candidates = [start + dt.timedelta(days=n) for n in range((end-start).days+1)]
        date = next((d for d in candidates if (d.month,d.day)==(month,day)), None)
        if not date or date.weekday() >= 5 or '월화수목금'[date.weekday()] != heading.group(3):
            raise MenuValidationError('PDF date does not match post')
        sections = {k: [] for k in ('조식','중식A','중식B','석식A','석식B')}
        section = None
        if '구분 메뉴' not in text or '알레르기 유발물질이 포함' not in text:
            raise MenuValidationError('Missing PDF table boundary')
        body = text.split('구분 메뉴', 1)[-1].split('알레르기 유발물질이 포함', 1)[0]
        lines = body.splitlines()
        for i, line in enumerate(lines):
            line = line.strip()
            if not line or line == '알레르기': continue
            found = re.match(r'^(조식|중식\s*[AB]|석식\s*[AB])\s*', line)
            if found:
                section = found.group(1).replace(' ', '')
                line = line[found.end():].strip()
            if not section:
                raise MenuValidationError(f'Missing PDF meal section: {line}')
            if not line: continue
            # Some PDFs emit detached '우' glyphs immediately before the footer.
            # They are extraction artifacts, not dishes or allergen labels.
            if re.fullmatch(r'우+', line):
                continue
            parts = re.split(r'\s+', line, maxsplit=1)
            name = parts[0]
            allergy = parts[1].strip() if len(parts)>1 else ''
            if not allergy and re.fullmatch(r'([가-힣])\1{3,}', name):
                raise MenuValidationError(f'Suspicious repeated PDF glyphs: {line}')
            labels = [label.strip() for label in allergy.split(',')]
            if labels[-1] == '조개류(':
                # Only accept the observed truncation between two distinct dish rows.
                following = lines[i + 1].strip().split(maxsplit=1) if i + 1 < len(lines) else []
                named_dish = r'(?=[^ ]*[가-힣])[가-힣0-9&/]+'
                clear_next = following == ['15곡잡곡밥/쌀밥'] or (
                    len(following) == 2 and re.fullmatch(named_dish, following[0])
                    and following[0] not in ALLERGENS
                    and all(x.strip() in ALLERGENS for x in following[1].split(','))
                )
                if (not clear_next or not re.fullmatch(named_dish, name)
                        or name in ALLERGENS or len(labels) < 2
                        or not all(x in ALLERGENS for x in labels[:-1])):
                    raise MenuValidationError(f'Ambiguous incomplete PDF row: {line}')
                item = {'name': name, 'allergy': None, 'allergyStatus': 'incomplete',
                        'section': section}
            else:
                if allergy and not all(x in ALLERGENS for x in labels):
                    raise MenuValidationError(f'Unrecognized PDF row: {line}')
                item = {'name': name, 'allergy': allergy}
            sections[section].append(item)
        meals=[]
        for n in ('조식','중식','석식'):
            keys = [n] if n == '조식' else [n+'A',n+'B']
            limit = 5 if n == '조식' else 6
            corners = [{'label':'한식 메뉴' if n=='조식' else key[-1]+' 코너', 'items':[x for x in sections[key][:limit] if x['name'] != '-']} for key in keys if any(x['name'] != '-' for x in sections[key][:limit])]
            extra = [x for key in keys for x in sections[key][limit:] if x['name'] != '-' and not x['name'].startswith(('건강음료/', '그린샐러드&'))]
            meals.append({'corners':corners,'extra':extra,'allergy':[x for x in sum((sections[k] for k in keys),[]) if x['name'] != '-']})
        days.append({'day':heading.group(3),'date':date.isoformat(),'meals':meals})
    expected = [start+dt.timedelta(days=n) for n in range((end-start).days+1) if (start+dt.timedelta(days=n)).weekday()<5]
    if [d['date'] for d in days] != [d.isoformat() for d in expected] or not any(m['corners'] for d in days for m in d['meals']):
        raise MenuValidationError('PDF pages are incomplete or out of order')
    return days

def main():
    now = dt.datetime.now(ZoneInfo('Asia/Seoul')).date()
    monday = now - dt.timedelta(days=now.weekday())
    allowed = {monday, monday+dt.timedelta(days=7)}
    index_path = ROOT/'weeks.json'
    index = json.loads(index_path.read_text())
    previous = [w for w in index['weeks'] if w['start'] < monday.isoformat() and 'days' in w]
    index['weeks'] = [w for w in index['weeks'] if w['start'] >= monday.isoformat()]
    pending_pdfs = {}
    seen = set()
    for start, end, url in posts(fetch(BOARD).decode('utf-8')):
        week = start-dt.timedelta(days=start.weekday())
        # The board lists newest posts first, including corrected reposts.
        if week not in allowed or week in seen: continue
        if not official_post(url):
            raise ValueError('Unexpected education center post URL')
        seen.add(week)
        detail = fetch(url).decode('utf-8')
        match = re.search(r'href="([^"]*boardFileDown\.do\?[^"]+)"[^>]*>\s*<img[^>]+(?:pdf|PDF)', detail, re.S)
        entry = {'start': week.isoformat(), 'end': end.isoformat(), 'source': url}
        try:
            if not match:
                raise MenuValidationError('No PDF attachment')
            blob = fetch(urllib.parse.urljoin(ORIGIN, html.unescape(match.group(1))))
            days = parse_pdf(blob, start, end)
        except (MenuValidationError, PdfReadError) as exc:
            entry['status'] = 'withheld'
            message = str(exc).replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A')
            print(f'::warning title=Menu withheld::{week}: {message}')
        else:
            file = f'assets/menu-{week.isoformat()}.pdf'
            entry.update(days=days, sha256=hashlib.sha256(blob).hexdigest())
            incomplete = sum(item.get('allergyStatus') == 'incomplete'
                             for day in days for meal in day['meals'] for item in meal['allergy'])
            if incomplete:
                entry['status'] = 'partial'
                print(f'::warning title=Menu partial::{week}: {incomplete} incomplete allergy labels')
            else:
                entry['pdf'] = file
                pending_pdfs[file] = blob
        index['weeks'] = [w for w in index['weeks'] if w['start']!=entry['start']] + [entry]
    if not seen: raise ValueError('No current or upcoming week found on the board')
    if previous and all(w.get('status') == 'withheld' for w in index['weeks']):
        index['weeks'].append(max(previous, key=lambda w: w['start']))
    index['weeks'].sort(key=lambda w:w['start'])
    # Validate every selected post before replacing any cached attachment.
    for file, blob in pending_pdfs.items():
        (ROOT/file).write_bytes(blob)
    index_path.write_text(json.dumps(index,ensure_ascii=False,indent=2)+'\n')
    # Keep any previously validated PDF for a held week, without linking it.
    referenced = {w.get('pdf', f"assets/menu-{w['start']}.pdf") for w in index['weeks']}
    for path in (ROOT/'assets').glob('menu-*.pdf'):
        if str(path.relative_to(ROOT)) not in referenced: path.unlink()

if __name__ == '__main__':
    try: main()
    except Exception as exc:
        print(f'Menu update failed: {exc}', file=sys.stderr)
        sys.exit(1)
