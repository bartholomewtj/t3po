"""Generalized lean digest & compact full dashboard renderer for t3po.

Uses T3 Code's theme CSS variables seamlessly when displayed via `html_render`, with Ledger-style
light and dark fallbacks (petrol-steel hue, system fonts, zero external CDNs) when viewed standalone.
"""
from __future__ import annotations

import datetime as dt
import html
import json
import re
import urllib.parse
from pathlib import Path
from typing import Any

from . import bus
from .config import load_config, now_local, router_name as cfg_router_name, router_slug as cfg_router_slug, router_state_dir
from .core import normalize_hhmm, parse_registry, read_text, sections, write_atomic

DESK_STALE_DAYS = 7
FULL_POINTS = 2
SEEN_KEEP_DAYS = 14
DUE_DAYS = 2

BADGE_CLS = {"needs-you": "warn", "failed": "bad", "running": "acc", "new": "acc"}
STATE_LABEL = {"needs-you": "Needs you", "running": "Running", "idle": "Idle", "unknown": ""}
SAFE_HREF_RE = re.compile(r"^https?://", re.I)
URL_RE = re.compile(r"https?://[^\s)`>\]]+")
LONG_ID_RE = re.compile(r"`[0-9a-fA-F:._-]{12,}`|\b[0-9a-f]{16,}\b")
ISO_DATE_RE = re.compile(r"\b(20\d\d)-(\d\d)-(\d\d)\b")
NOISE_RE = re.compile(r"framework re-read|re-read done|refresh check|shared rules updated", re.I)
MONTHS = {
    m: i
    for i, m in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"),
        1,
    )
}
_MON_PAT = (
    r"(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?|"
    r"Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?"
)
DATE_WORDS_RE = re.compile(
    r"\b(?:(?P<d1>\d{1,2})(?:st|nd|rd|th)?\s+" + _MON_PAT.replace("(Jan", "(?P<m1>Jan", 1) + r"(?:,?\s+(?P<y1>20\d\d))?\b"
    r"|" + _MON_PAT.replace("(Jan", "(?P<m2>Jan", 1) + r"\s+(?P<d2>\d{1,2})(?:st|nd|rd|th)?\b(?:,?\s+(?P<y2>20\d\d)\b)?)",
    re.I,
)

