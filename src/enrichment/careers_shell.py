"""Read one employer-published careers link from a first-party app shell."""
import asyncio
import re
import time
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from src.enrichment.host_pauses import SPACING_SECONDS, guard_of

_GREENHOUSE_BOARD = re.compile(
    r"https://(?:job-)?boards(\.eu)?\.greenhouse\.io/([A-Za-z0-9_-]+)/?"
)
_MAX_ASSET_BYTES = 3 * 1024 * 1024
_RENDER_SECONDS = 4
_CAREERS_LABEL = re.compile(r"^\s*Careers\s*$", re.I)


def greenhouse_board_scope(url):
    match = _GREENHOUSE_BOARD.fullmatch(url or '')
    return match[2].casefold() if match and not match[1] else None


def published_shell_board(soup, root_url, pages):
    """Render only an empty app shell with exactly one same-origin entry module."""
    app = soup.select_one('body > #root, body > #app')
    modules = soup.select('script[type="module"][src]')
    if not app or app.find() or app.get_text(strip=True) or len(modules) != 1:
        return None
    try:
        module = urljoin(root_url, modules[0]['src'])
        origin = urlsplit(root_url).netloc
        if urlsplit(module).netloc != origin or not module.startswith('https://'):
            return None
        response = _javascript(pages, module)
        if response is None:
            return None
        return _render_board(str(soup), root_url, module, response, pages)
    except (ValueError, OSError):
        return None


def _javascript(pages, url, *, timeout=2):
    response = pages.get(url, timeout=timeout, follow_redirects=False)
    if (response is not None and len(response.content) <= _MAX_ASSET_BYTES
            and response.headers.get('content-type', '').split(';')[0].strip().lower()
            in {'application/javascript', 'text/javascript', 'application/ecmascript'}):
        return response.content
    return None


def _render_board(html, root_url, module, entry, pages):
    """Read a capped DOM snapshot from a private offline browser."""
    from playwright.async_api import Error

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        return None

    # The page's second script can wait for the one-second spacing between requests.
    spacing = SPACING_SECONDS if guard_of(pages.client) is not None else 0
    stop_at = float(min(time.monotonic() + _RENDER_SECONDS + spacing, pages.deadline or float('inf')))
    try:
        snapshot = asyncio.run(_render_shell(html, root_url, module, entry, pages, stop_at))
    except (Error, TimeoutError):
        return None
    if len(snapshot) > _MAX_ASSET_BYTES:
        return None
    targets = {
        anchor['href'].rstrip('/')
        for anchor in BeautifulSoup(snapshot, 'html.parser').select('a[href]')
        if _CAREERS_LABEL.fullmatch(anchor.get_text()) and _GREENHOUSE_BOARD.fullmatch(anchor['href'])
    }
    if len(targets) != 1:
        return None
    target = targets.pop()
    return target if greenhouse_board_scope(target) else None


async def _render_shell(html, root_url, module, entry, pages, stop_at):
    """Serve only the document, its entry script and one same-directory import."""
    from playwright.async_api import async_playwright

    module_dir = urljoin(module, '.')
    lazy = None

    async def serve(route):
        nonlocal lazy
        request = route.request
        url = request.url
        if request.method == 'GET' and request.resource_type == 'document' and url == root_url:
            await route.fulfill(body=html, content_type='text/html', headers={
                'content-security-policy': (
                    f"default-src 'none'; script-src https://{urlsplit(root_url).netloc}; "
                    "connect-src 'none'; form-action 'none'; base-uri 'none'"
                ),
            })
            return
        if request.method == 'GET' and request.resource_type == 'script':
            body = entry if url == module else None
            remaining = stop_at - time.monotonic()
            if (body is None and lazy is None and remaining > 0.5 and url.startswith(module_dir)
                    and re.fullmatch(r'[A-Za-z0-9_.-]+\.js', url[len(module_dir):])):
                # PublicPages counts the dependency and refuses redirects.
                lazy = url, _javascript(pages, url, timeout=min(2, remaining))
            if lazy is not None and url == lazy[0]:
                body = lazy[1]
            if body is not None:
                await route.fulfill(body=body, content_type='text/javascript')
                return
        await route.abort()

    # Cover startup, navigation, the DOM wait and serialization with the same
    # deadline. No custom JavaScript is evaluated to extract the links.
    async with asyncio.timeout(max(0, stop_at - time.monotonic())), async_playwright() as playwright:
        browser = await playwright.chromium.launch(args=[
            '--host-resolver-rules=MAP * ~NOTFOUND',
            '--force-webrtc-ip-handling-policy=disable_non_proxied_udp',
        ])
        context = await browser.new_context(offline=True, service_workers='block')
        await context.route('**/*', serve)
        await context.route_web_socket('**/*', lambda socket: socket.close())
        page = await context.new_page()
        await page.goto(root_url, wait_until='domcontentloaded')
        await page.locator('a[href*="boards.greenhouse.io/"], a[href*="boards.eu.greenhouse.io/"]').filter(
            has_text=_CAREERS_LABEL
        ).first.wait_for(state='attached')
        return await page.content()
