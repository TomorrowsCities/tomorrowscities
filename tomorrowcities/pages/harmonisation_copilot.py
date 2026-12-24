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
    """Call either Foundry OpenAI v1 Chat Completions or legacy Azure OpenAI."""
    endpoint = os.getenv("AZURE_OPENAI_ENDPOINT", "").strip().rstrip("/")
    api_key = os.getenv("AZURE_OPENAI_API_KEY", "").strip()
    deployment = os.getenv("AZURE_OPENAI_DEPLOYMENT", "").strip()
    api_version = os.getenv("AZURE_OPENAI_API_VERSION", "2024-10-21").strip()
    if not all((endpoint, api_key, deployment)):
        raise RuntimeError(
            "Azure OpenAI is not configured. Set AZURE_OPENAI_ENDPOINT, "
            "AZURE_OPENAI_API_KEY and AZURE_OPENAI_DEPLOYMENT in the app environment."
        )

    # Microsoft Foundry resource endpoints use the OpenAI-compatible v1 route.
    # Accept either the base URL (.../openai/v1) or the full Responses URL
    # (.../openai/v1/responses), but use Chat Completions because this Copilot
    # currently uses the Chat Completions function-tool schema.
    if endpoint.endswith("/openai/v1/responses"):
        endpoint = endpoint[:-len("/responses")]
    if endpoint.endswith("/openai/v1"):
        url = endpoint + "/chat/completions"
        payload = {
            "model": deployment,
            "messages": messages,
            "tools": TOOLS,
            "tool_choice": "auto",
            "temperature": 0.2,
            "max_tokens": 1200,
        }
    else:
        # Backward-compatible Azure OpenAI deployment-based endpoint.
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

