"""Focused, independent real-model acceptance for the Chinook peak-year case."""

from __future__ import annotations

import argparse
import json
import os
from collections import defaultdict
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

import psycopg
from fastapi.testclient import TestClient

from app.config import Settings
from app.llm.factory import build_llm
from scripts.serve import build_chinook_app

QUESTION = (
    "按客户档案国家统计 2021 年至 2025 年各国每年的曲目销售额。只保留五年累计曲目销售额超过 50 的国家，"
    "按累计金额降序排列。找出每个国家曲目销售额最高的年份，再只在该国自己的最高年份里列出曲目销售额前三的"
    "艺术家及贡献金额。最高年份并列取较早一年，艺术家金额并列按艺术家 ID 升序取满三位。"
)

# Interpret flat tabular output without requiring the model to copy a reference SQL statement.
_ALIASES = {
    "country": ("country", "customer_country", "国家", "客户国家", "客户档案国家"),
    "year": ("year", "yr", "sales_year", "annual_year", "calendar_year", "年份", "年度"),
    "annual": (
        "annual_track_sales_amount",
        "annual_sales_amount",
        "annual_amount",
        "yearly_track_sales_amount",
        "year_track_sales_amount",
        "track_sales_amount",
        "annual_sales",
        "year_sales",
        "sales_amount",
        "年度曲目销售额",
        "年度销售额",
        "曲目销售额",
    ),
    "peak": ("peak_year", "top_year", "best_year", "highest_sales_year", "最高年份", "峰值年份"),
    "total": (
        "total_track_sales_amount",
        "five_year_track_sales_amount",
        "total_sales_amount",
        "five_year_total",
        "five_year_total_track_sales_amount",
        "country_total",
        "total",
        "total_sales",
        "cumulative_track_sales_amount",
        "cumulative_sales_amount",
        "累计曲目销售额",
        "五年累计曲目销售额",
        "累计销售额",
    ),
    "artist_id": ("artist_id", "艺术家id", "艺术家编号"),
    "artist_name": ("artist_name", "artist", "艺术家", "艺术家名称"),
    "artist_amount": (
        "artist_track_sales_amount",
        "artist_sales_amount",
        "artist_amount",
        "artist_sales",
        "contribution_amount",
        "artist_contribution",
        "艺术家曲目销售额",
        "贡献金额",
    ),
}
_OPTIONAL = {
    "peak_amount": (
        "peak_year_track_sales_amount",
        "peak_year_sales_amount",
        "peak_year_sales",
        "peak_amount",
    ),
    "artist_rank": ("artist_rank", "artist_sales_rank", "艺术家名次"),
}


def expected_from_lines(lines):
    """Aggregate independently in Python from sale lines, not the generated query/CTEs."""
    annual = defaultdict(lambda: defaultdict(Decimal))
    artists = defaultdict(lambda: defaultdict(Decimal))
    for country, year, artist_id, artist_name, unit_price, quantity in lines:
        amount = unit_price * quantity
        annual[country][year] += amount
        if artist_id is not None:
            artists[country, year][artist_id, artist_name] += amount
    rows = []
    for country, years in sorted(annual.items(), key=lambda item: (-sum(item[1].values()), item[0])):
        total = sum(years.values())
        if total <= 50:
            continue
        peak = min(years, key=lambda y: (-years[y], y))
        top = sorted(artists[country, peak].items(), key=lambda item: (-item[1], item[0][0]))[:3]
        for year, amount in sorted(years.items()):
            base = (country, year, amount, peak, total)
            if year == peak and top:
                rows.extend((*base, artist_id, name, contribution) for (artist_id, name), contribution in top)
            else:
                rows.append((*base, None, None, None))
    return rows


def _numeric(value):
    number = Decimal(str(value))
    if not number.is_finite():
        raise ValueError("Non-finite result")
    return number


def _integer(value):
    number = _numeric(value)
    if number != number.to_integral_value():
        raise ValueError("Non-integer result")
    return int(number)


