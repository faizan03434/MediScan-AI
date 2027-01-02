using System.Diagnostics;
using System.Net;
using System.Net.Http.Headers;
using System.Net.Sockets;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using MediScan.API.Controllers;
using MediScan.API.Services;
using MediScan.Core.DTOs.Common;
using MediScan.Core.DTOs.Scan;
using MediScan.Core.Entities;
using MediScan.Core.Interfaces;
using MediScan.Core.Services;
using MediScan.Infra.Data;
using MediScan.Infra.External;
using MediScan.Infra.Repositories;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Mvc;
using Microsoft.Data.Sqlite;
using Microsoft.EntityFrameworkCore;
using Microsoft.Extensions.Configuration;
using Microsoft.Extensions.FileProviders;
using Microsoft.Extensions.Logging.Abstractions;

namespace MediScan.Tests;

// APP-6: real .NET -> FastAPI HTTP integration. Starts the actual FastAPI app
// (uvicorn) on 127.0.0.1 ephemeral port with a runtime-generated test-only key,
// then exercises real HttpClient transport (AiInferenceService +
// SanitizedImageStorageService) and a full scan orchestration path against
// disposable SQLite/temp storage. No SCIN/patient data/external APIs.
// The default fixture disables all skin checkpoints. Only the explicit
// five-class demo host may supply a pinned local checkpoint.
public sealed class FastAiServerFixture : IAsyncLifetime
{
    private Process? _server;
    private readonly StringBuilder _serverOutput = new();
    private readonly object _outputLock = new();
    private readonly string _tempRoot = Path.Combine(Path.GetTempPath(), "mediscan-app6-ai-" + Guid.NewGuid().ToString("N"));

    // Runtime-generated cryptographically random internal test key; never logged.
    public string ApiKey { get; } = Convert.ToHexString(RandomNumberGenerator.GetBytes(32));

    public string BaseUrl { get; private set; } = "";

    internal static string ResolvePythonExecutable(string aiServerDir, string? overridePath = null, bool? isWindows = null, bool readEnvironment = true)
    {
        if (string.IsNullOrWhiteSpace(overridePath) && readEnvironment)
            overridePath = Environment.GetEnvironmentVariable("MEDISCAN_AI_PYTHON");

        if (!string.IsNullOrWhiteSpace(overridePath))
        {
            if (File.Exists(overridePath)) return overridePath;
            throw new FileNotFoundException(
                $"AI server Python interpreter override was set but the file was not found: '{overridePath}'. " +
                "Set MEDISCAN_AI_PYTHON to an existing Python executable, or remove it to use the repository venv.",
                overridePath);
        }

        var windows = isWindows ?? OperatingSystem.IsWindows();
        var candidates = windows
            ? new[] { Path.Combine(aiServerDir, ".venv", "Scripts", "python.exe") }
            : new[]
            {
                Path.Combine(aiServerDir, ".venv", "bin", "python"),
                Path.Combine(aiServerDir, ".venv", "bin", "python3")
            };

        var found = candidates.FirstOrDefault(File.Exists);
        if (found != null) return found;

        throw new FileNotFoundException(
            "AI server Python interpreter not found. Set MEDISCAN_AI_PYTHON to a Python executable, " +
            "or create ai-server/.venv with the supported dependencies. " +
            $"Checked: {string.Join(", ", candidates.Select(path => $"'{path}'"))}.");
    }

    internal bool SensitiveOutput { get; private set; }
    private string[] _checkpoints = [];

    public Task InitializeAsync() => StartAsync(null);

