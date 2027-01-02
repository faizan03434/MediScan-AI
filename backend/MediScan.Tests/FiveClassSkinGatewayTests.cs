using System.Net;
using System.Reflection;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;
using MediScan.API.Controllers;
using MediScan.Core.DTOs.Common;
using MediScan.Core.Interfaces;
using MediScan.Infra.External;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Http.Metadata;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.RateLimiting;
using Microsoft.Extensions.Configuration;

namespace MediScan.Tests;

public class FiveClassSkinGatewayTests
{
    private const string ApiKey = "fixture-internal-key-secret";
    private const string SecretMarker = "private-checkpoint-path-and-raw-upstream-detail";
    private const string ExpectedUrl = "http://ai.fixture/api/v1/research/skin/five-class";
    private const string Disclaimer =
        "Research-only five-class skin model output. Not a clinical diagnosis; " +
        "labels are dataset-provided and not independently clinically verified. " +
        "A qualified clinician must review this result before any clinical use.";
    private const string LabelStatus = "DATASET_PROVIDED_FOLDER_LABEL_NOT_INDEPENDENTLY_VERIFIED";
    private const string ResearchStatus = "research_only_human_review_required";
    private const string InvalidImageMessage =
        "The image could not be processed. Use a clear JPEG, PNG or WebP image under 10 MB.";
    private const string UnavailableMessage =
        "Five-class skin research is temporarily unavailable. Please try again later.";
    private const string PredictedClass = "Basal Cell Carcinoma (BCC)";

    private static readonly string[] ClassOrder =
    [
        "Eczema",
        "Melanoma",
        "Basal Cell Carcinoma (BCC)",
        "Melanocytic Nevus",
        "Benign Keratosis-like Lesion (BKL)"
    ];

    private static readonly JsonSerializerOptions JsonOptions = CreateJsonOptions();

    private static JsonSerializerOptions CreateJsonOptions()
    {
        var options = new JsonSerializerOptions(JsonSerializerDefaults.Web);
        options.Converters.Add(new JsonStringEnumConverter());
        return options;
    }

    private static Dictionary<string, double> Probabilities() => new()
    {
        [ClassOrder[0]] = 0.093494,
        [ClassOrder[1]] = 0.103327,
        [ClassOrder[2]] = 0.625089,
        [ClassOrder[3]] = 0.093494,
        [ClassOrder[4]] = 0.084596
    };

    private static string SuccessJson(
        string predictedClass = PredictedClass,
        string? topClass = null,
        IReadOnlyDictionary<string, double>? probabilities = null,
        IReadOnlyList<string>? classOrder = null,
        double topProbability = 0.625089,
        bool researchOnly = true,
        bool clinicalApproved = false,
        string status = ResearchStatus,
        string disclaimer = Disclaimer,
        string labelStatus = LabelStatus) =>
        JsonSerializer.Serialize(new Dictionary<string, object?>
        {
            ["predicted_class"] = predictedClass,
            ["top_class"] = topClass ?? predictedClass,
            ["probabilities"] = probabilities ?? Probabilities(),
            ["class_order"] = classOrder ?? ClassOrder,
            ["top_probability"] = topProbability,
            ["research_only"] = researchOnly,
            ["clinical_approved"] = clinicalApproved,
            ["status"] = status,
            ["disclaimer"] = disclaimer,
            ["label_status"] = labelStatus
        });

    private static HttpResponseMessage OkResponse() =>
        new(HttpStatusCode.OK)
        {
            Content = new StringContent(SuccessJson(), Encoding.UTF8, "application/json")
        };

