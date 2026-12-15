"""T3 `statev2.sqlite` payload extractors and incremental history staging."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from typing import Any

from .store import (
    ACTIVE_RUN_STATES,
    MAX_TOOL_CHARS,
    MAX_VERBATIM_CHARS,
    _clip_line,
    _table_exists,
    _watermark_floor,
    clip_body,
    normalize_iso_utc,
    redact_secrets,
)


def _extract_text_from_payload(payload: dict[str, Any]) -> str:
    for key in ("text", "content", "message"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, list):
            parts = []
            for item in val:
                if isinstance(item, str):
                    parts.append(item)
                elif isinstance(item, dict) and isinstance(item.get("text"), str):
                    parts.append(item["text"])
            joined = "\n".join(p for p in parts if p).strip()
            if joined:
                return joined
    return ""


def _resolve_option_labels(questions: Any, answers: dict[str, Any]) -> list[tuple[str, str]]:
    q_by_id: dict[str, dict[str, Any]] = {}
    if isinstance(questions, list):
        for q in questions:
            if isinstance(q, dict) and q.get("id"):
                q_by_id[str(q["id"])] = q

    pairs: list[tuple[str, str]] = []
    for qid, ans in answers.items():
        if qid.endswith("_other") and (not ans or ans == [""]):
            continue
        qobj = q_by_id.get(qid)
        qtext = str(qobj.get("question") or qobj.get("header") or qid) if qobj else str(qid)
        val_to_label: dict[str, str] = {}
        if qobj and isinstance(qobj.get("options"), list):
            for opt in qobj["options"]:
                if isinstance(opt, dict):
                    lbl = str(opt.get("label") or "")
                    if "value" in opt and opt["value"] is not None:
                        val_to_label[str(opt["value"])] = lbl
                    if lbl:
                        val_to_label[lbl] = lbl
        if isinstance(ans, list):
            resolved = [val_to_label.get(str(v), str(v)) for v in ans if str(v).strip()]
            ans_str = ", ".join(resolved)
        else:
            ans_str = val_to_label.get(str(ans), str(ans))
        ans_str = ans_str.strip()
        if ans_str:
            pairs.append((qtext.strip(), ans_str))
    return pairs


def _format_user_input_request(payload: dict[str, Any]) -> tuple[str, str, str]:
    questions = payload.get("questions")
    raw_qa = payload.get("questionAnswer")
    qa: dict[str, Any] = raw_qa if isinstance(raw_qa, dict) else {}
    raw_qa_answers = qa.get("answers")
    raw_payload_answers = payload.get("answers")
    answers: dict[str, Any] = (
        raw_qa_answers
        if isinstance(raw_qa_answers, dict)
        else (raw_payload_answers if isinstance(raw_payload_answers, dict) else {})
    )
    raw_q_text_map = qa.get("questionTextById")
    q_text_map: dict[str, Any] = raw_q_text_map if isinstance(raw_q_text_map, dict) else {}
    if not isinstance(questions, list) and q_text_map:
        questions = [{"id": k, "question": v} for k, v in q_text_map.items()]
    pairs = _resolve_option_labels(questions, answers)
    status = str(payload.get("status") or ("resolved" if pairs else "pending"))
    if pairs:
        q0, a0 = pairs[0]
        title = _clip_line(f"Q: {q0} -> A: {a0}", 180)
        lines = [f"Q: {q}\nA: {a}" for q, a in pairs]
        return title, "\n\n".join(lines), status
    if isinstance(questions, list) and questions:
        q0 = str(questions[0].get("question") or questions[0].get("header") or "question card")
        body = "\n".join(str(q.get("question") or "") for q in questions if isinstance(q, dict))
        return _clip_line(f"Q: {q0} (unanswered)", 180), body, status
    return f"runtime request ({status})", json.dumps(answers or {}, ensure_ascii=False), status


def _classify_trigger(user_msgs: list[dict[str, Any]]) -> str:
    for m in user_msgs:
        src = str(m.get("creationSource") or "").lower()
        cby = str(m.get("createdBy") or "").lower()
        txt = str(m.get("text") or "")
        if cby == "user" and src in ("web", "mobile"):
            return "owner"
        if "W-WAKE" in txt or "webhook" in src:
            return "webhook"
        if "scheduled" in txt.lower() or src == "server":
            return "scheduled"
        if cby == "agent":
            return "agent"
    return "unknown"


def _load_payload(raw: Any) -> dict[str, Any]:
    """Parse a `payload_json` column, treating empty, invalid, or non-object JSON as `{}`."""
    try:
        p = json.loads(raw) if raw else {}
    except ValueError:
        p = {}
    if not isinstance(p, dict):
        p = {}
    return p


@dataclass
class _T3Stage:
    """Inputs and accumulators shared by the per-table staging passes of `_stage_t3_history`."""

    conn: sqlite3.Connection
    tid_map: dict[str, str]
    tids: list[str]
    ph: str
    events: list[tuple[Any, ...]] = field(default_factory=list)
    runs: list[tuple[Any, ...]] = field(default_factory=list)
    new_meta: dict[str, str] = field(default_factory=dict)
    run_user_msgs: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    run_asst_tail: dict[str, str] = field(default_factory=dict)
    seen_request_ids: set[str] = field(default_factory=set)


def _stage_messages(st: _T3Stage, msg_wm: str, max_msg_ts: str) -> None:
    """Stage non-streaming T3 messages as events and remember each run's user messages and last reply."""
    t3_conn = st.conn
    mcols = {r[1] for r in t3_conn.execute("PRAGMA table_info(orchestration_v2_projection_messages)")}
    ts_expr = "COALESCE(updated_at, created_at)" if "updated_at" in mcols else "created_at"
    sel_stream = "COALESCE(streaming, 0)" if "streaming" in mcols else "0"
    params: list[Any] = list(st.tids)
    wm_clause = ""
    if msg_wm:
        wm_clause = f" AND {ts_expr} >= ?"
        params.append(msg_wm)
    rows = t3_conn.execute(
        f"""SELECT message_id, thread_id, run_id, role, created_at, {ts_expr} AS wm_ts, payload_json
            FROM orchestration_v2_projection_messages
            WHERE thread_id IN ({st.ph}) AND {sel_stream} = 0{wm_clause}
            ORDER BY created_at ASC""",
        params,
    ).fetchall()
    for r in rows:
        wm_norm = normalize_iso_utc(r["wm_ts"])
        if wm_norm and wm_norm > max_msg_ts:
            max_msg_ts = wm_norm
        p = _load_payload(r["payload_json"])
        text = _extract_text_from_payload(p)
        if not text:
            continue
        tid = r["thread_id"]
        bot = st.tid_map[tid]
        role = str(r["role"] or "assistant").lower()
        cby = str(p.get("createdBy") or "").lower()
        csrc = str(p.get("creationSource") or "").lower()
        if role == "user":
            actor = "owner" if (cby == "user" and csrc in ("web", "mobile")) else (cby or "system")
            ev_type = "owner_message" if actor == "owner" else "user_message"
            if r["run_id"]:
                st.run_user_msgs.setdefault(r["run_id"], []).append(
                    {"createdBy": cby, "creationSource": csrc, "text": text}
                )
        else:
            actor = "assistant"
            ev_type = "assistant_message"
            if r["run_id"]:
                st.run_asst_tail[r["run_id"]] = text
        occ = normalize_iso_utc(r["created_at"])
        st.events.append(
            (
                f"t3msg:{r['message_id']}",
                bot,
                "t3_message",
                ev_type,
                occ,
                tid,
                r["run_id"],
                actor,
                _clip_line(text, 140),
                clip_body(text, MAX_VERBATIM_CHARS),
                json.dumps(
                    {"role": role, "createdBy": cby, "creationSource": csrc}, ensure_ascii=False, sort_keys=True
                ),
            )
        )
    if max_msg_ts:
        st.new_meta["t3_msg_wm"] = max_msg_ts


