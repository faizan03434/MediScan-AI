using System.Net.Http.Headers;
using System.Text.Json;
using MediScan.Core.Interfaces;
using Microsoft.Extensions.Configuration;

namespace MediScan.Infra.External;

public sealed class FiveClassSkinResearchService : IFiveClassSkinResearchService
{
    private const int MaxImageBytes = 10 * 1024 * 1024;
    private const int MaxResponseBytes = 64 * 1024;
    private static readonly string[] ExpectedClasses =
    [
        "Eczema", "Melanoma", "Basal Cell Carcinoma (BCC)", "Melanocytic Nevus",
        "Benign Keratosis-like Lesion (BKL)"
    ];
    private const string LabelStatus = "DATASET_PROVIDED_FOLDER_LABEL_NOT_INDEPENDENTLY_VERIFIED";
    private const string Disclaimer =
        "Research-only five-class skin model output. Not a clinical diagnosis; " +
        "labels are dataset-provided and not independently clinically verified. " +
        "A qualified clinician must review this result before any clinical use.";
    private const string EndpointPath = "/api/v1/research/skin/five-class";
    private const string ResearchOnlyStatus = "research_only_human_review_required";
    private const string InvalidImageMessage =
        "The image could not be processed. Use a clear JPEG, PNG or WebP image under 10 MB.";
    private const string UnavailableMessage =
        "Five-class skin research is temporarily unavailable. Please try again later.";
    private static readonly TimeSpan RequestTimeout = TimeSpan.FromSeconds(45);
    private static readonly HashSet<string> AllowedContentTypes = new(StringComparer.OrdinalIgnoreCase)
    {
        "image/jpeg",
        "image/png",
        "image/webp"
    };

    private readonly HttpClient _http;
    private readonly string _baseUrl;
    private readonly string _apiKey;

    public FiveClassSkinResearchService(HttpClient http, IConfiguration config)
    {
        _http = http;
        var configuredApiKey = config["AiServer:ApiKey"];
        if (string.IsNullOrWhiteSpace(configuredApiKey))
            configuredApiKey = config["AI_SERVER_API_KEY"];
        _apiKey = configuredApiKey ?? string.Empty;
        var configuredUrl = config["AiServer:Url"];
        if (string.IsNullOrWhiteSpace(configuredUrl))
            configuredUrl = config["AI_SERVER_URL"];
        _baseUrl = string.IsNullOrWhiteSpace(configuredUrl)
            ? "http://localhost:8000"
            : configuredUrl.Trim();
    }

    public async Task<FiveClassSkinResult> PredictAsync(
        Stream image, string contentType, CancellationToken cancellationToken, string declaration = "synthetic")
    {
        if (image is null)
            throw new ArgumentException(InvalidImageMessage);
        var normalizedContentType = (contentType ?? string.Empty).Split(';')[0].Trim().ToLowerInvariant();
        if (!AllowedContentTypes.Contains(normalizedContentType))
            throw new ArgumentException(InvalidImageMessage);

        if (string.IsNullOrWhiteSpace(_apiKey) || _apiKey.Any(char.IsControl))
            throw new HttpRequestException(UnavailableMessage);
        ValidateBaseUrl();
        var endpoint = ResolveEndpoint();
        ResearchTransport.CheckDestination(endpoint, declaration);

        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        deadline.CancelAfter(RequestTimeout);
        using var buffered = await ReadBoundedImageAsync(image, deadline.Token);
        using var request = new HttpRequestMessage(HttpMethod.Post, endpoint)
        {
            Content = BuildMultipartContent(buffered, normalizedContentType)
        };
        request.Headers.Add("X-Research-Input", declaration);
        request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", _apiKey);

        HttpResponseMessage response;
        try
        {
            response = await _http.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, deadline.Token);
        }
        catch (OperationCanceledException)
        {
            throw;
        }
        catch (HttpRequestException)
        {
            throw new HttpRequestException(UnavailableMessage);
        }
        catch (IOException)
        {
            throw new HttpRequestException(UnavailableMessage);
        }

