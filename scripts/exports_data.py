"""
exports_data.py — Weekly U.S. export inspections, shipments, sales, and WASDE pace.

Pulls official USDA data for Corn, Soybeans, Wheat, Soybean Meal, and Soybean Oil:

  Export Inspections      USDA AMS / FGIS Export Grain Inspection CSVs (no key)
                          + WA_GR101 summary verification (Corn, Soybeans, Wheat)
  Export Sales/Shipments  USDA FAS Export Sales Reporting (ESR) API
                          (https://api.fas.usda.gov/api/esr, needs FAS_API_KEY)
  Expectations / Target   USDA WAOB WASDE marketing-year export forecast
                          (matched to the active marketing year from data['wasde'])

Historical completed calendar/marketing years are cached in data/exports_cache.json
so scheduled runs only fetch recent periods and stay lightweight.

Fail-closed: inspections and sales are built independently so a failure in one
keeps its last good data without blocking the other.
"""

import io
import json
import os
import re
import traceback
from datetime import date, datetime, timedelta

import pandas as pd
import requests

FGIS_CY_URL = 'https://fgisonline.ams.usda.gov/ExportGrainReport/CY{year}.csv'
WA_GR101_URL = 'https://www.ams.usda.gov/mnreports/wa_gr101.txt'
FAS_BASE = 'https://api.fas.usda.gov/api/esr'

# Exact metric-ton conversion factors to USDA WASDE reporting units:
#   Corn:         56 lb/bu -> 2204.62262185 / 56 = 39.3682611 bu/MT  (WASDE: Million Bushels)
#   Soybeans:     60 lb/bu -> 2204.62262185 / 60 = 36.7437104 bu/MT  (WASDE: Million Bushels)
#   Wheat:        60 lb/bu -> 2204.62262185 / 60 = 36.7437104 bu/MT  (WASDE: Million Bushels)
#   Soybean Meal: 2000 lb/st -> 1.10231131 st/MT                     (WASDE: Thousand Short Tons)
#   Soybean Oil:  2204.62262185 lb/MT                                (WASDE: Million Pounds)
COMMODITIES = [
    {
        'key': 'corn',
        'name': 'Corn',
        'fgis_grain': 'CORN',
        'fas_code': 401,
        'my_start_month': 9,
        'wasde_table': 'Corn',
        'wasde_unit': 'Million Bushels',
        'wasde_short': 'M bu',
        'mt_to_wasde': 39.3682611 / 1e6,
        'decimals': 1,
        'max_mytd_mt': 130e6,
    },
    {
        'key': 'soybeans',
        'name': 'Soybeans',
        'fgis_grain': 'SOYBEANS',
        'fas_code': 801,
        'my_start_month': 9,
        'wasde_table': 'Soybeans',
        'wasde_unit': 'Million Bushels',
        'wasde_short': 'M bu',
        'mt_to_wasde': 36.7437104 / 1e6,
        'decimals': 1,
        'max_mytd_mt': 95e6,
    },
    {
        'key': 'wheat',
        'name': 'Wheat',
        'fgis_grain': 'WHEAT',
        'fas_code': 107,
        'my_start_month': 6,
        'wasde_table': 'Wheat',
        'wasde_unit': 'Million Bushels',
        'wasde_short': 'M bu',
        'mt_to_wasde': 36.7437104 / 1e6,
        'decimals': 1,
        'max_mytd_mt': 55e6,
    },
    {
        'key': 'soymeal',
        'name': 'Soybean Meal',
        'fgis_grain': None,
        'fas_code': 901,
        'my_start_month': 10,
        'wasde_table': 'Soybean Meal',
        'wasde_unit': 'Thousand Short Tons',
        'wasde_short': 'K s.t.',
        'mt_to_wasde': 1.10231131 / 1e3,
        'decimals': 0,
        'max_mytd_mt': 35e6,
    },
    {
        'key': 'soyoil',
        'name': 'Soybean Oil',
        'fgis_grain': None,
        'fas_code': 902,
        'my_start_month': 10,
        'wasde_table': 'Soybean Oil',
        'wasde_unit': 'Million Pounds',
        'wasde_short': 'M lb',
        'mt_to_wasde': 2204.62262185 / 1e6,
        'decimals': 1,
        'max_mytd_mt': 5e6,
    },
]

COMMODITY_BY_KEY = {c['key']: c for c in COMMODITIES}

