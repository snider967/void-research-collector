"""The app shell and design system shared by every page.

One stylesheet, inline because the Content-Security-Policy allows only
inline styles and no scripts or external files. It follows macOS and
enterprise app conventions: a sidebar for navigation, a page header, content
in cards, system fonts, quiet colours with one accent, and light and dark
appearance. The colour tokens come from the Appearance settings
(appearance.py); by default they follow the system setting. Every
interactive element keeps a visible keyboard focus ring.
"""

from html import escape

from . import __version__
from .appearance import theme_css

NAV = (
    ("Research", (
        ("overview", "/", "Overview",
         '<path d="M3 10.5 10 4l7 6.5V17a1 1 0 0 1-1 1h-4v-5H8v5H4a1 1 0 0 1-1-1z"/>'),
        ("collect", "/collect", "Collect",
         '<path d="M10 3v9m0 0-3.5-3.5M10 12l3.5-3.5M4 14v2a1 1 0 0 0 1 1h10a1 1 0 0 0 1-1v-2"/>'),
        ("screen", "/screen", "Screen",
         '<path d="M4 4h12v12H4z"/><path d="m7 10 2 2 4-4"/>'),
        ("duplicates", "/duplicates", "Duplicates",
         '<rect x="3" y="6" width="9" height="11" rx="1.5"/><path d="M8 3h7.5A1.5 1.5 0 0 1 17 4.5V14"/>'),
        ("library", "/library", "Library",
         '<path d="M4 3v14M8 3v14M12 4l4 13"/>'),
    )),
    ("Study", (
        ("reports", "/reports", "Reports",
         '<path d="M5 17V9M10 17V4M15 17v-6"/>'),
        ("reference", "/reference", "Reference list",
         '<path d="M6 3h6l3 3v11H6z"/><path d="M8.5 9.5h4M8.5 12.5h4"/>'),
        ("sources", "/sources", "Sources",
         '<circle cx="10" cy="10" r="7"/><path d="M3 10h14M10 3c2.2 2 2.2 12 0 14M10 3c-2.2 2-2.2 12 0 14"/>'),
    )),
    ("App", (
        ("backups", "/backups", "Backups",
         '<path d="M4 6h12v10H4z"/><path d="M7 3h6v3H7zM8 11h4"/>'),
        ("settings", "/settings", "Settings",
         '<circle cx="10" cy="10" r="2.5"/><path d="M10 2.5v2.2M10 15.3v2.2M2.5 10h2.2M15.3 10h2.2M4.7 4.7l1.6 1.6M13.7 13.7l1.6 1.6M4.7 15.3l1.6-1.6M13.7 6.3l1.6-1.6"/>'),
        ("help", "/help", "Help",
         '<circle cx="10" cy="10" r="7"/><path d="M8 8a2 2 0 1 1 2.8 1.8c-.5.3-.8.7-.8 1.2v.5M10 14v.1"/>'),
    )),
)
NAV_ITEMS = tuple(item for _, items in NAV for item in items)

