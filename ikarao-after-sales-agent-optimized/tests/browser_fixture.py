"""Shared browser lifecycle for synthetic, offline workbench checks."""
from contextlib import contextmanager, suppress
from pathlib import Path
import sys

from playwright.sync_api import Error, sync_playwright


@contextmanager
def synthetic_page(out: Path, **options):
    """Use the installed Mac Chrome locally or Playwright's Chromium in CI."""
    with sync_playwright() as playwright:
        local_chrome = Path('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')
        launch_opts = {'channel': 'chrome'} if sys.platform == 'darwin' and local_chrome.is_file() else {}
        browser = playwright.chromium.launch(**launch_opts)
        context = browser.new_context(service_workers='block', **options)
        page = context.new_page()
        context.tracing.start(screenshots=True, snapshots=True)
        try:
            yield page
        except Exception:
            # Never replace the original assertion with a screenshot error.
            with suppress(Error):
                page.screenshot(path=out / 'failure.png', timeout=3000)
            with suppress(Error):
                context.tracing.stop(path=out / 'trace.zip')
            raise
        else:
            # Finish the trace before Chrome detaches, including long successful runs.
            context.tracing.stop()
        finally:
            context.close()
            browser.close()


def open_reply_options(page):
    """Open the production reply menu before interacting with one of its controls."""
    if not page.locator('#reply-options').evaluate('node => node.open'):
        page.locator('#options-toggle').click()