def compare_result(columns, rows, expected, *, truncated=False):
    """Compare coverage, amounts, artists, and required ordering; never inspect SQL text."""

    # Prefer a declared interval total over a cumulative column if both exist.
    positions = {name.casefold(): index for index, name in enumerate(columns)}

    def find(choices):
        return next((positions[name] for name in choices if name in positions), None)

    names = {name: find(choices) for name, choices in _ALIASES.items()}
    missing = [name for name, index in names.items() if index is None]
    if missing:
        return ["missing_columns:" + ",".join(missing)]
    optional = {name: find(choices) for name, choices in _OPTIONAL.items()}
    issues = ["truncated"] if truncated else []
    actual = defaultdict(list)
    targets = defaultdict(list)
    for row in expected:
        targets[tuple(row[:2])].append(tuple(row[2:]))
    peak_amounts = {(row[0], row[1]): row[2] for row in expected}
    totals = []
    try:
        for row in rows:
            c, year, amount, peak, total, artist, name, value = (row[index] for index in names.values())
            year, peak, amount, total = _integer(year), _integer(peak), _numeric(amount), _numeric(total)
            if artist is not None:
                artist, value = _integer(artist), _numeric(value)
            key = (c, year)
            totals.append(total)
            rank_index = optional["artist_rank"]
            if rank_index is not None:
                rank = row[rank_index]
                if (artist is None and rank is not None) or (
                    artist is not None and rank != len(actual[key]) + 1
                ):
                    issues.append("artist_rank")
            peak_index = optional["peak_amount"]
            if peak_index is not None and _numeric(row[peak_index]) != peak_amounts.get((c, peak)):
                issues.append("peak_amount")
            actual[key].append((amount, peak, total, artist, name, value))
    except (ArithmeticError, IndexError, TypeError, ValueError):
        return [*issues, "invalid_row_shape_or_value"]
    if missing_keys := targets.keys() - actual.keys():
        issues.append(f"missing_country_years:{len(missing_keys)}")
    if extra_keys := actual.keys() - targets.keys():
        issues.append(f"unexpected_country_years:{len(extra_keys)}")
    common = targets.keys() & actual.keys()
    for index, label in enumerate(("annual_amount", "peak_year", "period_total")):
        if any({r[index] for r in actual[key]} != {r[index] for r in targets[key]} for key in common):
            issues.append(label + "_mismatch")
    if any([r[3:] for r in actual[key]] != [r[3:] for r in targets[key]] for key in common):
        issues.append("artist_identity_amount_or_order_mismatch")
    if totals != sorted(totals, reverse=True):
        issues.append("country_total_order")
    return list(dict.fromkeys(issues))


def _reference(dsn):
    with psycopg.connect(dsn, connect_timeout=3) as conn:
        conn.read_only = True
        conn.execute("SET LOCAL statement_timeout = '3s'")
        return expected_from_lines(
            conn.execute("""
            SELECT c.country, EXTRACT(YEAR FROM i.invoice_date)::integer,
                   a.artist_id, a.name, l.unit_price, l.quantity
            FROM public.invoice_line l
            JOIN public.invoice i USING (invoice_id)
            JOIN public.customer c USING (customer_id)
            LEFT JOIN public.track t USING (track_id)
            LEFT JOIN public.album b USING (album_id)
            LEFT JOIN public.artist a USING (artist_id)
            WHERE i.invoice_date >= '2021-01-01' AND i.invoice_date < '2026-01-01'
        """)
        )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog-db", type=Path, default=Path("build/chinook/explore/catalog.sqlite"))
    parser.add_argument("--runs", type=int, choices=range(1, 6), default=1)
    args = parser.parse_args(argv)
    settings = replace(Settings.from_env(), llm_mode="real")
    explore_dsn = os.getenv("WENSHU_CHINOOK_EXPLORE_DATABASE_URL")
    if not explore_dsn:
        parser.error("Missing WENSHU_CHINOOK_EXPLORE_DATABASE_URL")
    with TemporaryDirectory() as temp:
        path = Path(temp)
        app = build_chinook_app(
            catalog_db=args.catalog_db,
            app_db=path / "app.sqlite",
            session_db=path / "session.sqlite",
            control_db=path / "control.sqlite",
            dsn=settings.chinook_database_url,
            explore_dsn=explore_dsn,
            real_llm=build_llm(settings),
        )
        expected = _reference(explore_dsn)
        keys = {row[:2] for row in expected}
        print(
            json.dumps(
                {
                    "expected_countries": len({c for c, _ in keys}),
                    "expected_country_years": len(keys),
                    "expected_rows": len(expected),
                }
            )
        )
        failed = 0
        with TestClient(app) as client:
            for attempt in range(1, args.runs + 1):
                answer = client.post(
                    "/api/explore", headers={"X-Principal": "chinook-manager"}, json={"question": QUESTION}
                ).json()
                data = answer.get("result")
                errors = (
                    compare_result(data["columns"], data["rows"], expected, truncated=data["truncated"])
                    if data
                    else [answer.get("code") or answer.get("kind") or "no_result"]
                )
                failed += bool(errors)
                print(
                    json.dumps(
                        {
                            "attempt": attempt,
                            "kind": answer.get("kind"),
                            "errors": errors,
                            "diagnostic": answer.get("diagnostic"),
                            "rows": len(data["rows"]) if data else 0,
                            "columns": data["columns"] if data else [],
                        },
                        ensure_ascii=True,
                    )
                )
    return int(bool(failed))


if __name__ == "__main__":
    raise SystemExit(main())
