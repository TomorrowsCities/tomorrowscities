"""TCDSE Harmoniser: guided, non-destructive data profiling and review."""
from io import BytesIO
import json
from pathlib import PurePosixPath
import re
import zipfile

import pandas as pd
import solara

from ..components.file_drop import FileDrop
from .harmonisation_copilot import copilot_reply, profile_spatial_dataset, inspect_spatial_quality, get_gold_spatial_contract

MAX_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_ROWS = 100_000


def _suffix(filename):
    name = PurePosixPath(str(filename).replace("\\", "/")).name.lower()
    return "." + name.rsplit(".", 1)[-1] if "." in name else ""


def _read_json(content, line_delimited=False):
    text = content.decode("utf-8-sig")
    if line_delimited:
        rows = []
        for number, line in enumerate(text.splitlines(), 1):
            if line.strip():
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError as exc:
                    raise ValueError(f"Invalid JSON Lines record on line {number}.") from exc
        if not rows:
            raise ValueError("No JSON records found.")
        return pd.json_normalize(rows, sep=".")
    obj = json.loads(text)
    if isinstance(obj, list):
        return pd.json_normalize(obj, sep=".")
    if isinstance(obj, dict) and obj.get("type") == "FeatureCollection":
        rows = []
        for feature in obj.get("features", []):
            row = dict(feature.get("properties") or {})
            geom = feature.get("geometry")
            row["__geometry_type"] = geom.get("type") if isinstance(geom, dict) else None
            row["__geometry_json"] = json.dumps(geom) if geom else None
            rows.append(row)
        return pd.DataFrame(rows)
    if isinstance(obj, dict) and isinstance(obj.get("data"), list):
        return pd.json_normalize(obj["data"], sep=".")
    if isinstance(obj, dict):
        return pd.json_normalize(obj, sep=".")
    raise ValueError("JSON root must be an object or array.")


def _inspect_package(content, filename):
    try:
        with zipfile.ZipFile(BytesIO(content)) as z:
            items = [x for x in z.infolist() if not x.is_dir()]
            if len(items) > 20000 or sum(x.file_size for x in items) > 500 * 1024 * 1024:
                raise ValueError("Package exceeds the safe inspection limits.")
            inventory = pd.DataFrame([{
                "package_entry": x.filename, "size_bytes": x.file_size,
                "file_type": PurePosixPath(x.filename).suffix.lower() or "(none)"
            } for x in items[:500]])
            return inventory, (
                f"{filename}: inspected {len(items):,} package entries. "
                "This is an archive inventory only; GIS layers have not been extracted or harmonised."
            )
    except zipfile.BadZipFile as exc:
        raise ValueError("This file is not a readable ZIP-based package. Some legacy MPK files require ArcGIS tooling.") from exc


def _read_dataset(filename, content):
    if not content:
        raise ValueError("The uploaded file is empty.")
    if len(content) > MAX_UPLOAD_BYTES:
        raise ValueError("File exceeds the 25 MB upload limit.")
    ext = _suffix(filename)
    buf = BytesIO(content)
    if ext == ".csv":
        return pd.read_csv(buf, nrows=MAX_ROWS)
    if ext == ".tsv":
        return pd.read_csv(buf, sep="\t", nrows=MAX_ROWS)
    if ext == ".txt":
        try:
            return pd.read_csv(buf, sep=None, engine="python", nrows=MAX_ROWS)
        except Exception as exc:
            raise ValueError("Delimiter could not be detected. Try CSV or TSV.") from exc
    if ext in {".xlsx", ".xls"}:
        try:
            return pd.read_excel(buf, nrows=MAX_ROWS)
        except ImportError as exc:
            raise ValueError("The Excel reader required for this file is not installed.") from exc
        except Exception as exc:
            raise ValueError("Excel file could not be read; check that it is not password-protected.") from exc
    if ext in {".json", ".jsonl", ".ndjson", ".geojson"}:
        try:
            return _read_json(content, line_delimited=ext in {".jsonl", ".ndjson"})
        except UnicodeDecodeError as exc:
            raise ValueError("File is not UTF-8 encoded.") from exc
        except json.JSONDecodeError as exc:
            raise ValueError("Invalid JSON syntax.") from exc
    raise ValueError("This file needs a different ingestion adapter. Currently supported: CSV, TSV, TXT, XLSX, JSON, JSONL, NDJSON and GeoJSON.")


