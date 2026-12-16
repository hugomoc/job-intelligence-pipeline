"""Small Playwright lifecycle wrapper for dynamic job pages.

Resolvers use this instead of creating browsers directly so headed/headless mode
and browser cleanup are controlled consistently from environment variables.
"""

from __future__ import annotations

import logging
import os
from types import TracebackType

from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    Playwright,
    async_playwright,
)


def env_flag(name: str, default: bool) -> bool:
    value = os.getenv(name)

    if value is None:
        return default

    return value.strip().casefold() in {
        "1",
        "true",
        "yes",
        "on",
    }


class PlaywrightClient:
    def __init__(
        self,
        headless: bool | None = None,
        timeout_ms: int = 30_000,
    ) -> None:
        self.headless = (
            env_flag("PLAYWRIGHT_HEADLESS", True)
            if headless is None
            else headless
        )
        self.timeout_ms = timeout_ms
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self.blocked_document_url: str | None = None
        self.blocked_document_kind: str | None = None   # protection kind of the original URL

    async def __aenter__(self) -> PlaywrightClient:
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.close(error=exc)

    async def start(self) -> None:
        try:
            await self._start()
        except BaseException as error:
            # A failed or cancelled start must not leave the Playwright driver
            # or an unguarded browser running; the original error is re-raised.
            await self.close(error=error)
            raise

    async def _start(self) -> None:
        from src.enrichment.retrieval_policy import blocked_destination, classify_blocked_destination

        self._playwright = await async_playwright().start()
        self._browser = await self._playwright.chromium.launch(
            headless=self.headless,
        )
        await self._protect_redirects()
        self._context = await self._browser.new_context(
            service_workers="block",
            viewport={
                "width": 1440,
                "height": 1000,
            },
            user_agent=(
                "Mozilla/5.0 "
                "(Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 "
                "(KHTML, like Gecko) "
                "Chrome/124.0 Safari/537.36"
            ),
        )
        self._context.set_default_timeout(self.timeout_ms)
        # Context routing also catches the first request in frames and popups.
        async def block(route, request):
            if request.resource_type == "document":
                found = classify_blocked_destination(request.url)
                self.blocked_document_url, self.blocked_document_kind = found or (None, None)
            await route.abort()

        await self._context.route(lambda url: blocked_destination(url) is not None, block)

    async def new_page(self) -> Page:
        if self._context is None:
            raise RuntimeError("PlaywrightClient has not been started.")

        page = await self._context.new_page()
        page.set_default_timeout(self.timeout_ms)

        return page

    async def _protect_redirects(self) -> None:
        from src.enrichment.retrieval_policy import classify_blocked_destination

        # Playwright route handlers alone cover only the first hop of an HTTP
        # redirect. Pause at Chromium's request stage before each destination.
        # A browser-level session is armed before any page exists, so popups
        # and frames are covered from their first request.
        session = await self._browser.new_browser_cdp_session()

        async def before_request(event):
            params = {"requestId": event["requestId"]}
            found = classify_blocked_destination(event["request"]["url"])
            if found:
                if event.get("resourceType") == "Document":
                    self.blocked_document_url, self.blocked_document_kind = found
                await session.send("Fetch.failRequest", dict(params, errorReason="BlockedByClient"))
            else:
                await session.send("Fetch.continueRequest", params)

        session.on("Fetch.requestPaused", before_request)
        await session.send("Fetch.enable", {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]})

    async def close(self, error: BaseException | None = None) -> None:
        """Attempt every cleanup step even if an earlier one fails.

        Cleanup failures are attached to an existing ``error`` as notes and
        logged; otherwise they are raised after all steps have been attempted.
        """
        failures = []
        for name, release in (("_context", "close"), ("_browser", "close"), ("_playwright", "stop")):
            resource = getattr(self, name)
            setattr(self, name, None)
            if resource is None:
                continue
            try:
                await getattr(resource, release)()
            except Exception as failure:  # cancellation still propagates
                failures.append(failure)
        if failures and error is not None:
            for failure in failures:
                note = f"PlaywrightClient cleanup also failed: {failure!r}"
                error.add_note(note)
                logging.getLogger(__name__).warning(note)
        elif len(failures) == 1:
            raise failures[0]
        elif failures:
            raise ExceptionGroup("PlaywrightClient cleanup failed", failures)
