"""Response sheets: editors hand anonymised review opinions to authors and
collect point-by-point replies.

Key rules (see README for the full list)
----------------------------------------
* A sheet is issued per manuscript.  Its items are the *currently effective*
  submitted reviews that carry non-blank text, numbered from 1.  Each item is
  a snapshot row pointing at the exact assignment that held the opinion at
  issue time, so an item number on an old sheet always means that same
  opinion even after re-assignment.
* After a re-assignment the editor may issue a new sheet: items are
  renumbered from the currently effective opinions.  Replies already
  received travel with the underlying opinion (they are keyed by
  assignment, not by sheet).
* When a recusal takes effect the underlying assignment becomes ``void``;
  the matching item on *every* sheet is then shown as withdrawn, with both
  the original text and any received reply hidden.
* One effective opinion accepts at most one reply, regardless of which
  sheet it was submitted through.  Re-submission returns the content that
  was booked first.
* Sheets and replies are ordinary tables, so they survive restarts;
  ``/api/admin/reseed`` wipes them, after which old sheet numbers 404.
"""
from __future__ import annotations

import sqlite3
from typing import Any, Dict, List, Optional

from .db import connect, txn

SHEET_PREFIX = "RS-"


def now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _next_sheet_no(conn) -> str:
    """Monotonic high-water mark; old numbers are never reissued."""
    row = conn.execute(
        "SELECT MAX(CAST(SUBSTR(sheet_no, ?) AS INTEGER)) AS hi"
        " FROM response_sheets WHERE sheet_no LIKE ?",
        (len(SHEET_PREFIX) + 1, f"{SHEET_PREFIX}%"),
    ).fetchone()
    high = row["hi"] or 0
    return f"{SHEET_PREFIX}{high + 1:03d}"


def _effective_opinions(conn, manuscript_id: str) -> List[sqlite3.Row]:
    """Currently effective opinions: submitted, non-void, with non-blank text."""
    return conn.execute(
        "SELECT id, order_no, reviewer_id, review_text, updated_at FROM assignments"
        " WHERE manuscript_id = ? AND status = 'submitted'"
        " AND review_text IS NOT NULL AND TRIM(review_text) <> ''"
        " ORDER BY order_no",
        (manuscript_id,),
    ).fetchall()


# ------------------------------------------------------------------- issue

def issue_sheet(manuscript_id: str, editor_note: str = "") -> Dict[str, Any]:
    with txn() as conn:
        ms = conn.execute(
            "SELECT id, title FROM manuscripts WHERE id = ?", (manuscript_id,)
        ).fetchone()
        if ms is None:
            raise LookupError(f"manuscript {manuscript_id} not found")
        opinions = _effective_opinions(conn, manuscript_id)
        if not opinions:
            raise ValueError(
                f"manuscript {manuscript_id} has no effective submitted review with text;"
                " a response sheet cannot be issued"
            )

        ts = now()
        sheet_no = _next_sheet_no(conn)
        cur = conn.execute(
            "INSERT INTO response_sheets(sheet_no, manuscript_id, editor_note, created_at)"
            " VALUES (?, ?, ?, ?)",
            (sheet_no, manuscript_id, (editor_note or "").strip(), ts),
        )
        sheet_id = cur.lastrowid
        items: List[Dict[str, Any]] = []
        for item_no, op in enumerate(opinions, start=1):
            conn.execute(
                "INSERT INTO response_sheet_items"
                "(sheet_id, item_no, assignment_id, review_text_snapshot, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (sheet_id, item_no, op["id"], op["review_text"], ts),
            )
            items.append({
                "item_no": item_no,
                "order_no": op["order_no"],
                "reviewer_id": op["reviewer_id"],
                "review_text": op["review_text"],
            })
        return {
            "sheet_no": sheet_no,
            "manuscript_id": manuscript_id,
            "editor_note": (editor_note or "").strip(),
            "item_count": len(items),
            "items": items,
            "created_at": ts,
            "message": "答复单已发出；条目按发单时有效且有文字的已交评阅从 1 编号",
        }