def _backfill_run_messages(st: _T3Stage, rrows: list[Any]) -> None:
    """Load messages for re-fetched runs whose user message or last reply fell behind the message watermark."""
    t3_conn = st.conn
    missing_rids = [
        r["run_id"]
        for r in rrows
        if r["run_id"] and (r["run_id"] not in st.run_user_msgs or r["run_id"] not in st.run_asst_tail)
    ]
    if not missing_rids:
        return
    mcols2 = {c[1] for c in t3_conn.execute("PRAGMA table_info(orchestration_v2_projection_messages)")}
    sel_stream2 = "COALESCE(streaming, 0)" if "streaming" in mcols2 else "0"
    bf_user: dict[str, list[dict[str, Any]]] = {}
    bf_asst: dict[str, str] = {}
    for i in range(0, len(missing_rids), 400):
        chunk = missing_rids[i : i + 400]
        rph = ",".join("?" * len(chunk))
        bf_rows = t3_conn.execute(
            f"""SELECT run_id, role, payload_json
                FROM orchestration_v2_projection_messages
                WHERE thread_id IN ({st.ph}) AND {sel_stream2} = 0 AND run_id IN ({rph})
                ORDER BY created_at ASC""",
            [*st.tids, *chunk],
        ).fetchall()
        for br in bf_rows:
            bp = _load_payload(br["payload_json"])
            btxt = _extract_text_from_payload(bp)
            if not btxt:
                continue
            brole = str(br["role"] or "assistant").lower()
            if brole == "user":
                bf_user.setdefault(br["run_id"], []).append(
                    {
                        "createdBy": str(bp.get("createdBy") or "").lower(),
                        "creationSource": str(bp.get("creationSource") or "").lower(),
                        "text": btxt,
                    }
                )
            else:
                bf_asst[br["run_id"]] = btxt
    for rid_bf, ulist in bf_user.items():
        st.run_user_msgs[rid_bf] = ulist
    for rid_bf, atxt in bf_asst.items():
        st.run_asst_tail[rid_bf] = atxt


