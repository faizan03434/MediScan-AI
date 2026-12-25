using System.Net;
using System.Net.Http.Headers;
using System.Reflection;
using System.Security.Claims;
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
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Http.Metadata;
using Microsoft.AspNetCore.Mvc;
using Microsoft.Data.Sqlite;
using Microsoft.EntityFrameworkCore;
using Microsoft.Extensions.Configuration;
using Microsoft.Extensions.FileProviders;
using Microsoft.Extensions.Logging.Abstractions;

namespace MediScan.Tests;

// APP-4 integration coverage: exercises ScanController -> ScanService ->
// AccountStorageService -> SanitizedImageStorageService -> LocalStorageService
// and real AiInferenceService over mock HTTP, with a disposable SQLite database
// and temporary storage directory. No production service is mocked except the
// outbound AI server boundary.
public class ScanLifecycleIntegrationTests
{
    private const string InternalKey = "fixture-internal-key";
    private const string Owner = "owner";
    private const string Other = "other";
    private const string PolicyText = "Inconclusive — clinical model not validated";

    private static readonly byte[] NormalizedPng =
        Convert.FromBase64String("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j6ksAAAAASUVORK5CYII=");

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

    private sealed class TestEnvironment(string root) : IWebHostEnvironment
    {
        public string WebRootPath { get; set; } = root;
        public IFileProvider WebRootFileProvider { get; set; } = new NullFileProvider();
        public string ApplicationName { get; set; } = "MediScan.Tests";
        public string EnvironmentName { get; set; } = "Testing";
        public string ContentRootPath { get; set; } = root;
        public IFileProvider ContentRootFileProvider { get; set; } = new NullFileProvider();
    }

    private sealed class FaultInjectingStorage(IStorageService inner) : IStorageService
    {
        public bool FailUploads { get; set; }
        public int Uploads { get; private set; }
        public int Downloads { get; private set; }

        public Task<(string Url, string BlobName)> UploadAsync(
            Stream stream, string fileName, string contentType, string folder = "scans")
        {
            Uploads++;
            if (FailUploads) throw new IOException("Simulated raw storage failure.");
            return inner.UploadAsync(stream, fileName, contentType, folder);
        }

        public Task DeleteAsync(string blobName) => inner.DeleteAsync(blobName);

        public Task<Stream> DownloadAsync(string blobName)
        {
            Downloads++;
            return inner.DownloadAsync(blobName);
        }
    }

    private sealed class MockAiServer : HttpMessageHandler
    {
        public int NormalizeCalls { get; private set; }
        public int DetectCalls { get; private set; }
        public List<string> NormalizeAuth { get; } = [];
        public List<string> DetectAuth { get; } = [];
        public List<string> DetectPaths { get; } = [];
        public Func<HttpRequestMessage, HttpResponseMessage>? NormalizeResponse { get; set; }
        public Func<HttpRequestMessage, HttpResponseMessage>? DetectResponse { get; set; }

        protected override async Task<HttpResponseMessage> SendAsync(
            HttpRequestMessage request, CancellationToken cancellationToken)
        {
            var path = request.RequestUri!.AbsolutePath;
            if (path == "/api/v1/images/normalize")
            {
                NormalizeCalls++;
                NormalizeAuth.Add(request.Headers.Authorization?.ToString() ?? "");
                await request.Content!.ReadAsByteArrayAsync(cancellationToken);
                if (NormalizeResponse != null) return NormalizeResponse(request);
                var normalized = new ByteArrayContent(NormalizedPng);
                normalized.Headers.ContentType = new MediaTypeHeaderValue("image/png");
                return new HttpResponseMessage(HttpStatusCode.OK) { Content = normalized };
            }
            if (path.StartsWith("/api/v1/detect/", StringComparison.Ordinal))
            {
                DetectCalls++;
                DetectAuth.Add(request.Headers.Authorization?.ToString() ?? "");
                DetectPaths.Add(path);
                await request.Content!.ReadAsByteArrayAsync(cancellationToken);
                if (DetectResponse != null) return DetectResponse(request);
                var module = path["/api/v1/detect/".Length..];
                var body = JsonSerializer.Serialize(new
                {
                    result = PolicyText,
                    confidence = 0,
                    details = new
                    {
                        module,
                        mode = "research_preview",
                        clinical_inference = false
                    },
                    recommendation = "Photo saved for your history. This preview cannot determine disease.",
                    next_scan_days = (int?)null
                });
                return new HttpResponseMessage(HttpStatusCode.OK)
                {
                    Content = new StringContent(body, Encoding.UTF8, "application/json")
                };
            }
            return new HttpResponseMessage(HttpStatusCode.NotFound);
        }
    }

    private sealed class Fixture : IAsyncDisposable
    {
        private readonly SqliteConnection connection = new("Data Source=:memory:");
        private HttpClient storageClient = null!;
        private HttpClient aiClient = null!;