    internal async Task StartAsync(string? checkpoint, string? woundPath = null, string? woundPin = null,
        string? roiPath = null, string? roiPin = null, bool allowAuthorized = false)
    {
        _checkpoints = [.. new[] { checkpoint, woundPath, roiPath }.OfType<string>().Where(p => p.Length > 0)];
        var repoRoot = FindRepoRoot();
        var aiServerDir = Path.Combine(repoRoot, "ai-server");
        var python = ResolvePythonExecutable(aiServerDir);
        Directory.CreateDirectory(_tempRoot);

        var port = GetFreePort();
        BaseUrl = $"http://127.0.0.1:{port}";

        var psi = new ProcessStartInfo
        {
            FileName = python,
            WorkingDirectory = aiServerDir,
            UseShellExecute = false,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            CreateNoWindow = true,
        };
        // Actual FastAPI app; bind localhost only with a test-only key. No reload.
        // The research skin triage service is configured with an unsupported version
        // via its existing configuration mechanism so startup loads no checkpoint;
        // the preview/normalize routes do not use it.
        psi.ArgumentList.Add("-m");
        psi.ArgumentList.Add("uvicorn");
        psi.ArgumentList.Add("main:app");
        psi.ArgumentList.Add("--host");
        psi.ArgumentList.Add("127.0.0.1");
        psi.ArgumentList.Add("--port");
        psi.ArgumentList.Add(port.ToString());
        psi.ArgumentList.Add("--log-level");
        psi.ArgumentList.Add("warning");
        psi.Environment["AI_ALLOW_AUTHORIZED_IMAGES"] = allowAuthorized.ToString();
        psi.Environment["AI_ANEMIA_CONJUNCTIVA_CHECKPOINT_PATH"] = roiPath ?? "";
        psi.Environment["AI_ANEMIA_CONJUNCTIVA_CHECKPOINT_SHA256"] = roiPin ?? "";
        psi.Environment["AI_WOUND_CHECKPOINT_PATH"] = woundPath ?? "";
        psi.Environment["AI_WOUND_CHECKPOINT_SHA256"] = woundPin ?? "";
        psi.Environment["AI_FIVE_CLASS_SKIN_CHECKPOINT_PATH"] = checkpoint ?? "";
        psi.Environment["AI_API_KEY"] = ApiKey;
        psi.Environment["AI_ENVIRONMENT"] = "development";
        psi.Environment["AI_DEBUG"] = "false";
        psi.Environment["AI_MODELS_DIR"] = Path.Combine(_tempRoot, "models");
        psi.Environment["SKIN_MODEL_VERSION"] = "app6-disabled";
        psi.Environment["SKIN_MODEL_MODE"] = "app6-disabled";

        var process = new Process { StartInfo = psi, EnableRaisingEvents = true };
        process.OutputDataReceived += (_, e) => AppendOutput(e.Data);
        process.ErrorDataReceived += (_, e) => AppendOutput(e.Data);
        try
        {
            if (!process.Start()) throw new InvalidOperationException("Failed to start FastAPI test server.");
            _server = process;
            process.BeginOutputReadLine();
            process.BeginErrorReadLine();

            await WaitForReadyAsync(process, BaseUrl, TimeSpan.FromSeconds(90));
        }
        catch
        {
            if (_server is not null) await StopServerAsync();
            else process.Dispose();
            TryDeleteTempRoot();
            throw;
        }
    }

    public async Task DisposeAsync()
    {
        await StopServerAsync();
        TryDeleteTempRoot();
    }

    public static IConfiguration Config(string baseUrl, string apiKey, string? storageRoot = null) =>
        new ConfigurationBuilder().AddInMemoryCollection(new Dictionary<string, string?>
        {
            ["AiServer:Url"] = baseUrl,
            ["AiServer:ApiKey"] = apiKey,
            ["Storage:LocalFallback:BasePath"] = storageRoot ?? ""
        }).Build();

    internal async Task StopServerAsync()
    {
        var server = _server;
        _server = null;
        if (server is null) return;
        try
        {
            if (!server.HasExited)
            {
                server.Kill(entireProcessTree: true);
                await server.WaitForExitAsync();
            }
        }
        catch { /* best-effort cleanup of only the process we started */ }
        finally
        {
            server.Dispose();
        }
    }

    private void AppendOutput(string? data)
    {
        if (string.IsNullOrWhiteSpace(data)) return;
        // Never retain the test key or arbitrary binary content in diagnostics.
        if (data.Contains(ApiKey) || _checkpoints.Any(data.Contains))
        {
            SensitiveOutput = true;
            return;
        }
        var safe = data;
        if (safe.Length > 500) safe = safe[..500];
        lock (_outputLock)
        {
            if (_serverOutput.Length < 8000) _serverOutput.AppendLine(safe);
        }
    }

    private string ServerOutput()
    {
        lock (_outputLock) return _serverOutput.ToString();
    }

    private void TryDeleteTempRoot()
    {
        try { if (Directory.Exists(_tempRoot)) Directory.Delete(_tempRoot, recursive: true); }
        catch { /* best-effort cleanup of our own temp files */ }
    }

    private static string FindRepoRoot()
    {
        var dir = new DirectoryInfo(AppContext.BaseDirectory);
        while (dir != null)
        {
            if (File.Exists(Path.Combine(dir.FullName, "ai-server", "main.py")) &&
                File.Exists(Path.Combine(dir.FullName, "backend", "MediScan.Tests", "MediScan.Tests.csproj")))
                return dir.FullName;
            dir = dir.Parent;
        }
        throw new DirectoryNotFoundException("Could not locate repository root from test base directory.");
    }

    private static int GetFreePort()
    {
        using var listener = new TcpListener(IPAddress.Loopback, 0);
        listener.Start();
        return ((IPEndPoint)listener.LocalEndpoint).Port;
    }

    private async Task WaitForReadyAsync(Process server, string baseUrl, TimeSpan timeout)
    {
        using var client = new HttpClient { Timeout = TimeSpan.FromSeconds(2) };
        var deadline = DateTime.UtcNow + timeout;
        while (DateTime.UtcNow < deadline)
        {
            if (server.HasExited)
                throw new InvalidOperationException($"FastAPI test server exited early with code {server.ExitCode}. {ServerOutput()}");
            try
            {
                using var response = await client.GetAsync($"{baseUrl}/health/live");
                if ((int)response.StatusCode == 200) return;
            }
            catch { /* server not ready yet */ }
            await Task.Delay(500);
        }
        throw new TimeoutException($"FastAPI test server did not become ready. {ServerOutput()}");
    }
}

public sealed class RealAiServerIntegrationTests(FastAiServerFixture server) : IClassFixture<FastAiServerFixture>
{
    private const string Owner = "owner";

