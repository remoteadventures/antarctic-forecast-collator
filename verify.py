"""Verify archived model forecasts against METAR observations.

Pairs every archived forecast (Open-Meteo runs and AMPS runs) with the observation at the same hour and
site, then scores each model by element and lead time. Writes verification/results.json.
Usage: python verify.py
"""
import collections, datetime as dt, glob, gzip, json, math, pathlib, re, urllib.request

HERE = pathlib.Path(__file__).parent
OUT = HERE / "verification"

# Model site -> METAR station it is scored against (same place, or the station on site)
PAIRS = {"NZFX": "NZFX", "NZWD": "NZWD", "MCM": "NZCM", "NZSP": "NZSP"}
LEAD_BINS = [(0, 12), (12, 24), (24, 36), (36, 48), (48, 72), (72, 96), (96, 120)]
LABELS = {"amps": "AMPS", "ecmwf_ifs": "ECMWF IFS 9 km", "ecmwf_aifs025_single": "ECMWF AIFS", "gfs_global": "GFS",
          "icon_global": "ICON", "ukmo_global_deterministic_10km": "UKMO", "gem_global": "GEM",
          "meteofrance_arpege_world": "ARPEGE"}
SM_TO_KM = 1.609
PRECIP_WX = re.compile(r"(^|[\s+-])(SN|SG|RA|DZ|PL|GS|GR|UP|IC)\b")

# Flight-condition thresholds (same as OPS in app/index.html)
RED = dict(vis_m=5000, cloud_ft=1000, wind_kt=40, temp_c=-43)
GREEN = dict(vis_m=9999, cloud_ft=3000, wind_kt=20, temp_c=-35)


# ---------------------------------------------------------------- observations
def load_obs():
    """Hourly observations per station: the METAR/SPECI closest before each hour (within 15 min)."""
    obs = collections.defaultdict(dict)
    for f in sorted(glob.glob(str(HERE / "archive/obs/*/*/metar.jsonl"))):
        for line in open(f):
            if not line.strip():
                continue
            r = json.loads(line)
            t = dt.datetime.fromtimestamp(r["obsTime"], dt.timezone.utc)
            hour = (t + dt.timedelta(minutes=15)).replace(minute=0, second=0, microsecond=0)
            if (hour - t) > dt.timedelta(minutes=15):
                continue
            prev = obs[r["icaoId"]].get(hour)
            if prev is None or r["obsTime"] > prev["_t"]:  # latest report before the hour wins
                obs[r["icaoId"]][hour] = parse_metar(r)
    return obs


def parse_metar(r):
    vis = r.get("visib")
    if isinstance(vis, str):
        vis_km = 10.0 if vis.endswith("+") else float(vis.rstrip("+")) * SM_TO_KM
    else:
        vis_km = None if vis is None else min(float(vis) * SM_TO_KM, 10.0)
    clouds = r.get("clouds") or []
    ceil = [c["base"] for c in clouds if c.get("cover") in ("BKN", "OVC", "OVX", "VV") and c.get("base") is not None]
    lowest = [c["base"] for c in clouds if c.get("cover") in ("FEW", "SCT", "BKN", "OVC", "OVX", "VV") and c.get("base") is not None]
    wx = r.get("wxString") or ""
    return {
        "_t": r["obsTime"], "raw": r.get("rawOb", ""),
        "wspd": r.get("wspd"), "wdir": r["wdir"] if isinstance(r.get("wdir"), (int, float)) else None,
        "wgst": r.get("wgst"), "temp": r.get("temp"),
        "vis_m": None if vis_km is None else min(vis_km, 10.0) * 1000,
        "ceiling_ft": min(ceil) if ceil else None, "has_cloud_report": bool(clouds) or r.get("cover") in ("CLR", "SKC", "CAVOK"),
        "lowest_ft": min(lowest) if lowest else None,
        "precip": bool(PRECIP_WX.search(" " + wx)), "blsn": "BLSN" in wx, "wx": wx,
    }


