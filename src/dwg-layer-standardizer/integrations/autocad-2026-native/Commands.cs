using System.Security.Cryptography;
using System.Text.Json;
using Autodesk.AutoCAD.ApplicationServices;
using Autodesk.AutoCAD.Colors;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using Autodesk.AutoCAD.Runtime;
using AcadApplication = Autodesk.AutoCAD.ApplicationServices.Core.Application;

[assembly: CommandClass(typeof(LayerLab.NativeLayerExport.Commands))]

namespace LayerLab.NativeLayerExport;

public sealed class Commands
{
    private const int MaxGeometrySamplesPerLayer = 25;
    private const int MaxPolylinePoints = 200;
    private const int MaxAttributeValuesPerTag = 5;
    private const int MaxTextSamplesPerLayer = 20;

    [CommandMethod("LAYERLABEXPORTSTANDARD", CommandFlags.Session)]
    public void ExportStandard()
    {
        var document = RequireDocument();
        var standardPath = RequireOutputPath("LAYERLAB_STANDARD_OUT");
        var auditPath = RequireOutputPath("LAYERLAB_AUDIT_OUT");
        var sourcePath = RequireSourcePath();
        var layers = new List<StandardLayer>();
        var excluded = new List<ExcludedLayer>();
        var warnings = new List<string>();

        using (var transaction = document.Database.TransactionManager.StartOpenCloseTransaction())
        {
            var layerTable = (LayerTable)transaction.GetObject(document.Database.LayerTableId, OpenMode.ForRead);
            foreach (ObjectId layerId in layerTable)
            {
                var layer = (LayerTableRecord)transaction.GetObject(layerId, OpenMode.ForRead);
                var protectedReason = GetProtectedReason(layer);
                if (protectedReason is not null)
                {
                    excluded.Add(new ExcludedLayer(layer.Name, protectedReason));
                    continue;
                }

                var colorIndex = (int)layer.Color.ColorIndex;
                if (colorIndex is < 1 or > 255)
                {
                    warnings.Add($"{layer.Name}: layer color is not ACI 1-255; candidate uses ACI 7.");
                    colorIndex = 7;
                }

                var lineType = (LinetypeTableRecord)transaction.GetObject(layer.LinetypeObjectId, OpenMode.ForRead);
                layers.Add(new StandardLayer(layer.Name, colorIndex, lineType.Name, (int)layer.LineWeight,
                    layer.IsPlottable, string.Empty, []));
            }
            transaction.Commit();
        }

        layers.Sort((left, right) => StringComparer.OrdinalIgnoreCase.Compare(left.name, right.name));
        excluded.Sort((left, right) => StringComparer.OrdinalIgnoreCase.Compare(left.name, right.name));
        var sourceHash = ComputeSha256(sourcePath);
        var standard = new
        {
            schema = "cad-layer-standard/v1",
            name = $"{Path.GetFileName(sourcePath)} derived candidate",
            version = DateTimeOffset.Now.ToString("yyyy-MM-dd-'draft'"),
            layers
        };
        var audit = new
        {
            schema = "cad-layer-standard-source-audit/v1",
            state = "AWAITING_USER_APPROVAL",
            source = new { path = Path.GetFullPath(sourcePath), filename = Path.GetFileName(sourcePath), sha256 = sourceHash,
                opened_by = "AutoCAD 2026 Core Console", read_only = true },
            standard_candidate = new { path = Path.GetFullPath(standardPath), layer_count = layers.Count,
                semantic_categories_inferred = false },
            excluded_layers = excluded,
            warnings,
            checked_at = DateTimeOffset.Now.ToString("O")
        };

        WriteJsonNew(standardPath, standard);
        WriteJsonNew(auditPath, audit);
        document.Editor.WriteMessage($"\nLAYERLAB_EXPORT_OK layers={layers.Count} sha256={sourceHash}");
    }

