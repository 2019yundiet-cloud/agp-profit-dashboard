#!/usr/bin/env python3
"""AGP 순이익 대시보드 일별 행(dailyRowsByMonth) 재생성기.

Supabase `mart_daily_profit_gauge`를 공식 원천으로 해당 월의 일별 행 배열과
monthConfig의 quality/emptyState 문자열을 index.html에 반영한다.

주의: 대상 월 키("YYYY-MM": [...])가 dailyRowsByMonth 안에 이미 존재해야 한다.
새 월은 에이전트가 monthConfig와 함께 월 키를 먼저 추가한 뒤 이 스크립트로 채운다.

사용:
  DATABASE_URL=... python3 tools/build_daily_rows.py --month 2026-07 [--html index.html] [--dry-run]
"""

import argparse
import calendar
import json
import os
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg2


NAVER_UNMATCHED_PROFIT_EFFECTIVE_DATE = date(2026, 8, 27)
# 2026-11-20 대표 승인: CRM 메시지 비용(솔라피+카카오 비즈월렛)을 마케팅비로 차감. 이 날짜부터
# 두 채널 행(0원 포함)이 stg_ads_daily에 없으면 0으로 보지 않고 게시를 막는다.
CRM_MESSAGE_SPEND_EFFECTIVE_DATE = date(2026, 11, 1)


def num(v):
    f = float(v)
    return int(f) if f == int(f) else round(f, 2)


def resolve_end_exclusive(month, through_date=None):
    month_start = datetime.strptime(f"{month}-01", "%Y-%m-%d").date()
    if through_date:
        cutoff = date.fromisoformat(through_date)
        if cutoff.strftime("%Y-%m") != month:
            raise SystemExit("--through-date는 --month 안의 날짜여야 합니다")
        return (cutoff + timedelta(days=1)).isoformat()
    if month_start.month == 12:
        return date(month_start.year + 1, 1, 1).isoformat()
    return date(month_start.year, month_start.month + 1, 1).isoformat()


def fetch_rows(database_url, month, through_date=None):
    end_exclusive = resolve_end_exclusive(month, through_date)
    conn = psycopg2.connect(database_url)
    try:
        cur = conn.cursor()
        cur.execute(
            """
            select extract(day from report_date)::int,
                   round(total_payment_amount)::bigint, round(imweb_payment_amount)::bigint,
                   round(naver_payment_amount)::bigint,
                   imweb_contribution, naver_contribution,
                   round(meta_ad_spend)::bigint, round(google_ads_spend)::bigint,
                   round(naver_searchad_spend)::bigint,
                   round(imweb_delivery_fee)::bigint, round(naver_delivery_fee)::bigint,
                   round(total_delivery_fee)::bigint,
                   coalesce(meta_ad_spend_source, 'missing'), coalesce(google_ads_spend_source, 'missing'),
                   coalesce(naver_searchad_spend_source, 'missing'), coalesce(data_quality_bucket, 'UNKNOWN'),
                   coalesce(naver_unmatched_orders, 0)::int,
                   coalesce((
                     select (to_jsonb(nv)->>'unmatched_profit_excluded')::boolean
                     from vw_naver_commerce_profit_daily nv
                     where nv.report_date = daily_source.report_date
                   ), false),
                   round(coalesce(crm_message_spend, 0))::bigint,
                   coalesce(crm_message_spend_source, 'missing'),
                   round(sponsor_cost)::bigint, round(sponsor_product_cost)::bigint,
                   round(sponsor_shipping_cost)::bigint, sponsor_shipments,
                   coalesce(sponsor_cost_source, 'missing')
            from (
              select source_rows.*,
                     coalesce(gauge_rows.data_quality_bucket, 'UNKNOWN') as data_quality_bucket
              from mart_daily_profit_gauge_source source_rows
              left join mart_daily_profit_gauge gauge_rows using (report_date)
            ) daily_source
            where report_date >= %s::date and report_date < %s::date
            order by report_date
            """,
            (f"{month}-01", end_exclusive),
        )
        return cur.fetchall()
    finally:
        conn.close()


