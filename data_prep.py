"""
data_prep.py - Professional Data Preparation, Profiling, Normalization & Multi-Table Engine
Powers the interactive Pre-BI Data Preparation Workbench:
- Column Health Profiler & Data Readiness Score (0-100%)
- Fuzzy & multilingual (EN/RU/UZ) entity cluster detection
- Deterministic transformation recipe execution (nulls, types, text normalization, dedup)
- Reproducible Power Query (M) recipe compiler
- Multi-file Append (union) & Lookup Join helpers
"""

import re
import difflib
from typing import Any, Dict, List, Optional, Tuple
import numpy as np
import pandas as pd

from geo_mapper import resolve_geo_location, detect_geo_profile


_MONTH_MAP_MULTI = {
    "янв": "Jan", "январ": "Jan", "yan": "Jan", "yanvar": "Jan",
    "фев": "Feb", "феврал": "Feb", "fev": "Feb", "fevral": "Feb",
    "мар": "Mar", "март": "Mar", "mart": "Mar",
    "апр": "Apr", "апрел": "Apr", "apr": "Apr", "aprel": "Apr",
    "май": "May", "мая": "May", "may": "May",
    "июн": "Jun", "июнь": "Jun", "июня": "Jun", "iyun": "Jun",
    "июл": "Jul", "июль": "Jul", "июля": "Jul", "iyul": "Jul",
    "авг": "Aug", "август": "Aug", "avg": "Aug", "avgust": "Aug",
    "сен": "Sep", "сент": "Sep", "sent": "Sep", "sentyabr": "Sep",
    "окт": "Oct", "октябр": "Oct", "okt": "Oct", "oktyabr": "Oct",
    "ноя": "Nov", "ноябр": "Nov", "noy": "Nov", "noyabr": "Nov",
    "дек": "Dec", "декабр": "Dec", "dek": "Dec", "dekabr": "Dec",
}


def parse_mixed_dates(series: pd.Series) -> pd.Series:
    """Parse ISO, European DD.MM.YYYY, Excel serial dates (30000-60000), and RU/UZ month strings."""
    if pd.api.types.is_datetime64_any_dtype(series):
        return series

    def _convert_one(val: Any):
        if pd.isna(val):
            return pd.NaT
        if isinstance(val, (int, float, np.integer, np.floating)):
            fv = float(val)
            if 25000 <= fv <= 65000:
                return pd.Timestamp("1899-12-30") + pd.to_timedelta(fv, unit="D")
            return pd.NaT
        s = str(val).strip()
        if not s:
            return pd.NaT
        if re.match(r"^\d{5}(\.\d+)?$", s):
            fv = float(s)
            if 25000 <= fv <= 65000:
                return pd.Timestamp("1899-12-30") + pd.to_timedelta(fv, unit="D")
        low = s.lower()
        for k, eng in _MONTH_MAP_MULTI.items():
            if k in low:
                low = re.sub(rf"{re.escape(k)}[а-яa-z]*", eng, low, flags=re.IGNORECASE)
                break
        try:
            dayfirst = bool(re.match(r"^\d{1,2}\.\d{1,2}\.\d{2,4}", low))
            return pd.to_datetime(low, dayfirst=dayfirst, errors="coerce")
        except Exception:
            return pd.NaT

    return series.map(_convert_one)


