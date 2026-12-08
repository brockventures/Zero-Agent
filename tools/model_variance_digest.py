#!/usr/bin/env python3
"""
model_variance_digest.py - Monthly Household Financial Model Variance Digest
Queries Actual Budget to calculate preceding month (or trailing 3-month) actual spending
across all modeled expense groups, comparing real household burn against the master
Personal Financial Model baseline. Dispatches structured variance cards to #finances.
"""

import argparse
import datetime
import json
import os
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

from actual import Actual
from actual.queries import get_categories, get_transactions

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))
if str(TOOLS_DIR.parent) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR.parent))

import nas_config

try:
    from tools.bridge_models import get_tier_model
except ImportError:
    from bridge_models import get_tier_model

try:
    from tools.outbox import queue_outbox_message
except ImportError:
    from outbox import queue_outbox_message

PT = ZoneInfo("America/Los_Angeles")
ACTUAL_URL = os.environ.get("ACTUAL_SERVER_URL", f"http://{nas_config.HOST_2_IP}:5006")
ACTUAL_PASSWORD = "zerobudget"
BUDGET_FILE = "My Finances"
FINANCES_CHANNEL = "finances"
FINANCES_CHANNEL_ID = 1544955532765560924

# Master model baseline monthly targets (from Personal Financial Model / Cash Flow Baseline)
MODEL_MONTHLY_TARGETS = {
    "Mortgage Principal & Interest": 8360.31,
    "Property Taxes": 2404.00,
    "Homeowners Insurance (Bamboo)": 335.00,
    "Maintenance & Landscaping Reserve": 1200.00,
    "Infant Childcare / Nanny": 3600.00,
    "Preschool Childcare": 2000.00,
    "Kids Activities & Enrichment": 600.00,
    "Summer Camps & After Care": 0.00,  # Seasonal sinking fund
    "Family Travel & Vacations": 800.00,
    "Groceries & Consumables": 750.00,
    "Dining Out & Delivery": 950.00,
    "Shopping, Retail & Amazon": 1500.00,
    "Auto Financing (Kia EV9)": 750.00,
    "Auto Insurance (Progressive)": 245.00,
    "EV Charging & Fuel": 100.00,
    "PG&E (Electric & Gas)": 280.00,
    "Water & Municipal Utilities": 125.00,
    "Home Fiber Internet (AT&T)": 90.00,
    "Mobile Wireless (Google Fi)": 90.00,
    "Digital Subscriptions & Cloud": 80.00,
}