def render_block(month, rows):
    entries = []
    quality_counts = {}
    for (d, pay, ipay, npay, ic, nc, meta, google, nsa, idf, ndf, tdf, ms, gs, ns, q, _nu, _nue, crm, crms,
         sp, sp_product, sp_shipping, sp_count, sps) in rows:
        quality_counts[q] = quality_counts.get(q, 0) + 1
        entry = {
            "day": d, "revenue": num(pay), "selfRevenueApi": num(ipay), "naverRevenueApi": num(npay),
            "imweb": num(ic), "naver": num(nc), "meta": num(meta), "googleAd": num(google),
            "naverAd": num(nsa), "imwebDeliveryFee": num(idf), "naverDeliveryFee": num(ndf),
            "totalDeliveryFee": num(tdf), "metaSource": ms, "googleSource": gs,
            "naverSearchSource": ns, "quality": q,
            # 2026-11-20 CRM 메시지 비용(솔라피+카카오 비즈월렛, VAT 제외)도 마케팅비로 차감
            "crmMessage": num(crm), "crmSource": crms,
        }
        # 2026-12-16 대표 지시: 협찬비(제품 원가+배송비)를 광고비와 섞지 않고 따로 뺀다. 12/16 출고일부터.
        # 모르는 날은 0이 아니라 null → 화면 「협찬비 확인 필요」.
        if sps != "not_applied":
            opt = lambda v: None if v is None else num(v)
            entry.update({"sponsorCost": opt(sp), "sponsorProduct": opt(sp_product), "sponsorShipping": opt(sp_shipping),
                          "sponsorShipments": opt(sp_count), "sponsorSource": sps})
        lines = ",\n".join(
            f'                              "{k}": {json.dumps(v, ensure_ascii=False)}' for k, v in entry.items()
        )
        entries.append("                    {\n" + lines + "\n                    }")
    block = f'          "{month}": [\n' + ",\n".join(entries) + "\n          ]"
    quality_str = " · ".join(f"{k} {v}일" for k, v in sorted(quality_counts.items(), key=lambda kv: -kv[1]))
    return block, quality_str


def validate_naver_unmatched_profit_contract(month, rows):
    """Block a publish when a post-contract unmatched day still carries profit."""
    failures = []
    for row in rows:
        report_date = date.fromisoformat(f"{month}-{int(row[0]):02d}")
        unmatched_orders = int(row[16] or 0)
        exclusion_active = bool(row[17])
        if (
            report_date >= NAVER_UNMATCHED_PROFIT_EFFECTIVE_DATE
            and unmatched_orders > 0
            and not exclusion_active
        ):
            failures.append(report_date.isoformat())
    if failures:
        raise SystemExit(
            "NAVER_UNMATCHED_PROFIT_CONTRACT_MISSING: " + ",".join(failures)
        )


def validate_crm_message_spend_contract(month, rows):
    """Block a publish when a post-contract day lacks verified CRM spend rows."""
    failures = []
    for row in rows:
        report_date = date.fromisoformat(f"{month}-{int(row[0]):02d}")
        if report_date >= CRM_MESSAGE_SPEND_EFFECTIVE_DATE and row[19] != "stg_ads_daily":
            failures.append(f"{report_date.isoformat()}({row[19]})")
    if failures:
        raise SystemExit(
            "crm_spend_missing: " + ",".join(failures)
            + " — python3 /Users/junho/Documents/codex/scripts/collect_crm_message_spend.py"
            " --start-date <D> --end-date <D> --allow-db-write"
        )


def sponsor_cost_need_check(month, rows):
    """협찬비를 아직 모르는 날(12/16부터). 게시는 막지 않고 화면에 「확인 필요」로 남긴다."""
    return [f"{month}-{int(r[0]):02d}({r[24]})" for r in rows if r[24] in ("missing", "partial")]


def validate_row_coverage(month, rows, now=None):
    """Fail closed when a gauge month has duplicate dates or an unexplained gap."""
    if not rows:
        raise SystemExit(f"{month}에 mart_daily_profit_gauge 행이 없습니다")
    days = [int(row[0]) for row in rows]
    if len(days) != len(set(days)):
        raise SystemExit(f"{month} 일별 행에 중복 날짜가 있습니다: {days}")
    last_day = max(days)
    missing_days = sorted(set(range(1, last_day + 1)) - set(days))
    if missing_days:
        raise SystemExit(f"{month} 일별 행에 적재 누락일이 있습니다: {missing_days}")

    now = now or datetime.now(ZoneInfo("Asia/Seoul"))
    month_start = datetime.strptime(f"{month}-01", "%Y-%m-%d").date()
    current_month_start = now.date().replace(day=1)
    expected_last_day = calendar.monthrange(month_start.year, month_start.month)[1]
    if month_start < current_month_start and last_day != expected_last_day:
        raise SystemExit(
            f"{month} 과거 월 마감행이 불완전합니다: "
            f"latest={last_day}, expected={expected_last_day}"
        )


