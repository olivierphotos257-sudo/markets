#!/usr/bin/env python3
"""Updates yields.json with official 1-year government bond yields for Germany, France and Australia.

Run every day by .github/workflows/update-yields.yml (standard library only, nothing to install).

Sources
  Germany   Deutsche Bundesbank: yield derived from the term structure of listed Federal securities,
            residual maturity 1 year, daily (published the same evening).
  France    Banque de France (Webstat): French 1-year constant maturity Treasury rate (TEC 1), daily.
            Needs a free Webstat API key saved as the repository secret BDF_API_KEY.
  Australia Reserve Bank of Australia, table F16 (daily indicative mid yields of Treasury Bonds, published
            every Friday): the 1-year yield is interpolated between the bonds maturing either side of one year.
            If F16 can't be read, table F17 (1-year zero-coupon yield, published monthly) is used instead.

A source that fails keeps its previous data, so a temporary outage never empties a chart.
"""
import csv
import datetime as dt
import io
import json
import math
import os
import re
import sys
import urllib.parse
import urllib.request

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "yields.json")
START = "2011-01-01"  # history kept for the charts ("Max" button)
UA = "Mozilla/5.0 (compatible; markets-page-yields/1.0)"


def fetch(url, headers=None, timeout=90):
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8-sig", errors="replace")


def num(text):
    try:
        v = float(str(text).replace(",", ".").strip())
    except ValueError:
        return None
    return v if math.isfinite(v) else None


# ---------------------------------------------------------------- Germany (Bundesbank)
DE_URL = ("https://api.statistiken.bundesbank.de/rest/data/BBSIS/"
          "D.I.ZAR.ZI.EUR.S1311.B.A604.R01XX.R.A.A._Z._Z.A?format=csv&lang=en")
DE_LINE = re.compile(r'^"?(\d{4}-\d{2}-\d{2})"?\s*[,;]\s*"?(-?\d+(?:[.,]\d+)?)"?\s*(?:[,;]|$)')


def germany():
    points = []
    for line in fetch(DE_URL).splitlines():
        m = DE_LINE.match(line.strip())
        if m:
            points.append((m.group(1), num(m.group(2))))
    return points, None


# ---------------------------------------------------------------- France (Banque de France)
FR_SERIES = "FM.D.FR.EUR.FR2.BB.FRMOYTEC1.HSTA"


def france():
    key = os.environ.get("BDF_API_KEY", "").strip()
    if not key:
        raise RuntimeError("Banque de France API key missing: add it as the repository secret BDF_API_KEY")
    query = urllib.parse.urlencode({
        "refine": f'series_key:"{FR_SERIES}"',
        "where": f"time_period_start>=date'{START}'",
        "order_by": "time_period_start",
    })
    url = "https://webstat.banque-france.fr/api/explore/v2.1/catalog/datasets/observations/exports/json?" + query
    rows = json.loads(fetch(url, {"Authorization": "Apikey " + key}))
    if isinstance(rows, dict):  # the API answers errors with an object
        raise RuntimeError(str(rows.get("message") or rows)[:200])
    return [(str(r.get("time_period_start", ""))[:10], num(r.get("obs_value"))) for r in rows], None


