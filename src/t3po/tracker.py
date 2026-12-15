"""Generic markdown-table to interactive HTML tracker renderer (Ledger style, zero CDN)."""

from __future__ import annotations

import datetime as dt
import html
import re
from pathlib import Path
from typing import Any

from .core import read_text, unfenced_lines, write_atomic
from .dashboard import CSS as BASE_CSS
from .dashboard import SAFE_HREF_RE

_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_BARE_URL_RE = re.compile(r"(?<!['\"(])(https?://[^\s<>\)]+)")
_SEP_CELL_RE = re.compile(r"^:?-{2,}:?$")

TRACKER_EXTRA_CSS = """
.tr-controls{display:flex;gap:8px;align-items:center;margin:0 0 12px;flex-wrap:wrap}
.tr-search{
  flex:1 1 200px;max-width:340px;padding:5px 8px;font:12.5px var(--font-sans,system-ui,sans-serif);
  color:var(--foreground,var(--_ink));background:var(--card,var(--_card));
  border:1px solid var(--border,var(--_line));border-radius:4px;
}
.tr-pills{display:flex;gap:4px;flex-wrap:wrap}
.tr-pill{
  padding:3px 8px;font:600 11px var(--font-mono,monospace);cursor:pointer;
  color:var(--muted-foreground,var(--_mut));background:var(--secondary,var(--_sec));
  border:1px solid var(--border,var(--_line));border-radius:3px;
}
.tr-pill.active{
  color:var(--primary,var(--_acc));
  border-color:color-mix(in srgb,var(--primary,var(--_acc)) 50%,transparent);
  background:color-mix(in srgb,var(--primary,var(--_acc)) 12%,transparent);
}
table.ledger th.sortable{cursor:pointer;user-select:none}
table.ledger th.sortable:hover{color:var(--foreground,var(--_ink))}
tr.hidden{display:none}
"""


def parse_markdown_tables(md_text: str) -> list[dict[str, Any]]:
    """Extract all GFM tables (ignoring code fences) along with their nearest heading."""
    tables: list[dict[str, Any]] = []
    heading = ""
    lines = list(unfenced_lines(md_text))
    i = 0
    while i < len(lines):
        ln = lines[i].strip()
        if ln.startswith("#"):
            heading = ln.lstrip("#").strip()
            i += 1
            continue
        if "|" in ln and i + 1 < len(lines):
            nxt = lines[i + 1].strip()
            hdr = _split_row(ln)
            sep = _split_row(nxt)
            if hdr and len(hdr) == len(sep) and all(_SEP_CELL_RE.match(c) for c in sep):
                rows: list[list[str]] = []
                i += 2
                while i < len(lines) and "|" in lines[i]:
                    row = _split_row(lines[i])
                    if not row:
                        break
                    # Pad/truncate to header length
                    if len(row) < len(hdr):
                        row.extend([""] * (len(hdr) - len(row)))
                    rows.append(row[: len(hdr)])
                    i += 1
                tables.append({"heading": heading or f"Table {len(tables) + 1}", "headers": hdr, "rows": rows})
                continue
        i += 1
    return tables


def _split_row(line: str) -> list[str]:
    s = line.strip()
    if not s or "|" not in s:
        return []
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def _render_cell(raw: str) -> str:
    """Safely render markdown links & bare http(s) URLs inside an escaped cell."""
    out: list[str] = []
    pos = 0
    for m in _MD_LINK_RE.finditer(raw):
        out.append(_linkify_plain(raw[pos : m.start()]))
        label, href = m.group(1), m.group(2).strip()
        if SAFE_HREF_RE.match(href):
            out.append(f"<a href='{html.escape(href, quote=True)}'>{html.escape(label)} ↗</a>")
        else:
            out.append(html.escape(label))
        pos = m.end()
    out.append(_linkify_plain(raw[pos:]))
    return "".join(out)


