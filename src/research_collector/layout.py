"""The app shell and design system shared by every page.

One stylesheet, inline because the Content-Security-Policy allows only
inline styles and no scripts or external files. It follows macOS and
enterprise app conventions: a sidebar for navigation, a page header, content
in cards, system fonts, quiet colours with one accent, and light and dark
appearance from the system setting. Every interactive element keeps a
visible keyboard focus ring.
"""

from html import escape

from . import __version__

NAV = (
    ("overview", "/", "Overview",
     '<path d="M3 10.5 10 4l7 6.5V17a1 1 0 0 1-1 1h-4v-5H8v5H4a1 1 0 0 1-1-1z"/>'),
    ("collect", "/collect", "Collect",
     '<path d="M10 3v9m0 0-3.5-3.5M10 12l3.5-3.5M4 14v2a1 1 0 0 0 1 1h10a1 1 0 0 0 1-1v-2"/>'),
    ("screen", "/screen", "Screen",
     '<path d="M4 4h12v12H4z"/><path d="m7 10 2 2 4-4"/>'),
    ("reference", "/reference", "Reference list",
     '<path d="M6 3h6l3 3v11H6z"/><path d="M8.5 9.5h4M8.5 12.5h4"/>'),
    ("sources", "/sources", "Sources",
     '<circle cx="10" cy="10" r="7"/><path d="M3 10h14M10 3c2.2 2 2.2 12 0 14M10 3c-2.2 2-2.2 12 0 14"/>'),
)

