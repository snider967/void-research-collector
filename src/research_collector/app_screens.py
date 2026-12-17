"""HTML for the Backups, Settings, Reports, Duplicates, Library, Help and compare pages.

Rendering only. Every value from the researcher or the database is escaped.
"""

from __future__ import annotations

from datetime import datetime
from html import escape, unescape
import re
from urllib.parse import quote, urlencode

from . import __version__, appearance
from .backup import BackupInfo
from .layout import badge, hidden, notice_html
from .office import stamp
from .research.workspace import QUEUES
from .screening_screens import UNTITLED, article_href, status_badge


def when(value: str | None) -> str:
    if not value:
        return "—"
    try:
        return stamp(datetime.fromisoformat(value))
    except ValueError:
        return value


def same_local_day(value: str, now: datetime | None = None) -> bool:
    """True when a stored UTC timestamp falls on today's date in the Mac's local time."""
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return False
    current = now or datetime.now(moment.tzinfo)
    return moment.astimezone().date() == current.astimezone().date()


def size(n: int) -> str:
    for unit in ("bytes", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:,.0f} {unit}" if unit == "bytes" else f"{n:,.1f} {unit}"
        n /= 1024
    return str(n)


def plural(n: int, word: str) -> str:
    return f"{n:,} {word}{'' if n == 1 else 's'}"


def _form(action: str, csrf: str, fields: dict, button: str, tone: str = "", extra: str = "") -> str:
    hiddens = "".join(hidden(k, v) for k, v in fields.items())
    return (f'<form action="{action}" method="post" class="inline">{hidden("csrf", csrf)}{hiddens}{extra}'
            f'<button type="submit"{f" class={chr(34)}{tone}{chr(34)}" if tone else ""}>{escape(button)}</button></form>')


# Backups -------------------------------------------------------------------

def backups_body(csrf: str, items: list[BackupInfo], folder: str, auto_on: bool, notice: str | None,
                 free: int | None, alert: bool = False) -> str:
    good = [b for b in items if b.problem is None]
    latest = good[0] if good else None
    summary = (f"<p><strong>Last verified backup:</strong> {escape(when(latest.created_at))} "
               f"({escape(latest.label.lower())}).</p>" if latest else
               "<p role='alert'>There is no backup yet. Choose Back up now.</p>")
    rows = []
    for b in items:
        state = badge("Damaged", "bad") if b.problem else badge("Verified", "ok")
        actions = []
        if b.problem is None:
            actions.append(f'<a class="button secondary" href="/backups/file/{quote(b.name)}" download>Download</a>')
            actions.append(f'<a class="button secondary" href="/backups/restore?{urlencode({"name": b.name})}">Restore…</a>')
        if b.deletable:
            actions.append(f'<a class="button secondary" href="/backups/delete?{urlencode({"name": b.name})}">Delete…</a>')
        counts = (f"{plural(b.counts.get('articles', 0), 'article')}, "
                  f"{plural(b.counts.get('screening_decisions', 0), 'decision')}, "
                  f"{plural(b.counts.get('research_ids', 0), 'research ID')}") if b.problem is None else escape(b.problem)
        rows.append(
            f"<tr><td>{escape(when(b.created_at))}<br><span class='muted small'>{escape(b.label)}</span></td>"
            f"<td>{state}</td><td class='small'>{counts}<br><span class='muted'>{escape(size(b.file_bytes))}"
            f"{' · version ' + escape(b.app_version) if b.app_version else ''}</span></td>"
            f"<td>{''.join(actions)}</td></tr>")
    table = (f"<div class='table-wrap'><table><thead><tr><th scope='col'>Made</th><th scope='col'>Check</th>"
             f"<th scope='col'>Contents</th><th scope='col'>Actions</th></tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
             if rows else "<div class='empty'><strong>No backups yet</strong>Your first backup appears here.</div>")
    space = (f"<p class='muted small'>Free space on this disk: {escape(size(free))}.</p>" if free is not None else "")
    warning = ("" if free is None or free > 2 * 1024**3 else
               "<p role='alert'>The disk is nearly full. Free some space so backups keep working.</p>")
    return f"""{notice_html(notice, alert)}{warning}
<section aria-labelledby="now-title"><h2 id="now-title">Back up now</h2>
{summary}
<p>A backup is a single ZIP file. It is only listed after it has been checked: the copy is opened, tested by SQLite
and its checksum compared.</p>
{_form("/backups/create", csrf, {}, "Back up now")}
<p class="muted small">Automatic daily backups are {"on" if auto_on else "off"} (change this in <a href="/settings#backups">Settings</a>).
They run once a day while the app is open.</p></section>
<section aria-labelledby="list-title"><h2 id="list-title">Your backups</h2>
<p>Newest first. Backups you make stay until you delete them. Automatic ones: the newest 14 daily backups are kept,
then one a week for 8 weeks and one a month for a year. If the app is not opened every day, they reach further back.</p>{table}</section>
<section aria-labelledby="where-title"><h2 id="where-title">Keep a copy somewhere else</h2>
<p>These backups are on the same disk as your research, so they do not protect against losing or replacing the Mac.
Download a backup and keep it on an external drive or in your university storage.</p>
<p>A backup can hold article text, which is the publishers' copyright. Keep backups for yourself and do not send them
to anyone; share links, citations, counts and short quotations instead.</p>
<p>The backups folder is <code class="wrap">{escape(folder)}</code>. To restore a backup you kept elsewhere, copy the
ZIP file back into this folder; it then appears in the list above.</p>
{_form("/backups/reveal", csrf, {}, "Show the backups folder", "secondary")}
{space}</section>"""