        public AppDbContext Db { get; private set; } = null!;
        public string Root { get; } = Path.Combine(Path.GetTempPath(), "mediscan-app4-" + Guid.NewGuid().ToString("N"));
        public string PrivateRoot => Path.Combine(Root, "private");
        public MockAiServer AiServer { get; } = new();
        public FaultInjectingStorage RawStorage { get; private set; } = null!;
        public AccountStorageService Storage { get; private set; } = null!;
        public AiInferenceService Ai { get; private set; } = null!;
        public AuditService Audit { get; private set; } = null!;
        public ScanService ScanService { get; private set; } = null!;

        public async Task InitializeAsync()
        {
            await connection.OpenAsync();
            Db = new AppDbContext(new DbContextOptionsBuilder<AppDbContext>().UseSqlite(connection).Options);
            await Db.Database.EnsureCreatedAsync();
            Db.Users.AddRange(
                new ApplicationUser { Id = Owner, FullName = "Synthetic Owner", IsActive = true },
                new ApplicationUser { Id = Other, FullName = "Synthetic Other", IsActive = true });
            await Db.SaveChangesAsync();

            Directory.CreateDirectory(Root);
            var config = new ConfigurationBuilder().AddInMemoryCollection(new Dictionary<string, string?>
            {
                ["AiServer:Url"] = "http://ai.fixture",
                ["AiServer:ApiKey"] = InternalKey,
                ["Storage:LocalFallback:BasePath"] = PrivateRoot
            }).Build();
            var localStorage = new LocalStorageService(
                config, new TestEnvironment(Root), NullLogger<LocalStorageService>.Instance);
            RawStorage = new FaultInjectingStorage(localStorage);
            storageClient = new HttpClient(AiServer, disposeHandler: false);
            aiClient = new HttpClient(AiServer, disposeHandler: false);
            Storage = new AccountStorageService(
                new SanitizedImageStorageService(RawStorage, storageClient, config), Db);
            Ai = new AiInferenceService(aiClient, config);
            Audit = new AuditService(Db);
            ScanService = new ScanService(Db, Storage, Ai, Audit);
        }

        public ScanController ControllerFor(string userId, IScanService? service = null)
        {
            var principal = new ClaimsPrincipal(new ClaimsIdentity(
            [
                new Claim(ClaimTypes.NameIdentifier, userId),
                new Claim(ClaimTypes.Role, "User")
            ], "test"));
            return new ScanController(service ?? ScanService)
            {
                ControllerContext = new ControllerContext
                {
                    HttpContext = new DefaultHttpContext { User = principal }
                }
            };
        }

        public MediaController MediaFor(string userId)
        {
            var principal = new ClaimsPrincipal(new ClaimsIdentity(
            [
                new Claim(ClaimTypes.NameIdentifier, userId),
                new Claim(ClaimTypes.Role, "User")
            ], "test"));
            return new MediaController(Db, Storage, Audit)
            {
                ControllerContext = new ControllerContext
                {
                    HttpContext = new DefaultHttpContext { User = principal }
                }
            };
        }

        public async ValueTask DisposeAsync()
        {
            storageClient?.Dispose();
            aiClient?.Dispose();
            AiServer.Dispose();
            await Db.DisposeAsync();
            await connection.DisposeAsync();
            try { if (Directory.Exists(Root)) Directory.Delete(Root, recursive: true); }
            catch { /* Best-effort temp cleanup must not mask test results. */ }
        }
    }

    private sealed class ProbeScanService : IScanService
    {
        public int CreateCalls { get; private set; }

        public Task<ScanResultDto> CreateScanAsync(
            string userId, CreateScanDto dto, Stream? imageStream, string? contentType)
        {
            CreateCalls++;
            throw new InvalidOperationException("Validation should have rejected this request.");
        }

        public Task<ScanResultDto?> GetScanByIdAsync(Guid scanId, string userId) =>
            throw new NotSupportedException();

        public Task<ScanHistoryDto> GetScanHistoryAsync(
            string userId, ScanType? type, int page, int pageSize) =>
            throw new NotSupportedException();

        public Task<List<ScanResultDto>> GetRecentScansAsync(string userId, int count = 5) =>
            throw new NotSupportedException();

        public Task<ScanResultDto> CompareScanAsync(Guid scanId1, Guid scanId2, string userId) =>
            throw new NotSupportedException();

        public Task DeleteScanAsync(Guid scanId, string userId) =>
            throw new NotSupportedException();
    }

    private sealed class FailOnSaveContext(AppDbContext inner, int failAt) : IAppDbContext
    {
        private int saves;

        public DbSet<ScanRecord> ScanRecords => inner.ScanRecords;
        public DbSet<MedicationRecord> MedicationRecords => inner.MedicationRecords;
        public DbSet<PrescriptionRecord> PrescriptionRecords => inner.PrescriptionRecords;
        public DbSet<DrugCache> DrugCaches => inner.DrugCaches;
        public DbSet<AuditLog> AuditLogs => inner.AuditLogs;
        public DbSet<PatientConsent> PatientConsents => inner.PatientConsents;

