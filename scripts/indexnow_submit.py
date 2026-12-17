#!/usr/bin/env python3
"""Submit a verified site's public sitemap URLs to IndexNow. Python 3.10+, no dependencies."""
import argparse
from page_content import fingerprint
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urljoin, urlsplit

ENDPOINT = 'https://api.indexnow.org/indexnow'
MAX_BODY = 52_428_800


def origin_of(url):
    parts = urlsplit(url)
    if parts.scheme != 'https' or not parts.hostname or parts.username or parts.password or parts.port not in (None, 443):
        raise ValueError('Expected a public HTTPS URL without credentials: ' + url)
    return 'https://' + parts.netloc


def site_url(url, origin):
    if origin_of(url) != origin or urlsplit(url).fragment:
        raise ValueError('Sitemap URL does not belong to configured site: ' + url)
    return url


def parse_sitemap(xml):
    if re.search(r'<!DOCTYPE|<!ENTITY', xml, re.I):
        raise ValueError('DTD/entity declarations are not allowed')
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        raise ValueError('Invalid sitemap XML') from exc
    namespace = root.tag.rsplit('}', 1)[0] + '}' if root.tag.startswith('{') else ''
    kind = root.tag.removeprefix(namespace)
    if kind not in ('urlset', 'sitemapindex'):
        raise ValueError('Expected sitemap XML, received ' + kind)
    rows = []
    for entry in root.findall(namespace + ('url' if kind == 'urlset' else 'sitemap')):
        loc = entry.findtext(namespace + 'loc', '').strip()
        if not loc:
            raise ValueError('Sitemap entry is missing loc')
        rows.append((loc, entry.findtext(namespace + 'lastmod', '').strip()))
    return kind, rows


def collect_sitemap(origin, paths, get_text):
    pending = [site_url(urljoin(origin + '/', p), origin) for p in paths]
    visited, pages = set(), {}
    while pending:
        url = pending.pop()
        if url in visited:
            continue
        visited.add(url)
        if len(visited) > 500:
            raise ValueError('Too many nested sitemaps')
        kind, rows = parse_sitemap(get_text(url))
        for loc, modified in rows:
            site_url(loc, origin)
            if kind == 'sitemapindex':
                pending.append(loc)
            else:
                pages[loc] = modified
        if len(pages) > 500_000:
            raise ValueError('Too many sitemap URLs')
    return pages


def allowed_by_robots(text, url):
    groups, agents, rules = [], [], []
    for raw in text.splitlines() + ['User-agent: __end__']:
        line = raw.split('#', 1)[0].strip()
        if ':' not in line:
            continue
        key, value = (s.strip() for s in line.split(':', 1))
        key = key.lower()
        if key == 'user-agent':
            if rules:
                groups.append((agents, rules))
                agents, rules = [], []
            agents.append(value.lower())
        elif key in ('allow', 'disallow') and agents and value:
            rules.append((key, value))
    specific = [r for a, r in groups if 'bingbot' in a]
    selected = specific or [r for a, r in groups if '*' in a]
    parts = urlsplit(url)
    target = parts.path + ('?' + parts.query if parts.query else '')
    matches = []
    for group in selected:
        for key, value in group:
            anchored = value.endswith('$')
            pattern = value[:-1] if anchored else value
            regex = '^' + re.escape(pattern).replace(r'\*', '.*') + ('$' if anchored else '')
            if re.search(regex, target):
                matches.append((len(pattern.replace('*', '')), key == 'allow'))
    return max(matches)[1] if matches else True


def select_urls(current, previous, all_urls, status_of):
    # An empty sitemap may be a deliberate preview/holding mode, never mass deletion.
    if not current:
        return []
    # A cold or evicted cache is not evidence that every page changed.
    if not previous and not all_urls:
        return []
    changed = {u for u, date in current.items() if all_urls or u not in previous or previous[u] != date}
    for url in previous.keys() - current.keys():
        if status_of(url) in (404, 410):
            changed.add(url)
    return sorted(changed)


def valid_key(key, text):
    return bool(re.fullmatch(r'[a-zA-Z0-9-]{8,128}', key)) and text.strip() == key


def next_snapshot(current, previous, submitted):
    # Missing URLs remain pending until a confirmed deletion was accepted. A
    # transient error, robots change or delayed 404 must not erase that history.
    accepted = set(submitted)
    pending = {u: date for u, date in previous.items() if u not in current and u not in accepted}
    return {**pending, **current}


def retry_post(body, post, sleep=time.sleep):
    # The public file was verified locally, but IndexNow may briefly see an
    # older deployment. Retry propagation, throttling and transient API errors.
    for attempt in range(4):
        status = post(body)
        if status not in (403, 429) and not 500 <= status <= 599:
            return status
        if attempt < 3:
            delay = (10, 30, 60)[attempt]
            print(f'IndexNow HTTP {status}; retrying in {delay} seconds')
            sleep(delay)
    return status


def submit_batches(origin, key, urls, post):
    statuses = []
    for offset in range(0, len(urls), 10_000):
        batch = urls[offset:offset + 10_000]
        body = {'host': urlsplit(origin).netloc, 'key': key, 'keyLocation': origin + '/' + key + '.txt', 'urlList': batch}
        status = post(body)
        if status not in (200, 202):
            raise RuntimeError('IndexNow rejected submission: HTTP ' + str(status))
        statuses.append(status)
        print(f'IndexNow HTTP {status}: {len(batch)} URLs' + (' (key validation pending)' if status == 202 else ' (received)'))
    return statuses