def restore_confirm_body(csrf: str, item: BackupInfo, current: dict) -> str:
    def line(key, label):
        then, now = item.counts.get(key, 0), current.get(key, 0)
        change = "" if then == now else f" <strong>(now {now})</strong>"
        return f"<li>{label}: {then}{change}</li>"

    lost = any(item.counts.get(k, 0) < current.get(k, 0) for k in ("articles", "screening_decisions", "notes"))
    warning = ("<p role='alert'>The current data has more articles, decisions or notes than this backup. "
               "Restoring removes the later work from the app. A copy of the current data is saved first, so you can "
               "restore it again from the list.</p>" if lost else "")
    return f"""<section aria-labelledby="restore-title"><h2 id="restore-title">Restore this backup?</h2>
<p>Made {escape(when(item.created_at))} · {escape(item.label)} · version {escape(item.app_version)}.</p>
{warning}
<p>The backup contains:</p><ul>{line("articles", "Articles")}{line("screening_decisions", "Screening decisions")}
{line("research_ids", "Research IDs")}{line("notes", "Notes")}</ul>
<p>What happens: the app checks the backup again, saves a copy of your current data as a "Before a restore" backup,
then replaces the current data. Research IDs and collection IDs already used are never given out again.</p>
{_form("/backups/restore", csrf, {"name": item.name, "confirm": "yes"}, "Restore this backup", "danger")}
<a class="button secondary" href="/backups">Cancel</a></section>"""


def delete_confirm_body(csrf: str, name: str, item: BackupInfo | None) -> str:
    made = escape(when(item.created_at)) if item else "an unknown time"
    return f"""<section aria-labelledby="delete-title"><h2 id="delete-title">Delete this backup?</h2>
<p>The backup made {made} ({escape(name)}) will be deleted from the backups folder. This cannot be undone.</p>
{_form("/backups/delete", csrf, {"name": name, "confirm": "yes"}, "Delete the backup", "danger")}
<a class="button secondary" href="/backups">Cancel</a></section>"""


# Settings ------------------------------------------------------------------

