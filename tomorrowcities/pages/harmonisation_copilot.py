"""Azure-backed conversational copilot for spatial data harmonisation.

The LLM explains and orchestrates; deterministic Python tools inspect the
uploaded data. Source data is never modified by this module.
"""
import json
import os
import urllib.error
import urllib.request


SYSTEM_PROMPT = """You are the TCDSE Spatial Data Harmonisation Copilot.
Your endgame is a validated, auditable Gold spatial dataset suitable for
ingestion into Tomorrow's Cities Decision Support Environment (TCDSE).
Guide the user iteratively. Explain findings in plain language, recommend one
useful next step, and distinguish evidence from hypotheses. Never claim a
transformation has been performed unless a tool confirms it. Never infer a CRS
from coordinate ranges alone or silently alter source data. A CRS assignment
(Define Projection) is not a coordinate transformation (reprojection).
For consequential transformations, request user approval and work on a copy.
The current first release supports tabular coordinate columns and GeoJSON
geometry inspection. It does not yet open geodatabases, shapefiles, MPK/MPKX,
or perform coordinate reprojection. Be transparent about these limits.
Use available tools to inspect the current workspace when relevant.
"""

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "profile_spatial_dataset",
            "description": "Profile the uploaded dataset: dimensions, missing values, duplicate rows, column names and likely coordinate fields.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_spatial_quality",
            "description": "Inspect coordinate columns or GeoJSON geometry for nulls, non-numeric values, coordinate ranges, and likely spatial anomalies. This does not determine the CRS.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_gold_spatial_contract",
            "description": "Return the current provisional TCDSE Gold spatial data acceptance contract.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
]


def _json_safe(value):
    try:
        return json.loads(json.dumps(value, default=str))
    except Exception:
        return str(value)


def profile_spatial_dataset(df):
    if df is None:
        return {"status": "no_dataset", "message": "No tabular dataset is loaded."}
    columns = [str(c) for c in df.columns]
    coord_candidates = [
        c for c in columns
        if any(token in c.lower() for token in ("longitude", "latitude", "lon", "lat", "x_coord", "y_coord", "easting", "northing"))
    ]
    return {
        "status": "ok",
        "rows": int(len(df)),
        "columns_count": int(len(columns)),
        "columns": columns,
        "missing_cells": int(df.isna().sum().sum()),
        "duplicate_rows": int(df.duplicated().sum()),
        "coordinate_column_candidates": coord_candidates,
        "geometry_columns": [c for c in columns if "geometry" in c.lower() or c.lower() in ("wkt", "geom")],
    }


def inspect_spatial_quality(df):
    if df is None:
        return {"status": "no_dataset", "message": "Upload a dataset first."}
    import pandas as pd

    cols = {str(c).strip().lower(): c for c in df.columns}
    pairs = [
        ("longitude", "latitude"), ("lon", "lat"),
        ("x", "y"), ("easting", "northing"),
        ("x_coord", "y_coord"),
    ]
    selected = next(((cols[x], cols[y]) for x, y in pairs if x in cols and y in cols), None)
    result = {
        "rows": int(len(df)),
        "coordinate_pair": [str(selected[0]), str(selected[1])] if selected else None,
        "findings": [],
        "limitations": [],
    }
    if selected:
        xcol, ycol = selected
        x = pd.to_numeric(df[xcol], errors="coerce")
        y = pd.to_numeric(df[ycol], errors="coerce")
        invalid = int((x.isna() | y.isna()).sum())
        result["findings"].append({
            "check": "coordinate completeness",
            "invalid_or_missing_pairs": invalid,
            "status": "pass" if invalid == 0 else "review",
        })
        if x.notna().any() and y.notna().any():
            bounds = {
                "x_min": float(x.min()), "x_max": float(x.max()),
                "y_min": float(y.min()), "y_max": float(y.max()),
            }
            result["coordinate_bounds"] = bounds
            geographic_range = (
                x.min() >= -180 and x.max() <= 180 and
                y.min() >= -90 and y.max() <= 90
            )
            result["findings"].append({
                "check": "coordinate magnitude",
                "values_fit_longitude_latitude_ranges": bool(geographic_range),
                "interpretation": (
                    "Values fit longitude/latitude numeric ranges, but this alone does not prove a geographic CRS."
                    if geographic_range else
                    "Values do not fit longitude/latitude ranges; they may be projected coordinates, incorrect values, or another coordinate convention."
                ),
                "status": "review",
            })
    else:
        result["limitations"].append(
            "No unambiguous X/Y or longitude/latitude column pair was found. "
            "If geometry is stored as GeoJSON, inspect its geometry field separately."
        )

    geom_col = next((c for c in df.columns if str(c).lower() in ("__geometry_json", "geometry", "geom")), None)
    if geom_col is not None:
        geom_types, empty, malformed = {}, 0, 0
        for raw in df[geom_col].dropna().head(10000):
            try:
                obj = json.loads(raw) if isinstance(raw, str) else raw
                if not obj:
                    empty += 1
                else:
                    kind = obj.get("type", "unknown")
                    geom_types[kind] = geom_types.get(kind, 0) + 1
                    if not obj.get("coordinates") and kind != "GeometryCollection":
                        empty += 1
            except Exception:
                malformed += 1
        result["geojson_geometry_sample"] = {
            "sampled_non_null_records": int(min(df[geom_col].notna().sum(), 10000)),
            "geometry_types": geom_types,
            "empty_geometries": empty,
            "malformed_geometry_records": malformed,
        }
    result["limitations"].append(
        "This first spatial checker does not perform topology validation, "
        "authoritative boundary checks, CRS identification, or reprojection."
    )
    return _json_safe(result)


