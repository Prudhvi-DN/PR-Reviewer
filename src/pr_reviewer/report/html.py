"""Self-contained HTML report. Theme: OneView design system, white + yellow only;
severity is conveyed by shade depth (deep gold to pale yellow), never by hue."""
from __future__ import annotations

import html as _html

from .markdown import SEVERITY

_SHADE = {
    "critical": ("#f4ab02", "#ffffff"),
    "high": ("#ffa530", "#2d2200"),
    "medium": ("#ffcf6b", "#2d2200"),
    "low": ("#ffe8b3", "#2d2200"),
    "info": ("#fff6e0", "#2d2200"),
}
_VERDICT_SHADE = {"Changes required": "critical", "Review recommended": "medium", "No blocking issues found": "low"}


def _e(s) -> str:
    return _html.escape(str(s or ""), quote=True)


def _badge(severity: str) -> str:
    bg, fg = _SHADE.get(severity, _SHADE["info"])
    return f'<span class="badge" style="background:{bg};color:{fg}">{_e(SEVERITY.get(severity, severity))}</span>'


def _link(text: str, url) -> str:
    return f'<a href="{_e(url)}">{_e(text)}</a>' if url else _e(text)


def _issue(it: dict) -> str:
    loc = it["location"]
    loc_html = ""
    if loc.get("file"):
        text = loc["file"] + (f", line {loc['line']}" if loc.get("line") else "")
        loc_html = f'<div class="loc">{_e(loc["layer"])} &middot; <code>{_link(text, loc.get("url"))}</code></div>'
    rows = []
    for a in it["affected"]:
        if not a.get("layer"):
            rows.append(f"<li>{_e(a['name'])}</li>")
            continue
        where = f"{a['file']}:{a['line']}" if a.get("file") and not a["file"].startswith("__") else ""
        rows.append(f"<li>{_e(a['layer'])}: <code>{_e(a['name'])}</code>"
                    + (f' <span class="muted">({_link(where, a.get("url"))})</span>' if where else "")
                    + (f' &mdash; {_e(a["note"])}' if a.get("note") else "") + "</li>")
    affected = f'<div class="label">Affected areas</div><ul class="affected">{"".join(rows)}</ul>' if rows else ""
    part = lambda label, text: f'<div class="label">{label}</div><p>{_e(text)}</p>' if text else ""
    return (f'<article class="issue sev-{_e(it["severity"])}">'
            f'<div class="head">{_badge(it["severity"])}<span class="cat">{_e(it["category"])} &middot; {_e(it["source"])}</span></div>'
            f'<h3>{it["number"]}. {_e(it["title"])}</h3>{loc_html}'
            f'{part("Problem", it["problem"])}{part("Impact", it["impact"])}{affected}'
            f'{part("Expected resolution", it["resolution"])}</article>')


def render_html(doc: dict) -> str:
    risk, scope = doc["risk"], doc["scope"]
    v_bg, v_fg = _SHADE[_VERDICT_SHADE.get(doc["verdict"], "info")]
    r_bg, r_fg = _SHADE.get(risk["level"], _SHADE["info"])
    issues = "".join(_issue(i) for i in doc["issues"])
    regressions = "".join(_issue(i) for i in doc["regressions"])
    impact = "".join(f"<tr><td>{_e(r['layer'])}</td><td>{r['files']}</td><td>{_e(', '.join(r['examples']))}</td></tr>"
                     for r in doc["impact"])
    factors = "".join(f"<tr><td>{_e(f['name'])}</td><td>{f['points']}</td><td>{_e(f['detail'])}</td></tr>"
                      for f in risk["factors"])
    baseline = ", ".join(f"{b['layer']} {b['commit']}" for b in doc["baseline"])
    branch = f"{scope['source_branch']} into {scope['target_branch']}" if scope.get("source_branch") else ""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Code Review: {_e(doc['verdict'])}</title>