def settings_body(csrf: str, values: dict, status, history: list, folder: str, criteria: tuple, notice: str | None,
                  alert: bool = False) -> str:
    daily = values["schedule"] == "daily"
    checked = lambda flag: " checked" if flag else ""
    last = status.last
    passes_rows = "".join(
        f"<li><span class='mono muted'>{escape(when(p.started_at))}</span> · "
        f"{escape({'scheduled': 'Scheduled', 'catch_up': 'Catch-up after the app was closed', 'manual': 'Run by you'}[p.trigger])}"
        f" · {badge('Finished', 'ok') if p.outcome == 'complete' else badge('Stopped', 'bad') if p.outcome else badge('Running', 'info')}"
        f"<br><span class='small'>{escape(p.summary or '')}</span></li>"
        for p in history)
    next_line = (f"<p>Next pass: {escape(stamp(status.next_due))}.</p>" if daily and status.next_due else "")
    config_id, sequence, created, rules = criteria
    return f"""{notice_html(notice, alert)}
<section id="schedule" aria-labelledby="schedule-title"><h2 id="schedule-title">Schedule</h2>
<p>Passes only run while Research Collector is open. Nothing runs while the app is closed or the Mac is asleep.
If a pass is missed, one catch-up pass runs when the app next opens.</p>
<form action="/settings/schedule" method="post">{hidden("csrf", csrf)}
<fieldset style="border:0;padding:0;margin:0 0 12px"><legend class="small" style="font-weight:600;margin-bottom:6px">When to run</legend>
<label style="font-weight:500"><input type="radio" name="schedule" value="manual"{checked(not daily)}> Only when I choose (recommended)</label>
<label style="font-weight:500"><input type="radio" name="schedule" value="daily"{checked(daily)}> Every day while the app is open, at</label>
</fieldset>
<p><label for="schedule-time">Time</label><input id="schedule-time" name="time" type="time" value="{escape(values['schedule_time'])}" style="max-width:140px"></p>
<button type="submit">Save schedule</button></form>
{next_line}
{_form("/settings/run-pass", csrf, {}, "Run a pass now", "secondary")}
<p class="muted small">A pass checks every saved article and looks for duplicates. It never makes a screening decision.
It does not search for new articles; that happens only when you press Start on Collect.</p>
<h3>Recent passes</h3>{f"<ul class='plain small'>{passes_rows}</ul>" if passes_rows else "<p class='muted small'>No passes yet.</p>"}
</section>
<section id="backups" aria-labelledby="auto-title"><h2 id="auto-title">Backups</h2>
<form action="/settings/backup" method="post">{hidden("csrf", csrf)}
<fieldset class="choices"><legend>Automatic backups</legend>
<label class="choice"><input type="radio" name="auto_backup" value="on"{checked(values['auto_backup'] == 'on')}> Make an automatic backup each day the app is open (recommended)</label>
<label class="choice"><input type="radio" name="auto_backup" value="off"{checked(values['auto_backup'] == 'off')}> Only when I choose</label></fieldset>
<p><button type="submit">Save</button></p></form>
<p class="muted small">A copy is also made before every app update and before every restore. <a href="/backups">Go to Backups</a></p></section>
{appearance_section(csrf, values)}
<section aria-labelledby="criteria-title"><h2 id="criteria-title">Research criteria</h2>
<p>Criteria version {sequence}, recorded {escape(when(created))}. These are the exact rules from the Data Collection Plan,
confirmed by Void. Changing them needs Void's approval and makes a new version; earlier results keep their version.</p>
<dl class="kv">{rules}</dl></section>
<section aria-labelledby="start-title"><h2 id="start-title">Getting started guide</h2>
<p>The steps on the Overview page are {"shown" if values['onboarding'] == 'show' else "hidden"}.</p>
{_form("/settings/onboarding", csrf, {"onboarding": "hide" if values['onboarding'] == 'show' else "show"},
       "Hide the steps" if values['onboarding'] == 'show' else "Show the steps again", "secondary")}</section>
<section aria-labelledby="about-title"><h2 id="about-title">About this app</h2>
<dl class="kv"><dt>Version</dt><dd>{escape(__version__)}</dd><dt>Data folder</dt><dd><code class="wrap">{escape(folder)}</code></dd>
<dt>Network</dt><dd>Works offline. Only this Mac can open the app.</dd></dl>
<p class="muted small">Updates are delivered as a new app file. Your data folder is separate from the app and is backed
up before an update changes it.</p></section>"""


def _swatch(light: str, dark: str) -> str:
    return (f'<span class="swatch" aria-hidden="true" '
            f'style="background:linear-gradient(135deg,{light} 50%,{dark} 50%)"></span>')


def appearance_section(csrf: str, values: dict) -> str:
    """Settings → Appearance: fixed presets that all keep readable contrast."""
    current = lambda key: values.get(key) if values.get(key) in appearance.CHOICES[key] else appearance.DEFAULTS[key]

    def radios(key: str, options) -> str:
        return "".join(
            f'<label class="choice"><input type="radio" name="{key}" value="{name}"'
            f'{" checked" if current(key) == name else ""}>{swatch}{escape(label)}</label>'
            for name, label, swatch in options)

    strength = current("mark_strength")
    groups = "".join(
        f'<fieldset class="choices"><legend>{escape(group)}</legend>'
        + radios(key, [(name, label, _swatch(*shades[strength])) for name, (label, shades) in appearance.HIGHLIGHTS.items()])
        + "</fieldset>" for key, group in appearance.MARK_KEYS.items())
    return f"""<section id="appearance" aria-labelledby="appearance-title"><h2 id="appearance-title">Appearance</h2>
<p>Choose how Research Collector looks. Every choice keeps text easy to read, in light and in dark.
Colours only: nothing here changes your articles, decisions or counts.</p>
<form action="/settings/appearance" method="post">{hidden("csrf", csrf)}
<fieldset class="choices"><legend>Light or dark</legend>
{radios("theme", [(name, label, "") for name, label in appearance.THEMES.items()])}</fieldset>
<fieldset class="choices"><legend>Main colour</legend>
{radios("accent", [(name, label, _swatch(light[0], dark[0])) for name, (label, light, dark) in appearance.ACCENTS.items()])}
<p class="muted small">For buttons, links and the selected page in the sidebar. Each swatch shows its light and dark shade.</p></fieldset>
<h3>Keyword highlights</h3>
<p class="muted small">The colours that mark matched words when you read an article. Each group needs its own colour.</p>
<fieldset class="choices"><legend>Highlight strength</legend>
{radios("mark_strength", [(name, label, "") for name, label in appearance.STRENGTHS.items()])}</fieldset>
{groups}
<p><button type="submit">Save appearance</button></p></form>
<p class="small"><span class="muted">How the saved settings look:</span>
<span class="legend preview"><mark class="gender">Gender terms</mark><mark class="education">Education terms</mark>
<mark class="geography">Place names</mark></span> <a href="/help">A link</a></p>
{_form("/settings/appearance/reset", csrf, {}, "Use the original colours", "secondary")}</section>"""


