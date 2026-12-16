"""What the PR comment says: a removed endpoint names its replacement, fixes are instructions, counts agree."""
from pr_reviewer.report import build_document, render_markdown
from pr_reviewer.report.markdown import render_inline

from test_review_scenarios import _by_rule

_CTRL = "src/Shop.Api/Controllers/OrdersController.cs"


def _renamed_route(ws):
    ws.change("webapi", {_CTRL: ws.edit("webapi", _CTRL, '[HttpGet("customer/{customerId}/summary")]',
                                        '[HttpGet("customers/{customerId}/order-summary")]')})
    return ws.review("webapi")


def test_a_changed_route_names_the_endpoint_that_replaced_it(ws):
    f = next(f for f in _by_rule(_renamed_route(ws), "broken-reference") if "summary" in f.title)
    assert "was replaced by" in f.title and "order-summary" in f.title
    assert f.resolution.startswith("Point the callers") and "order-summary" in f.resolution


def test_counts_in_one_finding_agree(ws):
    result = _renamed_route(ws)
    f = next(f for f in _by_rule(result, "broken-reference") if "summary" in f.title)
    files = {(e.repo, e.file) for e in f.evidence if e.file and e.repo != "webapi"}
    assert f"{len(files)} file" in f.message                    # the message counts the same files as the evidence
    assert f.impact == f"{len(files)} file{'' if len(files) == 1 else 's'} in the Angular app {'is' if len(files) == 1 else 'are'} affected."
    md = render_markdown(build_document(result))
    assert "place(s)" not in md and "file(s)" not in md and "caller(s)" not in md


def test_inline_comment_lists_where_the_consumers_are(ws):
    doc = build_document(_renamed_route(ws))
    item = doc["issues"][0]
    assert any(a["file"] for a in item["affected"])
    inline = render_inline(item)
    assert "**Where:**" in inline and "**Fix:**" in inline


def test_fixes_are_instructions_not_descriptions(ws):
    result = _renamed_route(ws)
    for f in result.findings:
        assert f.resolution and not f.resolution.lower().startswith(("no ", "every ", "all "))


def test_waiting_names_the_pull_request_that_is_needed(ws):
    from test_review_scenarios import _CALLER

    ws.change("webapi", {"src/Shop.Api/Services/ReportCaller.cs": _CALLER})
    md = render_markdown(build_document(ws.review("webapi")))
    assert "A Database pull request is needed" in md
    assert "--related" not in md and "box" not in md


def test_singular_and_plural_wording():
    from pr_reviewer.report.markdown import _affects, _files, _impact_line

    assert _files(1) == "1 file" and _files(3) == "3 files"
    assert _affects([{"affected": [{"layer": "Angular app", "file": "a.ts"}, {"layer": "Angular app", "file": "a.ts"}]}]) \
        == "Angular app (1 file)"
    assert _impact_line({"layer": "Web API", "files": 67, "direct": 1, "examples": ["X"]}).startswith(
        "- Web API: 1 file uses it directly, 66 more indirectly")
