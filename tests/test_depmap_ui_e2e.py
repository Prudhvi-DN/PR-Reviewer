"""End-to-end: the Dependency map and Code graph pages in a real browser, against a small synthetic graph.

Needs Playwright (`pip install -e ".[e2e]"`) and Chrome or Playwright's Chromium; skipped otherwise. The AI is switched
off, so nothing leaves the machine.
"""
from __future__ import annotations

import json
import threading
import time
from http.server import ThreadingHTTPServer

import pytest

sync_api = pytest.importorskip("playwright.sync_api")

from pr_reviewer.config import Settings  # noqa: E402
from pr_reviewer.ui import server  # noqa: E402
from test_depmap_layers import _g  # noqa: E402

CATALOG = {"workflows": [
    {"id": "plan", "name": "Capacity plan", "summary": "Where plans are built.", "aliases": ["planning"],
     "match": {"names": ["PlanComponent", "PlanService", "PlanController", "PlanRepository", "App.Plan", "GetPlan"]}},
    {"id": "board", "name": "Planning board", "summary": "The board view of plans.", "aliases": ["board"],
     "match": {"names": ["BoardComponent"]}},
]}


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("ui")
    (tmp / "features.json").write_text(json.dumps(CATALOG))
    settings = Settings(_env_file=None, graph_path=str(tmp / "graph.db"), openai_api_key="", openai_model="",
                        azure_devops_token="", github_token="")
    g = _g()
    # the board embeds the plan screen and calls the plan API: two named parts of "Capacity plan", so it depends on it
    from pr_reviewer.graph.model import Edge, Node
    g.add_node(Node("ts:Board.http", "http_call", "GET /api/plan", "webapp", "src/board/board.component.ts", 14))
    g.add_edge(Edge("ts:Board.init", "ts:Board.http", "calls"))
    g.add_edge(Edge("ts:Board.http", "ep", "fetches"))
    g.add_edge(Edge("ts:Board.init", "ts:Plan", "uses"))
    mp = pytest.MonkeyPatch()
    mp.setattr(server, "get_settings", lambda: settings)
    mp.setattr("pr_reviewer.analysis.feature_names.get_settings", lambda: settings, raising=False)
    mp.setattr(server.App, "_graph", lambda self: g)
    mp.setattr(server.App, "_feature_files", lambda self: [tmp / "features.json"])
    mp.setattr(server.App, "status", lambda self: {"base_branch": "develop", "repos": {}, "devdb": False,
                                                    "llm": {"configured": False, "model": ""},
                                                    "tokens": {"azure": False, "github": False}, "busy": False, "steps": []})
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(server.App()))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://localhost:{httpd.server_address[1]}/"
    httpd.shutdown()
    mp.undo()


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        b = None
        for opts in ({"channel": "chrome"}, {}):
            try:
                b = p.chromium.launch(headless=True, **opts)
                break
            except Exception:
                continue
        if b is None:
            pytest.skip("no Chrome or Chromium available for Playwright")
        yield b
        b.close()


@pytest.fixture()
def page(browser, site):
    ctx = browser.new_context(viewport={"width": 1440, "height": 960})
    pg = ctx.new_page()
    pg.errors = []
    pg.on("pageerror", lambda e: pg.errors.append(str(e)))
    pg.on("console", lambda m: pg.errors.append(m.text) if m.type == "error" else None)
    pg.goto(site)
    pg.wait_for_load_state("networkidle")
    yield pg
    assert pg.errors == []
    ctx.close()


def _settle(page) -> None:
    """Results scroll smoothly into view; wait until the page stops moving before aiming a click."""
    page.wait_for_function("""() => new Promise((ok) => { const y = scrollY; requestAnimationFrame(() => requestAnimationFrame(() =>
        requestAnimationFrame(() => ok(scrollY === y)))); })""")


def _click_card(page, host: str, name: str) -> None:
    """Cards are drawn over the canvas; a click goes to the graph underneath, as a person's click does."""
    _settle(page)
    card = page.locator(f"{host} .dm-card", has_text=name).first
    page.evaluate("(el) => el.scrollIntoView({ block: 'center' })", card.element_handle())   # as a person scrolls to it
    _settle(page)
    box = card.bounding_box()
    page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)


