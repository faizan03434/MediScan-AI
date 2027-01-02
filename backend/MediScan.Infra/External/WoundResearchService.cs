using System.Text.Json;
using System.Text.Json.Serialization;
using System.Text.RegularExpressions;
using Microsoft.Extensions.Configuration;

namespace MediScan.Infra.External;

public sealed record WoundResearchResult(
    int Width, int Height,
    [property: JsonPropertyName("area_px")] int AreaPx,
    [property: JsonPropertyName("mask_status")] string MaskStatus,
    [property: JsonPropertyName("checkpoint_sha256")] string CheckpointSha256)
{
    [JsonPropertyName("research_only")]
    public bool ResearchOnly => true;
    [JsonPropertyName("clinical_approved")]
    public bool ClinicalApproved => false;
    public string? Stage => null;
    [JsonPropertyName("stage_status")]
    public string StageStatus => "unavailable";
    [JsonPropertyName("area_cm2")]
    public double? AreaCm2 => null;
    public string Status => "uncalibrated";
}

public sealed class WoundResearchService(HttpClient http, IConfiguration config)
{
    public async Task<WoundResearchResult> SegmentAsync(Stream image, string media, CancellationToken ct, string declaration)
        => Parse(await ResearchTransport.SegmentAsync(http, config, "/api/v1/research/wound/segment",
            image, media, ct, declaration));

    public static WoundResearchResult Parse(ReadOnlyMemory<byte> raw)
    {
        try
        {
            using var doc = JsonDocument.Parse(raw, new JsonDocumentOptions { MaxDepth = 3 });
            var item = doc.RootElement;
            if (item.EnumerateObject().Count() != 11
                || item.GetProperty("research_only").ValueKind != JsonValueKind.True
                || item.GetProperty("clinical_approved").ValueKind != JsonValueKind.False
                || item.GetProperty("stage").ValueKind != JsonValueKind.Null
                || item.GetProperty("stage_status").GetString() != "unavailable"
                || item.GetProperty("area_cm2").ValueKind != JsonValueKind.Null
                || item.GetProperty("status").GetString() != "uncalibrated")
                throw ResearchTransport.Invalid();
            int w = item.GetProperty("width").GetInt32(), h = item.GetProperty("height").GetInt32();
            var area = item.GetProperty("area_px").GetInt32();
            var status = item.GetProperty("mask_status").GetString();
            var pin = item.GetProperty("checkpoint_sha256").GetString();
            if (w is < 32 or > 4096 || h is < 32 or > 4096 || w*h > 8000000
                || Math.Max(w,h) > 5*Math.Min(w,h) || area < 0 || area > w*h
                || status is not ("empty" or "interior" or "border_contact")
                || (status == "empty") != (area == 0)
                || (status == "interior" && area > (w-2)*(h-2))
                || pin == null || !Regex.IsMatch(pin, @"\A[a-f0-9]{64}\z"))
                throw ResearchTransport.Invalid();
            return new(w, h, area, status, pin);
        }
        catch (Exception ex) when (ex is InvalidOperationException or JsonException or KeyNotFoundException or FormatException)
        {
            throw ResearchTransport.Invalid();
        }
    }
}