def _profile(df):
    return pd.DataFrame([{
        "source_column": str(c), "inferred_type": str(df.iloc[:, i].dtype),
        "missing_count": int(df.iloc[:, i].isna().sum()),
        "missing_percent": round(float(df.iloc[:, i].isna().mean() * 100), 2),
        "distinct_values": int(df.iloc[:, i].nunique(dropna=True))
    } for i, c in enumerate(df.columns)])


def _mappings(df):
    rows = []
    for col in df.columns:
        key = re.sub(r"[^a-z0-9]+", "_", str(col).strip().lower()).strip("_")
        mapping = {
            "county": ("geography.county_name", "Validate against an authoritative geography list."),
            "county_name": ("geography.county_name", "Validate aliases against an authoritative geography list."),
            "sub_county": ("geography.sub_county_name", "Confirm administrative level."),
            "ward": ("geography.ward_name", "Confirm administrative level."),
            "hh_size": ("socioeconomic.household_size", "Positive integer expected; invalid values need review."),
            "household_size": ("socioeconomic.household_size", "Positive integer expected; invalid values need review."),
            "event": ("hazard.event_type", "Use a documented controlled vocabulary."),
            "event_type": ("hazard.event_type", "Use a documented controlled vocabulary."),
            "rainfall": ("climate.precipitation", "Confirm units and accumulation period."),
            "rainfall_mm": ("climate.precipitation", "Confirm units and accumulation period."),
            "female_headed": ("socioeconomic.household_head_gender", "Confirm category definitions."),
        }.get(key)
        if not mapping and "income" in key:
            mapping = ("socioeconomic.income_amount", "Confirm currency, period and statistic.")
        if mapping:
            rows.append({"source_field": str(col), "suggested_target": mapping[0],
                         "basis": "Field-name heuristic", "review_note": mapping[1],
                         "sample_values": ", ".join(df[col].dropna().astype(str).head(3).tolist())})
    return pd.DataFrame(rows, columns=["source_field", "suggested_target", "basis", "review_note", "sample_values"])