# Ledger-style CSS: T3 theme tokens first, clean petrol-steel (--h 215) light/dark fallbacks standalone.
CSS = """
:root{
  color-scheme:light dark;
  --_paper:#f9fafb;--_card:#ffffff;--_sec:#f1f3f5;--_line:#dfe3e8;
  --_ink:#1c2128;--_mut:#57606a;--_acc:#1d5fa7;--_ok:#1a7f37;--_warn:#9a6700;--_bad:#cf222e;
}
@media (prefers-color-scheme:dark){
  :root:not([data-mode="light"]){
    --_paper:#16191e;--_card:#1f242c;--_sec:#262c36;--_line:#323a46;
    --_ink:#e6edf3;--_mut:#9aa5b4;--_acc:#6cb6ff;--_ok:#56d364;--_warn:#e3b341;--_bad:#f85149;
  }
}
:root[data-mode="dark"]{
  --_paper:#16191e;--_card:#1f242c;--_sec:#262c36;--_line:#323a46;
  --_ink:#e6edf3;--_mut:#9aa5b4;--_acc:#6cb6ff;--_ok:#56d364;--_warn:#e3b341;--_bad:#f85149;
}
*{box-sizing:border-box}
html,body{margin:0;padding:0}
.t3po-wrap{
  width:100%;
  font-family:var(--font-sans,"Segoe UI Variable Text","Segoe UI",-apple-system,BlinkMacSystemFont,system-ui,sans-serif);
  font-size:13px;line-height:1.45;
  color:var(--foreground,var(--_ink));
}
.t3po-head{
  display:flex;align-items:baseline;justify-content:space-between;gap:12px;
  padding-bottom:8px;border-bottom:1.5px solid var(--foreground,var(--_ink));
  margin-bottom:16px;flex-wrap:wrap;
}
.t3po-title{margin:0;font-size:15px;font-weight:650;letter-spacing:-.01em;color:var(--foreground,var(--_ink))}
.t3po-scope{
  font-family:var(--font-mono,"Cascadia Mono",ui-monospace,SFMono-Regular,Menlo,Consolas,monospace);
  font-size:11.5px;color:var(--muted-foreground,var(--_mut));font-variant-numeric:tabular-nums;
}
.t3po-section{margin-bottom:16px}.t3po-section:last-child{margin-bottom:0}
.t3po-sec-head{display:flex;align-items:baseline;justify-content:space-between;gap:8px;margin:0 0 6px}
.t3po-sec-title{margin:0;font-size:13px;font-weight:650;color:var(--foreground,var(--_ink))}
.t3po-sec-note{font-size:11.5px;color:var(--muted-foreground,var(--_mut))}
table.ledger{width:100%;border-collapse:collapse;font-size:12.5px;line-height:1.35}
table.ledger th{
  font-size:10.5px;font-weight:600;letter-spacing:.06em;text-transform:uppercase;
  color:var(--muted-foreground,var(--_mut));text-align:left;padding:5px 8px 5px 0;
  border-bottom:1px solid var(--foreground,var(--_ink));white-space:nowrap;
}
table.ledger th.num,table.ledger td.num{text-align:right;padding-right:10px;padding-left:10px}
table.ledger th.num:first-child,table.ledger td.num:first-child{padding-left:0}
table.ledger th.num:last-child,table.ledger td.num:last-child{padding-right:0}
table.ledger td{
  padding:6px 8px 6px 0;border-bottom:1px solid var(--border,var(--_line));
  vertical-align:top;color:var(--foreground,var(--_ink));overflow-wrap:anywhere;
}
table.ledger td.num{
  font-family:var(--font-mono,"Cascadia Mono",ui-monospace,SFMono-Regular,Menlo,Consolas,monospace);
  font-size:12px;font-variant-numeric:tabular-nums;white-space:nowrap;
}
table.ledger td.mut{color:var(--muted-foreground,var(--_mut))}
.badge{
  display:inline-block;
  font-family:var(--font-mono,"Cascadia Mono",ui-monospace,SFMono-Regular,Menlo,Consolas,monospace);
  font-size:10.5px;font-weight:600;letter-spacing:.03em;padding:1px 6px;border-radius:3px;
  white-space:nowrap;border:1px solid var(--border,var(--_line));
  color:var(--foreground,var(--_ink));background:var(--secondary,var(--_sec));
}
.badge.ok{color:var(--success,var(--_ok));border-color:color-mix(in srgb,var(--success,var(--_ok)) 45%,transparent);background:color-mix(in srgb,var(--success,var(--_ok)) 12%,transparent)}
.badge.warn{color:var(--warning,var(--_warn));border-color:color-mix(in srgb,var(--warning,var(--_warn)) 45%,transparent);background:var(--warning-surface,color-mix(in srgb,var(--warning,var(--_warn)) 14%,transparent))}
.badge.bad{color:var(--destructive,var(--_bad));border-color:color-mix(in srgb,var(--destructive,var(--_bad)) 45%,transparent);background:var(--destructive-surface,color-mix(in srgb,var(--destructive,var(--_bad)) 14%,transparent))}
.badge.acc{color:var(--primary,var(--accent,var(--_acc)));border-color:color-mix(in srgb,var(--primary,var(--accent,var(--_acc))) 48%,transparent);background:var(--accent-surface,color-mix(in srgb,var(--primary,var(--accent,var(--_acc))) 12%,transparent))}
.rows{display:grid;grid-template-columns:1fr;gap:0 16px}
@media (min-width:600px){.rows{grid-template-columns:minmax(0,1fr) minmax(0,1fr)}}
.row{border-bottom:1px solid var(--border,var(--_line));border-left:3px solid transparent;padding:6px 0 6px 8px;min-width:0}
.row.needs-you{border-left-color:var(--warning,var(--_warn))}
.row.failed{border-left-color:var(--destructive,var(--_bad))}
.row.running{border-left-color:var(--primary,var(--_acc))}
.t{display:flex;align-items:baseline;gap:6px;flex-wrap:wrap}
.t b{font-size:13px;font-weight:650}
.t .lk{margin-left:auto;display:flex;gap:8px}
.t3po-wrap a{color:var(--primary,var(--_acc));text-decoration:none;font-size:12px}
.t3po-wrap a:hover{text-decoration:underline}
.do{font-weight:600;overflow-wrap:anywhere}.do a{font-weight:400}
.why{color:var(--muted-foreground,var(--_mut));font-size:12px;font-weight:400}
.hl{overflow-wrap:anywhere;font-size:12.5px}
.more{font-size:11px;color:var(--muted-foreground,var(--_mut));cursor:help}
.fail{color:var(--destructive,var(--_bad));font-size:12.5px}
.quiet{font-size:11.5px;color:var(--muted-foreground,var(--_mut));margin-top:6px}
ul.op{list-style:none;margin:2px 0 0;padding-left:0;font-size:12px}
ul.op li{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
ul.op li::before{content:"• ";color:var(--muted-foreground,var(--_mut))}
ul.op li+li{color:var(--muted-foreground,var(--_mut))}
ul.op li.more::before{content:""}
.t3po-decisions-box{
  background:var(--card,var(--_card));
  border:1px solid var(--border,var(--_line));
  border-left:3px solid var(--warning,var(--_warn));
  border-radius:var(--radius,6px);
  padding:14px 16px;
}
.t3po-decisions-head{display:flex;align-items:baseline;justify-content:space-between;gap:8px;margin:0 0 8px}
.t3po-decisions-title{margin:0;font-size:12.5px;font-weight:650;color:var(--foreground,var(--_ink))}
.t3po-decisions-empty{margin:0;font-size:12.5px;color:var(--muted-foreground,var(--_mut))}
"""


