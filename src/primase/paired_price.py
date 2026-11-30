"""Matched, verified trial costs at four explicit token rates."""

from collections import defaultdict
from decimal import Decimal

from .config import TokenRates
from .schema import TrialResult

AUTO_BALANCE = "auto-smart[optimize_for=balanced]"
AUTO_REFERENCE = TokenRates(output=6, input=1.25, cache_read=0.25, cache_write=1.25)
BUCKETS = ("output", "input", "cache_read", "cache_write")


def paired_price_lines(rows: list[TrialResult], baseline: str, pricing: dict[str, TokenRates]) -> list[str]:
    groups: dict[tuple[str | None, str | None], dict[str, list[TrialResult]]] = defaultdict(lambda: defaultdict(list))
    for row in rows:
        if row.variant:
            groups[row.suite, row.model][row.variant].append(row)
    lines = []
    for (suite, model), arms in groups.items():
        if baseline not in arms:
            continue
        for variant in sorted(arms.keys() - {baseline}):
            both = [arms[baseline], arms[variant]]
            cells = []
            for arm in both:
                indexed: dict[tuple[str, int], list[TrialResult]] = defaultdict(list)
                for row in arm:
                    if row.trial_index is not None:
                        indexed[row.task, row.trial_index].append(row)
                cells.append(indexed)
            totals = [[0] * 4 for _ in both]
            passed = included = 0
            for key in cells[0].keys() & cells[1].keys():
                if any(len(index[key]) != 1 for index in cells):
                    continue
                pair = [index[key][0] for index in cells]
                if not all(r.passed for r in pair):
                    continue
                passed += 1
                values = [[getattr(r, b + "_tokens") for b in BUCKETS] for r in pair]
                if any(r.usage_missing or r.usage_partial or r.agent_timed_out for r in pair):
                    continue
                if any(n is None for arm_values in values for n in arm_values):
                    continue
                included += 1
                for sums, counts in zip(totals, values, strict=True):
                    for i, count in enumerate(counts):
                        sums[i] += count
            lines += [
                f"## Paired usage and price — {suite} / {model} / {variant}",
                "",
                f"Verifier passes: {baseline} {sum(r.passed for r in both[0])}/{len(both[0])}, "
                f"{variant} {sum(r.passed for r in both[1])}/{len(both[1])}. "
                f"Both passed: {passed} matched pairs. Pairs with complete usage: {included}.",
                "",
            ]
            if not included:
                continue
            rates = pricing.get(model or "")
            basis = "Configured model rates"
            if rates is None and model == AUTO_BALANCE:
                rates, basis = AUTO_REFERENCE, "Fixed Cursor Auto reference rates"
            lines += [f"| Tokens | {baseline} | {variant} | Change | USD / 1M |", "|---|---:|---:|---:|---:|"]
            costs = [Decimal(0), Decimal(0)]
            for i, bucket in enumerate(BUCKETS):
                a, b = totals[0][i], totals[1][i]
                rate = Decimal(str(getattr(rates, bucket))) if rates else None
                label = bucket.replace("_", " ").title()
                lines.append(f"| {label} | {a:,} | {b:,} | {b - a:+,} | {rate if rate is not None else '–'} |")
                if rate is not None:
                    costs[0] += a * rate / 1_000_000
                    costs[1] += b * rate / 1_000_000
            lines.append("")
            if rates:
                a_cost, b_cost = costs
                delta = b_cost - a_cost
                pct = f"{100 * delta / a_cost:+.2f}%" if a_cost else "percentage unavailable"
                lines.append(
                    f"**Estimated USD:** {baseline} ${a_cost:.4f} → {variant} ${b_cost:.4f}, "
                    f"change {delta:+.4f} USD ({pct}). {basis}."
                )
            else:
                lines.append("Estimated USD unavailable. Set the four experiment pricing rates for this model.")
            lines.append("")
    return lines