# Friendly names for common FAS uppercase/abbreviated country labels.
COUNTRY_NICE = {
    'CHINA': 'China',
    'MEXICO': 'Mexico',
    'JAPAN': 'Japan',
    'UNKNOWN': 'Unknown',
    'KOR REP': 'South Korea',
    'KOREA REP': 'South Korea',
    'COLOMB': 'Colombia',
    'COLOMBIA': 'Colombia',
    'TAIWAN': 'Taiwan',
    'EGYPT': 'Egypt',
    'PHIL': 'Philippines',
    'PHILIPPINES': 'Philippines',
    'VIETNAM': 'Vietnam',
    'INDNSIA': 'Indonesia',
    'INDONESIA': 'Indonesia',
    'CANADA': 'Canada',
    'SPAIN': 'Spain',
    'NETH': 'Netherlands',
    'NETHLDS': 'Netherlands',
    'NETHERLANDS': 'Netherlands',
    'GERMANY': 'Germany',
    'ITALY': 'Italy',
    'PORTUGL': 'Portugal',
    'PORTUGAL': 'Portugal',
    'GUATMAL': 'Guatemala',
    'GUATEMALA': 'Guatemala',
    'HONDURA': 'Honduras',
    'HONDURAS': 'Honduras',
    'SALVADR': 'El Salvador',
    'EL SALVADOR': 'El Salvador',
    'C RICA': 'Costa Rica',
    'COSTA RICA': 'Costa Rica',
    'DOM REP': 'Dominican Rep.',
    'ECUADOR': 'Ecuador',
    'PERU': 'Peru',
    'VENEZ': 'Venezuela',
    'VENEZUELA': 'Venezuela',
    'PANAMA': 'Panama',
    'NICARAG': 'Nicaragua',
    'CHILE': 'Chile',
    'MOROCCO': 'Morocco',
    'NIGERIA': 'Nigeria',
    'ALGERIA': 'Algeria',
    'TURKEY': 'Turkey',
    'BANGLADH': 'Bangladesh',
    'PAKISTN': 'Pakistan',
    'THAILND': 'Thailand',
    'MALAYSA': 'Malaysia',
    'U KING': 'United Kingdom',
    'UN KINGDOM': 'United Kingdom',
    'IRELAND': 'Ireland',
    'ISRAEL': 'Israel',
    'SAUD AR': 'Saudi Arabia',
    'JORDAN': 'Jordan',
    'IRAQ': 'Iraq',
    'INDIA': 'India',
    'BRAZIL': 'Brazil',
    'ARGENT': 'Argentina',
}


class ExportsError(Exception):
    pass


def _nice_country(raw):
    s = re.sub(r'\s+', ' ', str(raw or '').strip()).upper()
    if not s:
        return 'Other'
    return COUNTRY_NICE.get(s, s.title())


def my_label(my_end_year):
    """e.g. 2027 -> '2026/27'."""
    return f'{my_end_year - 1}/{my_end_year % 100:02d}'


def my_bounds(my_end_year, start_month):
    """Return (start_date, end_date) for a marketing year ending in my_end_year."""
    start = date(my_end_year - 1, start_month, 1)
    end = date(my_end_year, start_month, 1) - timedelta(days=1)
    return start, end


def active_my_for_date(d, start_month):
    """Return ending calendar year of the marketing year containing date d."""
    return d.year + 1 if d.month >= start_month else d.year


def weeks_remaining(latest_iso, my_end_year, start_month):
    d = date.fromisoformat(latest_iso)
    _, end = my_bounds(my_end_year, start_month)
    days = (end - d).days
    return max(0.0, round(days / 7.0, 2))


def wasde_exports_for_my(wasde_data, table_name, my_end_year):
    """Extract USDA WASDE Exports (in WASDE units) matched to a marketing year."""
    if not wasde_data or not isinstance(wasde_data, dict):
        return None, None
    tbl = (wasde_data.get('tables') or {}).get(table_name)
    if not tbl:
        return None, None
    cols = tbl.get('columns') or []
    prefix = my_label(my_end_year)
    # Match the rightmost column for this marketing year (e.g. '2026/27 Proj. Dec').
    matches = [i for i, c in enumerate(cols) if c.startswith(prefix)]
    if not matches:
        return None, None
    idx = matches[-1]
    row = next((r for r in (tbl.get('rows') or []) if r.get('label', '').strip().lower() == 'exports'), None)
    if not row or idx >= len(row.get('values') or []):
        return None, None
    return row['values'][idx], cols[idx]


def _load_cache(path):
    if os.path.exists(path):
        try:
            with open(path, encoding='utf-8') as f:
                return json.load(f)
        except (OSError, ValueError):
            pass
    return {'fgis_cy': {}, 'fas_my': {}, 'fas_countries': {}, 'fas_stamps': {}}


def _save_cache(path, cache):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(cache, f, separators=(',', ':'), sort_keys=True)


def _r(val, dec=1):
    if val is None:
        return None
    return round(float(val), dec)


def _week_label(iso_date):
    d = date.fromisoformat(iso_date)
    return d.strftime('%b ') + str(d.day)


def _expected_52_labels(my_end_year, start_month, actual_dates):
    """52 weekly x-axis labels for a marketing year (using actual Thursdays so far,
    then extending every 7 days through the end of the marketing year)."""
    labels = []
    if actual_dates:
        cur = date.fromisoformat(actual_dates[0])
        for iso in actual_dates[:52]:
            labels.append(_week_label(iso))
            cur = date.fromisoformat(iso)
        while len(labels) < 52:
            cur = cur + timedelta(days=7)
            labels.append(f'{cur.strftime("%b")} {cur.day}')
    else:
        start, _ = my_bounds(my_end_year, start_month)
        # First Thursday on or after start
        offset = (3 - start.weekday()) % 7
        cur = start + timedelta(days=offset)
        for _ in range(52):
            labels.append(f'{cur.strftime("%b")} {cur.day}')
            cur = cur + timedelta(days=7)
    return labels[:52]


# ── FGIS Export Inspections ───────────────────────────────────────────────────

