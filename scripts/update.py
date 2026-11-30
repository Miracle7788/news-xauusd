"""Tarik kalender ekonomi AS dan perbarui data/events.json.

Sumber: feed publik FairEconomy (ForexFactory) ff_calendar_thisweek.json, yang
memberi jam rilis, previous, dan konsensus minggu berjalan (feed ini tanpa angka aktual).

Aktual diisi setelah jam rilis lewat, dihitung dari seri resmi (selisih / % perubahan):
seri terbitan BLS (NFP, pengangguran, upah, JOLTS, CPI, PPI) langsung dari API BLS
(secret BLS_API_KEY opsional), sisanya dan cadangannya dari FRED API (secret FRED_API_KEY). Keputusan FOMC dibaca dari RSS pers Federal
Reserve. ISM, Michigan, dan Core PPI (m/m & y/y; definisi sumber lama tak cocok dengan
seri BLS mana pun) tidak punya sumber otomatis: tetap manual.

Sejak 11 Nov 2026 tabel kalender TradingEconomics ada di balik AWS WAF (challenge/CAPTCHA
untuk klien non-browser); sumber itu sengaja dilepas, jangan dicoba ditembus.

Jalan di GitHub Actions tiap 15 menit. Hanya pustaka standar Python.
File JSON hanya ditulis kalau ada angka yang berubah, supaya tidak ada commit kosong.
"""

import datetime as dt
import email.utils
import json
import os
import pathlib
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
DATA = ROOT / "data" / "events.json"
# Satu permintaan per run: feed membatasi laju (HTTP 429) dan nextweek.json umumnya 404.
FEED = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
UA = "news-xauusd-updater (+https://github.com/Miracle7788/news-xauusd)"

WIB = dt.timezone(dt.timedelta(hours=7))

# kunci internal (nama data-event TradingEconomics lama) -> (nama tampil, dampak, polaritas)
# polaritas +1: aktual di atas konsensus = hawkish = emas tertekan
# polaritas -1: kebalikannya (pengangguran)
# polaritas 0 : tanpa arah
TRACKED = {
    "non farm payrolls": ("Non-Farm Payrolls", "hi", 1),
    "unemployment rate": ("Tingkat Pengangguran", "hi", -1),
    "average hourly earnings yoy": ("Upah per Jam y/y", "md", 1),
    "average hourly earnings mom": ("Upah per Jam m/m", "md", 1),
    "adp employment change": ("ADP", "md", 1),
    "jolts job openings": ("JOLTS Lowongan Kerja", "md", 1),
    "initial jobless claims": ("Klaim Pengangguran Awal", "md", 1),
    "inflation rate yoy": ("CPI y/y", "hi", 1),
    "inflation rate mom": ("CPI m/m", "hi", 1),
    "core inflation rate yoy": ("Core CPI y/y", "hi", 1),
    "core inflation rate mom": ("Core CPI m/m", "hi", 1),
    "ppi yoy": ("PPI y/y", "md", 1),
    "ppi mom": ("PPI m/m", "hi", 1),
    "core ppi yoy": ("Core PPI y/y", "lo", 1),
    "core ppi mom": ("Core PPI m/m", "md", 1),
    "retail sales mom": ("Retail Sales m/m", "md", 1),
    "ism manufacturing pmi": ("ISM Manufaktur", "md", 1),
    "ism services pmi": ("ISM Jasa", "md", 1),
    "michigan consumer sentiment prel": ("Sentimen Michigan", "lo", 1),
    "pce price index yoy": ("PCE Price Index y/y", "md", 1),
    "core pce price index yoy": ("Core PCE y/y", "hi", 1),
    "core pce price index mom": ("Core PCE m/m", "hi", 1),
    "fed interest rate decision": ("FOMC · keputusan", "hi", 1),
    "fomc minutes": ("Notulen FOMC", "lo", 0),
    "gdp growth rate qoq adv": ("GDP q/q · awal", "lo", 1),
    "gdp growth rate qoq 2nd est": ("GDP q/q · revisi", "lo", 1),
    "gdp growth rate qoq final": ("GDP q/q · final", "lo", 1),
}

