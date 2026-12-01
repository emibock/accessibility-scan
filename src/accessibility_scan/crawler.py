"""Page discovery via crawling"""

import asyncio
from typing import Callable, Dict, List, Optional, Set
from urllib.parse import urljoin, urlparse
from playwright.async_api import async_playwright, Page


class Crawler:
    """Discover pages by following links"""

    def __init__(self, config: Dict):
        self.config = config
        self.max_pages = config.get("max_pages", 50)
        self.start_url = config["start_url"]
        self.base_domain = urlparse(self.start_url).netloc
        self.visited: Set[str] = set()
        self.discovered: Set[str] = set()
        self.to_visit: List[str] = []
        self.verbose = config.get("verbose", False)

    async def crawl(self, progress_callback: Optional[Callable[[int], None]] = None) -> List[str]:
        """Crawl and discover pages with optional progress callback"""
        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=self.config.get("headless", True)
            )

            context = await browser.new_context()
            page = await context.new_page()

            # Auth if needed
            auth = self.config.get("authentication")

            # DEBUG: Write to file
            with open('/tmp/crawler-debug.log', 'w') as f:
                f.write(f"Auth config present: {bool(auth)}\n")
                if auth:
                    f.write(f"Login URL: {auth.get('login_url')}\n")
                    f.write(f"Has username: {bool(auth.get('username'))}\n")
                    f.write(f"Has password: {bool(auth.get('password'))}\n")

            if auth:
                await self._authenticate(page, auth)
                # After auth, use current URL as start (handles redirects like /login → /overview)
                current_url = page.url

                # DEBUG: Write post-auth state
                with open('/tmp/crawler-debug.log', 'a') as f:
                    f.write(f"\nAfter auth:\n")
                    f.write(f"  Current URL: {current_url}\n")
                    f.write(f"  Original start_url: {self.start_url}\n")
                    f.write(f"  Will start crawling from: {current_url}\n")

                self.to_visit = [current_url]
                # Update base domain in case of redirect
                self.base_domain = urlparse(current_url).netloc
            else:
                # No auth, start from configured start_url
                self.to_visit = [self.start_url]

            while self.to_visit and len(self.visited) < self.max_pages:
                url = self.to_visit.pop(0)

                if url in self.visited:
                    continue

                if self.verbose:
                    print(f"Crawling: {url}")

                await self._crawl_page(page, url)

                # Report discovered count
                if progress_callback:
                    progress_callback(len(self.discovered))

            await browser.close()

            if self.verbose:
                print(f"\nCrawl complete: {len(self.discovered)} pages discovered")

            return list(self.discovered)[:self.max_pages]

    async def _crawl_page(self, page: Page, url: str):
        """Crawl single page and extract links"""
        if url in self.visited:
            return

        self.visited.add(url)
        self.discovered.add(url)

        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)

            # Use configured settle delay for SPAs (React, Vue, Angular, AAP, etc.)
            settle_ms = self.config.get("settle_ms", 1000)
            await page.wait_for_timeout(settle_ms)
        except Exception as e:
            if self.verbose:
                print(f"  Error loading {url}: {e}")
            return

        # Extract links
        try:
            links = await page.evaluate("""() => {
                return Array.from(document.querySelectorAll('a[href]'))
                    .map(a => a.href)
                    .filter(href => href && href.startsWith('http'));
            }""")

            # DEBUG: Write crawl progress
            with open('/tmp/crawler-debug.log', 'a') as f:
                f.write(f"\nCrawling: {url}\n")
                f.write(f"  Found {len(links)} links\n")
                if len(links) > 0:
                    f.write(f"  First 5: {links[:5]}\n")

            if self.verbose:
                print(f"  Found {len(links)} links")

        except Exception as e:
            if self.verbose:
                print(f"  Error extracting links: {e}")
            return

        # Add same-domain links to queue
        new_links = 0
        for link in links:
            if len(self.visited) + len(self.to_visit) >= self.max_pages:
                break

            parsed = urlparse(link)
            if parsed.netloc == self.base_domain:
                # Normalize URL, preserving hash fragments for SPAs (React Router, Angular, etc.)
                # Many SPAs use hash-based routing: /#/jobs, /#/templates, etc.
                normalized = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"

                # Preserve hash fragment if present (critical for SPAs like AAP)
                if parsed.fragment:
                    normalized += f"#{parsed.fragment}"

                normalized = normalized.rstrip('/')

                if normalized and normalized not in self.visited and normalized not in self.to_visit:
                    self.to_visit.append(normalized)
                    new_links += 1

        # DEBUG: Write queue update
        with open('/tmp/crawler-debug.log', 'a') as f:
            f.write(f"  Added {new_links} new links to queue\n")
            f.write(f"  Queue size: {len(self.to_visit)}\n")
            f.write(f"  Visited: {len(self.visited)}\n")

        if self.verbose and new_links > 0:
            print(f"  Added {new_links} new links to queue")

    async def _authenticate(self, page: Page, auth: Dict):
        """Handle authentication

        Supports both credential-based and click-only authentication:
        - Traditional: username + password + submit button
        - SSO/Guest: just click a button (no credentials)
        """
        login_url = auth.get("login_url")
        username = auth.get("username")
        password = auth.get("password")
        submit_sel = auth.get("submit_selector")

        # Skip auth if no login URL
        if not login_url:
            return

        # Must have either credentials OR a submit selector to click
        has_credentials = username and password
        has_submit = submit_sel is not None

        if not has_credentials and not has_submit:
            return

        await page.goto(login_url)

        # Fill credentials only if provided (supports click-only auth)
        if has_credentials:
            username_sel = auth.get("username_selector") or "input[name='username']"
            password_sel = auth.get("password_selector") or "input[name='password']"

            await page.fill(username_sel, username)
            await page.fill(password_sel, password)

        # Click submit if selector provided (required for both credential and click-only)
        if has_submit:
            # Use provided submit selector or default
            submit_selector = submit_sel or "button[type='submit']"

            # Store current URL to detect redirect
            current_url = page.url

            await page.click(submit_selector)

            # Wait for success indicator OR URL change
            success = auth.get("success_indicator")
            if success:
                # Wait for specific element
                await page.wait_for_selector(success, timeout=10000)
            else:
                # No success indicator - wait for URL to change (redirect after login)
                try:
                    await page.wait_for_url(lambda url: url != current_url, timeout=10000)
                except Exception:
                    # URL didn't change, wait a bit anyway for page to settle
                    await page.wait_for_timeout(2000)