def _parse_fgis_cy(text, target_grains):
    """Aggregate one FGIS CY CSV into weekly (my_code, thursday_iso) MT totals
    plus per-destination MY totals."""
    df = pd.read_csv(
        io.StringIO(text),
        usecols=['Thursday', 'Grain', 'MKT YR', 'Metric Ton', 'Destination'],
        dtype={'Thursday': str, 'Grain': str, 'Destination': str},
        low_memory=False,
    )
    df['Grain'] = df['Grain'].str.strip().str.upper()
    df = df[df['Grain'].isin(target_grains)].copy()
    if df.empty:
        return {'weeks': {}, 'dests': {}}
    df['Metric Ton'] = pd.to_numeric(df['Metric Ton'], errors='coerce').fillna(0.0)
    df['MKT YR'] = pd.to_numeric(df['MKT YR'], errors='coerce')
    df = df.dropna(subset=['MKT YR', 'Thursday'])
    df['MKT YR'] = df['MKT YR'].astype(int)
    df['Thursday'] = df['Thursday'].str.strip()
    df = df[df['Thursday'].str.match(r'^\d{8}$')]
    df['date'] = df['Thursday'].str.slice(0, 4) + '-' + df['Thursday'].str.slice(4, 6) + '-' + df['Thursday'].str.slice(6, 8)
    df['Destination'] = df['Destination'].fillna('').str.strip().str.upper()

    weeks = {}
    for (g, my_code, dt), mt in df.groupby(['Grain', 'MKT YR', 'date'])['Metric Ton'].sum().items():
        # Convert FGIS MKT YR code (e.g. 2627) -> ending year 2027
        end_yy = int(my_code) % 100
        my_end = 2000 + end_yy
        weeks.setdefault(g, {}).setdefault(str(my_end), {})[dt] = round(float(mt), 1)

    dests = {}
    for (g, my_code, dest), mt in df.groupby(['Grain', 'MKT YR', 'Destination'])['Metric Ton'].sum().items():
        if not dest or mt <= 0:
            continue
        my_end = 2000 + (int(my_code) % 100)
        dests.setdefault(g, {}).setdefault(str(my_end), {})[dest] = round(float(mt), 1)

    return {'weeks': weeks, 'dests': dests}


def _fetch_wa_gr101_meta(get, diag):
    """Fetch WA_GR101 text header for report release date and cross-check."""
    try:
        r = get(WA_GR101_URL, timeout=30)
        diag(f'[FGIS] WA_GR101 -> HTTP {r.status_code}')
        if r.status_code != 200:
            return {}
        m_rel = re.search(r'Washington,\s*DC\s+[A-Za-z]{3}\s+([A-Za-z]{3}\s+\d{1,2},\s+\d{4})', r.text)
        m_wk = re.search(r'WEEK ENDING\s+([A-Z]{3}\s+\d{1,2},\s+\d{4})', r.text, re.I)
        rel_iso = datetime.strptime(m_rel.group(1), '%b %d, %Y').date().isoformat() if m_rel else None
        wk_iso = datetime.strptime(m_wk.group(1).title(), '%b %d, %Y').date().isoformat() if m_wk else None
        return {'report_date': rel_iso, 'week_ending': wk_iso}
    except Exception as e:
        diag(f'[FGIS] WA_GR101 meta skipped: {e}')
        return {}


