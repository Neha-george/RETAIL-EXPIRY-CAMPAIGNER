"""Core end-to-end campaign orchestrator (NO_ACTION, NOTIFY, DISCOUNT)."""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime

from src.agent.filters import filter_eligible_customers, scan_expiring_batches
from src.agent.messages import render_customer_message
from src.agent.parser import parse_manager_instruction
from src.agent.signals import build_customer_signal_contexts
from src.config import compute_discount_paise, get_settings
from src.db.connection import transaction
from src.llm.client import LLMClientProtocol
from src.models import CustomerSignalContext, LLMCustomerDecision, LLMItemDecision


def check_forward_only_date(conn: sqlite3.Connection, today: date) -> None:
    """Enforce forward-only simulation dates unless demo data was reset."""
    row = conn.execute("SELECT MAX(run_date) AS max_d FROM campaign_runs").fetchone()
    if row and row["max_d"]:
        last_d = date.fromisoformat(row["max_d"])
        if today < last_d:
            raise ValueError(
                f"Simulation date {today.isoformat()} is earlier than last run date "
                f"{last_d.isoformat()}. Reset demo data to move backwards."
            )


def _ensure_daily_ledger(conn: sqlite3.Connection, today_str: str, budget_paise: int) -> int:
    """Initialize or update daily_budget_ledger and return remaining_budget_paise."""
    row = conn.execute(
        "SELECT * FROM daily_budget_ledger WHERE date = ?", (today_str,)
    ).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO daily_budget_ledger (date, allocated_budget_paise, reserved_budget_paise, spent_budget_paise) "
            "VALUES (?, ?, 0, 0)",
            (today_str, budget_paise),
        )
        return budget_paise

    committed = int(row["reserved_budget_paise"]) + int(row["spent_budget_paise"])
    new_alloc = max(committed, budget_paise)
    conn.execute(
        "UPDATE daily_budget_ledger SET allocated_budget_paise = ? WHERE date = ?",
        (new_alloc, today_str),
    )
    return new_alloc - committed


def _replace_old_proposed_campaigns(conn: sqlite3.Connection, today_str: str) -> None:
    """Delete unapproved (proposed) campaigns for today when starting a new run."""
    conn.execute(
        """
        DELETE FROM campaigns
        WHERE status = 'proposed'
          AND run_id IN (SELECT id FROM campaign_runs WHERE run_date = ?)
        """,
        (today_str,),
    )


def _safe_fallback_customer_decision(
    ctx: CustomerSignalContext,
    today: date,
    note: str,
) -> tuple[LLMCustomerDecision, str]:
    """Deterministic NOTIFY or NO_ACTION fallback when LLM is unavailable or fails."""
    items: list[LLMItemDecision] = []
    for p in ctx.products:
        strat = "NOTIFY" if (p.available_stock >= 1 and p.urgency_score >= 0.50) else "NO_ACTION"
        items.append(
            LLMItemDecision(
                product_id=p.product_id,
                batch_id=p.batch_id,
                strategy=strat,
                offer_value=0,
                quantity=1,
                valid_until=today,
                reason=f"Fallback {strat}: {note} (urgency={p.urgency_score}, at_risk={p.at_risk_units}).",
            )
        )
    return (
        LLMCustomerDecision(
            customer_id=ctx.customer_id,
            items=items,
            message_hook="Today's fresh perishable picks are available in-store:",
        ),
        "fallback",
    )