# ------------------------------------------------------------- author view

def _load_sheet(conn, sheet_no: str) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT id, sheet_no, manuscript_id, editor_note, created_at"
        " FROM response_sheets WHERE sheet_no = ?",
        (sheet_no,),
    ).fetchone()


def get_sheet_for_author(sheet_no: str) -> Dict[str, Any]:
    """Author-facing view.

    Reviewer identity and dispatch order numbers must never leave this
    function.  Withdrawn items expose only their number + status; their
    original text and any received reply are hidden.
    """
    conn = connect()
    try:
        sheet = _load_sheet(conn, sheet_no)
        if sheet is None:
            raise LookupError(f"response sheet {sheet_no} not found or no longer valid")
        rows = conn.execute(
            "SELECT i.item_no, i.assignment_id, i.review_text_snapshot,"
            " a.status AS assignment_status, r.content AS reply_content,"
            " r.created_at AS reply_at"
            " FROM response_sheet_items i"
            " JOIN assignments a ON a.id = i.assignment_id"
            " LEFT JOIN author_responses r ON r.assignment_id = i.assignment_id"
            " WHERE i.sheet_id = ? ORDER BY i.item_no",
            (sheet["id"],),
        ).fetchall()
    finally:
        conn.close()

    items: List[Dict[str, Any]] = []
    for r in rows:
        if r["assignment_status"] == "void":
            # recusal took effect: hide original text and received reply
            items.append({"item_no": r["item_no"], "status": "withdrawn"})
        else:
            item = {
                "item_no": r["item_no"],
                "status": "active",
                # review text comes from the frozen issue-time snapshot
                "review_text": r["review_text_snapshot"],
            }
            if r["reply_content"] is not None:
                item["response"] = {"content": r["reply_content"], "submitted_at": r["reply_at"]}
            items.append(item)
    return {
        "sheet_no": sheet["sheet_no"],
        "manuscript_id": sheet["manuscript_id"],
        "editor_note": sheet["editor_note"],
        "created_at": sheet["created_at"],
        "items": items,
    }


# ------------------------------------------------------------- editor view

def list_sheets(manuscript_id: Optional[str] = None) -> Dict[str, Any]:
    """Editor-side listing: full provenance (reviewer id, order number) —
    this endpoint is not exposed to authors."""
    conn = connect()
    try:
        if manuscript_id is not None:
            if conn.execute(
                "SELECT 1 FROM manuscripts WHERE id = ?", (manuscript_id,)
            ).fetchone() is None:
                raise LookupError(f"manuscript {manuscript_id} not found")
            sheet_rows = conn.execute(
                "SELECT * FROM response_sheets WHERE manuscript_id = ? ORDER BY id",
                (manuscript_id,),
            ).fetchall()
        else:
            sheet_rows = conn.execute(
                "SELECT * FROM response_sheets ORDER BY id"
            ).fetchall()

        sheets: List[Dict[str, Any]] = []
        for s in sheet_rows:
            item_rows = conn.execute(
                "SELECT i.item_no, i.assignment_id, i.review_text_snapshot,"
                " a.order_no, a.reviewer_id, a.status AS assignment_status,"
                " r.content AS reply_content, r.created_at AS reply_at"
                " FROM response_sheet_items i"
                " JOIN assignments a ON a.id = i.assignment_id"
                " LEFT JOIN author_responses r ON r.assignment_id = i.assignment_id"
                " WHERE i.sheet_id = ? ORDER BY i.item_no",
                (s["id"],),
            ).fetchall()
            items = []
            for r in item_rows:
                withdrawn = r["assignment_status"] == "void"
                item = {
                    "item_no": r["item_no"],
                    "status": "withdrawn" if withdrawn else "active",
                    "order_no": r["order_no"],
                    "reviewer_id": r["reviewer_id"],
                    "review_text": None if withdrawn else r["review_text_snapshot"],
                }
                # withdrawn items hide any received reply entirely
                if not withdrawn and r["reply_content"] is not None:
                    item["response"] = {
                        "content": r["reply_content"],
                        "submitted_at": r["reply_at"],
                    }
                items.append(item)
            sheets.append({
                "sheet_no": s["sheet_no"],
                "manuscript_id": s["manuscript_id"],
                "editor_note": s["editor_note"],
                "created_at": s["created_at"],
                "item_count": len(items),
                "items": items,
            })
    finally:
        conn.close()
    return {"sheets": sheets}