def _stage_runs(st: _T3Stage, run_wm: str, msg_wm: str, max_run_ts: str) -> None:
    """Stage T3 runs with their trigger and a short user -> assistant summary (active runs are always re-read)."""
    t3_conn = st.conn
    rcols = {r[1] for r in t3_conn.execute("PRAGMA table_info(orchestration_v2_projection_runs)")}
    if "run_id" not in rcols:
        return
    req_col = "requested_at" if "requested_at" in rcols else "completed_at AS requested_at"
    ts_expr = "COALESCE(completed_at, requested_at)" if "requested_at" in rcols else "completed_at"
    prov_col = "provider_instance_id" if "provider_instance_id" in rcols else "'' AS provider_instance_id"
    rparams: list[Any] = list(st.tids)
    rwm_clause = ""
    if run_wm:
        aph = ",".join("?" * len(ACTIVE_RUN_STATES))
        rwm_clause = f" AND ({ts_expr} >= ? OR LOWER(COALESCE(status, '')) IN ({aph}))"
        rparams.extend([run_wm, *ACTIVE_RUN_STATES])
    rrows = t3_conn.execute(
        f"""SELECT run_id, thread_id, ordinal, status, {prov_col}, {req_col}, completed_at, {ts_expr} AS wm_ts
            FROM orchestration_v2_projection_runs
            WHERE thread_id IN ({st.ph}){rwm_clause}
            ORDER BY ordinal ASC""",
        rparams,
    ).fetchall()

    # When message watermark moved past a re-fetched run's initial user/assistant messages
    # (e.g. long >2m run or router fleet sync), load that run's messages so trigger & summary stay exact.
    if msg_wm and rrows and _table_exists(t3_conn, "orchestration_v2_projection_messages"):
        _backfill_run_messages(st, rrows)

    for r in rrows:
        rid = r["run_id"]
        if not rid:
            continue
        wm_norm = normalize_iso_utc(r["wm_ts"])
        if wm_norm and wm_norm > max_run_ts:
            max_run_ts = wm_norm
        tid = r["thread_id"]
        bot = st.tid_map[tid]
        trig = _classify_trigger(st.run_user_msgs.get(rid, []))
        u_first = _clip_line(st.run_user_msgs[rid][0]["text"], 55) if st.run_user_msgs.get(rid) else ""
        a_last = _clip_line(st.run_asst_tail.get(rid, ""), 80)
        if u_first and a_last:
            summary = _clip_line(f"{u_first} -> {a_last}", 240)
        else:
            summary = _clip_line(a_last or u_first or str(r["status"] or ""), 240)
        st.runs.append(
            (
                rid,
                bot,
                tid,
                r["ordinal"],
                r["status"],
                r["provider_instance_id"] or "",
                normalize_iso_utc(r["requested_at"] or r["completed_at"]),
                normalize_iso_utc(r["completed_at"]),
                trig,
                summary,
            )
        )
    if max_run_ts:
        st.new_meta["t3_run_wm"] = max_run_ts


def _json_or_str(value: Any) -> str:
    """Render dict/list values as JSON and anything else as a plain string ("" for falsy)."""
    return json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else str(value or "")


