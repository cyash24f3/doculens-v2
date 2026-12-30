"""Exercise the public sample with no live backend, including an edge 429."""

import json
import sys
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


def main():
    url = sys.argv[1] if len(sys.argv) > 1 else "https://sample.test/doculens-v2/"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 390, "height": 844})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        if len(sys.argv) == 1:
            page.route(
                url + "**",
                lambda r: r.fulfill(
                    path=Path("outputs/pages") / (r.request.url.removeprefix(url) or "index.html")
                ),
            )
        page.route(
            "https://yash-doculens-v2.onrender.com/**",
            lambda r: r.fulfill(status=429, body="Too many requests"),
        )
        page.goto(url, timeout=90000)
        expect(page.locator("#doc-count")).to_have_text("20 documents", timeout=20000)
        for i, status in enumerate(["ANSWERED", "INSUFFICIENT EVIDENCE", "CONFLICTING EVIDENCE"]):
            page.locator("[data-question]").nth(i).click()
            page.locator("#ask-button").click()
            expect(page.locator("#answer-region")).to_contain_text("SAVED GEMINI ANSWER")
            expect(page.locator("#answer-region")).to_contain_text(status)
            if i == 0:
                page.locator("#answer-region .citation-button").first.click()
                expect(page.locator("#source-passage")).to_contain_text("30 calendar days")
                page.locator('[data-close="source-dialog"]').click()
        page.locator("#question").fill("Beacon E17 troubleshooting")
        page.locator("#ask-button").click()
        expect(page.locator("#answer-region")).to_contain_text("MAC filtering")
        page.locator("#search-button").click()
        expect(page.locator("#answer-region")).to_contain_text("Browser keyword search")
        page.locator("#scope-open").click()
        page.locator("#scope-list input").first.check()
        page.locator("#scope-open").click()
        page.locator("[data-question]").nth(2).click()
        page.locator("#ask-button").click()
        expect(page.locator("#answer-region")).to_contain_text("Source passages")
        expect(page.locator("#answer-region")).not_to_contain_text("Harbor H10")
        page.locator('nav [data-view="benchmarks"]').click()
        expect(page.locator("#answer-results")).to_contain_text("of 80")
        page.locator("#answer-study summary").click()
        expect(page.locator("#answer-types tr")).to_have_count(8)
        for width in [320, 390, 1280]:
            page.set_viewport_size({"width": width, "height": 860})
            assert page.evaluate("document.documentElement.scrollWidth<=window.innerWidth")
        # A live answer has an empty passages array alongside its citations.
        page.unroute("https://yash-doculens-v2.onrender.com/**")
        example = next(
            iter(json.loads(Path("docs/evidence/gemini/examples.json").read_text()).values())
        )

        def serve(route):
            response = (
                {"documents": []}
                if route.request.method == "GET"
                else {**example, "passages": [], "method": "adaptive", "timings": {"total_ms": 100}}
            )
            route.fulfill(json=response, headers={"Access-Control-Allow-Origin": "*"})

        page.route("https://yash-doculens-v2.onrender.com/**", serve)
        page.reload()
        expect(page.locator("#doc-count")).to_have_text("20 documents")
        page.locator("[data-question]").first.click()
        page.locator("#ask-button").click()
        expect(page.locator("#mode-pill")).to_have_text("Live service")
        page.locator("#answer-region .citation-button").first.click()
        expect(page.locator("#source-passage")).to_contain_text("30 calendar days")
        assert not errors, errors
        browser.close()
        print("Pages fallback, examples, citations, scope, keyword search and benchmarks passed")


if __name__ == "__main__":
    main()