# Help ----------------------------------------------------------------------

HELP = """
<section aria-labelledby="h-start"><h2 id="h-start">Getting started</h2>
<ol class="steps">
<li><span class="what"><strong>Save articles.</strong> On <a href="/collect">Collect</a>, add an article link, many links from a CSV
file, or pages you saved from the browser.</span></li>
<li><span class="what"><strong>Add the text.</strong> Import the page you saved from the browser on <a href="/collect#saved-pages">Collect</a>, or download it where a route is permitted.</span></li>
<li><span class="what"><strong>Check articles.</strong> On <a href="/screen">Screen</a>, choose Check articles. This marks terms and
New Brunswick places and finds duplicates. It never decides for you.</span></li>
<li><span class="what"><strong>Screen in two stages.</strong> Initial screening, then full text. An exclusion always needs a reason.</span></li>
<li><span class="what"><strong>Resolve duplicates</strong> on <a href="/duplicates">Duplicates</a>, so each story is counted once.</span></li>
<li><span class="what"><strong>Make reports</strong> on <a href="/reports">Reports</a>: the Word table and the research log.</span></li>
</ol></section>
<section id="saved-pages-help" aria-labelledby="h-saved"><h2 id="h-saved">Pages saved from the browser</h2>
<p>While reading an article, save the page: in Safari choose File › Save As… and the format Page Source (or Web Archive);
in Chrome or Firefox choose Save Page As…. Then, on <a href="/collect#saved-pages">Collect</a>, choose the saved files.
The app reads each page's link, headline, publication date and article text without going online, and shows what it
found before saving anything. Compare the start and end of the text with the page; mark it complete only if it matches.
The page file itself is never kept. Keeping article text needs the outlet's permission to be recorded first; until then,
only the link, headline and date are saved.</p></section>
<section aria-labelledby="h-appearance"><h2 id="h-appearance">Colours and dark mode</h2>
<p>In <a href="/settings#appearance">Settings › Appearance</a> you can choose light or dark (or follow the Mac), the main
colour, and the colours that highlight matched words. Every choice keeps text readable. Choose
<strong>Use the original colours</strong> to go back. Colours never change your data.</p></section>
<section aria-labelledby="h-screen"><h2 id="h-screen">Screening</h2>
<p>Initial screening decides whether an article goes on to full-text screening. Full-text screening decides whether it is
included in the study. An article included at full text gets a permanent research ID such as NB-000001. The ID is never
reused, even if you later undo the decision.</p>
<p>Every decision is kept in the article's history. Undo adds a new entry; it does not erase the old one. To include an
article at full text, its complete text must be saved. If a later revision of the text is saved, the study keeps
counting the revision you included, and the article page offers a comparison.</p></section>
<section aria-labelledby="h-dup"><h2 id="h-dup">Duplicates</h2>
<p>Exact copies are grouped automatically. Possible near copies wait on the Duplicates page for you to confirm or reject.
Each group is counted once, through its representative: the copy with the earliest confirmed publication date, unless
you choose another. If a copy is already included, the app never moves that approval to another copy on its own.</p></section>
<section aria-labelledby="h-coverage"><h2 id="h-coverage">Coverage</h2>
<p>A completed search pass means one route finished searching one period. It does not show that every article from that
period was found. The reference list check measures how many of your own known articles the search finds.</p>
<p>Live collection runs only while the app is open, and only on the routes you turn on in Collect. It reads Global News
and CTV News article text for private study, and only finds links from CBC; CBC articles are never downloaded. It sends
one request at a time to each site, several seconds apart, and obeys each site's robots.txt. If a site refuses access,
the app stops that route and records it; it never tries to get around a block.</p></section>
<section aria-labelledby="h-reports"><h2 id="h-reports">Reports and finalizing</h2>
<p>Before the study period ends on December 31, 2026, every report is labelled preliminary. After it ends, the Reports
page checks that screening is finished, duplicates are resolved, the totals reconcile and a recent backup exists, and
then makes a final snapshot. A snapshot never changes; making another one keeps the earlier one.</p>
<p>The corpus export only includes article text where the route permits keeping and exporting text. Other articles are
listed without their text, with the reason.</p></section>
<section id="shortcuts" aria-labelledby="h-keys"><h2 id="h-keys">Keyboard shortcuts</h2>
<p>On an article page, hold <kbd>Control</kbd> and <kbd>Option</kbd> on a Mac (in Safari, Firefox and Chrome alike), and
press a key below. On Windows or Linux, hold <kbd>Alt</kbd> in Chrome, or <kbd>Alt</kbd> and <kbd>Shift</kbd> in Firefox.</p>
<dl class="kv"><dt><kbd>I</kbd></dt><dd>Include at the current stage</dd><dt><kbd>D</kbd></dt><dd>Defer</dd>
<dt><kbd>X</kbd></dt><dd>Exclude (choose a reason first)</dd><dt><kbd>U</kbd></dt><dd>Undo the last decision</dd>
<dt><kbd>N</kbd></dt><dd>Next article</dd><dt><kbd>P</kbd></dt><dd>Previous article</dd></dl>
<p class="muted small">Shortcuts need the modifier keys, so typing a note never triggers a decision. The next article opens only
after the decision is saved.</p></section>
<section id="browsers" aria-labelledby="h-browsers"><h2 id="h-browsers">Browsers</h2>
<p>Research Collector opens in your default browser. It is designed for <strong>Safari</strong>, and <strong>Firefox</strong>
and <strong>Google Chrome</strong> are supported too. Every page works the same in all three, with no add-ons.</p>
<ul><li><strong>Downloads</strong> (reports, the research log and backups) go to your Downloads folder. Safari may ask
whether to allow downloads from this site the first time: choose Allow. Firefox and Chrome show the file in their
downloads list. Chrome may ask once to allow several downloads: choose Allow.</li>
<li><strong>Opening the app again</strong> from Applications opens a new tab, signed in, in your default browser.
Older tabs keep working.</li>
<li>A copied page address does not work in a different browser, because the app signs in only through Applications.
To switch browsers, make the other one your default and open the app from Applications again.</li></ul></section>
<section aria-labelledby="h-recover"><h2 id="h-recover">If something goes wrong</h2>
<ul>
<li><strong>The page is blank or says the app is not running.</strong> Open Research Collector again from Applications.
If it is already running, it reopens this window.</li>
<li><strong>You closed the browser tab.</strong> The app keeps running. Open it again from Applications or by clicking its
icon in the Dock, or choose Quit in the sidebar (or Quit from its Dock icon) to stop it.</li>
<li><strong>You made a mistake.</strong> Use Undo on the article page. For bigger problems, restore a backup on the
<a href="/backups">Backups</a> page; your current data is saved first.</li>
<li><strong>An error page appears.</strong> Your saved work is safe: changes are only saved when they finish. Go back and
try again. If it keeps happening, note the time and what you did, and tell Vivian. You can also download a
<a href="/help/diagnostics">diagnostics report</a> for her; it leaves out your articles, notes and links.</li>
<li><strong>The disk is full.</strong> Free some space, then make a backup.</li>
</ul></section>
<section aria-labelledby="h-limits"><h2 id="h-limits">Known limits of this version</h2>
<ul><li>Publisher searching and downloading are off until permissions are confirmed.</li>
<li>The duplicate and New Brunswick thresholds have not yet been calibrated on real articles.</li>
<li>Tested on Linux in Safari's engine (WebKit), Firefox and Chrome; Safari itself on Void's Mac is still to be tried.</li></ul></section>
"""