def detect_text_clusters(df: pd.DataFrame, display_labels: Optional[Dict[str, str]] = None) -> List[Dict[str, Any]]:
    """Detect inconsistent casing, trailing whitespace, multilingual geo variants, and near-duplicate strings."""
    display_labels = display_labels or {}
    clusters: List[Dict[str, Any]] = []

    for col in df.columns:
        if pd.api.types.is_numeric_dtype(df[col]) or pd.api.types.is_datetime64_any_dtype(df[col]):
            continue
        non_null = df[col].dropna().astype(str)
        if len(non_null) < 2:
            continue
        vc = non_null.value_counts()
        if len(vc) < 2 or len(vc) > 60:
            continue

        # Group by canonical key (geo canonical if resolvable, else folded alphanumeric)
        groups: Dict[str, List[Tuple[str, int]]] = {}
        for raw_val, cnt in vc.items():
            geo_res = resolve_geo_location(raw_val)
            if geo_res:
                canon_key = f"geo::{geo_res[0]}"
            else:
                folded = re.sub(r"[^a-zа-я0-9]+", "", raw_val.strip().lower())
                canon_key = f"txt::{folded}" if folded else f"raw::{raw_val}"
            groups.setdefault(canon_key, []).append((raw_val, int(cnt)))

        # Also merge close ASCII/Latin typos via difflib when ratio >= 0.88
        txt_keys = [k for k in list(groups.keys()) if k.startswith("txt::") and len(k) >= 9]
        merged_away = set()
        for i, k1 in enumerate(txt_keys):
            if k1 in merged_away:
                continue
            s1 = k1[5:]
            for k2 in txt_keys[i + 1:]:
                if k2 in merged_away:
                    continue
                s2 = k2[5:]
                if abs(len(s1) - len(s2)) <= 2 and difflib.SequenceMatcher(None, s1, s2).ratio() >= 0.88:
                    groups[k1].extend(groups[k2])
                    merged_away.add(k2)

        for gkey, members in groups.items():
            if gkey in merged_away or len(members) < 2:
                continue
            members.sort(key=lambda x: x[1], reverse=True)
            if gkey.startswith("geo::"):
                canonical = gkey[5:]
            else:
                canonical = members[0][0].strip()
            variants = [m[0] for m in members if m[0] != canonical]
            if not variants:
                continue
            clusters.append({
                "column": str(col),
                "column_label": display_labels.get(str(col), str(col).replace("_", " ").title()),
                "canonical": canonical,
                "variants": variants[:8],
                "affected_rows": sum(m[1] for m in members if m[0] != canonical),
            })

    return clusters[:15]


