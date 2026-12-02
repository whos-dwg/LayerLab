# AutoCAD 2026 native DWG adapter

This adapter scans and standardizes native DWG files through AutoCAD 2026 Core Console. It never converts DWG through DXF and never overwrites the source.

LayerLab's scan, conversion and DWS runners share a Windows mutex per user. A busy adapter declines the next operation so callers can retry. Core Console publishes each completed native stage through its own marker after the write finishes. The runner uses the recorded AutoCAD profile and original value to reconcile temporary `TRUSTEDPATHS` changes after an interrupted Core Console stage.

## Capabilities

- full layer-table and content summary across model, paper, and block-definition contexts;
- opt-in native object evidence in `objects.json`;
- content-based mapping suggestions with explicit evidence;
- protected handling for `0`, `DEFPOINTS`, and XREF-dependent layers;
- native layer creation/property conformance and entity layer reassignment;
- mapping inside editable block definitions while preserving XREF definitions;
- authoritative verification of owning `Dimension` entities while excluding AutoCAD-regenerated `*D` display caches from reopen traversal;
- preservation of entity color, linetype, and lineweight overrides;
- staged three-process Save/Reopen verification and source SHA-256 protection.

## Scan

```powershell
.\run-native-scan.ps1 -Source input.dwg -Standard standard.json -OutFolder new-scan-folder
```

Provide `-Standard` to write a UTF-8 `*.native.suggestions.json` sidecar using the same Python scorer as the workbench. The scanner checks `LAYERLAB_PYTHON`, the package virtual environment, the repository-root virtual environment, then Python on PATH. Omit `-Standard` to produce native evidence only. Use `-IncludeObjects` when individual objects are needed.

### Environment settings

| Variable | Default | Used for |
|---|---|---|
| `LAYERLAB_AUTOCAD_ROOT` | `Autodesk\AutoCAD 2026` under Program Files | Core Console and desktop binaries, Laytrans, and .NET build references |
| `LAYERLAB_AUTOCAD_LANGUAGE` | `cht` | Core Console `/l` language |
| `LAYERLAB_AUTOCAD_PROGID` | `AutoCAD.Application.25.1` | Desktop COM binding for DWS |
| `LAYERLAB_PYTHON` | Auto-detected | Python executable for standalone scan suggestions |

Use an absolute installation path for `LAYERLAB_AUTOCAD_ROOT`. The desktop loader checks the major and minor version in the configured ProgID, with `25.1` as the default for an unversioned ProgID. The supported and tested installation is AutoCAD 2026 with the update required by the adapter's .NET target.

## Convert after human approval

```powershell
.\run-native-convert.ps1 `
  -Source input.dwg `
  -Mapping approved-mapping.json `
  -Standard standard.json `
  -OutFolder new-output-folder
```

The mapping must cover every source layer exactly once with `map` or `keep`, be bound to the source SHA-256, and keep protected layers unchanged. The output folder must not already exist.

The first AutoCAD process captures an immutable pre-write signature, applies the approved mapping to its throwaway active document, and writes a new DWG plus the expected entity/layer state without overwriting the source. Editable block definitions are mapped and XREF definitions are preserved. AutoCAD-generated `*D` dimension anonymous blocks are not edited directly because AutoCAD regenerates those derived caches (and therefore their handles and internal cache layers) from the owning Dimension and DimStyle. The writer deliberately does not purge or perform another full traversal of the heavily mutated in-memory database: AutoCAD 2026 can access-violate on large drawings with thousands of anonymous blocks during that work.

A second AutoCAD process reopens the stable written copy and removes only the bounded set of mapped source layers that should no longer be referenced. It deliberately avoids `Database.Purge`: on large vendor drawings AutoCAD 2026 can access-violate while that API walks the complete hard-reference graph. Each candidate is erased individually; AutoCAD rejects any remaining hard reference and the conversion fails closed. A source name is retained when it is also a target, is protected, is an identity mapping, or is required by an explicit object-level keep decision. A third AutoCAD process then reopens the exact cleaned output and authoritatively verifies ordinary/editable entities—including every owning `Dimension` object—by exact handle, type, layer, count, non-layer signature, and absence of the removable source layers. Regenerated `*D` entities are derived display caches rather than source-of-truth drawing objects; the third process deliberately skips their contents because opening thousands of regenerated cache entities can access-violate AutoCAD 2026. The immutable source snapshot still records their pre-write count and signatures for diagnostics, but PASS depends on the authoritative owning objects, target-layer properties, removed-source-layer check, source hash, and output hash. Failure removes the unverified DWG.

The verification signature includes explicit entity RGB, line endpoints, arc and circle parameters, ellipse axes, block orientation, and lightweight-polyline geometry. For polylines it compares count, closure, plane and up to 32 evenly spaced vertices with bulges and widths. Geometry uses the existing 0.000001 drawing-unit normalization. Generated dimension display cache handling is unchanged.

## Optional reusable DWS

After the primary DWG has passed Save/Reopen validation, the adapter can create a separate AutoCAD Layer Translator mapping:

```powershell
.\run-native-dws.ps1 `
  -Source input.dwg `
  -VerifiedDwg verified-output\input_standardized.dwg `
  -Mapping approved-mapping.json `
  -Standard approved-standard.json `
  -OutFolder verified-output
```

This optional stage first tries to attach to an idle running AutoCAD 2026 desktop session because `Laytrans.arx` cannot be loaded by Core Console. When an idle matching session is reachable via COM, the loader records the user's active document, opens only a disposable source copy beside the source so relative references retain their base path, invokes `acet-laytrans` with the generated DWS, saves the copy, closes it, and restores the original active document without saving or closing it. If no idle AutoCAD 2026 session can be attached (for example, AutoCAD is not running, is busy with an active command, or is isolated by a different Windows desktop or elevation level), the loader automatically launches an owned minimized standalone `acad.exe` process in the background against the disposable copy, runs `acet-laytrans` + `_.QSAVE`, waits for exit, and forcefully terminates only that owned process in `finally` if it stalls or times out. A fresh Core Console process then removes only approved mapped-source layers that still exist on the disposable translated copy, without Database.Purge; a separate new Core Console process reopens that cleaned copy and verifies authoritative entity handles, expected layers, removed source layers, target properties, counts, and non-layer signatures while excluding regenerated `*D` display caches from traversal. Only a report with `actual_autocad_load: true` makes the DWS downloadable. Failure removes the unverified DWS and never changes the already verified primary DWG.

The desktop loader tolerates a Start-page-only session with no open document. If a document is open, it must be idle and is restored afterward. AutoCAD may temporarily reject COM automation while its UI thread is busy; the loader retries only `RPC_E_CALL_REJECTED` and `RPC_E_SERVERCALL_RETRYLATER` for a bounded interval. Other COM failures still stop immediately.

Layer Translator DWS files represent whole-layer mappings only. If the approved conversion contains object-level exceptions, the adapter fails the optional DWS stage and retains the verified primary DWG as the authoritative result.


## Build dependencies

The .NET 10 adapter requires AutoCAD 2026 Update 1.2 or later; earlier 2026 updates host .NET 8 and are not validated by this build.

The `net10.0-windows` adapter explicitly references `Microsoft.WindowsDesktop.App`, matching the desktop assemblies referenced by AutoCAD. Build with `dotnet build -c Release --no-incremental -warnaserror` to detect unresolved assembly conflicts; warnings are not suppressed.

The DWS `-Mapping` argument must point to the original approved-mapping.json used for conversion, not the generated mapping.json execution receipt. The workbench supplies this original input automatically.