def update_metadata(text, basis_date, generated_at):
    text, generated_count = re.subn(
        r'(<meta name="data-generated-at" content=")[^"]*(">)',
        lambda m: m.group(1) + generated_at + m.group(2),
        text,
        count=1,
    )
    text, basis_count = re.subn(
        r'(<meta name="data-basis-date" content=")[^"]*(">)',
        lambda m: m.group(1) + basis_date + m.group(2),
        text,
        count=1,
    )
    if generated_count != 1 or basis_count != 1:
        raise SystemExit(
            "dashboard metadata 갱신 실패 "
            f"(data-generated-at={generated_count}, data-basis-date={basis_count})"
        )
    return text


def latest_dashboard_basis(text, fallback):
    """Keep page-level freshness on the newest embedded month during backfills."""
    match = re.search(
        r"const dailyRowsByMonth = (\{.*?\});\n\s*const ",
        text,
        re.DOTALL,
    )
    if not match:
        return fallback
    try:
        rows_by_month = json.loads(match.group(1))
    except json.JSONDecodeError:
        return fallback
    dates = [
        f"{month}-{int(row['day']):02d}"
        for month, rows in rows_by_month.items()
        for row in rows
        if row.get("day") is not None
    ]
    return max(dates, default=fallback)


def update_html(html_path, month, block, quality_str, last_day, dry_run, generated_at=None):
    text = html_path.read_text(encoding="utf-8")

    # dailyRowsByMonth 안의 해당 월 배열 교체 (다음 월 키 또는 객체 끝 직전까지)
    row_pattern = re.compile(
        r'          "' + month + r'": \[.*?\n          \](?=,\n          "|\n\};)', re.DOTALL
    )
    if len(row_pattern.findall(text)) != 1:
        raise SystemExit(f"dailyRowsByMonth에서 {month} 블록을 정확히 1개 찾지 못했습니다 (새 월은 월 키를 먼저 추가)")
    text = row_pattern.sub(lambda m: block, text, count=1)

    # monthConfig quality/emptyState 갱신
    text, n_q = re.subn(
        r'("' + month + r'": \{[^}]*?"quality": ")[^"]*(")',
        lambda m: m.group(1) + quality_str + m.group(2), text, count=1,
    )
    text, n_e = re.subn(
        r'("' + month + r'": \{[^}]*?"emptyState": "[^"]*?확정행은 )\d+(일까지입니다\.")',
        lambda m: m.group(1) + str(last_day) + m.group(2), text, count=1,
    )
    if not (n_q and n_e):
        raise SystemExit(f"monthConfig {month}의 quality/emptyState 갱신 실패 (quality={n_q}, emptyState={n_e})")

    basis_date = latest_dashboard_basis(text, f"{month}-{last_day:02d}")
    generated_at = generated_at or datetime.now(ZoneInfo("Asia/Seoul")).isoformat(timespec="seconds")
    text = update_metadata(text, basis_date, generated_at)

    if dry_run:
        print(f"[dry-run] {month}: 행 블록 준비 완료, HTML 미수정 (quality: {quality_str}, last_day: {last_day})")
        return
    html_path.write_text(text, encoding="utf-8")
    print(f"updated {html_path} — {month} rows, quality: {quality_str}, last_day: {last_day}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--month", required=True, help="YYYY-MM")
    parser.add_argument("--html", default=str(Path(__file__).resolve().parent.parent / "index.html"))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--through-date", help="이 날짜까지만 닫힌 행으로 생성 (YYYY-MM-DD)")
    parser.add_argument("--generated-at", help="검증 가능한 ISO-8601 생성시각; 생략 시 Asia/Seoul 현재시각")
    args = parser.parse_args()

    if not re.fullmatch(r"\d{4}-\d{2}", args.month):
        raise SystemExit("--month 형식은 YYYY-MM 입니다")
    database_url = os.environ.get("DATABASE_URL", "")
    if not database_url:
        raise SystemExit("DATABASE_URL 환경변수가 필요합니다")

    rows = fetch_rows(database_url, args.month, args.through_date)
    validate_naver_unmatched_profit_contract(args.month, rows)
    validate_crm_message_spend_contract(args.month, rows)
    validate_row_coverage(args.month, rows)
    need_check = sponsor_cost_need_check(args.month, rows)
    if need_check:
        print("협찬비 확인 필요: " + ", ".join(need_check) + " — 0원으로 계산하지 않음. 6번 세션 파일 확인 뒤 "
              "codex/scripts/today_brief/tools/r1_sponsor_cost_load.py --dates <D> --allow-db-write")
    block, quality_str = render_block(args.month, rows)
    update_html(
        Path(args.html),
        args.month,
        block,
        quality_str,
        max(r[0] for r in rows),
        args.dry_run,
        args.generated_at,
    )


if __name__ == "__main__":
    main()