    private sealed class RecordingHandler(
        Func<HttpRequestMessage, CancellationToken, Task<HttpResponseMessage>> responder) : HttpMessageHandler
    {
        public int Calls { get; private set; }
        public HttpMethod? Method { get; private set; }
        public Uri? RequestUri { get; private set; }
        public string? Authorization { get; private set; }
        public string? FieldName { get; private set; }
        public string? FileName { get; private set; }
        public string? FileContentType { get; private set; }
        public byte[]? FileBytes { get; private set; }
        public CancellationToken ObservedToken { get; private set; }

        public RecordingHandler(HttpResponseMessage response)
            : this((_, _) => Task.FromResult(response))
        {
        }

        protected override async Task<HttpResponseMessage> SendAsync(
            HttpRequestMessage request, CancellationToken cancellationToken)
        {
            Calls++;
            Method = request.Method;
            RequestUri = request.RequestUri;
            Authorization = request.Headers.Authorization?.ToString();
            ObservedToken = cancellationToken;
            if (request.Content is MultipartFormDataContent multipart)
            {
                foreach (var part in multipart)
                {
                    var name = part.Headers.ContentDisposition?.Name?.Trim('"');
                    if (name != "image") continue;
                    FieldName = name;
                    FileName = part.Headers.ContentDisposition?.FileName?.Trim('"');
                    FileContentType = part.Headers.ContentType?.MediaType;
                    FileBytes = await part.ReadAsByteArrayAsync(cancellationToken);
                }
            }
            return await responder(request, cancellationToken);
        }
    }

    private sealed class BytesFormFile(byte[] bytes, string fileName, string contentType) : IFormFile
    {
        public string ContentType => contentType;
        public string ContentDisposition => $"form-data; name=\"image\"; filename=\"{fileName}\"";
        public string FileName => fileName;
        public IHeaderDictionary Headers { get; } = new HeaderDictionary();
        public long Length { get; set; } = bytes.Length;
        public string Name => "image";
        public Stream OpenReadStream() => new MemoryStream(bytes, writable: false);
        public void CopyTo(Stream target) => target.Write(bytes);
        public Task CopyToAsync(Stream target, CancellationToken cancellationToken = default) =>
            target.WriteAsync(bytes, cancellationToken).AsTask();
    }

    private sealed class ProbeService : IFiveClassSkinResearchService
    {
        public int Calls { get; private set; }
        public Task<FiveClassSkinResult> PredictAsync(
            Stream image, string contentType, CancellationToken cancellationToken, string declaration = "synthetic")
        {
            Calls++;
            throw new InvalidOperationException("Service should not be called.");
        }
    }

    private static IConfiguration Config(string? url = "http://ai.fixture", string? apiKey = ApiKey) =>
        new ConfigurationBuilder().AddInMemoryCollection(new Dictionary<string, string?>
        {
            ["AiServer:Url"] = url,
            ["AiServer:ApiKey"] = apiKey
        }).Build();

    private static FiveClassSkinResearchService Service(HttpClient client, IConfiguration? config = null) =>
        new(client, config ?? Config());

    private static FiveClassSkinController Controller(IFiveClassSkinResearchService service) =>
        new(service)
        {
            ControllerContext = new ControllerContext
            {
                HttpContext = new DefaultHttpContext()
            }
        };

    private static BytesFormFile Form(
        byte[]? bytes = null, string fileName = "skin.png", string contentType = "image/png", long? length = null)
    {
        var content = bytes ?? new byte[] { 1, 2, 3 };
        return new BytesFormFile(content, fileName, contentType) { Length = length ?? content.Length };
    }

    private static void AssertUnavailable(IActionResult result, params string[] forbidden)
    {
        var unavailable = Assert.IsType<ObjectResult>(result);
        Assert.Equal(503, unavailable.StatusCode);
        var response = Assert.IsType<ApiResponse<object>>(unavailable.Value);
        Assert.False(response.Success);
        Assert.Equal(UnavailableMessage, response.Message);
        AssertNoSecrets(JsonSerializer.Serialize(response, JsonOptions), forbidden);
    }

    private static void AssertInvalidImage(IActionResult result, params string[] forbidden)
    {
        var bad = Assert.IsType<BadRequestObjectResult>(result);
        var response = Assert.IsType<ApiResponse<object>>(bad.Value);
        Assert.False(response.Success);
        Assert.Equal(InvalidImageMessage, response.Message);
        AssertNoSecrets(JsonSerializer.Serialize(response, JsonOptions), forbidden);
    }

    private static void AssertBadRequestMessage(IActionResult result, string expected)
    {
        var bad = Assert.IsType<BadRequestObjectResult>(result);
        var response = Assert.IsType<ApiResponse<object>>(bad.Value);
        Assert.False(response.Success);
        Assert.Equal(expected, response.Message);
    }