def _harmonise(df):
    out = df.copy(deep=True)
    audit, flags = [], []
    norm = {re.sub(r"[^a-z0-9]+", "_", str(c).strip().lower()).strip("_"): c for c in df.columns}
    county = next((norm[k] for k in ("county", "county_name") if k in norm), None)
    if county:
        aliases = {"makueni county": "Makueni", "kitui cty": "Kitui",
                   "garissa county": "Garissa", "taita taveta": "Taita-Taveta"}
        values = []
        for idx, raw in df[county].items():
            new = aliases.get(str(raw).strip().lower()) if pd.notna(raw) else None
            values.append(new if new else raw)
            if new and str(raw) != new:
                audit.append({"row": idx, "field": str(county), "original": raw, "proposed": new,
                              "rule": "Exact demo alias", "status": "Applied"})
        out["harmonised_county"] = values
    size = next((norm[k] for k in ("hh_size", "household_size") if k in norm), None)
    if size:
        parsed = pd.to_numeric(df[size], errors="coerce")
        out["harmonised_household_size"] = parsed.astype("Int64")
        for idx, raw in df[size].items():
            if pd.notna(raw) and pd.isna(parsed.loc[idx]):
                flags.append({"row": idx, "field": str(size), "value": raw, "issue": "Invalid numeric value; human review required"})
    income = next((norm[k] for k in norm if "income" in k), None)
    if income:
        def amount(v):
            if pd.isna(v) or not str(v).strip():
                return pd.NA
            cleaned = re.sub(r"(?i)KES|KSh|[,\s]", "", str(v)).strip()
            try:
                return float(cleaned)
            except ValueError:
                return pd.NA
        out["harmonised_income_amount"] = pd.to_numeric(df[income].map(amount), errors="coerce")
        for idx, raw in df[income].items():
            if pd.notna(raw) and str(raw).strip() and pd.isna(out.loc[idx, "harmonised_income_amount"]):
                flags.append({"row": idx, "field": str(income), "value": raw, "issue": "Income parsing failed; human review required"})
    rainfall = next((norm[k] for k in norm if "rainfall" in k or "precipitation" in k), None)
    if rainfall:
        vals = []
        for idx, raw in df[rainfall].items():
            m = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*mm\s*", str(raw), flags=re.I) if pd.notna(raw) else None
            vals.append(float(m.group(1)) if m else pd.NA)
            if pd.notna(raw) and str(raw).strip() and not m:
                flags.append({"row": idx, "field": str(rainfall), "value": raw, "issue": "Rainfall unit ambiguous; expected explicit mm"})
        out["harmonised_rainfall_mm"] = pd.to_numeric(pd.Series(vals, index=df.index), errors="coerce")
    event = next((norm[k] for k in ("event", "event_type", "hazard", "hazard_type") if k in norm), None)
    if event:
        aliases = {"drought": "Drought", "flooding": "Flood", "flash-flood": "Flash flood"}
        out["harmonised_event_type"] = df[event].map(lambda v: aliases.get(str(v).strip().lower(), v) if pd.notna(v) else v)
    female = next((norm[k] for k in norm if "female_headed" in k), None)
    if female:
        aliases = {"y": "Yes", "yes": "Yes", "n": "No", "no": "No"}
        out["harmonised_female_headed"] = df[female].map(lambda v: aliases.get(str(v).strip().lower(), v) if pd.notna(v) else v)
    return out, pd.DataFrame(audit), pd.DataFrame(flags, columns=["row", "field", "value", "issue"])


@solara.component
def AssistantPanel(filename, dataframe, suggestions, flags):
    with solara.Card():
        solara.Markdown("### ✨ Harmonisation assistant")
        if dataframe is None:
            solara.Markdown("Upload a dataset and I’ll explain its structure, suggest likely field mappings and highlight decisions that need your confirmation. I will not invent missing values or silently overwrite source data.")
        else:
            solara.Markdown(f"**Dataset:** {filename}")
            solara.Markdown(f"Detected **{len(dataframe):,} rows**, **{len(dataframe.columns)} fields**, and **{int(dataframe.isna().sum().sum())} missing cells**.")
            solara.Markdown(f"Current workspace has **{len(suggestions)} mapping suggestions** and **{len(flags)} review flags**.")
            solara.Markdown("**Suggested next action:** inspect field mappings and units, then apply conservative rules. Ambiguous values remain unresolved.")
        solara.Markdown("> This first version uses transparent local rules, not a live conversational AI service. An AI endpoint can be connected in a later stage.")


