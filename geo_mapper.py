"""
geo_mapper.py - Offline Uzbekistan & Global Geographic Resolver for AutoBI Studio
Maps EN/RU/UZ region/city/country names (and explicit lat/lon columns) into
structured interactive Map payloads and Power BI .pbip dataCategory metadata
with zero external API keys.
"""

import re
from typing import Any, Dict, List, Optional, Tuple
import pandas as pd


# Canonical Uzbekistan 14 regions & major cities: (canonical_name, lat, lon, aliases)
UZBEKISTAN_GEO: List[Tuple[str, float, float, List[str]]] = [
    ("Tashkent", 41.2995, 69.2401, ["tashkent", "toshkent", "ташкент", "тошкент", "tashkent city", "toshkent shahri", "tashkent central", "tashkent region", "toshkent viloyati"]),
    ("Samarkand", 39.6542, 66.9597, ["samarkand", "samarqand", "самарканд", "самарқанд", "samarkand hub", "samarqand viloyati"]),
    ("Bukhara", 39.7747, 64.4286, ["bukhara", "buxoro", "бухара", "бухоро", "bukhara west", "buxoro viloyati"]),
    ("Fergana", 40.3842, 71.7843, ["fergana", "fargona", "farg'ona", "фергана", "фарғона", "fergana valley", "fargona viloyati"]),
    ("Andijan", 40.7821, 72.3442, ["andijan", "andijon", "андижан", "андижон", "andijon viloyati"]),
    ("Namangan", 41.0011, 71.6726, ["namangan", "наманган", "namangan viloyati"]),
    ("Khorezm", 41.5500, 60.6333, ["khorezm", "xorazm", "urgench", "urganch", "хорезм", "хоразм", "ургенч", "урганч", "xorazm viloyati"]),
    ("Navoi", 40.0844, 65.3792, ["navoi", "navoiy", "навои", "навоий", "navoiy viloyati"]),
    ("Kashkadarya", 38.8606, 65.7891, ["kashkadarya", "qashqadaryo", "karshi", "qarshi", "кашкадарья", "қашқадарё", "карши", "қарши"]),
    ("Surkhandarya", 37.2242, 67.2783, ["surkhandarya", "surxondaryo", "termez", "termiz", "сурхандарья", "сурхондарё", "термез", "термиз"]),
    ("Jizzakh", 40.1158, 67.8422, ["jizzakh", "jizzax", "джизак", "жиззах", "jizzax viloyati"]),
    ("Syrdarya", 40.4897, 68.7842, ["syrdarya", "sirdaryo", "gulistan", "guliston", "сырдарья", "сирдарё", "гулистан", "гулистон"]),
    ("Karakalpakstan", 42.4531, 59.6103, ["karakalpakstan", "qoraqalpogiston", "qoraqalpog'iston", "nukus", "каракалпакстан", "қорақалпоғистон", "нукус"]),
]

WORLD_GEO: List[Tuple[str, float, float, List[str]]] = [
    ("Uzbekistan", 41.3775, 64.5853, ["uzbekistan", "o'zbekiston", "ozbekiston", "узбекистан", "ўзбекистон", "uz"]),
    ("Kazakhstan", 48.0196, 66.9237, ["kazakhstan", "qozogiston", "казахстан", "almaty", "алматы", "astana", "астана", "kz"]),
    ("Kyrgyzstan", 41.2044, 74.7661, ["kyrgyzstan", "qirgiziston", "кыргызстан", "bishkek", "бишкек", "kg"]),
    ("Tajikistan", 38.8610, 71.2761, ["tajikistan", "tojikiston", "таджикистан", "dushanbe", "душанбе", "tj"]),
    ("Russia", 61.5240, 105.3188, ["russia", "rossiya", "россия", "moscow", "москва", "ru"]),
    ("Turkey", 38.9637, 35.2433, ["turkey", "turkiya", "турция", "istanbul", "стамбул", "tr"]),
    ("UAE", 23.4241, 53.8478, ["uae", "dubai", "дубай", "baa", "оаэ", "united arab emirates"]),
    ("China", 35.8617, 104.1954, ["china", "xitoy", "китай", "beijing", "shanghai", "cn"]),
    ("United States", 37.0902, -95.7129, ["usa", "us", "united states", "aqsh", "сша", "new york", "california", "west coast hub", "east coast hub"]),
    ("United Kingdom", 55.3781, -3.4360, ["uk", "united kingdom", "great britain", "великобритания", "london", "лондон", "gb"]),
    ("Germany", 51.1657, 10.4515, ["germany", "germaniya", "германия", "berlin", "de"]),
    ("France", 46.2276, 2.2137, ["france", "fransiya", "франция", "paris", "fr"]),
    ("Poland", 51.9194, 19.1451, ["poland", "polsha", "польша", "warsaw", "pl"]),
    ("South Korea", 35.9078, 127.7669, ["south korea", "korea", "koreya", "корея", "seoul", "сеул", "kr"]),
    ("Japan", 36.2048, 138.2529, ["japan", "yaponiya", "япония", "tokyo", "jp"]),
    ("India", 20.5937, 78.9629, ["india", "hindiston", "индия", "in"]),
    ("Brazil", -14.2350, -51.9253, ["brazil", "braziliya", "бразилия", "br"]),
    ("Canada", 56.1304, -106.3468, ["canada", "kanada", "канада", "ca"]),
    ("Australia", -25.2744, 133.7751, ["australia", "avstraliya", "австралия", "au"]),
    ("Singapore", 1.3521, 103.8198, ["singapore", "singapur", "сингапур", "sg"]),
]