STYLE = """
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
flex-direction:column;gap:4px;position:sticky;top:0;height:100vh;overflow-y:auto}
.brand{display:flex;align-items:center;gap:10px;padding:2px 10px 18px;font-weight:650;font-size:15px}
.brand-mark{width:28px;height:28px;border-radius:7px;background:var(--accent);
display:grid;place-items:center;color:var(--on-accent);font-size:13px;font-weight:700;letter-spacing:-.02em}
.nav{display:flex;flex-direction:column;gap:1px}
.nav a{display:flex;align-items:center;gap:10px;padding:7px 10px;border-radius:8px;color:var(--text);
font-size:14px;font-weight:500}
.nav a:hover{background:var(--hairline);text-decoration:none}
.nav a[aria-current=page]{background:var(--accent);color:var(--on-accent)}
.nav svg{width:18px;height:18px;flex:none;fill:none;stroke:currentColor;stroke-width:1.6;stroke-linecap:round;
stroke-linejoin:round;opacity:.85}
.nav-group{margin:14px 10px 4px;font-size:11px;font-weight:600;text-transform:uppercase;letter-spacing:.05em;color:var(--muted)}
.nav-group:first-child{margin-top:0}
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
input[type=text],input[type=url],input[type=date],input[type=search],input[type=time],input:not([type]),select,textarea{font:inherit;font-size:14px;
color:var(--text);background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:7px 10px;
width:100%;max-width:560px}
textarea{resize:vertical;min-height:84px}
input:focus,select:focus,textarea:focus{outline:none;border-color:var(--accent);box-shadow:0 0 0 3px var(--accent-soft)}
input[type=radio]:focus-visible,input[type=checkbox]:focus-visible,input[type=file]:focus-visible{outline:3px solid var(--accent);
outline-offset:2px;box-shadow:none}
input[type=file]{font-size:13.5px}
input[type=file]::file-selector-button{font:inherit;font-size:13.5px;border:1px solid var(--border);
background:var(--surface-2);color:var(--text);border-radius:7px;padding:5px 12px;margin-right:10px;cursor:pointer}
form p{margin:0 0 14px}
form.inline{display:inline-block;margin:0}
td form.inline button{white-space:nowrap}
button:disabled{opacity:.45;cursor:not-allowed}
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
.reader-tools [role=radiogroup]{display:inline-flex;gap:16px;align-items:center;flex-wrap:wrap}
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
flex-wrap:wrap;align-items:center;padding:10px}.brand{padding:0 8px 0 4px}.nav{display:flex;flex-direction:row;flex-wrap:wrap;gap:2px}
.nav-group{display:none}.sidebar-foot{margin:0 0 0 auto;border:0;padding:0}.sidebar-foot p,.env{display:none}main{padding:20px 16px 48px}
.reader{padding:18px}}
.steps{counter-reset:step;list-style:none;padding:0;margin:0}
.steps li{counter-increment:step;display:flex;gap:12px;align-items:flex-start;padding:10px 0;border-bottom:1px solid var(--hairline)}
.steps li:last-child{border-bottom:0}
.steps li::before{content:counter(step);flex:none;width:24px;height:24px;border-radius:50%;display:grid;place-items:center;
font-size:12px;font-weight:700;background:var(--surface-2);border:1px solid var(--border);color:var(--muted)}
.steps li.done::before{content:"✓";background:var(--ok-soft);color:var(--ok);border-color:transparent}
.steps li.done .what{color:var(--muted)}
.checks li{display:flex;gap:10px;align-items:flex-start}
.diff{font:14px/1.6 "New York",Charter,Georgia,serif;max-width:76ch}
.diff p{margin:0 0 .8em}
ins{background:var(--ok-soft);color:inherit;text-decoration:none;border-bottom:2px solid var(--ok)}
del{background:var(--bad-soft);color:inherit;text-decoration:line-through}
.pair{display:grid;grid-template-columns:1fr 1fr;gap:14px}
@media (max-width:900px){.pair{grid-template-columns:1fr}}
.excerpt{font:14px/1.6 "New York",Charter,Georgia,serif;background:var(--surface-2);border-radius:8px;padding:10px 12px;margin:6px 0}
.filters{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;align-items:end}
.filters p{margin:0}
kbd{font:12px ui-monospace,"SF Mono",Menlo,monospace;border:1px solid var(--border);border-bottom-width:2px;border-radius:5px;padding:0 5px;background:var(--surface-2)}
.help h3{border-top:0;padding-top:0}
fieldset.choices{border:0;padding:0;margin:0 0 14px;display:flex;flex-wrap:wrap;gap:6px 10px}
fieldset.choices legend{font-size:13px;font-weight:600;margin-bottom:6px;width:100%}
fieldset.choices>p{width:100%;margin:2px 0 0}
label.choice{display:inline-flex;align-items:center;gap:7px;font-weight:500;font-size:14px;margin:0;padding:6px 10px;
border:1px solid var(--border);border-radius:8px;background:var(--surface);cursor:pointer}
label.choice:has(input:checked){border-color:var(--accent);box-shadow:0 0 0 1px var(--accent)}
.swatch{width:18px;height:18px;border-radius:50%;border:1px solid var(--border);flex:none}
.legend.preview{display:inline-flex;margin:0 8px}
@media (prefers-reduced-motion:no-preference){a,button,.button{transition:background-color .12s,border-color .12s}}
"""