    private static void AssertNoSecrets(string text, params string[] forbidden)
    {
        foreach (var value in forbidden)
        {
            if (string.IsNullOrEmpty(value)) continue;
            Assert.DoesNotContain(value, text, StringComparison.Ordinal);
        }
        Assert.DoesNotContain("Traceback", text, StringComparison.Ordinal);
        Assert.DoesNotContain("\\private", text, StringComparison.Ordinal);
    }

    [Fact]
    public async Task PredictForwardsMultipartImageWithBearerKeyAndMapsAllResponseFields()
    {
        var handler = new RecordingHandler(OkResponse());
        using var client = new HttpClient(handler) { Timeout = TimeSpan.FromSeconds(5) };
        var service = Service(client);
        var imageBytes = new byte[] { 0x89, 0x50, 0x4E, 0x47 };

        var result = await service.PredictAsync(new MemoryStream(imageBytes), "image/png", CancellationToken.None);

        Assert.Equal(1, handler.Calls);
        Assert.Equal(HttpMethod.Post, handler.Method);
        Assert.Equal(ExpectedUrl, handler.RequestUri!.AbsoluteUri);
        Assert.Equal($"Bearer {ApiKey}", handler.Authorization);
        Assert.Null(client.DefaultRequestHeaders.Authorization);
        Assert.Equal("image", handler.FieldName);
        Assert.Equal("skin.png", handler.FileName);
        Assert.Equal("image/png", handler.FileContentType);
        Assert.Equal(imageBytes, handler.FileBytes);

        Assert.Equal(PredictedClass, result.PredictedClass);
        Assert.Equal(PredictedClass, result.TopClass);
        Assert.Equal(ClassOrder, result.ClassOrder);
        Assert.Equal(ClassOrder, result.Probabilities.Keys);
        Assert.Equal(5, result.Probabilities.Count);
        Assert.Equal(0.093494, result.Probabilities[ClassOrder[0]]);
        Assert.Equal(0.103327, result.Probabilities[ClassOrder[1]]);
        Assert.Equal(0.625089, result.Probabilities[ClassOrder[2]]);
        Assert.Equal(0.093494, result.Probabilities[ClassOrder[3]]);
        Assert.Equal(0.084596, result.Probabilities[ClassOrder[4]]);
        Assert.Equal(0.625089, result.TopProbability);
        Assert.True(result.ResearchOnly);
        Assert.False(result.ClinicalApproved);
        Assert.Equal(ResearchStatus, result.Status);
        Assert.Equal(Disclaimer, result.Disclaimer);
        Assert.Equal(LabelStatus, result.LabelStatus);
    }

    [Fact]
    public async Task ServiceAcceptsContentTypeWithParameters()
    {
        var handler = new RecordingHandler(OkResponse());
        using var client = new HttpClient(handler) { Timeout = TimeSpan.FromSeconds(5) };
        var service = Service(client);

        await service.PredictAsync(new MemoryStream([1, 2, 3]), "image/png; charset=binary", CancellationToken.None);

        Assert.Equal("image/png", handler.FileContentType);
    }

    [Fact]
    public async Task ControllerReturnsResearchOnlyResponseWithPreservedFastApiFieldNames()
    {
        var handler = new RecordingHandler(OkResponse());
        using var client = new HttpClient(handler) { Timeout = TimeSpan.FromSeconds(5) };
        var controller = Controller(Service(client));

        var result = await controller.Predict(Form(), CancellationToken.None);

        var ok = Assert.IsType<OkObjectResult>(result);
        var response = Assert.IsType<ApiResponse<FiveClassSkinResult>>(ok.Value);
        Assert.True(response.Success);
        Assert.NotNull(response.Data);
        Assert.True(response.Data!.ResearchOnly);
        Assert.False(response.Data.ClinicalApproved);
        Assert.Equal(ResearchStatus, response.Data.Status);
        Assert.Equal("no-store", controller.Response.Headers.CacheControl.ToString());

        using var document = JsonDocument.Parse(JsonSerializer.Serialize(response, JsonOptions));
        var data = document.RootElement.GetProperty("data");
        Assert.Equal(PredictedClass, data.GetProperty("predicted_class").GetString());
        Assert.Equal(PredictedClass, data.GetProperty("top_class").GetString());
        Assert.Equal(ResearchStatus, data.GetProperty("status").GetString());
        Assert.Equal(Disclaimer, data.GetProperty("disclaimer").GetString());
        Assert.Equal(LabelStatus, data.GetProperty("label_status").GetString());
        Assert.True(data.GetProperty("research_only").GetBoolean());
        Assert.False(data.GetProperty("clinical_approved").GetBoolean());
        Assert.Equal(0.625089, data.GetProperty("top_probability").GetDouble());
        Assert.Equal(ClassOrder,
            data.GetProperty("class_order").EnumerateArray().Select(item => item.GetString()).ToArray());
        var probabilities = data.GetProperty("probabilities");
        Assert.Equal(ClassOrder,
            probabilities.EnumerateObject().Select(item => item.Name).ToArray());
        Assert.Equal(5, probabilities.EnumerateObject().Count());
    }

