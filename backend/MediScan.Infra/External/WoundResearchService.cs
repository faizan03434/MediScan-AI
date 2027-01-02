using System.Net.Http.Headers;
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
    private const int MaxResponse = 2048;
    private static HttpRequestException Invalid() => new("Wound research unavailable");

    public async Task<WoundResearchResult> SegmentAsync(Stream image, string media, CancellationToken ct)
    {
        var url = config["AiServer:Url"] ?? config["AI_SERVER_URL"] ?? "http://localhost:8000";
        var key = config["AiServer:ApiKey"] ?? config["AI_SERVER_API_KEY"];
        if (!Uri.TryCreate(url, UriKind.Absolute, out var host)
            || host.Scheme is not ("http" or "https") || host.UserInfo.Length != 0
            || host.Query.Length != 0 || host.Fragment.Length != 0
            || string.IsNullOrWhiteSpace(key) || key.Any(char.IsWhiteSpace) || key.Any(char.IsControl))
            throw Invalid();
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(ct);
        deadline.CancelAfter(TimeSpan.FromSeconds(45));
        using var request = new HttpRequestMessage(HttpMethod.Post, new Uri(host, "/api/v1/research/wound/segment"));
        request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", key);
        request.Headers.Add("X-Research-Input", "synthetic");
        var multipart = new MultipartFormDataContent();
        request.Content = multipart;
        var part = new StreamContent(image);
        part.Headers.ContentType = new MediaTypeHeaderValue(media);
        multipart.Add(part, "image", "fixture");
        using var response = await http.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, deadline.Token);
        if ((int)response.StatusCode is 400 or 413 or 415 or 422)
            throw new ArgumentException("Image rejected");
        if ((int)response.StatusCode != 200 || response.Content.Headers.ContentLength > MaxResponse
            || response.Content.Headers.ContentType?.MediaType != "application/json")
            throw Invalid();
        await using var stream = await response.Content.ReadAsStreamAsync(deadline.Token);
        var buffer = new byte[MaxResponse + 1];
        var length = await stream.ReadAtLeastAsync(buffer, buffer.Length, false, deadline.Token);
        if (length > MaxResponse) throw Invalid();
        return Parse(buffer.AsMemory(0, length));
    }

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
                throw Invalid();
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
                throw Invalid();
            return new(w, h, area, status, pin);
        }
        catch (Exception ex) when (ex is InvalidOperationException or JsonException or KeyNotFoundException or FormatException)
        {
            throw Invalid();
        }
    }
}