def _linkify_plain(text: str) -> str:
    parts: list[str] = []
    pos = 0
    for m in _BARE_URL_RE.finditer(text):
        parts.append(html.escape(text[pos : m.start()]))
        u = m.group(1).rstrip(".,;)")
        if SAFE_HREF_RE.match(u):
            host = u.split("//", 1)[1].split("/", 1)[0]
            parts.append(f"<a href='{html.escape(u, quote=True)}'>{html.escape(host)} ↗</a>")
        else:
            parts.append(html.escape(u))
        pos = m.end()
    parts.append(html.escape(text[pos:]))
    return "".join(parts)


def _status_badge(val: str) -> str:
    low = val.strip().lower()
    cls = ""
    if any(k in low for k in ("done", "ok", "live", "active", "keep", "pass", "green")):
        cls = "ok"
    elif any(k in low for k in ("warn", "review", "pending", "hold", "shadow", "waiting")):
        cls = "warn"
    elif any(k in low for k in ("fail", "error", "blocked", "remove", "urgent", "dead")):
        cls = "bad"
    return f"<span class='badge {cls}'>{html.escape(val.strip())}</span>"


def _is_numeric_col(rows: list[list[str]], idx: int) -> bool:
    vals = [r[idx].strip() for r in rows if r[idx].strip() and r[idx].strip() not in ("—", "-")]
    if not vals:
        return False
    return all(re.match(r"^[+-−$€£]?\d[\d,.]*%?$", v) for v in vals)