def build_inspections(cache, get, diag):
    """Build FGIS weekly export inspections for Corn, Soybeans, and Wheat."""
    today = date.today()
    fgis_comms = [c for c in COMMODITIES if c['fgis_grain']]
    target_grains = {c['fgis_grain'] for c in fgis_comms}

    # Need 6 calendar years back to cover 5 completed marketing years (Wheat starts Jun 1).
    start_cy = today.year - 6
    cy_cache = cache.setdefault('fgis_cy', {})

    for yr in range(start_cy, today.year + 1):
        ykey = str(yr)
        # Always refresh current year and prior year so late revisions are captured;
        # older completed calendar years stay cached.
        if yr <= today.year - 2 and ykey in cy_cache:
            continue
        url = FGIS_CY_URL.format(year=yr)
        r = get(url, timeout=60)
        diag(f'[FGIS] CY{yr}.csv -> HTTP {r.status_code}, {len(r.content)} bytes')
        if r.status_code == 404 and yr == today.year:
            # Early January before the first weekly inspection report of the new year.
            continue
        if r.status_code != 200:
            if ykey in cy_cache:
                diag(f'[FGIS] CY{yr}.csv HTTP {r.status_code}, using cached copy')
                continue
            raise ExportsError(f'FGIS CY{yr}.csv HTTP {r.status_code}')
        cy_cache[ykey] = _parse_fgis_cy(r.text, target_grains)

    # Merge calendar-year buckets into (grain -> my_end_year -> sorted [(date, mt)])
    merged_weeks = {g: {} for g in target_grains}
    merged_dests = {g: {} for g in target_grains}
    for yr in range(start_cy, today.year + 1):
        blob = cy_cache.get(str(yr))
        if not blob:
            continue
        for g, by_my in (blob.get('weeks') or {}).items():
            for my_s, by_dt in by_my.items():
                slot = merged_weeks.setdefault(g, {}).setdefault(int(my_s), {})
                for dt, mt in by_dt.items():
                    slot[dt] = slot.get(dt, 0.0) + mt
        for g, by_my in (blob.get('dests') or {}).items():
            for my_s, by_dest in by_my.items():
                slot = merged_dests.setdefault(g, {}).setdefault(int(my_s), {})
                for dest, mt in by_dest.items():
                    slot[dest] = slot.get(dest, 0.0) + mt

    meta = _fetch_wa_gr101_meta(get, diag)
    out = {'source': 'USDA AMS / FGIS', 'report_date': meta.get('report_date'), 'commodities': {}}

    for spec in fgis_comms:
        g = spec['fgis_grain']
        by_my = merged_weeks.get(g) or {}
        if not by_my:
            raise ExportsError(f'FGIS: no data found for {g}')

        # Determine active MY from the latest available Thursday date
        all_pts = [(dt, my_yr) for my_yr, dts in by_my.items() for dt in dts]
        latest_dt = max(dt for dt, _ in all_pts)
        cur_my = active_my_for_date(date.fromisoformat(latest_dt), spec['my_start_month'])
        if cur_my not in by_my:
            cur_my = max(by_my)

        def clean_my_series(my_yr):
            raw = by_my.get(my_yr) or {}
            if not raw:
                return []
            start_d, end_d = my_bounds(my_yr, spec['my_start_month'])
            lo = (start_d - timedelta(days=2)).isoformat()
            hi = (end_d + timedelta(days=14)).isoformat()
            return sorted((dt, mt) for dt, mt in raw.items() if lo <= dt <= hi)

        cur_series = clean_my_series(cur_my)
        if not cur_series:
            cur_series = sorted(by_my[cur_my].items())
        prior_my = cur_my - 1
        prior_series = clean_my_series(prior_my)

        cur_weekly_mt = [mt for _, mt in cur_series]
        cur_dates = [dt for dt, _ in cur_series]
        cur_cum_mt = []
        running = 0.0
        for mt in cur_weekly_mt:
            running += mt
            cur_cum_mt.append(running)

        wk_idx = len(cur_series)  # 1-based week of marketing year
        latest_mt = cur_weekly_mt[-1]
        prev_wk_mt = cur_weekly_mt[-2] if len(cur_weekly_mt) >= 2 else None
        mytd_mt = cur_cum_mt[-1]
        avg_4wk_mt = sum(cur_weekly_mt[-4:]) / min(4, len(cur_weekly_mt))

        if not (0 <= mytd_mt <= spec['max_mytd_mt']):
            raise ExportsError(f'FGIS {g} MYTD sanity check failed: {mytd_mt:,.0f} MT')

        prior_weekly_mt = [mt for _, mt in prior_series]
        prior_cum_mt = []
        running = 0.0
        for mt in prior_weekly_mt:
            running += mt
            prior_cum_mt.append(running)

        prior_same_wk_mt = prior_weekly_mt[wk_idx - 1] if len(prior_weekly_mt) >= wk_idx else None
        prior_mytd_mt = prior_cum_mt[wk_idx - 1] if len(prior_cum_mt) >= wk_idx else None
        prior_full_mt = prior_cum_mt[-1] if prior_cum_mt else None

        # 5-year historical seasonal curves (5 completed MYs prior to cur_my)
        hist_series = {y: clean_my_series(y) for y in range(cur_my - 5, cur_my)}
        hist_mys = [y for y, hs in hist_series.items() if len(hs) >= 48]
        avg5_cum_mt = []
        avg5_share = []
        for i in range(52):
            c_vals, s_vals = [], []
            for hy in hist_mys:
                hs = hist_series[hy]
                hc = []
                r_sum = 0.0
                for _, v in hs:
                    r_sum += v
                    hc.append(r_sum)
                full = hc[-1]
                if full <= 0:
                    continue
                val_i = hc[i] if i < len(hc) else full
                c_vals.append(val_i)
                s_vals.append(val_i / full)
            avg5_cum_mt.append(sum(c_vals) / len(c_vals) if c_vals else None)
            avg5_share.append(sum(s_vals) / len(s_vals) if s_vals else None)

        # Top MYTD destinations
        dest_map = (merged_dests.get(g) or {}).get(cur_my) or {}
        top_dests = sorted(dest_map.items(), key=lambda kv: kv[1], reverse=True)[:6]
        destinations = [
            {
                'country': _nice_country(d),
                'mt': round(mt),
                'share_pct': round(mt / mytd_mt * 100, 1) if mytd_mt > 0 else 0.0,
            }
            for d, mt in top_dests
        ]

        out['commodities'][spec['key']] = {
            'my': my_label(cur_my),
            'my_end_year': cur_my,
            'prior_my': my_label(prior_my),
            'week_ending': cur_dates[-1],
            'week_num': wk_idx,
            'weeks_remaining': weeks_remaining(cur_dates[-1], cur_my, spec['my_start_month']),
            'hist_years': len(hist_mys),
            'latest_mt': round(latest_mt),
            'prev_week_mt': round(prev_wk_mt) if prev_wk_mt is not None else None,
            'prior_year_week_mt': round(prior_same_wk_mt) if prior_same_wk_mt is not None else None,
            'avg_4wk_mt': round(avg_4wk_mt),
            'mytd_mt': round(mytd_mt),
            'prior_mytd_mt': round(prior_mytd_mt) if prior_mytd_mt is not None else None,
            'prior_full_mt': round(prior_full_mt) if prior_full_mt is not None else None,
            'avg5_mytd_mt': round(avg5_cum_mt[min(wk_idx - 1, 51)]) if avg5_cum_mt[min(wk_idx - 1, 51)] is not None else None,
            'avg5_share_at_wk': round(avg5_share[min(wk_idx - 1, 51)], 4) if avg5_share[min(wk_idx - 1, 51)] is not None else None,
            'series': {
                'labels': _expected_52_labels(cur_my, spec['my_start_month'], cur_dates),
                'dates': cur_dates[:52],
                'weekly_mt': [round(v) for v in cur_weekly_mt[:52]],
                'prior_weekly_mt': [round(v) for v in prior_weekly_mt[:52]],
                'cum_mt': [round(v) for v in cur_cum_mt[:52]],
                'prior_cum_mt': [round(v) for v in prior_cum_mt[:52]],
                'avg5_cum_mt': [round(v) if v is not None else None for v in avg5_cum_mt],
                'avg5_share': [round(v, 4) if v is not None else None for v in avg5_share],
            },
            'destinations': destinations,
        }

    # Overall latest week ending across grains
    out['week_ending'] = max(v['week_ending'] for v in out['commodities'].values())
    return out


