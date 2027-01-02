using System.Net;
using System.Text;
using MediScan.Core.DTOs.Scan;
using MediScan.Core.Entities;
using MediScan.Core.Interfaces;
using MediScan.Core.Services;
using MediScan.Infra.Data;
using MediScan.Infra.External;
using MediScan.Infra.Repositories;
using Microsoft.Data.Sqlite;
using Microsoft.EntityFrameworkCore;
using Microsoft.Extensions.Configuration;

namespace MediScan.Tests;

// Regression tests for the APP-1 scan pipeline repair: the upstream AI
// response is parsed and validated once, then passed through the single
// release-policy gate (ClinicalScanPolicy.Resolve). Policy-compatible
// upstream results are preserved; anything else fails closed to the
// release policy.
public class ScanPipelinePolicyTests
{
    private sealed class Handler(HttpContent content) : HttpMessageHandler
    {
        public string? Authorization;

        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken ct)
        {
            Authorization = request.Headers.Authorization?.ToString();
            return Task.FromResult(new HttpResponseMessage(HttpStatusCode.OK) { Content = content });
        }
    }

    private static AiInferenceService Service(HttpClient client) => new(client,
        new ConfigurationBuilder().AddInMemoryCollection(new Dictionary<string, string?> {
            ["AiServer:Url"] = "http://fixture.invalid", ["AiServer:ApiKey"] = "fixture-key" }).Build());

    private static AiInferenceResult PolicyCompatibleResult() => new()
    {
        DetectionResult = "Inconclusive — clinical model not validated",
        ConfidenceScore = 0f,
        DetectionDetails = "{\"module\":\"anemia\",\"mode\":\"research_preview\",\"clinical_inference\":false}",
        Recommendation = "Photo saved for your history. This preview cannot determine disease.",
        NextScanDays = null
    };

    [Fact]
    public async Task PolicyCompatibleUpstreamResultIsPreserved()
    {
        var body = "{\"result\":\"Inconclusive — clinical model not validated\",\"confidence\":0," +
                   "\"details\":{\"module\":\"skin\",\"mode\":\"research_preview\",\"clinical_inference\":false}," +
                   "\"recommendation\":\"Photo saved for your history.\",\"next_scan_days\":null}";
        using var client = new HttpClient(new Handler(new StringContent(body, Encoding.UTF8, "application/json")));
        var response = await Service(client).RunInferenceAsync(ScanType.SkinDisease, new MemoryStream([1]), "image/png");

        Assert.Equal("Inconclusive — clinical model not validated", response.DetectionResult);
        Assert.Equal(0f, response.ConfidenceScore);
        Assert.Null(response.NextScanDays);
        Assert.Contains("research_preview", response.DetectionDetails);
        Assert.Equal("Photo saved for your history.", response.Recommendation);
    }

    [Fact]
    public async Task UpstreamWithInvalidConfidenceFailsClosedToPolicy()
    {
        var body = "{\"result\":\"Inconclusive — clinical model not validated\",\"confidence\":0.9," +
                   "\"details\":{\"module\":\"skin\",\"mode\":\"research_preview\",\"clinical_inference\":false}}";
        using var client = new HttpClient(new Handler(new StringContent(body, Encoding.UTF8, "application/json")));
        var response = await Service(client).RunInferenceAsync(ScanType.SkinDisease, new MemoryStream([1]), "image/png");

        Assert.Contains("Inconclusive", response.DetectionResult);
        Assert.Equal(0f, response.ConfidenceScore);
        Assert.Null(response.NextScanDays);
        Assert.Contains("not_clinically_validated", response.DetectionDetails);
        Assert.DoesNotContain("\"mode\"", response.DetectionDetails);
    }

    [Fact]
    public async Task ScanServicePersistsPolicyCompatibleUpstreamValues()
    {
        await using var connection = new SqliteConnection("Data Source=:memory:"); await connection.OpenAsync();
        await using var db = new AppDbContext(new DbContextOptionsBuilder<AppDbContext>().UseSqlite(connection).Options);
        await db.Database.EnsureCreatedAsync();
        db.Users.Add(new() { Id = "owner", FullName = "Synthetic" }); await db.SaveChangesAsync();

        var service = new ScanService(db, new Storage(), new PolicyCompatibleAi(), new AuditService(db));
        var result = await service.CreateScanAsync("owner", new() { ScanType = ScanType.Anemia }, new MemoryStream([1]), "image/png");

        var scan = await db.ScanRecords.SingleAsync();
        Assert.Contains("research_preview", scan.DetectionDetails);
        Assert.Equal("Photo saved for your history. This preview cannot determine disease.", scan.AiRecommendation);

        // The API response must surface the validated (policy-compatible) stored values.
        var fetched = await service.GetScanByIdAsync(scan.Id, "owner");
        Assert.Contains("research_preview", fetched!.DetectionDetails);
        Assert.Equal("Photo saved for your history. This preview cannot determine disease.", fetched.AiRecommendation);
    }

    [Fact]
    public void ScanResultDtoSerializationUsesCamelCaseContract()
    {
        var dto = new ScanResultDto
        {
            Id = Guid.NewGuid(),
            ScanType = ScanType.Anemia,
            Status = ScanStatus.Completed,
            DetectionResult = "Inconclusive — clinical model not validated",
            DetectionDetails = "{}",
            CreatedAt = DateTime.UtcNow
        };
        var json = System.Text.Json.JsonSerializer.Serialize(dto, new System.Text.Json.JsonSerializerOptions { PropertyNamingPolicy = System.Text.Json.JsonNamingPolicy.CamelCase });
        Assert.Contains("\"id\"", json);
        Assert.Contains("\"detectionResult\"", json);
        Assert.Contains("\"confidenceScore\"", json);
    }

    private sealed class Storage : IStorageService
    {
        public Task<(string Url, string BlobName)> UploadAsync(Stream stream, string file, string contentType, string folder = "scans") => Task.FromResult(("/api/v1/media/fixture.png", "scans/owner/fixture.png"));
        public Task DeleteAsync(string blobName) => Task.CompletedTask;
        public Task<Stream> DownloadAsync(string blobName) => Task.FromResult<Stream>(new MemoryStream([1]));
    }

    private sealed class PolicyCompatibleAi : IAiInferenceService
    {
        public Task<AiInferenceResult> RunInferenceAsync(ScanType type, Stream stream, string contentType) => Task.FromResult(PolicyCompatibleResult());
    }

    [Theory]
    [InlineData("Take medicine now", null)]
    [InlineData(null, "\"extra\":{\"clinical_approved\":true}")]
    [InlineData(null, "\"width\":{\"advice\":\"diagnosis\"}")]
    [InlineData(null, "\"clinical_inference\":true,\"clinical_inference\":false")]
    [InlineData(null, "\"mode\":\"diagnostic\"")]
    [InlineData(null, "\"clinical_approved\":\"true\"")]
    public void RejectsUntrustedPreviewFields(string? advice, string? extra)
    {
        var result = PolicyCompatibleResult();
        if (advice != null) result.Recommendation = advice;
        if (extra != null) result.DetectionDetails = result.DetectionDetails![..^1] + "," + extra + "}";
        var safe = ClinicalScanPolicy.Resolve(result, ScanType.Anemia);
        Assert.Equal(ClinicalScanPolicy.ForCurrentRelease(ScanType.Anemia).Recommendation, safe.Recommendation);
        Assert.Equal(ClinicalScanPolicy.ForCurrentRelease(ScanType.Anemia).DetectionDetails, safe.DetectionDetails);
    }
}