def _tool_item_text(itype: str, p: dict[str, Any], status: Any) -> tuple[str, str, dict[str, Any]]:
    """Build (title, body, meta) for a tool turn item: shell command, dynamic tool, or other item type."""
    if itype == "command_execution":
        cmd = str(p.get("input") or p.get("command") or "")
        out = str(p.get("output") or "")
        exit_code = p.get("exitCode")
        title = _clip_line(f"$ {cmd} (exit={exit_code})", 160)
        body = clip_body(f"Command: {cmd}\nExit: {exit_code}\n\n{out}", MAX_TOOL_CHARS)
        meta_obj: dict[str, Any] = {"status": status, "exitCode": exit_code}
    elif itype == "dynamic_tool":
        tname = str(p.get("toolName") or p.get("title") or "tool")
        title = _clip_line(str(p.get("title") or tname), 160)
        raw_in = p.get("input")
        raw_out = p.get("output") or p.get("error") or ""
        if tname.lower() in ("read", "read_file", "view_file") and not p.get("error") and status == "completed":
            red_in = redact_secrets(_json_or_str(raw_in))
            body = clip_body(f"{tname}: {title}\ninput: {red_in[:400]}", 1200)
        else:
            in_s = _json_or_str(raw_in)
            out_s = _json_or_str(raw_out)
            body = clip_body(f"Tool: {tname}\nStatus: {status}\nInput: {in_s}\nOutput: {out_s}", MAX_TOOL_CHARS)
        meta_obj = {"toolName": tname, "status": status}
    else:
        title = _clip_line(str(p.get("title") or itype), 160)
        skip_keys = ("id", "threadId", "runId", "nodeId", "providerThreadId", "providerTurnId", "nativeItemRef")
        summary_obj = {k: v for k, v in p.items() if k not in skip_keys}
        body = clip_body(json.dumps(summary_obj, ensure_ascii=False), MAX_TOOL_CHARS)
        meta_obj = {"status": status}
    return title, body, meta_obj