# ── FAS Weekly Export Sales & Shipments ───────────────────────────────────────

def _fas_get(path, api_key, diag, timeout=60):
    url = f'{FAS_BASE}{path}'
    headers = {
        'User-Agent': 'WICLLC-MarketInfo/2.0 (+https://wicllc.org)',
        'X-Api-Key': api_key,
    }
    last = None
    for _ in range(3):
        try:
            r = requests.get(url, headers=headers, timeout=timeout)
            if r.status_code == 200:
                return r.json()
            if r.status_code in (401, 403, 429):
                raise ExportsError(f'FAS API HTTP {r.status_code} on {path}')
            last = f'HTTP {r.status_code}: {r.text[:160]}'
        except requests.RequestException as e:
            last = str(e).replace(api_key, '***') if api_key else str(e)
    raise ExportsError(f'FAS API {path} failed: {last}')


def _aggregate_fas_rows(rows, country_map):
    """Aggregate raw per-country FAS ESR rows into weekly U.S. totals and latest-week top destinations."""
    if not rows:
        return [], []
    by_dt = {}
    latest_dt = ''
    for r in rows:
        dt = str(r.get('weekEndingDate') or '')[:10]
        if not dt:
            continue
        if dt > latest_dt:
            latest_dt = dt
        slot = by_dt.setdefault(dt, {
            'date': dt,
            'weekly_exports': 0.0,
            'accum_exports': 0.0,
            'outstanding': 0.0,
            'net_sales': 0.0,
            'total_commit': 0.0,
            'next_my_net': 0.0,
            'next_my_out': 0.0,
        })
        slot['weekly_exports'] += float(r.get('weeklyExports') or 0.0)
        slot['accum_exports'] += float(r.get('accumulatedExports') or 0.0)
        slot['outstanding'] += float(r.get('outstandingSales') or 0.0)
        slot['net_sales'] += float(r.get('currentMYNetSales') or 0.0)
        slot['total_commit'] += float(r.get('currentMYTotalCommitment') or 0.0)
        slot['next_my_net'] += float(r.get('nextMYNetSales') or 0.0)
        slot['next_my_out'] += float(r.get('nextMYOutstandingSales') or 0.0)

    weekly = [by_dt[k] for k in sorted(by_dt)]
    for w in weekly:
        for f in ('weekly_exports', 'accum_exports', 'outstanding', 'net_sales', 'total_commit', 'next_my_net', 'next_my_out'):
            w[f] = round(w[f])

    # Top destinations as of the latest week
    dest_rows = []
    if latest_dt:
        tot_commit = by_dt[latest_dt]['total_commit']
        for r in rows:
            if str(r.get('weekEndingDate') or '')[:10] != latest_dt:
                continue
            tc = float(r.get('currentMYTotalCommitment') or 0.0)
            if tc <= 0:
                continue
            cc = str(r.get('countryCode') or '')
            cname = country_map.get(cc) or country_map.get(int(cc) if cc.isdigit() else cc) or cc
            dest_rows.append({
                'country': _nice_country(cname),
                'accum_mt': round(float(r.get('accumulatedExports') or 0.0)),
                'outstanding_mt': round(float(r.get('outstandingSales') or 0.0)),
                'total_commit_mt': round(tc),
                'weekly_net_mt': round(float(r.get('currentMYNetSales') or 0.0)),
                'share_pct': round(tc / tot_commit * 100, 1) if tot_commit > 0 else 0.0,
            })
        dest_rows.sort(key=lambda x: x['total_commit_mt'], reverse=True)
    return weekly, dest_rows[:6]


