"""Avocado FOB quotations and consumption-import unit values in USD/lb.

The National FOB Review (3130) is a PDF compilation, not a MARS data
endpoint. Fetch its source fruit shipping-point tables, preserving raw quotes.
Census supplies the monthly consumption data underlying USDA FAS GATS.
See docs/avocado-fob-import-methodology.md for definitions and limitations.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import json
import logging
import os
from pathlib import Path
import re
from zoneinfo import ZoneInfo

import pandas as pd
from dotenv import load_dotenv

from import_utils import _ensure_utils_import
from produce_sources.ams import BASE, field, pull, rows, windows, SPEC_FIELDS
from produce_sources.common import ROOT, get, numeric
from extractors.utils import get_datasets_dir

LOGGER = logging.getLogger(__name__)
LB_PER_KG = 1 / 0.45359237
BOX_LB = 26.0  # User's benchmark convention, not a measured package weight.
HTS_CODES = ('0804400020', '0804400040', '0804400090')
IMPORT_URL = 'https://api.census.gov/data/timeseries/intltrade/imports/hs'
IMPORT_FIELDS = ['I_COMMODITY', 'CON_VAL_MO', 'CON_QY1_MO', 'CON_QY1_MO_FLAG',
                 'UNIT_QY1', 'CTY_CODE', 'CTY_NAME', 'COMM_LVL']
DEFAULT_START = '2019-11-01'


def today():
    return pd.Timestamp.now(tz=ZoneInfo('America/Sao_Paulo')).date()


def fiscal_periods(dates):
    dates = pd.to_datetime(dates)
    # Year denotes the year in which the fiscal year ends (November starts Q1).
    shifted = dates + pd.DateOffset(months=2)
    result = pd.DataFrame(index=dates.index)
    result['FISCAL_YEAR'] = shifted.dt.year
    result['FISCAL_QUARTER'] = shifted.dt.quarter
    result['QUARTER_START'] = shifted.dt.to_period('Q').dt.start_time - pd.DateOffset(months=2)
    result['QUARTER_END'] = result['QUARTER_START'] + pd.DateOffset(months=3) - pd.Timedelta(days=1)
    return result


def shipping_reports(catalog):
    reports = [str(r['slug_id']) for r in catalog
               if 'Shipping Point' in r.get('market_types', [])
               and 'Report Details' in r.get('sectionNames', [])
               and 'fruit' in r.get('report_title', '').lower()]
    if not {'2390', '2395'}.issubset(reports):
        raise ValueError('AMS catalog missing known avocado fruit shipping-point reports')
    return sorted(set(reports))


def fetch_fob(start, end):
    key = os.getenv('AMS_API_KEY')
    if not key:
        raise ValueError('AMS_API_KEY is required')
    reports = shipping_reports(get(BASE, auth=(key, '')).json())
    tasks = [(report, begin, finish) for report in reports for begin, finish in windows(start, end)]
    LOGGER.info('FOB source scan: %d reports, %d date windows', len(reports), len(tasks))
    def fetch(task):
        report, begin, finish = task
        records = rows(pull(report, begin, finish, 'Avocados'))
        for record in records:
            if str(record.get('slug_id')) != report:
                raise ValueError('AMS returned an unexpected source report')
        return records
    records = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        for i, batch in enumerate(pool.map(fetch, tasks), 1):
            records.extend(batch)
            if i % 20 == 0 or i == len(tasks):
                LOGGER.info('FOB %d/%d source windows retrieved', i, len(tasks))
    if not records:
        raise ValueError('AMS returned no avocado observations')
    raw = pd.DataFrame(records)
    raw['DATE'] = pd.to_datetime(raw.report_date).dt.strftime('%Y-%m-%d')
    raw['SOURCE_ROW'] = raw.groupby(['DATE', 'slug_id']).cumcount()
    return raw, reports


def select_fob(raw):
    required = {'report_date', 'commodity', 'slug_id', 'organic', 'item_size',
                'low_price', 'high_price', 'mostly_low_price', 'mostly_high_price'}
    if missing := required - set(raw.columns):
        raise ValueError(f'FOB source missing fields: {sorted(missing)}')
    selected = []
    for record in raw.to_dict('records'):
        if field(record, 'commodity').lower() != 'avocados':
            raise ValueError('FOB source returned another commodity')
        if field(record, 'variety').upper() != 'HASS':
            continue
        if field(record, 'organic').upper() not in {'N', 'NO', 'CONVENTIONAL'}:
            continue
        if re.sub(r'\s+', ' ', field(record, 'package')).lower() != 'cartons 2 layer':
            continue
        size = re.fullmatch(r'(\d+)s', field(record, 'item_size'), re.I)
        if not size or not 32 <= int(size[1]) <= 84:
            continue
        low, high, mostly_low, mostly_high = [numeric(record.get(c)) for c in
            ('low_price', 'high_price', 'mostly_low_price', 'mostly_high_price')]
        if mostly_low is not None or mostly_high is not None:
            # AMS represents "mostly 74.25" with one endpoint blank. Its
            # mean is that single reported price, not the low/high extremes.
            lo = mostly_low if mostly_low is not None else mostly_high
            hi = mostly_high if mostly_high is not None else mostly_low
            basis = 'mostly' if mostly_low is not None and mostly_high is not None else 'mostly_single'
        else:
            lo, hi, basis = low, high, 'low_high'
        if lo is None and hi is None:
            continue  # Market comments without a quotation.
        lo = hi if lo is None else lo
        hi = lo if hi is None else hi
        if not 0 < lo <= hi:
            raise ValueError('Invalid eligible FOB price range')
        if field(record, 'market_type') != 'Shipping Point':
            raise ValueError('FOB source returned a non-shipping-point market')
        quote = {'DATE': pd.Timestamp(record['report_date']).strftime('%Y-%m-%d'),
                 'REPORT_ID': str(record['slug_id']),
                 'SOURCE_ROW': record['SOURCE_ROW'],
                 'PUBLISHED_DATE': field(record, 'published_date'),
                 'PRICE_BASIS': basis, 'LOW_PRICE': low, 'HIGH_PRICE': high,
                 'MOSTLY_LOW_PRICE': mostly_low, 'MOSTLY_HIGH_PRICE': mostly_high,
                 'PRICE_USD_BOX': (lo + hi) / 2,
                 'PRICE_USD_LB': (lo + hi) / 2 / BOX_LB,
                 'BOX_LB': BOX_LB}
        quote.update({name.upper(): field(record, name) for name in SPEC_FIELDS})
        selected.append(quote)
    if not selected:
        raise ValueError('No eligible conventional Hass 2-layer FOB prices')
    result = pd.DataFrame(selected)
    # Syndicated copies must not count twice. Preserve distinctions in every
    # specification. Differing prices for the same specifications across source
    # reports need investigation rather than an arbitrary report preference.
    specs = ['DATE', *[name.upper() for name in SPEC_FIELDS]]
    for _, group in result.groupby(specs, dropna=False):
        if group.REPORT_ID.nunique() > 1 and group.PRICE_USD_LB.nunique() > 1:
            raise ValueError('Conflicting syndicated FOB quotations')
    result = result.drop_duplicates([*specs, 'PRICE_USD_LB'])
    return result.sort_values(['DATE', 'DISTRICT', 'ITEM_SIZE']).reset_index(drop=True)


def parse_imports(payload, expected_code):
    if not isinstance(payload, list) or len(payload) < 2:
        raise ValueError(f'Census returned no data for {expected_code}')
    df = pd.DataFrame(payload[1:], columns=payload[0])
    df = df.loc[:, ~df.columns.duplicated()].copy()
    if missing := set([*IMPORT_FIELDS, 'time']) - set(df):
        raise ValueError(f'Census schema missing fields: {sorted(missing)}')
    df = df[df.CTY_CODE.str.fullmatch(r'[1-7]\d{3}', na=False)].copy()
    if not df.I_COMMODITY.eq(expected_code).all() or not df.COMM_LVL.eq('HS10').all():
        raise ValueError('Census returned unexpected commodity or aggregation')
    if not df.UNIT_QY1.eq('KG').all():
        raise ValueError('Unexpected avocado import volume unit; expected KG')
    for column in ('CON_VAL_MO', 'CON_QY1_MO'):
        df[column] = pd.to_numeric(df[column], errors='raise')
    if df[['CON_VAL_MO', 'CON_QY1_MO']].isna().any(axis=None):
        raise ValueError('Missing consumption imports value or volume')
    if (df[['CON_VAL_MO', 'CON_QY1_MO']] < 0).any(axis=None):
        raise ValueError('Negative consumption imports value or volume')
    # Retain structural zero country/code/month rows: the monthly index still
    # needs to know that all three requested HTS panels covered that month.
    df = df.rename(columns={'I_COMMODITY': 'HS10', 'CTY_CODE': 'COUNTRY_CODE',
                            'CTY_NAME': 'COUNTRY', 'CON_VAL_MO': 'CUSTOMS_VALUE_USD',
                            'CON_QY1_MO': 'QUANTITY_KG', 'CON_QY1_MO_FLAG': 'QUANTITY_FLAG'})
    df['DATE'] = df.time + '-01'
    df['QUANTITY_LB'] = df.QUANTITY_KG * LB_PER_KG
    df['PRICE_USD_LB'] = df.CUSTOMS_VALUE_USD.div(df.QUANTITY_LB.where(df.QUANTITY_LB > 0))
    if df.duplicated(['DATE', 'HS10', 'COUNTRY_CODE']).any():
        raise ValueError('Duplicate country/HTS/month import observations')
    return df[['DATE', 'HS10', 'COUNTRY_CODE', 'COUNTRY', 'CUSTOMS_VALUE_USD',
               'QUANTITY_KG', 'QUANTITY_LB', 'QUANTITY_FLAG', 'PRICE_USD_LB']]


def fetch_imports(start, end):
    key = os.getenv('US_CENSUS_API_KEY')
    if not key:
        raise ValueError('US_CENSUS_API_KEY is required')
    frames = []
    for code in HTS_CODES:
        params = {'get': ','.join(IMPORT_FIELDS), 'I_COMMODITY': code,
                  'COMM_LVL': 'HS10', 'time': f'from {start:%Y-%m} to {end:%Y-%m}', 'key': key}
        frames.append(parse_imports(get(IMPORT_URL, params=params, timeout=180).json(), code))
        LOGGER.info('Consumption imports HTS %s retrieved', code)
    result = pd.concat(frames, ignore_index=True)
    coverage = result.groupby('DATE').HS10.nunique()
    if not coverage.eq(len(HTS_CODES)).all():
        raise ValueError('Not every month includes all three HTS panels')
    expected = pd.period_range(pd.Timestamp(start).to_period('M'),
                               pd.Timestamp(result.DATE.max()).to_period('M'), freq='M')
    if len(coverage) != len(expected):
        raise ValueError('Missing months in consumption import history')
    return result.sort_values(['DATE', 'HS10', 'COUNTRY_CODE']).reset_index(drop=True)


def verify_gats(detail):
    """Cross-check the latest Mexico month against the actual GATS endpoint."""
    key = os.getenv('USDA_GATS_API_KEY') or os.getenv('USDA_API_KEY')
    if not key:
        raise ValueError('USDA_GATS_API_KEY is required for the GATS cross-check')
    stamp = pd.Timestamp(detail.DATE.max())
    url = f'https://api.fas.usda.gov/api/gats/censusImports/partnerCode/MX/year/{stamp.year}/month/{stamp.month}'
    # common.get intentionally lacks arbitrary headers; keep credentials in
    # request headers, never in URLs or logs.
    from produce_sources.common import session
    import requests
    try:
        response = session().get(url, headers={'X-Api-Key': key}, timeout=120)
        if not response.ok:
            raise ValueError(f'GATS cross-check HTTP {response.status_code}')
        payload = response.json()
    except requests.RequestException:
        raise ValueError('GATS cross-check source unavailable') from None
    lookup = {r['hS10Code']: r for r in payload if r.get('hS10Code') in HTS_CODES}
    checks = []
    for code in HTS_CODES:
        df = detail[(detail.DATE == stamp.strftime('%Y-%m-%d')) &
                    (detail.COUNTRY_CODE == '2010') & (detail.HS10 == code)]
        value, quantity = df.CUSTOMS_VALUE_USD.sum(), df.QUANTITY_KG.sum()
        record = lookup.get(code, {})
        gats_value, gats_quantity = record.get('consumptionValue', 0), record.get('consumptionQuantity1', 0)
        if abs(value - gats_value) > 0.01 or abs(quantity - gats_quantity) > 0.01:
            raise ValueError(f'GATS/Census mismatch for Mexico HTS {code}')
        checks.append({'DATE': stamp.strftime('%Y-%m-%d'), 'COUNTRY': 'MEXICO', 'HS10': code,
                       'CUSTOMS_VALUE_USD': value, 'QUANTITY_KG': quantity,
                       'GATS_VALUE_USD': gats_value, 'GATS_QUANTITY_KG': gats_quantity, 'MATCH': True})
    return pd.DataFrame(checks)


def build_series(quotes, imports, start, end):
    daily = quotes.groupby('DATE', as_index=False).agg(
        PRICE_USD_LB=('PRICE_USD_LB', 'mean'), QUOTE_COUNT=('PRICE_USD_LB', 'size'),
        ORIGIN_COUNT=('DISTRICT', 'nunique'))
    monthly = imports.groupby('DATE', as_index=False).agg(
        CUSTOMS_VALUE_USD=('CUSTOMS_VALUE_USD', 'sum'), QUANTITY_KG=('QUANTITY_KG', 'sum'),
        QUANTITY_LB=('QUANTITY_LB', 'sum'))
    if (monthly.QUANTITY_LB <= 0).any():
        raise ValueError('A monthly import total has no positive volume')
    monthly['PRICE_USD_LB'] = monthly.CUSTOMS_VALUE_USD / monthly.QUANTITY_LB
    grouped = []
    for source, frame in [('fob', daily), ('imports', monthly)]:
        df = pd.concat([frame, fiscal_periods(frame.DATE)], axis=1)
        grouping = ['FISCAL_YEAR', 'FISCAL_QUARTER', 'QUARTER_START', 'QUARTER_END']
        for key, period in df.groupby(grouping):
            year, quarter, begin, finish = key
            row = dict(FISCAL_YEAR=year, FISCAL_QUARTER=quarter,
                       QUARTER_START=begin.strftime('%Y-%m-%d'), QUARTER_END=finish.strftime('%Y-%m-%d'),
                       SERIES=source, OBSERVATION_COUNT=len(period),
                       FIRST_OBSERVATION=period.DATE.min(), LAST_OBSERVATION=period.DATE.max())
            if source == 'fob':
                row['PRICE_USD_LB'] = period.PRICE_USD_LB.mean()
                row['QUOTE_COUNT'] = period.QUOTE_COUNT.sum()
            else:
                row['CUSTOMS_VALUE_USD'] = period.CUSTOMS_VALUE_USD.sum()
                row['QUANTITY_LB'] = period.QUANTITY_LB.sum()
                row['PRICE_USD_LB'] = row['CUSTOMS_VALUE_USD'] / row['QUANTITY_LB']
            # FOB observations only exist on reporting days. Do not impute
            # weekends/holidays, and report the count instead of claiming every
            # business day was observed. Imports require all three months.
            row['PERIOD_STATUS'] = ('partial' if begin.date() < start or finish.date() > end
                                    or (source == 'imports' and len(period) != 3) else 'closed')
            grouped.append(row)
    quarterly = pd.DataFrame(grouped).sort_values(['FISCAL_YEAR', 'FISCAL_QUARTER', 'SERIES'])
    return daily, monthly, quarterly


def run(start=None, end=None, output_dir=None):
    load_dotenv(ROOT / '.env')
    start = pd.Timestamp(start or os.getenv('AVOCADO_PRICE_START', DEFAULT_START)).date()
    end = pd.Timestamp(end or today()).date()
    if start > end or end > today() or start.day != 1:
        raise ValueError('Start must be a month start; start <= end <= today')
    # Finish both source pulls and all checks before replacing any output.
    raw, reports = fetch_fob(start, end)
    quotes = select_fob(raw)
    imports = fetch_imports(start, end)
    checks = verify_gats(imports)
    daily, monthly, quarterly = build_series(quotes, imports, start, end)
    outputs = {'US_AVOCADO_FOB_RAW': raw, 'US_AVOCADO_FOB_QUOTES': quotes,
               'US_AVOCADO_FOB_DAILY': daily, 'US_AVOCADO_IMPORTS_CONSUMPTION_DETAIL': imports,
               'US_AVOCADO_IMPORT_PRICE_MONTHLY': monthly, 'US_AVOCADO_PRICES_FISCAL_QUARTERLY': quarterly,
               'US_AVOCADO_GATS_CROSSCHECK': checks}
    target = Path(output_dir) if output_dir else get_datasets_dir()
    target.mkdir(parents=True, exist_ok=True)
    for name, frame in outputs.items():
        frame.to_csv(target / f'{name}.csv.tmp', index=False)
    for name in outputs:
        (target / f'{name}.csv.tmp').replace(target / f'{name}.csv')
    metadata = {'retrieved_at': pd.Timestamp.now(tz='UTC').isoformat(),
                'requested_start': str(start), 'requested_end': str(end),
                'fob_reports_scanned': reports, 'box_lb': BOX_LB, 'hts_codes': HTS_CODES,
                'fob_source': 'USDA AMS fruit shipping-point tables underlying National FOB Review 3130; historical PDFs not individually verified',
                'imports_source': 'US Census CON_VAL_MO / CON_QY1_MO; latest Mexico month checked against USDA FAS GATS',
                'outputs': {name: {'rows': len(frame),
                                  **({'first_date': str(frame.DATE.min()), 'last_date': str(frame.DATE.max())}
                                     if 'DATE' in frame else {})}
                            for name, frame in outputs.items()}}
    (target / 'US_AVOCADO_PRICES_METADATA.json').write_text(json.dumps(metadata, indent=2) + '\n')
    LOGGER.info('Wrote avocado price series to %s', target)
    return outputs


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--start', help=f'First month start (default {DEFAULT_START})')
    parser.add_argument('--end', help='Last date (default today in Sao Paulo)')
    parser.add_argument('--output-dir', help='Override the configured dashboard datasets directory')
    args = parser.parse_args()
    run(args.start, args.end, args.output_dir)