def help_body(query: str = "") -> str:
    """The Help page, or only the sections that mention every word searched for."""
    sections = ["<section" + part for part in HELP.split("<section")[1:]]
    words = query.casefold().split()
    shown = [s for s in sections if all(w in unescape(re.sub(r"<[^>]+>", " ", s)).casefold() for w in words)]
    form = (f'<form action="/help" method="get" role="search" class="row" style="align-items:end">'
            f'<p><label for="help-q">Search help</label><input id="help-q" name="q" value="{escape(query)}"></p>'
            f'<p><button type="submit">Search</button></p></form>')
    if words and not shown:
        result = f"<p role='status'>No help section mentions “{escape(query)}”. <a href='/help'>Show all help</a>.</p>"
    elif words:
        result = (f"<p role='status'>{len(shown)} section{' matches' if len(shown) == 1 else 's match'} "
                  f"“{escape(query)}”. <a href='/help'>Show all help</a>.</p>")
    else:
        result = ""
    return (f"<div class='help'>{form}{result}{''.join(shown)}"
            f"<p class='muted small'>Research Collector version {escape(__version__)}.</p></div>")


def diagnostics_body(text: str) -> str:
    return f"""<p>This is everything in the diagnostics report. Nothing is sent: download it, read it, and pass it to
Vivian only if you want to. It leaves out your articles, headlines, links, text, notes and folder names.</p>
<p><a class="button" href="/help/diagnostics.txt">Download the report</a> <a href="/help">Back to Help</a></p>
<pre class="card" style="white-space:pre-wrap">{escape(text)}</pre>"""


# Reports -------------------------------------------------------------------

