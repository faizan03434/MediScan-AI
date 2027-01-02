using System.Net;
using System.Net.Http.Headers;
using System.Text;
using System.Text.Json;
using MediScan.Infra.External;

namespace MediScan.Tests;

public sealed class WoundResearchTests
{
    private static readonly string Pin = new('a',64);

    [Fact]
    public void OnlyBoundedUncalibratedResearchResultsAreAccepted()
    {
        var result = new Dictionary<string,object?>
        {
            ["area_px"]=900, ["width"]=96, ["height"]=96, ["mask_status"]="interior",
            ["stage"]=null, ["area_cm2"]=null, ["status"]="uncalibrated", ["stage_status"]="unavailable",
            ["research_only"]=true, ["clinical_approved"]=false, ["checkpoint_sha256"]=Pin
        };
        var parsed = WoundResearchService.Parse(JsonSerializer.SerializeToUtf8Bytes(result));
        Assert.Equal(900, parsed.AreaPx);
        Assert.Null(parsed.AreaCm2);
        Assert.Null(parsed.Stage);
        foreach (var (key,value) in new (string,object)[] {
            ("area_px",-1),("area_px",99999),("height",0),("width",int.MaxValue),
            ("mask_status","empty"),("status","calibrated"),("stage","Fresh"),("area_cm2",1),
            ("stage_status","ready"),("research_only",false),("clinical_approved",true),
            ("checkpoint_sha256","unknown"),("other","unexpected")
        })
        {
            var bad = new Dictionary<string,object?>(result) { [key]=value };
            Assert.Throws<HttpRequestException>(() =>
                WoundResearchService.Parse(JsonSerializer.SerializeToUtf8Bytes(bad)));
        }
        Assert.Throws<HttpRequestException>(() => WoundResearchService.Parse(Encoding.UTF8.GetBytes("[]")));
    }

    private static async Task<HttpResponseMessage> Post(HttpClient client, bool declare = true, bool duplicate = false)
    {
        using var request = new HttpRequestMessage(HttpMethod.Post, "/api/v1/research/wound/segment");
        if (declare) request.Headers.Add("X-Research-Input", "synthetic");
        var data = new MultipartFormDataContent();
        var file = new ByteArrayContent(Convert.FromBase64String("iVBORw0KGgoAAAANSUhEUgAAAGAAAABgCAIAAABt+uBvAAABAklEQVR4nO3aQQ1CQRBEQSyBVJxgCC04IAT+9DRQyRPQW9ed0/121ZNO6wvKAwQIECBAxQECBAgQoOIAAQIECFBxgAABAgSoOECAAAECVBwgQF8NdD1fXukfgV6kWWdaAHqDZpEpDfShTt4oB3QITZ4pBHS4TswoATSkkzECtA00qhMwmgUK6EwbAdoDiumMGgFaAgrrzBkBAgQIECBAgAABAgQIEKDfAcobDb0C0B5Q0mjuCYBWgTJGo/v9iwHqB5ozCix33VEDdCBTcrALsz6gt5lWdrpy7QbqDxAgQIAAFQcIECBAgIoDBAgQIEDFAQIECBCg4gABAgQIUHGAAH3WAxbb9R+neJyGAAAAAElFTkSuQmCC"));
        file.Headers.ContentType = new MediaTypeHeaderValue("image/png");
        data.Add(file, "image", "synthetic.png");
        if (duplicate)
            data.Add(new ByteArrayContent([1, 2]), "image", "extra.png");
        request.Content = data;
        return await client.SendAsync(request);
    }

    [Fact, Trait("Category","FullHostIntegration")]
    public async Task AdminIsBlockedByDefault()
    {
        await using var host = await TestApiHost.StartAsync("wound-off","http://127.0.0.1:1","fixture");
        using var client = host.CreateClient();
        var admin = await host.CreateIdentityAsync("Admin");
        client.DefaultRequestHeaders.Authorization = new("Bearer",await host.LoginAsync(client,admin));
        using var denied = await Post(client);
        Assert.Equal(HttpStatusCode.Forbidden, denied.StatusCode);
    }

    [Fact, Trait("Category","FullHostIntegration")]
    public async Task SyntheticRequestRequiresRoleDeclarationAndAudit()
    {
        var path = Environment.GetEnvironmentVariable("MEDISCAN_WOUND_CHECKPOINT");
        var pin = Environment.GetEnvironmentVariable("MEDISCAN_WOUND_SHA256");
        var loaded = !string.IsNullOrWhiteSpace(path);
        Assert.Equal(loaded,!string.IsNullOrWhiteSpace(pin));
        var ai = new FastAiServerFixture();
        try
        {
            await ai.StartAsync(null,path,pin);
            await using var host = await TestApiHost.StartAsync("wound",ai.BaseUrl,ai.ApiKey,woundDemo:true);
            using var client = host.CreateClient();
            using var anon = await Post(client);
            Assert.Equal(HttpStatusCode.Unauthorized,anon.StatusCode);
            var user = await host.CreateIdentityAsync("User");
            client.DefaultRequestHeaders.Authorization = new("Bearer",await host.LoginAsync(client,user));
            using var denied = await Post(client);
            Assert.Equal(HttpStatusCode.Forbidden,denied.StatusCode);
            client.DefaultRequestHeaders.Authorization = null;
            var admin = await host.CreateIdentityAsync("Admin");
            client.DefaultRequestHeaders.Authorization = new("Bearer",await host.LoginAsync(client,admin));
            using var missing = await Post(client,false);
            Assert.Equal(HttpStatusCode.BadRequest,missing.StatusCode);
            using var multiple = await Post(client, duplicate: true);
            Assert.Equal(HttpStatusCode.BadRequest, multiple.StatusCode);
            using var response = await Post(client);
            Assert.Equal(loaded ? HttpStatusCode.OK : HttpStatusCode.ServiceUnavailable,response.StatusCode);
            var body = await response.Content.ReadAsStringAsync();
            Assert.False(body.Contains(ai.ApiKey) || body.Contains(host.JwtSecret) || (loaded && body.Contains(path!)));
            if (loaded)
            {
                Assert.True(response.Headers.CacheControl?.NoStore);
                using var json = JsonDocument.Parse(body);
                var data = json.RootElement.GetProperty("data");
                Assert.True(data.GetProperty("research_only").GetBoolean());
                Assert.False(data.GetProperty("clinical_approved").GetBoolean());
                Assert.Equal("uncalibrated",data.GetProperty("status").GetString());
                Assert.Equal("unavailable",data.GetProperty("stage_status").GetString());
                Assert.Equal(JsonValueKind.Null, data.GetProperty("stage").ValueKind);
                Assert.Equal(JsonValueKind.Null, data.GetProperty("area_cm2").ValueKind);
                Assert.InRange(data.GetProperty("area_px").GetInt32(),0,96*96);
                Assert.Equal(pin,data.GetProperty("checkpoint_sha256").GetString());
                Assert.DoesNotContain("base64",body);
            }
            await using var db = host.OpenDb();
            Assert.Equal(1, db.AuditLogs.Count(x => x.UserId==admin.Id && x.Action=="SyntheticWoundDemoRequested"));
            await ai.StopServerAsync();
            using var offline = await Post(client);
            Assert.Equal(HttpStatusCode.ServiceUnavailable,offline.StatusCode);
            Assert.False(host.SensitiveOutput || ai.SensitiveOutput);
        }
        finally { await ai.DisposeAsync(); }
    }
}
