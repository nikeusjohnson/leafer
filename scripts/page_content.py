"""Fingerprint public page content, ignoring presentation and refresh clocks."""
import hashlib
import re
from html.parser import HTMLParser


class Content(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = 0
        self.noindex = False

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        if tag in ('style', 'script', 'svg', 'noscript', 'template'):
            self.hidden += 1
        if self.hidden:
            return
        if tag == 'meta':
            name = (attr.get('name') or '').lower()
            value = attr.get('content') or ''
            if name in ('robots', 'bingbot') and re.search(r'\b(noindex|none)\b', value, re.I):
                self.noindex = True
            if name == 'description':
                self.parts.append(value)
        if tag == 'img' and attr.get('alt'):
            self.parts.append(attr['alt'])
        if tag == 'a' and attr.get('href'):
            self.parts.append(attr['href'].split('?')[0])
        for key in ('data-code', 'data-price', 'data-discount-code'):
            if attr.get(key):
                self.parts.append(attr[key])

    def handle_endtag(self, tag):
        if tag in ('style', 'script', 'svg', 'noscript', 'template'):
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, text):
        if not self.hidden:
            self.parts.append(text)


def fingerprint(html):
    parser = Content()
    parser.feed(html)
    parser.close()
    text = ' '.join(' '.join(parser.parts).split())
    if parser.noindex or not text:
        return None
    if 'Vercel Security Checkpoint' in text or 'Just a moment...' in text:
        raise ValueError('Challenge page')
    text = re.sub(r'\b\d{4}-\d\d-\d\dT\d\d:\d\d:[\d.]+Z', '<timestamp>', text)
    text = re.sub(r'\b\d{1,2}:\d\d(?::\d\d)?\b', '<clock>', text)
    text = re.sub(r'\b(?:checked|retrieved|updated|refreshed|snapshot|price dates|as of|last refresh)'
                  r'(?: (?:on|at|by Mango Market))?[: ]+(?:\d{4}-\d\d-\d\d|\d{1,2} [A-Za-z]+ \d{4})',
                  '<check date>', text, flags=re.I)
    return hashlib.sha256(text.encode()).hexdigest()