def render_tracker_html(
    md_text: str,
    *,
    title: str = "Tracker",
    generated: str | None = None,
) -> str:
    e = html.escape
    tables = parse_markdown_tables(md_text)
    stamp = generated or dt.datetime.now().strftime("%a %d %b %H:%M")
    total_rows = sum(len(t["rows"]) for t in tables)

    sections_html: list[str] = []
    for t_idx, tbl in enumerate(tables):
        headers = tbl["headers"]
        rows = tbl["rows"]
        status_col = next(
            (i for i, h in enumerate(headers) if h.strip().lower() in ("status", "state", "decision")), None
        )
        num_cols = {i for i in range(len(headers)) if _is_numeric_col(rows, i)}

        statuses: list[str] = []
        if status_col is not None:
            for r in rows:
                sv = r[status_col].strip()
                if sv and sv not in statuses:
                    statuses.append(sv)

        controls = [f"<div class='tr-controls' data-table='t{t_idx}'>"]
        controls.append(f"<input class='tr-search' type='search' placeholder='Filter rows…' data-search='t{t_idx}'>")
        if statuses:
            controls.append("<div class='tr-pills'>")
            controls.append(
                f"<button type='button' class='tr-pill active' data-status='' data-target='t{t_idx}'>All</button>"
            )
            for sv in statuses[:10]:
                controls.append(
                    f"<button type='button' class='tr-pill' data-status='{e(sv.lower(), quote=True)}' data-target='t{t_idx}'>{e(sv)}</button>"
                )
            controls.append("</div>")
        controls.append("</div>")

        ths = "".join(
            f"<th class='sortable{' num' if i in num_cols else ''}' data-col='{i}' data-target='t{t_idx}'>{e(h)}</th>"
            for i, h in enumerate(headers)
        )
        trs: list[str] = []
        for r in rows:
            st_attr = e(r[status_col].strip().lower(), quote=True) if status_col is not None else ""
            tds = []
            for i, cell in enumerate(r):
                if i == status_col and cell.strip():
                    tds.append(f"<td>{_status_badge(cell)}</td>")
                elif i in num_cols:
                    tds.append(f"<td class='num'>{e(cell)}</td>")
                else:
                    tds.append(f"<td>{_render_cell(cell)}</td>")
            trs.append(f"<tr data-status='{st_attr}'>{''.join(tds)}</tr>")

        body = (
            "".join(controls)
            + f"<table class='ledger' id='t{t_idx}'><thead><tr>{ths}</tr></thead><tbody>{''.join(trs)}</tbody></table>"
        )
        sections_html.append(
            f"<div class='t3po-section'><div class='t3po-sec-head'>"
            f"<h2 class='t3po-sec-title'>{e(tbl['heading'])}</h2>"
            f"<span class='t3po-sec-note'>{len(rows)} row(s)</span></div>{body}</div>"
        )

    if not sections_html:
        sections_html.append("<p class='t3po-decisions-empty'>No markdown tables found in source file.</p>")

    js = r"""
<script>
(function(){
  function apply(tid){
    var tbl=document.getElementById(tid); if(!tbl) return;
    var q=(document.querySelector('[data-search="'+tid+'"]')?.value||'').trim().toLowerCase();
    var active=document.querySelector('.tr-pill.active[data-target="'+tid+'"]');
    var st=active?(active.getAttribute('data-status')||''):'';
    tbl.querySelectorAll('tbody tr').forEach(function(tr){
      var okSt=!st || (tr.getAttribute('data-status')||'')===st;
      var okQ=!q || tr.textContent.toLowerCase().indexOf(q)!==-1;
      tr.classList.toggle('hidden', !(okSt && okQ));
    });
  }
  document.querySelectorAll('.tr-search').forEach(function(inp){
    inp.addEventListener('input', function(){ apply(inp.getAttribute('data-search')); });
  });
  document.querySelectorAll('.tr-pill').forEach(function(btn){
    btn.addEventListener('click', function(){
      var tid=btn.getAttribute('data-target');
      document.querySelectorAll('.tr-pill[data-target="'+tid+'"]').forEach(function(b){b.classList.remove('active');});
      btn.classList.add('active'); apply(tid);
    });
  });
  document.querySelectorAll('th.sortable').forEach(function(th){
    th.addEventListener('click', function(){
      var tid=th.getAttribute('data-target'), col=+th.getAttribute('data-col');
      var tb=document.querySelector('#'+tid+' tbody'); if(!tb) return;
      var asc=th.getAttribute('data-dir')!=='asc'; th.setAttribute('data-dir', asc?'asc':'desc');
      var rows=Array.from(tb.querySelectorAll('tr'));
      var numRe=/^[+\-\u2212$\u20ac\u00a3]?\d[\d,.]*%?$/;
      rows.sort(function(a,b){
        var av=(a.children[col]?.textContent||'').trim(), bv=(b.children[col]?.textContent||'').trim();
        var cmp;
        if(numRe.test(av) && numRe.test(bv)){
          var an=parseFloat(av.replace(/\u2212/g,'-').replace(/[^0-9.-]/g,''));
          var bn=parseFloat(bv.replace(/\u2212/g,'-').replace(/[^0-9.-]/g,''));
          cmp=an-bn;
        } else {
          cmp=av.localeCompare(bv,undefined,{numeric:true,sensitivity:'base'});
        }
        return asc?cmp:-cmp;
      });
      rows.forEach(function(r){tb.appendChild(r);});
    });
  });
})();
</script>
"""

    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>{e(title)}</title><style>{BASE_CSS}{TRACKER_EXTRA_CSS}</style></head><body>"
        f"<div class='t3po-wrap'><div class='t3po-head'><h1 class='t3po-title'>{e(title)}</h1>"
        f"<span class='t3po-scope'>{e(stamp)} · {total_rows} item(s)</span></div>"
        f"{''.join(sections_html)}</div>{js}</body></html>"
    )


def render_tracker_file(input_md: Path | str, output_html: Path | str, *, title: str | None = None) -> Path:
    src = Path(input_md)
    text = read_text(src)
    page_title = title or src.stem.replace("-", " ").replace("_", " ").title()
    rendered = render_tracker_html(text, title=page_title)
    out = Path(output_html)
    write_atomic(out, rendered)
    return out