def build_sales(cache, previous_sales, diag):
    """Build USDA FAS weekly export sales & shipments for all 5 commodities."""
    api_key = os.environ.get('FAS_API_KEY', '').strip()
    if not api_key:
        raise ExportsError('FAS_API_KEY is not set')

    releases = _fas_get('/datareleasedates', api_key, diag)
    rel_by_code = {int(r['commodityCode']): r for r in releases if r.get('commodityCode') is not None}
    diag(f'[FAS] datareleasedates -> {len(rel_by_code)} commodities')

    # Country code map (cached once)
    cmap = cache.setdefault('fas_countries', {})
    if not cmap:
        countries = _fas_get('/countries', api_key, diag)
        for c in countries:
            if c.get('countryCode') is not None:
                cmap[str(c['countryCode'])] = str(c.get('countryName') or '').strip()
        diag(f'[FAS] loaded {len(cmap)} countries')

    fas_my_cache = cache.setdefault('fas_my', {})
    fas_dest_cache = cache.setdefault('fas_dests', {})
    fas_stamps = cache.setdefault('fas_stamps', {})

    out = {'source': 'USDA FAS Export Sales', 'release_timestamp': None, 'commodities': {}}
    latest_stamps = []
    meta_by_key = {}

    # Pass 1: required current MY & prior MY for every commodity.
    for spec in COMMODITIES:
        code = spec['fas_code']
        code_s = str(code)
        rel = rel_by_code.get(code)
        if not rel:
            raise ExportsError(f'FAS: commodityCode {code} missing from datareleasedates')
        cur_my = int(rel['marketYear'])
        stamp = str(rel.get('releaseTimeStamp') or '')
        if stamp:
            latest_stamps.append(stamp)
        c_cache = fas_my_cache.setdefault(code_s, {})
        stamp_changed = (fas_stamps.get(code_s) != stamp)
        meta_by_key[spec['key']] = (cur_my, stamp, stamp_changed)

        for my in (cur_my, cur_my - 1):
            my_s = str(my)
            need_fetch = my_s not in c_cache or stamp_changed or not c_cache.get(my_s)
            if my == cur_my and code_s not in fas_dest_cache:
                need_fetch = True
            if not need_fetch:
                continue
            rows = _fas_get(f'/exports/commodityCode/{code}/allCountries/marketYear/{my}', api_key, diag)
            diag(f'[FAS] {spec["key"]} ({code}) MY {my} -> {len(rows)} rows')
            weekly, top_dests = _aggregate_fas_rows(rows, cmap)
            if my == cur_my and not weekly:
                raise ExportsError(f'FAS: no weekly rows returned for {spec["name"]} MY {my}')
            if weekly:
                c_cache[my_s] = weekly
                if my == cur_my:
                    fas_dest_cache[code_s] = top_dests

    # Pass 2: older completed MYs (for 5-year seasonal curves), cached once fetched.
    rate_limited = False
    for spec in COMMODITIES:
        if rate_limited:
            break
        code = spec['fas_code']
        code_s = str(code)
        cur_my, _, _ = meta_by_key[spec['key']]
        c_cache = fas_my_cache.setdefault(code_s, {})
        for my in (cur_my - 2, cur_my - 3, cur_my - 4, cur_my - 5):
            my_s = str(my)
            if my_s in c_cache and c_cache.get(my_s):
                continue
            try:
                rows = _fas_get(f'/exports/commodityCode/{code}/allCountries/marketYear/{my}', api_key, diag)
            except ExportsError as e:
                diag(f'[FAS] historical {spec["key"]} MY {my} skipped: {e}')
                if 'HTTP 429' in str(e):
                    rate_limited = True
                    break
                continue
            diag(f'[FAS] {spec["key"]} ({code}) MY {my} -> {len(rows)} rows')
            weekly, _ = _aggregate_fas_rows(rows, cmap)
            if weekly:
                c_cache[my_s] = weekly

    for spec in COMMODITIES:
        code = spec['fas_code']
        code_s = str(code)
        cur_my, stamp, _ = meta_by_key[spec['key']]
        c_cache = fas_my_cache.setdefault(code_s, {})
        fas_stamps[code_s] = stamp

        cur_wk = c_cache.get(str(cur_my)) or []
        prior_my = cur_my - 1
        prior_wk = c_cache.get(str(prior_my)) or []
        if not cur_wk:
            raise ExportsError(f'FAS: empty current MY series for {spec["name"]}')

        latest = cur_wk[-1]
        wk_idx = len(cur_wk)
        if not (0 <= latest['accum_exports'] <= spec['max_mytd_mt']):
            raise ExportsError(f'FAS {spec["name"]} accum sanity check failed: {latest["accum_exports"]}')

        avg_4wk_ship = sum(w['weekly_exports'] for w in cur_wk[-4:]) / min(4, len(cur_wk))
        avg_4wk_sales = sum(w['net_sales'] for w in cur_wk[-4:]) / min(4, len(cur_wk))
        prior_same = prior_wk[wk_idx - 1] if len(prior_wk) >= wk_idx else None
        prior_full_ship = prior_wk[-1]['accum_exports'] if prior_wk else None

        # 5-year historical seasonal shares (relative to final MY accumulated exports!)
        hist_mys = [y for y in range(cur_my - 5, cur_my) if len(c_cache.get(str(y)) or []) >= 48]
        avg5_ship_mt, avg5_ship_share = [], []
        avg5_commit_mt, avg5_commit_share = [], []
        for i in range(52):
            sm, ss, cm, cs = [], [], [], []
            for hy in hist_mys:
                hs = c_cache[str(hy)]
                final_ship = hs[-1]['accum_exports']
                if final_ship <= 0:
                    continue
                pt = hs[i] if i < len(hs) else hs[-1]
                sm.append(pt['accum_exports'])
                ss.append(pt['accum_exports'] / final_ship)
                cm.append(pt['total_commit'])
                cs.append(pt['total_commit'] / final_ship)
            avg5_ship_mt.append(round(sum(sm) / len(sm)) if sm else None)
            avg5_ship_share.append(round(sum(ss) / len(ss), 4) if ss else None)
            avg5_commit_mt.append(round(sum(cm) / len(cm)) if cm else None)
            avg5_commit_share.append(round(sum(cs) / len(cs), 4) if cs else None)

        wk_pos = min(wk_idx - 1, 51)
        cur_dates = [w['date'] for w in cur_wk]
        out['commodities'][spec['key']] = {
            'my': my_label(cur_my),
            'my_end_year': cur_my,
            'prior_my': my_label(prior_my),
            'week_ending': latest['date'],
            'week_num': wk_idx,
            'weeks_remaining': weeks_remaining(latest['date'], cur_my, spec['my_start_month']),
            'release_date': stamp[:10] if stamp else None,
            'hist_years': len(hist_mys),
            'weekly_net_sales_mt': latest['net_sales'],
            'next_my_net_sales_mt': latest['next_my_net'],
            'next_my_outstanding_mt': latest['next_my_out'],
            'weekly_shipments_mt': latest['weekly_exports'],
            'prior_week_sales_mt': cur_wk[-2]['net_sales'] if len(cur_wk) >= 2 else None,
            'prior_week_shipments_mt': cur_wk[-2]['weekly_exports'] if len(cur_wk) >= 2 else None,
            'prior_year_week_sales_mt': prior_same['net_sales'] if prior_same else None,
            'prior_year_week_shipments_mt': prior_same['weekly_exports'] if prior_same else None,
            'avg_4wk_sales_mt': round(avg_4wk_sales),
            'avg_4wk_shipments_mt': round(avg_4wk_ship),
            'accum_shipments_mt': latest['accum_exports'],
            'prior_accum_shipments_mt': prior_same['accum_exports'] if prior_same else None,
            'prior_full_shipments_mt': prior_full_ship,
            'outstanding_mt': latest['outstanding'],
            'prior_outstanding_mt': prior_same['outstanding'] if prior_same else None,
            'total_commit_mt': latest['total_commit'],
            'prior_total_commit_mt': prior_same['total_commit'] if prior_same else None,
            'avg5_ship_mt': avg5_ship_mt[wk_pos],
            'avg5_ship_share_at_wk': avg5_ship_share[wk_pos],
            'avg5_commit_mt': avg5_commit_mt[wk_pos],
            'avg5_commit_share_at_wk': avg5_commit_share[wk_pos],
            'series': {
                'labels': _expected_52_labels(cur_my, spec['my_start_month'], cur_dates),
                'dates': cur_dates[:52],
                'weekly_sales_mt': [w['net_sales'] for w in cur_wk[:52]],
                'weekly_ship_mt': [w['weekly_exports'] for w in cur_wk[:52]],
                'ship_cum_mt': [w['accum_exports'] for w in cur_wk[:52]],
                'prior_ship_cum_mt': [w['accum_exports'] for w in prior_wk[:52]],
                'avg5_ship_cum_mt': avg5_ship_mt,
                'avg5_ship_share': avg5_ship_share,
                'commit_cum_mt': [w['total_commit'] for w in cur_wk[:52]],
                'prior_commit_cum_mt': [w['total_commit'] for w in prior_wk[:52]],
                'avg5_commit_cum_mt': avg5_commit_mt,
                'avg5_commit_share': avg5_commit_share,
            },
            'destinations': fas_dest_cache.get(code_s) or [],
        }

    out['week_ending'] = max(v['week_ending'] for v in out['commodities'].values())
    out['release_timestamp'] = max(latest_stamps) if latest_stamps else None
    out['release_date'] = out['release_timestamp'][:10] if out['release_timestamp'] else None
    return out