# ---------------------------------------------------------------- Australia (Reserve Bank of Australia)
AU_F16 = "https://www.rba.gov.au/statistics/tables/csv/f16-data.csv"
AU_F17 = "https://www.rba.gov.au/statistics/tables/csv/f17-yields.csv"
MONTHS = {m: i for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
DATE_IN_TEXT = re.compile(r"\b(\d{1,2})[- ]([A-Za-z]{3})[a-z]*[- ](\d{4})\b")


def parse_day(text):
    text = str(text).strip()
    m = re.fullmatch(r"(\d{1,2})[-/ ]([A-Za-z]{3})[a-z]*[-/ ](\d{4})", text)
    if m and m.group(2).lower() in MONTHS:
        return dt.date(int(m.group(3)), MONTHS[m.group(2).lower()], int(m.group(1)))
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", text)
    if m:
        return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", text)
    if m:
        return dt.date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    return None


def rba_table(text):
    """RBA CSVs: metadata rows (Title, Description, ..., Series ID), then one row per date."""
    meta, data = {}, []
    for row in csv.reader(io.StringIO(text)):
        if not row:
            continue
        day = parse_day(row[0])
        if day:
            data.append((day, row[1:]))
        elif row[0].strip():
            meta.setdefault(row[0].strip().lower(), row[1:])
    return meta, data


def one_year_later(day):
    try:
        return day.replace(year=day.year + 1)
    except ValueError:  # 29 February
        return day.replace(year=day.year + 1, day=28)


def australia_f16():
    meta, data = rba_table(fetch(AU_F16))
    titles = meta.get("title") or []
    mats = meta.get("maturity date") or meta.get("maturity") or []
    descs = meta.get("description") or []
    cell = lambda row, j: row[j] if j < len(row) else ""
    bonds = []  # (column, maturity date)
    for j in range(max(len(titles), len(mats), len(descs))):
        if re.search(r"\bindexed\b|treasury note", cell(titles, j) or cell(descs, j), re.I):
            continue  # nominal Treasury Bonds only
        for text in (cell(mats, j), cell(titles, j), cell(descs, j)):  # e.g. "Treasury Bond 166 4.75% 21-Apr-2027"
            found = [f for f in DATE_IN_TEXT.findall(text) if f[1].lower() in MONTHS]
            if found:
                d, mon, y = found[-1]
                bonds.append((j, dt.date(int(y), MONTHS[mon.lower()], int(d))))
                break
    if len(bonds) < 3:
        raise RuntimeError(f"bond maturities not found in F16 ({len(bonds)})")
    points = []
    for day, cells in data:
        target = one_year_later(day)
        quotes = []
        for j, maturity in bonds:
            if j < len(cells) and (maturity - day).days >= 45:  # skip bonds about to mature
                v = num(cells[j]) if cells[j].strip() else None
                if v is not None:
                    quotes.append((maturity, v))
        below = max((q for q in quotes if q[0] <= target), key=lambda q: q[0], default=None)
        above = min((q for q in quotes if q[0] >= target), key=lambda q: q[0], default=None)
        if below and above:
            span = (above[0] - below[0]).days
            y = below[1] if span == 0 else below[1] + (above[1] - below[1]) * (target - below[0]).days / span
        elif above and (above[0] - target).days <= 120:
            y = above[1]
        elif below and (target - below[0]).days <= 120:
            y = below[1]
        else:
            continue
        points.append((day.isoformat(), y))
    return points


def australia_f17():
    meta, data = rba_table(fetch(AU_F17))
    col = next((j for j, s in enumerate(meta.get("series id") or []) if s.strip().upper() == "FZCY100D"), None)
    if col is None:
        col = next((j for j, t in enumerate(meta.get("title") or []) if re.search(r"yield\W+1 yr\b", t, re.I)), None)
    if col is None:
        raise RuntimeError("1-year column not found in F17")
    points = []
    for day, cells in data:
        r = num(cells[col]) if col < len(cells) and cells[col].strip() else None
        if r is not None:  # F17 is continuously compounded; bond yields are quoted semi-annually
            points.append((day.isoformat(), 200 * (math.exp(r / 200) - 1)))
    return points


def australia():
    problems = []
    try:
        points = australia_f16()
        if len(points) >= 20:
            return points, "1-year yield interpolated between Treasury Bonds (RBA table F16, published weekly)"
        problems.append(f"F16 gave {len(points)} points")
    except Exception as e:  # fall back to F17
        problems.append(f"F16: {e}")
    print("Australia: " + "; ".join(problems) + " - using F17", file=sys.stderr)
    return australia_f17(), "1-year zero-coupon yield (RBA table F17, published monthly)"


SOURCES = {
    "DE": {"fn": germany, "source": "Deutsche Bundesbank",
           "page": "https://statistiken.bundesbank.de/statistiken-en/timeseries/BBSIS/D.I.ZAR.ZI.EUR.S1311.B.A604.R01XX.R.A.A._Z._Z.A",
           "note": "Yield on Federal securities with 1 year to maturity, from the Bundesbank's daily term structure"},
    "FR": {"fn": france, "source": "Banque de France",
           "page": "https://webstat.banque-france.fr/en/catalog/fm/" + FR_SERIES,
           "note": "French 1-year constant maturity Treasury rate (TEC 1)"},
    "AU": {"fn": australia, "source": "Reserve Bank of Australia",
           "page": "https://www.rba.gov.au/statistics/tables/",
           "note": ""},
}


def clean(points):
    """Sorted, one value per day, from START, rounded."""
    by_day = {}
    for day, v in points:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day or "") and day >= START and v is not None and math.isfinite(v):
            by_day[day] = round(v, 3)
    return [[d, by_day[d]] for d in sorted(by_day)]


def main():
    try:
        with open(OUT, encoding="utf-8") as f:
            old = json.load(f)
    except (OSError, ValueError):
        old = {}
    series = dict(old.get("series") or {})
    errors = {}
    for code, src in SOURCES.items():
        try:
            points, note = src["fn"]()
            points = clean(points)
            if len(points) < 20:
                raise RuntimeError(f"only {len(points)} values found")
            series[code] = {"source": src["source"], "page": src["page"], "note": note or src["note"], "data": points}
            print(f"{code}: {len(points)} values, latest {points[-1][0]} = {points[-1][1]}")
        except Exception as e:  # keep the previous data for this source
            errors[code] = f"{e}"[:300]
            print(f"{code}: FAILED - {errors[code]}", file=sys.stderr)
    if not any(s.get("data") for s in series.values()):
        print("No data at all - nothing written.", file=sys.stderr)
        return 1
    if series == old.get("series") and errors == old.get("errors", {}):
        print("No change.")
        return 0
    out = {"updated": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ"), "series": series, "errors": errors}
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(out, f, separators=(",", ":"))
    print(f"Wrote {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