def load_state(path, origin, key):
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        if data.get('origin') == origin and data.get('key') == key:
            urls = data.get('urls', {})
            if isinstance(urls, dict) and all(isinstance(v, str) for v in urls.values()):
                for url in urls:
                    site_url(url, origin)
                return urls
    except (OSError, ValueError, TypeError):
        pass
    return {}


def save_state(path, origin, key, urls):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps({'origin': origin, 'key': key, 'urls': urls}, ensure_ascii=False), encoding='utf-8')
    temp.replace(path)


class SiteRedirects(urllib.request.HTTPRedirectHandler):
    def __init__(self, origins):
        self.origins = set(origins)

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if origin_of(newurl) not in self.origins:
            raise ValueError('Redirect left the configured website: ' + newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', default='.indexnow.json')
    parser.add_argument('--state', default='.indexnow-state/state.json')
    parser.add_argument('--all', action='store_true', help='Submit all public sitemap URLs after deployment')
    parser.add_argument('--dry-run', action='store_true', help='Read public URLs without sending or changing state')
    args = parser.parse_args()
    config = json.loads(Path(args.config).read_text(encoding='utf-8'))
    origin, key = config['origin'].rstrip('/'), config['key']
    if origin_of(origin) != origin or not valid_key(key, key):
        raise ValueError('Invalid site origin or IndexNow key')
    origins = [origin] + config.get('redirectOrigins', [])
    for value in origins:
        if origin_of(value) != value:
            raise ValueError('Redirect origins must be HTTPS origins')
    opener = urllib.request.build_opener(SiteRedirects(origins))

    def read(url, method='GET'):
        if origin_of(url) not in origins:
            raise ValueError('Unexpected request host')
        req = urllib.request.Request(url, method=method, headers={'User-Agent': 'IndexNowSiteSubmit/1.0', 'Cache-Control': 'no-cache'})
        try:
            with opener.open(req, timeout=30) as response:
                raw = response.read(MAX_BODY + 1) if method != 'HEAD' else b''
                if len(raw) > MAX_BODY:
                    raise ValueError('Response exceeds sitemap size limit')
                if method == 'GET' and re.search(r'\b(noindex|none)\b', response.headers.get('X-Robots-Tag',''), re.I) and 'html' in response.headers.get('Content-Type',''):
                    return response.status, '<meta name="robots" content="noindex">', 'text/html'
                return response.status, raw.decode('utf-8-sig'), response.headers.get('Content-Type', '')
        except urllib.error.HTTPError as exc:
            return exc.code, '', ''

    def get_text(url):
        status, text, _ = read(url)
        if status != 200:
            raise RuntimeError(f'Cannot read {url}: HTTP {status}')
        return text

    status, robots, content_type = read(origin + '/robots.txt')
    if status == 404:
        robots = ''
    elif status != 200 or 'html' in content_type.lower():
        raise RuntimeError(f'Cannot verify robots.txt: HTTP {status}, {content_type}')
    pages = collect_sitemap(origin, config.get('sitemaps', ['/sitemap.xml']), get_text)
    current = {u: date for u, date in pages.items() if allowed_by_robots(robots, u)}
    print(f'{origin}: {len(current)} public sitemap URLs; {len(pages) - len(current)} blocked by robots.txt')
    if not current:
        print('No indexable sitemap URLs. Existing indexing restrictions preserved; nothing submitted.')
        return
    state_path = Path(args.state)
    previous = load_state(state_path, origin, key)

    def removed_status(url):
        if not allowed_by_robots(robots, url):
            return 403
        return read(url, 'HEAD')[0]

    # Publication timestamps are incomplete. Compare the visible content instead.
    def signature(url):
        status, html, media = read(url)
        if status != 200 or 'html' not in media.lower():
            raise RuntimeError(f'Cannot verify page {url}: {status}')
        return url, fingerprint(html)

    with ThreadPoolExecutor(3) as pool:
        hashes = dict(pool.map(signature, current))
    current = {url: 'content:' + value for url, value in hashes.items() if value}
    if not current:
        raise RuntimeError('No indexable pages in this snapshot')
    if previous and any(not value.startswith('content:') for value in previous.values()):
        previous = {}  # One-time migration from lastmod stamps, never a site-wide send.
    if not previous and not args.all:
        print('Initialising baseline without resubmitting the sitemap')
    urls = select_urls(current, previous, args.all, removed_status)
    print(f'{len(urls)} new, changed or confirmed removed URLs')
    if args.dry_run:
        print(json.dumps({'origin': origin, 'urlCount': len(urls), 'sample': urls[:10]}))
        return
    if not valid_key(key, get_text(origin + '/' + key + '.txt')):
        raise RuntimeError('Live IndexNow key does not match. Deploy the key file before submitting.')

    def post(body):
        request = urllib.request.Request(ENDPOINT, data=json.dumps(body).encode('utf-8'), headers={'Content-Type': 'application/json; charset=utf-8'}, method='POST')
        # Do not follow submission redirects to any other destination.
        api_opener = urllib.request.build_opener(SiteRedirects(['https://api.indexnow.org']))
        try:
            with api_opener.open(request, timeout=45) as response:
                return response.status
        except urllib.error.HTTPError as exc:
            return exc.code

    submit_batches(origin, key, urls, lambda body: retry_post(body, post))
    # A rejected/partial batch raises above and never advances the saved snapshot.
    save_state(state_path, origin, key, next_snapshot(current, previous, urls))
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as out:
            out.write(f'IndexNow received {len(urls)} URLs for {origin}. Receipt does not guarantee indexing.\n')


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print('IndexNow failed: ' + str(exc), file=sys.stderr)
        sys.exit(1)
