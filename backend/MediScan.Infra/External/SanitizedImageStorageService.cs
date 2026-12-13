using System.Net;
using System.Net.Http.Headers;
using MediScan.Core.Interfaces;
using Microsoft.Extensions.Configuration;
using Microsoft.Extensions.Logging;

namespace MediScan.Infra.External;

// Raw medical images must never bypass validation/normalization.
public sealed class SanitizedImageStorageService : IStorageService
{
    private readonly IStorageService _inner;
    private readonly HttpClient _http;
    private readonly IConfiguration _config;
    private readonly ILogger<SanitizedImageStorageService> _logger;

    public SanitizedImageStorageService(IStorageService inner, HttpClient http, IConfiguration config,
        ILogger<SanitizedImageStorageService> logger)
        => (_inner, _http, _config, _logger) = (inner, http, config, logger);

    // Kept for callers/tests that construct the wrapper without a logger.
    public SanitizedImageStorageService(IStorageService inner, HttpClient http, IConfiguration config)
        : this(inner, http, config, Microsoft.Extensions.Logging.Abstractions.NullLogger<SanitizedImageStorageService>.Instance) { }

    public async Task<(string Url, string BlobName)> UploadAsync(Stream stream, string fileName, string contentType, string folder = "scans")
    {
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(30));
        if (!new[] { "image/jpeg", "image/png", "image/webp" }.Contains(contentType.ToLowerInvariant()))
            throw new ArgumentException("JPEG, PNG or WebP required.");
        var originalPosition = stream.CanSeek ? stream.Position : (long?)null;
        using var input = await ReadBounded(stream, 10 * 1024 * 1024);
        if (originalPosition.HasValue) stream.Position = originalPosition.Value;

        var baseUrl = _config["AiServer:Url"]?.TrimEnd('/')
            ?? throw new InvalidOperationException("AI image-processing URL is not configured.");
        using var request = new HttpRequestMessage(HttpMethod.Post, $"{baseUrl}/api/v1/images/normalize");
        request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", _config["AiServer:ApiKey"]);
        using var multipart = new MultipartFormDataContent();
        var content = new StreamContent(input); content.Headers.ContentType = new MediaTypeHeaderValue(contentType);
        multipart.Add(content, "image", "photo"); request.Content = multipart;

        HttpResponseMessage response;
        try
        {
            response = await _http.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, deadline.Token);
        }
        catch (Exception ex) when (ex is HttpRequestException or OperationCanceledException)
        {
            _logger.LogWarning("Photo normalization dependency AI image service could not be reached ({FailureType}); photo was not stored.", ex.GetType().Name);
            throw new PhotoUploadUnavailableException(PhotoUploadStage.Normalization, ex);
        }
        using (response)
        {
            if (!response.IsSuccessStatusCode)
                _logger.LogWarning("Photo normalization dependency AI image service returned HTTP {StatusCode}; photo was not stored.", (int)response.StatusCode);
            if ((int)response.StatusCode is 400 or 413 or 415 or 422)
                throw new ArgumentException("Photo could not be validated. Choose a smaller, clear JPEG, PNG or WebP image.");
            if (!response.IsSuccessStatusCode)
                throw new PhotoUploadUnavailableException(PhotoUploadStage.Normalization,
                    new HttpRequestException($"Image processor returned HTTP {(int)response.StatusCode}.", null, response.StatusCode));
            if (response.Content.Headers.ContentType?.MediaType != "image/png")
                throw new HttpRequestException("Unexpected photo processor response.");

            await using var body = await response.Content.ReadAsStreamAsync(deadline.Token);
            using var normalized = await ReadBounded(body, 15 * 1024 * 1024, deadline.Token);
            byte[] signature = [137, 80, 78, 71, 13, 10, 26, 10];
            if (normalized.Length < 8 || !normalized.GetBuffer().AsSpan(0, 8).SequenceEqual(signature))
                throw new HttpRequestException("Invalid photo processor response.");

            try
            {
                var stored = await _inner.UploadAsync(normalized,
                    Path.ChangeExtension(Path.GetFileName(fileName), ".png"), "image/png", folder);
                _logger.LogInformation("Sanitized photo stored using backend {StorageBackend}.", _inner.GetType().Name);
                return ($"/api/v1/media/{stored.BlobName}", stored.BlobName);
            }
            catch (Exception ex) when (ex is not ArgumentException and not UnauthorizedAccessException)
            {
                _logger.LogError("Configured photo storage backend {StorageBackend} failed ({FailureType}).",
                    _inner.GetType().Name, ex.GetType().Name);
                throw new PhotoUploadUnavailableException(PhotoUploadStage.Storage, ex);
            }
        }
    }

    private static async Task<MemoryStream> ReadBounded(Stream source, int limit, CancellationToken cancellationToken = default)
    {
        var result = new MemoryStream(); var buffer = new byte[81920];
        try
        {
            int count;
            while ((count = await source.ReadAsync(buffer, cancellationToken)) != 0)
            {
                if (result.Length + count > limit) throw new ArgumentException("Photo exceeds processing size limit.");
                await result.WriteAsync(buffer.AsMemory(0, count), cancellationToken);
            }
            if (result.Length == 0) throw new ArgumentException("Photo is empty.");
            result.Position = 0; return result;
        }
        catch { result.Dispose(); throw; }
    }

    public Task DeleteAsync(string blobName) => _inner.DeleteAsync(blobName);
    public Task<Stream> DownloadAsync(string blobName) => _inner.DownloadAsync(blobName);
}
