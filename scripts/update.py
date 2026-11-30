"""Tarik kalender ekonomi AS dan perbarui data/events.json.

Sumber: feed publik FairEconomy (ForexFactory) ff_calendar_thisweek.json, yang
memberi jam rilis, previous, dan konsensus minggu berjalan. Feed ini TIDAK memuat angka
aktual, jadi kolom aktual tetap diisi manual.

Sejak 11 Nov 2026 tabel kalender TradingEconomics ada di balik AWS WAF (challenge/CAPTCHA
untuk klien non-browser); sumber itu sengaja dilepas, jangan dicoba ditembus.

Jalan di GitHub Actions tiap 15 menit. Hanya pustaka standar Python.
File JSON hanya ditulis kalau ada angka yang berubah, supaya tidak ada commit kosong.
"""

import datetime as dt
import json
import os
import pathlib
import re
import sys
import urllib.error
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


def main():
    try:
        rows = ff_rows(fetch_json(FEED))
    except urllib.error.HTTPError as e:
        if e.code == 429:
            # Batas laju feed: lewati run ini saja, run 15 menit berikutnya mencoba lagi.
            print("Feed membalas 429 (batas laju) - dilewati, coba lagi run berikutnya.")
            return
        sys.exit(f"Feed gagal: HTTP {e.code}")
    except (urllib.error.URLError, ValueError) as e:
        sys.exit(f"Feed gagal: {e}")
    if not rows:
        sys.exit("Tidak ada baris USD terpantau di feed - format feed mungkin berubah.")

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

    notify_file = os.environ.get("NOTIFY_FILE")
    if notify_file and released:
        pathlib.Path(notify_file).write_text(json.dumps(released, ensure_ascii=False), encoding="utf-8")
        print(f"{len(released)} rilis baru dicatat untuk notifikasi.")

    if not changed:
        print(f"Tidak ada perubahan ({len(rows)} baris dibaca).")
        return

    events.sort(key=lambda ev: (ev["date"], ev["t"] if ev["t"][0].isdigit() else "00.00"))
    doc["updated"] = dt.datetime.now(WIB).isoformat(timespec="minutes")
    DATA.write_text(json.dumps(doc, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print("\n".join(changed))


if __name__ == "__main__":
    main()