# ----------------------------------------------------- author reply intake

def submit_responses(sheet_no: str, replies: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Book one or more point-by-point replies.

    Per-item outcomes (HTTP 200 wraps all of them):
      * ``accepted``        – first reply for this opinion, now booked
      * ``already_received`` – an earlier reply wins; its content is echoed
      * ``withdrawn``       – item's opinion was voided by a recusal; rejected
      * ``not_found``       – no such item on this sheet; rejected
    Empty/blank content is rejected as ``empty``.
    """
    with txn() as conn:
        sheet = _load_sheet(conn, sheet_no)
        if sheet is None:
            raise LookupError(f"response sheet {sheet_no} not found or no longer valid")

        results: List[Dict[str, Any]] = []
        accepted = 0
        for req in replies:
            item_no = req.get("item_no")
            content = (req.get("content") or "").strip()
            base: Dict[str, Any] = {"item_no": item_no}

            item = conn.execute(
                "SELECT id, assignment_id FROM response_sheet_items"
                " WHERE sheet_id = ? AND item_no = ?",
                (sheet["id"], item_no),
            ).fetchone()
            if item is None:
                results.append({**base, "status": "not_found",
                                "message": "该答复单上没有这个条目号"})
                continue
            if not content:
                results.append({**base, "status": "empty",
                                "message": "答复内容为空，已拒收"})
                continue

            assignment = conn.execute(
                "SELECT status FROM assignments WHERE id = ?",
                (item["assignment_id"],),
            ).fetchone()
            if assignment is None or assignment["status"] == "void":
                results.append({**base, "status": "withdrawn",
                                "message": "该条目对应意见已因回避撤回，答复拒收"})
                continue

            existing = conn.execute(
                "SELECT ar.content, ar.created_at, rs.sheet_no"
                " FROM author_responses ar"
                " JOIN response_sheets rs ON rs.id = ar.sheet_id"
                " WHERE ar.assignment_id = ?",
                (item["assignment_id"],),
            ).fetchone()
            if existing is not None:
                # same effective opinion, whichever sheet it came through
                results.append({
                    **base,
                    "status": "already_received",
                    "message": "该意见的答复已先入账，仅返回已收内容",
                    "received": {
                        "content": existing["content"],
                        "submitted_at": existing["created_at"],
                        "via_sheet_no": existing["sheet_no"],
                    },
                })
                continue

            ts = now()
            try:
                conn.execute(
                    "INSERT INTO author_responses"
                    "(assignment_id, sheet_id, item_no, content, created_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (item["assignment_id"], sheet["id"], item_no, content, ts),
                )
            except sqlite3.IntegrityError:
                # concurrent first-post race: the other transaction's reply wins
                existing = conn.execute(
                    "SELECT ar.content, ar.created_at, rs.sheet_no"
                    " FROM author_responses ar"
                    " JOIN response_sheets rs ON rs.id = ar.sheet_id"
                    " WHERE ar.assignment_id = ?",
                    (item["assignment_id"],),
                ).fetchone()
                results.append({
                    **base,
                    "status": "already_received",
                    "message": "该意见的答复已先入账，仅返回已收内容",
                    "received": {
                        "content": existing["content"],
                        "submitted_at": existing["created_at"],
                        "via_sheet_no": existing["sheet_no"],
                    },
                })
                continue
            accepted += 1
            results.append({
                **base,
                "status": "accepted",
                "message": "答复已入账",
                "response": {"content": content, "submitted_at": ts},
            })

        return {
            "sheet_no": sheet_no,
            "submitted": len(replies),
            "accepted": accepted,
            "results": results,
        }