def reports_body(csrf: str, totals, checks, snaps, end_text: str, ended: bool, notice: str | None, error: bool) -> str:
    rows = "".join(f"<tr><td>{escape(n)}</td><td class='num'>{a:,}</td><td class='num'>{w:,}</td></tr>"
                   for n, a, w in totals.outlets)
    rows += (f"<tr><td><strong>Total</strong></td><td class='num'><strong>{totals.articles:,}</strong></td>"
             f"<td class='num'><strong>{totals.words:,}</strong></td></tr>")
    recon = (badge("Totals reconcile", "ok") + " <span class='small muted'>The totals equal the included articles in the log.</span>"
             if totals.reconciled else badge("Totals do not reconcile", "bad"))
    problems = "".join(f"<li>{escape(p)}</li>" for p in totals.problems)
    samples = (f"<p class='muted small'>{totals.samples_included} sample article(s) are included but never counted.</p>"
               if totals.samples_included else "")
    check_rows = "".join(
        f"<li>{badge('Passed', 'ok') if c.ok else badge('Needed', 'bad') if c.blocking else badge('Acknowledge', 'warn')}"
        f"<span><strong>{escape(c.title)}</strong><br><span class='small'>{escape(c.detail)}</span>"
        f"{f' <a class=small href={chr(34)}{c.action}{chr(34)}>Go there</a>' if c.action and not c.ok else ''}</span></li>"
        for c in checks)
    snap_rows = "".join(
        f"<tr><td class='mono'>{s.id}</td><td>{badge('Final', 'ok') if s.kind == 'final' else badge('Preliminary', 'warn')}</td>"
        f"<td>{escape(when(s.created_at))}</td><td class='num'>{s.articles:,}</td><td class='num'>{s.words:,}</td>"
        f"<td><a href='/snapshots/{s.id}/outlet-table.docx'>Word table</a> · <a href='/snapshots/{s.id}/corpus.zip'>Corpus ZIP</a> · "
        f"<a href='/snapshots/{s.id}/research-log.xlsx'>Research log (Excel)</a> · "
        f"<a href='/snapshots/{s.id}/research-log.csv'>CSV</a></td></tr>"
        for s in snaps)
    snap_table = (f"<div class='table-wrap'><table><thead><tr><th scope='col'>No.</th><th scope='col'>Kind</th>"
                  f"<th scope='col'>Made</th><th class='num' scope='col'>Articles</th><th class='num' scope='col'>Words</th>"
                  f"<th scope='col'>Files</th></tr></thead><tbody>{snap_rows}</tbody></table></div>"
                  if snap_rows else "<p class='muted small'>No snapshots yet.</p>")
    label = "Final snapshot" if ended else "Final snapshot (after the study period ends)"
    return f"""{notice_html(notice, error)}
<div class="banner"><strong>{"The study period has ended." if ended else "Preliminary."}</strong>
{"Make a final snapshot below for final numbers." if ended else f"The study period ends on {escape(end_text)}. Until then every report is labelled preliminary."}</div>
<section aria-labelledby="totals-title"><h2 id="totals-title">Articles and words by outlet</h2>
<p>Included at full-text screening, one copy per duplicate group, using the words of the version you included.</p>
<div class="table-wrap"><table><thead><tr><th scope="col">Outlet</th><th scope="col" class="num">Articles</th>
<th scope="col" class="num">Words</th></tr></thead><tbody>{rows}</tbody></table></div>
<p>{recon}</p>{f"<ul class='small'>{problems}</ul>" if problems else ""}{samples}
<p><a class="button" href="/reports/outlet-table.docx">Download the Word table</a>
<a class="button secondary" href="/reports/research-log.xlsx">Research log (Excel)</a>
<a class="button secondary" href="/reports/research-log.csv">Research log (CSV)</a></p>
<p class="muted small">Files are saved by your browser, usually to Downloads. Each one says preliminary or final, the date,
the study period and how words are counted. The research log lists every saved article with its decisions and reasons.</p></section>
<section aria-labelledby="final-title"><h2 id="final-title">Finalize</h2>
<p>These checks read your data. A final snapshot needs every red item fixed and a written acknowledgement for any orange one.</p>
<ul class="plain checks">{check_rows}</ul>
<form action="/snapshots/create" method="post">{hidden("csrf", csrf)}
<p><label for="ack">Acknowledgement of limits (needed for a final snapshot)</label>
<textarea id="ack" name="acknowledgement" maxlength="4000" placeholder="For example: which coverage limits remain and why they are acceptable."></textarea></p>
<button type="submit" name="kind" value="preliminary" class="secondary">Make a preliminary snapshot</button>
<button type="submit" name="kind" value="final"{"" if ended else " disabled"}>{escape(label)}</button></form>
<p class="muted small">A snapshot records exactly which articles and versions are counted, with a checksum. It never changes.
Making another one keeps this one.</p></section>
<section aria-labelledby="snaps-title"><h2 id="snaps-title">Snapshots</h2>{snap_table}
<p class="muted small">The corpus ZIP has one text file per included article, named by research ID, and a metadata file.
Text is only included where the route permits keeping and exporting it.</p></section>"""