def _plain(s: str) -> str:
    s = LONG_ID_RE.sub("", s or "")
    s = re.sub(r"\[([^\]]+)\]\(t3-thread:[^)]+\)\s*$", "", s)
    s = re.sub(r"`([^`]*)`", r"\1", s)
    s = re.sub(r"\*\*([^*]*)\*\*", r"\1", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    return re.sub(r"\s{2,}", " ", s).strip()


def _clip(s: str, n: int = 150) -> str:
    p = _plain(s)
    return p if len(p) <= n else p[: n - 1].rsplit(" ", 1)[0] + "…"


def _thread_link(cfg: dict[str, Any], tid: str) -> str | None:
    env_id = str(((cfg.get("t3") or {}).get("env_id")) or "").strip()
    if not env_id or not tid:
        return None
    app_url = str(((cfg.get("t3") or {}).get("app_url")) or "https://app.t3.codes").rstrip("/")
    return f"{app_url}/threads/{urllib.parse.quote(env_id, safe='')}/{urllib.parse.quote(tid, safe='')}"


def _todo_pattern(cfg: dict[str, Any]) -> re.Pattern[str]:
    owner = cfg.get("owner") or {}
    prefixes = ["Action:"]
    custom_pref = str(owner.get("todo_prefix") or "").strip()
    if custom_pref:
        prefixes.append(custom_pref if custom_pref.endswith(":") else custom_pref + ":")
    oname = str(owner.get("name") or "").strip()
    if oname:
        prefixes.append(f"{oname}:")
    pat = "|".join(re.escape(p) for p in dict.fromkeys(prefixes))
    return re.compile(rf"^(?:{pat})\s*", re.I)


def _parse_step(raw: str, todo_re: re.Pattern[str]) -> dict[str, Any]:
    links: list[dict[str, str]] = []
    seen_u: set[str] = set()
    for u in URL_RE.findall(raw):
        u = u.rstrip(".,;)")
        if u not in seen_u and SAFE_HREF_RE.match(u):
            seen_u.add(u)
            host = u.split("//", 1)[1].split("/", 1)[0]
            links.append({"label": host, "href": u})
    cleaned = todo_re.sub("", _plain(raw)).strip()
    cleaned = URL_RE.sub("", cleaned).strip(" —-·")
    parts = re.split(r"\s+[—–-]\s+|\s+·\s+", cleaned, maxsplit=1)
    do_txt = parts[0].strip() if parts else cleaned
    detail = parts[1].strip() if len(parts) > 1 else ""
    return {"do": do_txt or cleaned, "detail": detail, "links": links}


def _extract_dates(text: str, today: dt.date) -> list[dt.date]:
    found: list[dt.date] = []
    for m in ISO_DATE_RE.finditer(text):
        try:
            found.append(dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
        except ValueError:
            pass
    for m in DATE_WORDS_RE.finditer(text):
        d_s = m.group("d1") or m.group("d2")
        m_s = (m.group("m1") or m.group("m2") or "")[:3].lower()
        y_s = m.group("y1") or m.group("y2")
        if d_s and m_s in MONTHS:
            yr = int(y_s) if y_s else today.year
            try:
                cand = dt.date(yr, MONTHS[m_s], int(d_s))
                if not y_s and (cand - today).days < -180:
                    cand = dt.date(yr + 1, MONTHS[m_s], int(d_s))
                found.append(cand)
            except ValueError:
                pass
    return found


_SEP_CELL_RE = re.compile(r"^:?-{2,}:?$")


def _parse_pending_decisions(root: Path) -> list[dict[str, str]]:
    p = root / "shared" / "pending-decisions.md"
    if not p.is_file():
        return []
    out: list[dict[str, str]] = []
    for line in read_text(p).splitlines():
        s = line.strip()
        if not s.startswith("|") or s.startswith("| # ") or s.startswith("| Decision") or s.startswith("|---"):
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if not cells or all(_SEP_CELL_RE.match(c) for c in cells):
            continue
        if len(cells) >= 4:
            # Support either `| # | Decision | From | Deadline | Options |` or 4-col table
            if cells[0].isdigit() and len(cells) >= 5:
                dec, frm, dl, opts = cells[1], cells[2], cells[3], cells[4]
            elif cells[0] == "#":
                continue
            else:
                dec, frm, dl, opts = cells[0], cells[1], cells[2], cells[3]
            if dec and dec.lower() not in ("none", "—", "-") and not _SEP_CELL_RE.match(dec):
                out.append({"decision": _plain(dec), "from": _plain(frm), "deadline": _plain(dl), "options": _plain(opts)})
    return out


def _desk_updated_date(text: str) -> str:
    m = re.search(r"updated[:\s]+(20\d\d-\d\d-\d\d)", text, re.I)
    return m.group(1) if m else "?"


def _load_seen(path: Path) -> dict[str, str]:
    try:
        d = json.loads(read_text(path))
        return {k: str(v) for k, v in d.items()} if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _morning_slot(cfg: dict[str, Any]) -> str:
    slots = (cfg.get("scheduler") or {}).get("digest_slots") or []
    times: list[str] = []
    for s in slots:
        if isinstance(s, dict) and s.get("time"):
            try:
                times.append(normalize_hhmm(str(s["time"])))
            except ValueError:
                pass
    return min(times) if times else "08:30"


def build_model(
    root: Path | str,
    *,
    title: str = "t3po dashboard",
    status_data: dict[str, Any] | None = None,
    status_file: Path | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    r = Path(root)
    cfg = load_config(r)
    rslug = cfg_router_slug(cfg)
    t = now if now is not None else now_local(cfg)
    today = t.date()
    todo_re = _todo_pattern(cfg)
    state_dir = router_state_dir(r, cfg)

    if status_data is not None:
        botd_data = status_data
    else:
        sf = status_file if status_file is not None else (state_dir / "botd-status.json")
        try:
            botd_data = json.loads(read_text(sf))
        except (OSError, ValueError):
            botd_data = {}

    reg = parse_registry(r / "registry.md")
    by_folder = {str(b.get("folder") or "").lower(): b for b in botd_data.get("bots", [])}
    st_map = botd_data.get("threadStatus") or {}
    folder_to_name = {row["folder"].lower(): row["name"] for row in reg}

    # Unsent bus digest items & probe summaries
    bus_err = ""
    bus_digest_rows: list[dict[str, Any]] = []
    bus_probes: dict[str, list[dict[str, Any]]] = {}
    try:
        bus_digest_rows = bus.unsent_digest_rows(r)
        c_ro = bus.connect(bus.db_path(r), readonly=True)
        if c_ro is not None:
            try:
                for row in c_ro.execute(
                    "SELECT probe_id, bot, last_run_at, last_status, last_summary FROM probe_state ORDER BY probe_id"
                ).fetchall():
                    bus_probes.setdefault(str(row["bot"]).lower(), []).append(dict(row))
            finally:
                c_ro.close()
    except Exception as e:  # noqa: BLE001
        bus_err = f"Bus database unreadable ({type(e).__name__})"

    queued: dict[str, list[str]] = {}
    system_queued: list[str] = []
    worker_folders = {row["folder"].lower() for row in reg if row["folder"].lower() != rslug}
    settled_names: list[str] = []
    bus_items_manifest: list[dict[str, Any]] = []
    for row in bus_digest_rows:
        bus_items_manifest.append({"id": row["id"], "revision": int(row["revision"])})
        if row["kind"] == "settled":
            lbl = str(row.get("headline") or row.get("subject") or "").replace("Settled:", "").strip()
            for part in lbl.split(","):
                p = part.strip()
                if p and p not in settled_names:
                    settled_names.append(p)
            continue
        frm = str(row.get("from_bot") or "").lower()
        hl = str(row.get("headline") or row.get("subject") or "").strip()
        if not hl:
            continue
        if frm in worker_folders:
            key_name = folder_to_name.get(frm, frm)
            queued.setdefault(key_name, []).append(hl)
        else:
            prefix = f"{frm}: " if frm not in (rslug, "") else ""
            system_queued.append(f"{prefix}{hl}")

    tiles: list[dict[str, Any]] = []
    for row in reg:
        folder = row["folder"].lower()
        if folder == rslug:
            continue
        desk_path = state_dir / "desk" / f"{folder}.md"
        desk_txt = read_text(desk_path) if desk_path.is_file() else ""
        sec = sections(desk_txt) if desk_txt else {}
        desk_date = _desk_updated_date(desk_txt) if desk_txt else "?"
        desk_stale = False
        if desk_date != "?":
            try:
                dd = dt.date.fromisoformat(desk_date)
                desk_stale = (today - dd).days > DESK_STALE_DAYS
            except ValueError:
                desk_stale = True

        open_items = sec.get("Open requests", [])
        needs = [_parse_step(x, todo_re) for x in open_items if todo_re.match(x)]
        todos = [{"raw": x, "step": _parse_step(x, todo_re)} for x in open_items if todo_re.match(x)]
        other_open = [_plain(x) for x in open_items if not todo_re.match(x)]
        recent = [x for x in sec.get("Last 7 days", []) if not NOISE_RE.search(x)]
        latest = queued.get(row["name"], []) or queued.get(folder, [])

        probe_rows = bus_probes.get(folder, [])
        probe_line = ""
        if probe_rows:
            newest_p = max(probe_rows, key=lambda x: str(x.get("last_run_at") or ""))
            p_hhmm = str(newest_p.get("last_run_at") or "")[11:16]
            probe_line = _plain(f"probe {newest_p['probe_id']} ({newest_p['last_status']} {p_hhmm}): {newest_p['last_summary']}")

        latest_line = _plain(latest[-1]) if latest else (probe_line or (_plain(recent[-1]) if recent else "No report yet."))

        links: list[dict[str, str]] = []
        tlink = _thread_link(cfg, row["threadId"])
        if tlink:
            links.append({"label": "Open thread", "href": tlink})
        for l_item in sec.get("Links", []):
            for u in URL_RE.findall(l_item):
                u = u.rstrip(".,;)")
                if SAFE_HREF_RE.match(u):
                    host = u.split("//", 1)[1].split("/", 1)[0]
                    links.append({"label": host, "href": u})

        bmeta = by_folder.get(folder, {})
        raw_run = st_map.get(row["threadId"], bmeta.get("status", "unknown"))
        run = (
            "running"
            if raw_run in ("running", "starting", "queued", "preparing")
            else ("idle" if raw_run in ("idle", "completed", "failed", "interrupted", "cancelled") else "unknown")
        )
        pend_req = int(bmeta.get("pendingRequests", 0))
        failed_list = bmeta.get("failedTasks", [])
        failed_cnt = len(failed_list)
        if pend_req > 0 and not needs:
            needs.append({"do": f"Pending prompt in {row['name']} thread", "detail": f"{pend_req} waiting request(s)", "links": []})
        if pend_req > 0:
            todos.append({
                "raw": f"pending prompt {row['name']}",
                "always": True,
                "step": {"do": f"Answer the waiting prompt in the {row['name']} thread", "detail": f"{pend_req} waiting request(s)", "links": []},
            })
        failed_titles = [
            str((f.get("title") if isinstance(f, dict) else f) or "untitled task")
            for f in failed_list
        ]
        state = "needs-you" if needs else run
        tiles.append({
            "id": folder,
            "title": row["name"],
            "failedTasks": failed_cnt,
            "state": state,
            "stateLabel": STATE_LABEL[state],
            "run": run,
            "latest": latest_line,
            "fresh": bool(latest),
            "needsYou": needs,
            "open": other_open,
            "deskUpdated": desk_date,
            "deskStale": desk_stale,
            "links": links,
            "_todos": todos,
            "_queued": latest,
            "_failed": failed_titles,
        })

    order = {"needs-you": 0, "running": 2, "idle": 3, "unknown": 4}
    tiles.sort(
        key=lambda x: (
            1 if x["failedTasks"] and x["state"] != "needs-you" else order[x["state"]],
            not x["fresh"],
            x["title"],
        )
    )

    alerts: list[str] = []
    alert_keys: list[str] = []
    if botd_data.get("dbConnected") is not True:
        msg = (
            "T3 database missing or unreadable: thread status, failed tasks and settles are unknown"
            if botd_data.get("dbConnected") is False
            else "No botd status found yet: run `t3po botd status`"
        )
        alerts.append(msg)
        alert_keys.append(msg)
    if bus_err or botd_data.get("busError"):
        bmsg = bus_err or str(botd_data.get("busError"))
        alerts.append(bmsg)
        alert_keys.append("Bus database unreadable")
    for ft in botd_data.get("failedTasks", []):
        msg = f"Task failed: {ft.get('title')} ({_clip(ft.get('lastRunError') or 'error', 80)})"
        alerts.append(msg)
        alert_keys.append(f"Task failed: {ft.get('title')}@{ft.get('lastRunAt') or ''}")
    for si in botd_data.get("staleInboxes", []):
        alerts.append(f"Stale bus item ({si.get('ageMinutes')}m): {si.get('bot')}/{si.get('id')}")
        alert_keys.append(f"Stale bus item: {si.get('bot')}/{si.get('id')}")

    seen_p: set[str] = set()
    skipped_p = {str(x).strip() for x in (botd_data.get("skippedProbes") or []) if str(x).strip()}
    for fp in botd_data.get("failedProbes", []):
        pid = str(fp.get("probeId") or "")
        if pid in seen_p or pid in skipped_p:
            continue
        seen_p.add(pid)
        alerts.append(f"Probe {pid}: {_clip(fp.get('detail') or fp.get('status') or 'error', 80)}")
        alert_keys.append(f"Probe {pid}: {fp.get('status') or 'error'}")

    return {
        "schema": "t3po-dashboard/v1",
        "title": title,
        "generated": t.strftime("%a %d %b %H:%M"),
        "alerts": alerts[:6],
        "_alertKeys": alert_keys[:6],
        "decisions": _parse_pending_decisions(r),
        "tiles": tiles,
        "routerName": cfg_router_name(cfg),
        "systemUpdates": [_plain(x) for x in system_queued],
        "_settled": settled_names,
        "_systemQueue": system_queued,
        "_routerName": cfg_router_name(cfg),
        "_busDigestItems": bus_items_manifest,
        "_today": today,
        "_morningSlot": _morning_slot(cfg),
    }


def digest_view(model: dict[str, Any], slot: str, seen: dict[str, str]) -> tuple[dict[str, Any], dict[str, str]]:
    today: dt.date = model["_today"]
    morning = model["_morningSlot"]
    is_morning = slot == morning
    new_seen = {
        k: v
        for k, v in seen.items()
        if _iso_age_days(v, today) <= SEEN_KEEP_DAYS
    }

    cards: list[dict[str, Any]] = []
    quiet: list[str] = []

    for tile in model["tiles"]:
        shown_needs: list[dict[str, Any]] = []
        for td in tile["_todos"]:
            key = f"{tile['id']}::{td['raw'].strip().lower()}"
            dates = _extract_dates(td["raw"], today)
            due_soon = any(0 <= (d - today).days <= DUE_DAYS for d in dates)
            first_time = key not in new_seen
            if td.get("always") or is_morning or due_soon or first_time:
                shown_needs.append(td["step"])
                new_seen[key] = today.isoformat()

        q_items: list[str] = tile["_queued"]
        failed: list[str] = tile["_failed"]
        if not (shown_needs or q_items or failed):
            quiet.append(tile["title"])
            continue

        if shown_needs:
            c_state, c_label = "needs-you", "Needs you"
        elif failed:
            c_state, c_label = "failed", f"{len(failed)} failed"
        else:
            c_state, c_label = "new", "Update"

        headline = _plain(q_items[-1]) if q_items else ""
        more = [_plain(x) for x in q_items[:-1]] if len(q_items) > 1 else []
        cards.append({
            "id": tile["id"],
            "title": tile["title"],
            "state": c_state,
            "stateLabel": c_label,
            "needsYou": shown_needs,
            "failed": failed,
            "headline": headline,
            "more": more,
            "links": tile["links"],
        })

    # Surface router / probe digest updates so non-worker notices are never dropped or committed unseen.
    sys_q: list[str] = model.get("_systemQueue") or []
    if sys_q:
        cards.append({
            "id": "system",
            "title": f"{model.get('_routerName', 't3po')} & system",
            "state": "new",
            "stateLabel": "System",
            "needsYou": [],
            "failed": [],
            "headline": _plain(sys_q[-1]),
            "more": [_plain(x) for x in sys_q[:-1]] if len(sys_q) > 1 else [],
            "links": [],
        })

    settled_list: list[str] = model["_settled"]
    settled_line = (
        f"Settled {len(settled_list)} quiet bot thread(s) ({', '.join(settled_list)})"
        if settled_list
        else ""
    )
    out = {
        "schema": "t3po-digest/v1",
        "title": model["title"],
        "slot": slot,
        "generated": model["generated"],
        "alerts": model["alerts"],
        "decisions": model["decisions"],
        "cards": cards,
        "quiet": quiet,
        "settled": settled_line,
        "busDigestItems": model["_busDigestItems"],
    }
    return out, new_seen


def _iso_age_days(d_str: str, today: dt.date) -> int:
    try:
        return (today - dt.date.fromisoformat(d_str)).days
    except ValueError:
        return SEEN_KEEP_DAYS + 1


def _public(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _public(v) for k, v in obj.items() if not k.startswith("_")}
    if isinstance(obj, list):
        return [_public(x) for x in obj]
    return obj


# ---------- HTML rendering ----------

def _a_html(links: list[dict[str, str]], sep: str = "") -> str:
    e = html.escape
    safe = [x for x in links if isinstance(x.get("href"), str) and SAFE_HREF_RE.match(x["href"].strip())]
    return sep.join(f"<a href='{e(x['href'].strip(), quote=True)}'>{e(x['label'])} ↗</a>" for x in safe)


def _page(title: str, parts: list[str]) -> str:
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>{html.escape(title)}</title><style>{CSS}</style></head>"
        f"<body>{''.join(parts)}</body></html>"
    )


def _section(title: str, note: str, body: str) -> str:
    e = html.escape
    note_html = f"<span class='t3po-sec-note'>{e(note)}</span>" if note else ""
    return (
        f"<div class='t3po-section'><div class='t3po-sec-head'>"
        f"<h2 class='t3po-sec-title'>{e(title)}</h2>{note_html}</div>{body}</div>"
    )


def _counts_html(pairs: list[tuple[str, int]]) -> str:
    e = html.escape
    return (
        "<table class='ledger counts'><thead><tr>"
        + "".join(f"<th class='num'>{e(k)}</th>" for k, _ in pairs)
        + "</tr></thead><tbody><tr>"
        + "".join(f"<td class='num'>{int(v)}</td>" for _, v in pairs)
        + "</tr></tbody></table>"
    )


def _head_html(d: dict[str, Any]) -> list[str]:
    e = html.escape
    parts = [
        f"<div class='t3po-wrap'><div class='t3po-head'><h1 class='t3po-title'>{e(d['title'])}</h1>"
        f"<span class='t3po-scope'>{e(d['generated'])}</span></div>"
    ]
    if d.get("alerts"):
        rows = "".join(
            f"<tr><td><span class='badge bad'>ALERT</span></td><td>{e(a)}</td></tr>"
            for a in d["alerts"]
        )
        parts.append(
            _section(
                "Health alerts",
                f"{len(d['alerts'])} open",
                "<table class='ledger'><thead><tr><th>State</th><th>Alert</th></tr></thead>"
                f"<tbody>{rows}</tbody></table>",
            )
        )
    return parts


def _decisions_html(d: dict[str, Any]) -> str:
    e = html.escape
    decs = d.get("decisions") or []
    if decs:
        rows = "".join(
            f"<tr><td class='num'>{i}</td><td><b>{e(x['decision'])}</b></td><td>{e(x['from'])}</td>"
            f"<td class='mut'>{e(x['deadline']) if x['deadline'] and x['deadline'].lower() != 'none' else '—'}</td>"
            f"<td class='mut'>{e(x['options'])}</td></tr>"
            for i, x in enumerate(decs, 1)
        )
        body = (
            "<table class='ledger'><thead><tr><th class='num'>#</th><th>Decision</th><th>From</th>"
            f"<th>Deadline</th><th>Options</th></tr></thead><tbody>{rows}</tbody></table>"
        )
    else:
        body = "<p class='t3po-decisions-empty'>None</p>"
    return (
        "<div class='t3po-section'><div class='t3po-decisions-box'><div class='t3po-decisions-head'>"
        f"<h2 class='t3po-decisions-title'>Decisions</h2><span class='t3po-sec-note'>{len(decs)} pending</span></div>"
        f"{body}</div></div>"
    )


def _row_start(title: str, state: str, tag: str, links: list[dict[str, str]]) -> str:
    e = html.escape
    badge = f"<span class='badge {BADGE_CLS.get(state, '')}'>{e(tag)}</span>" if tag else ""
    return (
        f"<div class='row {e(state)}'><div class='t'><b>{e(title)}</b>"
        f"{badge}<span class='lk'>{_a_html(links)}</span></div>"
    )


def _todos_html(steps: list[dict[str, Any]]) -> str:
    e = html.escape
    out: list[str] = []
    for x in steps:
        why = f" <span class='why'>{e(x['detail'])}</span>" if x.get("detail") else ""
        lk = _a_html(x.get("links") or [], " ")
        out.append(f"<div class='do'>→ {e(x['do'])}{why}{(' ' + lk) if lk else ''}</div>")
    return "".join(out)


def draw_full(d: dict[str, Any]) -> str:
    e = html.escape
    parts = _head_html(d)
    tiles = d["tiles"]
    parts.append(
        _section(
            "Summary",
            "",
            _counts_html([
                ("Bots", len(tiles)),
                ("Needs you", sum(t["state"] == "needs-you" for t in tiles)),
                ("Running", sum(t.get("run") == "running" for t in tiles)),
                ("Failed tasks", sum(t.get("failedTasks", 0) for t in tiles)),
                ("Decisions", len(d.get("decisions") or [])),
            ]),
        )
    )
    if tiles:
        rows = ["<div class='rows'>"]
        for t in tiles:
            failed = t.get("failedTasks", 0)
            busy = t["state"] in ("needs-you", "running")
            state = t["state"] if busy or not failed else "failed"
            tag = " · ".join(
                x
                for x in (
                    t["stateLabel"] if busy else "",
                    f"{failed} failed" if failed else "",
                    ("no desk date" if t["deskUpdated"] == "?" else f"desk {t['deskUpdated']}") if t.get("deskStale") else "",
                )
                if x
            )
            body = [_row_start(t["title"], state, tag, t["links"]), _todos_html(t["needsYou"])]
            pts = [t["latest"]] + list(t["open"])
            shown, rest = pts[:FULL_POINTS], pts[FULL_POINTS:]
            more = f"<li class='more' title='{e(chr(10).join(rest), quote=True)}'>+{len(rest)} more</li>" if rest else ""
            body.append(
                "<ul class='op'>"
                + "".join(f"<li title='{e(x, quote=True)}'>{e(x)}</li>" for x in shown)
                + more
                + "</ul></div>"
            )
            rows.append("".join(body))
        rows.append("</div>")
        parts.append(_section("Bots", f"{len(tiles)} worker thread(s)", "".join(rows)))
    else:
        parts.append(_section("Bots", "0 workers", "<p class='t3po-decisions-empty'>No worker bots configured yet. Add one with `t3po add-bot`.</p>"))
    sys_updates = d.get("systemUpdates") or []
    if sys_updates:
        recent_sys = list(reversed(sys_updates))
        shown_sys, rest_sys = recent_sys[:FULL_POINTS], recent_sys[FULL_POINTS:]
        more_sys = f"<li class='more' title='{e(chr(10).join(rest_sys), quote=True)}'>+{len(rest_sys)} more</li>" if rest_sys else ""
        r_lbl = f"{d.get('routerName') or 't3po'} & system"
        sys_row = (
            "<div class='rows'>"
            + _row_start(r_lbl, "new", f"{len(sys_updates)} queued", [])
            + "<ul class='op'>"
            + "".join(f"<li title='{e(x, quote=True)}'>{e(x)}</li>" for x in shown_sys)
            + more_sys
            + "</ul></div></div>"
        )
        parts.append(_section("System", f"{len(sys_updates)} digest notice(s)", sys_row))
    parts.append(_decisions_html(d))
    parts.append("</div>")
    return _page(d["title"], parts)


def draw_digest(d: dict[str, Any]) -> str:
    e = html.escape
    parts = _head_html(d)
    cards = d["cards"]
    parts.append(
        _section(
            "Summary",
            f"slot {d['slot']}" if d.get("slot") else "",
            _counts_html([
                ("Updates", len(cards)),
                ("Needs you", sum(c["state"] == "needs-you" for c in cards)),
                ("Failed", sum(c["state"] == "failed" for c in cards)),
                ("Quiet", len(d["quiet"])),
                ("Decisions", len(d.get("decisions") or [])),
            ]),
        )
    )
    body_parts: list[str] = []
    if cards:
        body_parts.append("<div class='rows'>")
        for c in cards:
            body = [_row_start(c["title"], c["state"], c["stateLabel"], c["links"]), _todos_html(c["needsYou"])]
            for fl in c["failed"]:
                body.append(f"<div class='fail'>Task failed: {e(fl)}</div>")
            if c["headline"]:
                more = (
                    f" <span class='more' title='{e(chr(10).join(c['more']), quote=True)}'>+{len(c['more'])} more</span>"
                    if c["more"]
                    else ""
                )
                body.append(f"<div class='hl'>{e(c['headline'])}{more}</div>")
            body.append("</div>")
            body_parts.append("".join(body))
        body_parts.append("</div>")
    if d["quiet"]:
        body_parts.append(f"<div class='quiet'>Quiet: {e(', '.join(d['quiet']))}</div>")
    if d.get("settled"):
        body_parts.append(f"<div class='quiet'>{e(d['settled'])}</div>")
    if body_parts:
        parts.append(_section("Updates", f"{len(cards)} changed", "".join(body_parts)))
    parts.append(_decisions_html(d))
    parts.append("</div>")
    return _page(d["title"], parts)


# ---------- High-level entry points ----------

def run_digest_preflight(
    root: Path | str,
    *,
    title: str,
    slot: str,
    status_data: dict[str, Any] | None = None,
    out_dir: Path | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Strictly read-only digest check. Never writes digest.html or digest-seen.json."""
    norm_slot = normalize_hhmm(slot, field_name="slot")
    r = Path(root)
    cfg = load_config(r)
    od = out_dir if out_dir is not None else router_state_dir(r, cfg)
    model = build_model(r, title=title, status_data=status_data, now=now)
    dg, _ = digest_view(model, norm_slot, _load_seen(od / "digest-seen.json"))
    has_content = bool(dg["cards"] or dg["decisions"] or dg["alerts"])
    summary = (
        f"{len(dg['cards'])} card(s), {len(dg['decisions'])} decision(s), {len(dg['alerts'])} alert(s)"
        if has_content
        else "nothing to send"
    )
    return {"hasContent": has_content, "summary": summary, "digest": dg}


def render_dashboard(
    root: Path | str,
    *,
    title: str = "t3po dashboard",
    view: str = "full",
    slot: str = "",
    preflight: bool = False,
    if_changed: bool = False,
    out_dir: Path | None = None,
    status_data: dict[str, Any] | None = None,
    status_file: Path | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Render full dashboard or lean digest. Returns `{exitCode, outputPath?, summary, data?}`."""
    r = Path(root)
    cfg = load_config(r)
    od = out_dir if out_dir is not None else router_state_dir(r, cfg)
    if view == "digest":
        if not slot:
            raise ValueError("--view digest requires --slot HH:MM")
        slot = normalize_hhmm(slot, field_name="slot")
    model = build_model(r, title=title, status_data=status_data, status_file=status_file, now=now)

    if view == "digest":
        seen_file = od / "digest-seen.json"
        dg, new_seen = digest_view(model, slot, _load_seen(seen_file))
        if not (dg["cards"] or dg["decisions"] or dg["alerts"]):
            return {"exitCode": 4, "summary": "nothing to send"}
        summary = f"digest ready ({len(dg['cards'])} cards, {len(dg['decisions'])} decisions, {len(dg['alerts'])} alerts)"
        if preflight:
            return {"exitCode": 0, "summary": summary, "data": _public(dg)}
        pub = _public(dg)
        json_txt = json.dumps(pub, indent=2, ensure_ascii=False) + "\n"
        html_txt = draw_digest(pub)
        slot_tag = slot.replace(":", "")
        write_atomic(od / "digest.json", json_txt)
        write_atomic(od / "digest.html", html_txt)
        write_atomic(od / f"digest-{slot_tag}.json", json_txt)
        write_atomic(od / f"digest-{slot_tag}.html", html_txt)
        write_atomic(seen_file, json.dumps(new_seen, indent=2, sort_keys=True) + "\n")
        return {"exitCode": 0, "outputPath": str(od / "digest.html"), "summary": summary, "data": pub}

    pub_sig = _public(model)
    sig_obj = {k: v for k, v in pub_sig.items() if k not in ("generated", "title", "alerts")}
    sig_obj["_alertKeys"] = model.get("_alertKeys", [])
    sig = json.dumps(sig_obj, sort_keys=True, ensure_ascii=False)
    last_file = od / "dashboard.last-shown.json"
    if if_changed and last_file.is_file() and read_text(last_file) == sig:
        return {"exitCode": 3, "summary": "unchanged"}
    write_atomic(last_file, sig)
    write_atomic(od / "dashboard.json", json.dumps(pub_sig, indent=2, ensure_ascii=False) + "\n")
    out_html = od / "dashboard.html"
    write_atomic(out_html, draw_full(pub_sig))
    return {"exitCode": 0, "outputPath": str(out_html), "summary": str(out_html), "data": pub_sig}