<style>
  :root {{ --ov-bg:#ffffff; --ov-surface2:#fff8e6; --ov-surface3:#fffdf6; --ov-orange:#ffa530; --ov-orange-btn:#f4ab02;
          --ov-border:#ffe8b3; --ov-text:#2d2200; --ov-text-2:#6b5700; --ov-text-3:#a68a00; }}
  * {{ box-sizing: border-box; }}
  body {{ margin:0; padding:32px 16px; background:var(--ov-bg); color:var(--ov-text);
         font-family:-apple-system,"Segoe UI",Roboto,Arial,sans-serif; line-height:1.55; }}
  .container {{ max-width:920px; margin:0 auto; }}
  .hero {{ background:var(--ov-surface2); border:1px solid var(--ov-border); border-radius:8px; padding:20px 24px; }}
  h1 {{ font-size:22px; margin:8px 0 4px; }} h2 {{ font-size:16px; border-bottom:2px solid var(--ov-orange); padding-bottom:6px; margin:28px 0 12px; }}
  h3 {{ font-size:15px; margin:8px 0 4px; }}
  .pill {{ display:inline-block; padding:3px 12px; border-radius:999px; font-weight:700; font-size:12px; letter-spacing:.04em; }}
  .facts {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(170px,1fr)); gap:10px; margin-top:14px; }}
  .fact {{ background:var(--ov-bg); border:1px solid var(--ov-border); border-radius:6px; padding:8px 12px; }}
  .fact b {{ display:block; font-size:18px; }} .fact span {{ font-size:12px; color:var(--ov-text-2); }}
  .issue {{ background:var(--ov-surface3); border:1px solid var(--ov-border); border-left:5px solid var(--ov-border);
           border-radius:6px; padding:14px 18px; margin-bottom:12px; }}
  .issue.sev-critical {{ border-left-color:#f4ab02; }} .issue.sev-high {{ border-left-color:#ffa530; }}
  .issue.sev-medium {{ border-left-color:#ffcf6b; }}
  .head {{ display:flex; gap:10px; align-items:center; }} .cat {{ font-size:12px; color:var(--ov-text-2); }}
  .badge {{ display:inline-block; padding:1px 10px; border-radius:999px; font-size:11px; font-weight:700; text-transform:uppercase; }}
  .loc {{ font-size:12.5px; color:var(--ov-text-2); }} .label {{ font-size:12px; font-weight:700; color:var(--ov-text-2); margin-top:10px; text-transform:uppercase; letter-spacing:.04em; }}
  p {{ margin:2px 0 0; }} .affected {{ margin:4px 0 0; padding-left:18px; font-size:13.5px; }}
  code {{ background:var(--ov-surface2); padding:0 4px; border-radius:3px; font-size:12.5px; }}
  a {{ color:var(--ov-text); text-decoration-color:var(--ov-orange-btn); }}
  .muted {{ color:var(--ov-text-2); }} .empty {{ color:var(--ov-text-2); font-style:italic; }}
  table {{ width:100%; border-collapse:collapse; font-size:13.5px; }} th,td {{ text-align:left; padding:6px 8px; border-bottom:1px solid var(--ov-border); vertical-align:top; }}
  th {{ color:var(--ov-text-2); }} footer {{ margin-top:28px; font-size:12px; color:var(--ov-text-3); }}
</style>
</head>
<body><div class="container">
  <div class="hero">
    <span class="pill" style="background:{v_bg};color:{v_fg}">{_e(doc['verdict'].upper())}</span>
    <h1>Code review{(' &mdash; ' + _e(branch)) if branch else ''}</h1>
    <div class="muted">{_e(doc['verdict_reason'])}</div>
    <div class="facts">
      <div class="fact"><b><span class="pill" style="background:{r_bg};color:{r_fg}">{_e(risk['level'].upper())}</span> {risk['score']}/100</b><span>Risk</span></div>
      <div class="fact"><b>{len(doc['issues'])}</b><span>Issues to resolve</span></div>
      <div class="fact"><b>{len(doc['regressions'])}</b><span>Regression risks to verify</span></div>
      <div class="fact"><b>{len(scope['files'])} / {scope['lines']}</b><span>Files / lines changed in the {_e(scope['layer'])}</span></div>
    </div>
  </div>
  <h2>Summary</h2><p>{_e(doc['summary'])}</p>
  <h2>Issues to resolve</h2>{issues or '<p class="empty">None.</p>'}
  <h2>Regression risks to verify</h2>{regressions or '<p class="empty">None.</p>'}
  {f'<h2>Change impact</h2><table><tr><th>Layer</th><th>Files</th><th>Examples</th></tr>{impact}</table>' if impact else ''}
  {f'<h2>Risk score breakdown</h2><table><tr><th>Factor</th><th>Points</th><th>Detail</th></tr>{factors}</table>' if factors else ''}
  <footer>Reviewed against latest {_e(scope['target_branch'])}{(': ' + _e(baseline)) if baseline else ''}.
    Generated by PR Reviewer from the changes in this branch and a knowledge graph of the system. Secret values are masked.</footer>
</div></body>
</html>
"""