# Duplicates ----------------------------------------------------------------

def duplicates_body(csrf: str, pairs, groups, notice: str | None) -> str:
    cards = []
    for p in pairs:
        sides = "".join(
            f"<div><p class='small'><a class='mono' href='{article_href(cid)}'>{escape(cid)}</a> · {escape(outlet)} · "
            f"{escape(published or 'No date')} · {count} words</p><p><strong>{escape(headline)}</strong></p>"
            f"<div class='excerpt'>{escape(excerpt) or '<span class=muted>No text</span>'}</div></div>"
            for cid, outlet, headline, published, excerpt, count in p.articles)
        share = p.evidence.get("containment")
        why = (f"{round(p.score * 100)}% of the wording overlaps" + (f"; {round(share * 100)}% of the shorter one is in the other"
               if share is not None else "") if p.method == "near" else
               f"Same text, but published {p.evidence['dates_days_apart']} days apart" if "dates_days_apart" in p.evidence
               else "Same text, but already in different groups")
        cards.append(f"""<section aria-labelledby="pair-{p.candidate_id}"><h2 id="pair-{p.candidate_id}">Possible copy</h2>
<p class="small muted">{escape(why)}.</p><div class="pair">{sides}</div>
<div class="decision-buttons" style="margin-top:10px">{_form("/duplicates/pair", csrf, {"candidate": p.candidate_id, "decision": "confirm"}, "Same story: group them")}
{_form("/duplicates/pair", csrf, {"candidate": p.candidate_id, "decision": "reject"}, "Different stories", "secondary")}</div></section>""")
    group_cards = []
    for g in groups:
        rows = []
        for cid, outlet, headline, published, source, included in g.members:
            is_rep = cid == g.representative
            action = ("" if is_rep else _form("/duplicates/representative", csrf, {"article": cid}, "Make representative", "secondary"))
            remove = (f'<details><summary>Not a copy…</summary><form action="/duplicates/remove" method="post">{hidden("csrf", csrf)}'
                      f'{hidden("article", cid)}<p><label for="why-{escape(cid)}">Why (optional)</label>'
                      f'<input id="why-{escape(cid)}" name="note" maxlength="500"></p>'
                      f'<button type="submit" class="secondary">Remove from the group</button></form></details>')
            rows.append(
                f"<tr><td class='mono'><a href='{article_href(cid)}'>{escape(cid)}</a></td><td>{escape(headline)}<br>"
                f"<span class='muted small'>{escape(outlet)} · {escape(published or 'No date')}"
                f"{'' if source in ('researcher', 'extracted') or not published else ' (unconfirmed)'}</span></td>"
                f"<td>{badge('Represents the group', 'ok') if is_rep else ''} {badge('Included', 'accent') if included else ''}</td>"
                f"<td>{action}{remove}</td></tr>")
        need = "" if g.representative else ("<p role='alert'>Choose which copy represents this group. Until then, none of its copies can be "
                                            "included at full text.</p>")
        basis = {"earliest_date": "chosen automatically: earliest confirmed date", "researcher": "chosen by you"}.get(g.basis or "", "")
        group_cards.append(f"""<section aria-labelledby="group-{g.group_id}"><h2 id="group-{g.group_id}">Group {g.group_id}</h2>
<p class="small muted">{len(g.members)} copies{f"; representative {escape(basis)}" if basis else ""}. Only the representative can be counted.</p>{need}
<div class="table-wrap"><table><thead><tr><th scope="col">ID</th><th scope="col">Article</th><th scope="col">Status</th>
<th scope="col">Actions</th></tr></thead><tbody>{"".join(rows)}</tbody></table></div></section>""")
    pairs_html = "".join(cards) or ("<section><h2>Possible copies</h2><div class='empty'><strong>Nothing to review</strong>"
                                    "Choose Check articles on the Screen page to look for duplicates.</div></section>")
    groups_html = "".join(group_cards) or "<section><h2>Groups</h2><p class='muted small'>No duplicate groups yet.</p></section>"
    return f"""{notice_html(notice)}
<p class="lede">Copies of the same story are counted once. Exact copies are grouped automatically; possible near copies
wait here for you.</p>
<h2 class="small muted" style="margin:18px 0 8px">Waiting for you ({len(pairs)})</h2>{pairs_html}
<h2 class="small muted" style="margin:18px 0 8px">Groups ({len(groups)})</h2>{groups_html}"""


# Library -------------------------------------------------------------------