    // Tiny synthetic PNG (1x1 red) generated as a standard test fixture, not patient data.
    private static readonly byte[] SyntheticPng = Convert.FromBase64String(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j6ksAAAAASUVORK5CYII=");

    // Tiny synthetic GIF (1x1) used only to test disguised-format rejection.
    private static readonly byte[] SyntheticGif = Convert.FromBase64String(
        "R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==");

    private string BaseUrl => server.BaseUrl;
    private string ApiKey => server.ApiKey;

    private sealed class TestEnvironment(string root) : IWebHostEnvironment
    {
        public string WebRootPath { get; set; } = root;
        public IFileProvider WebRootFileProvider { get; set; } = new NullFileProvider();
        public string ApplicationName { get; set; } = "MediScan.Tests";
        public string EnvironmentName { get; set; } = "Testing";
        public string ContentRootPath { get; set; } = root;
        public IFileProvider ContentRootFileProvider { get; set; } = new NullFileProvider();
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

    private sealed class HangingServer : IAsyncDisposable
    {
        private readonly TcpListener listener = new(IPAddress.Loopback, 0);
        private readonly CancellationTokenSource cts = new(TimeSpan.FromSeconds(30));
        private readonly Task<TcpClient> acceptTask;
        public int Port { get; }

        public HangingServer()
        {
            listener.Start();
            Port = ((IPEndPoint)listener.LocalEndpoint).Port;
            acceptTask = listener.AcceptTcpClientAsync(cts.Token).AsTask();
        }

        public async ValueTask DisposeAsync()
        {
            cts.Cancel();
            listener.Stop();
            try { using var client = await acceptTask; } catch { }
            cts.Dispose();
        }
    }

    private sealed class ScanFixture : IAsyncDisposable
    {
        private readonly SqliteConnection connection = new("Data Source=:memory:");
        private readonly List<HttpClient> clients = [];
        public AppDbContext Db { get; private set; } = null!;
        public string Root { get; } = Path.Combine(Path.GetTempPath(), "mediscan-app6-" + Guid.NewGuid().ToString("N"));
        public string PrivateRoot => Path.Combine(Root, "private");

        public async Task InitializeAsync()
        {
            await connection.OpenAsync();
            Db = new AppDbContext(new DbContextOptionsBuilder<AppDbContext>().UseSqlite(connection).Options);
            await Db.Database.EnsureCreatedAsync();
            Db.Users.Add(new ApplicationUser { Id = Owner, FullName = "Synthetic Owner", IsActive = true });
            await Db.SaveChangesAsync();
            Directory.CreateDirectory(Root);
        }

        public (ScanController controller, ScanService service, LocalStorageService rawStorage) Build(
            string baseUrl, string storageApiKey, string? aiBaseUrl = null, string? aiApiKey = null, int aiTimeoutSeconds = 60)
        {
            var storageConfig = FastAiServerFixture.Config(baseUrl, storageApiKey, PrivateRoot);
            var rawStorage = new LocalStorageService(storageConfig, new TestEnvironment(Root), NullLogger<LocalStorageService>.Instance);
            var storageHttp = Track(new HttpClient { Timeout = TimeSpan.FromSeconds(30) });
            var storage = new AccountStorageService(
                new SanitizedImageStorageService(rawStorage, storageHttp, storageConfig),
                Db);
            var aiConfig = FastAiServerFixture.Config(aiBaseUrl ?? baseUrl, aiApiKey ?? storageApiKey);
            var aiHttp = Track(new HttpClient { Timeout = TimeSpan.FromSeconds(aiTimeoutSeconds) });
            var ai = new AiInferenceService(aiHttp, aiConfig);
            var audit = new AuditService(Db);
            var service = new ScanService(Db, storage, ai, audit);
            var controller = new ScanController(service)
            {
                ControllerContext = new ControllerContext
                {
                    HttpContext = new DefaultHttpContext
                    {
                        User = new System.Security.Claims.ClaimsPrincipal(
                            new System.Security.Claims.ClaimsIdentity(
                                [new System.Security.Claims.Claim(System.Security.Claims.ClaimTypes.NameIdentifier, Owner),
                                 new System.Security.Claims.Claim(System.Security.Claims.ClaimTypes.Role, "User")], "test"))
                    }
                }
            };
            return (controller, service, rawStorage);
        }

        private HttpClient Track(HttpClient client)
        {
            clients.Add(client);
            return client;
        }

        public async ValueTask DisposeAsync()
        {
            foreach (var client in clients) client.Dispose();
            await Db.DisposeAsync();
            await connection.DisposeAsync();
            try { if (Directory.Exists(Root)) Directory.Delete(Root, recursive: true); } catch { }
        }
    }

    private static string WrongKey() => Convert.ToHexString(RandomNumberGenerator.GetBytes(24));

    private static void AssertNoSecret(string text, string secret)
    {
        Assert.False(text.Contains(secret, StringComparison.Ordinal), "Diagnostic output exposed a test key.");
    }

    private static T Data<T>(IActionResult result)
    {
        var ok = Assert.IsType<OkObjectResult>(result);
        var response = Assert.IsType<ApiResponse<T>>(ok.Value);
        Assert.True(response.Success);
        return response.Data!;
    }

    private static async Task<HttpResponseMessage> PostImageAsync(
        HttpClient client, string url, byte[] bytes, string fileName, string contentType, string? apiKey)
    {
        var form = new MultipartFormDataContent();
        var content = new ByteArrayContent(bytes);
        content.Headers.ContentType = new MediaTypeHeaderValue(contentType);
        form.Add(content, "image", fileName);
        var request = new HttpRequestMessage(HttpMethod.Post, url) { Content = form };
        if (apiKey != null) request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", apiKey);
        try
        {
            return await client.SendAsync(request);
        }
        finally
        {
            request.Dispose();
        }
    }

    private static byte[] PngWithDimensions(int width, int height)
    {
        var png = SyntheticPng.ToArray();
        WriteBigEndian(png, 16, (uint)width);
        WriteBigEndian(png, 20, (uint)height);
        WriteBigEndian(png, 29, Crc32(png.AsSpan(12, 17)));
        return png;
    }

    private static void WriteBigEndian(byte[] target, int offset, uint value)
    {
        target[offset] = (byte)(value >> 24);
        target[offset + 1] = (byte)(value >> 16);
        target[offset + 2] = (byte)(value >> 8);
        target[offset + 3] = (byte)value;
    }

    private static uint Crc32(ReadOnlySpan<byte> data)
    {
        uint crc = 0xFFFFFFFFu;
        foreach (var b in data)
        {
            crc ^= b;
            for (var i = 0; i < 8; i++)
                crc = (crc & 1) != 0 ? (crc >> 1) ^ 0xEDB88320u : crc >> 1;
        }
        return ~crc;
    }

    private static void AssertPolicySafeFailed(ScanResultDto dto)
    {
        Assert.Equal(ScanStatus.Failed, dto.Status);
        Assert.Equal("Photo processing failed", dto.DetectionResult);
        Assert.Null(dto.ConfidenceScore);
        Assert.Null(dto.NextScanRecommendation);
        Assert.Null(dto.NextScanDate);
    }

    [Fact]
    public async Task Normalize_RealHttp_ValidImage_ReturnsSanitizedPngWithNoStoreHeaders()
    {
        using var client = new HttpClient { Timeout = TimeSpan.FromSeconds(30) };
        using var response = await PostImageAsync(client, $"{BaseUrl}/api/v1/images/normalize",
            SyntheticPng, "photo.png", "image/png", ApiKey);
        var body = await response.Content.ReadAsByteArrayAsync();

        Assert.Equal(HttpStatusCode.OK, response.StatusCode);
        Assert.Equal("image/png", response.Content.Headers.ContentType?.MediaType);
        Assert.Equal("no-store", response.Headers.CacheControl?.ToString());
        Assert.True(response.Headers.TryGetValues("X-Content-Type-Options", out var xcto));
        Assert.Contains("nosniff", xcto);
        Assert.True(body.Length > 8);
        Assert.Equal(new byte[] { 137, 80, 78, 71, 13, 10, 26, 10 }, body.Take(8).ToArray());
    }

    [Fact]
    public async Task Normalize_RealHttp_RejectsBadAuthUnsupportedDisguisedCorruptAndOversizedInputs()
    {
        using var client = new HttpClient { Timeout = TimeSpan.FromSeconds(30) };
        var url = $"{BaseUrl}/api/v1/images/normalize";
        var wrongKey = WrongKey();

        // Missing API key
        using (var response = await PostImageAsync(client, url, SyntheticPng, "photo.png", "image/png", null))
        {
            Assert.Equal(HttpStatusCode.Unauthorized, response.StatusCode);
            var text = await response.Content.ReadAsStringAsync();
            AssertNoSecret(text, ApiKey);
        }

        // Invalid API key
        using (var response = await PostImageAsync(client, url, SyntheticPng, "photo.png", "image/png", wrongKey))
        {
            Assert.Equal(HttpStatusCode.Unauthorized, response.StatusCode);
            var text = await response.Content.ReadAsStringAsync();
            AssertNoSecret(text, wrongKey);
            AssertNoSecret(text, ApiKey);
        }

        // Unsupported declared content type
        using (var response = await PostImageAsync(client, url, SyntheticPng, "photo.gif", "image/gif", ApiKey))
            Assert.Equal((HttpStatusCode)415, response.StatusCode);

        // Disguised image format (GIF bytes declared as PNG)
        using (var response = await PostImageAsync(client, url, SyntheticGif, "photo.png", "image/png", ApiKey))
        {
            Assert.Equal((HttpStatusCode)415, response.StatusCode);
            Assert.DoesNotContain("GIF89a", await response.Content.ReadAsStringAsync(), StringComparison.Ordinal);
        }

        // Corrupt image bytes
        using (var response = await PostImageAsync(client, url,
                   Encoding.UTF8.GetBytes("private-synthetic-marker"), "photo.png", "image/png", ApiKey))
        {
            Assert.Equal(HttpStatusCode.BadRequest, response.StatusCode);
            Assert.DoesNotContain("private-synthetic-marker", await response.Content.ReadAsStringAsync(), StringComparison.Ordinal);
        }

        // Pixel budget (>20M pixels) and edge budget (>10k edge) from actual FastAPI limits.
        using (var response = await PostImageAsync(client, url, PngWithDimensions(10000, 2001), "pixels.png", "image/png", ApiKey))
        {
            Assert.Equal((HttpStatusCode)413, response.StatusCode);
            Assert.Contains("resolution", await response.Content.ReadAsStringAsync(), StringComparison.OrdinalIgnoreCase);
        }
        using (var response = await PostImageAsync(client, url, PngWithDimensions(10001, 1), "edge.png", "image/png", ApiKey))
            Assert.Equal((HttpStatusCode)413, response.StatusCode);

        // Oversized payload (>10MB)
        var oversized = new byte[(10 * 1024 * 1024) + 1];
        oversized[0] = 137; oversized[1] = 80; oversized[2] = 78; oversized[3] = 71; // png-ish prefix, still oversized
        using (var response = await PostImageAsync(client, url, oversized, "big.png", "image/png", ApiKey))
            Assert.Equal((HttpStatusCode)413, response.StatusCode);
    }

    [Theory]
    [InlineData("anemia")]
    [InlineData("skin")]
    [InlineData("posture")]
    [InlineData("eye")]
    [InlineData("wound")]
    [InlineData("tongue")]
    [InlineData("retina")]
    public async Task Detect_RealHttp_ProposalAndPreviewModules_ReturnSafeAbstention(string module)
    {
        using var client = new HttpClient { Timeout = TimeSpan.FromSeconds(30) };
        using var response = await PostImageAsync(client, $"{BaseUrl}/api/v1/detect/{module}",
            SyntheticPng, "photo.png", "image/png", ApiKey);
        var body = await response.Content.ReadAsStringAsync();
        using var json = JsonDocument.Parse(body);
        var root = json.RootElement;
        var details = root.GetProperty("details");

        Assert.Equal(HttpStatusCode.OK, response.StatusCode);
        Assert.Equal("Inconclusive — clinical model not validated", root.GetProperty("result").GetString());
        Assert.Equal(0d, root.GetProperty("confidence").GetDouble());
        Assert.False(details.GetProperty("clinical_inference").GetBoolean());
        Assert.False(details.TryGetProperty("clinical_approved", out var approved) && approved.ValueKind == JsonValueKind.True);
        Assert.Equal(module, details.GetProperty("module").GetString());
        Assert.Equal("research_preview", details.GetProperty("mode").GetString());
        Assert.True(root.TryGetProperty("next_scan_days", out var next) && next.ValueKind == JsonValueKind.Null);
        AssertNoSecret(body, ApiKey);
    }

    [Theory]
    [InlineData(ScanType.SkinDisease, "skin")]
    [InlineData(ScanType.Anemia, "anemia")]
    [InlineData(ScanType.Posture, "posture")]
    [InlineData(ScanType.EyeDisease, "eye")]
    [InlineData(ScanType.Wound, "wound")]
    [InlineData(ScanType.TongueDiagnosis, "tongue")]
    [InlineData(ScanType.Retina, "retina")]
    public async Task AiInferenceService_RealHttp_Modules_ParsePolicySafeResult(ScanType scanType, string module)
    {
        var config = FastAiServerFixture.Config(BaseUrl, ApiKey);
        using var http = new HttpClient { Timeout = TimeSpan.FromSeconds(60) };
        var service = new AiInferenceService(http, config);
        using var image = new MemoryStream(SyntheticPng, writable: false);

        var result = await service.RunInferenceAsync(scanType, image, "image/png");

        Assert.Equal("Inconclusive — clinical model not validated", result.DetectionResult);
        Assert.Equal(0f, result.ConfidenceScore);
        Assert.Null(result.NextScanDays);
        Assert.NotNull(result.DetectionDetails);
        using var details = JsonDocument.Parse(result.DetectionDetails!);
        Assert.False(details.RootElement.GetProperty("clinical_inference").GetBoolean());
        Assert.False(details.RootElement.TryGetProperty("clinical_approved", out var approved) && approved.ValueKind == JsonValueKind.True);
        Assert.Equal(module, details.RootElement.GetProperty("module").GetString());
        Assert.Equal("research_preview", details.RootElement.GetProperty("mode").GetString());
    }

    [Fact]
    public async Task Detect_RealHttp_RejectsBadAuthUnsupportedModuleMediaAndBadInputs()
    {
        using var client = new HttpClient { Timeout = TimeSpan.FromSeconds(30) };
        var detectSkin = $"{BaseUrl}/api/v1/detect/skin";
        var wrongKey = WrongKey();

        // Missing key
        using (var response = await PostImageAsync(client, detectSkin, SyntheticPng, "photo.png", "image/png", null))
        {
            Assert.Equal(HttpStatusCode.Unauthorized, response.StatusCode);
            AssertNoSecret(await response.Content.ReadAsStringAsync(), ApiKey);
        }

        // Invalid key
        using (var response = await PostImageAsync(client, detectSkin, SyntheticPng, "photo.png", "image/png", wrongKey))
        {
            Assert.Equal(HttpStatusCode.Unauthorized, response.StatusCode);
            var text = await response.Content.ReadAsStringAsync();
            AssertNoSecret(text, wrongKey);
            AssertNoSecret(text, ApiKey);
        }

        // Unsupported module
        using (var response = await PostImageAsync(client, $"{BaseUrl}/api/v1/detect/not-a-module",
                   SyntheticPng, "photo.png", "image/png", ApiKey))
            Assert.Equal(HttpStatusCode.NotFound, response.StatusCode);

        // Unsupported media type
        using (var response = await PostImageAsync(client, $"{BaseUrl}/api/v1/detect/anemia",
                   SyntheticPng, "photo.gif", "image/gif", ApiKey))
            Assert.Equal((HttpStatusCode)415, response.StatusCode);

        // Corrupt image
        using (var response = await PostImageAsync(client, $"{BaseUrl}/api/v1/detect/wound",
                   Encoding.UTF8.GetBytes("private-synthetic-marker"), "photo.png", "image/png", ApiKey))
        {
            Assert.Equal((HttpStatusCode)422, response.StatusCode);
            Assert.DoesNotContain("private-synthetic-marker", await response.Content.ReadAsStringAsync(), StringComparison.Ordinal);
        }

        // Disguised GIF bytes declared as PNG
        using (var response = await PostImageAsync(client, $"{BaseUrl}/api/v1/detect/wound",
                   SyntheticGif, "photo.png", "image/png", ApiKey))
            Assert.Equal((HttpStatusCode)422, response.StatusCode);

        // Pixel budget rejection (existing fail-closed preview behavior maps to 422)
        using (var response = await PostImageAsync(client, $"{BaseUrl}/api/v1/detect/anemia",
                   PngWithDimensions(10000, 2001), "pixels.png", "image/png", ApiKey))
            Assert.Equal((HttpStatusCode)422, response.StatusCode);
    }

    [Fact]
    public async Task AiInferenceService_RealHttp_InvalidApiKey_FailsClosedWithoutDisclosingKey()
    {
        var wrongKey = WrongKey();
        var config = FastAiServerFixture.Config(BaseUrl, wrongKey);
        using var http = new HttpClient { Timeout = TimeSpan.FromSeconds(60) };
        var service = new AiInferenceService(http, config);
        using var image = new MemoryStream(SyntheticPng, writable: false);

        var ex = await Assert.ThrowsAsync<HttpRequestException>(() =>
            service.RunInferenceAsync(ScanType.SkinDisease, image, "image/png"));
        AssertNoSecret(ex.Message, wrongKey);
        AssertNoSecret(ex.Message, ApiKey);
    }

    [Fact]
    public async Task HealthReady_RealHttp_ResearchModelDisabled_NoCheckpointLoaded()
    {
        using var client = new HttpClient { Timeout = TimeSpan.FromSeconds(30) };
        using var request = new HttpRequestMessage(HttpMethod.Get, $"{BaseUrl}/health/ready");
        request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", ApiKey);
        using var response = await client.SendAsync(request);
        var body = await response.Content.ReadAsStringAsync();

        Assert.Equal(HttpStatusCode.ServiceUnavailable, response.StatusCode);
        using var json = JsonDocument.Parse(body);
        var root = json.RootElement;
        Assert.False(root.GetProperty("ready").GetBoolean());
        Assert.False(root.GetProperty("clinical_approved").GetBoolean());
        Assert.Equal(0, root.GetProperty("loaded_members").GetArrayLength());
        AssertNoSecret(body, ApiKey);
    }

    [Theory]
    [InlineData(ScanType.SkinDisease, "skin")]
    [InlineData(ScanType.Anemia, "anemia")]
    [InlineData(ScanType.Wound, "wound")]
    public async Task FullScanOrchestration_RealHttp_StoresPolicySafeResultAndNormalizedImage(ScanType scanType, string module)
    {
        await using var f = new ScanFixture();
        await f.InitializeAsync();
        var (controller, _, _) = f.Build(BaseUrl, ApiKey);

        var result = await controller.CreateScan(
            scanType,
            new BytesFormFile(SyntheticPng, $"{module}.png", "image/png"));

        var dto = Data<ScanResultDto>(result);
        Assert.Equal(scanType, dto.ScanType);
        Assert.Equal(ScanStatus.Completed, dto.Status);
        Assert.Equal("Inconclusive — clinical model not validated", dto.DetectionResult);
        Assert.Null(dto.ConfidenceScore);
        Assert.Null(dto.NextScanRecommendation);
        Assert.Null(dto.NextScanDate);
        Assert.NotNull(dto.ImageUrl);
        Assert.Contains("clinical_inference", dto.DetectionDetails);
        Assert.DoesNotContain("diagnos", (dto.DetectionDetails ?? "") + (dto.AiRecommendation ?? ""), StringComparison.OrdinalIgnoreCase);
        using (var details = JsonDocument.Parse(dto.DetectionDetails!))
        {
            Assert.False(details.RootElement.GetProperty("clinical_inference").GetBoolean());
            Assert.Equal(module, details.RootElement.GetProperty("module").GetString());
        }

        f.Db.ChangeTracker.Clear();
        var scan = await f.Db.ScanRecords.AsNoTracking().SingleAsync();
        Assert.Equal(ScanStatus.Completed, scan.Status);
        Assert.Equal("Inconclusive — clinical model not validated", scan.DetectionResult);
        Assert.Null(scan.ConfidenceScore);
        Assert.Null(scan.NextScanRecommendation);
        Assert.Null(scan.NextScanDate);
        Assert.NotNull(scan.ImageBlobName);
        Assert.EndsWith(".png", scan.ImageBlobName);

        // Stored bytes are normalized PNG (not the original upload bytes by identity/path contract).
        var file = Assert.Single(Directory.GetFiles(f.PrivateRoot, "*.png", SearchOption.AllDirectories));
        var stored = await File.ReadAllBytesAsync(file);
        Assert.Equal(new byte[] { 137, 80, 78, 71, 13, 10, 26, 10 }, stored.Take(8).ToArray());

        var history = Data<ScanHistoryDto>(await controller.GetHistory(null, 1, 10));
        Assert.Single(history.Scans);
        Assert.Equal(dto.DetectionResult, history.Scans[0].DetectionResult);
        Assert.Null(history.Scans[0].ConfidenceScore);
    }

    [Fact]
    public async Task SanitizedStorage_RealHttp_InvalidApiKey_FailsClosedNoRawStorage()
    {
        await using var f = new ScanFixture();
        await f.InitializeAsync();
        var wrongKey = WrongKey();
        var (controller, _, _) = f.Build(BaseUrl, wrongKey);

        var ex = await Assert.ThrowsAsync<HttpRequestException>(() =>
            controller.CreateScan(ScanType.Anemia, new BytesFormFile(SyntheticPng, "eye.png", "image/png")));

        AssertNoSecret(ex.Message, wrongKey);
        AssertNoSecret(ex.Message, ApiKey);
        f.Db.ChangeTracker.Clear();
        var scan = await f.Db.ScanRecords.AsNoTracking().SingleAsync();
        Assert.Equal(ScanStatus.Failed, scan.Status);
        Assert.Null(scan.DetectionResult);
        Assert.Null(scan.ConfidenceScore);
        Assert.Null(scan.DetectionDetails);
        Assert.Null(scan.AiRecommendation);
        Assert.Null(scan.NextScanRecommendation);
        Assert.Null(scan.NextScanDate);
        Assert.Null(scan.CompletedAt);
        Assert.Empty(Directory.GetFiles(f.PrivateRoot, "*", SearchOption.AllDirectories));
        Assert.Empty(await f.Db.StoredMedia.AsNoTracking().ToListAsync());
        var audit = await f.Db.AuditLogs.AsNoTracking().SingleAsync(a => a.Action == "Scan.Create");
        Assert.False(audit.Success);
        Assert.Equal("scan_processing_failed", audit.ErrorMessage);
        AssertNoSecret(audit.ErrorMessage!, wrongKey);
        AssertNoSecret(audit.ErrorMessage!, ApiKey);
    }

    [Fact]
    public async Task AiAuthFailure_RealHttp_AfterNormalizationMarksScanFailedWithoutResultFields()
    {
        await using var f = new ScanFixture();
        await f.InitializeAsync();
        var wrongKey = WrongKey();
        var (controller, _, _) = f.Build(BaseUrl, ApiKey, aiApiKey: wrongKey);

        var ex = await Assert.ThrowsAsync<HttpRequestException>(() =>
            controller.CreateScan(ScanType.Wound, new BytesFormFile(SyntheticPng, "wound.png", "image/png")));

        AssertNoSecret(ex.Message, wrongKey);
        AssertNoSecret(ex.Message, ApiKey);
        f.Db.ChangeTracker.Clear();
        var scan = await f.Db.ScanRecords.AsNoTracking().SingleAsync();
        Assert.Equal(ScanStatus.Failed, scan.Status);
        Assert.Null(scan.CompletedAt);
        Assert.Null(scan.DetectionResult);
        Assert.Null(scan.ConfidenceScore);
        Assert.Null(scan.DetectionDetails);
        Assert.Null(scan.AiRecommendation);
        Assert.Null(scan.NextScanRecommendation);
        Assert.Null(scan.NextScanDate);
        Assert.NotNull(scan.ImageUrl);
        var stored = Assert.Single(await f.Db.StoredMedia.AsNoTracking().ToListAsync());
        Assert.Equal(Owner, stored.UserId);
        var file = Assert.Single(Directory.GetFiles(f.PrivateRoot, "*.png", SearchOption.AllDirectories));
        Assert.Equal(new byte[] { 137, 80, 78, 71, 13, 10, 26, 10 },
            (await File.ReadAllBytesAsync(file)).Take(8).ToArray());
        var audit = await f.Db.AuditLogs.AsNoTracking().SingleAsync(a => a.Action == "Scan.Create");
        Assert.False(audit.Success);
        Assert.Equal("scan_processing_failed", audit.ErrorMessage);
        var detail = Data<ScanResultDto>(await controller.GetScan(scan.Id));
        AssertPolicySafeFailed(detail);
    }

    [Fact]
    public async Task AiTimeout_RealHttp_AfterNormalizationMarksScanFailedWithTimeoutAudit()
    {
        await using var hang = new HangingServer();
        await using var f = new ScanFixture();
        await f.InitializeAsync();
        var (controller, _, _) = f.Build(
            BaseUrl, ApiKey, aiBaseUrl: $"http://127.0.0.1:{hang.Port}", aiTimeoutSeconds: 1);

        var ex = await Assert.ThrowsAnyAsync<OperationCanceledException>(() =>
            controller.CreateScan(ScanType.Anemia, new BytesFormFile(SyntheticPng, "anemia.png", "image/png")));

        AssertNoSecret(ex.Message, ApiKey);
        f.Db.ChangeTracker.Clear();
        var scan = await f.Db.ScanRecords.AsNoTracking().SingleAsync();
        Assert.Equal(ScanStatus.Failed, scan.Status);
        Assert.Null(scan.CompletedAt);
        Assert.Null(scan.DetectionResult);
        Assert.Null(scan.ConfidenceScore);
        Assert.Null(scan.DetectionDetails);
        Assert.Null(scan.AiRecommendation);
        Assert.Null(scan.NextScanRecommendation);
        Assert.Null(scan.NextScanDate);
        var audit = await f.Db.AuditLogs.AsNoTracking().SingleAsync(a => a.Action == "Scan.Create");
        Assert.False(audit.Success);
        Assert.Equal("processing_timeout", audit.ErrorMessage);
        var detail = Data<ScanResultDto>(await controller.GetScan(scan.Id));
        AssertPolicySafeFailed(detail);
    }

    [Fact]
    public async Task AiInferenceService_RealHttp_ServiceUnavailable_ThrowsWithoutDisclosingKey()
    {
        // Closed localhost port -> real transport unavailable.
        int closedPort;
        using (var l = new TcpListener(IPAddress.Loopback, 0)) { l.Start(); closedPort = ((IPEndPoint)l.LocalEndpoint).Port; }
        var config = FastAiServerFixture.Config($"http://127.0.0.1:{closedPort}", ApiKey);
        using var http = new HttpClient { Timeout = TimeSpan.FromSeconds(60) };
        var svc = new AiInferenceService(http, config);
        using var image = new MemoryStream(SyntheticPng, writable: false);
        var ex = await Assert.ThrowsAnyAsync<Exception>(() =>
            svc.RunInferenceAsync(ScanType.Wound, image, "image/png"));
        AssertNoSecret(ex.Message, ApiKey);
    }

    private static async Task<(int Port, Task ServerTask)> StartFixedHttpResponseAsync(string responseText, CancellationToken ct)
    {
        var listener = new TcpListener(IPAddress.Loopback, 0);
        listener.Start();
        var port = ((IPEndPoint)listener.LocalEndpoint).Port;
        var task = Task.Run(async () =>
        {
            using (listener)
            {
                try
                {
                    using var tcp = await listener.AcceptTcpClientAsync(ct);
                    await using var stream = tcp.GetStream();
                    using var reader = new StreamReader(stream, Encoding.ASCII, detectEncodingFromByteOrderMarks: false, leaveOpen: true);
                    while (!string.IsNullOrEmpty(await reader.ReadLineAsync(ct))) { }
                    await stream.WriteAsync(Encoding.ASCII.GetBytes(responseText), ct);
                    await stream.FlushAsync(ct);
                }
                catch (OperationCanceledException) { }
                catch (IOException) { }
            }
        }, ct);
        return (port, task);
    }

    [Fact]
    public async Task AiInferenceService_RealHttpTimeout_ThrowsWithoutDisclosingKey()
    {
        await using var hang = new HangingServer();
        var config = FastAiServerFixture.Config($"http://127.0.0.1:{hang.Port}", ApiKey);
        using var http = new HttpClient { Timeout = TimeSpan.FromSeconds(2) };
        var svc = new AiInferenceService(http, config);
        using var image = new MemoryStream(SyntheticPng, writable: false);
        var ex = await Assert.ThrowsAnyAsync<OperationCanceledException>(() =>
            svc.RunInferenceAsync(ScanType.Anemia, image, "image/png"));
        AssertNoSecret(ex.Message, ApiKey);
    }

    [Fact]
    public async Task AiInferenceService_RealHttpMalformedResponse_FailsClosed()
    {
        var body = "this is not json private-synthetic-marker";
        var raw = "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: " + body.Length + "\r\nConnection: close\r\n\r\n" + body;
        using var cts = new CancellationTokenSource(TimeSpan.FromSeconds(10));
        var (port, serverTask) = await StartFixedHttpResponseAsync(raw, cts.Token);
        try
        {
            var config = FastAiServerFixture.Config($"http://127.0.0.1:{port}", ApiKey);
            using var http = new HttpClient { Timeout = TimeSpan.FromSeconds(60) };
            var svc = new AiInferenceService(http, config);
            using var image = new MemoryStream(SyntheticPng, writable: false);
            var ex = await Assert.ThrowsAsync<HttpRequestException>(() =>
                svc.RunInferenceAsync(ScanType.Anemia, image, "image/png"));
            Assert.Contains("invalid metadata", ex.Message, StringComparison.OrdinalIgnoreCase);
            Assert.DoesNotContain("private-synthetic-marker", ex.Message, StringComparison.Ordinal);
            AssertNoSecret(ex.Message, ApiKey);
        }
        finally
        {
            cts.Cancel();
            try { await serverTask; } catch { }
        }
    }
}