def notice_html(text: str | None, alert: bool = False) -> str:
    return f"<p role='{'alert' if alert else 'status'}'>{escape(text)}</p>" if text else ""


def hidden(name: str, value: object) -> str:
    return f'<input type="hidden" name="{name}" value="{escape(str(value))}">'


def badge(text: str, tone: str = "") -> str:
    return f'<span class="badge {tone}">{escape(text)}</span>'


def page(
    *, title: str, active: str, csrf: str, body: str, subtitle: str = "", crumbs: str = "",
    actions: str = "", counts: dict[str, int] | None = None, appearance: dict[str, str] | None = None,
) -> str:
    counts = counts or {}
    nav = "".join(
        f'<p class="nav-group" aria-hidden="true">{escape(group)}</p>' + "".join(
            f'<a href="{href}"{" aria-current=page" if key == active else ""}>'
            f'<svg viewBox="0 0 20 20" aria-hidden="true">{icon}</svg>{escape(label)}'
            + (f'<span class="count" aria-label="{counts[key]} waiting">{counts[key]}</span>' if counts.get(key) else "")
            + "</a>"
            for key, href, label, icon in items
        )
        for group, items in NAV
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
<style>{theme_css(appearance)}{STYLE}</style></head><body>
<a class="skip" href="#content">Skip to content</a>
<div class="app">
<aside class="sidebar" aria-label="Research Collector">
<div class="brand"><span class="brand-mark" aria-hidden="true">RC</span>Research Collector</div>
<nav class="nav" aria-label="Main">{nav}</nav>
<div class="sidebar-foot">
<span class="env">Development build</span>
<p class="version">Version {escape(__version__)}</p>
<form action="/quit" method="post">{hidden("csrf", csrf)}<button type="submit" class="secondary">Quit Research Collector</button></form>
<p>Closing this tab leaves the app running.</p>
</div>
</aside>
<main id="content">{head}{body}</main>
</div></body></html>"""


ERROR_TEXT = {
    400: ("The request could not be read", "The app did not understand what the page sent. Nothing was changed."),
    403: ("Open this page from the Research Collector app", "Open Research Collector from Applications to get a fresh "
          "window. If you just restarted the app, old tabs no longer work. Nothing was changed."),
    404: ("Page not found", "The page or item does not exist. It may have been a mistyped address or an old link."),
    413: ("The file is too large", "Split the file into smaller files and try again. Nothing was changed."),
    500: ("Something went wrong", "The app hit an unexpected problem. Your saved work is safe: changes are only saved "
          "when they finish. Go back and try again. If it keeps happening, note the time and what you did, and tell Vivian."),
    503: ("That did not finish", "The app could not complete this just now. Nothing was changed. Try again in a moment."),
}


def error_page(status: int, detail: str, csrf: str | None, appearance: dict[str, str] | None = None) -> str:
    """A full page for an error, so a failure never shows a bare fragment.
    Without a session (csrf is None) it shows no navigation and no data."""
    title, text = ERROR_TEXT.get(status, ERROR_TEXT[400] if status < 500 else ERROR_TEXT[500])
    more = f"<div>{detail}</div>" if detail else ""
    if csrf is None:
        return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{escape(title)} · Research Collector</title>
<style>{theme_css()}{STYLE}</style></head><body><main id="content" style="margin:0 auto"><section role="alert" id="error"
style="background:var(--surface);color:var(--text)"><h1 style="font-size:22px;margin:0 0 8px">{escape(title)}</h1>
<p>{escape(text)}</p><p class="muted small">Error code {status}.</p></section></main></body></html>"""
    body = f"""<section role="alert" id="error" style="background:var(--surface);color:var(--text)">
<p style="color:var(--text)">{escape(text)}</p>{more}
<p><a class="button" href="/">Go to the Overview</a> <a class="button secondary" href="/help#h-recover">Help with problems</a></p>
<p class="muted small">Error code {status}.</p></section>"""
    return page(title=title, active="", csrf=csrf, body=body, appearance=appearance)