# ---------------------------------------------------------------- forecasts
PROFILE_LEVELS = [1000, 975, 950, 925, 900, 850, 800, 700, 600, 500]


def es_water(t): return 6.112 * math.exp(17.62 * t / (243.12 + t))
def es_ice(t): return 6.112 * math.exp(22.46 * t / (272.62 + t))


def cloud_base_from_profile(h, i, elev):
    """Same rule as the page: lowest pressure level >=100 m AGL reaching ice saturation (m AGL); None = none."""
    psfc = (h.get("surface_pressure") or [None] * (i + 1))[i]
    pts = []
    for l in PROFILE_LEVELS:
        t, td, z = (h.get(f"{k}_{l}hPa", [None] * (i + 1))[i] for k in ("temperature", "dew_point", "geopotential_height"))
        if None in (t, td, z) or (psfc is not None and l >= psfc):
            continue
        if z - elev >= 100:
            pts.append((z - elev, es_water(td) / es_ice(t)))
    if len(pts) < 2:
        return "n/a"
    pts.sort()
    if pts[0][1] >= 1.0:
        return pts[0][0]
    for (z0, r0), (z1, r1) in zip(pts, pts[1:]):
        if r1 >= 1.0:
            return z0 + (1.0 - r0) / (r1 - r0) * (z1 - z0)
    return None


def site_elevations():
    """Ground height used by the page (Open-Meteo's DEM), fetched once and cached."""
    cache = OUT / "elevations.json"
    if cache.exists():
        return json.loads(cache.read_text())
    locs = {l["id"]: l for l in json.loads((HERE / "app/locations.json").read_text()) if l["id"] in PAIRS}
    url = ("https://api.open-meteo.com/v1/elevation?latitude=" + ",".join(str(l["lat"]) for l in locs.values())
           + "&longitude=" + ",".join(str(l["lon"]) for l in locs.values()))
    elev = dict(zip(locs, json.load(urllib.request.urlopen(url, timeout=30))["elevation"]))
    OUT.mkdir(exist_ok=True)
    cache.write_text(json.dumps(elev))
    return elev


def load_forecasts(elev):
    """Yield (model, site, run, valid, fields) for every archived forecast hour at a verified site."""
    files = sorted(glob.glob(str(HERE / "archive/openmeteo/*/*/*.json.gz")))
    ifs025 = {}  # ECMWF IFS 9 km has no pressure levels: take its soundings from the 0.25° run
    for f in files:
        if "/ecmwf_ifs025_" in f:
            d = json.load(gzip.open(f))
            ifs025[d["run"]] = d
    for f in files:
        d = json.load(gzip.open(f))
        model = d["model"]
        if model == "ecmwf_ifs025":
            continue
        run = dt.datetime.fromisoformat(d["run"])
        for site in PAIRS:
            L = d["locations"].get(site)
            if not L:
                continue
            h = L["hourly"]
            prof = h
            if model == "ecmwf_ifs" and d["run"] in ifs025:
                prof = ifs025[d["run"]]["locations"][site]["hourly"]
            for i, t in enumerate(h["time"]):
                valid = dt.datetime.fromisoformat(t + "+00:00")
                g = lambda k: (h.get(k) or [None] * (i + 1))[i]
                yield model, site, run, valid, {
                    "wspd": g("wind_speed_10m"), "wdir": g("wind_direction_10m"), "wgst": g("wind_gusts_10m"),
                    "temp": g("temperature_2m"), "vis_m": g("visibility"), "precip": g("precipitation"),
                    "cloud_base_m": cloud_base_from_profile(prof, i, elev[site]) if "dew_point_925hPa" in prof else "n/a",
                }
    for f in sorted(glob.glob(str(HERE / "archive/amps/*/*/*.json.gz"))):
        d = json.load(gzip.open(f))
        run = dt.datetime.fromisoformat(d["run"])
        for site in PAIRS:
            L = d["locations"].get(site)
            if not L:
                continue
            for r in L["hourly"]:
                valid = dt.datetime.fromisoformat(r["time"] + "+00:00")
                cb = r.get("cloud_base")
                yield "amps", site, run, valid, {
                    "wspd": r.get("wind_speed_10m"), "wdir": r.get("wind_direction_10m"), "wgst": None,
                    "temp": r.get("temperature_2m"), "vis_m": r.get("visibility_snow"), "precip": r.get("precipitation"),
                    "cloud_base_m": cb,  # already above ground (values at the South Pole go well below its 2836 m elevation)
                    "domain": r.get("domain", L.get("domain")),
                }