# ── Pace & WASDE Expectations Overlay ─────────────────────────────────────────

def _attach_wasde_pace(exports_out, wasde_data):
    """Attach USDA WASDE export targets (matched to each commodity's active MY)
    and compute pace metrics (%, needed weekly, seasonal expected, ahead/behind, implied FY)."""
    insp = exports_out.get('inspections')
    sales = exports_out.get('sales')
    wasde_month = (wasde_data or {}).get('report_month')
    wasde_num = (wasde_data or {}).get('report_number')

    meta_list = []
    targets = {}
    for spec in COMMODITIES:
        key = spec['key']
        f = spec['mt_to_wasde']
        # Determine active MY from sales or inspections (defaulting to current date)
        src = ((sales or {}).get('commodities') or {}).get(key) or ((insp or {}).get('commodities') or {}).get(key)
        cur_my = src['my_end_year'] if src else active_my_for_date(date.today(), spec['my_start_month'])
        prior_my = cur_my - 1

        w_cur, w_col = wasde_exports_for_my(wasde_data, spec['wasde_table'], cur_my)
        w_prior, w_prior_col = wasde_exports_for_my(wasde_data, spec['wasde_table'], prior_my)
        w_cur_mt = round(w_cur / f) if w_cur is not None else None
        w_prior_mt = round(w_prior / f) if w_prior is not None else None

        targets[key] = {
            'my': my_label(cur_my),
            'wasde_exports': w_cur,
            'wasde_exports_mt': w_cur_mt,
            'wasde_column': w_col,
            'prior_wasde_exports': w_prior,
            'prior_wasde_exports_mt': w_prior_mt,
            'prior_wasde_column': w_prior_col,
            'wasde_report_month': wasde_month,
            'wasde_report_number': wasde_num,
        }
        meta_list.append({
            'key': key,
            'name': spec['name'],
            'has_inspections': spec['fgis_grain'] is not None,
            'my_start_month': spec['my_start_month'],
            'wasde_unit': spec['wasde_unit'],
            'wasde_short': spec['wasde_short'],
            'mt_to_wasde': f,
            'decimals': spec['decimals'],
        })

        # Compute inspections pace vs WASDE
        if insp and key in (insp.get('commodities') or {}):
            ic = insp['commodities'][key]
            ic['pace'] = _calc_pace(
                mytd_mt=ic['mytd_mt'],
                prior_mytd_mt=ic.get('prior_mytd_mt'),
                wasde_mt=w_cur_mt,
                prior_wasde_mt=w_prior_mt,
                avg5_share=ic.get('avg5_share_at_wk'),
                wks_rem=ic['weeks_remaining'],
            )

        # Compute sales & shipments pace vs WASDE
        if sales and key in (sales.get('commodities') or {}):
            sc = sales['commodities'][key]
            sc['ship_pace'] = _calc_pace(
                mytd_mt=sc['accum_shipments_mt'],
                prior_mytd_mt=sc.get('prior_accum_shipments_mt'),
                wasde_mt=w_cur_mt,
                prior_wasde_mt=w_prior_mt,
                avg5_share=sc.get('avg5_ship_share_at_wk'),
                wks_rem=sc['weeks_remaining'],
            )
            sc['commit_pace'] = _calc_pace(
                mytd_mt=sc['total_commit_mt'],
                prior_mytd_mt=sc.get('prior_total_commit_mt'),
                wasde_mt=w_cur_mt,
                prior_wasde_mt=w_prior_mt,
                avg5_share=sc.get('avg5_commit_share_at_wk'),
                wks_rem=sc['weeks_remaining'],
            )

    exports_out['commodities_meta'] = meta_list
    exports_out['wasde_targets'] = targets
    exports_out['wasde_report_month'] = wasde_month
    exports_out['wasde_report_number'] = wasde_num