STYLE = """
:root{color-scheme:light dark;
--bg:#f5f5f7;--sidebar:#ececef;--surface:#fff;--surface-2:#f9f9fb;--text:#1d1d1f;--muted:#6e6e73;
--border:#d8d8dd;--hairline:rgba(0,0,0,.08);--accent:#0066cc;--accent-hover:#0058b0;--accent-soft:#e8f1fc;
--ok:#1f7a35;--ok-soft:#e5f4e8;--warn:#9a4a00;--warn-soft:#fdf0e1;--bad:#c4001a;--bad-soft:#fde8ea;
--info:#5b3cc4;--info-soft:#efebfb;--mark-g:#fff0b3;--mark-e:#d6ebff;--mark-geo:#e3f5e1;
--shadow:0 1px 2px rgba(0,0,0,.05),0 1px 1px rgba(0,0,0,.03);--radius:12px;--on-accent:#fff}
@media (prefers-color-scheme:dark){:root{
--bg:#1c1c1e;--sidebar:#232326;--surface:#2c2c2e;--surface-2:#323235;--text:#f5f5f7;--muted:#a1a1a6;
--border:#48484a;--hairline:rgba(255,255,255,.09);--accent:#4da3ff;--accent-hover:#6cb3ff;--accent-soft:#1d3550;
--ok:#5fd17a;--ok-soft:#1f3a26;--warn:#ffb35c;--warn-soft:#3d2c17;--bad:#ff6b6b;--bad-soft:#41201f;
--info:#b9a5ff;--info-soft:#2e2847;--mark-g:#5a4a12;--mark-e:#1b3d5e;--mark-geo:#22422a;
--shadow:0 1px 2px rgba(0,0,0,.4);--on-accent:#0b1220}}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--text);
font:15px/1.5 -apple-system,BlinkMacSystemFont,"SF Pro Text","Segoe UI",system-ui,"Helvetica Neue",sans-serif;
-webkit-font-smoothing:antialiased}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
:focus-visible{outline:3px solid var(--accent);outline-offset:2px;border-radius:6px}
.skip{position:absolute;left:-999px;top:8px;background:var(--surface);padding:8px 12px;border-radius:8px;z-index:9}
.skip:focus{left:8px}
.app{display:grid;grid-template-columns:232px 1fr;min-height:100vh}
.sidebar{background:var(--sidebar);border-right:1px solid var(--hairline);padding:20px 12px;display:flex;
flex-direction:column;gap:4px;position:sticky;top:0;height:100vh}
.brand{display:flex;align-items:center;gap:10px;padding:2px 10px 18px;font-weight:650;font-size:15px}
.brand-mark{width:28px;height:28px;border-radius:7px;background:var(--accent);
display:grid;place-items:center;color:var(--on-accent);font-size:13px;font-weight:700;letter-spacing:-.02em}
.nav a{display:flex;align-items:center;gap:10px;padding:7px 10px;border-radius:8px;color:var(--text);
font-size:14px;font-weight:500}
.nav a:hover{background:var(--hairline);text-decoration:none}
.nav a[aria-current=page]{background:var(--accent);color:var(--on-accent)}
.nav svg{width:18px;height:18px;flex:none;fill:none;stroke:currentColor;stroke-width:1.6;stroke-linecap:round;
stroke-linejoin:round;opacity:.85}
.nav .count{margin-left:auto;font-size:12px;font-weight:600;background:var(--hairline);border-radius:10px;
padding:0 7px;line-height:18px}
.nav a[aria-current=page] .count{background:rgba(255,255,255,.25)}
.sidebar-foot{margin-top:auto;padding:12px 10px 0;border-top:1px solid var(--hairline);font-size:12px;color:var(--muted)}
.sidebar-foot form{margin:0 0 8px}
.sidebar-foot .version{margin:0 0 8px}
.sidebar-foot button{width:100%}
.env{display:inline-block;margin-bottom:10px;font-size:11px;font-weight:600;letter-spacing:.02em;
color:var(--warn);background:var(--warn-soft);border-radius:6px;padding:2px 8px}
main{padding:28px 36px 64px;max-width:1180px;width:100%}
.page-head{display:flex;align-items:flex-end;justify-content:space-between;gap:16px;flex-wrap:wrap;margin-bottom:22px}
.page-head h1{font-size:26px;line-height:1.2;font-weight:700;letter-spacing:-.01em;margin:0}
.page-head p{margin:4px 0 0;color:var(--muted)}
.crumbs{font-size:13px;color:var(--muted);margin-bottom:6px}
.crumbs a{color:var(--muted)}
section,.card{background:var(--surface);border:1px solid var(--hairline);border-radius:var(--radius);
box-shadow:var(--shadow);padding:20px 22px;margin:0 0 18px}
section>h2,.card>h2{font-size:17px;font-weight:650;margin:0 0 6px;letter-spacing:-.005em}
section h3,.card h3{font-size:14px;font-weight:650;margin:20px 0 6px;padding-top:16px;border-top:1px solid var(--hairline)}
section>h2+h3,.card>h2+h3{border-top:0;padding-top:0;margin-top:10px}
section>p:first-of-type,.lede{color:var(--muted);margin-top:0}
p{margin:.5em 0}
.grid{display:grid;gap:18px}
.grid.stats{grid-template-columns:repeat(auto-fit,minmax(140px,1fr));margin-bottom:18px}
.grid.two{grid-template-columns:repeat(auto-fit,minmax(320px,1fr))}
.stat{background:var(--surface);border:1px solid var(--hairline);border-radius:var(--radius);box-shadow:var(--shadow);
padding:16px 18px;color:var(--text)}
a.stat:hover{text-decoration:none;border-color:var(--accent)}
.stat .label{font-size:12px;font-weight:600;color:var(--muted);text-transform:uppercase;letter-spacing:.04em}
.stat .value{font-size:28px;font-weight:700;letter-spacing:-.02em;margin-top:2px;font-variant-numeric:tabular-nums}
.stat .hint{font-size:12.5px;color:var(--muted)}
button,.button{font:inherit;font-size:14px;font-weight:500;line-height:20px;padding:8px 16px;min-height:36px;border-radius:8px;
border:1px solid transparent;background:var(--accent);color:var(--on-accent);cursor:pointer;margin:0 6px 6px 0;
display:inline-flex;align-items:center;gap:6px;text-decoration:none}
button:hover,.button:hover{background:var(--accent-hover);text-decoration:none}
button.secondary,.button.secondary{background:var(--surface);color:var(--text);border-color:var(--border)}
button.secondary:hover,.button.secondary:hover{background:var(--surface-2)}
button.danger{background:var(--bad);color:var(--on-accent)}button.danger:hover{filter:brightness(1.08);background:var(--bad)}
button.success{background:var(--ok);color:var(--on-accent)}button.success:hover{filter:brightness(1.08);background:var(--ok)}
.button.disabled{opacity:.45;pointer-events:none}
label{display:block;font-size:13px;font-weight:600;margin-bottom:4px}
label br,label+br{display:none}
input[type=text],input[type=url],input[type=date],input:not([type]),select,textarea{font:inherit;font-size:14px;
color:var(--text);background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:7px 10px;
width:100%;max-width:560px}
textarea{resize:vertical;min-height:84px}
input:focus,select:focus,textarea:focus{outline:none;border-color:var(--accent);box-shadow:0 0 0 3px var(--accent-soft)}
input[type=file]{font-size:13.5px}
input[type=file]::file-selector-button{font:inherit;font-size:13.5px;border:1px solid var(--border);
background:var(--surface-2);color:var(--text);border-radius:7px;padding:5px 12px;margin-right:10px;cursor:pointer}
form p{margin:0 0 14px}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:flex-end}
.row>*{flex:1 1 180px}
.table-wrap{overflow-x:auto;border:1px solid var(--hairline);border-radius:10px;margin:12px 0}
table{width:100%;border-collapse:collapse;font-size:13.5px}
caption{text-align:left;font-weight:600;font-size:13px;padding:10px 12px 6px;color:var(--muted)}
th{font-size:11.5px;font-weight:600;text-transform:uppercase;letter-spacing:.04em;color:var(--muted);
background:var(--surface-2)}
th,td{padding:8px 12px;text-align:left;vertical-align:top;border-bottom:1px solid var(--hairline)}
tbody tr:last-child td{border-bottom:0}
tbody tr:hover td{background:var(--surface-2)}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}
td.mono{white-space:nowrap}
.mono,code{font:12.5px/1.4 ui-monospace,"SF Mono",Menlo,monospace}
code{background:var(--surface-2);border:1px solid var(--hairline);border-radius:5px;padding:1px 5px}
.wrap{overflow-wrap:anywhere}
.muted{color:var(--muted)}.small{font-size:13px}
.badge{display:inline-block;font-size:12px;font-weight:600;line-height:18px;padding:1px 8px;border-radius:999px;
background:var(--surface-2);color:var(--muted);border:1px solid var(--hairline);white-space:nowrap}
.badge.ok{background:var(--ok-soft);color:var(--ok);border-color:transparent}
.badge.warn{background:var(--warn-soft);color:var(--warn);border-color:transparent}
.badge.bad{background:var(--bad-soft);color:var(--bad);border-color:transparent}
.badge.info{background:var(--info-soft);color:var(--info);border-color:transparent}
.badge.accent{background:var(--accent-soft);color:var(--accent);border-color:transparent}
[role=status],[role=alert]{border-radius:10px;padding:10px 14px;margin:0 0 14px;background:var(--accent-soft);
border:1px solid transparent;font-size:14px}
[role=alert]{background:var(--bad-soft);color:var(--bad)}
.banner{border-radius:10px;padding:12px 16px;margin:0 0 18px;background:var(--warn-soft);color:var(--text);
border:1px solid transparent;font-size:14px}
.banner strong{color:var(--warn)}
details summary{cursor:pointer;color:var(--accent);font-size:13px}
ul.plain{list-style:none;padding:0;margin:0}
ul.plain li{padding:8px 0;border-bottom:1px solid var(--hairline)}ul.plain li:last-child{border-bottom:0}
.kv{display:grid;grid-template-columns:max-content 1fr;gap:6px 16px;margin:0;font-size:14px}
.kv dt{color:var(--muted)}.kv dd{margin:0}
.segmented{display:inline-flex;flex-wrap:wrap;gap:2px;background:var(--hairline);padding:3px;border-radius:10px;margin-bottom:16px}
.segmented a{padding:5px 12px;border-radius:8px;color:var(--text);font-size:13.5px;font-weight:500}
.segmented a:hover{text-decoration:none;background:var(--surface-2)}
.segmented a[aria-current=page]{background:var(--surface);box-shadow:var(--shadow)}
.segmented .n{color:var(--muted);font-variant-numeric:tabular-nums;margin-left:4px}
.empty{text-align:center;padding:36px 16px;color:var(--muted)}
.empty strong{display:block;color:var(--text);font-size:15px;margin-bottom:4px}
.split{display:grid;grid-template-columns:minmax(0,1fr) 340px;gap:18px;align-items:start}
.reader{background:var(--surface);border:1px solid var(--hairline);border-radius:var(--radius);box-shadow:var(--shadow);
padding:26px 32px}
.reader h2{font-size:22px;line-height:1.3;margin:0 0 8px;letter-spacing:-.01em}
.reader .meta{color:var(--muted);font-size:13.5px;margin-bottom:16px}
.reader-tools{display:flex;gap:16px;flex-wrap:wrap;align-items:center;font-size:13px;color:var(--muted);
padding-bottom:12px;margin-bottom:18px;border-bottom:1px solid var(--hairline)}
.reader-tools label{display:inline-flex;gap:6px;align-items:center;font-weight:500;font-size:13px;margin:0;cursor:pointer}
.reader-text{font:17px/1.7 "New York","Iowan Old Style",Charter,Georgia,serif;max-width:68ch}
.reader:has(#size-large:checked) .reader-text{font-size:20px}
.reader:has(#size-small:checked) .reader-text{font-size:15px}
mark{border-radius:3px;padding:0 2px;color:inherit}
mark.gender{background:var(--mark-g)}mark.education{background:var(--mark-e)}mark.geography{background:var(--mark-geo)}
mark.review{outline:1.5px dashed var(--warn);outline-offset:0}
.reader:has(#highlights:not(:checked)) mark{background:none;outline:0;padding:0}
.legend{display:flex;gap:12px;flex-wrap:wrap;font-size:12.5px;color:var(--muted)}
.legend mark{font-size:12.5px}
.inspector section{padding:16px 18px}
.inspector h2{font-size:15px}
.terms{display:flex;flex-wrap:wrap;gap:6px;margin:6px 0 10px}
.decision-buttons{display:flex;flex-wrap:wrap;gap:0}
.pager{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.pager .pos{color:var(--muted);font-size:13px;margin-right:4px}
.jump{display:none;margin-left:auto}
@media (max-width:1120px){.split{grid-template-columns:1fr}.jump{display:inline}}
@media (max-width:760px){.app{grid-template-columns:1fr}.sidebar{position:static;height:auto;flex-direction:row;
flex-wrap:wrap;align-items:center;padding:10px}.brand{padding:0 8px 0 4px}.nav{display:flex;flex-wrap:wrap;gap:2px}
.sidebar-foot{margin:0 0 0 auto;border:0;padding:0}.sidebar-foot p,.env{display:none}main{padding:20px 16px 48px}
.reader{padding:18px}}
@media (prefers-reduced-motion:no-preference){a,button,.button{transition:background-color .12s,border-color .12s}}
"""