# ---------------------------------------------------------------- derived categories
def blsn_risk(wind_kt, gust_kt, t):
    """The page's blowing-snow rule (Li & Pomeroy 1997 threshold); returns 0-3. Keep in step with app/index.html."""
    if wind_kt is None or t is None:
        return None
    if t > 0:
        return 0
    ut = 9.43 + 0.18 * t + 0.0033 * t * t
    u, g = wind_kt / 1.94384, None if gust_kt is None else gust_kt / 1.94384
    # "possible" within 0.5 m/s of the threshold, or gusts 1 m/s over it (narrowed from 2 m/s after verification)
    return 3 if u >= ut + 5 else 2 if u >= ut else 1 if (u >= ut - 0.5 or (g is not None and g >= ut + 1)) else 0


def category(vis_m, precip, cloud_ft, wind, gust, temp):
    """Flight category 0 green / 1 yellow / 2 red from whatever elements are present (None = unknown)."""
    cats = []
    if vis_m is not None:
        cats.append(2 if vis_m < RED["vis_m"] else 1 if vis_m < GREEN["vis_m"] else 0)
    if precip is not None:
        cats.append(2 if precip else 0)
    if cloud_ft != "n/a":
        cats.append(0 if cloud_ft is None else 2 if cloud_ft < RED["cloud_ft"] else 1 if cloud_ft < GREEN["cloud_ft"] else 0)
    if wind is not None:
        w = max(wind, gust or 0)
        cats.append(2 if w > RED["wind_kt"] else 1 if w >= GREEN["wind_kt"] else 0)
    if temp is not None:
        cats.append(2 if temp < RED["temp_c"] else 1 if temp < GREEN["temp_c"] else 0)
    return max(cats) if cats else None


# ---------------------------------------------------------------- scoring
def lead_bin(h):
    for lo, hi in LEAD_BINS:
        if lo <= h < hi:
            return f"{lo}-{hi}"
    return None


def ang(a, b):
    return abs((a - b + 180) % 360 - 180)


class Cont:
    """Running stats for a continuous element."""
    def __init__(self): self.n = 0; self.err = 0.0; self.abs = 0.0; self.sq = 0.0
    def add(self, f, o):
        e = f - o; self.n += 1; self.err += e; self.abs += abs(e); self.sq += e * e
    def out(self):
        return None if not self.n else {"n": self.n, "bias": self.err / self.n, "mae": self.abs / self.n, "rmse": (self.sq / self.n) ** 0.5}


class Cat:
    """2x2 contingency table for a yes/no event."""
    def __init__(self): self.a = self.b = self.c = self.d = 0  # hit, false alarm, miss, correct negative
    def add(self, f, o):
        if f and o: self.a += 1
        elif f: self.b += 1
        elif o: self.c += 1
        else: self.d += 1
    def out(self):
        a, b, c, d = self.a, self.b, self.c, self.d
        n = a + b + c + d
        if not n:
            return None
        exp = ((a + c) * (a + b) + (b + d) * (c + d)) / n
        return {"n": n, "obs_events": a + c, "fc_events": a + b, "hits": a, "false_alarms": b, "misses": c,
                "pod": a / (a + c) if a + c else None, "far": b / (a + b) if a + b else None,
                "csi": a / (a + b + c) if a + b + c else None,
                "hss": (a + d - exp) / (n - exp) if n != exp else None,
                "freq_bias": (a + b) / (a + c) if a + c else None}