def _local_copilot_reply(user_message, dataframe, filename, suggestions=None, flags=None):
    """Answer common workspace questions using deterministic local checks only."""
    question = str(user_message or "").strip()
    text = question.lower()
    if dataframe is None:
        return (
            "I’m running in local mode. Upload a CSV, TSV, Excel, JSON or GeoJSON dataset first. "
            "I can then profile its fields, inspect supported spatial coordinates, explain "
            "the provisional Gold requirements and recommend a safe next step. No source file is changed."
        ), []

    profile = profile_spatial_dataset(dataframe)
    mapping_count = len(suggestions) if suggestions is not None else 0
    flag_count = len(flags) if flags is not None else 0
    asks_gold = any(term in text for term in ("gold", "acceptance", "contract", "ready", "readiness", "promotion"))
    asks_quality = any(term in text for term in ("spatial", "coordinate", "geometry", "geojson", "anomal", "quality", "crs", "location"))
    asks_profile = any(term in text for term in ("profile", "summary", "dataset", "columns", "fields", "missing", "duplicate", "records", "rows"))
    asks_next = any(term in text for term in ("next", "recommend", "suggest", "what should", "where do i", "how do i proceed"))

    if asks_gold:
        contract = get_gold_spatial_contract()
        lines = [
            "**Gold spatial data requirements (contract " + contract["contract_version"] + ")**",
            "",
            "The current contract is provisional and must be confirmed for each TCDSE layer and study area.",
        ]
        lines.extend("- " + item for item in contract["requirements"])
        lines.extend(["", "**Safety rules**"])
        lines.extend("- " + item for item in contract["spatial_safety"])
        lines.extend([
            "",
            "**Current assessment:** this workspace can profile tabular data and perform preliminary coordinate/GeoJSON checks. "
            "It cannot yet certify CRS, topology, authoritative boundary coverage or a Gold dataset."
        ])
        return "\n".join(lines), [{"tool": "get_gold_spatial_contract", "result": contract}]

    if asks_quality:
        result = inspect_spatial_quality(dataframe)
        lines = ["**Spatial quality inspection**"]
        if result.get("coordinate_pair"):
            lines.append("- Coordinate fields detected: " + " and ".join(result["coordinate_pair"]) + ".")
            for finding in result.get("findings", []):
                if finding["check"] == "coordinate completeness":
                    lines.append(
                        "- Coordinate completeness: **" + str(finding["invalid_or_missing_pairs"]) +
                        " of " + str(profile["rows"]) + " records** have a missing or non-numeric coordinate value."
                    )
                elif finding["check"] == "coordinate magnitude":
                    bounds = result.get("coordinate_bounds", {})
                    lines.append(
                        "- Coordinate bounds: X " + str(bounds.get("x_min")) + " to " + str(bounds.get("x_max")) +
                        "; Y " + str(bounds.get("y_min")) + " to " + str(bounds.get("y_max")) + "."
                    )
                    lines.append("- Range interpretation: " + finding["interpretation"])
        else:
            lines.append("- No supported coordinate pair was identified from the recognised field names.")
        geometry = result.get("geojson_geometry_sample")
        if geometry is not None:
            lines.append(
                "- GeoJSON sample: " + str(geometry["sampled_non_null_records"]) + " non-null records inspected; " +
                str(geometry["empty_geometries"]) + " empty and " +
                str(geometry["malformed_geometry_records"]) + " malformed geometry records."
            )
            if geometry.get("geometry_types"):
                lines.append("- Geometry types: " + ", ".join(
                    str(kind) + " (" + str(count) + ")" for kind, count in geometry["geometry_types"].items()
                ) + ".")
        lines.extend(["", "**Limitations**"])
        lines.extend("- " + item for item in result.get("limitations", []))
        lines.extend([
            "",
            "**Recommended action:** verify the source CRS from dataset documentation or authoritative metadata, "
            "then compare coordinates with the intended study-area boundary. Do not assign or reproject a CRS based on ranges alone."
        ])
        return "\n".join(lines), [{"tool": "inspect_spatial_quality", "result": result}]

    if asks_profile or asks_next:
        lines = [
            "**Dataset profile: " + str(filename or "uploaded dataset") + "**",
            "- Records: **" + format(profile["rows"], ",") + "**",
            "- Fields: **" + str(profile["columns_count"]) + "** (" + ", ".join(profile["columns"]) + ")",
            "- Missing cells: **" + format(profile["missing_cells"], ",") + "**",
            "- Exact duplicate rows: **" + format(profile["duplicate_rows"], ",") + "**",
            "- Likely spatial fields: " + (", ".join(profile["coordinate_column_candidates"]) or "none identified by the current name-based scan"),
            "- Geometry fields: " + (", ".join(profile["geometry_columns"]) or "none identified"),
            "- Mapping suggestions currently available: **" + str(mapping_count) + "**",
            "- Current transformation review flags: **" + str(flag_count) + "**",
            "",
            "**Recommended next steps:**",
            "1. Review missing values and duplicate records; decide whether each is legitimate or needs correction.",
            "2. Inspect coordinate completeness and ranges, then verify the CRS from authoritative metadata.",
            "3. Review field mappings and confirm definitions, units and administrative levels.",
            "4. Run the safe rule preview and inspect every proposed change and review flag.",
            "",
            "These are profiling findings and recommendations—not proof that the dataset is spatially valid or Gold-ready."
        ]
        return "\n".join(lines), [{"tool": "profile_spatial_dataset", "result": profile}]

    return (
        "I can help with this dataset using local, deterministic checks. Try asking me to:\n"
        "- **Profile this dataset** — dimensions, columns, missing cells and duplicates.\n"
        "- **Inspect spatial quality** — recognised coordinate pairs, missing/non-numeric coordinates and ranges.\n"
        "- **Explain Gold requirements** — the provisional TCDSE acceptance contract and its safeguards.\n"
        "- **Recommend the next step** — based on the current profile, mapping suggestions and review flags.\n\n"
        "Local mode does not require Azure OpenAI. It does not modify your source data, infer a CRS, "
        "repair geometries or certify Gold readiness."
    ), []


def copilot_reply(user_message, history, dataframe, filename, suggestions=None, flags=None):
    """Use Azure OpenAI for conversational responses; local mode is explicit opt-in."""
    mode = os.getenv("TCDSE_COPILOT_MODE", "azure").strip().lower()
    if mode != "azure":
        return _local_copilot_reply(user_message, dataframe, filename, suggestions, flags)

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