    [Theory]
    [InlineData("http://ai.fixture", ExpectedUrl)]
    [InlineData("http://ai.fixture/", ExpectedUrl)]
    [InlineData("http://ai.fixture/base/", "http://ai.fixture/base/api/v1/research/skin/five-class")]
    public async Task ConfiguredAiServerUrlIsUsedWithoutDoubleSlashes(string configured, string expected)
    {
        var handler = new RecordingHandler(OkResponse());
        using var client = new HttpClient(handler) { Timeout = TimeSpan.FromSeconds(5) };
        var service = Service(client, Config(configured));

        await service.PredictAsync(new MemoryStream([1, 2, 3]), "image/png", CancellationToken.None);

        Assert.Equal(expected, handler.RequestUri!.AbsoluteUri);
        Assert.Equal($"Bearer {ApiKey}", handler.Authorization);
    }

    [Fact]
    public async Task AiServerUrlAliasAndDefaultFallbackAreUsed()
    {
        var aliasHandler = new RecordingHandler(OkResponse());
        using (var aliasClient = new HttpClient(aliasHandler) { Timeout = TimeSpan.FromSeconds(5) })
        {
            var aliasConfig = new ConfigurationBuilder().AddInMemoryCollection(new Dictionary<string, string?>
            {
                ["AI_SERVER_URL"] = "http://env-alias.fixture/",
                ["AiServer:ApiKey"] = ApiKey
            }).Build();
            await Service(aliasClient, aliasConfig)
                .PredictAsync(new MemoryStream([1, 2, 3]), "image/png", CancellationToken.None);
        }
        Assert.Equal("http://env-alias.fixture/api/v1/research/skin/five-class",
            aliasHandler.RequestUri!.AbsoluteUri);

        var defaultHandler = new RecordingHandler(OkResponse());
        using (var defaultClient = new HttpClient(defaultHandler) { Timeout = TimeSpan.FromSeconds(5) })
        {
            var defaultConfig = new ConfigurationBuilder().AddInMemoryCollection(new Dictionary<string, string?>
            {
                ["AiServer:ApiKey"] = ApiKey
            }).Build();
            await Service(defaultClient, defaultConfig)
                .PredictAsync(new MemoryStream([1, 2, 3]), "image/png", CancellationToken.None);
        }
        Assert.Equal("http://localhost:8000/api/v1/research/skin/five-class",
            defaultHandler.RequestUri!.AbsoluteUri);
    }

    [Theory]
    [InlineData("not a url")]
    [InlineData("ftp://private.invalid/secret-path")]
    [InlineData("http://ai.fixture?probe=1")]
    [InlineData("http://ai.fixture#fragment")]
    [InlineData("http://user:pass@ai.fixture")]
    public async Task InvalidConfiguredUrlFailsSafelyWithoutNetworkCallOrUrlLeak(string configured)
    {
        var handler = new RecordingHandler(OkResponse());
        using var client = new HttpClient(handler) { Timeout = TimeSpan.FromSeconds(5) };
        var controller = Controller(Service(client, Config(configured)));

        var result = await controller.Predict(Form(), CancellationToken.None);

        AssertUnavailable(result, configured, "secret-path");
        Assert.Equal(0, handler.Calls);
    }

