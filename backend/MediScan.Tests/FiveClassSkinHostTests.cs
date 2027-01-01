using System.Diagnostics;
using System.Net;
using System.Net.Http.Headers;
using System.Text.Json;
using Xunit.Abstractions;

namespace MediScan.Tests;

[Trait("Category", "FullHostIntegration")]
public sealed class FiveClassSkinHostTests(ITestOutputHelper output)
{
    private const string Endpoint = "/api/v1/research/skin/five-class";

    private static async Task<HttpResponseMessage> Post(HttpClient client, bool declare = true)
    {
        using var request = new HttpRequestMessage(HttpMethod.Post, Endpoint);
        if (declare) request.Headers.Add("X-Research-Input", "synthetic");
        var data = new MultipartFormDataContent();
        var png = new ByteArrayContent(Convert.FromBase64String(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j6ksAAAAASUVORK5CYII="));
        png.Headers.ContentType = new MediaTypeHeaderValue("image/png");
        data.Add(png, "image", "fixture.png");
        request.Content = data;
        return await client.SendAsync(request);
    }

    [Fact]
    public async Task DisabledEvenForAdmin()
    {
        await using var host = await TestApiHost.StartAsync("disabled", "http://127.0.0.1:1", "fixture");
        using var client = host.CreateClient();
        var admin = await host.CreateIdentityAsync("Admin");
        client.DefaultRequestHeaders.Authorization = new("Bearer", await host.LoginAsync(client, admin));
        using var denied = await Post(client);
        Assert.Equal(HttpStatusCode.Forbidden, denied.StatusCode);
    }

    [Fact]
    public async Task DemoUsesRealHostsAndOptionalPinnedCheckpoint()
    {
        var path = Environment.GetEnvironmentVariable("MEDISCAN_DEMO_CHECKPOINT");
        var ai = new FastAiServerFixture();
        await ai.StartAsync(string.IsNullOrWhiteSpace(path) ? null : path);
        try
        {
            using var upstream = new HttpClient { BaseAddress = new Uri(ai.BaseUrl) };
            using var unauthorized = await Post(upstream);
            Assert.Equal(HttpStatusCode.Unauthorized, unauthorized.StatusCode);
            upstream.DefaultRequestHeaders.Authorization = new("Bearer", ai.ApiKey);
            var health = await upstream.GetStringAsync("/health");
            using var doc = JsonDocument.Parse(health);
            var model = doc.RootElement.GetProperty("skin_five_class_research");
            var configured = !string.IsNullOrWhiteSpace(path);
            Assert.Equal(configured, model.GetProperty("ready").GetBoolean());
            if (configured)
            {
                Assert.True(health.IndexOf(path!, StringComparison.Ordinal) < 0, "Checkpoint location disclosed");
                Assert.Equal("7af984d23d4313eadc7f2527d606585123f7ff4f4ee6563e6e74c3e6de3c47c4",
                    model.GetProperty("checkpoint_sha256").GetString());
            }
            await using var host = await TestApiHost.StartAsync("demo", ai.BaseUrl, ai.ApiKey, true);
            using var client = host.CreateClient();
            using var anonymous = await Post(client);
            Assert.Equal(HttpStatusCode.Unauthorized, anonymous.StatusCode);
            var user = await host.CreateIdentityAsync("User");
            client.DefaultRequestHeaders.Authorization = new("Bearer", await host.LoginAsync(client, user));
            using var forbidden = await Post(client);
            Assert.Equal(HttpStatusCode.Forbidden, forbidden.StatusCode);
            client.DefaultRequestHeaders.Authorization = null;
            var admin = await host.CreateIdentityAsync("Admin");
            client.DefaultRequestHeaders.Authorization = new("Bearer", await host.LoginAsync(client, admin));
            using var missing = await Post(client, false);
            Assert.Equal(HttpStatusCode.BadRequest, missing.StatusCode);
            for (var i = 0; i < (configured ? 4 : 1); i++)
            {
                var timer = Stopwatch.StartNew();
                using var result = await Post(client);
                var json = await result.Content.ReadAsStringAsync();
                output.WriteLine($"Synthetic request {i + 1}, HTTP {(int)result.StatusCode}, {timer.ElapsedMilliseconds} ms");
                Assert.False(json.Contains(ai.ApiKey) || json.Contains(host.JwtSecret) ||
                    (configured && json.Contains(path!)));
                Assert.Equal(configured ? HttpStatusCode.OK : HttpStatusCode.ServiceUnavailable, result.StatusCode);
                if (!configured) continue;
                Assert.True(result.Headers.CacheControl?.NoStore);
                using var payload = JsonDocument.Parse(json);
                var data = payload.RootElement.GetProperty("data");
                Assert.True(data.GetProperty("research_only").GetBoolean());
                Assert.False(data.GetProperty("clinical_approved").GetBoolean());
                Assert.Equal(new[] { "Eczema", "Melanoma", "Basal Cell Carcinoma (BCC)",
                    "Melanocytic Nevus", "Benign Keratosis-like Lesion (BKL)" },
                    data.GetProperty("class_order").EnumerateArray().Select(x => x.GetString()));
                Assert.Equal(data.GetProperty("top_probability").GetDouble(),
                    data.GetProperty("probabilities").GetProperty(data.GetProperty("top_class").GetString()!).GetDouble());
            }
            await using var db = host.OpenDb();
            Assert.Equal(configured ? 4 : 1, db.AuditLogs.Count(a =>
                a.UserId == admin.Id && a.Action == "SyntheticSkinDemoRequested"));
            await ai.StopServerAsync();
            using var offline = await Post(client);
            Assert.Equal(HttpStatusCode.ServiceUnavailable, offline.StatusCode);
            var error = await offline.Content.ReadAsStringAsync();
            Assert.Contains("temporarily unavailable", error);
            Assert.False(error.Contains(ai.ApiKey) || error.Contains(ai.BaseUrl));
            Assert.False(host.SensitiveOutput || ai.SensitiveOutput);
        }
        finally { await ai.DisposeAsync(); }
    }
}