@solara.component
def SpatialCopilot(filename, dataframe, suggestions, flags):
    messages, set_messages = solara.use_state([])
    prompt, set_prompt = solara.use_state("")
    status, set_status = solara.use_state("")

    def send(text=None):
        question = (text if text is not None else prompt).strip()
        if not question:
            return
        updated = messages + [{"role": "user", "content": question}]
        set_messages(updated)
        set_prompt("")
        set_status("Thinking…")
        try:
            answer, tool_results = copilot_reply(
                question, messages, dataframe, filename, suggestions, flags
            )
            if tool_results:
                summary = "\n\n**Workspace checks performed:**\n" + "\n".join(
                    f"- `{item['tool']}`: completed" for item in tool_results
                )
                answer += summary
            set_messages(updated + [{"role": "assistant", "content": answer}])
            set_status("")
        except Exception as exc:
            set_messages(updated + [{
                "role": "assistant",
                "content": (
                    "I couldn't reach the Azure AI service for this turn. "
                    "Your uploaded data has not been changed.\n\n"
                    f"**Details:** {exc}"
                ),
            }])
            set_status("AI service unavailable")

    with solara.Card():
        solara.Markdown("### 🤖 TCDSE Spatial Data Copilot")
        solara.Markdown(
            "I will guide this dataset towards a validated Gold state. "
            "I can inspect the current workspace, explain spatial quality issues "
            "and recommend the next safe action. I will not modify source data."
        )
        if dataframe is None:
            solara.Info("Upload a spatial dataset or a table containing coordinate columns to begin.")
        else:
            profile = profile_spatial_dataset(dataframe)
            solara.Markdown(
                f"**Workspace:** {filename}  \n"
                f"**Records:** {profile['rows']:,} · "
                f"**Fields:** {profile['columns_count']} · "
                f"**Missing cells:** {profile['missing_cells']:,}"
            )
        with solara.Column(gap="8px", style={"max-height": "420px", "overflow-y": "auto"}):
            if not messages:
                solara.Markdown(
                    "**Start with one of these tasks:**\n"
                    "- Profile this dataset and identify spatial fields.\n"
                    "- Check coordinate quality and possible anomalies.\n"
                    "- Explain the Gold spatial data requirements.\n"
                    "- Recommend the next harmonisation step."
                )
            for item in messages:
                label = "You" if item["role"] == "user" else "Copilot"
                with solara.Card():
                    solara.Markdown(f"**{label}**\n\n{item['content']}")
        if status:
            solara.Info(status)
        solara.InputText(
            label="Ask the TCDSE Copilot",
            value=prompt,
            on_value=set_prompt,
        )
        with solara.Row(style={"gap": "8px", "flex-wrap": "wrap"}):
            solara.Button(
                "Send message", icon_name="mdi-send", color="primary",
                on_click=send, disabled=not bool(prompt.strip())
            )
            solara.Button(
                "Inspect spatial quality", icon_name="mdi-crosshairs-gps",
                outlined=True, on_click=lambda: send(
                    "Inspect the spatial quality of the current dataset. Report coordinate fields, ranges, missing or invalid coordinate pairs, and limitations."
                ), disabled=dataframe is None
            )
            solara.Button(
                "Gold requirements", icon_name="mdi-shield-check",
                outlined=True, on_click=lambda: send(
                    "Explain the provisional TCDSE Gold spatial data contract and assess what we can currently verify."
                )
            )
            solara.Button(
                "Clear chat", icon_name="mdi-delete-outline", text=True,
                on_click=lambda: (set_messages([]), set_status(""))
            )
        solara.Markdown(
            "> **Safety:** analysis is read-only. CRS is never inferred from coordinate magnitudes alone. "
            "Reprojection, geometry repair and promotion to Gold require separate validated operations."
        )