def get_gold_spatial_contract():
    return {
        "contract_version": "0.1-provisional",
        "status": "provisional; confirm per TCDSE layer and study area",
        "requirements": [
            "Declared and verified source CRS; never guessed from coordinate magnitude alone.",
            "Approved target CRS selected for the dataset's geographic coverage and analytical purpose.",
            "Valid, non-empty geometries of an approved geometry type.",
            "Coordinates within the expected study-area extent, checked against authoritative boundaries.",
            "Consistent field names, types, units, identifiers, and administrative geography.",
            "No unresolved critical quality failures.",
            "Original Bronze source retained unchanged.",
            "Every correction recorded with rule, parameters, timestamp, actor/approval, and before/after evidence.",
            "Gold dataset passes repeatable validation and has a generated quality report.",
        ],
        "spatial_safety": [
            "Assigning a CRS is not reprojection.",
            "Never overwrite the source dataset.",
            "Require explicit approval before applying a transformation.",
            "Retain Z and M dimensions unless a documented rule authorises a change.",
        ],
    }


def _azure_chat(messages, timeout=45):
    endpoint = os.getenv("AZURE_OPENAI_ENDPOINT", "").strip().rstrip("/")
    api_key = os.getenv("AZURE_OPENAI_API_KEY", "").strip()
    deployment = os.getenv("AZURE_OPENAI_DEPLOYMENT", "").strip()
    api_version = os.getenv("AZURE_OPENAI_API_VERSION", "2024-10-21").strip()
    if not all((endpoint, api_key, deployment)):
        raise RuntimeError(
            "Azure OpenAI is not configured. Set AZURE_OPENAI_ENDPOINT, "
            "AZURE_OPENAI_API_KEY and AZURE_OPENAI_DEPLOYMENT in the app environment."
        )
    url = f"{endpoint}/openai/deployments/{deployment}/chat/completions?api-version={api_version}"
    payload = {
        "messages": messages,
        "tools": TOOLS,
        "tool_choice": "auto",
        "temperature": 0.2,
        "max_tokens": 1200,
    }
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "api-key": api_key},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:1200]
        raise RuntimeError(f"Azure OpenAI request failed ({exc.code}): {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Could not reach Azure OpenAI: {exc.reason}") from exc


def copilot_reply(user_message, history, dataframe, filename, suggestions=None, flags=None):
    """Return assistant text and any deterministic tool results for this turn."""
    profile = profile_spatial_dataset(dataframe)
    context = {
        "filename": filename or None,
        "dataset_profile": profile,
        "mapping_suggestions_count": len(suggestions) if suggestions is not None else 0,
        "review_flags_count": len(flags) if flags is not None else 0,
    }
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    messages.append({
        "role": "system",
        "content": "Current workspace facts (treat as evidence, not assumptions): " + json.dumps(_json_safe(context)),
    })
    for item in history[-12:]:
        if item.get("role") in ("user", "assistant") and item.get("content"):
            messages.append({"role": item["role"], "content": str(item["content"])})
    messages.append({"role": "user", "content": user_message})

    response = _azure_chat(messages)
    choice = response.get("choices", [{}])[0].get("message", {})
    tool_calls = choice.get("tool_calls") or []
    tool_results = []
    if tool_calls:
        messages.append(choice)
        handlers = {
            "profile_spatial_dataset": lambda: profile_spatial_dataset(dataframe),
            "inspect_spatial_quality": lambda: inspect_spatial_quality(dataframe),
            "get_gold_spatial_contract": get_gold_spatial_contract,
        }
        for call in tool_calls:
            name = call.get("function", {}).get("name")
            try:
                args = json.loads(call.get("function", {}).get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            result = handlers[name]() if name in handlers else {"error": "Unknown tool"}
            tool_results.append({"tool": name, "result": result})
            messages.append({
                "role": "tool",
                "tool_call_id": call.get("id"),
                "content": json.dumps(_json_safe(result)),
            })
        response = _azure_chat(messages)
        choice = response.get("choices", [{}])[0].get("message", {})
    return str(choice.get("content") or "I could not produce a response. Please try again."), tool_results