        using (response)
        {
            if ((int)response.StatusCode is 400 or 413 or 415 or 422)
                throw new ArgumentException(InvalidImageMessage);
            ResearchTransport.CheckResponse(response, UnavailableMessage);

            byte[] payload;
            try
            {
                payload = await ReadBoundedResponseAsync(response.Content, deadline.Token);
            }
            catch (OperationCanceledException)
            {
                throw;
            }
            catch (HttpRequestException ex) when (ex.StatusCode != System.Net.HttpStatusCode.BadGateway)
            {
                throw new HttpRequestException(UnavailableMessage);
            }
            catch (IOException)
            {
                throw new HttpRequestException(UnavailableMessage);
            }

            return ParsePayload(payload);
        }
    }

    private void ValidateBaseUrl()
    {
        if (string.IsNullOrWhiteSpace(_baseUrl))
            throw new HttpRequestException(UnavailableMessage);
        if (!Uri.TryCreate(_baseUrl.Trim(), UriKind.Absolute, out var uri)
            || uri.UserInfo.Length > 0
            || uri.Query.Length > 0
            || uri.Fragment.Length > 0
            || (uri.Scheme != Uri.UriSchemeHttp && uri.Scheme != Uri.UriSchemeHttps)
            || string.IsNullOrWhiteSpace(uri.Host))
            throw new HttpRequestException(UnavailableMessage);
    }

    private Uri ResolveEndpoint()
    {
        if (!Uri.TryCreate($"{_baseUrl.TrimEnd('/')}{EndpointPath}", UriKind.Absolute, out var endpoint)
            || string.IsNullOrWhiteSpace(endpoint.Host)
            || (endpoint.Scheme != Uri.UriSchemeHttp && endpoint.Scheme != Uri.UriSchemeHttps))
            throw new HttpRequestException(UnavailableMessage);
        return endpoint;
    }

    private static MultipartFormDataContent BuildMultipartContent(MemoryStream buffered, string contentType)
    {
        var fileName = contentType switch
        {
            "image/png" => "skin.png",
            "image/webp" => "skin.webp",
            _ => "skin.jpg"
        };
        var multipart = new MultipartFormDataContent();
        var file = new StreamContent(buffered);
        file.Headers.ContentType = new MediaTypeHeaderValue(contentType);
        multipart.Add(file, "image", fileName);
        return multipart;
    }

    private static async Task<MemoryStream> ReadBoundedImageAsync(Stream source, CancellationToken cancellationToken)
    {
        var result = new MemoryStream();
        var buffer = new byte[81920];
        long total = 0;
        try
        {
            int count;
            while ((count = await source.ReadAsync(buffer.AsMemory(), cancellationToken)) != 0)
            {
                total += count;
                if (total > MaxImageBytes)
                    throw new ArgumentException(InvalidImageMessage);
                await result.WriteAsync(buffer.AsMemory(0, count), cancellationToken);
            }
            if (total == 0)
                throw new ArgumentException(InvalidImageMessage);
            result.Position = 0;
            return result;
        }
        catch
        {
            result.Dispose();
            throw;
        }
    }

    private static async Task<byte[]> ReadBoundedResponseAsync(HttpContent content, CancellationToken cancellationToken)
    {
        if (content.Headers.ContentLength > MaxResponseBytes)
            throw InvalidContract();
        await using var stream = await content.ReadAsStreamAsync(cancellationToken);
        using var payload = new MemoryStream();
        var buffer = new byte[8192];
        int count;
        while ((count = await stream.ReadAsync(buffer.AsMemory(), cancellationToken)) != 0)
        {
            if (payload.Length + count > MaxResponseBytes)
                throw InvalidContract();
            payload.Write(buffer, 0, count);
        }
        return payload.ToArray();
    }

    private static FiveClassSkinResult ParsePayload(byte[] payload)
    {
        try
        {
            using var document = JsonDocument.Parse(payload, new JsonDocumentOptions { MaxDepth = 16 });
            return ParseResponse(document.RootElement);
        }
        catch (Exception ex) when (ex is JsonException or InvalidOperationException)
        {
            throw InvalidContract();
        }
    }

    private static FiveClassSkinResult ParseResponse(JsonElement root)
    {
        if (root.ValueKind != JsonValueKind.Object ||
            root.EnumerateObject().GroupBy(p => p.Name).Any(group => group.Count() > 1))
            throw InvalidContract();

        var predictedClass = RequireString(root, "predicted_class", 256);
        var topClass = RequireString(root, "top_class", 256);
        if (!string.Equals(predictedClass, topClass, StringComparison.Ordinal))
            throw InvalidContract();

        if (!root.TryGetProperty("class_order", out var classOrderElement)
            || classOrderElement.ValueKind != JsonValueKind.Array || classOrderElement.GetArrayLength() != ExpectedClasses.Length)
            throw InvalidContract();
        var classOrder = new List<string>();
        foreach (var item in classOrderElement.EnumerateArray())
        {
            if (item.ValueKind != JsonValueKind.String)
                throw InvalidContract();
            var className = item.GetString();
            if (string.IsNullOrWhiteSpace(className) || className.Length > 256
                || classOrder.Contains(className, StringComparer.Ordinal))
                throw InvalidContract();
            classOrder.Add(className);
        }
        if (!classOrder.SequenceEqual(ExpectedClasses, StringComparer.Ordinal))
            throw InvalidContract();

        if (!root.TryGetProperty("probabilities", out var probabilitiesElement)
            || probabilitiesElement.ValueKind != JsonValueKind.Object)
            throw InvalidContract();
        var probabilities = new Dictionary<string, double>(StringComparer.Ordinal);
        foreach (var property in probabilitiesElement.EnumerateObject())
        {
            if (string.IsNullOrWhiteSpace(property.Name) || property.Name.Length > 256
                || probabilities.ContainsKey(property.Name))
                throw InvalidContract();
            if (property.Value.ValueKind != JsonValueKind.Number
                || !property.Value.TryGetDouble(out var value)
                || !double.IsFinite(value) || value < 0 || value > 1)
                throw InvalidContract();
            probabilities.Add(property.Name, value);
        }
        if (probabilities.Count != ExpectedClasses.Length || !classOrder.All(probabilities.ContainsKey))
            throw InvalidContract();

        if (!root.TryGetProperty("top_probability", out var topProbabilityElement)
            || topProbabilityElement.ValueKind != JsonValueKind.Number
            || !topProbabilityElement.TryGetDouble(out var topProbability)
            || !double.IsFinite(topProbability) || topProbability < 0 || topProbability > 1)
            throw InvalidContract();

        double probabilitySum = 0;
        foreach (var value in probabilities.Values) probabilitySum += value;
        if (Math.Abs(probabilitySum - 1.0) > 1e-4
            || !probabilities.TryGetValue(predictedClass, out var predictedProbability)
            || predictedClass != classOrder.MaxBy(name => probabilities[name])
            || Math.Abs(predictedProbability - topProbability) > 1e-6)
            throw InvalidContract();

        if (!root.TryGetProperty("research_only", out var researchOnly)
            || researchOnly.ValueKind != JsonValueKind.True)
            throw InvalidContract();
        if (!root.TryGetProperty("clinical_approved", out var clinicalApproved)
            || clinicalApproved.ValueKind != JsonValueKind.False)
            throw InvalidContract();

        var status = RequireString(root, "status", 128);
        if (!string.Equals(status, ResearchOnlyStatus, StringComparison.Ordinal))
            throw InvalidContract();
        var disclaimer = RequireString(root, "disclaimer", 1024);
        var labelStatus = RequireString(root, "label_status", 256);

        if (labelStatus != LabelStatus || disclaimer != Disclaimer)
            throw InvalidContract();

        return new FiveClassSkinResult
        {
            PredictedClass = predictedClass,
            TopClass = topClass,
            Probabilities = classOrder.ToDictionary(name => name, name => probabilities[name], StringComparer.Ordinal),
            ClassOrder = classOrder,
            TopProbability = topProbability,
            ResearchOnly = true,
            ClinicalApproved = false,
            Status = status,
            Disclaimer = disclaimer,
            LabelStatus = labelStatus
        };
    }

    private static string RequireString(JsonElement root, string propertyName, int maximumLength)
    {
        if (!root.TryGetProperty(propertyName, out var element)
            || element.ValueKind != JsonValueKind.String)
            throw InvalidContract();
        var value = element.GetString();
        if (string.IsNullOrWhiteSpace(value) || value.Length > maximumLength)
            throw InvalidContract();
        return value;
    }

    private static HttpRequestException InvalidContract() =>
        new(UnavailableMessage, null, System.Net.HttpStatusCode.BadGateway);
}