def _norm_geo_token(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    s = s.replace("‘", "'").replace("’", "'").replace("`", "'")
    s = re.sub(r"\s+", " ", s)
    return s


# Fast alias lookup tables
_UZ_LOOKUP: Dict[str, Tuple[str, float, float]] = {}
for cname, lat, lon, aliases in UZBEKISTAN_GEO:
    for a in aliases:
        _UZ_LOOKUP[_norm_geo_token(a)] = (cname, lat, lon)

_WORLD_LOOKUP: Dict[str, Tuple[str, float, float]] = {}
for cname, lat, lon, aliases in WORLD_GEO:
    for a in aliases:
        _WORLD_LOOKUP[_norm_geo_token(a)] = (cname, lat, lon)


def resolve_geo_location(raw_val: Any) -> Optional[Tuple[str, float, float, str]]:
    """Resolve a location string to (canonical_name, lat, lon, scope) using exact or substring matching."""
    tok = _norm_geo_token(raw_val)
    if not tok or len(tok) < 2:
        return None
    if tok in _UZ_LOOKUP:
        name, lat, lon = _UZ_LOOKUP[tok]
        return name, lat, lon, "uzbekistan"
    if tok in _WORLD_LOOKUP:
        name, lat, lon = _WORLD_LOOKUP[tok]
        return name, lat, lon, "world"
    # Substring fallback for composite labels like "Tashkent Branch #2" or "Samarkand Oblast"
    for alias, (name, lat, lon) in _UZ_LOOKUP.items():
        if len(alias) >= 4 and alias in tok:
            return name, lat, lon, "uzbekistan"
    for alias, (name, lat, lon) in _WORLD_LOOKUP.items():
        if len(alias) >= 4 and alias in tok:
            return name, lat, lon, "world"
    return None


def get_pbip_data_category(col_name: str, series: Optional[pd.Series] = None) -> Optional[str]:
    """Return Microsoft Power BI TMSL dataCategory for geographic columns."""
    cl = str(col_name or "").strip().lower()
    if cl in ("lat", "latitude") or cl.endswith("_lat") or cl.endswith("_latitude"):
        return "Latitude"
    if cl in ("lon", "lng", "long", "longitude") or cl.endswith("_lon") or cl.endswith("_lng") or cl.endswith("_longitude"):
        return "Longitude"
    if any(k in cl for k in ["country", "davlat", "страна"]):
        return "Country"
    if any(k in cl for k in ["city", "shahar", "город"]):
        return "City"
    if any(k in cl for k in ["region", "viloyat", "oblast", "state", "province", "область", "hub", "branch", "filial"]):
        if series is not None and len(series.dropna()) > 0:
            matched = sum(1 for v in series.dropna().head(40) if resolve_geo_location(v) is not None)
            if matched > 0:
                return "StateOrProvince"
        elif any(k in cl for k in ["viloyat", "oblast", "state", "province", "область"]):
            return "StateOrProvince"
    return None


def detect_geo_profile(df: pd.DataFrame, display_labels: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Inspect cleaned DataFrame to determine whether a Geo Map chart applies and which columns carry locations."""
    display_labels = display_labels or {}
    cols = [str(c) for c in df.columns if not str(c).startswith("_temp_")]

    lat_col = next((c for c in cols if get_pbip_data_category(c) == "Latitude" and pd.api.types.is_numeric_dtype(df[c])), None)
    lon_col = next((c for c in cols if get_pbip_data_category(c) == "Longitude" and pd.api.types.is_numeric_dtype(df[c])), None)

    geo_columns: List[Dict[str, Any]] = []
    uz_hits_total = 0
    world_hits_total = 0

    for c in cols:
        if pd.api.types.is_numeric_dtype(df[c]) or pd.api.types.is_datetime64_any_dtype(df[c]):
            continue
        non_null = df[c].dropna().astype(str).str.strip()
        non_null = non_null[non_null != ""]
        if len(non_null) == 0:
            continue
        sample = non_null.head(80)
        uz_m = 0
        world_m = 0
        for val in sample:
            res = resolve_geo_location(val)
            if res:
                if res[3] == "uzbekistan":
                    uz_m += 1
                else:
                    world_m += 1
        total_m = uz_m + world_m
        ratio = total_m / max(len(sample), 1)
        if total_m >= 1 and ratio >= 0.4:
            cat = get_pbip_data_category(c, df[c]) or ("StateOrProvince" if uz_m >= world_m else "Country")
            geo_columns.append({
                "key": c,
                "label": display_labels.get(c, c.replace("_", " ").title()),
                "data_category": cat,
                "match_ratio": round(ratio * 100.0, 1),
                "scope": "uzbekistan" if uz_m >= world_m else "world",
            })
            uz_hits_total += uz_m
            world_hits_total += world_m

    geo_columns.sort(key=lambda g: g["match_ratio"], reverse=True)

    has_latlon = bool(lat_col and lon_col)
    has_geo = bool(geo_columns or has_latlon)
    if geo_columns:
        scope = geo_columns[0]["scope"]
    elif has_latlon:
        # Check if coordinates fall inside Uzbekistan bounding box
        med_lat = float(df[lat_col].dropna().median()) if df[lat_col].notna().any() else 0.0
        med_lon = float(df[lon_col].dropna().median()) if df[lon_col].notna().any() else 0.0
        scope = "uzbekistan" if (36.5 <= med_lat <= 46.0 and 55.5 <= med_lon <= 73.5) else "world"
    else:
        scope = None

    return {
        "has_geo": has_geo,
        "scope": scope,
        "default_scope": scope,
        "primary_geo_col": geo_columns[0]["key"] if geo_columns else (lat_col if has_latlon else None),
        "geo_columns": geo_columns,
        "lat_col": lat_col,
        "lon_col": lon_col,
    }


def build_geo_map_payload(
    df: pd.DataFrame,
    geo_col: Optional[str] = None,
    metric_col: str = "__count__",
    agg: str = "sum",
    display_labels: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Build structured Geo Map payload (points + coordinates + shares) for Studio & HTML preview."""
    display_labels = display_labels or {}
    profile = detect_geo_profile(df, display_labels)
    if not profile["has_geo"]:
        raise ValueError("No geographic columns (region, city, country, or lat/lon) detected in this dataset.")

    target_geo = geo_col if (geo_col and geo_col in df.columns) else profile["primary_geo_col"]
    lat_col = profile["lat_col"]
    lon_col = profile["lon_col"]

    use_count = metric_col == "__count__" or agg == "count" or (metric_col not in df.columns) or (not pd.api.types.is_numeric_dtype(df[metric_col]))
    metric_label = "Records" if use_count else display_labels.get(metric_col, metric_col.replace("_", " ").title())
    geo_label = display_labels.get(target_geo, str(target_geo).replace("_", " ").title()) if target_geo else "Location"

    buckets: Dict[str, Dict[str, Any]] = {}
    unmatched = 0
    scope_counts = {"uzbekistan": 0, "world": 0}

    for _, row in df.iterrows():
        val = 1.0 if use_count else row[metric_col]
        if pd.isna(val):
            continue
        fval = float(val)

        if target_geo and target_geo != lat_col:
            resolved = resolve_geo_location(row[target_geo])
            if not resolved:
                unmatched += 1
                continue
            cname, rlat, rlon, rscope = resolved
            scope_counts[rscope] += 1
        elif lat_col and lon_col and pd.notna(row[lat_col]) and pd.notna(row[lon_col]):
            rlat, rlon = float(row[lat_col]), float(row[lon_col])
            cname = f"{rlat:.2f}, {rlon:.2f}"
            rscope = "uzbekistan" if (36.5 <= rlat <= 46.0 and 55.5 <= rlon <= 73.5) else "world"
            scope_counts[rscope] += 1
        else:
            unmatched += 1
            continue

        if cname not in buckets:
            buckets[cname] = {"name": cname, "lat": rlat, "lon": rlon, "values": [], "count": 0}
        buckets[cname]["values"].append(fval)
        buckets[cname]["count"] += 1

    points: List[Dict[str, Any]] = []
    for item in buckets.values():
        vals = item["values"]
        if use_count:
            agg_val = float(item["count"])
        elif agg == "avg":
            agg_val = sum(vals) / len(vals)
        elif agg == "max":
            agg_val = max(vals)
        else:
            agg_val = sum(vals)
        points.append({
            "name": item["name"],
            "lat": round(item["lat"], 4),
            "lon": round(item["lon"], 4),
            "value": round(agg_val, 2),
            "count": item["count"],
        })

    points.sort(key=lambda p: p["value"], reverse=True)
    total_val = sum(abs(p["value"]) for p in points) or 1.0
    for p in points:
        p["share_pct"] = round((abs(p["value"]) / total_val) * 100.0, 1)

    scope = "uzbekistan" if scope_counts["uzbekistan"] >= scope_counts["world"] and scope_counts["uzbekistan"] > 0 else "world"
    agg_prefix = "" if use_count else ({"sum": "Total ", "avg": "Average ", "max": "Max "}.get(agg, ""))

    return {
        "title": f"{agg_prefix}{metric_label} Map by {geo_label}",
        "type": "map",
        "scope": scope,
        "geo_col": target_geo,
        "series_label": metric_label,
        "points": points[:50],
        "data": {p["name"]: p["value"] for p in points[:20]},
        "unmatched_count": unmatched,
    }