    [Theory]
    [InlineData(400)]
    [InlineData(413)]
    [InlineData(415)]
    [InlineData(422)]
    public async Task UpstreamImageClientErrorsMapToSafeBadRequest(int status)
    {
        var leak = $"private detail {SecretMarker} C:\\private\\checkpoint.pth";
        var handler = new RecordingHandler(new HttpResponseMessage((HttpStatusCode)status)
        {
            Content = new StringContent(
                JsonSerializer.Serialize(new { detail = leak, apiKey = ApiKey }),
                Encoding.UTF8, "application/json")
        });
        using var client = new HttpClient(handler) { Timeout = TimeSpan.FromSeconds(5) };
        var controller = Controller(Service(client));

        var result = await controller.Predict(Form(), CancellationToken.None);

        AssertInvalidImage(result, leak, SecretMarker, ApiKey, "checkpoint.pth");
        Assert.Equal(1, handler.Calls);
    }

    [Theory]
    [InlineData(503)]
    [InlineData(401)]
    [InlineData(403)]
    [InlineData(429)]
    [InlineData(500)]
    public async Task UpstreamUnavailableAndAuthFailuresMapToSafeServiceUnavailable(int status)
    {
        var leak = $"private detail {SecretMarker} C:\\private\\checkpoint.pth";
        var handler = new RecordingHandler(new HttpResponseMessage((HttpStatusCode)status)
        {
            Content = new StringContent(
                JsonSerializer.Serialize(new
                {
                    detail = new
                    {
                        error = "Five-class skin inference failed closed",
                        message = leak,
                        api_key = ApiKey,
                        traceback = "Traceback (most recent call last)"
                    }
                }),
                Encoding.UTF8, "application/json")
        });
        using var client = new HttpClient(handler) { Timeout = TimeSpan.FromSeconds(5) };
        var controller = Controller(Service(client));

        var result = await controller.Predict(Form(), CancellationToken.None);

        AssertUnavailable(result, leak, SecretMarker, ApiKey, "checkpoint.pth");
    }

    [Fact]
    public async Task ReorderedProbabilityKeysAreCanonicalized()
    {
        using var client = new HttpClient(new RecordingHandler(new HttpResponseMessage(HttpStatusCode.OK)
        {
            Content = new StringContent(SuccessJson(probabilities: Probabilities().Reverse().ToDictionary()))
        }));
        var result = await Service(client).PredictAsync(new MemoryStream([1]), "image/png", default);
        Assert.Equal(ClassOrder, result.Probabilities.Keys);
    }

    [Fact]
    public async Task MissingKeyNeverForwardsImage()
    {
        var handler = new RecordingHandler(OkResponse());
        using var client = new HttpClient(handler);
        await Assert.ThrowsAsync<HttpRequestException>(() => Service(client, Config(apiKey: " "))
            .PredictAsync(new MemoryStream([1]), "image/png", default));
        Assert.Equal(0, handler.Calls);
    }

    public static IEnumerable<object[]> InvalidUpstreamResponses()
    {
        yield return ["not-json"];
        yield return ["[]"];
        yield return ["{}"];
        yield return [SuccessJson().Replace("Eczema", @"\uD800")];
        yield return [SuccessJson(labelStatus: "verified")];
        yield return [SuccessJson(disclaimer: SecretMarker)];
        yield return [SuccessJson().Replace("Eczema", "Unknown")];
        yield return [SuccessJson().Replace("0.625089", "1e999")];
        yield return [SuccessJson().Replace("0.625089", "-0.1")];
        yield return [SuccessJson(predictedClass: "Melanoma")];
        yield return [SuccessJson().Insert(1, "\"clinical_approved\":true,")];
        yield return [SuccessJson(researchOnly: false)];
        yield return [SuccessJson(clinicalApproved: true)];
        yield return [SuccessJson(status: "clinically_approved")];
        yield return [SuccessJson(topClass: "Melanoma")];
        yield return [SuccessJson(topProbability: 0.99)];
        yield return [SuccessJson(classOrder: ClassOrder.Reverse().ToArray())];
        var fourClasses = Probabilities();
        fourClasses.Remove(ClassOrder[4]);
        yield return [SuccessJson(probabilities: fourClasses, topProbability: 0.625089)];
        var badSum = Probabilities();
        badSum[ClassOrder[4]] = 0.5;
        yield return [SuccessJson(probabilities: badSum)];
    }