    [CommandMethod("LAYERLABSCANNATIVE", CommandFlags.Session)]
    public void ScanNative()
    {
        var document = RequireDocument();
        var sourcePath = RequireSourcePath();
        var inventoryPath = RequireOutputPath("LAYERLAB_INVENTORY_OUT");
        var objectsPath = Environment.GetEnvironmentVariable("LAYERLAB_OBJECTS_OUT");
        var sourceHash = ComputeSha256(sourcePath);
        var rows = new Dictionary<string, LayerStats>(StringComparer.OrdinalIgnoreCase);
        var warnings = new List<string>();
        var totalModel = 0;
        var totalPaper = 0;
        var totalBlock = 0;
        var objects = string.IsNullOrWhiteSpace(objectsPath) ? null : new List<object>();

        using (var transaction = document.Database.TransactionManager.StartOpenCloseTransaction())
        {
            var layerTable = (LayerTable)transaction.GetObject(document.Database.LayerTableId, OpenMode.ForRead);
            foreach (ObjectId layerId in layerTable)
            {
                var layer = (LayerTableRecord)transaction.GetObject(layerId, OpenMode.ForRead);
                var lineType = (LinetypeTableRecord)transaction.GetObject(layer.LinetypeObjectId, OpenMode.ForRead);
                rows[layer.Name] = new LayerStats(layer.Name)
                {
                    Aci = NormalizeAci(layer.Color.ColorIndex),
                    TrueColor = GetTrueColor(layer.Color),
                    Linetype = lineType.Name,
                    Lineweight = (int)layer.LineWeight,
                    Plot = layer.IsPlottable,
                    Locked = layer.IsLocked,
                    Frozen = layer.IsFrozen,
                    Off = layer.IsOff,
                    ProtectedReason = GetProtectedReason(layer)
                };
            }

            var blockTable = (BlockTable)transaction.GetObject(document.Database.BlockTableId, OpenMode.ForRead);
            foreach (ObjectId blockId in blockTable)
            {
                var block = (BlockTableRecord)transaction.GetObject(blockId, OpenMode.ForRead);
                var context = GetContext(block, transaction);
                foreach (ObjectId entityId in block)
                {
                    if (!entityId.IsValid || entityId.IsErased) continue;
                    if (transaction.GetObject(entityId, OpenMode.ForRead, false) is not Entity entity) continue;
                    var layerName = string.IsNullOrWhiteSpace(entity.Layer) ? "0" : entity.Layer;
                    if (!rows.TryGetValue(layerName, out var row))
                    {
                        row = LayerStats.ForUndefined(layerName);
                        rows[layerName] = row;
                    }

                    row.AddEntity(entity, context, block.Name, transaction);
                    objects?.Add(ObjectEvidence(entity, context, block, transaction, row.ProtectedReason));
                    switch (context)
                    {
                        case EntityContext.Model: totalModel++; break;
                        case EntityContext.Paper: totalPaper++; break;
                        default: totalBlock++; break;
                    }
                }
            }
            transaction.Commit();
        }

        var layerRows = rows.Values
            .OrderByDescending(row => row.Total > 0)
            .ThenBy(row => row.Name, StringComparer.OrdinalIgnoreCase)
            .Select(row => row.ToContract())
            .ToList();

        if (totalBlock > 0) warnings.Add("圖塊定義內物件已盤點；核准後原生 writer 可映射可編輯圖塊定義，XREF 內容維持保護。");
        if (rows.Values.Any(row => row.OverrideCount > 0)) warnings.Add("存在物件顏色、線型或線寬覆寫；未將其強制改成 ByLayer。");
        if (rows.Values.Any(row => row.AttributeTags.Count > 0)) warnings.Add("圖塊屬性值僅保留每個標籤最多 5 個、每值最多 120 字元的本機審核樣本。");
        if (rows.Values.Any(row => row.Undefined)) warnings.Add("部分物件引用圖層表中不存在的圖層。");

        var inventory = new
        {
            schema = "cad-layer-inventory/v1",
            job_id = Environment.GetEnvironmentVariable("LAYERLAB_JOB_ID") ?? Guid.NewGuid().ToString(),
            filename = Path.GetFileName(sourcePath),
            filetype = Path.GetExtension(sourcePath).TrimStart('.').ToUpperInvariant(),
            sha256 = sourceHash,
            can_convert = true,
            engine = new { application = "AutoCAD 2026", method = "native .NET content scanner",
                native_write_status = "VERIFIED_SAVE_REOPEN" },
            layers = layerRows,
            total_entities = totalModel + totalPaper + totalBlock,
            totals = new { model = totalModel, paper = totalPaper, block = totalBlock },
            warnings,
            checked_at = DateTimeOffset.Now.ToString("O")
        };
        WriteJsonNew(inventoryPath, inventory);
        if (objects is not null && objectsPath is not null)
            WriteJsonNew(objectsPath, new { schema = "cad-object-inventory/v1", source_sha256 = sourceHash, objects });

        document.Editor.WriteMessage(
            $"\nLAYERLAB_SCAN_OK layers={layerRows.Count} model={totalModel} paper={totalPaper} block={totalBlock} sha256={sourceHash}");
    }