_CY = "document.querySelector('#xcy')._cyreg.cy"


def _click_node(page, label: str) -> None:
    """Code graph items are Cytoscape shapes: click the one with this name where it is drawn."""
    _settle(page)
    page.evaluate("() => document.querySelector('#xcy').scrollIntoView({ block: 'center' })")
    _settle(page)
    x, y = page.evaluate(f"""(label) => {{ const cy = {_CY}, n = cy.nodes().filter((e) => e.data('full') === label)[0];
        const p = n.renderedPosition(), r = document.querySelector('#xcy').getBoundingClientRect(); return [r.left + p.x, r.top + p.y]; }}""", label)
    page.mouse.click(x, y)


def test_product_home_and_feature_impact(page):
    page.click('.nav-item[data-view="map-view"]')
    page.wait_for_selector(".dm-overview")
    assert page.locator(".dm-wf").count() == 2
    if page.locator(".dm-fold").count():                                     # low-risk features are folded away
        page.click(".dm-fold > summary")
    page.locator(".dm-wf", has_text="Capacity plan").click()
    page.wait_for_selector("#imp-list .dm-fcard")
    assert "Planning board" in page.inner_text("#imp-list")
    legend = page.inner_text(".dm-canvas-card .dm-legend")
    for label in ("Two-way", "Uses it", "Shares data", "Through another", "Same data", "You rely on it"):
        assert label in legend
    assert "Uses it directly" not in legend and "Depend on each other" not in legend
    assert "Uses it" in page.inner_text("#imp-list")                        # the card says how it is connected, in plain words
    assert "Dependency map" in page.inner_text("#crumbs") and "Capacity plan" in page.inner_text("#crumbs")
    text = page.input_value("#imp-text")
    assert "Impact check: Capacity plan" in text and "Planning board" in text
    page.locator(".dm-fcard", has_text="Planning board").click()
    assert "Planning board" in page.inner_text("#imp-detail")
    page.click("[data-mapback]")
    page.wait_for_selector(".dm-overview")


def test_product_change_description_without_ai(page):
    page.click('.nav-item[data-view="map-view"]')
    page.fill("#map-desc", "Add a capacity field")
    page.fill("#map-q", "capacity plan")
    page.click("#map-go")
    page.wait_for_selector(".dm-verdict")
    page.wait_for_function("!document.querySelector('.dm-verdict .dm-spin')")
    assert "Add a capacity field" in page.inner_text("#imp-assess")
    assert "Planned change: Add a capacity field" in page.input_value("#imp-text")


def test_developer_map_layers_selection_evidence_and_checklist(page):
    page.click('.nav-item[data-view="map-view"]')
    page.click('[data-mapmode="developer"]')
    page.fill("#map-q", "PlanService")
    page.wait_for_selector(".dm-opt")
    page.locator(".dm-opt", has_text="PlanService").first.click()
    page.wait_for_selector("#dv-cy .dm-card")
    lanes = page.eval_on_selector_all("#dv-cy .dm-band", "els => els.map(e => e.dataset.layer)")
    assert lanes == ["screen", "client", "api", "logic", "sql", "table"]
    xs = page.eval_on_selector_all("#dv-cy .dm-band", "els => els.map(e => e.getBoundingClientRect().left)")
    assert xs == sorted(xs)                                   # left to right in the order a request travels
    # select a unit: its chain lights up and the details panel opens
    _click_card(page, "#dv-cy", "PlanController")
    page.wait_for_selector("#dv-side:not(.hidden)")
    side = page.inner_text("#dv-side")
    assert "PlanController" in side and "Controllers/PlanController.cs:8" in side
    assert page.locator("#dv-cy .dm-card.up").count() >= 1 and page.locator("#dv-cy .dm-card.down").count() >= 1
    # the link from the client service is inferred (a URL matched to a route)
    page.locator("#dv-side .dm-rel-ev.inferred").first.click()
    assert "Inferred" in page.inner_text("#dv-side") and "calls the API" in page.inner_text("#dv-side")
    page.click("#dv-side [data-close]")
    assert page.locator("#dv-side.hidden").count() == 1
    # checklist: grouped by layer, with paths, inferred links and the tests to run
    text = page.input_value("#dv-text")
    assert "### Screens" in text and "`Controllers/PlanController.cs:8`" in text
    assert "### Links to confirm (inferred)" in text and "TestHostComponent" in text
    page.click('[data-dvfmt="csv"]')
    assert page.input_value("#dv-text").startswith("Layer,Unit,Kind,File,Line")
    total = page.locator(".dm-cl-row").count()
    page.locator(".dm-cl-row [data-tick]").first.uncheck()
    assert page.inner_text("#dv-count") == f"{total - 1} of {total} ticked"
    # filter and the side switch fade what does not match
    page.fill("#dv-filter", "Repository")
    assert "of" in page.inner_text("#dv-note")
    page.fill("#dv-filter", "")
    page.click('[data-dvside="up"]')
    assert page.locator("#dv-cy .dm-card.faded").count() >= 1