    [Theory]
    [MemberData(nameof(InvalidUpstreamResponses))]
    public async Task MalformedOrNonResearchOnlyResponsesFailClosedAsUnavailable(string body)
    {
        var handler = new RecordingHandler(new HttpResponseMessage(HttpStatusCode.OK)
        {
            Content = new StringContent(body, Encoding.UTF8, "application/json")
        });
        using var client = new HttpClient(handler) { Timeout = TimeSpan.FromSeconds(5) };
        var service = Service(client);

        var exception = await Assert.ThrowsAsync<HttpRequestException>(() =>
            service.PredictAsync(new MemoryStream([1, 2, 3]), "image/png", CancellationToken.None));
        Assert.Equal(UnavailableMessage, exception.Message);
        Assert.Equal(1, handler.Calls);

        var controllerHandler = new RecordingHandler(new HttpResponseMessage(HttpStatusCode.OK)
        {
            Content = new StringContent(body, Encoding.UTF8, "application/json")
        });
        using var controllerClient = new HttpClient(controllerHandler) { Timeout = TimeSpan.FromSeconds(5) };
        var controller = Controller(Service(controllerClient));
        var failure = await controller.Predict(Form(), CancellationToken.None);
        AssertUnavailable(failure, SecretMarker, ApiKey);
        var bodyResult = Assert.IsType<ApiResponse<object>>(Assert.IsType<ObjectResult>(failure).Value);
        Assert.Contains("invalid-response", bodyResult.Errors);
        Assert.Equal(1, controllerHandler.Calls);
    }

    [Fact]
    public async Task OversizedUpstreamResponseFailsClosedAsUnavailable()
    {
        var handler = new RecordingHandler(new HttpResponseMessage(HttpStatusCode.OK)
        {
            Content = new StringContent(new string('x', 64 * 1024 + 1), Encoding.UTF8, "application/json")
        });
        using var client = new HttpClient(handler) { Timeout = TimeSpan.FromSeconds(5) };
        var controller = Controller(Service(client));

        var result = await controller.Predict(Form(), CancellationToken.None);

        AssertUnavailable(result);
    }

    [Theory]
    [InlineData("http")]
    [InlineData("io")]
    public async Task NetworkFailuresMapToSafeServiceUnavailableWithoutLeakingRawDetails(string kind)
    {
        var leak = $"private network detail {SecretMarker} {ApiKey} C:\\private\\checkpoint.pth";
        var handler = new RecordingHandler((_, _) => Task.FromException<HttpResponseMessage>(
            kind == "http" ? new HttpRequestException(leak) : new IOException(leak)));
        using var client = new HttpClient(handler) { Timeout = TimeSpan.FromSeconds(5) };
        var controller = Controller(Service(client));

        var result = await controller.Predict(Form(), CancellationToken.None);

        AssertUnavailable(result, leak, SecretMarker, ApiKey, "checkpoint.pth");
    }

    [Fact]
    public async Task TimeoutMapsToSafeServiceUnavailable()
    {
        var handler = new RecordingHandler(async (_, cancellationToken) =>
        {
            await Task.Delay(Timeout.InfiniteTimeSpan, cancellationToken);
            return OkResponse();
        });
        using var client = new HttpClient(handler) { Timeout = TimeSpan.FromMilliseconds(100) };
        var controller = Controller(Service(client));

        var result = await controller.Predict(Form(), CancellationToken.None);

        AssertUnavailable(result);
        Assert.True(handler.ObservedToken.IsCancellationRequested);
    }

    [Fact]
    public async Task CallerCancellationPropagatesAndIsNotMappedToServiceUnavailable()
    {
        using var cancellation = new CancellationTokenSource();
        var handler = new RecordingHandler(async (_, cancellationToken) =>
        {
            // Cancel after the request reaches the handler, even on a slow test host.
            cancellation.Cancel();
            await Task.Delay(Timeout.InfiniteTimeSpan, cancellationToken);
            return OkResponse();
        });
        using var client = new HttpClient(handler) { Timeout = TimeSpan.FromSeconds(5) };
        var controller = Controller(Service(client));

        await Assert.ThrowsAnyAsync<OperationCanceledException>(() =>
            controller.Predict(Form(), cancellation.Token));

        Assert.True(handler.ObservedToken.IsCancellationRequested);
    }