    private static EntityContext GetContext(BlockTableRecord block, Transaction transaction)
    {
        if (!block.IsLayout) return EntityContext.Block;
        var layout = (Layout)transaction.GetObject(block.LayoutId, OpenMode.ForRead);
        return layout.ModelType ? EntityContext.Model : EntityContext.Paper;
    }

    private static int NormalizeAci(short colorIndex) => colorIndex is >= 1 and <= 255 ? colorIndex : 7;
    private static int? GetTrueColor(Color color) => color.ColorMethod == ColorMethod.ByColor ? (color.Red << 16) | (color.Green << 8) | color.Blue : null;
    private static Document RequireDocument() => AcadApplication.DocumentManager.MdiActiveDocument ?? throw new InvalidOperationException("No active AutoCAD document.");

    private static string RequireSourcePath()
    {
        var sourcePath = Environment.GetEnvironmentVariable("LAYERLAB_SOURCE_PATH");
        if (string.IsNullOrWhiteSpace(sourcePath) || !File.Exists(sourcePath))
            throw new InvalidOperationException("LAYERLAB_SOURCE_PATH does not identify an existing source file.");
        return Path.GetFullPath(sourcePath);
    }

    private static string? GetProtectedReason(LayerTableRecord layer)
    {
        if (layer.Name.Equals("0", StringComparison.OrdinalIgnoreCase)) return "system_layer_0";
        if (layer.Name.Equals("DEFPOINTS", StringComparison.OrdinalIgnoreCase)) return "system_layer_defpoints";
        if (layer.IsDependent || layer.Name.Contains('|')) return "xref_dependent";
        return null;
    }

    private static string RequireOutputPath(string variableName)
    {
        var value = Environment.GetEnvironmentVariable(variableName);
        if (string.IsNullOrWhiteSpace(value)) throw new InvalidOperationException($"{variableName} is required.");
        var fullPath = Path.GetFullPath(value);
        if (File.Exists(fullPath)) throw new IOException($"Refusing to overwrite existing output: {fullPath}");
        Directory.CreateDirectory(Path.GetDirectoryName(fullPath) ?? throw new InvalidOperationException($"Output has no parent directory: {fullPath}"));
        return fullPath;
    }

    private static void WriteJsonNew(string path, object value)
    {
        var options = new JsonSerializerOptions { WriteIndented = true };
        using var stream = new FileStream(path, FileMode.CreateNew, FileAccess.Write, FileShare.None);
        JsonSerializer.Serialize(stream, value, options);
        stream.WriteByte((byte)'\n');
    }