def _calc_pace(mytd_mt, prior_mytd_mt, wasde_mt, prior_wasde_mt, avg5_share, wks_rem):
    """Compute pace vs USDA WASDE target and 5-year seasonal norm (all volumes in MT)."""
    pct_wasde = round(mytd_mt / wasde_mt * 100, 1) if wasde_mt else None
    prior_pct_wasde = round(prior_mytd_mt / prior_wasde_mt * 100, 1) if (prior_mytd_mt is not None and prior_wasde_mt) else None
    avg5_pct = round(avg5_share * 100, 1) if avg5_share is not None else None
    seasonal_expected_mt = round(wasde_mt * avg5_share) if (wasde_mt and avg5_share is not None) else None
    pace_diff_mt = round(mytd_mt - seasonal_expected_mt) if seasonal_expected_mt is not None else None
    pace_diff_pct = round((mytd_mt - seasonal_expected_mt) / seasonal_expected_mt * 100, 1) if (seasonal_expected_mt and seasonal_expected_mt > 0) else None
    implied_fy_mt = round(mytd_mt / avg5_share) if (avg5_share is not None and avg5_share >= 0.08) else None
    remaining_mt = max(0, round(wasde_mt - mytd_mt)) if wasde_mt is not None else None
    needed_weekly_mt = round(remaining_mt / wks_rem) if (remaining_mt is not None and wks_rem >= 1.0) else None
    return {
        'pct_wasde': pct_wasde,
        'prior_pct_wasde': prior_pct_wasde,
        'avg5_pct': avg5_pct,
        'seasonal_expected_mt': seasonal_expected_mt,
        'pace_diff_mt': pace_diff_mt,
        'pace_diff_pct': pace_diff_pct,
        'implied_fy_mt': implied_fy_mt,
        'remaining_mt': remaining_mt,
        'needed_weekly_mt': needed_weekly_mt,
    }


def build_exports(previous, wasde_data, cache_path, get, diag, log):
    """Build combined Exports section (FGIS inspections + FAS sales/shipments + WASDE pace)."""
    cache = _load_cache(cache_path)
    prev = previous or {}
    out, errors = {}, []

    for name, fn in [
        ('inspections', lambda: build_inspections(cache, get, diag)),
        ('sales', lambda: build_sales(cache, prev.get('sales'), diag)),
    ]:
        try:
            out[name] = fn()
            log(f'    OK {name}')
        except Exception as e:
            errors.append(f'{name}: {e}')
            diag(f'[exports:{name}] {traceback.format_exc()}')
            if prev.get(name):
                out[name] = prev[name]
                log(f'    FAIL {name}: {e}  (keeping previous data)')
            else:
                log(f'    FAIL {name}: {e}')

    _save_cache(cache_path, cache)
    if not out:
        raise ExportsError('; '.join(errors))
    _attach_wasde_pace(out, wasde_data)
    return out, errors