    [Fact]
    public async Task ControllerEnforcesImageInputRulesBeforeCallingService()
    {
        var probe = new ProbeService();
        var controller = Controller(probe);

        AssertBadRequestMessage(await controller.Predict(Form(bytes: []), CancellationToken.None),
            "Choose an image under 10 MB.");
        AssertBadRequestMessage(
            await controller.Predict(Form(length: 10 * 1024 * 1024 + 1), CancellationToken.None),
            "Choose an image under 10 MB.");
        AssertBadRequestMessage(
            await controller.Predict(Form(new byte[] { 1, 2, 3 }, "skin.gif", "image/gif"), CancellationToken.None),
            "Only JPEG, PNG and WebP images are supported.");
        AssertBadRequestMessage(await controller.Predict(null!, CancellationToken.None),
            "Choose an image under 10 MB.");

        Assert.Equal(0, probe.Calls);
    }

    [Fact]
    public async Task ServiceRejectsUnsupportedEmptyAndOversizedStreamsWithoutNetworkCall()
    {
        var handler = new RecordingHandler(OkResponse());
        using var client = new HttpClient(handler) { Timeout = TimeSpan.FromSeconds(5) };
        var service = Service(client);

        await Assert.ThrowsAsync<ArgumentException>(() =>
            service.PredictAsync(new MemoryStream([1, 2, 3]), "image/gif", CancellationToken.None));
        await Assert.ThrowsAsync<ArgumentException>(() =>
            service.PredictAsync(new MemoryStream(), "image/png", CancellationToken.None));
        await Assert.ThrowsAsync<ArgumentException>(() =>
            service.PredictAsync(
                new MemoryStream(new byte[10 * 1024 * 1024 + 1]), "image/png", CancellationToken.None));

        Assert.Equal(0, handler.Calls);
    }

    [Fact]
    public void EndpointRequiresAuthorizationAndBoundedUploadMetadata()
    {
        var type = typeof(FiveClassSkinController);
        Assert.NotNull(type.GetCustomAttribute<AuthorizeAttribute>(inherit: true));
        Assert.Null(type.GetCustomAttribute<AllowAnonymousAttribute>(inherit: true));
        Assert.Equal("api/v1/research/skin", type.GetCustomAttribute<RouteAttribute>()!.Template);

        var action = type.GetMethod(nameof(FiveClassSkinController.Predict))!;
        var post = action.GetCustomAttribute<HttpPostAttribute>();
        Assert.NotNull(post);
        Assert.Equal("five-class", post!.Template);
        var limit = action.GetCustomAttribute<RequestSizeLimitAttribute>();
        Assert.NotNull(limit);
        var metadata = Assert.IsAssignableFrom<IRequestSizeLimitMetadata>(limit);
        Assert.Equal(11 * 1024 * 1024, metadata.MaxRequestBodySize);
        var rateLimit = action.GetCustomAttribute<EnableRateLimitingAttribute>();
        Assert.NotNull(rateLimit);
        Assert.Equal("auth", rateLimit!.PolicyName);
        Assert.Contains(action.GetParameters(), parameter => parameter.ParameterType == typeof(IFormFile));
        Assert.Contains(action.GetParameters(), parameter => parameter.ParameterType == typeof(CancellationToken));
    }

    [Fact]
    public async Task AuthorizedUploadRequiresSecureOrLoopbackTransport()
    {
        using var client = new HttpClient(new RecordingHandler(OkResponse()));
        using var photo = new MemoryStream([1, 2, 3]);
        var error = await Assert.ThrowsAsync<HttpRequestException>(() =>
            Service(client).PredictAsync(photo, "image/png", default, "authorized-research"));
        Assert.Equal(HttpStatusCode.Forbidden, error.StatusCode);
        Assert.Equal(0, photo.Position);
    }
}
