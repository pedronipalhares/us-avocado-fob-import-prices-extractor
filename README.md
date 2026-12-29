# US · Avocado FOB import prices

Reconcile shipping-point quotations and reported import values. Keep freight, pack size and the timing of customs entry in view.

**Fresh produce** · Python 3.11 · [Portfolio index](https://github.com/pedronipalhares/br-slaughter-ibge-extractor/tree/portfolio)

> **Download verified** · The live run produced 8 local file(s) and passed the runner’s output checks. This confirms retrieval at test time. It does not establish that every historical period is complete.

## Data and method

**Source** — `api.census.gov`, `api.fas.usda.gov`, `marsapi.ams.usda.gov`

1. [us_avocado_fob_import_prices](extractors/us_avocado_fob_import_prices.py) → `US_AVOCADO_FOB_RAW.csv`, `US_AVOCADO_FOB_QUOTES.csv`, `US_AVOCADO_FOB_DAILY.csv` and additional files.

**Implementation guide** — [`fetch_fob()`](extractors/us_avocado_fob_import_prices.py#L64) · [`fetch()`](extractors/us_avocado_fob_import_prices.py#L71) · [`parse_imports()`](extractors/us_avocado_fob_import_prices.py#L153) · [`fetch_imports()`](extractors/us_avocado_fob_import_prices.py#L185) · [`build_series()`](extractors/us_avocado_fob_import_prices.py#L240) · [`run()`](extractors/us_avocado_fob_import_prices.py#L277)

## Installation

Use an isolated environment. The commands below use macOS or Linux.

```sh
git clone https://github.com/pedronipalhares/us-avocado-fob-import-prices-extractor.git
cd us-avocado-fob-import-prices-extractor
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

## Access and configuration

Use your own authorized account or API key. You can export environment variables directly or create a local file with blank fields.

```sh
cp -n .env.example .env
chmod 600 .env
```

Open `.env` in a text editor. Existing environment variables take precedence. Never share the file, request headers or unredacted tracebacks.

- `AMS_API_KEY` — USDA Agricultural Marketing Service report access.
- `USDA_API_KEY` — Alternate provider key where supported by the FAS endpoint.
- `USDA_GATS_API_KEY` — USDA Foreign Agricultural Service access for trade or export sales.
- `US_CENSUS_API_KEY` — US Census data API access.

## Run and verify

```sh
python -m unittest -v
python run.py --check
python run.py
```

The tests load the source modules with outbound connections disabled and check local file writes, empty results, path containment and log redaction. The second command prints the [execution plan](source.json) without downloading data. The final command runs the pipeline.

## Outputs

Look under `datasets/`. The runner checks for populated files and reports how many were written during this run. A prior file can remain available when the source has no update. Check observation dates before using it.

| File or pattern | Fields and units |
| --- | --- |
| `US_AVOCADO_FOB_RAW.csv` | Source-dependent fields. Inspect the output header. |
| `US_AVOCADO_FOB_QUOTES.csv` | Source-dependent fields. Inspect the output header. |
| `US_AVOCADO_FOB_DAILY.csv` | Source-dependent fields. Inspect the output header. |
| `US_AVOCADO_IMPORTS_CONSUMPTION_DETAIL.csv` | Source-dependent fields. Inspect the output header. |
| `US_AVOCADO_IMPORT_PRICE_MONTHLY.csv` | Source-dependent fields. Inspect the output header. |
| `US_AVOCADO_PRICES_FISCAL_QUARTERLY.csv` | Source-dependent fields. Inspect the output header. |
| `US_AVOCADO_GATS_CROSSCHECK.csv` | Source-dependent fields. Inspect the output header. |
| `US_AVOCADO_PRICES_METADATA.json` | Source-dependent fields. Inspect the output header. |

## Inspect a result

Run this from the repository root after a successful refresh.

```python
from pathlib import Path

import pandas as pd

files = sorted(Path("datasets").glob("US_AVOCADO_FOB_RAW.csv"))
if not files:
    raise FileNotFoundError("Check the download summary and available products.")
frame = pd.read_csv(files[0], low_memory=False)
print(files[0].name, frame.shape)
print(frame.columns.tolist())
print(frame.tail(5).to_string(index=False))
```

## Troubleshooting and reproducibility

- **Access error** — Check the provider’s availability and your access rights. For HTTP 429, wait before retrying. Keep certificate verification enabled.
- **Empty or changed output** — Compare the source release with the expected fields above. Review the parser before filling gaps or treating missing values as zero.
- **Revision history** — Archive dated copies outside Git and record the retrieval date and source release. Re-running the same query can revise prior periods.

The repository tracks code and declared reference files. Credentials, local inputs, downloaded data, logs and virtual environments stay out of Git. Review the original provider’s terms before sharing derived data.
