"""Bounded first-party website discovery. No enrichment provider or guessed handles."""
import ipaddress
import re
import socket
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import requests
from django.db import close_old_connections

AGENT = 'WVVYReachSocialFinder/1.0'


class Links(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.links = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            self.links.extend(v for k, v in attrs if k == 'href' and v)


def public_url(url):
    parsed = urlsplit(url)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password or parsed.port not in (None, 80, 443):
        raise ValueError('Unsupported website address.')
    addresses = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == 'https' else 80), type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global for a in addresses):
        raise ValueError('Website must use a public internet address.')
    return url


def fetch(url):
    for _ in range(4):
        public_url(url)
        with requests.get(url, headers={'User-Agent': AGENT}, timeout=(4, 8), allow_redirects=False, stream=True) as response:
            if response.is_redirect:
                url = urljoin(url, response.headers['Location'])
                continue
            response.raise_for_status()
            if 'text/' not in response.headers.get('Content-Type', ''):
                raise ValueError('Website did not return a text page.')
            data = bytearray()
            for chunk in response.iter_content(16384):
                data.extend(chunk)
                if len(data) > 1000000:
                    raise ValueError('Website page is too large.')
            return url, data.decode(response.encoding or 'utf-8', errors='replace')
    raise ValueError('Too many website redirects.')


def social_url(url, person=False):
    p = urlsplit(url)
    host = (p.hostname or '').lower().removeprefix('www.')
    parts = [x for x in p.path.split('/') if x]
    if p.scheme not in ('http', 'https') or p.username or p.password or p.port or not parts:
        return None
    network = {'linkedin.com': 'linkedin', 'instagram.com': 'instagram', 'facebook.com': 'facebook', 'm.facebook.com': 'facebook'}.get(host)
    if not network:
        return None
    if network == 'linkedin':
        if len(parts) != 2 or parts[0] != ('in' if person else 'company'):
            return None
    elif parts[0].lower() in {'share', 'sharer', 'sharer.php', 'dialog', 'login', 'intent', 'p', 'reel', 'reels', 'stories', 'watch', 'groups', 'events', 'hashtag', 'explore', 'accounts', 'help', 'privacy', 'plugins'} or len(parts) != 1:
        return None
    return network, urlunsplit(('https', host, '/' + '/'.join(parts), '', ''))


def discover(target):
    website = target['website'].strip()
    if not website:
        return [], 'No company website is available. Add one and try again.'
    if '://' not in website:
        website = 'https://' + website
    root = urlsplit(website)
    robots = RobotFileParser()
    try:
        _, text = fetch(urlunsplit((root.scheme, root.netloc, '/robots.txt', '', '')))
        robots.parse(text.splitlines())
    except requests.HTTPError as error:
        if error.response.status_code != 404:
            return [], 'Could not check website crawling permissions.'
        robots.parse([])
    except (requests.RequestException, ValueError, OSError):
        return [], 'Could not check website crawling permissions.'
    queue, visited, found = [website], set(), {}
    person = target['kind'] == 'contact'
    while queue and len(visited) < 6:
        url = queue.pop(0)
        if url in visited or not robots.can_fetch(AGENT, url):
            continue
        visited.add(url)
        try:
            final, html = fetch(url)
        except (requests.RequestException, ValueError, OSError):
            continue
        if urlsplit(final).hostname not in {root.hostname, 'www.' + root.hostname.removeprefix('www.'), root.hostname.removeprefix('www.')} or not robots.can_fetch(AGENT, final):
            continue
        links = Links(html).links
        # Personal links are only considered on a dedicated, name-matching staff page.
        slug = re.sub(r'[^a-z0-9]', '', urlsplit(final).path.lower())
        name_parts = re.findall(r'[a-z0-9]+', target['name'].lower())
        eligible = not person or (len(name_parts) >= 2 and all(n in slug for n in name_parts))
        for href in links:
            link = urljoin(final, href)
            match = social_url(link, person)
            if match and eligible and (not person or match[0] == 'linkedin' or all(n in re.sub(r'[^a-z0-9]', '', urlsplit(match[1]).path.lower()) for n in name_parts)):
                network, canonical = match
                found[(network, canonical)] = {'network': network, 'url': canonical, 'source': final, 'saved': False}
            p = urlsplit(link)
            if p.hostname == urlsplit(final).hostname and p.scheme in ('http', 'https') and not p.query and not p.fragment and re.search(r'about|team|people|staff|leadership|contact', p.path, re.I):
                if link not in visited and link not in queue and len(queue) < 30:
                    queue.append(link)
    return list(found.values()), '' if found else 'No matching public profile links found on accessible website pages.'


def run_scan(pk):
    from crm.models import SocialScan
    close_old_connections()
    try:
        scan = SocialScan.objects.get(pk=pk)
        scan.status = 'running'
        scan.save(update_fields=['status'])
        for target in scan.targets:
            try:
                candidates, note = discover(target)
            except Exception:
                candidates, note = [], 'Website could not be scanned.'
            scan.results.append({'target': target, 'candidates': candidates, 'note': note})
            scan.save(update_fields=['results'])
        scan.status = 'complete'
        scan.save(update_fields=['status'])
    except Exception:
        SocialScan.objects.filter(pk=pk).update(status='failed', error='Scan interrupted. Please start a new scan.')
    finally:
        close_old_connections()