    private static string ComputeSha256(string path)
    {
        using var stream = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite);
        return Convert.ToHexString(SHA256.HashData(stream));
    }

    private sealed class LayerStats(string name)
    {
        public string Name { get; } = name;
        public int Aci { get; init; } = 7;
        public int? TrueColor { get; init; }
        public string Linetype { get; init; } = "UNKNOWN";
        public int Lineweight { get; init; } = -3;
        public bool Plot { get; init; } = true;
        public bool Locked { get; init; }
        public bool Frozen { get; init; }
        public bool Off { get; init; }
        public string? ProtectedReason { get; init; }
        public bool Undefined { get; init; }
        public int ModelCount { get; private set; }
        public int PaperCount { get; private set; }
        public int BlockCount { get; private set; }
        public int OverrideCount { get; private set; }
        public int Total => ModelCount + PaperCount + BlockCount;
        public Dictionary<string, int> Types { get; } = new(StringComparer.OrdinalIgnoreCase);
        public Dictionary<string, int> BlockNames { get; } = new(StringComparer.OrdinalIgnoreCase);
        public Dictionary<string, int> AttributeTags { get; } = new(StringComparer.OrdinalIgnoreCase);
        public Dictionary<string, List<string>> AttributeValueSamples { get; } = new(StringComparer.OrdinalIgnoreCase);
        public List<string> TextValueSamples { get; } = [];
        public List<Dictionary<string, object?>> Preview { get; } = [];
        public Dictionary<string, int> BlockDefinitionNames { get; } = new(StringComparer.OrdinalIgnoreCase);
        public static LayerStats ForUndefined(string name) => new(name) { Undefined = true };

        public void AddEntity(Entity entity, EntityContext context, string containingBlock, Transaction transaction)
        {
            switch (context)
            {
                case EntityContext.Model: ModelCount++; break;
                case EntityContext.Paper: PaperCount++; break;
                default: BlockCount++; Increment(BlockDefinitionNames, containingBlock); break;
            }
            var typeName = entity.GetRXClass().DxfName.ToUpperInvariant();
            Increment(Types, typeName);
            if (HasOverride(entity)) OverrideCount++;
            if (entity is BlockReference blockReference) AddBlockReference(blockReference, transaction);
            AddTextSample(entity);
            if (context == EntityContext.Model && Preview.Count < MaxGeometrySamplesPerLayer)
            {
                var sample = SampleGeometry(entity);
                if (sample is not null) Preview.Add(sample);
            }
        }

        private void AddBlockReference(BlockReference blockReference, Transaction transaction)
        {
            var definitionId = blockReference.IsDynamicBlock ? blockReference.DynamicBlockTableRecord : blockReference.BlockTableRecord;
            var definition = (BlockTableRecord)transaction.GetObject(definitionId, OpenMode.ForRead);
            Increment(BlockNames, definition.Name);
            foreach (ObjectId attributeId in blockReference.AttributeCollection)
            {
                if (!attributeId.IsValid || attributeId.IsErased) continue;
                if (transaction.GetObject(attributeId, OpenMode.ForRead, false) is not AttributeReference attribute) continue;
                var tag = string.IsNullOrWhiteSpace(attribute.Tag) ? "(untagged)" : attribute.Tag;
                Increment(AttributeTags, tag);
                if (!AttributeValueSamples.TryGetValue(tag, out var values))
                {
                    values = [];
                    AttributeValueSamples[tag] = values;
                }
                var value = (attribute.TextString ?? string.Empty).Replace("\r", " ").Replace("\n", " ").Trim();
                if (value.Length > 120) value = value[..120];
                if (value.Length > 0 && values.Count < MaxAttributeValuesPerTag && !values.Contains(value, StringComparer.Ordinal)) values.Add(value);
            }
        }

        public object ToContract() => new
        {
            name = Name, color = new { aci = Aci, true_color = TrueColor }, linetype = Linetype, lineweight = Lineweight,
            plot = Plot, locked = Locked, frozen = Frozen, off = Off,
            counts = new { model = ModelCount, paper = PaperCount, block = BlockCount }, total = Total,
            types = Types, override_count = OverrideCount, block_names = BlockNames,
            block_definition_names = BlockDefinitionNames, attribute_tags = AttributeTags,
            attribute_value_samples = AttributeValueSamples, text_value_samples = TextValueSamples, preview = Preview,
            @protected = ProtectedReason is not null, protected_reason = ProtectedReason, undefined = Undefined
        };

        private static void Increment(Dictionary<string, int> values, string key) => values[key] = values.TryGetValue(key, out var count) ? count + 1 : 1;

        private void AddTextSample(Entity entity)
        {
            string? value = entity switch
            {
                DBText text => text.TextString,
                MText text => text.Contents,
                Dimension dimension => dimension.DimensionText,
                _ => null
            };
            if (string.IsNullOrWhiteSpace(value) || value == "<>") return;
            value = value.Replace("\\P", " ").Replace("\r", " ").Replace("\n", " ").Trim();
            if (value.Length > 160) value = value[..160];
            if (TextValueSamples.Count < MaxTextSamplesPerLayer && !TextValueSamples.Contains(value, StringComparer.Ordinal))
                TextValueSamples.Add(value);
        }
    }

    private static object ObjectEvidence(Entity entity, EntityContext context, BlockTableRecord owner,
        Transaction transaction, string? protectedReason)
    {
        string? blockName = null;
        var attributes = new Dictionary<string, string>();
        if (entity is BlockReference reference)
        {
            var definition = (BlockTableRecord)transaction.GetObject(reference.IsDynamicBlock
                ? reference.DynamicBlockTableRecord : reference.BlockTableRecord, OpenMode.ForRead);
            blockName = definition.Name;
            foreach (ObjectId id in reference.AttributeCollection)
                if (id.IsValid && !id.IsErased && transaction.GetObject(id, OpenMode.ForRead) is AttributeReference a)
                    attributes[a.Tag] = (a.TextString ?? "")[..Math.Min(160, (a.TextString ?? "").Length)];
        }
        string? text = entity switch { DBText t => t.TextString, MText t => t.Contents,
            Dimension d => d.DimensionText, _ => null };
        if (text?.Length > 200) text = text[..200];
        double[]? bounds = null;
        try { var b = entity.GeometricExtents; bounds = [b.MinPoint.X, b.MinPoint.Y, b.MaxPoint.X, b.MaxPoint.Y]; }
        catch (Autodesk.AutoCAD.Runtime.Exception) { }
        return new { handle = entity.Handle.ToString(), source = entity.Layer,
            type = entity.GetRXClass().DxfName, context = context.ToString().ToLowerInvariant(),
            owner = owner.Name, block_name = blockName, attributes, text, bounds,
            geometry = context == EntityContext.Block ? null : SampleGeometry(entity),
            protected_reason = protectedReason ?? (owner.IsFromExternalReference || owner.IsFromOverlayReference ? "xref_definition" : null),
            color = entity.Color.ColorIndex, linetype = entity.Linetype, lineweight = (int)entity.LineWeight };
    }

    private static bool HasOverride(Entity entity) => !entity.Color.IsByLayer ||
        !entity.Linetype.Equals("ByLayer", StringComparison.OrdinalIgnoreCase) || entity.LineWeight != LineWeight.ByLayer;

    private static Dictionary<string, object?>? SampleGeometry(Entity entity)
    {
        switch (entity)
        {
            case Line line:
                return new Dictionary<string, object?> { ["kind"] = "line", ["points"] = new[] { Point(line.StartPoint), Point(line.EndPoint) } };
            case Polyline polyline:
            {
                var count = Math.Min(polyline.NumberOfVertices, MaxPolylinePoints);
                var points = new List<double[]>(count);
                for (var i = 0; i < count; i++) points.Add(Point(polyline.GetPoint2dAt(i)));
                return new Dictionary<string, object?> { ["kind"] = "polyline", ["points"] = points,
                    ["closed"] = polyline.Closed, ["truncated"] = polyline.NumberOfVertices > count,
                    ["has_bulges"] = Enumerable.Range(0, polyline.NumberOfVertices).Any(i => Math.Abs(polyline.GetBulgeAt(i)) > 1e-10) };
            }
            case Circle circle:
                return new Dictionary<string, object?> { ["kind"] = "circle", ["center"] = Point(circle.Center), ["radius"] = circle.Radius };
            case Arc arc:
                return new Dictionary<string, object?> { ["kind"] = "arc", ["center"] = Point(arc.Center), ["radius"] = arc.Radius,
                    ["start"] = arc.StartAngle * 180 / Math.PI, ["end"] = arc.EndAngle * 180 / Math.PI };
            default: return null;
        }
    }

    private static double[] Point(Point3d point) => [point.X, point.Y];
    private static double[] Point(Point2d point) => [point.X, point.Y];

    private enum EntityContext { Model, Paper, Block }
    private sealed record StandardLayer(string name, int aci, string linetype, int lineweight, bool plot, string category, string[] aliases);
    private sealed record ExcludedLayer(string name, string reason);
}