HARI = ["Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu"]
BULAN = {"JAN": "Jan", "FEB": "Feb", "MAR": "Mar", "APR": "Apr", "MAY": "Mei", "JUN": "Jun",
         "JUL": "Jul", "AUG": "Agu", "SEP": "Sep", "OCT": "Okt", "NOV": "Nov", "DEC": "Des"}


# judul FairEconomy -> kunci internal
FF_TITLES = {
    "non-farm employment change": "non farm payrolls",
    "unemployment rate": "unemployment rate",
    "average hourly earnings y/y": "average hourly earnings yoy",
    "average hourly earnings m/m": "average hourly earnings mom",
    "adp non-farm employment change": "adp employment change",
    "jolts job openings": "jolts job openings",
    "unemployment claims": "initial jobless claims",
    "cpi y/y": "inflation rate yoy",
    "cpi m/m": "inflation rate mom",
    "core cpi y/y": "core inflation rate yoy",
    "core cpi m/m": "core inflation rate mom",
    "ppi y/y": "ppi yoy",
    "ppi m/m": "ppi mom",
    "core ppi y/y": "core ppi yoy",
    "core ppi m/m": "core ppi mom",
    "retail sales m/m": "retail sales mom",
    "ism manufacturing pmi": "ism manufacturing pmi",
    "ism services pmi": "ism services pmi",
    "prelim uom consumer sentiment": "michigan consumer sentiment prel",
    "pce price index y/y": "pce price index yoy",
    "core pce price index y/y": "core pce price index yoy",
    "core pce price index m/m": "core pce price index mom",
    "federal funds rate": "fed interest rate decision",
    "fomc meeting minutes": "fomc minutes",
    "advance gdp q/q": "gdp growth rate qoq adv",
    "prelim gdp q/q": "gdp growth rate qoq 2nd est",
    "final gdp q/q": "gdp growth rate qoq final",
}


def fetch_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def ff_rows(items):
    rows = []
    for it in items:
        if (it.get("country") or "").upper() != "USD":
            continue
        key = FF_TITLES.get((it.get("title") or "").strip().lower())
        if not key:
            continue
        try:
            when = dt.datetime.fromisoformat(it["date"]).astimezone(WIB)
        except (KeyError, ValueError):
            continue
        rows.append({
            "event": key,
            "when": when,
            "actual": (it.get("actual") or "").strip(),  # feed saat ini tidak punya; jaga-jaga
            "previous": (it.get("previous") or "").strip(),
            "consensus": (it.get("forecast") or "").strip(),
        })
    return rows