def library_body(filters, hits, total, outlets, years, terms, per_page: int) -> str:
    def select(name, label, choices, current):
        opts = "".join(f'<option value="{escape(v)}"{" selected" if v == current else ""}>{escape(t)}</option>'
                       for v, t in [("", "Any")] + list(choices))
        return f'<p><label for="f-{name}">{label}</label><select id="f-{name}" name="{name}">{opts}</select></p>'

    form = f"""<form action="/library" method="get" class="card" role="search">
<div class="filters"><p style="grid-column:1/-1"><label for="f-q">Search headlines, links and text</label>
<input id="f-q" name="q" type="search" value="{escape(filters.q)}" maxlength="200"></p>
{select("outlet", "Outlet", outlets, filters.outlet)}{select("year", "Year", [(y, y) for y in years], filters.year)}
{select("state", "Status", list(QUEUES.items()), filters.state)}{select("term", "Matched term", [(t, t) for t in terms], filters.term)}
<p style="grid-column:1/-1"><button type="submit">Search</button> <a class="button secondary" href="/library">Clear</a></p></div></form>"""
    rows = "".join(
        f"<tr><td class='mono'><a href='{article_href(h.row.collection_id)}'>{escape(h.row.collection_id)}</a></td>"
        f"<td><a href='{article_href(h.row.collection_id)}'>{escape(h.row.headline or UNTITLED)}</a>"
        f"{f'<div class=small>{h.excerpt}</div>' if h.excerpt else ''}</td><td>{escape(h.row.outlet)}</td>"
        f"<td class='mono'>{escape(h.row.published or '—')}</td><td>{escape(QUEUES[h.row.queue])}"
        f"{'<br>' + status_badge(h.row.status) if h.row.status else ''}</td>"
        f"<td class='mono'>{escape(h.row.research_id or '')}</td></tr>"
        for h in hits)
    table = (f"<div class='table-wrap'><table><caption>{total} article{'' if total == 1 else 's'} found</caption><thead><tr>"
             "<th scope='col'>ID</th><th scope='col'>Article</th><th scope='col'>Outlet</th><th scope='col'>Published</th>"
             f"<th scope='col'>Status</th><th scope='col'>Research ID</th></tr></thead><tbody>{rows}</tbody></table></div>"
             if hits else "<div class='empty'><strong>No articles found</strong>Try fewer filters or other words.</div>")
    pages = max(1, -(-total // per_page))
    pager = ""
    if pages > 1:
        def link(n, text):
            query = {k: v for k, v in vars(filters).items() if v and k != "page"}
            query["page"] = n
            return f'<a class="button secondary" href="/library?{escape(urlencode(query))}">{text}</a>'
        pager = (f"<div class='pager'>{link(filters.page - 1, '← Previous') if filters.page > 1 else ''}"
                 f"<span class='pos'>Page {filters.page} of {pages}</span>"
                 f"{link(filters.page + 1, 'Next →') if filters.page < pages else ''}</div>")
    return f"{form}<section aria-labelledby='results-title'><h2 id='results-title'>Articles</h2>{table}{pager}</section>"


def compare_body(cid: str, revisions: list[int], a: int, b: int, html: str, removed: int, added: int, queue: str) -> str:
    def picker(name, current):
        opts = "".join(f'<option value="{r}"{" selected" if r == current else ""}>Revision {r}</option>' for r in revisions)
        return f'<p><label for="c-{name}">{"Earlier" if name == "a" else "Later"}</label><select id="c-{name}" name="{name}">{opts}</select></p>'

    queue_field = hidden("queue", queue) if queue else ""
    return f"""<form action="/screen/{quote(cid)}/compare" method="get" class="card"><div class="filters">
{picker("a", a)}{picker("b", b)}{queue_field}<p><button type="submit">Compare</button>
<a class="button secondary" href="{article_href(cid, queue or None)}">Back to the article</a></p></div></form>
<section aria-labelledby="diff-title"><h2 id="diff-title">Revision {a} compared with revision {b}</h2>
<p class="small"><del>Struck out</del> words are only in revision {a}. <ins>Underlined</ins> words are only in revision {b}.
{removed} removed, {added} added.</p><div class="diff">{html or "<p class='muted'>The two revisions have the same text.</p>"}</div></section>"""


# Overview onboarding -------------------------------------------------------

def onboarding_card(csrf: str, steps: list[tuple[str, str, bool]]) -> str:
    done = sum(1 for _, _, ok in steps if ok)
    items = "".join(f"<li class='{'done' if ok else ''}'><span class='what'>{text}</span></li>" for text, _, ok in steps)
    return f"""<section aria-labelledby="steps-title"><h2 id="steps-title">Getting started · {done} of {len(steps)} done</h2>
<ol class="steps">{items}</ol>
{_form("/settings/onboarding", csrf, {"onboarding": "hide"}, "Hide these steps", "secondary")}
<span class="muted small">You can show them again in Settings, and the <a href="/help">Help</a> page has the full guide.</span></section>"""