def main():
    obs = load_obs()
    elev = site_elevations()
    print("ground heights (m):", elev)
    S = collections.defaultdict(lambda: collections.defaultdict(Cont))   # (site, model, lead) -> element -> Cont
    C = collections.defaultdict(lambda: collections.defaultdict(Cat))    # (site, model, lead) -> event -> Cat
    flight = collections.defaultdict(lambda: collections.Counter())      # (site, model) -> (fc cat, obs cat)
    blsn_cal = collections.defaultdict(lambda: [0, 0])                   # (site, wind bin) -> [obs hours, BLSN hours]
    amps_cb_raw = []
    pairs = 0
    for model, site, run, valid, f in load_forecasts(elev):
        o = obs.get(PAIRS[site], {}).get(valid)
        lead = (valid - run).total_seconds() / 3600
        lb = lead_bin(lead)
        if o is None or lb is None or lead < 0:
            continue
        pairs += 1
        for key in ((site, model, lb), ("ALL", model, lb), (site, model, "all"), ("ALL", model, "all")):
            s, c = S[key], C[key]
            if f["wspd"] is not None and o["wspd"] is not None:
                s["wind_kt"].add(f["wspd"], o["wspd"])
                c["wind_ge20"].add(f["wspd"] >= 20, o["wspd"] >= 20)
                c["wind_ge30"].add(f["wspd"] >= 30, o["wspd"] >= 30)
            if (f["wdir"] is not None and o["wdir"] is not None and (o["wspd"] or 0) >= 10 and site != "NZSP"):
                s["wdir_err_deg"].add(ang(f["wdir"], o["wdir"]), 0)  # only the MAE is meaningful: mean absolute angular error (wind >= 10 kt)
            if f["wgst"] is not None and o["wspd"] is not None:
                s["peak_wind_kt"].add(f["wgst"], o["wgst"] or o["wspd"])
            if f["temp"] is not None and o["temp"] is not None:
                s["temp_c"].add(f["temp"], o["temp"])
            if f["vis_m"] is not None and o["vis_m"] is not None:
                c["vis_lt5km"].add(f["vis_m"] < 5000, o["vis_m"] < 5000)
                c["vis_lt9999"].add(f["vis_m"] < 9999, o["vis_m"] < 9999)
            if f["precip"] is not None:
                c["precip"].add(f["precip"] >= 0.05, o["precip"])
            if f["cloud_base_m"] != "n/a" and o["has_cloud_report"]:
                fc_ft = None if f["cloud_base_m"] is None else f["cloud_base_m"] * 3.281
                c["ceiling_lt3000"].add(fc_ft is not None and fc_ft < 3000, o["ceiling_ft"] is not None and o["ceiling_ft"] < 3000)
                c["ceiling_lt1000"].add(fc_ft is not None and fc_ft < 1000, o["ceiling_ft"] is not None and o["ceiling_ft"] < 1000)
            r = blsn_risk(f["wspd"], f["wgst"], f["temp"])
            if r is not None and site != "NZSP":
                c["blsn_likely"].add(r >= 2, o["blsn"])
                c["blsn_possible"].add(r >= 1, o["blsn"])
        if lb in ("0-12", "12-24"):
            cb = f["cloud_base_m"]
            fc_cloud = cb if cb in (None, "n/a") else cb * 3.281   # None = no cloud; "n/a" = no profile
            fc_cat = category(f["vis_m"], None if f["precip"] is None else f["precip"] >= 0.05, fc_cloud,
                              f["wspd"], f["wgst"], f["temp"])
            ob_cat = category(o["vis_m"], o["precip"], o["ceiling_ft"] if o["has_cloud_report"] else "n/a",
                              o["wspd"], o["wgst"], o["temp"])
            if fc_cat is not None and ob_cat is not None:
                flight[(site, model)][(fc_cat, ob_cat)] += 1
                flight[("ALL", model)][(fc_cat, ob_cat)] += 1
        if model == "amps" and site == "NZSP" and f["cloud_base_m"] is not None:
            amps_cb_raw.append(f["cloud_base_m"])

    # Observed blowing-snow frequency by observed wind (calibrates the rule)
    for st, hours in obs.items():
        for o in hours.values():
            if o["wspd"] is None or st == "NZSP":
                continue
            b = min(int(o["wspd"] // 5) * 5, 45)
            blsn_cal[(st, b)][0] += 1
            blsn_cal[(st, b)][1] += o["blsn"]
            blsn_cal[("ALL", b)][0] += 1
            blsn_cal[("ALL", b)][1] += o["blsn"]

    res = {
        "generated": dt.datetime.now(dt.timezone.utc).isoformat(), "pairs": pairs,
        "period": [min(min(h) for h in obs.values()).isoformat(), max(max(h) for h in obs.values()).isoformat()],
        "obs_hours": {k: len(v) for k, v in obs.items()},
        "obs_event_hours": {k: {"blsn": sum(o["blsn"] for o in v.values()), "precip": sum(o["precip"] for o in v.values()),
                                "vis_lt5km": sum((o["vis_m"] or 1e9) < 5000 for o in v.values()),
                                "ceiling_lt1000": sum((o["ceiling_ft"] or 1e9) < 1000 for o in v.values()),
                                "wind_ge20": sum((o["wspd"] or 0) >= 20 for o in v.values())} for k, v in obs.items()},
        "continuous": {f"{s}|{m}|{l}": {e: v.out() for e, v in d.items()} for (s, m, l), d in S.items()},
        "categorical": {f"{s}|{m}|{l}": {e: v.out() for e, v in d.items()} for (s, m, l), d in C.items()},
        "flight_cat": {f"{s}|{m}": {f"{a}{b}": n for (a, b), n in c.items()} for (s, m), c in flight.items()},
        "blsn_by_wind": {f"{s}|{b}": v for (s, b), v in sorted(blsn_cal.items())},
        "amps_nzsp_cloud_base_raw_min_m": min(amps_cb_raw) if amps_cb_raw else None,
        "labels": LABELS,
    }
    OUT.mkdir(exist_ok=True)
    (OUT / "results.json").write_text(json.dumps(res, indent=1, default=str))
    export_tables(res)
    print(f"{pairs} forecast-observation pairs; wrote {OUT / 'results.json'} and the report tables")


# ---------------------------------------------------------------- report tables
SITE_NAMES = {"ALL": "All four sites", "NZFX": "Phoenix (NZFX)", "NZWD": "Williams Field (NZWD)",
              "MCM": "McMurdo (NZCM)", "NZSP": "South Pole (NZSP)"}
SCORED_LEADS = ["0-12", "12-24", "24-36", "36-48"]  # every model reaches 48 h; the Open-Meteo archive stops there


def export_tables(res):
    """Write the tables the verification report reads, each as {rows, meta} with this script attached."""
    code = pathlib.Path(__file__).read_text()
    meta = [{"label": "verify.py", "value": code, "type": "code", "lang": "python"},
            {"label": "Input", "value": "archive/ in github.com/remoteadventures/antarctic-forecast-collator "
                                        f"(METARs and model runs, {res['period'][0][:10]} to {res['period'][1][:10]})"},
            {"label": "Generated", "value": res["generated"][:16] + "Z"}]
    sites = list(SITE_NAMES)

    def pooled(kind, site, model, key, bins):
        """Combine lead bins: weighted means for continuous scores, summed tables for events."""
        parts = [res[kind].get(f"{site}|{model}|{b}", {}).get(key) for b in bins]
        parts = [p for p in parts if p]
        if not parts:
            return None
        if kind == "continuous":
            n = sum(p["n"] for p in parts)
            return {"n": n, **{k: sum(p[k] * p["n"] for p in parts) / n for k in ("bias", "mae")},
                    "rmse": (sum(p["rmse"] ** 2 * p["n"] for p in parts) / n) ** 0.5}
        a = sum(p["hits"] for p in parts); b = sum(p["false_alarms"] for p in parts); c = sum(p["misses"] for p in parts)
        n = sum(p["n"] for p in parts); d = n - a - b - c
        exp = ((a + c) * (a + b) + (b + d) * (c + d)) / n
        return {"n": n, "obs_events": a + c, "fc_events": a + b, "hits": a, "false_alarms": b, "misses": c,
                "pod": a / (a + c) if a + c else None, "far": b / (a + b) if a + b else None,
                "csi": a / (a + b + c) if a + b + c else None,
                "hss": (a + d - exp) / (n - exp) if n != exp else None, "freq_bias": (a + b) / (a + c) if a + c else None}

    def r3(x):
        return None if x is None else round(x, 3)

    cont = []
    for site in sites:
        for m in LABELS:
            for el in ("wind_kt", "temp_c", "wdir_err_deg", "peak_wind_kt"):
                for lead, bins in [(b, [b]) for b in SCORED_LEADS] + [("0-48", SCORED_LEADS)]:
                    v = pooled("continuous", site, m, el, bins)
                    if v and v["n"] >= 30:
                        cont.append({"site": site, "site_name": SITE_NAMES[site], "model": m, "model_name": LABELS[m],
                                     "element": el, "lead": lead, "n": v["n"], "bias": r3(v["bias"]),
                                     "mae": r3(v["mae"]), "rmse": r3(v["rmse"])})
    events = []
    for site in sites:
        for m in LABELS:
            for ev in ("wind_ge20", "vis_lt5km", "precip", "ceiling_lt3000", "ceiling_lt1000", "blsn_likely", "blsn_possible"):
                v = pooled("categorical", site, m, ev, SCORED_LEADS)
                if v and v["obs_events"] >= 10:
                    events.append({"site": site, "site_name": SITE_NAMES[site], "model": m, "model_name": LABELS[m],
                                   "event": ev, **{k: r3(x) if isinstance(x, float) else x for k, x in v.items()}})
    flight = []
    for key, c in res["flight_cat"].items():
        site, m = key.split("|")
        n = sum(c.values())
        red = sum(v for k, v in c.items() if k[1] == "2")
        flight.append({"site": site, "site_name": SITE_NAMES.get(site, site), "model": m, "model_name": LABELS[m], "n": n,
                       "accuracy": r3(sum(v for k, v in c.items() if k[0] == k[1]) / n),
                       "obs_red_hours": red, "red_forecast_red": r3(c.get("22", 0) / red) if red else None,
                       "red_forecast_not_green": r3((c.get("22", 0) + c.get("12", 0)) / red) if red else None,
                       **{f"obs_{x}": r3(sum(v for k, v in c.items() if k[1] == d) / n) for d, x in zip("012", ("green", "yellow", "red"))},
                       **{f"fc_{x}": r3(sum(v for k, v in c.items() if k[0] == d) / n) for d, x in zip("012", ("green", "yellow", "red"))}})
    blsn = []
    for key, (hours, hits) in res["blsn_by_wind"].items():
        st, b = key.split("|")
        if st in ("NZCM", "NZFX") and hours:
            blsn.append({"station": st, "wind_from_kt": int(b), "wind_bin": f"{b}–{int(b) + 4} kt", "hours": hours,
                         "blsn_hours": hits, "blsn_share": r3(hits / hours)})
    blsn.sort(key=lambda r: (r["station"], r["wind_from_kt"]))
    obs = [{"station": k, "hours": v, **res["obs_event_hours"][k]} for k, v in sorted(res["obs_hours"].items())]
    summary = [{"period_start": res["period"][0][:10], "period_end": res["period"][1][:10], "pairs": res["pairs"],
                "obs_hours": sum(res["obs_hours"].values())}]
    for name, rows in [("continuous", cont), ("events", events), ("flight", flight), ("blsn_wind", blsn),
                       ("observations", obs), ("summary", summary)]:
        (OUT / f"{name}.json").write_text(json.dumps({"rows": rows, "meta": meta}, separators=(",", ":")))


if __name__ == "__main__":
    main()