def ref_for(key, when):
    """Periode yang dirilis, ditebak dari tanggal rilis (feed tidak menyertakannya)."""
    d = when.date()
    if key == "initial jobless claims":
        sat = d - dt.timedelta(days=(d.weekday() - 5) % 7 or 7)
        return f"pekan {sat.day} {list(BULAN.values())[sat.month - 1]}"
    if key in ("fed interest rate decision", "fomc minutes"):
        return ""
    if key.startswith("gdp"):
        q = ((d.month - 1) // 3 - 1) % 4 + 1
        return f"Q{q}"
    if key == "michigan consumer sentiment prel":
        return f"{list(BULAN.values())[d.month - 1]} awal"
    prev = (d.replace(day=1) - dt.timedelta(days=1)).month
    return list(BULAN.values())[prev - 1]


def fmt(v):
    """'0.4%' -> '0,4%', '-0.6%' -> '−0,6%', '7.271M' -> '7,27 jt'."""
    v = (v or "").strip()
    if not v:
        return "—"
    m = re.fullmatch(r"(-?)(\d+(?:\.\d+)?)M", v)
    if m:
        v = f"{m.group(1)}{float(m.group(2)):.2f} jt"
    return v.replace("-", "−").replace(".", ",")


def num(v):
    if v in (None, "", "—"):
        return None
    s = str(v).replace("−", "-").replace(",", ".")
    m = re.search(r"-?\d+(?:\.\d+)?", s)
    return float(m.group(0)) if m else None


def direction(actual, consensus, polarity):
    if actual in (None, "", "—"):
        return "?"
    a, c = num(actual), num(consensus)
    if polarity == 0 or a is None or c is None:
        return "nt"
    if abs(a - c) < 1e-9:
        return "nt"
    hawkish = (a > c) if polarity > 0 else (a < c)
    return "dn" if hawkish else "up"


# ---------------------------------------------------------------------------
# Aktual dari FRED
# kunci -> (seri FRED, cara hitung, pembagi, satuan)
#   diff : nilai periode - periode sebelumnya   level : nilai periode
#   pct1 : % perubahan 1 periode                pct12 : % perubahan 12 bulan
# Divalidasi 30 Nov 2026: rilis terakhir tiap seri sama persis dengan aktual tercatat
# (rilis lebih lama berbeda karena FRED kini memuat angka revisi).
FRED_SPEC = {
    "non farm payrolls": ("PAYEMS", "diff", 1, "K"),
    "unemployment rate": ("UNRATE", "level", 1, "%"),
    "average hourly earnings mom": ("CES0500000003", "pct1", 1, "%"),
    "average hourly earnings yoy": ("CES0500000003", "pct12", 1, "%"),
    "adp employment change": ("ADPMNUSNERSA", "diff", 1000, "K"),
    "jolts job openings": ("JTSJOL", "level", 1000, "jt"),
    "initial jobless claims": ("ICSA", "level", 1000, "K"),
    "inflation rate mom": ("CPIAUCSL", "pct1", 1, "%"),
    "inflation rate yoy": ("CPIAUCNS", "pct12", 1, "%"),
    "core inflation rate mom": ("CPILFESL", "pct1", 1, "%"),
    "core inflation rate yoy": ("CPILFENS", "pct12", 1, "%"),
    "ppi mom": ("PPIFIS", "pct1", 1, "%"),
    "ppi yoy": ("PPIFID", "pct12", 1, "%"),
    "retail sales mom": ("RSAFS", "pct1", 1, "%"),
    "pce price index yoy": ("PCEPI", "pct12", 1, "%"),
    "core pce price index yoy": ("PCEPILFE", "pct12", 1, "%"),
    "core pce price index mom": ("PCEPILFE", "pct1", 1, "%"),
    "gdp growth rate qoq adv": ("A191RL1Q225SBEA", "level", 1, "%"),
    "gdp growth rate qoq 2nd est": ("A191RL1Q225SBEA", "level", 1, "%"),
    "gdp growth rate qoq final": ("A191RL1Q225SBEA", "level", 1, "%"),
}
FRED_URL = "https://api.stlouisfed.org/fred/series/observations"
FED_RSS = "https://www.federalreserve.gov/feeds/press_monetary.xml"

# Seri yang aslinya terbitan BLS diambil langsung dari API BLS (datanya keluar tepat 08.30 ET),
# FRED hanya cadangan. Seri FRED -> ID seri BLS (nilainya identik; FRED menyalin dari BLS).
# Key BLS opsional (secret BLS_API_KEY): tanpa key berlaku batas v1, 25 query/hari; skrip ini
# hanya bertanya saat ada rilis yang menunggu aktual, satu query untuk semua seri.
BLS_URL = "https://api.bls.gov/publicAPI/v2/timeseries/data/"
BLS_IDS = {
    "PAYEMS": "CES0000000001",
    "UNRATE": "LNS14000000",
    "CES0500000003": "CES0500000003",
    "JTSJOL": "JTS000000000000000JOL",
    "CPIAUCSL": "CUSR0000SA0",
    "CPIAUCNS": "CUUR0000SA0",
    "CPILFESL": "CUSR0000SA0L1E",
    "CPILFENS": "CUUR0000SA0L1E",
    "PPIFIS": "WPSFD4",
    "PPIFID": "WPUFD4",
}
ACTUAL_WINDOW = dt.timedelta(days=7)  # rilis yang lebih lama dari ini dibiarkan manual


def release_time(ev):
    try:
        h, m = (int(x) for x in ev["t"].split("."))
        return dt.datetime.fromisoformat(ev["date"]).replace(hour=h, minute=m, tzinfo=WIB)
    except (KeyError, ValueError):
        return None


def ref_period(ev, when):
    """Tanggal observasi FRED untuk periode yang dirilis, dari label 'r' (fallback: tebakan)."""
    key = ev["key"]
    r = (ev.get("r") or "").strip() or ref_for(key, when)
    names = [b.lower() for b in BULAN.values()]
    if key == "initial jobless claims":
        m = re.fullmatch(r"pekan (\d+) (\w+)", r)
        if not m or m.group(2).lower() not in names:
            return None
        mon = names.index(m.group(2).lower()) + 1
        year = when.year - 1 if mon > when.month else when.year
        return dt.date(year, mon, int(m.group(1)))
    if key.startswith("gdp"):
        m = re.search(r"Q([1-4])", r)
        if not m:
            return None
        mon = 3 * int(m.group(1)) - 2
    else:
        word = r.split()[0].lower() if r else ""
        if word not in names:
            return None
        mon = names.index(word) + 1
    year = when.year - 1 if mon > when.month else when.year
    return dt.date(year, mon, 1)


def months_back(d, n):
    y, m = divmod(d.year * 12 + d.month - 1 - n, 12)
    return dt.date(y, m + 1, 1)


class NoFredKey(Exception):
    pass


def bls_prefetch(series_list, start_year, end_year, cache):
    """Satu POST ke BLS untuk semua seri; hasil disimpan di cache dengan nama seri FRED."""
    ids = {BLS_IDS[s]: s for s in series_list if s in BLS_IDS and s not in cache}
    if not ids:
        return
    body = {"seriesid": sorted(ids), "startyear": str(start_year), "endyear": str(end_year)}
    key = os.environ.get("BLS_API_KEY", "").strip()
    if key:
        body["registrationkey"] = key
    req = urllib.request.Request(BLS_URL, data=json.dumps(body).encode("utf-8"),
                                 headers={"User-Agent": UA, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, ValueError) as e:
        print(f"BLS gagal ({type(e).__name__}) - pakai FRED.")
        return
    if data.get("status") != "REQUEST_SUCCEEDED":
        print(f"BLS menolak: {' '.join(data.get('message') or [])[:200]} - pakai FRED.")
        return
    for s in data.get("Results", {}).get("series", []):
        obs = {}
        for o in s.get("data", []):
            per = o.get("period", "")
            if not re.fullmatch(r"M(0[1-9]|1[0-2])", per):
                continue
            try:
                obs[f'{o["year"]}-{per[1:]}-01'] = float(o["value"])
            except (KeyError, ValueError):
                continue  # mis. "-" untuk bulan yang tidak terbit
        if s.get("seriesID") in ids and obs:
            cache[ids[s["seriesID"]]] = obs


def fred_series(series, start, api_key, cache):
    if series not in cache:
        if not api_key:
            raise NoFredKey(series)
        q = urllib.parse.urlencode({"series_id": series, "api_key": api_key, "file_type": "json",
                                    "observation_start": start.isoformat()})
        data = fetch_json(f"{FRED_URL}?{q}")
        cache[series] = {o["date"]: float(o["value"]) for o in data.get("observations", [])
                         if o.get("value") not in (None, "", ".")}
    return cache[series]


def fred_actual(key, period, api_key, cache):
    series, how, div, unit = FRED_SPEC[key]
    obs = fred_series(series, months_back(period, 14), api_key, cache)
    cur = obs.get(period.isoformat())
    if cur is None:
        return None  # sumber belum memuat periode ini
    if how == "level":
        v = cur / div
    else:
        if how == "pct12":
            prev_d = months_back(period, 12)
        elif key == "initial jobless claims":
            prev_d = period - dt.timedelta(days=7)
        else:
            prev_d = months_back(period, 1)
        prev = obs.get(prev_d.isoformat())
        if prev is None:
            return None  # mis. CPI Okt 2025 tidak pernah terbit (shutdown)
        v = (cur - prev) / div if how == "diff" else (cur / prev - 1) * 100
    if unit == "K":
        s = f"{v:.0f}K"
    elif unit == "jt":
        s = f"{v:.2f} jt"
    else:
        s = f"{v:.1f}%"
    return s.replace("-", "−").replace(".", ",")


def parse_frac(text):
    """'3-3/4' -> 3.75, '4' -> 4.0"""
    whole, _, frac = text.partition("-")
    v = float(whole)
    if frac:
        a, _, b = frac.partition("/")
        v += int(a) / int(b)
    return v


def fomc_actual(when):
    """Batas atas target FFR dari pernyataan FOMC yang terbit +-1 hari dari jadwal."""
    req = urllib.request.Request(FED_RSS, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as resp:
        rss = resp.read().decode("utf-8", errors="replace")
    for item in re.findall(r"<item>(.*?)</item>", rss, re.S):
        title = re.search(r"<title>(.*?)</title>", item, re.S)
        if not title or "FOMC statement" not in title.group(1):
            continue
        pub = re.search(r"<pubDate>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</pubDate>", item, re.S)
        link = re.search(r"<link>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</link>", item, re.S)
        if not (pub and link):
            continue
        t = email.utils.parsedate_to_datetime(pub.group(1).strip())
        if abs(t - when) > dt.timedelta(days=1):
            continue
        req = urllib.request.Request(link.group(1).strip(), headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=60) as resp:
            page = resp.read().decode("utf-8", errors="replace")
        m = re.search(r"federal funds rate at ([\d/-]+) to ([\d/-]+) percent", page)
        if not m:
            return None
        return f"{parse_frac(m.group(2)):g}%".replace(".", ",")
    return None


def fill_actuals(events, now_wib, fresh, released, changed):
    api_key = os.environ.get("FRED_API_KEY", "").strip()
    cache = {}
    warned = False

    pending = []
    for ev in events:
        key = ev.get("key")
        if ev.get("a") is not None or key not in TRACKED:
            continue
        when = release_time(ev)
        if when is None or not (dt.timedelta(0) <= now_wib - when <= ACTUAL_WINDOW):
            continue
        period = ref_period(ev, when) if key in FRED_SPEC else None
        pending.append((ev, key, when, period))

    bls_needed = [FRED_SPEC[k][0] for _, k, _, p in pending if p and k in FRED_SPEC]
    if bls_needed:
        first = min(p for _, k, _, p in pending if p and k in FRED_SPEC)
        bls_prefetch(bls_needed, first.year - 2, now_wib.year, cache)

    for ev, key, when, period in pending:
        try:
            if key == "fed interest rate decision":
                a = fomc_actual(when)
            elif key in FRED_SPEC:
                a = fred_actual(key, period, api_key, cache) if period else None
            else:
                continue
        except NoFredKey:
            if not warned:
                print("FRED_API_KEY kosong - aktual dari FRED dilewati.")
                warned = True
            continue
        except (urllib.error.URLError, ValueError, KeyError) as e:
            # Jangan cetak URL FRED: berisi api_key.
            print(f"Aktual {ev['date']} {ev['e']} gagal diambil: {type(e).__name__}")
            continue
        if a is None:
            continue
        ev["a"] = a
        ev["x"] = direction(a, ev.get("c"), TRACKED[key][2])
        if fresh(when):
            released.append(ev)
        changed.append(f'= {ev["date"]} {ev["e"]}: aktual {a}')


def main():
    # Kegagalan feed konsensus tidak boleh menghalangi pengisian aktual: catat, lanjut, gagal di akhir.
    rows, feed_error = [], None
    try:
        rows = ff_rows(fetch_json(FEED))
        if not rows:
            feed_error = "Tidak ada baris USD terpantau di feed - format feed mungkin berubah."
    except urllib.error.HTTPError as e:
        if e.code == 429:
            # Batas laju feed: lewati konsensus run ini saja, run 15 menit berikutnya mencoba lagi.
            print("Feed membalas 429 (batas laju) - konsensus dilewati run ini.")
        else:
            feed_error = f"Feed gagal: HTTP {e.code}"
    except (urllib.error.URLError, ValueError) as e:
        feed_error = f"Feed gagal: {e}"

    doc = json.loads(DATA.read_text(encoding="utf-8"))
    events = doc["events"]
    changed = []
    released = []
    now_wib = dt.datetime.now(WIB)

    def fresh(when):
        # Hanya rilis 6 jam terakhir yang dinotifikasi, supaya isi ulang data lama tidak memicu spam.
        return dt.timedelta(minutes=-10) <= now_wib - when <= dt.timedelta(hours=6)

    for row in rows:
        key = row["event"]
        if key not in TRACKED:
            continue
        name, impact, pol = TRACKED[key]
        when = row["when"]
        date = when.date()

        tol = 2 if key == "initial jobless claims" else 12
        match = None
        for ev in events:
            if ev.get("key") != key:
                continue
            d = dt.date.fromisoformat(ev["date"])
            if abs((d - date).days) <= tol:
                match = ev
                break

        new = {
            "date": date.isoformat(),
            "t": when.strftime("%H.%M"),
            "p": fmt(row["previous"]),
            "c": fmt(row["consensus"]),
            "a": fmt(row["actual"]) if row["actual"] else None,
        }
        new["x"] = direction(new["a"], new["c"], pol)

        if match is None:
            ev = {"date": new["date"], "t": new["t"], "key": key, "e": name,
                  "r": ref_for(key, when), "i": impact,
                  "p": new["p"], "c": new["c"], "a": new["a"], "x": new["x"]}
            if key.startswith("gdp"):
                ev["e"] = f'{name.split(" · ")[0]} · {ev["r"]} {name.split(" · ")[1]}'
            events.append(ev)
            if ev["a"] is not None and fresh(when):
                released.append(ev)
            changed.append(f'+ {ev["date"]} {ev["e"]}')
            continue

        # Baris yang sudah punya aktual dikunci: sejarah tidak ditulis ulang dari sumber lain.
        if match.get("a") is not None:
            continue

        # Jangan timpa angka yang sudah ada dengan sel kosong dari sumber.
        for field in ("p", "c"):
            if new[field] == "—" and match.get(field) not in (None, "", "—"):
                new[field] = match[field]
        if new["a"] is None and match.get("a") is not None:
            new["a"] = match["a"]
        new["x"] = direction(new["a"], new["c"], pol)

        before = {k: match.get(k) for k in new}
        if before != new or match.get("est"):
            match.update(new)
            if new["a"] is not None and fresh(when):
                released.append(match)
            match.pop("est", None)
            changed.append(f'~ {match["date"]} {match["e"]}: {before} -> {new}')

    fill_actuals(events, now_wib, fresh, released, changed)

    notify_file = os.environ.get("NOTIFY_FILE")
    if notify_file and released:
        pathlib.Path(notify_file).write_text(json.dumps(released, ensure_ascii=False), encoding="utf-8")
        print(f"{len(released)} rilis baru dicatat untuk notifikasi.")

    if not changed:
        print(f"Tidak ada perubahan ({len(rows)} baris dibaca).")
    else:
        events.sort(key=lambda ev: (ev["date"], ev["t"] if ev["t"][0].isdigit() else "00.00"))
        doc["updated"] = dt.datetime.now(WIB).isoformat(timespec="minutes")
        DATA.write_text(json.dumps(doc, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        print("\n".join(changed))

    if feed_error:
        sys.exit(feed_error)


def cek_sumber():
    """Uji kunci API tanpa menyentuh events.json. Kunci tidak pernah dicetak."""
    gagal = False
    fred_key = os.environ.get("FRED_API_KEY", "").strip()
    if not fred_key:
        print("FRED: secret FRED_API_KEY kosong / belum terbaca workflow.")
        gagal = True
    else:
        q = urllib.parse.urlencode({"series_id": "UNRATE", "api_key": fred_key, "file_type": "json",
                                    "sort_order": "desc", "limit": 1})
        try:
            obs = fetch_json(f"{FRED_URL}?{q}")["observations"][0]
            print(f"FRED: kunci OK (UNRATE {obs['date']} = {obs['value']}).")
        except urllib.error.HTTPError as e:
            print(f"FRED: kunci DITOLAK (HTTP {e.code}) - cek ulang isi secret FRED_API_KEY.")
            gagal = True
        except (urllib.error.URLError, ValueError, KeyError, IndexError) as e:
            print(f"FRED: tidak bisa dihubungi ({type(e).__name__}).")
            gagal = True

    cache = {}
    bls_prefetch(["UNRATE"], dt.date.today().year - 1, dt.date.today().year, cache)
    pakai_key = "dengan" if os.environ.get("BLS_API_KEY", "").strip() else "tanpa"
    if cache.get("UNRATE"):
        last = max(cache["UNRATE"])
        print(f"BLS: OK {pakai_key} kunci (LNS14000000 {last} = {cache['UNRATE'][last]}).")
    else:
        print(f"BLS: gagal ({pakai_key} kunci) - lihat pesan di atas.")
        gagal = True
    if gagal:
        sys.exit(1)


if __name__ == "__main__":
    if "--cek-sumber" in sys.argv:
        cek_sumber()
    else:
        main()
