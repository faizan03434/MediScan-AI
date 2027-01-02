using System.Net;
using System.Net.Http.Headers;
using Microsoft.Extensions.Configuration;

namespace MediScan.Infra.External;

internal static class ResearchTransport
{
    private const int MaxResponse = 2048;

    internal static void CheckDestination(Uri uri, string declaration)
    {
        if (declaration == "authorized-research" && !uri.IsLoopback && uri.Scheme != Uri.UriSchemeHttps)
            throw new HttpRequestException("Use a secure research endpoint", null, HttpStatusCode.Forbidden);
    }

    internal static void CheckResponse(HttpResponseMessage response, string message)
    {
        if (response.StatusCode == HttpStatusCode.OK) return;
        HttpStatusCode? reason = response.StatusCode switch
        {
            HttpStatusCode.ServiceUnavailable when response.Headers.TryGetValues("X-Research-Error", out var errors)
                && errors.SequenceEqual(["model-unavailable"]) => HttpStatusCode.FailedDependency,
            HttpStatusCode.Forbidden => HttpStatusCode.Forbidden,
            _ => null
        };
        throw new HttpRequestException(message, null, reason);
    }

    internal static HttpRequestException Invalid() => new("Invalid research response", null, HttpStatusCode.BadGateway);

    internal static async Task<ReadOnlyMemory<byte>> SegmentAsync(HttpClient http, IConfiguration config,
        string endpoint, Stream image, string media, CancellationToken ct, string declaration)
    {
        var url = config["AiServer:Url"] ?? config["AI_SERVER_URL"] ?? "http://localhost:8000";
        var key = config["AiServer:ApiKey"] ?? config["AI_SERVER_API_KEY"];
        if (!Uri.TryCreate(url, UriKind.Absolute, out var host)
            || host.Scheme is not ("http" or "https") || host.UserInfo.Length != 0
            || host.Query.Length != 0 || host.Fragment.Length != 0
            || string.IsNullOrWhiteSpace(key) || key.Any(char.IsWhiteSpace) || key.Any(char.IsControl))
            throw new HttpRequestException("Research unavailable");
        CheckDestination(host, declaration);
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(ct);
        deadline.CancelAfter(TimeSpan.FromSeconds(45));
        using var request = new HttpRequestMessage(HttpMethod.Post, new Uri(host, endpoint));
        request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", key);
        request.Headers.Add("X-Research-Input", declaration);
        var multipart = new MultipartFormDataContent();
        request.Content = multipart;
        var part = new StreamContent(image);
        part.Headers.ContentType = new MediaTypeHeaderValue(media);
        multipart.Add(part, "image", "fixture");
        using var response = await http.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, deadline.Token);
        if ((int)response.StatusCode is 400 or 413 or 415 or 422)
            throw new ArgumentException("Image rejected");
        CheckResponse(response, "Research unavailable");
        if (response.Content.Headers.ContentLength > MaxResponse
            || response.Content.Headers.ContentType?.MediaType != "application/json")
            throw Invalid();
        await using var stream = await response.Content.ReadAsStreamAsync(deadline.Token);
        var buffer = new byte[MaxResponse + 1];
        var length = await stream.ReadAtLeastAsync(buffer, buffer.Length, false, deadline.Token);
        if (length > MaxResponse) throw Invalid();
        return buffer.AsMemory(0, length);
    }
}