@solara.component
def Page():
    filename, set_filename = solara.use_state("")
    df, set_df = solara.use_state(None)
    error, set_error = solara.use_state("")
    notice, set_notice = solara.use_state("")
    package_df, set_package_df = solara.use_state(None)
    package_note, set_package_note = solara.use_state("")
    suggestions, set_suggestions = solara.use_state(pd.DataFrame())
    output, set_output = solara.use_state(None)
    audit, set_audit = solara.use_state(pd.DataFrame())
    flags, set_flags = solara.use_state(pd.DataFrame())
    stage, set_stage = solara.use_state(1)

    def reset():
        set_filename(""); set_df(None); set_error(""); set_notice("")
        set_package_df(None); set_package_note("")
        set_suggestions(pd.DataFrame()); set_output(None)
        set_audit(pd.DataFrame()); set_flags(pd.DataFrame()); set_stage(1)

    def on_file(info):
        reset()
        try:
            name, content = str(info.get("name", "uploaded file")), info.get("data")
            if content is None:
                raise ValueError("No file content was received.")
            if _suffix(name) in {".mpk", ".mpkx"}:
                p, note = _inspect_package(content, name)
                set_filename(name); set_package_df(p); set_package_note(note)
                set_notice("Package inventory complete; no files were extracted.")
                set_stage(2); return
            data = _read_dataset(name, content)
            if not len(data.columns):
                raise ValueError("No columns were detected.")
            set_filename(name); set_df(data)
            set_notice(f"Loaded {len(data):,} rows in memory. The source file has not been changed.")
            set_stage(2)
        except Exception as exc:
            set_error(str(exc))

    def map_fields():
        if df is not None:
            set_suggestions(_mappings(df)); set_stage(3)

    def run_rules():
        if df is not None:
            result, changes, review = _harmonise(df)
            set_output(result); set_audit(changes); set_flags(review); set_stage(4)

    stages = ["Upload", "Profile", "Map fields", "Review & harmonise", "Export"]
    missing_cells = int(df.isna().sum().sum()) if df is not None else 0
    duplicate_rows = int(df.duplicated().sum()) if df is not None else 0
    issue_count = len(flags) + duplicate_rows
    if package_df is not None and df is None:
        dataset_label = filename
    else:
        dataset_label = filename or "No dataset loaded"

    with solara.Column(gap="12px", style={"width": "100%", "max-width": "1800px", "margin": "0 auto", "padding": "12px 16px 28px"}):
        # Compact page header
        with solara.Row(style={"align-items": "center", "justify-content": "space-between", "flex-wrap": "wrap"}):
            with solara.Column(gap="2px"):
                solara.Markdown("# TCDSE Data Harmonisation Copilot")
                solara.Markdown("An AI-guided workspace for preparing trusted spatial data for TCDSE Gold.")
            solara.Button("New session", icon_name="mdi-plus", on_click=reset, outlined=True)

        # The three work areas intentionally use flexible widths so they
        # collapse naturally on tablets and mobile screens.
        with solara.Row(style={"display": "flex", "align-items": "stretch", "gap": "14px", "flex-wrap": "wrap", "width": "100%"}):
            # LEFT: source datasets and workflow
            with solara.Column(gap="10px", style={"flex": "1 1 245px", "min-width": "235px", "max-width": "310px"}):
                with solara.Card():
                    solara.Markdown("### 1. Dataset workspace")
                    solara.Markdown("**Bronze source**")
                    FileDrop(label="Drop spatial data here or browse", on_file=on_file, lazy=False, uid="tcdse-harmoniser-upload-v3")
                    if notice:
                        solara.Success(notice)
                    if error:
                        solara.Error(error)
                    solara.Markdown("**Current dataset**")
                    solara.Markdown(f"`{dataset_label}`")
                    if df is not None:
                        solara.Markdown(f"{len(df):,} records · {len(df.columns)} fields")
                    elif package_df is not None:
                        solara.Markdown(f"{len(package_df):,} package entries")
                    else:
                        solara.Muted("No dataset loaded yet.")
                    solara.Markdown("Supported tabular formats: CSV, TSV, TXT, XLSX, JSON, JSONL and GeoJSON. Upload limit: 25 MB.")
                    solara.Markdown("GIS geodatabase and ArcGIS package extraction are separate pending adapters.")

                with solara.Card():
                    solara.Markdown("### 2. Harmonisation journey")
                    for i, label in enumerate(stages, 1):
                        mark = "✓" if stage > i else ("●" if stage == i else "○")
                        solara.Button(
                            f"{mark}  {i}. {label}",
                            text=True, block=True, outlined=(stage == i),
                            disabled=(i > 2 and df is None),
                            on_click=lambda n=i: set_stage(n),
                            style={"justify-content": "flex-start", "text-transform": "none"}
                        )
                    solara.Markdown("The Copilot recommends the next step based on outstanding quality issues.")

                if df is not None:
                    with solara.Card():
                        solara.Markdown("### 3. Source profile")
                        with solara.Row(style={"gap": "6px", "flex-wrap": "wrap"}):
                            solara.Info(f"{len(df):,} rows")
                            solara.Info(f"{len(df.columns)} fields")
                        solara.Markdown(f"**Missing cells:** {missing_cells:,}  \n**Duplicate rows:** {duplicate_rows:,}")
                        with solara.Details("Field-level profile", expand=False):
                            solara.DataFrame(_profile(df))
                        with solara.Details("Preview source records", expand=False):
                            solara.DataFrame(df.head(12))

                if not suggestions.empty:
                    with solara.Card():
                        solara.Markdown("### Field mapping suggestions")
                        solara.DataFrame(suggestions)

                if package_df is not None:
                    with solara.Card():
                        solara.Markdown("### Package inventory")
                        solara.Info(package_note)
                        solara.DataFrame(package_df.head(30))

            # CENTRE: conversational workspace is the dominant surface
            with solara.Column(gap="10px", style={"flex": "3 1 560px", "min-width": "320px"}):
                SpatialCopilot(filename=filename, dataframe=df, suggestions=suggestions, flags=flags)

                if df is not None:
                    with solara.Card():
                        solara.Markdown("### Data preparation tools")
                        solara.Markdown("These deterministic operations remain available alongside the Copilot. Review their outputs before using them downstream.")
                        with solara.Row(style={"gap": "8px", "flex-wrap": "wrap"}):
                            solara.Button("Suggest field mappings", icon_name="mdi-graph", on_click=map_fields, outlined=True)
                            solara.Button("Run safe rule preview", icon_name="mdi-check-decagram", on_click=run_rules, color="primary")
                        if output is not None:
                            solara.Markdown(f"**Preview generated:** {len(audit)} audit entries · {len(flags)} review flags")
                            with solara.Details("Transformation preview", expand=True):
                                solara.DataFrame(output.head(100))
                            if not audit.empty:
                                with solara.Details("Transformation audit", expand=False):
                                    solara.DataFrame(audit)
                            if not flags.empty:
                                with solara.Details("Items requiring review", expand=True):
                                    solara.DataFrame(flags)
                            else:
                                solara.Success("No values were flagged by the current conservative rules. This is not a complete Gold validation.")
                            solara.FileDownload(data=output.to_csv(index=False), filename="tcdse_harmonised_preview.csv", mime_type="text/csv")

            # RIGHT: quality signals, blockers and governance
            with solara.Column(gap="10px", style={"flex": "1 1 245px", "min-width": "235px", "max-width": "310px"}):
                with solara.Card():
                    solara.Markdown("### Data intelligence")
                    if df is None and package_df is None:
                        solara.Muted("Upload a dataset to activate quality indicators.")
                    else:
                        solara.Markdown("**Current workspace**")
                        solara.Markdown(f"Dataset: {dataset_label}")
                        if df is not None:
                            solara.Markdown(f"**Records:** {len(df):,}  \n**Fields:** {len(df.columns)}  \n**Missing cells:** {missing_cells:,}")
                            solara.Markdown(f"**Review flags:** {len(flags):,}  \n**Duplicate rows:** {duplicate_rows:,}")
                        else:
                            solara.Markdown(f"**Package entries:** {len(package_df):,}")
                        if len(flags) or duplicate_rows:
                            solara.Warning("Quality issues require investigation.")
                        else:
                            solara.Info("Initial profile available; full spatial validation is still required.")

                with solara.Card():
                    solara.Markdown("### Gold readiness")
                    solara.Markdown("**Not yet certified**")
                    solara.Markdown("Gold readiness requires verified CRS, valid geometries, approved schema, expected spatial coverage, provenance and successful validation.")
                    solara.Warning("A profile or clean-looking preview is not a Gold certification.")

                with solara.Card():
                    solara.Markdown("### Recommended next actions")
                    if df is None:
                        solara.Markdown("1. Upload a spatial dataset.\n2. Ask the Copilot to inspect it.")
                    elif output is None:
                        solara.Markdown("1. Ask the Copilot to profile spatial fields.\n2. Investigate coordinate anomalies.\n3. Review suggested mappings.")
                    elif len(flags):
                        solara.Markdown(f"**{len(flags)} items** need human review before promotion.")
                    else:
                        solara.Markdown("Review the preview, validate spatial properties and retain the transformation audit.")

                with solara.Card():
                    solara.Markdown("### Governance & safeguards")
                    solara.Markdown("- Bronze source remains unchanged.\n- No CRS is inferred from coordinate magnitude alone.\n- No silent geometry repair or reprojection.\n- Corrections require review and an audit trail.\n- Gold promotion requires explicit validation.")