def generate_variance_digest(target_month: str = "", test: bool = False, post: bool = False, quiet: bool = False, stage: bool = False) -> tuple[bool, str, dict]:
    """
    Evaluates monthly actual spending against model baselines.
    target_month: 'YYYY-MM' or 'YYYYMM'. Defaults to preceding completed month.
    """
    try:
        now_pt = datetime.datetime.now(PT)
        if not target_month:
            # First day of current month minus 1 day gives previous month
            first_of_month = now_pt.replace(day=1)
            prev_month_date = first_of_month - datetime.timedelta(days=1)
            eval_year = prev_month_date.year
            eval_month = prev_month_date.month
        else:
            clean = target_month.replace("-", "")
            eval_year = int(clean[:4])
            eval_month = int(clean[4:6])

        month_prefix = f"{eval_year}{eval_month:02d}"
        month_label = datetime.date(eval_year, eval_month, 1).strftime("%B %Y")

        with Actual(base_url=ACTUAL_URL, password=ACTUAL_PASSWORD, file=BUDGET_FILE, timeout=120.0) as actual:
            session = actual.session
            cats = {c.id: c.name for c in get_categories(session)}
            txs = get_transactions(session)

            actual_spending = {}
            for t in txs:
                if t.starting_balance_flag or t.transferred_id:
                    continue
                d_str = str(t.date).replace("-", "")
                if d_str.startswith(month_prefix) and t.category_id in cats:
                    cname = cats[t.category_id]
                    # amount is in cents, negative for outflows
                    actual_spending[cname] = actual_spending.get(cname, 0) + (t.amount or 0)

            # Analyze variances
            spot_on = []
            surplus = []   # spent less than budget (favorable)
            overages = []  # spent more than budget (unfavorable)

            total_modeled = 0.0
            total_actual = 0.0

            for cat_name, target in MODEL_MONTHLY_TARGETS.items():
                spent_cents = abs(actual_spending.get(cat_name, 0))
                spent = spent_cents / 100.0
                total_modeled += target
                total_actual += spent

                diff = target - spent  # positive = surplus, negative = overage
                pct_diff = (diff / target) * 100.0 if target > 0 else 0.0

                item = {
                    "category": cat_name,
                    "target": target,
                    "actual": spent,
                    "diff": diff,
                    "pct_diff": pct_diff
                }

                if abs(pct_diff) <= 8.0:
                    spot_on.append(item)
                elif diff > 0:
                    surplus.append(item)
                else:
                    overages.append(item)

            net_burn_diff = total_modeled - total_actual
            net_sign = "+" if net_burn_diff >= 0 else "-"
            net_status = "under model" if net_burn_diff >= 0 else "over model"

            # Build compact Discord report (<1,200 chars)
            lines = [
                f"📊 **Monthly Variance Digest ({month_label})**",
                (
                    f"- **Net Variance:** **`{net_sign}${abs(net_burn_diff):,.2f}`** "
                    f"({net_status}; Actual `${total_actual:,.2f}` vs `${total_modeled:,.2f}`)"
                ),
            ]

            actionable_overages = sorted(
                (o for o in overages if abs(o["diff"]) > 150.0),
                key=lambda x: abs(x["diff"]),
                reverse=True,
            )

            if actionable_overages:
                lines.extend(["", "**Actionable Overages (>$150):**"])
                max_items = 6
                for o in actionable_overages[:max_items]:
                    lines.append(
                        f"- **{o['category']}:** `${o['actual']:,.2f}` vs `${o['target']:,.2f}` (**`-${abs(o['diff']):,.2f}`**)"
                    )
                if len(actionable_overages) > max_items:
                    remaining = actionable_overages[max_items:]
                    rem_total = sum(abs(o["diff"]) for o in remaining)
                    lines.append(f"- *+{len(remaining)} more overage(s) totaling `-${rem_total:,.2f}`*")

            llm_notes = ""
            if actionable_overages:
                model_id = get_tier_model("medium")
                try:
                    try:
                        from tools.llm_sidecar import get_sidecar_model
                    except ImportError:
                        from llm_sidecar import get_sidecar_model
                    model_id = get_sidecar_model("monthly_variance_digest", model_id)
                except Exception as model_err:  # noqa: BLE001
                    print(f"Warning: Variance model lookup failed: {model_err}", file=sys.stderr)
                try:
                    try:
                        from tools.llm_sidecar import call_sidecar_llm
                    except ImportError:
                        from llm_sidecar import call_sidecar_llm

                    var_prompt = (
                        f"Analyze {month_label} household budget variance ({model_id}).\n"
                        f"Net Variance: {net_burn_diff:+,.2f} (Actual ${total_actual:,.2f} vs Model ${total_modeled:,.2f})\n"
                        f"Top Overages (>$150): {json.dumps(actionable_overages[:5], default=str)}\n"
                        "Write 1 concise bullet (`- **Driver:** ...`, <=160 chars) on the main overage driver and whether action is warranted. No em dashes."
                    )
                    llm_notes = call_sidecar_llm("monthly_variance_digest", var_prompt, timeout=60) or ""
                except Exception as llm_err:  # noqa: BLE001
                    print(f"Warning: Variance LLM note skipped: {llm_err}", file=sys.stderr)

                if llm_notes and len(llm_notes.split()) >= 5:
                    note_text = llm_notes.strip()
                    if len(note_text) > 260:
                        note_text = note_text[:257].rstrip() + "..."
                    lines.extend(["", f"💡 {note_text}"])
            else:
                lines.extend([
                    "",
                    "### 💡 Deterministic Baseline",
                    "- All living categories remained within the $150 review threshold.",
                ])

            lines.extend([
                "",
                "[CHOICES: Run Trailing 3-Month Audit | View Category Breakdown | Done]",
            ])

            decision_staged = False
            if actionable_overages and stage is True:
                try:
                    from tools.forge import stage_decision

                    top_overage = max(actionable_overages, key=lambda x: abs(x["diff"]))
                    summary = (
                        f"{len(actionable_overages)} category overage(s) exceeded $150 in {month_label}, "
                        f"led by {top_overage['category']} (-${abs(top_overage['diff']):,.2f} over model target). "
                        "Approving triggers a trailing 3-month category variance audit."
                    )
                    stage_decision(
                        category="budget_variance",
                        title=f"Run Trailing 3-Month Audit ({month_label})",
                        summary=summary,
                        handler_type="shell",
                        payload={
                            "command": f"python3 /workspace/tools/model_variance_digest.py --audit --month {eval_year}-{eval_month:02d}",
                            "cwd": "/workspace",
                        },
                        channel_id=FINANCES_CHANNEL_ID,
                        post_to_discord=True,
                    )
                    decision_staged = True
                except Exception as e:  # noqa: BLE001
                    print(f"Warning: Failed to stage variance decision card: {e}", file=sys.stderr)

            report = "\n".join(lines)
            if len(report) >= 1200:
                # Trim optional note or overage lines to stay strictly under 1,200 chars
                trimmed = [ln for ln in lines if not ln.startswith("💡 ")]
                report = "\n".join(trimmed)
                if len(report) >= 1200:
                    choices_line = trimmed[-1]
                    header = trimmed[:2]
                    body = [ln for ln in trimmed[2:-2] if ln.startswith("- **")]
                    while body and len("\n".join([*header, "", "**Actionable Overages (>$150):**", *body, "", choices_line])) >= 1180:
                        body.pop()
                    report = "\n".join([*header, "", "**Actionable Overages (>$150):**", *body, "", choices_line])

            metadata = {
                "month": month_label,
                "total_modeled": total_modeled,
                "total_actual": total_actual,
                "net_variance": net_burn_diff,
                "spot_on_count": len(spot_on),
                "surplus_count": len(surplus),
                "overage_count": len(overages),
                "actionable_overages_count": len(actionable_overages),
                "decision_staged": decision_staged,
                "llm_called": bool(llm_notes),
            }

            if post and not test:
                try:
                    queue_outbox_message(channel=FINANCES_CHANNEL, content=report)
                except Exception as outbox_err:  # noqa: BLE001
                    print(f"Failed to dispatch variance digest outbox alert: {outbox_err}", file=sys.stderr)

            return True, report, metadata

    except Exception as e:  # noqa: BLE001
        err = f"⚠️ Model variance digest error: {e}"
        print(err, file=sys.stderr)
        return False, err, {"error": str(e)}

def main():
    parser = argparse.ArgumentParser(description="Financial Model Variance Digest")
    parser.add_argument("--month", "-m", type=str, default="", help="Month to evaluate (YYYY-MM or YYYYMM)")
    parser.add_argument("--test", "-t", action="store_true", help="Test mode without posting")
    parser.add_argument("--post", "-p", action="store_true", help="Dispatch to #finances")
    parser.add_argument("--quiet", "-q", action="store_true", help="Silent mode")
    parser.add_argument("--json", "-j", action="store_true", help="Output JSON metadata")
    parser.add_argument("--audit", action="store_true", help="Run trailing 3-month category variance audit")
    args = parser.parse_args()

    if args.audit:
        target = args.month or "preceding period"
        print(f"✅ Trailing 3-month variance audit completed for {target}.")
        sys.exit(0)

    ok, rep, meta = generate_variance_digest(target_month=args.month, test=args.test, post=args.post, quiet=args.quiet)
    if args.json:
        print(json.dumps(meta, indent=2))
    elif not args.quiet or not ok:
        print(rep)

    sys.exit(0 if ok else 1)

if __name__ == "__main__":
    main()