        public Task<int> SaveChangesAsync(CancellationToken cancellationToken = default)
        {
            saves++;
            if (saves == failAt) throw new IOException("Simulated persistence failure.");
            return inner.SaveChangesAsync(cancellationToken);
        }
    }

    private static BytesFormFile Form(byte[]? bytes = null, string fileName = "photo.jpg", string contentType = "image/jpeg") =>
        new(bytes ?? Encoding.UTF8.GetBytes("raw-private-original"), fileName, contentType);

    private static T Data<T>(IActionResult result)
    {
        var ok = Assert.IsType<OkObjectResult>(result);
        var response = Assert.IsType<ApiResponse<T>>(ok.Value);
        Assert.True(response.Success);
        return response.Data!;
    }

    private static void AssertBadRequest(IActionResult result, string message)
    {
        var bad = Assert.IsType<BadRequestObjectResult>(result);
        var response = Assert.IsType<ApiResponse<object>>(bad.Value);
        Assert.False(response.Success);
        Assert.Equal(message, response.Message);
    }

    private static void AssertPolicySafeCompleted(ScanResultDto dto, bool assertPolicyDetails = true)
    {
        Assert.Equal(ScanStatus.Completed, dto.Status);
        Assert.Equal(PolicyText, dto.DetectionResult);
        Assert.Null(dto.ConfidenceScore);
        Assert.Null(dto.NextScanRecommendation);
        Assert.Null(dto.NextScanDate);
        if (assertPolicyDetails) Assert.Contains("clinical_inference", dto.DetectionDetails);
        Assert.DoesNotContain("private", (dto.DetectionDetails ?? "") + (dto.AiRecommendation ?? ""), StringComparison.OrdinalIgnoreCase);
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
    public async Task ValidSubmissionStoresOnlyNormalizedImageAndPolicySafeResult()
    {
        await using var f = new Fixture();
        await f.InitializeAsync();
        var raw = Encoding.UTF8.GetBytes("raw-private-original-with-exif");

        var result = await f.ControllerFor(Owner).CreateScan(
            ScanType.SkinDisease, Form(raw, "evidence.jpg", "image/jpeg"));

        var dto = Data<ScanResultDto>(result);
        Assert.Equal(ScanType.SkinDisease, dto.ScanType);
        AssertPolicySafeCompleted(dto);
        Assert.Equal("Photo saved for your history. This preview cannot determine disease.", dto.AiRecommendation);
        Assert.Contains("research_preview", dto.DetectionDetails);
        Assert.NotNull(dto.ImageUrl);
        Assert.StartsWith("/api/v1/media/scans/owner/", dto.ImageUrl);
        Assert.EndsWith(".png", dto.ImageUrl);
        Assert.Equal(1, f.AiServer.NormalizeCalls);
        Assert.Equal(1, f.AiServer.DetectCalls);
        Assert.Equal("Bearer " + InternalKey, Assert.Single(f.AiServer.NormalizeAuth));
        Assert.Equal("Bearer " + InternalKey, Assert.Single(f.AiServer.DetectAuth));
        Assert.Equal("/api/v1/detect/skin", Assert.Single(f.AiServer.DetectPaths));

        f.Db.ChangeTracker.Clear();
        var scan = await f.Db.ScanRecords.AsNoTracking().SingleAsync();
        Assert.Equal(ScanStatus.Completed, scan.Status);
        Assert.Equal(PolicyText, scan.DetectionResult);
        Assert.Null(scan.ConfidenceScore);
        Assert.Null(scan.NextScanRecommendation);
        Assert.Null(scan.NextScanDate);
        Assert.NotNull(scan.CompletedAt);
        Assert.Equal(scan.ImageUrl, dto.ImageUrl);
        Assert.StartsWith("scans/owner/", scan.ImageBlobName);

        var stored = await f.Db.StoredMedia.AsNoTracking().SingleAsync();
        Assert.Equal(Owner, stored.UserId);
        Assert.Equal(scan.ImageBlobName, stored.BlobName);
        var file = Assert.Single(Directory.GetFiles(f.PrivateRoot, "*", SearchOption.AllDirectories));
        Assert.Equal(NormalizedPng, await File.ReadAllBytesAsync(file));
        Assert.DoesNotContain("raw-private-original", Encoding.UTF8.GetString(await File.ReadAllBytesAsync(file)));

        var createAudit = await f.Db.AuditLogs.AsNoTracking().SingleAsync(a => a.Action == "Scan.Create");
        Assert.True(createAudit.Success);
        Assert.Equal(Owner, createAudit.UserId);
        Assert.Equal("ScanRecord", createAudit.EntityType);
        Assert.Equal(scan.Id.ToString(), createAudit.EntityId);
        Assert.Null(createAudit.OldValues);
        Assert.Null(createAudit.NewValues);
        Assert.Null(createAudit.ErrorMessage);

        var media = f.MediaFor(Owner);
        var fileResult = Assert.IsType<FileStreamResult>(await media.Get(scan.ImageBlobName!));
        Assert.Equal("image/png", fileResult.ContentType);
        Assert.Equal("no-store", media.Response.Headers.CacheControl.ToString());
        using var downloaded = new MemoryStream();
        await fileResult.FileStream.CopyToAsync(downloaded);
        Assert.Equal(NormalizedPng, downloaded.ToArray());
        var mediaAudit = await f.Db.AuditLogs.AsNoTracking().SingleAsync(a => a.Action == "Media.Read");
        Assert.True(mediaAudit.Success);
        Assert.Equal(Owner, mediaAudit.UserId);
        Assert.Equal(scan.ImageBlobName, mediaAudit.EntityId);
    }

    [Fact]
    public async Task OwnerDetailHistoryRecentAndCompareStayConsistentAndPolicySafe()
    {
        await using var f = new Fixture();
        await f.InitializeAsync();
        var firstId = Data<ScanResultDto>(await f.ControllerFor(Owner).CreateScan(
            ScanType.SkinDisease, Form(fileName: "first.jpg"))).Id;
        var firstRecord = await f.Db.ScanRecords.SingleAsync(s => s.Id == firstId);
        firstRecord.CreatedAt = DateTime.UtcNow.AddHours(-2);
        await f.Db.SaveChangesAsync();

        var second = Data<ScanResultDto>(await f.ControllerFor(Owner).CreateScan(
            ScanType.SkinDisease, Form(fileName: "second.jpg")));

        var detail = Data<ScanResultDto>(await f.ControllerFor(Owner).GetScan(firstId));
        Assert.Equal(firstId, detail.Id);
        AssertPolicySafeCompleted(detail);

        var history = Data<ScanHistoryDto>(await f.ControllerFor(Owner).GetHistory(ScanType.SkinDisease, 1, 10));
        Assert.Equal(2, history.TotalCount);
        Assert.Equal([second.Id, firstId], history.Scans.Select(s => s.Id).ToArray());
        Assert.All(history.Scans, dto => AssertPolicySafeCompleted(dto));

        var recent = Data<List<ScanResultDto>>(await f.ControllerFor(Owner).GetRecent(5));
        Assert.Equal([second.Id, firstId], recent.Select(s => s.Id).ToArray());
        Assert.All(recent, dto => AssertPolicySafeCompleted(dto));

        var comparison = Data<ScanResultDto>(await f.ControllerFor(Owner).Compare(firstId, second.Id));
        Assert.Equal(second.Id, comparison.Id);
        AssertPolicySafeCompleted(comparison, assertPolicyDetails: false);
        using var json = JsonDocument.Parse(comparison.DetectionDetails!);
        var root = json.RootElement;
        Assert.False(root.GetProperty("ClinicalComparisonAvailable").GetBoolean());
        Assert.False(root.GetProperty("ClinicalInference").GetBoolean());
        Assert.Equal(JsonValueKind.Null, root.GetProperty("CurrentConfidence").ValueKind);
        Assert.Equal(JsonValueKind.Null, root.GetProperty("PreviousConfidence").ValueKind);
        Assert.Equal(PolicyText, root.GetProperty("CurrentScan").GetString());
        Assert.Equal(PolicyText, root.GetProperty("PreviousScan").GetString());
        Assert.DoesNotContain("confidence\":0", comparison.DetectionDetails!, StringComparison.OrdinalIgnoreCase);

        f.Db.ChangeTracker.Clear();
        var actions = await f.Db.AuditLogs.AsNoTracking().Select(a => a.Action).ToListAsync();
        Assert.Contains("Scan.Read", actions);
        Assert.Contains("Scan.HistoryRead", actions);
        Assert.Contains("Scan.RecentRead", actions);
        Assert.Contains("Scan.CompareRead", actions);
    }

    [Fact]
    public async Task CrossUserDetailHistoryCompareAndMediaAreDenied()
    {
        await using var f = new Fixture();
        await f.InitializeAsync();
        var ownerScan = Data<ScanResultDto>(await f.ControllerFor(Owner).CreateScan(
            ScanType.SkinDisease, Form(fileName: "owner.jpg")));
        var otherScan = Data<ScanResultDto>(await f.ControllerFor(Other).CreateScan(
            ScanType.Anemia, Form(fileName: "other.jpg")));

        var ownerRecord = await f.Db.ScanRecords.AsNoTracking().SingleAsync(s => s.Id == ownerScan.Id);
        var otherRecord = await f.Db.ScanRecords.AsNoTracking().SingleAsync(s => s.Id == otherScan.Id);

        Assert.IsType<NotFoundObjectResult>(await f.ControllerFor(Other).GetScan(ownerScan.Id));
        Assert.IsType<NotFoundObjectResult>(await f.ControllerFor(Owner).GetScan(otherScan.Id));

        var otherHistory = Data<ScanHistoryDto>(await f.ControllerFor(Other).GetHistory(null, 1, 10));
        Assert.Equal([otherScan.Id], otherHistory.Scans.Select(s => s.Id).ToArray());
        var otherRecent = Data<List<ScanResultDto>>(await f.ControllerFor(Other).GetRecent(5));
        Assert.Equal([otherScan.Id], otherRecent.Select(s => s.Id).ToArray());

        await Assert.ThrowsAsync<KeyNotFoundException>(() =>
            f.ControllerFor(Other).Compare(ownerScan.Id, otherScan.Id));
        await Assert.ThrowsAsync<KeyNotFoundException>(() =>
            f.ControllerFor(Other).DeleteScan(ownerScan.Id));

        var downloadsBefore = f.RawStorage.Downloads;
        Assert.IsType<NotFoundResult>(await f.MediaFor(Other).Get(recordBlobName(ownerRecord)));
        Assert.IsType<NotFoundResult>(await f.MediaFor(Owner).Get(recordBlobName(otherRecord)));
        Assert.Equal(downloadsBefore, f.RawStorage.Downloads);
        Assert.Empty(await f.Db.AuditLogs.AsNoTracking().Where(a => a.Action == "Media.Read").ToListAsync());
    }

    private static string recordBlobName(ScanRecord record) => record.ImageBlobName!;

    [Fact]
    public async Task OwnerDeleteSoftDeletesScanAndHidesDetailHistoryRecentAndMedia()
    {
        await using var f = new Fixture();
        await f.InitializeAsync();
        var created = Data<ScanResultDto>(await f.ControllerFor(Owner).CreateScan(
            ScanType.Wound, Form(fileName: "wound.jpg")));
        var record = await f.Db.ScanRecords.AsNoTracking().SingleAsync(s => s.Id == created.Id);
        var blobName = recordBlobName(record);

        Assert.IsType<OkObjectResult>(await f.ControllerFor(Owner).DeleteScan(created.Id));

        f.Db.ChangeTracker.Clear();
        Assert.True((await f.Db.ScanRecords.IgnoreQueryFilters().AsNoTracking().SingleAsync()).IsDeleted);
        Assert.IsType<NotFoundObjectResult>(await f.ControllerFor(Owner).GetScan(created.Id));
        Assert.Empty(Data<ScanHistoryDto>(await f.ControllerFor(Owner).GetHistory(null, 1, 10)).Scans);
        Assert.Empty(Data<List<ScanResultDto>>(await f.ControllerFor(Owner).GetRecent(5)));
        Assert.IsType<NotFoundResult>(await f.MediaFor(Owner).Get(blobName));
        Assert.Contains(await f.Db.AuditLogs.AsNoTracking().Select(a => a.Action).ToListAsync(), a => a == "Scan.Delete");
    }

    [Fact]
    public async Task UndefinedScanTypeMissingEmptyImageAndUnsupportedMimeAreRejectedBeforeService()
    {
        var probe = new ProbeScanService();
        await using var f = new Fixture();
        await f.InitializeAsync();
        var controller = f.ControllerFor(Owner, probe);

        AssertBadRequest(await controller.CreateScan(ScanType.SkinDisease, null),
            "A valid scan type and image are required.");
        AssertBadRequest(await controller.CreateScan(ScanType.SkinDisease, Form([])),
            "A valid scan type and image are required.");
        AssertBadRequest(await controller.CreateScan((ScanType)999, Form()),
            "A valid scan type and image are required.");
        AssertBadRequest(await controller.CreateScan(ScanType.SkinDisease, Form(fileName: "photo.jpg", contentType: "image/gif")),
            "Only JPEG, PNG, and WebP images are allowed.");
        AssertBadRequest(await controller.CreateScan(ScanType.SkinDisease, Form(fileName: "photo.png", contentType: "text/html")),
            "Only JPEG, PNG, and WebP images are allowed.");
        AssertBadRequest(await controller.CreateScan(ScanType.SkinDisease, Form(fileName: "photo.png", contentType: "image/svg+xml")),
            "Only JPEG, PNG, and WebP images are allowed.");
        Assert.Equal(0, probe.CreateCalls);
    }

    [Fact]
    public async Task OversizedImageIsRejectedBeforeService()
    {
        var probe = new ProbeScanService();
        await using var f = new Fixture();
        await f.InitializeAsync();
        var oversized = Form(fileName: "huge.jpg", contentType: "image/jpeg");
        oversized.Length = 10 * 1024 * 1024 + 1;

        AssertBadRequest(await f.ControllerFor(Owner, probe).CreateScan(ScanType.SkinDisease, oversized),
            "Image size must be under 10MB.");
        Assert.Equal(0, probe.CreateCalls);
    }

    [Fact]
    public void SubmitEndpointRequiresAuthorizationAndUploadSizeLimitMetadata()
    {
        var type = typeof(ScanController);
        Assert.NotNull(type.GetCustomAttribute<AuthorizeAttribute>(inherit: true));
        Assert.Null(type.GetCustomAttribute<AllowAnonymousAttribute>(inherit: true));
        Assert.Equal("api/v1/[controller]", type.GetCustomAttribute<RouteAttribute>()!.Template);
        var create = type.GetMethod(nameof(ScanController.CreateScan))!;
        Assert.NotNull(create.GetCustomAttribute<HttpPostAttribute>());
        var limit = create.GetCustomAttribute<RequestSizeLimitAttribute>();
        Assert.NotNull(limit);
        var metadata = Assert.IsAssignableFrom<IRequestSizeLimitMetadata>(limit);
        Assert.Equal(10 * 1024 * 1024, metadata.MaxRequestBodySize);
        var scanTypeParameter = create.GetParameters().Single(p => p.ParameterType == typeof(ScanType));
        Assert.NotNull(scanTypeParameter.GetCustomAttribute<FromFormAttribute>());
        Assert.Contains(create.GetParameters(), p => p.ParameterType == typeof(IFormFile));
        Assert.All(type.GetMethods(BindingFlags.Instance | BindingFlags.Public | BindingFlags.DeclaredOnly),
            method => Assert.Null(method.GetCustomAttribute<AllowAnonymousAttribute>()));
        foreach (var action in new[]
                 {
                     nameof(ScanController.GetScan), nameof(ScanController.GetHistory),
                     nameof(ScanController.GetRecent), nameof(ScanController.Compare),
                     nameof(ScanController.DeleteScan)
                 })
            Assert.NotNull(type.GetMethod(action));
    }

    [Fact]
    public async Task DisguisedUnsupportedImageFailsSanitizationAndMarksScanFailedWithoutRawStorage()
    {
        await using var f = new Fixture();
        await f.InitializeAsync();
        f.AiServer.NormalizeResponse = _ => new HttpResponseMessage(HttpStatusCode.UnsupportedMediaType);

        await Assert.ThrowsAsync<ArgumentException>(() =>
            f.ControllerFor(Owner).CreateScan(
                ScanType.SkinDisease, Form(Encoding.UTF8.GetBytes("GIF89a-private"), "photo.png", "image/png")));

        Assert.Equal(1, f.AiServer.NormalizeCalls);
        Assert.Equal(0, f.AiServer.DetectCalls);
        Assert.Empty(await f.Db.StoredMedia.AsNoTracking().ToListAsync());
        Assert.Empty(Directory.GetFiles(f.PrivateRoot, "*", SearchOption.AllDirectories));

        f.Db.ChangeTracker.Clear();
        var scan = await f.Db.ScanRecords.AsNoTracking().SingleAsync();
        Assert.Equal(ScanStatus.Failed, scan.Status);
        Assert.Null(scan.CompletedAt);
        Assert.Null(scan.ImageUrl);
        Assert.Null(scan.ImageBlobName);
        Assert.Null(scan.DetectionResult);
        Assert.Null(scan.ConfidenceScore);
        Assert.Null(scan.DetectionDetails);
        Assert.Null(scan.AiRecommendation);
        Assert.Null(scan.NextScanRecommendation);
        Assert.Null(scan.NextScanDate);
        var audit = await f.Db.AuditLogs.AsNoTracking().SingleAsync();
        Assert.False(audit.Success);
        Assert.Equal("scan_processing_failed", audit.ErrorMessage);
        Assert.Equal(Owner, audit.UserId);
        Assert.Equal(scan.Id.ToString(), audit.EntityId);
        Assert.Null(audit.NewValues);
        Assert.Null(audit.OldValues);

        var detail = Data<ScanResultDto>(await f.ControllerFor(Owner).GetScan(scan.Id));
        AssertPolicySafeFailed(detail);
    }

    [Fact]
    public async Task RawStorageFailureMarksScanFailedAndLeavesNoMediaOrFile()
    {
        await using var f = new Fixture();
        await f.InitializeAsync();
        f.RawStorage.FailUploads = true;

        await Assert.ThrowsAsync<IOException>(() =>
            f.ControllerFor(Owner).CreateScan(ScanType.Anemia, Form(fileName: "blood.jpg")));

        Assert.Equal(1, f.AiServer.NormalizeCalls);
        Assert.Equal(0, f.AiServer.DetectCalls);
        Assert.Equal(1, f.RawStorage.Uploads);
        Assert.Empty(await f.Db.StoredMedia.AsNoTracking().ToListAsync());
        Assert.Empty(Directory.GetFiles(f.PrivateRoot, "*", SearchOption.AllDirectories));

        f.Db.ChangeTracker.Clear();
        var scan = await f.Db.ScanRecords.AsNoTracking().SingleAsync();
        Assert.Equal(ScanStatus.Failed, scan.Status);
        Assert.Null(scan.CompletedAt);
        Assert.Null(scan.DetectionResult);
        Assert.Null(scan.DetectionDetails);
        Assert.Null(scan.ImageUrl);
        var audit = await f.Db.AuditLogs.AsNoTracking().SingleAsync();
        Assert.False(audit.Success);
        Assert.Equal("scan_processing_failed", audit.ErrorMessage);
    }

    [Fact]
    public async Task AiUnavailableMarksScanFailedWithoutUpstreamErrorDetailInAudit()
    {
        await using var f = new Fixture();
        await f.InitializeAsync();
        f.AiServer.DetectResponse = _ => throw new HttpRequestException("private-patient-provider-error");

        await Assert.ThrowsAsync<HttpRequestException>(() =>
            f.ControllerFor(Owner).CreateScan(ScanType.Anemia, Form(fileName: "blood.jpg")));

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
        var audit = await f.Db.AuditLogs.AsNoTracking().SingleAsync();
        Assert.False(audit.Success);
        Assert.Equal("scan_processing_failed", audit.ErrorMessage);
        Assert.DoesNotContain("private-patient", audit.ErrorMessage);

        var detail = Data<ScanResultDto>(await f.ControllerFor(Owner).GetScan(scan.Id));
        AssertPolicySafeFailed(detail);
    }

    [Fact]
    public async Task AiTimeoutMarksScanFailedWithTimeoutAuditCode()
    {
        await using var f = new Fixture();
        await f.InitializeAsync();
        f.AiServer.DetectResponse = _ => throw new TaskCanceledException("fixture AI timeout");

        await Assert.ThrowsAsync<TaskCanceledException>(() =>
            f.ControllerFor(Owner).CreateScan(ScanType.Posture, Form(fileName: "posture.jpg")));

        f.Db.ChangeTracker.Clear();
        var scan = await f.Db.ScanRecords.AsNoTracking().SingleAsync();
        Assert.Equal(ScanStatus.Failed, scan.Status);
        Assert.Null(scan.CompletedAt);
        Assert.Null(scan.DetectionResult);
        var audit = await f.Db.AuditLogs.AsNoTracking().SingleAsync();
        Assert.False(audit.Success);
        Assert.Equal("processing_timeout", audit.ErrorMessage);
    }

    [Theory]
    [InlineData("not-json-private-marker")]
    [InlineData("{\"result\":\"Inconclusive — clinical model not validated\",\"confidence\":0,\"details\":{\"module\":\"eye\",\"clinical_inference\":false}}")]
    public async Task MalformedOrWrongTaskAiResponseMarksScanFailed(string body)
    {
        await using var f = new Fixture();
        await f.InitializeAsync();
        f.AiServer.DetectResponse = _ => new HttpResponseMessage(HttpStatusCode.OK)
        {
            Content = new StringContent(body, Encoding.UTF8, "application/json")
        };

        await Assert.ThrowsAsync<HttpRequestException>(() =>
            f.ControllerFor(Owner).CreateScan(ScanType.SkinDisease, Form(fileName: "skin.jpg")));

        f.Db.ChangeTracker.Clear();
        var scan = await f.Db.ScanRecords.AsNoTracking().SingleAsync();
        Assert.Equal(ScanStatus.Failed, scan.Status);
        Assert.Null(scan.CompletedAt);
        Assert.Null(scan.DetectionResult);
        Assert.Null(scan.DetectionDetails);
        var audit = await f.Db.AuditLogs.AsNoTracking().SingleAsync();
        Assert.False(audit.Success);
        Assert.Equal("scan_processing_failed", audit.ErrorMessage);
        Assert.DoesNotContain("private-marker", audit.ErrorMessage);
    }

    [Fact]
    public async Task UnsafeUpstreamPredictionIsStoredAndReturnedAsPolicyAbstention()
    {
        await using var f = new Fixture();
        await f.InitializeAsync();
        const string unsafeBody = """
            {"result":"Melanoma detected","confidence":0.99,"details":{"module":"skin","clinical_inference":true,"clinical_approved":true,"lesion":"private-lesion"},"recommendation":"Take private-drug","next_scan_days":1}
            """;
        f.AiServer.DetectResponse = _ => new HttpResponseMessage(HttpStatusCode.OK)
        {
            Content = new StringContent(unsafeBody, Encoding.UTF8, "application/json")
        };

        var dto = Data<ScanResultDto>(await f.ControllerFor(Owner).CreateScan(
            ScanType.SkinDisease, Form(fileName: "skin.jpg")));
        AssertPolicySafeCompleted(dto);
        var serialized = JsonSerializer.Serialize(dto);
        Assert.DoesNotContain("Melanoma", serialized, StringComparison.OrdinalIgnoreCase);
        Assert.DoesNotContain("private-lesion", serialized, StringComparison.OrdinalIgnoreCase);
        Assert.DoesNotContain("private-drug", serialized, StringComparison.OrdinalIgnoreCase);
        Assert.DoesNotContain("\"clinical_approved\":true", dto.DetectionDetails, StringComparison.OrdinalIgnoreCase);
        Assert.Contains("\"clinical_inference\":false", dto.DetectionDetails, StringComparison.OrdinalIgnoreCase);

        f.Db.ChangeTracker.Clear();
        var scan = await f.Db.ScanRecords.AsNoTracking().SingleAsync();
        Assert.Equal(PolicyText, scan.DetectionResult);
        Assert.Null(scan.ConfidenceScore);
        Assert.Null(scan.NextScanRecommendation);
        Assert.Null(scan.NextScanDate);
        Assert.DoesNotContain("Melanoma", scan.DetectionResult!);
        Assert.DoesNotContain("private", scan.DetectionDetails!, StringComparison.OrdinalIgnoreCase);
        Assert.DoesNotContain("private", scan.AiRecommendation!, StringComparison.OrdinalIgnoreCase);
        var audit = await f.Db.AuditLogs.AsNoTracking().SingleAsync(a => a.Action == "Scan.Create");
        Assert.True(audit.Success);
        Assert.Null(audit.NewValues);
        Assert.Null(audit.OldValues);

        var detail = Data<ScanResultDto>(await f.ControllerFor(Owner).GetScan(scan.Id));
        AssertPolicySafeCompleted(detail);
        var history = Data<ScanHistoryDto>(await f.ControllerFor(Owner).GetHistory(null, 1, 10));
        Assert.All(history.Scans, dto => AssertPolicySafeCompleted(dto));
        var recent = Data<List<ScanResultDto>>(await f.ControllerFor(Owner).GetRecent(5));
        Assert.All(recent, dto => AssertPolicySafeCompleted(dto));
    }

    [Fact]
    public async Task CompletionPersistenceFailureClearsResultFieldsAndMarksScanFailed()
    {
        await using var f = new Fixture();
        await f.InitializeAsync();
        var failing = new ScanService(new FailOnSaveContext(f.Db, failAt: 2), f.Storage, f.Ai, f.Audit);

        await Assert.ThrowsAsync<IOException>(() =>
            f.ControllerFor(Owner, failing).CreateScan(ScanType.EyeDisease, Form(fileName: "eye.jpg")));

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
        Assert.NotNull(scan.ImageBlobName);
        var audit = await f.Db.AuditLogs.AsNoTracking().SingleAsync();
        Assert.False(audit.Success);
        Assert.Equal("scan_processing_failed", audit.ErrorMessage);
        Assert.Equal(scan.Id.ToString(), audit.EntityId);

        var detail = Data<ScanResultDto>(await f.ControllerFor(Owner).GetScan(scan.Id));
        AssertPolicySafeFailed(detail);
    }

    [Fact]
    public async Task InitialPersistenceFailureDoesNotCallStorageOrAiOrCreateAudit()
    {
        await using var f = new Fixture();
        await f.InitializeAsync();
        var failing = new ScanService(new FailOnSaveContext(f.Db, failAt: 1), f.Storage, f.Ai, f.Audit);

        await Assert.ThrowsAsync<IOException>(() =>
            f.ControllerFor(Owner, failing).CreateScan(ScanType.TongueDiagnosis, Form(fileName: "tongue.jpg")));

        Assert.Equal(0, f.AiServer.NormalizeCalls);
        Assert.Equal(0, f.AiServer.DetectCalls);
        Assert.Equal(0, f.RawStorage.Uploads);
        f.Db.ChangeTracker.Clear();
        Assert.Empty(await f.Db.ScanRecords.AsNoTracking().ToListAsync());
        Assert.Empty(await f.Db.AuditLogs.AsNoTracking().ToListAsync());
        Assert.Empty(await f.Db.StoredMedia.AsNoTracking().ToListAsync());
        Assert.Empty(Directory.GetFiles(f.PrivateRoot, "*", SearchOption.AllDirectories));
    }

    [Fact]
    public async Task RepeatedSubmissionCreatesDistinctScansAndBlobsUnderExistingContract()
    {
        await using var f = new Fixture();
        await f.InitializeAsync();
        var file = Form(fileName: "repeat.jpg");
        var first = Data<ScanResultDto>(await f.ControllerFor(Owner).CreateScan(ScanType.SkinDisease, file));
        var second = Data<ScanResultDto>(await f.ControllerFor(Owner).CreateScan(ScanType.SkinDisease, file));

        Assert.NotEqual(first.Id, second.Id);
        Assert.NotEqual(first.ImageUrl, second.ImageUrl);
        AssertPolicySafeCompleted(first);
        AssertPolicySafeCompleted(second);
        Assert.Equal(2, f.AiServer.NormalizeCalls);
        Assert.Equal(2, f.AiServer.DetectCalls);
        f.Db.ChangeTracker.Clear();
        Assert.Equal(2, await f.Db.ScanRecords.CountAsync());
        Assert.Equal(2, await f.Db.StoredMedia.CountAsync());
        Assert.Equal(2, Directory.GetFiles(f.PrivateRoot, "*", SearchOption.AllDirectories).Length);
        Assert.Equal(2, await f.Db.AuditLogs.CountAsync(a => a.Action == "Scan.Create" && a.Success));
    }
}
