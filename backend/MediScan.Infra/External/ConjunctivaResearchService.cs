using System.Text.Json;
using System.Text.Json.Serialization;
using Microsoft.Extensions.Configuration;

namespace MediScan.Infra.External;

public sealed record ConjunctivaResearchResult(
    [property: JsonPropertyName("input_size")] int[] InputSize,
    [property: JsonPropertyName("bbox")] int[] BoundingBox,
    [property: JsonPropertyName("foreground_fraction")] double ForegroundFraction,
    [property: JsonPropertyName("checkpoint_sha256")] string CheckpointSha256)
{
    [JsonPropertyName("research_only")] public bool ResearchOnly => true;
    [JsonPropertyName("clinical_approved")] public bool ClinicalApproved => false;
}

public sealed class ConjunctivaResearchService(HttpClient http, IConfiguration config)
{
    public async Task<ConjunctivaResearchResult> SegmentAsync(Stream image, string media, CancellationToken ct, string declaration)
        => Parse(await ResearchTransport.SegmentAsync(http, config, "/api/v1/research/anemia/conjunctiva-roi?summary=true",
            image, media, ct, declaration));

    public static ConjunctivaResearchResult Parse(ReadOnlyMemory<byte> raw)
    {
        try
        {
            using var doc = JsonDocument.Parse(raw, new JsonDocumentOptions { MaxDepth = 3 });
            var item = doc.RootElement;
            var size = item.GetProperty("input_size").EnumerateArray().Select(v => v.GetInt32()).ToArray();
            var box = item.GetProperty("bbox").EnumerateArray().Select(v => v.GetInt32()).ToArray();
            var fraction = item.GetProperty("foreground_fraction").GetDouble();
            var pin = item.GetProperty("checkpoint_sha256").GetString();
            if (item.EnumerateObject().Count() != 6 || size.Length != 2 || box.Length != 4
                || item.GetProperty("research_only").ValueKind != JsonValueKind.True
                || item.GetProperty("clinical_approved").ValueKind != JsonValueKind.False
                || pin != "8f2eca0af12acccb6836b795b90eeb10230f064fde98f1e1aa800e46b9e320c4"
                || size.Any(side => side is < 64 or > 8000) || size[0]*size[1] > 20_000_000
                || box.Any(coord => coord < 0) || box[2] > size[0] || box[3] > size[1]
                || box[2]-box[0] < 16 || box[3]-box[1] < 16
                || !double.IsFinite(fraction) || fraction is < 0.001 or > 0.60
                || fraction*size[0]*size[1] > (box[2]-box[0])*(box[3]-box[1]) + 1e-6)
                throw ResearchTransport.Invalid();
            return new(size, box, fraction, pin);
        }
        catch (Exception ex) when (ex is InvalidOperationException or JsonException or KeyNotFoundException or FormatException)
        {
            throw ResearchTransport.Invalid();
        }
    }
}
