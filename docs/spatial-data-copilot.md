# TCDSE Spatial Data Copilot

## Azure OpenAI configuration

The copilot uses Azure OpenAI Chat Completions with function/tool calling. Configure
these environment variables in the deployment environment (for Azure Container
Apps, use Container App secrets for the API key):

| Variable | Required | Description |
|---|---|---|
| `AZURE_OPENAI_ENDPOINT` | Yes | Azure OpenAI resource endpoint, e.g. `https://<resource>.openai.azure.com` |
| `AZURE_OPENAI_API_KEY` | Yes | API key stored as a secret; do not commit it |
| `AZURE_OPENAI_DEPLOYMENT` | Yes | Name of the deployed chat model, not the base model family |
| `AZURE_OPENAI_API_VERSION` | No | API version; defaults to `2024-10-21` |

The deployment must support Chat Completions and tool/function calling. The
application makes the Azure request server-side; the API key is never sent to
the browser.

## First-release capabilities

- Conversational guidance grounded in the active upload's filename, dimensions,
  column names, missing-cell count, duplicate-row count and likely coordinate fields.
- Tool-backed dataset profiling.
- Deterministic coordinate-column quality checks and coordinate range reporting.
- GeoJSON geometry-type, empty-geometry and malformed-record sampling when the
  upload adapter exposes a geometry JSON column.
- A provisional Gold spatial data contract and safe-workflow explanations.

## Important limitations

This is the first spatial copilot slice, not a complete GIS harmonisation
engine. It does not yet read file geodatabases, shapefiles, ArcGIS MPK/MPKX
layers or Access spatial tables. It does not run topology validation, validate
features against authoritative boundaries, identify a CRS, repair geometries,
or reproject coordinates. Coordinate ranges are evidence for investigation,
not proof of a CRS. Do not use the provisional contract as a production
acceptance standard until it is reviewed for each TCDSE layer and study area.

The existing upload, profile, field mapping, conservative rule pass, audit
preview and CSV export remain in place. The copilot's first-release tools are
read-only. The existing deterministic rule pass remains a separate user action.

## Deployment smoke test

1. Set the four environment variables above (the API version is optional).
2. Deploy the `harmonisation-remodel` branch.
3. Open the Harmoniser page and upload a small CSV containing `longitude` and
   `latitude` columns.
4. Ask the copilot to profile the dataset.
5. Ask it to inspect spatial quality and confirm that it reports coordinate
   ranges without claiming to know the CRS.
6. Remove or invalidate the API key in a test environment and confirm that the
   UI reports a configuration/service error without changing the uploaded data.
7. Confirm that the existing field mapping, safe rules and CSV export still work.

## Next engineering increments

1. Persist workflow sessions, decisions and chat history in a durable store.
2. Add GDAL/GeoPandas-backed readers for supported spatial formats and metadata.
3. Add per-layer Gold contracts with authoritative CRS and geographic extent
   configuration.
4. Implement preview/approve/apply operations against immutable working copies.
5. Add geometry/topology validation, transformation audit and Gold report export.