def test_code_graph_classic_page(page):
    page.goto(page.url.split("?")[0] + "?map=PlanService&mode=developer")
    page.wait_for_selector("#dv-cy .dm-card")
    page.click(".dm-bar [data-codegraph]")                                   # the map leads into the Code graph
    page.wait_for_selector("#xcy canvas")
    assert "Code graph" in page.inner_text("#crumbs")
    assert page.locator("#explore-graph.hidden").count() == 0
    # the classic look: a circle per Angular item, a rounded square per Web API item, a diamond per database item
    shapes = page.evaluate(f"() => Object.fromEntries({_CY}.nodes().map((n) => [n.data('repo'), n.style('shape')]))")
    assert shapes == {"webapp": "ellipse", "webapi": "round-rectangle", "database": "diamond"}
    _click_node(page, "PlanRepository.Read")
    page.wait_for_selector("#xnode-info:not(.hidden)")
    assert "Data/PlanRepository.cs:30" in page.inner_text("#xnode-info")
    page.click("#xnode-info [data-focus]")                                   # "Explore this item"
    page.wait_for_function("document.querySelector('#explore-q').value === 'Read'")
    page.click("#xchecklist-btn")                                            # and back to the map as a checklist
    page.wait_for_selector("#dv-cy .dm-card")
    page.goto(page.url.split("?")[0] + "?explore=App.Plan")                  # links still open it directly
    page.wait_for_selector("#xcy canvas")
    assert page.input_value("#explore-q") == "App.Plan"


def test_theme_and_phone_width(page):
    page.goto(page.url.split("?")[0] + "?map=PlanService&mode=developer")
    page.wait_for_selector("#dv-cy .dm-card")
    page.click("#theme-btn")
    time.sleep(0.3)
    page.set_viewport_size({"width": 390, "height": 844})
    time.sleep(0.4)
    assert page.evaluate("document.documentElement.scrollWidth") <= 390


def test_sidebar_can_be_closed_and_reopened(page):
    rail, menu = page.locator("#rail"), page.locator("#menu-btn")
    assert rail.is_visible() and not menu.is_visible()
    width = page.locator(".content").bounding_box()["width"]
    page.click("#rail-close")
    assert not rail.is_visible() and menu.is_visible()
    assert page.locator(".content").bounding_box()["width"] > width + 200      # the page takes the room
    page.reload()
    page.wait_for_load_state("networkidle")
    assert not rail.is_visible()                                              # remembered between visits
    page.click("#menu-btn")
    assert rail.is_visible() and not menu.is_visible()
    page.keyboard.press("Meta+Backslash" if page.evaluate("/Mac/.test(navigator.platform)") else "Control+Backslash")
    assert not rail.is_visible()
    page.keyboard.press("Meta+Backslash" if page.evaluate("/Mac/.test(navigator.platform)") else "Control+Backslash")
    assert rail.is_visible()
    # on a phone it is an overlay: the menu button slides it in, the close button hides it again
    page.set_viewport_size({"width": 390, "height": 844})
    page.click("#menu-btn")
    page.wait_for_timeout(450)
    assert rail.bounding_box()["x"] >= -1
    page.click("#rail-close")
    page.wait_for_timeout(450)
    assert rail.bounding_box()["x"] + rail.bounding_box()["width"] <= 1
