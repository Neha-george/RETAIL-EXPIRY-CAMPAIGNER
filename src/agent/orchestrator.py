"""Core end-to-end campaign orchestrator (NO_ACTION, NOTIFY, DISCOUNT)."""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from datetime import date, datetime

from src.agent.allocator import CandidateOpportunity, score_and_allocate
from src.agent.filters import filter_eligible_customers, scan_expiring_batches
from src.agent.guardrails import build_safe_fallback_item, validate_item_decision
from src.agent.lifecycle import expire_stale_reservations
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


def _fallback_customer_candidates(
    ctx: CustomerSignalContext,
    today: date,
    note: str,
) -> list[CandidateOpportunity]:
    out: list[CandidateOpportunity] = []
    for p in ctx.products:
        fb, fb_note = build_safe_fallback_item(p, today, note)
        out.append(
            CandidateOpportunity(
                customer_id=ctx.customer_id,
                context=ctx,
                prod_sig=p,
                proposal=fb,
                original_reason=fb.reason,
                guardrail_status="fallback",
                final_decision_note=fb_note,
                offer_cost_paise=0,
                reconsidered=True,
                decision_source="fallback",
            )
        )
    return out


def run_core_campaign(
    conn: sqlite3.Connection,
    today: date,
    budget_input_paise: int,
    instruction_text: str = "",
    llm_client: LLMClientProtocol | None = None,
    allow_last_day_floor_exception: bool = False,
) -> dict:
    """Execute the core campaign pipeline with guardrails, max-1 reconsideration, and allocation."""
    settings = get_settings()
    today_str = today.isoformat()
    now_ts = datetime.now().isoformat(timespec="seconds")

    check_forward_only_date(conn, today)
    expire_stale_reservations(conn, today)

    parsed_inst, inst_applied = parse_manager_instruction(instruction_text, llm_client)
    eff_max_disc = min(
        settings.max_discount_pct,
        parsed_inst.max_discount_override
        if parsed_inst.max_discount_override is not None
        else settings.max_discount_pct,
        settings.prefer_low_discount_cap_pct
        if parsed_inst.prefer_low_discount
        else settings.max_discount_pct,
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
    is_mock_client = llm_client is not None and not hasattr(llm_client, "_client")
    llm_source = "mock" if is_mock_client else "llm"

    all_candidates: list[CandidateOpportunity] = []
    hooks_by_cid: dict[int, str] = {}
    orig_proposals_by_cid: dict[int, dict] = {}

    batch_size = settings.llm_batch_size
    for i in range(0, len(contexts), batch_size):
        chunk = contexts[i : i + batch_size]
        if llm_client is None:
            for c in chunk:
                all_candidates.extend(_fallback_customer_candidates(c, today, "No LLM client configured"))
                hooks_by_cid[c.customer_id] = "Today's fresh perishable picks:"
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
                    continue
                if d.customer_id in seen_cids:
                    dup_cids.add(d.customer_id)
                else:
                    seen_cids.add(d.customer_id)
                    by_id[d.customer_id] = d

            for c in chunk:
                if c.customer_id in dup_cids:
                    all_candidates.extend(_fallback_customer_candidates(c, today, "Duplicate customer_id"))
                    hooks_by_cid[c.customer_id] = "Today's fresh perishable picks:"
                    continue
                if c.customer_id not in by_id:
                    all_candidates.extend(_fallback_customer_candidates(c, today, "Missing customer_id"))
                    hooks_by_cid[c.customer_id] = "Today's fresh perishable picks:"
                    continue

                cand_dec = by_id[c.customer_id]
                hooks_by_cid[c.customer_id] = cand_dec.message_hook
                orig_proposals_by_cid[c.customer_id] = cand_dec.model_dump(mode="json")

                expected_pids = {p.product_id: p for p in c.products}
                items_by_pid: dict[int, LLMItemDecision] = {}
                dup_pids: set[int] = set()
                for it in cand_dec.items:
                    if it.product_id not in expected_pids:
                        continue
                    if it.product_id in items_by_pid:
                        dup_pids.add(it.product_id)
                    else:
                        items_by_pid[it.product_id] = it

                for pid, p_sig in expected_pids.items():
                    if pid in dup_pids or pid not in items_by_pid:
                        reason_note = "Duplicate product_id" if pid in dup_pids else "Missing product_id"
                        fb, fb_note = build_safe_fallback_item(p_sig, today, reason_note)
                        all_candidates.append(
                            CandidateOpportunity(
                                customer_id=c.customer_id,
                                context=c,
                                prod_sig=p_sig,
                                proposal=fb,
                                original_reason=fb.reason,
                                guardrail_status="fallback",
                                final_decision_note=fb_note,
                                offer_cost_paise=0,
                                reconsidered=True,
                                decision_source="fallback",
                            )
                        )
                        continue

                    item_dec = items_by_pid[pid]
                    gres = validate_item_decision(
                        item_dec,
                        p_sig,
                        today=today,
                        effective_max_discount=eff_max_disc,
                        remaining_budget_paise=remaining_budget,
                    )
                    if gres.passed:
                        all_candidates.append(
                            CandidateOpportunity(
                                customer_id=c.customer_id,
                                context=c,
                                prod_sig=p_sig,
                                proposal=item_dec,
                                original_reason=item_dec.reason,
                                guardrail_status="passed",
                                final_decision_note="",
                                offer_cost_paise=gres.offer_cost_paise,
                                reconsidered=False,
                                decision_source=llm_source,
                            )
                        )
                        continue

                    # 1x guardrail reconsideration
                    try:
                        re_dec = llm_client.reconsider_item(
                            today=today,
                            customer_context=c,
                            original_item=item_dec,
                            errors=gres.errors,
                            remaining_budget_paise=remaining_budget,
                            available_stock=p_sig.available_stock,
                        )
                        gres2 = validate_item_decision(
                            re_dec,
                            p_sig,
                            today=today,
                            effective_max_discount=eff_max_disc,
                            remaining_budget_paise=remaining_budget,
                        )
                        if gres2.passed:
                            all_candidates.append(
                                CandidateOpportunity(
                                    customer_id=c.customer_id,
                                    context=c,
                                    prod_sig=p_sig,
                                    proposal=re_dec,
                                    original_reason=item_dec.reason,
                                    guardrail_status="reconsidered_passed",
                                    final_decision_note=f"Reconsidered after guardrail errors: {'; '.join(gres.errors)}",
                                    offer_cost_paise=gres2.offer_cost_paise,
                                    reconsidered=True,
                                    decision_source=llm_source,
                                )
                            )
                            continue
                        err_list = gres2.errors
                    except Exception as exc:
                        err_list = gres.errors + [f"reconsider error: {type(exc).__name__}"]

                    fb, fb_note = build_safe_fallback_item(p_sig, today, "; ".join(err_list))
                    all_candidates.append(
                        CandidateOpportunity(
                            customer_id=c.customer_id,
                            context=c,
                            prod_sig=p_sig,
                            proposal=fb,
                            original_reason=item_dec.reason,
                            guardrail_status="fallback",
                            final_decision_note=fb_note,
                            offer_cost_paise=0,
                            reconsidered=True,
                            decision_source="fallback",
                        )
                    )
        except Exception as exc:
            for c in chunk:
                all_candidates.extend(
                    _fallback_customer_candidates(c, today, f"LLM error: {type(exc).__name__}")
                )
                hooks_by_cid[c.customer_id] = "Today's fresh perishable picks:"

    allocated, _budget_left = score_and_allocate(
        all_candidates,
        today=today,
        remaining_budget_paise=remaining_budget,
        effective_max_discount=eff_max_disc,
        parsed_instruction=parsed_inst,
        llm_client=llm_client,
    )

    # Comparable baseline: flat 25% discount under identical budget, stock & safety constraints
    base_budget = remaining_budget
    base_stock: dict[int, int] = {
        c.prod_sig.batch_id: c.prod_sig.available_stock for c in allocated
    }
    baseline_cost_paise = 0
    for c in allocated:
        if c.proposal.strategy == "NO_ACTION":
            continue
        bid = c.prod_sig.batch_id
        qty = c.proposal.quantity
        total_p = c.prod_sig.unit_price_paise * qty
        flat_cost = compute_discount_paise(total_p, settings.baseline_flat_discount_pct)
        floor_ok = (total_p - flat_cost) >= (c.prod_sig.unit_floor_paise * qty)
        if floor_ok and base_stock[bid] >= qty and flat_cost <= base_budget:
            baseline_cost_paise += flat_cost
            base_budget -= flat_cost
            base_stock[bid] -= qty

    actual_cost_paise = sum(c.offer_cost_paise for c in allocated)
    units_covered = sum(
        c.proposal.quantity for c in allocated if c.proposal.strategy != "NO_ACTION"
    )
    est_cost_avoided = baseline_cost_paise - actual_cost_paise

    by_customer: dict[int, list[CandidateOpportunity]] = defaultdict(list)
    for cand in allocated:
        by_customer[cand.customer_id].append(cand)

    created_count = 0
    with transaction(conn, immediate=True):
        for cid, items in by_customer.items():
            total_cost = sum(it.offer_cost_paise for it in items)
            hook = hooks_by_cid.get(cid, "Fresh picks for you today:")
            rendered_dicts = [
                {
                    "product_id": it.prod_sig.product_id,
                    "product_name": it.prod_sig.product_name,
                    "batch_id": it.prod_sig.batch_id,
                    "quantity": it.proposal.quantity,
                    "strategy": it.proposal.strategy,
                    "offer_value": it.proposal.offer_value if it.proposal.strategy == "DISCOUNT" else 0,
                    "offer_cost_paise": it.offer_cost_paise,
                    "unit_price_paise": it.prod_sig.unit_price_paise,
                    "unit_cost_paise": it.prod_sig.unit_cost_paise,
                    "expiry_date": it.prod_sig.expiry_date.isoformat(),
                    "valid_until": today_str,
                    "llm_reason": it.original_reason,
                    "final_decision_note": it.final_decision_note,
                    "guardrail_status": it.guardrail_status,
                }
                for it in items
            ]
            draft = render_customer_message(
                cust_names.get(cid, "Customer"), hook, rendered_dicts, today
            )
            c_cur = conn.execute(
                """
                INSERT INTO campaigns (run_id, customer_id, total_offer_cost_paise, message_hook, message_draft, status, created_at)
                VALUES (?, ?, ?, ?, ?, 'proposed', ?)
                """,
                (run_id, cid, total_cost, hook, draft, now_ts),
            )
            camp_id = int(c_cur.lastrowid)
            created_count += 1

            for ri in rendered_dicts:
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

            sources = {it.decision_source for it in items}
            dec_source = "fallback" if sources == {"fallback"} else llm_source
            conn.execute(
                """
                INSERT INTO decision_logs (run_id, campaign_id, stage, entity_ref, payload_json, created_at)
                VALUES (?, ?, 'allocated_run', ?, ?, ?)
                """,
                (
                    run_id,
                    camp_id,
                    f"cust:{cid}",
                    json.dumps(
                        {
                            "decision_source": dec_source,
                            "original_llm_proposal": orig_proposals_by_cid.get(cid),
                            "final_decision": rendered_dicts,
                        }
                    ),
                    now_ts,
                ),
            )

        conn.execute(
            "UPDATE campaign_runs SET estimated_cost_avoided_paise = ?, units_covered = ? WHERE id = ?",
            (est_cost_avoided, units_covered, run_id),
        )

    return {
        "run_id": run_id,
        "instruction_applied": inst_applied,
        "parsed_instruction": parsed_inst,
        "campaigns_created": created_count,
        "remaining_budget_paise": remaining_budget,
        "estimated_cost_avoided_paise": est_cost_avoided,
        "units_covered": units_covered,
    }
