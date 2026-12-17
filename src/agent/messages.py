"""Deterministic offer message builder from validated campaign items."""

from __future__ import annotations

from datetime import date

from src.config import compute_discount_paise, format_inr


def render_customer_message(
    customer_name: str,
    message_hook: str,
    items: list[dict],
    today: date,
) -> str:
    """Build one combined on-screen message draft from validated item fields.

    NO_ACTION items are excluded. If no actionable items remain, returns "".
    """
    actionable = [it for it in items if it["strategy"] != "NO_ACTION"]
    if not actionable:
        return ""

    first_name = customer_name.strip().split()[0] if customer_name.strip() else "Customer"
    lines = [
        f"Hi {first_name},",
        message_hook.strip() if message_hook.strip() else "Fresh picks reserved for you today:",
        "",
    ]

    for it in actionable:
        qty = int(it["quantity"])
        unit_price = int(it["unit_price_paise"])
        total_price = unit_price * qty
        name = it.get("product_name", f"Product #{it['product_id']}")
        valid_until = it.get("valid_until", today.isoformat())

        if it["strategy"] == "DISCOUNT":
            pct = int(it["offer_value"])
            disc_paise = compute_discount_paise(total_price, pct)
            final_paise = total_price - disc_paise
            lines.append(
                f"- {name} (x{qty}): {pct}% OFF — {format_inr(final_paise)} "
                f"(was {format_inr(total_price)}), valid until {valid_until}"
            )
        else:
            lines.append(
                f"- {name} (x{qty}): Freshness alert at {format_inr(total_price)}, "
                f"available today ({valid_until}) while stock lasts"
            )

    lines.append("")
    lines.append("Show this message at checkout to redeem.")
    return "\n".join(lines)