def _stage_turn_items(st: _T3Stage, item_wm: str, max_item_ts: str) -> None:
    """Stage tool turn items and in-turn user input requests (recording their request ids)."""
    iparams: list[Any] = list(st.tids)
    iwm_clause = ""
    if item_wm:
        iwm_clause = " AND updated_at >= ?"
        iparams.append(item_wm)
    irows = st.conn.execute(
        f"""SELECT turn_item_id, thread_id, run_id, ordinal, type, status, updated_at, payload_json
            FROM orchestration_v2_projection_turn_items
            WHERE thread_id IN ({st.ph})
              AND type NOT IN ('assistant_message', 'user_message', 'checkpoint', 'reasoning'){iwm_clause}
            ORDER BY updated_at ASC""",
        iparams,
    ).fetchall()
    for r in irows:
        wm_norm = normalize_iso_utc(r["updated_at"])
        if wm_norm and wm_norm > max_item_ts:
            max_item_ts = wm_norm
        p = _load_payload(r["payload_json"])
        tid = r["thread_id"]
        bot = st.tid_map[tid]
        itype = str(r["type"] or "tool")
        occ = normalize_iso_utc(p.get("completedAt") or p.get("startedAt") or r["updated_at"])

        if itype == "user_input_request":
            req_id = str(p.get("requestId") or r["turn_item_id"])
            st.seen_request_ids.add(req_id)
            title, body, status = _format_user_input_request(p)
            st.events.append(
                (
                    f"t3req:{req_id}",
                    bot,
                    "t3_request",
                    "user_input_request",
                    occ,
                    tid,
                    r["run_id"],
                    "owner",
                    title,
                    clip_body(body, MAX_VERBATIM_CHARS),
                    json.dumps(
                        {"status": status, "requestId": req_id, "origin": "turn_item"},
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                )
            )
            continue

        title, body, meta_obj = _tool_item_text(itype, p, r["status"])
        st.events.append(
            (
                f"t3item:{r['turn_item_id']}",
                bot,
                "t3_tool",
                itype,
                occ,
                tid,
                r["run_id"],
                "assistant",
                title,
                body,
                json.dumps(meta_obj, ensure_ascii=False, sort_keys=True),
            )
        )
    if max_item_ts:
        st.new_meta["t3_item_wm"] = max_item_ts


def _stage_runtime_requests(st: _T3Stage, req_wm: str, max_req_ts: str) -> None:
    """Stage runtime user-input and approval requests not already staged from turn items."""
    t3_conn = st.conn
    qcols = {r[1] for r in t3_conn.execute("PRAGMA table_info(orchestration_v2_projection_runtime_requests)")}
    if not {"runtime_request_id", "payload_json"}.issubset(qcols):
        return
    qparams: list[Any] = list(st.tids)
    qwm_clause = ""
    if req_wm:
        qwm_clause = " AND COALESCE(resolved_at, created_at) >= ?"
        qparams.append(req_wm)
    qrows = t3_conn.execute(
        f"""SELECT runtime_request_id, thread_id, kind, status, created_at, resolved_at, payload_json
            FROM orchestration_v2_projection_runtime_requests
            WHERE thread_id IN ({st.ph}){qwm_clause}
            ORDER BY created_at ASC""",
        qparams,
    ).fetchall()
    for r in qrows:
        occ = normalize_iso_utc(r["resolved_at"] or r["created_at"])
        if occ and occ > max_req_ts:
            max_req_ts = occ
        req_id = str(r["runtime_request_id"])
        if req_id in st.seen_request_ids:
            continue
        p = _load_payload(r["payload_json"])
        p.setdefault("status", r["status"])
        kind = str(r["kind"] or "runtime_request")
        if kind == "user_input":
            title, body, status = _format_user_input_request(p)
            ev_source = "t3_request"
        else:
            dec = p.get("decision") or p.get("status") or r["status"]
            title = _clip_line(f"approval:{kind} ({dec})", 160)
            body = json.dumps(
                {k: v for k, v in p.items() if k in ("kind", "status", "decision", "command", "toolName")},
                ensure_ascii=False,
            )
            status = str(r["status"] or "")
            ev_source = "t3_tool"
        st.events.append(
            (
                f"t3req:{req_id}",
                st.tid_map[r["thread_id"]],
                ev_source,
                kind,
                occ,
                r["thread_id"],
                None,
                "owner",
                title,
                clip_body(body, MAX_VERBATIM_CHARS),
                json.dumps(
                    {"status": status, "requestId": req_id, "kind": kind, "origin": "runtime_request"},
                    ensure_ascii=False,
                    sort_keys=True,
                ),
            )
        )
    if max_req_ts:
        st.new_meta["t3_req_wm"] = max_req_ts


def _stage_t3_history(
    t3_conn: sqlite3.Connection,
    tid_map: dict[str, str],
    meta: dict[str, str],
) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]], dict[str, str]]:
    staged_events: list[tuple[Any, ...]] = []
    staged_runs: list[tuple[Any, ...]] = []
    new_meta: dict[str, str] = {}
    if not tid_map:
        return staged_events, staged_runs, new_meta

    tids = list(tid_map.keys())
    ph = ",".join("?" * len(tids))
    tids_sig = hashlib.sha1(json.dumps(sorted(tid_map.items())).encode("utf-8")).hexdigest()[:16]
    scope_changed = meta.get("t3_threads_sig") != tids_sig
    new_meta["t3_threads_sig"] = tids_sig

    msg_wm = "" if scope_changed else _watermark_floor(meta.get("t3_msg_wm", ""))
    run_wm = "" if scope_changed else _watermark_floor(meta.get("t3_run_wm", ""))
    item_wm = "" if scope_changed else _watermark_floor(meta.get("t3_item_wm", ""))
    req_wm = "" if scope_changed else _watermark_floor(meta.get("t3_req_wm", ""))

    max_msg_ts = meta.get("t3_msg_wm", "") if not scope_changed else ""
    max_run_ts = meta.get("t3_run_wm", "") if not scope_changed else ""
    max_item_ts = meta.get("t3_item_wm", "") if not scope_changed else ""
    max_req_ts = meta.get("t3_req_wm", "") if not scope_changed else ""

    st = _T3Stage(
        conn=t3_conn, tid_map=tid_map, tids=tids, ph=ph, events=staged_events, runs=staged_runs, new_meta=new_meta
    )

    if _table_exists(t3_conn, "orchestration_v2_projection_messages"):
        _stage_messages(st, msg_wm, max_msg_ts)

    if _table_exists(t3_conn, "orchestration_v2_projection_runs"):
        _stage_runs(st, run_wm, msg_wm, max_run_ts)

    if _table_exists(t3_conn, "orchestration_v2_projection_turn_items"):
        _stage_turn_items(st, item_wm, max_item_ts)

    if _table_exists(t3_conn, "orchestration_v2_projection_runtime_requests"):
        _stage_runtime_requests(st, req_wm, max_req_ts)

    return staged_events, staged_runs, new_meta