def profile_dataframe(
    df: pd.DataFrame,
    display_labels: Optional[Dict[str, str]] = None,
    geo_profile: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build per-column data health metrics, suggested entity merges, and a 0-100 Readiness Score."""
    display_labels = display_labels or {}
    geo_profile = geo_profile if geo_profile is not None else detect_geo_profile(df, display_labels)
    geo_roles = {g["key"]: g["data_category"] for g in (geo_profile.get("geo_columns") or [])}
    if geo_profile.get("lat_col"):
        geo_roles[geo_profile["lat_col"]] = "Latitude"
    if geo_profile.get("lon_col"):
        geo_roles[geo_profile["lon_col"]] = "Longitude"

    total_rows = len(df)
    cols = [str(c) for c in df.columns if not str(c).startswith("_temp_")]
    total_cells = max(total_rows * max(len(cols), 1), 1)
    null_cells = int(df[cols].isna().sum().sum()) if cols else 0
    completeness_pct = ((total_cells - null_cells) / total_cells) * 100.0

    exact_dups = int(df.duplicated().sum()) if total_rows > 0 else 0
    dup_pct = (exact_dups / max(total_rows, 1)) * 100.0

    suggested_merges = detect_text_clusters(df, display_labels)
    dirty_variant_penalty = min(15.0, len(suggested_merges) * 3.5)
    dup_penalty = min(20.0, dup_pct * 0.8)
    readiness_score = round(max(10.0, min(100.0, completeness_pct - dup_penalty - dirty_variant_penalty)), 1)

    col_profiles: List[Dict[str, Any]] = []
    for c in cols:
        s = df[c]
        null_cnt = int(s.isna().sum())
        null_pct = round((null_cnt / max(total_rows, 1)) * 100.0, 1)
        uniq_cnt = int(s.nunique(dropna=True))

        if pd.api.types.is_datetime64_any_dtype(s):
            logical_type = "date"
        elif pd.api.types.is_integer_dtype(s):
            logical_type = "integer"
        elif pd.api.types.is_numeric_dtype(s):
            logical_type = "number"
        else:
            logical_type = "text"

        outlier_cnt = 0
        min_v = None
        max_v = None
        if logical_type in ("number", "integer") and total_rows >= 5:
            clean_s = s.dropna()
            if len(clean_s) >= 5:
                mean_v = float(clean_s.mean())
                std_v = float(clean_s.std())
                if std_v > 0:
                    outlier_cnt = int(((clean_s - mean_v).abs() / std_v > 3.0).sum())
                min_v = round(float(clean_s.min()), 2)
                max_v = round(float(clean_s.max()), 2)
        elif logical_type == "date" and s.notna().any():
            min_v = s.dropna().min().strftime("%Y-%m-%d")
            max_v = s.dropna().max().strftime("%Y-%m-%d")

        samples = [str(v)[:36] for v in s.dropna().unique()[:3]]
        col_profiles.append({
            "key": c,
            "label": display_labels.get(c, c.replace("_", " ").title()),
            "dtype": logical_type,
            "null_count": null_cnt,
            "null_pct": null_pct,
            "unique_count": uniq_cnt,
            "outlier_count": outlier_cnt,
            "min": min_v,
            "max": max_v,
            "samples": samples,
            "geo_role": geo_roles.get(c),
        })

    return {
        "readiness_score": readiness_score,
        "row_count": total_rows,
        "column_count": len(cols),
        "completeness_pct": round(completeness_pct, 1),
        "exact_duplicate_rows": exact_dups,
        "duplicate_row_count": exact_dups,
        "columns": col_profiles,
        "suggested_merges": suggested_merges,
        "geo_profile": geo_profile,
    }


def apply_prep_recipe(
    df: pd.DataFrame,
    recipe: Optional[Dict[str, Any]],
    display_labels: Optional[Dict[str, str]] = None,
) -> Tuple[pd.DataFrame, Dict[str, str], Dict[str, Any]]:
    """Apply an ordered analyst-configured cleaning & normalization recipe deterministically."""
    work = df.copy()
    labels = dict(display_labels or {})
    recipe = recipe or {}
    applied_steps: List[str] = []

    # 1. Drop Columns
    drop_cols = [c for c in (recipe.get("drop_columns") or []) if c in work.columns]
    if drop_cols and len(drop_cols) < len(work.columns):
        work = work.drop(columns=drop_cols)
        for c in drop_cols:
            labels.pop(c, None)
        applied_steps.append(f"Dropped {len(drop_cols)} column(s): {', '.join(drop_cols)}")

    # 2. Rename display labels (safe without breaking internal DAX names if desired, or update display_labels)
    renames = recipe.get("rename_columns") or {}
    if isinstance(renames, dict):
        renamed_cnt = 0
        for col, new_lbl in renames.items():
            clean_lbl = str(new_lbl or "").strip()
            if col in work.columns and clean_lbl:
                labels[col] = clean_lbl
                renamed_cnt += 1
        if renamed_cnt:
            applied_steps.append(f"Renamed {renamed_cnt} column display header(s)")

    # 3. Explicit Type Casts
    type_casts = recipe.get("type_casts") or {}
    if isinstance(type_casts, dict):
        for col, target_type in type_casts.items():
            if col not in work.columns:
                continue
            tt = str(target_type).lower().strip()
            if tt == "number":
                if work[col].dtype == object:
                    cleaned = work[col].astype(str).str.replace(r"[^\d,.\-]", "", regex=True).str.replace(",", ".", regex=False)
                    work[col] = pd.to_numeric(cleaned, errors="coerce")
                else:
                    work[col] = pd.to_numeric(work[col], errors="coerce")
                applied_steps.append(f"Cast '{col}' to decimal number")
            elif tt == "integer":
                work[col] = pd.to_numeric(work[col], errors="coerce").round(0).astype("Int64")
                applied_steps.append(f"Cast '{col}' to integer")
            elif tt == "date":
                work[col] = parse_mixed_dates(work[col])
                applied_steps.append(f"Cast '{col}' to standardized date")
            elif tt == "text":
                work[col] = work[col].apply(lambda v: str(v).strip() if pd.notna(v) else np.nan)
                applied_steps.append(f"Cast '{col}' to text")

    # 4. Null Imputation Strategies
    null_strats = recipe.get("null_strategies") or {}
    if isinstance(null_strats, dict):
        for col, strat in null_strats.items():
            if col not in work.columns:
                continue
            st = str(strat).lower().strip()
            if st == "drop_rows":
                before = len(work)
                work = work[work[col].notna()].reset_index(drop=True)
                if len(work) != before:
                    applied_steps.append(f"Dropped {before - len(work)} row(s) with null '{col}'")
            elif st == "fill_zero":
                work[col] = pd.to_numeric(work[col], errors="coerce").fillna(0)
                applied_steps.append(f"Filled nulls in '{col}' with 0")
            elif st == "fill_mean" and pd.api.types.is_numeric_dtype(work[col]):
                mean_v = float(work[col].mean()) if work[col].notna().any() else 0.0
                work[col] = work[col].fillna(round(mean_v, 2))
                applied_steps.append(f"Filled nulls in '{col}' with mean ({mean_v:,.2f})")
            elif st == "fill_median" and pd.api.types.is_numeric_dtype(work[col]):
                med_v = float(work[col].median()) if work[col].notna().any() else 0.0
                work[col] = work[col].fillna(round(med_v, 2))
                applied_steps.append(f"Filled nulls in '{col}' with median ({med_v:,.2f})")
            elif st == "ffill":
                work[col] = work[col].ffill()
                applied_steps.append(f"Forward-filled nulls in '{col}'")
            elif st == "fill_unknown":
                work[col] = work[col].fillna("Unknown")
                applied_steps.append(f"Filled nulls in '{col}' with 'Unknown'")

    # 5. Text Normalization & Entity Canonical Merges
    text_norm = recipe.get("text_normalize") or {}
    if isinstance(text_norm, dict):
        for col, cfg in text_norm.items():
            if col not in work.columns or not isinstance(cfg, dict):
                continue
            if cfg.get("trim"):
                work[col] = work[col].apply(lambda v: re.sub(r"\s+", " ", str(v).strip()) if pd.notna(v) else v)
            case_mode = str(cfg.get("case") or "none").lower()
            if case_mode == "title":
                work[col] = work[col].apply(lambda v: str(v).title() if pd.notna(v) else v)
            elif case_mode == "upper":
                work[col] = work[col].apply(lambda v: str(v).upper() if pd.notna(v) else v)
            elif case_mode == "lower":
                work[col] = work[col].apply(lambda v: str(v).lower() if pd.notna(v) else v)
            merges = cfg.get("merges") or {}
            if isinstance(merges, dict) and merges:
                work[col] = work[col].replace(merges)
                applied_steps.append(f"Standardized {len(merges)} text variant(s) in '{col}'")

    # 5b. Top-level value_merges (UI / API shorthand)
    top_merges = recipe.get("value_merges") or {}
    if isinstance(top_merges, dict):
        for col, mdict in top_merges.items():
            if col in work.columns and isinstance(mdict, dict) and mdict:
                work[col] = work[col].replace(mdict)
                applied_steps.append(f"Unified {len(mdict)} entity variant(s) in '{col}'")

    # 6. Deduplication
    dedup = recipe.get("deduplicate") or recipe.get("dedup") or {}
    if isinstance(dedup, dict):
        dmode = str(dedup.get("mode") or "none").lower()
        keep_opt = "last" if str(dedup.get("keep") or "first").lower() == "last" else "first"
        before_d = len(work)
        if dmode == "exact_rows":
            work = work.drop_duplicates(keep=keep_opt).reset_index(drop=True)
            if len(work) < before_d:
                applied_steps.append(f"Removed {before_d - len(work)} exact duplicate row(s)")
        elif dmode == "by_key":
            keys_list = dedup.get("keys") if isinstance(dedup.get("keys"), list) else []
            kcol = str(dedup.get("key_col") or (keys_list[0] if keys_list else "")).strip()
            if kcol in work.columns:
                work = work.drop_duplicates(subset=[kcol], keep=keep_opt).reset_index(drop=True)
                if len(work) < before_d:
                    applied_steps.append(f"Deduplicated {before_d - len(work)} row(s) by '{kcol}' (keep {keep_opt})")

    return work, labels, {"steps": applied_steps, "step_count": len(applied_steps)}


def compile_recipe_to_m_steps(recipe: Optional[Dict[str, Any]], prev_step: str = '#"Changed Type"') -> Tuple[str, str]:
    """Compile an analyst Prep Recipe into valid executable Power Query (M) transformation steps."""
    if not recipe or not isinstance(recipe, dict):
        return "", prev_step

    lines: List[str] = []
    cur = prev_step
    step_idx = 1

    drop_cols = [str(c) for c in (recipe.get("drop_columns") or []) if str(c).strip()]
    if drop_cols:
        nxt = f'#"Prep Step {step_idx} Drop Columns"'
        cols_m = ", ".join(f'"{c}"' for c in drop_cols)
        lines.append(f"    {nxt} = Table.RemoveColumns({cur}, {{{cols_m}}}),")
        cur = nxt
        step_idx += 1

    null_strats = recipe.get("null_strategies") or {}
    ffill_cols = [c for c, s in null_strats.items() if str(s).lower() == "ffill"]
    if ffill_cols:
        nxt = f'#"Prep Step {step_idx} Fill Down"'
        cols_m = ", ".join(f'"{c}"' for c in ffill_cols)
        lines.append(f"    {nxt} = Table.FillDown({cur}, {{{cols_m}}}),")
        cur = nxt
        step_idx += 1

    for col, strat in null_strats.items():
        st = str(strat).lower()
        if st == "fill_zero":
            nxt = f'#"Prep Step {step_idx} Fill Zero"'
            lines.append(f'    {nxt} = Table.ReplaceValue({cur}, null, 0, Replacer.ReplaceValue, {{"{col}"}}),')
            cur = nxt
            step_idx += 1
        elif st == "fill_unknown":
            nxt = f'#"Prep Step {step_idx} Fill Unknown"'
            lines.append(f'    {nxt} = Table.ReplaceValue({cur}, null, "Unknown", Replacer.ReplaceValue, {{"{col}"}}),')
            cur = nxt
            step_idx += 1
        elif st == "drop_rows":
            nxt = f'#"Prep Step {step_idx} Filter NonNull"'
            lines.append(f'    {nxt} = Table.SelectRows({cur}, each Record.Field(_, "{col}") <> null),')
            cur = nxt
            step_idx += 1

    text_norm = recipe.get("text_normalize") or {}
    for col, cfg in text_norm.items():
        if not isinstance(cfg, dict):
            continue
        if cfg.get("trim"):
            nxt = f'#"Prep Step {step_idx} Trim"'
            lines.append(f'    {nxt} = Table.TransformColumns({cur}, {{"{col}", Text.Trim, type text}}),')
            cur = nxt
            step_idx += 1
        case_fn = {"title": "Text.Proper", "upper": "Text.Upper", "lower": "Text.Lower"}.get(str(cfg.get("case") or "").lower())
        if case_fn:
            nxt = f'#"Prep Step {step_idx} Case"'
            lines.append(f'    {nxt} = Table.TransformColumns({cur}, {{"{col}", {case_fn}, type text}}),')
            cur = nxt
            step_idx += 1
        for variant, canonical in (cfg.get("merges") or {}).items():
            nxt = f'#"Prep Step {step_idx} Standardize"'
            v_esc = str(variant).replace('"', '""')
            c_esc = str(canonical).replace('"', '""')
            lines.append(f'    {nxt} = Table.ReplaceValue({cur}, "{v_esc}", "{c_esc}", Replacer.ReplaceText, {{"{col}"}}),')
            cur = nxt
            step_idx += 1

    top_merges = recipe.get("value_merges") or {}
    if isinstance(top_merges, dict):
        for col, mdict in top_merges.items():
            if not isinstance(mdict, dict):
                continue
            for variant, canonical in mdict.items():
                nxt = f'#"Prep Step {step_idx} Unify"'
                v_esc = str(variant).replace('"', '""')
                c_esc = str(canonical).replace('"', '""')
                lines.append(f'    {nxt} = Table.ReplaceValue({cur}, "{v_esc}", "{c_esc}", Replacer.ReplaceText, {{"{col}"}}),')
                cur = nxt
                step_idx += 1

    dedup = recipe.get("deduplicate") or recipe.get("dedup") or {}
    dmode = str(dedup.get("mode") or "none").lower()
    if dmode == "exact_rows":
        nxt = f'#"Prep Step {step_idx} Distinct Rows"'
        lines.append(f"    {nxt} = Table.Distinct({cur}),")
        cur = nxt
        step_idx += 1
    elif dmode == "by_key":
        keys_list = dedup.get("keys") if isinstance(dedup.get("keys"), list) else []
        kcol = str(dedup.get("key_col") or (keys_list[0] if keys_list else "")).strip()
        if kcol:
            nxt = f'#"Prep Step {step_idx} Distinct Key"'
            lines.append(f'    {nxt} = Table.Distinct({cur}, {{"{kcol}"}}),')
            cur = nxt
            step_idx += 1

    if not lines:
        return "", prev_step

    # Remove trailing comma on final step
    lines[-1] = lines[-1].rstrip(",")
    return "\n" + "\n".join(lines), cur


def append_dataframes(
    base_df: pd.DataFrame,
    extra_dfs: List[Tuple[str, pd.DataFrame]],
    base_name: str = "primary",
) -> pd.DataFrame:
    """Stack multiple DataFrames cleanly with a source_file provenance column."""
    frames = []
    b = base_df.copy()
    if "source_file" not in b.columns:
        b["source_file"] = base_name
    frames.append(b)
    for fname, edf in extra_dfs:
        e = edf.copy()
        e["source_file"] = fname
        frames.append(e)
    return pd.concat(frames, ignore_index=True, sort=False)


def join_lookup_dataframe(
    left_df: pd.DataFrame,
    right_df: pd.DataFrame,
    left_key: str,
    right_key: str,
    how: str = "left",
) -> Tuple[pd.DataFrame, Dict[str, Any]]:
    """Enrich fact table with a secondary lookup dimension table via Left or Inner join."""
    if left_key not in left_df.columns:
        raise ValueError(f"Primary key '{left_key}' not found in active dataset.")
    if right_key not in right_df.columns:
        raise ValueError(f"Lookup key '{right_key}' not found in uploaded lookup table.")
    join_how = "inner" if str(how).lower() == "inner" else "left"

    l_work = left_df.copy()
    r_work = right_df.copy().drop_duplicates(subset=[right_key], keep="first")
    l_work["_join_key_norm"] = l_work[left_key].astype(str).str.strip().str.lower()
    r_work["_join_key_norm"] = r_work[right_key].astype(str).str.strip().str.lower()

    r_cols_to_add = [c for c in r_work.columns if c != "_join_key_norm" and c != right_key]
    merged = pd.merge(
        l_work,
        r_work[["_join_key_norm"] + r_cols_to_add],
        on="_join_key_norm",
        how=join_how,
        suffixes=("", "_lookup"),
    ).drop(columns=["_join_key_norm"])

    matched_rows = int(l_work["_join_key_norm"].isin(set(r_work["_join_key_norm"])).sum())
    return merged, {
        "left_key": left_key,
        "right_key": right_key,
        "how": join_how,
        "added_columns": [c for c in merged.columns if c not in left_df.columns],
        "matched_rows": matched_rows,
        "match_rate_pct": round((matched_rows / max(len(left_df), 1)) * 100.0, 1),
        "total_rows": len(merged),
    }