def hidden(name: str, value: object) -> str:
    return f'<input type="hidden" name="{name}" value="{escape(str(value))}">'


def badge(text: str, tone: str = "") -> str:
    return f'<span class="badge {tone}">{escape(text)}</span>'


def page(
    *, title: str, active: str, csrf: str, body: str, subtitle: str = "", crumbs: str = "",
    actions: str = "", counts: dict[str, int] | None = None,
) -> str:
    counts = counts or {}
    nav = "".join(
        f'<a href="{href}"{" aria-current=page" if key == active else ""}>'
        f'<svg viewBox="0 0 20 20" aria-hidden="true">{icon}</svg>{escape(label)}'
        + (f'<span class="count" aria-label="{counts[key]} waiting">{counts[key]}</span>' if counts.get(key) else "")
        + "</a>"
        for key, href, label, icon in NAV
    )
    head = (
        f'<div class="page-head"><div>{f"<div class=crumbs>{crumbs}</div>" if crumbs else ""}'
        f"<h1>{escape(title)}</h1>{f'<p>{escape(subtitle)}</p>' if subtitle else ''}</div>"
        f"{f'<div>{actions}</div>' if actions else ''}</div>"
    )
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)} · Research Collector</title>
<style>{STYLE}</style></head><body>
<a class="skip" href="#content">Skip to content</a>
<div class="app">
<aside class="sidebar" aria-label="Research Collector">
<div class="brand"><span class="brand-mark" aria-hidden="true">RC</span>Research Collector</div>
<nav class="nav" aria-label="Main">{nav}</nav>
<div class="sidebar-foot">
<span class="env">Development build · Synthetic data only</span>
<p class="version">Version {escape(__version__)}</p>
<form action="/quit" method="post">{hidden("csrf", csrf)}<button type="submit" class="secondary">Quit Research Collector</button></form>
<p>Closing this tab leaves the app running.</p>
</div>
</aside>
<main id="content">{head}{body}</main>
</div></body></html>"""
