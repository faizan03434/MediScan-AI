using System.Diagnostics;
using System.Net;
using System.Net.Http.Headers;
using System.Text.Json;
using MediScan.Infra.External;
using Xunit.Abstractions;

namespace MediScan.Tests;

public class ResearchWorkflowTests(ITestOutputHelper output)
{
    private const string RoiPin = "8f2eca0af12acccb6836b795b90eeb10230f064fde98f1e1aa800e46b9e320c4";
    private const string WoundPin = "96a7227786b854b335e2b46c5c0ccb5b2ac4b53342218cb7aa0e7d2408b6b67a";
    private const string Roi = "/api/v1/research/anemia/conjunctiva-roi";

    [Fact]
    public void OnlyAcceptsBoundedGeometryFromPinnedRoi()
    {
        var data = new Dictionary<string, object> {
            ["input_size"] = new[] { 500, 400 }, ["bbox"] = new[] { 10, 20, 210, 120 },
            ["checkpoint_sha256"] = RoiPin, ["foreground_fraction"] = .05,
            ["research_only"] = true, ["clinical_approved"] = false
        };
        Assert.Equal(.05, ConjunctivaResearchService.Parse(JsonSerializer.SerializeToUtf8Bytes(data)).ForegroundFraction);
        foreach (var (name, value) in new (string, object)[] {
            ("input_size", new[]{10}), ("bbox", new[]{0,0,501,20}), ("bbox", new[]{0,0,20,20}),
            ("clinical_approved", true), ("research_only", false), ("checkpoint_sha256", WoundPin),
            ("foreground_fraction", .7), ("crop_png_base64", "private"), ("image_sha256", "private") })
        {
            var invalid = new Dictionary<string, object>(data) { [name] = value };
            Assert.Throws<HttpRequestException>(() => ConjunctivaResearchService.Parse(JsonSerializer.SerializeToUtf8Bytes(invalid)));
        }
    }

    private static async Task<HttpResponseMessage> Post(HttpClient client, string declaration)
    {
        using var request = new HttpRequestMessage(HttpMethod.Post, Roi);
        request.Headers.Add("X-Research-Input", declaration);
        var form = new MultipartFormDataContent();
        var part = new ByteArrayContent([1, 2, 3]);
        part.Headers.ContentType = new MediaTypeHeaderValue("image/png");
        form.Add(part, "image", "invalid.png");
        request.Content = form;
        return await client.SendAsync(request);
    }

    [Fact, Trait("Category", "FullHostIntegration")]
    public async Task AuthorizedImagesRequireSeparateOptIn()
    {
        await using var api = await TestApiHost.StartAsync("restricted", "http://127.0.0.1:1", "fixture", conjunctivaDemo: true);
        using var client = api.CreateClient();
        var admin = await api.CreateIdentityAsync("Admin");
        client.DefaultRequestHeaders.Authorization = new("Bearer", await api.LoginAsync(client, admin));
        using var blocked = await Post(client, "authorized-research");
        Assert.Equal(HttpStatusCode.Forbidden, blocked.StatusCode);
        using var invalid = await Post(client, "synthetic,authorized-research");
        Assert.Equal(HttpStatusCode.BadRequest, invalid.StatusCode);
        await using var db = api.OpenDb();
        Assert.Empty(db.ScanRecords);
        Assert.Empty(db.AuditLogs.Where(x => x.EntityType == "Research"));
    }

    [Fact, Trait("Category", "FullHostIntegration")]
    public async Task ResearchStaysOutsideHistory()
    {
        var live = Environment.GetEnvironmentVariable("MEDISCAN_MOBILE_RESEARCH_SMOKE") == "1";
        string? PathFor(string name) => live ? Environment.GetEnvironmentVariable(name) : null;
        await using var ai = new FastAiServerFixture();
        await ai.StartAsync(PathFor("MEDISCAN_DEMO_CHECKPOINT"), PathFor("MEDISCAN_WOUND_CHECKPOINT"),
            live ? WoundPin : null, PathFor("MEDISCAN_ROI_CHECKPOINT"), live ? RoiPin : null, allowAuthorized: true);
        await using var api = await TestApiHost.StartAsync("roi", ai.BaseUrl, ai.ApiKey,
            fiveClassDemo: true, woundDemo: true, conjunctivaDemo: true, allowAuthorized: true);
        using var client = api.CreateClient();
        var doctor = await api.CreateIdentityAsync("Doctor");
        client.DefaultRequestHeaders.Authorization = new("Bearer", await api.LoginAsync(client, doctor));
        using var denied = await Post(client, "authorized-research");
        Assert.Equal(HttpStatusCode.Forbidden, denied.StatusCode);
        client.DefaultRequestHeaders.Authorization = null;
        var admin = await api.CreateIdentityAsync("Admin");
        var token = await api.LoginAsync(client, admin);
        client.DefaultRequestHeaders.Authorization = new("Bearer", token);
        // Deliberately invalid bytes exercise the real-input gates without sending any real photo.
        using var result = await Post(client, "authorized-research");
        Assert.Equal(live ? HttpStatusCode.BadRequest : HttpStatusCode.ServiceUnavailable, result.StatusCode);
        if (!live) Assert.Contains("model-unavailable", await result.Content.ReadAsStringAsync());
        if (live)
        {
            var script = Path.GetFullPath(Path.Combine(AppContext.BaseDirectory,
                "../../../../../apps/mobile/scripts/test-research-scan.cjs"));
            var start = new ProcessStartInfo("node") {
                UseShellExecute = false, RedirectStandardOutput = true, RedirectStandardError = true,
                RedirectStandardInput = true, CreateNoWindow = true
            };
            start.ArgumentList.Add(script);
            start.ArgumentList.Add("--loopback");
            using var process = Process.Start(start)!;
            await process.StandardInput.WriteLineAsync(JsonSerializer.Serialize(new {
                gateway = api.BaseUrl, token, upstream = ai.BaseUrl, key = ai.ApiKey
            }));
            process.StandardInput.Close();
            var lines = process.StandardOutput.ReadToEndAsync();
            var errors = process.StandardError.ReadToEndAsync();
            await process.WaitForExitAsync().WaitAsync(TimeSpan.FromMinutes(4));
            var summary = await lines + await errors;
            Assert.False(summary.Contains(token) || summary.Contains(ai.ApiKey));
            output.WriteLine(summary);
            Assert.Equal(0, process.ExitCode);
        }
        await using var db = api.OpenDb();
        Assert.Empty(db.ScanRecords);
        Assert.Single(db.AuditLogs, x => x.UserId == admin.Id && x.Action == "AuthorizedConjunctivaResearchRequested");
        if (live) Assert.Equal(3, db.AuditLogs.Count(x => x.UserId == admin.Id && x.Action.StartsWith("Synthetic")));
        Assert.False(api.SensitiveOutput || ai.SensitiveOutput);
    }
}