def run_core_campaign(
    conn: sqlite3.Connection,
    today: date,
    budget_input_paise: int,
    instruction_text: str = "",
    llm_client: LLMClientProtocol | None = None,
    allow_last_day_floor_exception: bool = False,
) -> dict:
    """Execute the core campaign pipeline and persist proposed campaigns."""
    settings = get_settings()
    today_str = today.isoformat()
    now_ts = datetime.now().isoformat(timespec="seconds")

    check_forward_only_date(conn, today)

    parsed_inst, inst_applied = parse_manager_instruction(instruction_text, llm_client)
    eff_max_disc = min(
        settings.max_discount_pct,
        parsed_inst.max_discount_override if parsed_inst.max_discount_override is not None else settings.max_discount_pct,
        settings.prefer_low_discount_cap_pct if parsed_inst.prefer_low_discount else settings.max_discount_pct,
    )

    with transaction(conn, immediate=True):
        _replace_old_proposed_campaigns(conn, today_str)
        remaining_budget = _ensure_daily_ledger(conn, today_str, budget_input_paise)
        cur = conn.execute(
            """
            INSERT INTO campaign_runs (
                run_date, budget_input_paise, manager_instruction,
                parsed_instruction_json, instruction_applied, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                today_str,
                budget_input_paise,
                instruction_text,
                parsed_inst.model_dump_json(),
                1 if inst_applied else 0,
                now_ts,
            ),
        )
        run_id = int(cur.lastrowid)

    batches = scan_expiring_batches(conn, today)
    eligible = filter_eligible_customers(conn, today)
    contexts = build_customer_signal_contexts(
        conn,
        today=today,
        batches=batches,
        eligible_customers=eligible,
        allow_last_day_floor_exception=allow_last_day_floor_exception,
    )

    if not batches or not contexts:
        return {
            "run_id": run_id,
            "instruction_applied": inst_applied,
            "parsed_instruction": parsed_inst,
            "campaigns_created": 0,
            "remaining_budget_paise": remaining_budget,
        }

    cust_names = {int(c["id"]): c["name"] for c in eligible}
    ctx_by_cid = {c.customer_id: c for c in contexts}

    # Batch LLM calls (<= 10 customers per batch)
    decisions: list[tuple[LLMCustomerDecision, str, str]] = []
    batch_size = settings.llm_batch_size
    is_mock_client = llm_client is not None and not hasattr(llm_client, "_client")
    llm_source = "mock" if is_mock_client else "llm"

    for i in range(0, len(contexts), batch_size):
        chunk = contexts[i : i + batch_size]
        if llm_client is None:
            for c in chunk:
                dec, gs = _safe_fallback_customer_decision(c, today, "No LLM client configured")
                decisions.append((dec, gs, "fallback"))
            continue
        try:
            resp = llm_client.decide_batch(
                today=today,
                remaining_budget_paise=remaining_budget,
                effective_max_discount=eff_max_disc,
                parsed_instruction=parsed_inst,
                contexts=chunk,
            )
            expected_cids = {c.customer_id for c in chunk}
            seen_cids: set[int] = set()
            dup_cids: set[int] = set()
            by_id: dict[int, LLMCustomerDecision] = {}

            for d in resp.decisions:
                if d.customer_id not in expected_cids:
                    continue  # Reject invented customer_id
                if d.customer_id in seen_cids:
                    dup_cids.add(d.customer_id)
                else:
                    seen_cids.add(d.customer_id)
                    by_id[d.customer_id] = d

            for c in chunk:
                if c.customer_id in dup_cids:
                    dec, gs = _safe_fallback_customer_decision(c, today, "Duplicate customer_id in LLM output")
                    decisions.append((dec, gs, "fallback"))
                    continue
                if c.customer_id not in by_id:
                    dec, gs = _safe_fallback_customer_decision(c, today, "Missing customer_id in LLM output")
                    decisions.append((dec, gs, "fallback"))
                    continue

                cand = by_id[c.customer_id]
                expected_pids = {p.product_id: p for p in c.products}
                seen_pids: set[int] = set()
                item_errors: list[str] = []
                for it in cand.items:
                    if it.product_id not in expected_pids:
                        item_errors.append(f"invented product_id={it.product_id}")
                    elif it.product_id in seen_pids:
                        item_errors.append(f"duplicate product_id={it.product_id}")
                    else:
                        seen_pids.add(it.product_id)
                        if it.batch_id != expected_pids[it.product_id].batch_id:
                            item_errors.append(f"mismatched batch_id={it.batch_id}")
                    if it.strategy not in ("NO_ACTION", "NOTIFY", "DISCOUNT"):
                        item_errors.append(f"invalid core strategy={it.strategy}")
                    if it.strategy in ("NO_ACTION", "NOTIFY") and it.offer_value != 0:
                        item_errors.append(f"non-zero offer_value for {it.strategy}")
                missing_pids = set(expected_pids.keys()) - seen_pids
                if missing_pids:
                    item_errors.append(f"missing product_ids={sorted(missing_pids)}")

                if item_errors:
                    dec, gs = _safe_fallback_customer_decision(
                        c, today, f"Invalid LLM item decisions: {'; '.join(item_errors)}"
                    )
                    decisions.append((dec, gs, "fallback"))
                else:
                    decisions.append((cand, "passed", llm_source))
        except Exception as exc:
            for c in chunk:
                dec, gs = _safe_fallback_customer_decision(c, today, f"LLM error: {type(exc).__name__}")
                decisions.append((dec, gs, "fallback"))

    created_count = 0
    with transaction(conn, immediate=True):
        for dec, g_status, dec_source in decisions:
            ctx = ctx_by_cid.get(dec.customer_id)
            if ctx is None:
                continue
            prod_map = {p.product_id: p for p in ctx.products}
            rendered_items: list[dict] = []
            total_cost = 0

            for item in dec.items:
                sig = prod_map.get(item.product_id)
                if sig is None:
                    continue
                offer_cost = (
                    compute_discount_paise(sig.unit_price_paise * item.quantity, item.offer_value)
                    if item.strategy == "DISCOUNT"
                    else 0
                )
                total_cost += offer_cost
                rendered_items.append(
                    {
                        "product_id": sig.product_id,
                        "product_name": sig.product_name,
                        "batch_id": sig.batch_id,
                        "quantity": item.quantity,
                        "strategy": item.strategy,
                        "offer_value": item.offer_value if item.strategy == "DISCOUNT" else 0,
                        "offer_cost_paise": offer_cost,
                        "unit_price_paise": sig.unit_price_paise,
                        "unit_cost_paise": sig.unit_cost_paise,
                        "expiry_date": sig.expiry_date.isoformat(),
                        "valid_until": today_str,
                        "llm_reason": item.reason,
                        "final_decision_note": "" if g_status == "passed" else "Fallback applied",
                        "guardrail_status": g_status,
                    }
                )

            if not rendered_items:
                continue

            draft = render_customer_message(
                cust_names.get(dec.customer_id, "Customer"),
                dec.message_hook,
                rendered_items,
                today,
            )
            c_cur = conn.execute(
                """
                INSERT INTO campaigns (run_id, customer_id, total_offer_cost_paise, message_hook, message_draft, status, created_at)
                VALUES (?, ?, ?, ?, ?, 'proposed', ?)
                """,
                (run_id, dec.customer_id, total_cost, dec.message_hook, draft, now_ts),
            )
            camp_id = int(c_cur.lastrowid)
            created_count += 1

            for ri in rendered_items:
                conn.execute(
                    """
                    INSERT INTO campaign_items (
                        campaign_id, product_id, batch_id, quantity, strategy,
                        offer_value, offer_cost_paise, unit_price_paise, unit_cost_paise,
                        expiry_date, valid_until, llm_reason, final_decision_note, guardrail_status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        camp_id, ri["product_id"], ri["batch_id"], ri["quantity"], ri["strategy"],
                        ri["offer_value"], ri["offer_cost_paise"], ri["unit_price_paise"], ri["unit_cost_paise"],
                        ri["expiry_date"], ri["valid_until"], ri["llm_reason"], ri["final_decision_note"], ri["guardrail_status"],
                    ),
                )

            conn.execute(
                """
                INSERT INTO decision_logs (run_id, campaign_id, stage, entity_ref, payload_json, created_at)
                VALUES (?, ?, 'core_run', ?, ?, ?)
                """,
                (
                    run_id,
                    camp_id,
                    f"cust:{dec.customer_id}",
                    json.dumps(
                        {
                            "decision_source": dec_source,
                            "original_llm_proposal": dec.model_dump(mode="json"),
                            "guardrail_status": g_status,
                        }
                    ),
                    now_ts,
                ),
            )

    return {
        "run_id": run_id,
        "instruction_applied": inst_applied,
        "parsed_instruction": parsed_inst,
        "campaigns_created": created_count,
        "remaining_budget_paise": remaining_budget,
    }
