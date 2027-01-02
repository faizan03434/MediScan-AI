using System.Collections.Concurrent;
using System.Diagnostics;
using System.IdentityModel.Tokens.Jwt;
using System.Net;
using System.Net.Http.Headers;
using System.Net.Http.Json;
using System.Net.Sockets;
using System.Security.Claims;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;
using MediScan.API.Services;
using MediScan.Core.DTOs.Auth;
using MediScan.Core.DTOs.Common;
using MediScan.Core.DTOs.Doctor;
using MediScan.Core.DTOs.Scan;
using MediScan.Core.Entities;
using MediScan.Infra.Data;
using Microsoft.AspNetCore.Identity;
using Microsoft.Data.Sqlite;
using Microsoft.EntityFrameworkCore;
using Microsoft.IdentityModel.Tokens;

namespace MediScan.Tests;

// APP-7: real ASP.NET Core Kestrel <-> real FastAPI HTTP integration.
// Every request in these tests crosses real loopback HTTP against child
// processes launched from the already-built API DLL and the existing AI venv.
// Each API host gets its own disposable SQLite database, temp storage,
// runtime-generated keys and explicit Development/test configuration under
// the system temp directory. No repo data, SCIN data, patient data, external
// APIs, or model checkpoints are read or written.
[Trait("Category", "FullHostIntegration")]
public sealed class FullApiIntegrationFixture : IAsyncLifetime, IAsyncDisposable
{
    private readonly FastAiServerFixture _ai = new();
    private FaultUpstreamProxy? _proxy;

    public TestApiHost Main { get; private set; } = null!;
    public TestApiHost Fault { get; private set; } = null!;
    public TestApiHost Persistence { get; private set; } = null!;
    public FaultUpstreamProxy Proxy => _proxy!;
    public string AiBaseUrl => _ai.BaseUrl;
    public string AiApiKey => _ai.ApiKey;

    public async Task InitializeAsync()
    {
        await _ai.InitializeAsync();
        try
        {
            _proxy = new FaultUpstreamProxy(_ai.BaseUrl);
            await _proxy.StartAsync();

            Main = await TestApiHost.StartAsync("main", _ai.BaseUrl, _ai.ApiKey);
            Fault = await TestApiHost.StartAsync("fault", _proxy.BaseUrl, _ai.ApiKey);
            Persistence = await TestApiHost.StartAsync("persist", _ai.BaseUrl, _ai.ApiKey);
        }
        catch
        {
            await DisposeAsync();
            throw;
        }
    }

    public async Task<TestIdentity> CreateLoggedInIdentityAsync(TestApiHost host, string role)
    {
        var identity = await host.CreateIdentityAsync(role);
        using var client = host.CreateClient();
        var token = await host.LoginAsync(client, identity);
        return identity with { AccessToken = token };
    }

    async Task IAsyncLifetime.DisposeAsync() => await DisposeAsync();

    public async ValueTask DisposeAsync()
    {
        foreach (var host in new[] { Persistence, Fault, Main })
        {
            if (host is null) continue;
            try { await host.DisposeAsync(); } catch { }
        }
        if (_proxy is not null) { try { await _proxy.DisposeAsync(); } catch { } }
        try { await _ai.DisposeAsync(); } catch { }
    }
}

public sealed record TestIdentity(
    string Id,
    string Email,
    string Password,
    string FullName,
    string Role,
    string SecurityStamp,
    string? AccessToken = null);

public sealed class TestApiHost : IAsyncDisposable
{
    public const string JwtIssuer = "MediScanAI";
    public const string JwtAudience = "MediScanAIUsers";

    private readonly List<string> _redactions;
    private readonly StringBuilder _output = new();
    private readonly object _outputLock = new();
    private Process? _process;

    public string Label { get; }
    public string BaseUrl { get; private set; } = "";
    public string JwtSecret { get; } = Convert.ToHexString(RandomNumberGenerator.GetBytes(32));
    public string AiApiKey { get; }
    public string TempRoot { get; }
    public string DbPath { get; }
    public string StorageRoot { get; }

    private TestApiHost(string label, string aiBaseUrl, string aiApiKey)
    {
        Label = label;
        AiBaseUrlForProcess = aiBaseUrl;
        AiApiKey = aiApiKey;
        TempRoot = Path.Combine(Path.GetTempPath(), $"mediscan-app7-{label}-{Guid.NewGuid():N}");
        DbPath = Path.Combine(TempRoot, "mediscan.db");
        StorageRoot = Path.Combine(TempRoot, "storage");
        _redactions = [JwtSecret, aiApiKey];
    }

    public static async Task<TestApiHost> StartAsync(string label, string aiBaseUrl, string aiApiKey, bool fiveClassDemo = false, bool woundDemo = false,
        bool conjunctivaDemo = false, bool allowAuthorized = false)
    {
        var host = new TestApiHost(label, aiBaseUrl, aiApiKey);
        try
        {
            await host.StartProcessAsync(fiveClassDemo, woundDemo, conjunctivaDemo, allowAuthorized);
            return host;
        }
        catch
        {
            await host.DisposeAsync();
            throw;
        }
    }

    public HttpClient CreateClient(TimeSpan? timeout = null) =>
        new()
        {
            BaseAddress = new Uri(BaseUrl),
            Timeout = timeout ?? TimeSpan.FromSeconds(60),
        };

    public AppDbContext OpenDb()
    {
        var connection = new SqliteConnectionStringBuilder
        {
            DataSource = DbPath,
            DefaultTimeout = 30,
            Pooling = false,
        }.ToString();
        var options = new DbContextOptionsBuilder<AppDbContext>().UseSqlite(connection).Options;
        return new AppDbContext(options);
    }

    public SqliteConnection OpenRawConnection()
    {
        var connectionString = new SqliteConnectionStringBuilder
        {
            DataSource = DbPath,
            DefaultTimeout = 30,
            Pooling = false,
        }.ToString();
        return new SqliteConnection(connectionString);
    }

    public async Task<TestIdentity> CreateIdentityAsync(string role, string? fullName = null)
    {
        var id = Guid.NewGuid().ToString("N");
        var email = $"app7-{role.ToLowerInvariant()}-{id[..12]}@test.local";
        const string password = "App7TestPass123";
        var full = fullName ?? $"APP-7 Synthetic {role}";
        var stamp = Guid.NewGuid().ToString("N");
        var user = new ApplicationUser
        {
            Id = id,
            FullName = full,
            Email = email,
            NormalizedEmail = email.ToUpperInvariant(),
            UserName = email,
            NormalizedUserName = email.ToUpperInvariant(),
            EmailConfirmed = true,
            PasswordHash = "",
            SecurityStamp = stamp,
            ConcurrencyStamp = Guid.NewGuid().ToString("N"),
            Role = role,
            IsActive = true,
            LockoutEnabled = false,
            AccessFailedCount = 0,
            CreatedAt = DateTime.UtcNow,
        };
        user.PasswordHash = new PasswordHasher<ApplicationUser>().HashPassword(user, password);

        await using var db = OpenDb();
        var roleId = await db.Roles.Where(r => r.Name == role).Select(r => r.Id).SingleAsync();
        db.Users.Add(user);
        db.UserRoles.Add(new IdentityUserRole<string> { UserId = user.Id, RoleId = roleId });
        await db.SaveChangesAsync();
        return new TestIdentity(user.Id, email, password, full, role, stamp);
    }

    public async Task<string> LoginAsync(HttpClient client, TestIdentity identity)
    {
        using var response = await client.PostAsJsonAsync("/api/v1/auth/login", new LoginDto
        {
            Email = identity.Email,
            Password = identity.Password,
        });
        Assert.Equal(HttpStatusCode.OK, response.StatusCode);
        var body = await response.Content.ReadAsStringAsync();
        var parsed = JsonSerializer.Deserialize<ApiResponse<AuthResponseDto>>(body, FullApiServerIntegrationTests.JsonOptions);
        Assert.True(parsed?.Success == true);
        var token = parsed!.Data!.AccessToken;
        Assert.False(string.IsNullOrWhiteSpace(token));
        return token;
    }

    internal bool SensitiveOutput { get; private set; }

    private async Task StartProcessAsync(bool fiveClassDemo, bool woundDemo, bool conjunctivaDemo, bool allowAuthorized)
    {
        Directory.CreateDirectory(TempRoot);
        var port = GetFreePort();
        BaseUrl = $"http://127.0.0.1:{port}";

        var repoRoot = FindRepoRoot();
        var testTfm = new DirectoryInfo(AppContext.BaseDirectory.TrimEnd(Path.DirectorySeparatorChar)).Name;
        var configuration = new DirectoryInfo(AppContext.BaseDirectory.TrimEnd(Path.DirectorySeparatorChar)).Parent?.Name ?? "Release";
        var apiDll = Path.Combine(repoRoot, "backend", "MediScan.API", "bin", configuration, testTfm, "MediScan.API.dll");
        if (!File.Exists(apiDll))
            apiDll = Path.Combine(repoRoot, "backend", "MediScan.API", "bin", "Release", testTfm, "MediScan.API.dll");
        if (!File.Exists(apiDll))
            throw new FileNotFoundException("Built MediScan.API.dll was not found.", apiDll);

        var psi = new ProcessStartInfo
        {
            FileName = "dotnet",
            WorkingDirectory = TempRoot,
            UseShellExecute = false,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            CreateNoWindow = true,
        };
        psi.ArgumentList.Add(apiDll);
        psi.ArgumentList.Add("--urls");
        psi.ArgumentList.Add(BaseUrl);

        psi.Environment["ASPNETCORE_ENVIRONMENT"] = "Development";
        psi.Environment["DOTNET_ENVIRONMENT"] = "Development";
        psi.Environment["ConnectionStrings__DefaultConnection"] = $"Data Source={DbPath};Default Timeout=30;Pooling=False";
        psi.Environment["Database__Provider"] = "sqlite";
        psi.Environment["Jwt__Secret"] = JwtSecret;
        psi.Environment["Jwt__Issuer"] = JwtIssuer;
        psi.Environment["Jwt__Audience"] = JwtAudience;
        psi.Environment["Jwt__ExpiryMinutes"] = "60";
        psi.Environment["Jwt__RefreshTokenExpiryDays"] = "1";
        psi.Environment["Authentication__DataProtection__KeyDirectory"] = Path.Combine(TempRoot, "auth", "keys");
        psi.Environment["Authentication__Otp__DatabasePath"] = Path.Combine(TempRoot, "auth", "verification.db");
        psi.Environment["Privacy__DeletionLedgerPath"] = Path.Combine(TempRoot, "auth", "deletions.db");
        psi.Environment["Storage__LocalFallback__BasePath"] = StorageRoot;
        psi.Environment["Azure__StorageConnectionString"] = "";
        psi.Environment["Azure__OpenAI__Endpoint"] = "";
        psi.Environment["Azure__OpenAI__ApiKey"] = "";
        psi.Environment["OpenFDA__ApiKey"] = "";
        psi.Environment["Recommendation__Enabled"] = "false";
        psi.Environment["Email__Smtp__Username"] = "";
        psi.Environment["Email__Smtp__Password"] = "";
        psi.Environment["Authentication__Google__ClientIds__0"] = "";
        psi.Environment["Research__ConjunctivaDemo"] = conjunctivaDemo.ToString();
        psi.Environment["Research__AllowAuthorizedImages"] = allowAuthorized.ToString();
        psi.Environment["Research__WoundDemo"] = woundDemo.ToString();
        psi.Environment["Research__FiveClassDemo"] = fiveClassDemo.ToString();
        psi.Environment["AiServer__Url"] = AiBaseUrlForProcess;
        psi.Environment["AiServer__ApiKey"] = AiApiKey;
        psi.Environment["Logging__LogLevel__Default"] = "Warning";
        psi.Environment["Serilog__MinimumLevel__Default"] = "Warning";

        var process = new Process { StartInfo = psi, EnableRaisingEvents = true };
        process.OutputDataReceived += (_, e) => AppendOutput(e.Data);
        process.ErrorDataReceived += (_, e) => AppendOutput(e.Data);
        try
        {
            if (!process.Start()) throw new InvalidOperationException("Failed to start MediScan.API process.");
            _process = process;
            process.BeginOutputReadLine();
            process.BeginErrorReadLine();
            await WaitForReadyAsync(process, TimeSpan.FromSeconds(60));
        }
        catch
        {
            if (_process is not null) await StopProcessAsync();
            else process.Dispose();
            await TryDeleteTempRootAsync();
            throw;
        }
    }

    private string AiBaseUrlForProcess { get; set; } = "";

    private void AppendOutput(string? data)
    {
        if (string.IsNullOrWhiteSpace(data)) return;
        if (_redactions.Any(data.Contains)) SensitiveOutput = true;
        var safe = data;
        foreach (var secret in _redactions)
            safe = safe.Replace(secret, "[redacted]", StringComparison.Ordinal);
        if (safe.Length > 500) safe = safe[..500];
        lock (_outputLock)
        {
            if (_output.Length < 8000) _output.AppendLine(safe);
        }
    }

    private string Output()
    {
        lock (_outputLock) return _output.ToString();
    }

    private async Task WaitForReadyAsync(Process process, TimeSpan timeout)
    {
        using var client = new HttpClient { Timeout = TimeSpan.FromSeconds(2) };
        var deadline = DateTime.UtcNow + timeout;
        while (DateTime.UtcNow < deadline)
        {
            if (process.HasExited)
                throw new InvalidOperationException($"MediScan.API process exited early with code {process.ExitCode}. {Output()}");
            try
            {
                using var response = await client.GetAsync($"{BaseUrl}/api/v1/health");
                if ((int)response.StatusCode == 200) return;
            }
            catch
            {
                // Server not listening yet.
            }
            await Task.Delay(300);
        }
        throw new TimeoutException($"MediScan.API process did not become ready. {Output()}");
    }

    private async Task StopProcessAsync()
    {
        var process = _process;
        _process = null;
        if (process is null) return;
        try
        {
            if (!process.HasExited)
            {
                process.Kill(entireProcessTree: true);
                await process.WaitForExitAsync();
            }
        }
        catch
        {
            // Best-effort cleanup of only the child process we started.
        }
        finally
        {
            process.Dispose();
        }
    }

    public async ValueTask DisposeAsync()
    {
        await StopProcessAsync();
        await TryDeleteTempRootAsync();
    }

    private async Task TryDeleteTempRootAsync()
    {
        try
        {
            if (Directory.Exists(TempRoot))
            {
                for (var attempt = 0; attempt < 3 && Directory.Exists(TempRoot); attempt++)
                {
                    try { Directory.Delete(TempRoot, recursive: true); }
                    catch (IOException) when (attempt < 2) { await Task.Delay(100); }
                    catch (UnauthorizedAccessException) when (attempt < 2) { await Task.Delay(100); }
                }
            }
        }
        catch
        {
            // Best-effort temp cleanup must not mask test results.
        }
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
}

public enum FaultMode
{
    Normal,
    DetectAuthFailure,
    DetectUnavailable,
    DetectMalformed,
    DetectTimeout,
    NormalizeUnavailable,
}

// Loopback-only controlled fault upstream for deterministic post-normalization
// failure paths. It forwards normal requests to the real FastAPI process, and
// can make the preview call fail auth/unavailable/malformed/timeout while the
// real normalization call still succeeds.
public sealed class FaultUpstreamProxy : IAsyncDisposable
{
    private readonly TcpListener _listener = new(IPAddress.Loopback, 0);
    private readonly CancellationTokenSource _cts = new();
    private readonly ConcurrentDictionary<Task, byte> _handlers = new();
    private readonly HttpClient _upstream;
    private readonly string _upstreamBaseUrl;
    private readonly string _wrongApiKey = Convert.ToHexString(RandomNumberGenerator.GetBytes(32));
    private int _mode;
    private Task? _acceptLoop;

    public string BaseUrl { get; private set; } = "";

    public FaultMode Mode
    {
        get => (FaultMode)Volatile.Read(ref _mode);
        set => Volatile.Write(ref _mode, (int)value);
    }

    public FaultUpstreamProxy(string upstreamBaseUrl)
    {
        _upstreamBaseUrl = upstreamBaseUrl.TrimEnd('/');
        _upstream = new HttpClient { Timeout = TimeSpan.FromSeconds(30) };
    }

    public Task StartAsync()
    {
        _listener.Start();
        var port = ((IPEndPoint)_listener.LocalEndpoint).Port;
        BaseUrl = $"http://127.0.0.1:{port}";
        _acceptLoop = Task.Run(AcceptLoopAsync);
        return Task.CompletedTask;
    }

    private async Task AcceptLoopAsync()
    {
        while (!_cts.IsCancellationRequested)
        {
            TcpClient client;
            try
            {
                client = await _listener.AcceptTcpClientAsync(_cts.Token);
            }
            catch (OperationCanceledException) { break; }
            catch (ObjectDisposedException) { break; }
            catch (SocketException) when (_cts.IsCancellationRequested) { break; }

            var task = Task.Run(() => HandleConnectionAsync(client));
            _handlers.TryAdd(task, 0);
            _ = task.ContinueWith(t => _handlers.TryRemove(t, out _), TaskScheduler.Default);
        }
    }

    private async Task HandleConnectionAsync(TcpClient client)
    {
        using (client)
        {
            try
            {
                client.NoDelay = true;
                await using var stream = client.GetStream();
                var request = await ReadRequestAsync(stream, _cts.Token);
                if (request is null) return;
                var mode = Mode;

                if (request.Method == "POST" && request.Path.StartsWith("/api/v1/detect/", StringComparison.Ordinal))
                {
                    switch (mode)
                    {
                        case FaultMode.DetectAuthFailure:
                            await ForwardAsync(stream, request, "Bearer " + _wrongApiKey);
                            return;
                        case FaultMode.DetectUnavailable:
                            await WriteFixedAsync(stream, 503, "Service Unavailable", "application/json",
                                "{\"detail\":\"controlled preview outage\"}");
                            return;
                        case FaultMode.DetectMalformed:
                            await WriteFixedAsync(stream, 200, "OK", "application/json",
                                "{\"not_the_contract\":\"private-app7-upstream-marker\"}");
                            return;
                        case FaultMode.DetectTimeout:
                            await HoldUntilClientClosesAsync(stream);
                            return;
                    }
                }

                if (request.Method == "POST" && request.Path.StartsWith("/api/v1/images/normalize", StringComparison.Ordinal)
                    && mode == FaultMode.NormalizeUnavailable)
                {
                    await WriteFixedAsync(stream, 503, "Service Unavailable", "application/json",
                        "{\"detail\":\"controlled normalize outage\"}");
                    return;
                }

                await ForwardAsync(stream, request, null);
            }
            catch (OperationCanceledException) { }
            catch (IOException) { }
            catch (SocketException) { }
            catch
            {
                // Controlled test upstream: never disclose exceptions or secrets.
            }
        }
    }

    private async Task ForwardAsync(NetworkStream client, ProxyRequest request, string? authorizationOverride)
    {
        using var upstreamRequest = new HttpRequestMessage(
            new HttpMethod(request.Method), new Uri($"{_upstreamBaseUrl}{request.Path}"));
        if (request.Body.Length > 0 || request.Method == "POST")
        {
            var content = new ByteArrayContent(request.Body);
            if (!string.IsNullOrWhiteSpace(request.ContentType))
                content.Headers.TryAddWithoutValidation("Content-Type", request.ContentType);
            upstreamRequest.Content = content;
        }
        var authorization = authorizationOverride ?? request.Authorization;
        if (!string.IsNullOrWhiteSpace(authorization))
            upstreamRequest.Headers.TryAddWithoutValidation("Authorization", authorization);

        using var upstreamResponse = await _upstream.SendAsync(
            upstreamRequest, HttpCompletionOption.ResponseContentRead, _cts.Token);
        var body = await upstreamResponse.Content.ReadAsByteArrayAsync(_cts.Token);
        var headers = new List<string>();
        if (upstreamResponse.Content.Headers.ContentType is { } contentType)
            headers.Add($"Content-Type: {contentType}");
        if (upstreamResponse.Headers.CacheControl is { } cacheControl)
            headers.Add($"Cache-Control: {cacheControl}");
        if (upstreamResponse.Headers.TryGetValues("X-Content-Type-Options", out var xcto))
            headers.Add("X-Content-Type-Options: " + string.Join(",", xcto));
        if (upstreamResponse.Headers.TryGetValues("WWW-Authenticate", out var wwwAuth))
            headers.Add("WWW-Authenticate: " + string.Join(",", wwwAuth));
        await WriteResponseAsync(client, (int)upstreamResponse.StatusCode,
            upstreamResponse.ReasonPhrase ?? "OK", body, headers, _cts.Token);
    }

    private static async Task WriteFixedAsync(NetworkStream stream, int status, string reason,
        string contentType, string body) =>
        await WriteResponseAsync(stream, status, reason, Encoding.UTF8.GetBytes(body),
            [$"Content-Type: {contentType}"], CancellationToken.None);

    private static async Task WriteResponseAsync(NetworkStream stream, int status, string reason,
        byte[] body, IEnumerable<string> extraHeaders, CancellationToken ct)
    {
        var builder = new StringBuilder();
        builder.Append("HTTP/1.1 ").Append(status).Append(' ').Append(reason).Append("\r\n");
        builder.Append("Content-Length: ").Append(body.Length).Append("\r\n");
        builder.Append("Connection: close\r\n");
        foreach (var header in extraHeaders)
            builder.Append(header).Append("\r\n");
        builder.Append("\r\n");
        await stream.WriteAsync(Encoding.ASCII.GetBytes(builder.ToString()), ct);
        if (body.Length > 0) await stream.WriteAsync(body, ct);
        await stream.FlushAsync(ct);
    }

    private async Task HoldUntilClientClosesAsync(NetworkStream stream)
    {
        using var linked = CancellationTokenSource.CreateLinkedTokenSource(_cts.Token);
        var readTask = stream.ReadAsync(new byte[1], linked.Token).AsTask();
        try
        {
            var delay = Task.Delay(Timeout.InfiniteTimeSpan, linked.Token);
            await Task.WhenAny(readTask, delay);
        }
        finally
        {
            linked.Cancel();
            try { await readTask; } catch { }
        }
    }

    private static async Task<ProxyRequest?> ReadRequestAsync(NetworkStream stream, CancellationToken ct)
    {
        using var headerBytes = new MemoryStream();
        var one = new byte[1];
        var matched = 0;
        while (headerBytes.Length < 64 * 1024)
        {
            var read = await stream.ReadAsync(one, ct);
            if (read == 0) return null;
            var b = one[0];
            headerBytes.WriteByte(b);
            matched = (matched, b) switch
            {
                (0, 13) => 1,
                (1, 10) => 2,
                (2, 13) => 3,
                (3, 10) => 4,
                (_, 13) => 1,
                (_, 10) => 2,
                _ => 0,
            };
            if (matched == 4) break;
        }
        if (matched != 4) return null;

        var headerText = Encoding.ASCII.GetString(headerBytes.ToArray());
        var lines = headerText.Split("\r\n", StringSplitOptions.None);
        var requestLine = lines[0].Split(' ', 3);
        if (requestLine.Length < 2) return null;
        var method = requestLine[0];
        var path = requestLine[1];
        var headers = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        foreach (var line in lines.Skip(1))
        {
            if (string.IsNullOrEmpty(line)) continue;
            var colon = line.IndexOf(':');
            if (colon <= 0) continue;
            headers[line[..colon].Trim()] = line[(colon + 1)..].Trim();
        }
        headers.TryGetValue("Authorization", out var authorization);
        headers.TryGetValue("Content-Type", out var contentType);

        byte[] body;
        if (headers.TryGetValue("Expect", out var expect) &&
            expect.Contains("100-continue", StringComparison.OrdinalIgnoreCase))
        {
            await stream.WriteAsync("HTTP/1.1 100 Continue\r\n\r\n"u8.ToArray(), ct);
            await stream.FlushAsync(ct);
        }
        if (headers.TryGetValue("Transfer-Encoding", out var transfer) &&
            transfer.Contains("chunked", StringComparison.OrdinalIgnoreCase))
        {
            body = await ReadChunkedBodyAsync(stream, ct);
        }
        else if (headers.TryGetValue("Content-Length", out var lengthText) &&
                 int.TryParse(lengthText, out var length) && length > 0)
        {
            body = new byte[length];
            await ReadExactAsync(stream, body, ct);
        }
        else
        {
            body = [];
        }

        return new ProxyRequest(method, path, authorization, contentType, body);
    }

    private static async Task<byte[]> ReadChunkedBodyAsync(NetworkStream stream, CancellationToken ct)
    {
        using var body = new MemoryStream();
        while (true)
        {
            var line = await ReadHeaderLineAsync(stream, ct);
            if (line is null) break;
            var semi = line.IndexOf(';');
            if (semi >= 0) line = line[..semi];
            var size = Convert.ToInt32(line.Trim(), 16);
            if (size == 0)
            {
                while (true)
                {
                    var trailer = await ReadHeaderLineAsync(stream, ct);
                    if (string.IsNullOrEmpty(trailer)) break;
                }
                break;
            }
            var chunk = new byte[size];
            await ReadExactAsync(stream, chunk, ct);
            body.Write(chunk);
            var crlf = new byte[2];
            await ReadExactAsync(stream, crlf, ct);
        }
        return body.ToArray();
    }

    private static async Task<string?> ReadHeaderLineAsync(NetworkStream stream, CancellationToken ct)
    {
        using var line = new MemoryStream();
        var one = new byte[1];
        while (line.Length < 16 * 1024)
        {
            var read = await stream.ReadAsync(one, ct);
            if (read == 0) return line.Length == 0 ? null : Encoding.ASCII.GetString(line.ToArray()).TrimEnd('\r');
            if (one[0] == 10) return Encoding.ASCII.GetString(line.ToArray()).TrimEnd('\r');
            line.WriteByte(one[0]);
        }
        return null;
    }

    private static async Task ReadExactAsync(NetworkStream stream, byte[] buffer, CancellationToken ct)
    {
        var offset = 0;
        while (offset < buffer.Length)
        {
            var read = await stream.ReadAsync(buffer.AsMemory(offset, buffer.Length - offset), ct);
            if (read == 0) throw new IOException("Unexpected EOF from local client.");
            offset += read;
        }
    }

    private sealed record ProxyRequest(
        string Method, string Path, string? Authorization, string? ContentType, byte[] Body);

    public async ValueTask DisposeAsync()
    {
        _cts.Cancel();
        try { _listener.Stop(); } catch { }
        if (_acceptLoop is not null)
        {
            try { await _acceptLoop; } catch { }
        }
        foreach (var handler in _handlers.Keys.ToArray())
        {
            try { await Task.WhenAny(handler, Task.Delay(1000)); } catch { }
        }
        _upstream.Dispose();
        _cts.Dispose();
    }
}

public sealed class FullApiServerIntegrationTests(FullApiIntegrationFixture fixture) : IClassFixture<FullApiIntegrationFixture>
{
    private const string WebAuthCsrfHeaderName = WebAuthCookies.CsrfHeaderName;
    private const string PolicyText = "Inconclusive — clinical model not validated";
    private const string ServiceUnavailableMessage = "A connected service is temporarily unavailable. Please try again later.";
    private const string TimeoutMessage = "Processing timed out. Please try again later.";
    private const string GenericErrorMessage = "An unexpected error occurred. Please try again.";
    private const string CorruptImageMessage = "Photo could not be validated. Choose a smaller, clear JPEG, PNG or WebP image.";

    // Tiny synthetic 1x1 PNG generated from bytes for testing only; not patient data.
    private static readonly byte[] SyntheticPng = Convert.FromBase64String(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j6ksAAAAASUVORK5CYII=");

    // Tiny synthetic GIF used only to verify disguised-format rejection.
    private static readonly byte[] SyntheticGif = Convert.FromBase64String(
        "R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==");

    public static readonly JsonSerializerOptions JsonOptions = CreateJsonOptions();

    private static JsonSerializerOptions CreateJsonOptions()
    {
        var options = new JsonSerializerOptions(JsonSerializerDefaults.Web);
        options.Converters.Add(new JsonStringEnumConverter());
        return options;
    }

    private static string SecretMismatch() => Convert.ToHexString(RandomNumberGenerator.GetBytes(32));

    private static void AssertNoSecrets(string text, params string?[] secrets)
    {
        foreach (var secret in secrets)
        {
            if (string.IsNullOrEmpty(secret)) continue;
            Assert.False(text.Contains(secret, StringComparison.Ordinal), "Response exposed a test secret or private marker.");
        }
    }

    private static string CreateJwt(TestApiHost host, TestIdentity identity, DateTime expires, string? signingSecret = null)
    {
        var claims = new[]
        {
            new Claim(JwtRegisteredClaimNames.Sub, identity.Id),
            new Claim(JwtRegisteredClaimNames.Email, identity.Email),
            new Claim(JwtRegisteredClaimNames.Jti, Guid.NewGuid().ToString()),
            new Claim(ClaimTypes.NameIdentifier, identity.Id),
            new Claim(ClaimTypes.Name, identity.FullName),
            new Claim(ClaimTypes.Role, identity.Role),
            new Claim("sst", identity.SecurityStamp),
        };
        var credentials = new SigningCredentials(
            new SymmetricSecurityKey(Encoding.UTF8.GetBytes(signingSecret ?? host.JwtSecret)),
            SecurityAlgorithms.HmacSha256);
        var token = new JwtSecurityToken(
            issuer: TestApiHost.JwtIssuer,
            audience: TestApiHost.JwtAudience,
            claims: claims,
            notBefore: expires.AddMinutes(-10),
            expires: expires,
            signingCredentials: credentials);
        return new JwtSecurityTokenHandler().WriteToken(token);
    }

    private static HttpRequestMessage Authenticated(HttpMethod method, string path, string? token)
    {
        var request = new HttpRequestMessage(method, path);
        if (!string.IsNullOrEmpty(token))
            request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", token);
        return request;
    }

    private static async Task<HttpResponseMessage> SendAsync(
        HttpClient client, HttpMethod method, string path, string? token)
    {
        using var request = Authenticated(method, path, token);
        return await client.SendAsync(request);
    }

    private static async Task<HttpResponseMessage> SubmitScanAsync(
        HttpClient client, string? token, string scanType, byte[] bytes,
        string fileName, string contentType, bool expectContinue = false)
    {
        var form = new MultipartFormDataContent();
        form.Add(new StringContent(scanType, Encoding.UTF8), "scanType");
        var image = new ByteArrayContent(bytes);
        image.Headers.ContentType = new MediaTypeHeaderValue(contentType);
        form.Add(image, "image", fileName);
        using var request = new HttpRequestMessage(HttpMethod.Post, "/api/v1/Scan") { Content = form };
        if (expectContinue) request.Headers.ExpectContinue = true;
        if (!string.IsNullOrEmpty(token))
            request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", token);
        return await client.SendAsync(request);
    }

    private static async Task<HttpResponseMessage> SubmitScanWithoutImageAsync(
        HttpClient client, string? token, string scanType)
    {
        var form = new MultipartFormDataContent();
        form.Add(new StringContent(scanType, Encoding.UTF8), "scanType");
        using var request = new HttpRequestMessage(HttpMethod.Post, "/api/v1/Scan") { Content = form };
        if (!string.IsNullOrEmpty(token))
            request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", token);
        return await client.SendAsync(request);
    }

    private static async Task<T> ReadOkAsync<T>(HttpResponseMessage response)
    {
        Assert.Equal(HttpStatusCode.OK, response.StatusCode);
        var body = await response.Content.ReadAsStringAsync();
        var parsed = JsonSerializer.Deserialize<ApiResponse<T>>(body, JsonOptions);
        Assert.NotNull(parsed);
        Assert.True(parsed!.Success);
        Assert.NotNull(parsed.Data);
        return parsed.Data!;
    }

    private static async Task<(int Status, string Body)> ReadBodyAsync(HttpResponseMessage response)
    {
        var body = await response.Content.ReadAsStringAsync();
        return ((int)response.StatusCode, body);
    }

    private static string ApiErrorMessage(string body)
    {
        using var json = JsonDocument.Parse(body);
        var root = json.RootElement;
        if (root.TryGetProperty("message", out var message) && message.ValueKind == JsonValueKind.String)
            return message.GetString() ?? "";
        if (root.TryGetProperty("title", out var title) && title.ValueKind == JsonValueKind.String)
            return title.GetString() ?? "";
        return "";
    }

    private static void AssertPolicySafeCompleted(ScanResultDto dto, ScanType type, string module)
    {
        Assert.Equal(type, dto.ScanType);
        Assert.Equal(ScanStatus.Completed, dto.Status);
        Assert.Equal(PolicyText, dto.DetectionResult);
        Assert.Null(dto.ConfidenceScore);
        Assert.Null(dto.NextScanRecommendation);
        Assert.Null(dto.NextScanDate);
        Assert.NotNull(dto.CompletedAt);
        Assert.NotNull(dto.DetectionDetails);
        Assert.False(string.IsNullOrWhiteSpace(dto.ImageUrl));
        Assert.DoesNotContain("diagnos", (dto.DetectionDetails ?? "") + (dto.AiRecommendation ?? ""), StringComparison.OrdinalIgnoreCase);
        using var details = JsonDocument.Parse(dto.DetectionDetails!);
        var root = details.RootElement;
        Assert.False(root.GetProperty("clinical_inference").GetBoolean());
        Assert.Equal(module, root.GetProperty("module").GetString());
        Assert.Equal("research_preview", root.GetProperty("mode").GetString());
        Assert.False(root.TryGetProperty("clinical_approved", out var approved) && approved.ValueKind == JsonValueKind.True);
    }

    private static void AssertPolicySafeFailed(ScanResultDto dto)
    {
        Assert.Equal(ScanStatus.Failed, dto.Status);
        Assert.Equal("Photo processing failed", dto.DetectionResult);
        Assert.Null(dto.ConfidenceScore);
        Assert.Null(dto.NextScanRecommendation);
        Assert.Null(dto.NextScanDate);
        Assert.Null(dto.CompletedAt);
    }

    private static async Task AssertFailedRecordClearedAsync(TestApiHost host, string userId, Guid scanId,
        bool expectStoredMedia)
    {
        await using var db = host.OpenDb();
        var scan = await db.ScanRecords.AsNoTracking().SingleAsync(s => s.Id == scanId && s.UserId == userId);
        Assert.Equal(ScanStatus.Failed, scan.Status);
        Assert.Null(scan.CompletedAt);
        Assert.Null(scan.DetectionResult);
        Assert.Null(scan.ConfidenceScore);
        Assert.Null(scan.DetectionDetails);
        Assert.Null(scan.AiRecommendation);
        Assert.Null(scan.NextScanRecommendation);
        Assert.Null(scan.NextScanDate);
        var stored = await db.StoredMedia.AsNoTracking().Where(m => m.UserId == userId).ToListAsync();
        if (expectStoredMedia)
        {
            Assert.NotNull(scan.ImageBlobName);
            Assert.Contains(stored, m => m.BlobName == scan.ImageBlobName);
        }
        else
        {
            Assert.Null(scan.ImageBlobName);
            Assert.Empty(stored);
        }
        var audit = await db.AuditLogs.AsNoTracking()
            .SingleAsync(a => a.EntityId == scanId.ToString() && a.Action == "Scan.Create");
        Assert.False(audit.Success);
        AssertNoSecrets(audit.ErrorMessage ?? "");
        Assert.Null(audit.NewValues);
        Assert.Null(audit.OldValues);
    }

    [Fact]
    public async Task HealthReady_RealHttp_ChecksSqliteAndFastAiLivenessWithoutClaimingClinicalReadiness()
    {
        using var client = fixture.Main.CreateClient();
        using (var live = await client.GetAsync("/api/v1/health"))
        {
            Assert.Equal(HttpStatusCode.OK, live.StatusCode);
        }

        using var ready = await client.GetAsync("/api/v1/health/ready");
        var body = await ready.Content.ReadAsStringAsync();
        Assert.Equal(HttpStatusCode.OK, ready.StatusCode);
        Assert.Equal("no-store", ready.Headers.CacheControl?.ToString());
        using var json = JsonDocument.Parse(body);
        var root = json.RootElement;
        Assert.Equal("ready", root.GetProperty("status").GetString());
        Assert.True(root.GetProperty("database").GetBoolean());
        Assert.True(root.GetProperty("imageService").GetBoolean());
        Assert.False(root.GetProperty("clinicalInferenceEnabled").GetBoolean());
        AssertNoSecrets(body, fixture.AiApiKey, fixture.Main.JwtSecret);
    }

    [Fact]
    public async Task Auth_RealHttp_RejectsMissingMalformedWrongKeyAndExpiredTokens_AndAcceptsRealLoginBearer()
    {
        using var client = fixture.Main.CreateClient();
        var identity = await fixture.Main.CreateIdentityAsync("User");
        var token = await fixture.Main.LoginAsync(client, identity);
        identity = identity with { AccessToken = token };

        using (var profileResponse = await SendAsync(client, HttpMethod.Get, "/api/v1/auth/profile", token))
        {
            var profile = await ReadOkAsync<UserProfileDto>(profileResponse);
            Assert.Equal(identity.Id, profile.Id);
            Assert.Equal("User", profile.Role);
            Assert.Equal(identity.Email, profile.Email);
        }

        using (var recentResponse = await SendAsync(client, HttpMethod.Get, "/api/v1/Scan/recent", token))
            Assert.Equal(HttpStatusCode.OK, recentResponse.StatusCode);

        using var missing = await SendAsync(client, HttpMethod.Get, "/api/v1/Scan/recent", null);
        var missingBody = await missing.Content.ReadAsStringAsync();
        Assert.Equal(HttpStatusCode.Unauthorized, missing.StatusCode);
        AssertNoSecrets(missingBody, token, fixture.Main.JwtSecret);

        using var missingPost = await SubmitScanAsync(client, null, "SkinDisease", SyntheticPng, "missing.png", "image/png");
        var missingPostBody = await missingPost.Content.ReadAsStringAsync();
        Assert.Equal(HttpStatusCode.Unauthorized, missingPost.StatusCode);
        AssertNoSecrets(missingPostBody, token, fixture.Main.JwtSecret);

        using var malformed = await SendAsync(client, HttpMethod.Get, "/api/v1/Scan/recent", "not-a-jwt");
        Assert.Equal(HttpStatusCode.Unauthorized, malformed.StatusCode);

        var wrongKey = SecretMismatch();
        var wrongKeyToken = CreateJwt(fixture.Main, identity, DateTime.UtcNow.AddMinutes(10), wrongKey);
        using var wrongKeyResponse = await SendAsync(client, HttpMethod.Get, "/api/v1/Scan/recent", wrongKeyToken);
        var wrongKeyBody = await wrongKeyResponse.Content.ReadAsStringAsync();
        Assert.Equal(HttpStatusCode.Unauthorized, wrongKeyResponse.StatusCode);
        AssertNoSecrets(wrongKeyBody, wrongKeyToken, wrongKey, token, fixture.Main.JwtSecret);

        var expiredToken = CreateJwt(fixture.Main, identity, DateTime.UtcNow.AddMinutes(-5));
        using var expiredResponse = await SendAsync(client, HttpMethod.Get, "/api/v1/Scan/recent", expiredToken);
        var expiredBody = await expiredResponse.Content.ReadAsStringAsync();
        Assert.Equal(HttpStatusCode.Unauthorized, expiredResponse.StatusCode);
        AssertNoSecrets(expiredBody, expiredToken, token, fixture.Main.JwtSecret);

        using var missingMedia = await SendAsync(client, HttpMethod.Get, "/api/v1/media/scans/not-owned/photo.png", null);
        Assert.Equal(HttpStatusCode.Unauthorized, missingMedia.StatusCode);

        await using var db = fixture.Main.OpenDb();
        Assert.False(await db.ScanRecords.AnyAsync(s => s.UserId == identity.Id));
    }

    [Theory]
    [InlineData("SkinDisease", "skin")]
    [InlineData("Anemia", "anemia")]
    [InlineData("Wound", "wound")]
    public async Task ProposalBranches_RealHttp_NormalizePreviewAndPersistPolicySafeResults(
        string scanTypeName, string module)
    {
        var scanType = Enum.Parse<ScanType>(scanTypeName);
        var identity = await fixture.CreateLoggedInIdentityAsync(fixture.Main, "User");
        using var client = fixture.Main.CreateClient();

        using var response = await SubmitScanAsync(
            client, identity.AccessToken, scanTypeName, SyntheticPng, $"{module}.png", "image/png");
        var dto = await ReadOkAsync<ScanResultDto>(response);

        AssertPolicySafeCompleted(dto, scanType, module);
        Assert.Equal($"/api/v1/media/scans/{identity.Id}/", dto.ImageUrl![..(dto.ImageUrl!.LastIndexOf('/') + 1)]);
        Assert.EndsWith(".png", dto.ImageUrl);

        await using var db = fixture.Main.OpenDb();
        var scan = await db.ScanRecords.AsNoTracking().SingleAsync(s => s.Id == dto.Id);
        Assert.Equal(identity.Id, scan.UserId);
        Assert.Equal(ScanStatus.Completed, scan.Status);
        Assert.Equal(scanType, scan.ScanType);
        Assert.Equal(PolicyText, scan.DetectionResult);
        Assert.Null(scan.ConfidenceScore);
        Assert.Null(scan.NextScanRecommendation);
        Assert.Null(scan.NextScanDate);
        Assert.NotNull(scan.CompletedAt);
        Assert.StartsWith($"scans/{identity.Id}/", scan.ImageBlobName);
        Assert.EndsWith(".png", scan.ImageBlobName);

        var stored = await db.StoredMedia.AsNoTracking().SingleAsync(m => m.BlobName == scan.ImageBlobName);
        Assert.Equal(identity.Id, stored.UserId);
        var storedFile = Path.Combine(fixture.Main.StorageRoot, stored.BlobName.Replace('/', Path.DirectorySeparatorChar));
        Assert.True(File.Exists(storedFile));
        var bytes = await File.ReadAllBytesAsync(storedFile);
        Assert.Equal(new byte[] { 137, 80, 78, 71, 13, 10, 26, 10 }, bytes.Take(8).ToArray());
        Assert.DoesNotContain(Directory.GetFiles(fixture.Main.StorageRoot, "*", SearchOption.AllDirectories),
            path => !path.EndsWith(".png", StringComparison.OrdinalIgnoreCase));

        var audit = await db.AuditLogs.AsNoTracking().SingleAsync(
            a => a.Action == "Scan.Create" && a.EntityId == scan.Id.ToString());
        Assert.True(audit.Success);
        Assert.Equal(identity.Id, audit.UserId);
        Assert.Null(audit.ErrorMessage);
    }

    [Fact]
    public async Task ScanDetailHistoryRecentAndCompare_RealHttp_ReturnConsistentPolicySafeOwnerData()
    {
        var identity = await fixture.CreateLoggedInIdentityAsync(fixture.Main, "User");
        using var client = fixture.Main.CreateClient();

        using var firstResponse = await SubmitScanAsync(
            client, identity.AccessToken, "SkinDisease", SyntheticPng, "first.png", "image/png");
        var first = await ReadOkAsync<ScanResultDto>(firstResponse);
        await using (var db = fixture.Main.OpenDb())
        {
            var firstRecord = await db.ScanRecords.SingleAsync(s => s.Id == first.Id);
            firstRecord.CreatedAt = DateTime.UtcNow.AddHours(-2);
            await db.SaveChangesAsync();
        }

        using var secondResponse = await SubmitScanAsync(
            client, identity.AccessToken, "SkinDisease", SyntheticPng, "second.png", "image/png");
        var second = await ReadOkAsync<ScanResultDto>(secondResponse);
        Assert.True(second.CreatedAt > first.CreatedAt);

        using (var detailResponse = await SendAsync(
                   client, HttpMethod.Get, $"/api/v1/Scan/{first.Id}", identity.AccessToken))
        {
            var detail = await ReadOkAsync<ScanResultDto>(detailResponse);
            Assert.Equal(first.Id, detail.Id);
            AssertPolicySafeCompleted(detail, ScanType.SkinDisease, "skin");
        }

        using (var historyResponse = await SendAsync(
                   client, HttpMethod.Get, "/api/v1/Scan/history?type=SkinDisease&page=1&pageSize=10", identity.AccessToken))
        {
            var history = await ReadOkAsync<ScanHistoryDto>(historyResponse);
            Assert.Equal(2, history.TotalCount);
            Assert.Equal([second.Id, first.Id], history.Scans.Select(s => s.Id).ToArray());
            Assert.All(history.Scans, dto => AssertPolicySafeCompleted(dto, ScanType.SkinDisease, "skin"));
        }

        using (var filteredHistoryResponse = await SendAsync(
                   client, HttpMethod.Get, "/api/v1/Scan/history?type=Wound&page=1&pageSize=10", identity.AccessToken))
        {
            var filtered = await ReadOkAsync<ScanHistoryDto>(filteredHistoryResponse);
            Assert.Equal(0, filtered.TotalCount);
            Assert.Empty(filtered.Scans);
        }

        using (var recentResponse = await SendAsync(
                   client, HttpMethod.Get, "/api/v1/Scan/recent?count=5", identity.AccessToken))
        {
            var recent = await ReadOkAsync<List<ScanResultDto>>(recentResponse);
            Assert.Equal([second.Id, first.Id], recent.Select(s => s.Id).ToArray());
            Assert.All(recent, dto => AssertPolicySafeCompleted(dto, ScanType.SkinDisease, "skin"));
        }

        using var compareResponse = await SendAsync(
            client, HttpMethod.Get,
            $"/api/v1/Scan/compare?scan1Id={first.Id}&scan2Id={second.Id}", identity.AccessToken);
        var comparison = await ReadOkAsync<ScanResultDto>(compareResponse);
        Assert.Equal(second.Id, comparison.Id);
        Assert.Equal(ScanStatus.Completed, comparison.Status);
        Assert.Null(comparison.ConfidenceScore);
        Assert.NotNull(comparison.DetectionDetails);
        using (var details = JsonDocument.Parse(comparison.DetectionDetails!))
        {
            var root = details.RootElement;
            Assert.Equal(PolicyText, root.GetProperty("CurrentScan").GetString());
            Assert.Equal(PolicyText, root.GetProperty("PreviousScan").GetString());
            Assert.Equal(JsonValueKind.Null, root.GetProperty("CurrentConfidence").ValueKind);
            Assert.Equal(JsonValueKind.Null, root.GetProperty("PreviousConfidence").ValueKind);
            Assert.False(root.GetProperty("ClinicalComparisonAvailable").GetBoolean());
            Assert.False(root.GetProperty("ClinicalInference").GetBoolean());
            Assert.True(root.GetProperty("DaysDifference").GetInt32() >= 0);
            Assert.DoesNotContain("\"confidence\":0", comparison.DetectionDetails!, StringComparison.OrdinalIgnoreCase);
        }
        AssertNoSecrets(comparison.DetectionDetails!, fixture.Main.JwtSecret, fixture.AiApiKey);

        await using var verifyDb = fixture.Main.OpenDb();
        var actions = await verifyDb.AuditLogs.AsNoTracking()
            .Where(a => a.UserId == identity.Id)
            .Select(a => a.Action)
            .ToListAsync();
        Assert.Contains("Scan.Read", actions);
        Assert.Contains("Scan.HistoryRead", actions);
        Assert.Contains("Scan.RecentRead", actions);
        Assert.Contains("Scan.CompareRead", actions);
    }

    [Fact]
    public async Task OwnerMediaAndCrossUserAccess_RealHttp_AreOwnerOnlyWithNoStoreAndNosniffHeaders()
    {
        var owner = await fixture.CreateLoggedInIdentityAsync(fixture.Main, "User");
        var other = await fixture.CreateLoggedInIdentityAsync(fixture.Main, "User");
        using var client = fixture.Main.CreateClient();

        using var ownerScanResponse = await SubmitScanAsync(
            client, owner.AccessToken, "SkinDisease", SyntheticPng, "owner.png", "image/png");
        var ownerScan = await ReadOkAsync<ScanResultDto>(ownerScanResponse);
        using var otherScanResponse = await SubmitScanAsync(
            client, other.AccessToken, "Anemia", SyntheticPng, "other.png", "image/png");
        var otherScan = await ReadOkAsync<ScanResultDto>(otherScanResponse);

        string ownerBlob;
        await using (var db = fixture.Main.OpenDb())
        {
            ownerBlob = (await db.ScanRecords.AsNoTracking().SingleAsync(s => s.Id == ownerScan.Id)).ImageBlobName!;
        }
        var storedFile = Path.Combine(fixture.Main.StorageRoot, ownerBlob.Replace('/', Path.DirectorySeparatorChar));
        var storedBytes = await File.ReadAllBytesAsync(storedFile);

        using (var mediaResponse = await SendAsync(client, HttpMethod.Get, ownerScan.ImageUrl!, owner.AccessToken))
        {
            var body = await mediaResponse.Content.ReadAsByteArrayAsync();
            Assert.Equal(HttpStatusCode.OK, mediaResponse.StatusCode);
            Assert.Equal("image/png", mediaResponse.Content.Headers.ContentType?.MediaType);
            Assert.Equal("no-store", mediaResponse.Headers.CacheControl?.ToString());
            Assert.True(mediaResponse.Headers.TryGetValues("X-Content-Type-Options", out var nosniff));
            Assert.Contains("nosniff", nosniff);
            Assert.Equal(storedBytes, body);
            Assert.Equal(new byte[] { 137, 80, 78, 71, 13, 10, 26, 10 }, body.Take(8).ToArray());
        }

        using (var otherMediaResponse = await SendAsync(client, HttpMethod.Get, ownerScan.ImageUrl!, other.AccessToken))
        {
            var body = await otherMediaResponse.Content.ReadAsStringAsync();
            Assert.Equal(HttpStatusCode.NotFound, otherMediaResponse.StatusCode);
            AssertNoSecrets(body, ownerBlob, fixture.Main.JwtSecret, fixture.AiApiKey);
        }

        using (var anonymousMediaResponse = await SendAsync(client, HttpMethod.Get, ownerScan.ImageUrl!, null))
            Assert.Equal(HttpStatusCode.Unauthorized, anonymousMediaResponse.StatusCode);

        using (var crossDetailResponse = await SendAsync(
                   client, HttpMethod.Get, $"/api/v1/Scan/{ownerScan.Id}", other.AccessToken))
        {
            var body = await crossDetailResponse.Content.ReadAsStringAsync();
            Assert.Equal(HttpStatusCode.NotFound, crossDetailResponse.StatusCode);
            Assert.Contains("Scan not found", ApiErrorMessage(body), StringComparison.OrdinalIgnoreCase);
            AssertNoSecrets(body, ownerBlob, fixture.Main.JwtSecret, fixture.AiApiKey);
        }

        using (var crossDeleteResponse = await SendAsync(
                   client, HttpMethod.Delete, $"/api/v1/Scan/{ownerScan.Id}", other.AccessToken))
            Assert.Equal(HttpStatusCode.NotFound, crossDeleteResponse.StatusCode);

        using (var ownerDetailResponse = await SendAsync(
                   client, HttpMethod.Get, $"/api/v1/Scan/{ownerScan.Id}", owner.AccessToken))
        {
            var detail = await ReadOkAsync<ScanResultDto>(ownerDetailResponse);
            Assert.Equal(ownerScan.Id, detail.Id);
        }

        using (var otherHistoryResponse = await SendAsync(
                   client, HttpMethod.Get, "/api/v1/Scan/history?page=1&pageSize=10", other.AccessToken))
        {
            var history = await ReadOkAsync<ScanHistoryDto>(otherHistoryResponse);
            Assert.Equal([otherScan.Id], history.Scans.Select(s => s.Id).ToArray());
        }

        using (var otherRecentResponse = await SendAsync(
                   client, HttpMethod.Get, "/api/v1/Scan/recent?count=10", other.AccessToken))
        {
            var recent = await ReadOkAsync<List<ScanResultDto>>(otherRecentResponse);
            Assert.Equal([otherScan.Id], recent.Select(s => s.Id).ToArray());
        }

        using (var crossCompareResponse = await SendAsync(
                   client, HttpMethod.Get,
                   $"/api/v1/Scan/compare?scan1Id={ownerScan.Id}&scan2Id={otherScan.Id}", other.AccessToken))
            Assert.Equal(HttpStatusCode.NotFound, crossCompareResponse.StatusCode);

        await using var verifyDb = fixture.Main.OpenDb();
        var mediaAudits = await verifyDb.AuditLogs.AsNoTracking()
            .Where(a => a.Action == "Media.Read")
            .ToListAsync();
        Assert.Contains(mediaAudits, a => a.UserId == owner.Id && a.EntityId == ownerBlob && a.Success);
        Assert.DoesNotContain(mediaAudits, a => a.UserId == other.Id);
    }

    [Fact]
    public async Task RoleConsentAndMetadataBoundaries_RealHttp_SeparateDoctorAdminAndOwnerAccess()
    {
        var patient = await fixture.CreateLoggedInIdentityAsync(fixture.Main, "User");
        var doctor = await fixture.CreateLoggedInIdentityAsync(fixture.Main, "Doctor");
        var admin = await fixture.CreateLoggedInIdentityAsync(fixture.Main, "Admin");
        using var client = fixture.Main.CreateClient();

        using var patientScanResponse = await SubmitScanAsync(
            client, patient.AccessToken, "SkinDisease", SyntheticPng, "patient.png", "image/png");
        var patientScan = await ReadOkAsync<ScanResultDto>(patientScanResponse);
        string patientBlob;
        await using (var db = fixture.Main.OpenDb())
            patientBlob = (await db.ScanRecords.AsNoTracking().SingleAsync(s => s.Id == patientScan.Id)).ImageBlobName!;

        // No active consent: doctor cannot view patient scans.
        using (var noConsent = await SendAsync(
                   client, HttpMethod.Get, $"/api/v1/doctor/patients/{patient.Id}/scans", doctor.AccessToken))
        {
            Assert.Equal(HttpStatusCode.Unauthorized, noConsent.StatusCode);
        }

        using (var adminDoctorList = await SendAsync(
                   client, HttpMethod.Get, "/api/v1/doctor/patients", admin.AccessToken))
        {
            Assert.Equal(HttpStatusCode.Forbidden, adminDoctorList.StatusCode);
        }

        using (var adminConsentRequest = await SendRequestAsync(
                   client, HttpMethod.Post, "/api/v1/doctor/consent/request", admin.AccessToken,
                   new RequestConsentDto { PatientEmail = patient.Email, Message = "Should be denied for admin" }))
        {
            Assert.Equal(HttpStatusCode.Forbidden, adminConsentRequest.StatusCode);
        }

        using (var userDoctorList = await SendAsync(
                   client, HttpMethod.Get, "/api/v1/doctor/patients", patient.AccessToken))
        {
            Assert.Equal(HttpStatusCode.Forbidden, userDoctorList.StatusCode);
        }

        Guid consentId;
        using (var requestConsent = await SendRequestAsync(
                   client, HttpMethod.Post, "/api/v1/doctor/consent/request", doctor.AccessToken,
                   new RequestConsentDto
                   {
                       PatientEmail = patient.Email,
                       Message = "APP-7 synthetic consent",
                       ScanTypes = null,
                   }))
        {
            var consent = await ReadOkAsync<ConsentSummaryDto>(requestConsent);
            Assert.Equal("Pending", consent.Status);
            Assert.Equal(patient.Id, consent.PatientUserId);
            Assert.Equal(doctor.Id, consent.DoctorUserId);
            consentId = consent.Id;
        }

        using (var respond = await SendRequestAsync(
                   client, HttpMethod.Post, $"/api/v1/doctor/consent/{consentId}/respond", patient.AccessToken,
                   new RespondConsentDto { Grant = true, Note = "APP-7 synthetic grant" }))
        {
            var consent = await ReadOkAsync<ConsentSummaryDto>(respond);
            Assert.Equal("Granted", consent.Status);
        }

        using (var patientScansForDoctor = await SendAsync(
                   client, HttpMethod.Get, $"/api/v1/doctor/patients/{patient.Id}/scans", doctor.AccessToken))
        {
            var raw = await patientScansForDoctor.Content.ReadAsStringAsync();
            Assert.Equal(HttpStatusCode.OK, patientScansForDoctor.StatusCode);
            var history = JsonSerializer.Deserialize<ApiResponse<DoctorScanHistoryDto>>(raw, JsonOptions)!;
            Assert.True(history.Success);
            var doctorScan = Assert.Single(history.Data!.Scans, s => s.Id == patientScan.Id);
            Assert.Equal(ScanType.SkinDisease, doctorScan.ScanType);
            Assert.Equal(ScanStatus.Completed, doctorScan.Status);
            Assert.Equal(PolicyText, doctorScan.DetectionResult);
            Assert.Equal(0f, doctorScan.ConfidenceScore);
            Assert.Null(doctorScan.NextScanRecommendation);
            Assert.Null(doctorScan.NextScanDate);
            Assert.DoesNotContain("imageUrl", raw, StringComparison.OrdinalIgnoreCase);
            Assert.DoesNotContain("imageBlobName", raw, StringComparison.OrdinalIgnoreCase);
            Assert.DoesNotContain("/api/v1/media/", raw, StringComparison.OrdinalIgnoreCase);
            AssertNoSecrets(raw, patientBlob, fixture.Main.JwtSecret, fixture.AiApiKey);
        }

        using (var doctorPatients = await SendAsync(
                   client, HttpMethod.Get, "/api/v1/doctor/patients", doctor.AccessToken))
        {
            var raw = await doctorPatients.Content.ReadAsStringAsync();
            Assert.Equal(HttpStatusCode.OK, doctorPatients.StatusCode);
            var parsed = JsonSerializer.Deserialize<ApiResponse<List<PatientSummaryDto>>>(raw, JsonOptions)!;
            Assert.True(parsed.Success);
            Assert.Contains(parsed.Data!, p => p.UserId == patient.Id && p.TotalScans == 1);
            Assert.DoesNotContain("imageUrl", raw, StringComparison.OrdinalIgnoreCase);
            Assert.DoesNotContain("/api/v1/media/", raw, StringComparison.OrdinalIgnoreCase);
        }

        // Active consent remains metadata-only; media stays owner-only.
        using (var doctorMedia = await SendAsync(
                   client, HttpMethod.Get, $"/api/v1/media/{patientBlob}", doctor.AccessToken))
        {
            Assert.Equal(HttpStatusCode.NotFound, doctorMedia.StatusCode);
        }

        using (var ownerMedia = await SendAsync(
                   client, HttpMethod.Get, $"/api/v1/media/{patientBlob}", patient.AccessToken))
        {
            Assert.Equal(HttpStatusCode.OK, ownerMedia.StatusCode);
        }

        // Admin no longer has doctor access, and doctors/users cannot reach admin APIs.
        using (var adminStats = await SendAsync(client, HttpMethod.Get, "/api/v1/admin/stats", admin.AccessToken))
        {
            var raw = await adminStats.Content.ReadAsStringAsync();
            Assert.Equal(HttpStatusCode.OK, adminStats.StatusCode);
            using var json = JsonDocument.Parse(raw);
            Assert.True(json.RootElement.GetProperty("success").GetBoolean());
            AssertNoSecrets(raw, fixture.Main.JwtSecret, fixture.AiApiKey, patient.Email);
        }
        using (var doctorAdmin = await SendAsync(client, HttpMethod.Get, "/api/v1/admin/stats", doctor.AccessToken))
            Assert.Equal(HttpStatusCode.Forbidden, doctorAdmin.StatusCode);
        using (var patientAdmin = await SendAsync(client, HttpMethod.Get, "/api/v1/admin/stats", patient.AccessToken))
            Assert.Equal(HttpStatusCode.Forbidden, patientAdmin.StatusCode);
        using (var adminPatientDetail = await SendAsync(
                   client, HttpMethod.Get, $"/api/v1/Scan/{patientScan.Id}", admin.AccessToken))
            Assert.Equal(HttpStatusCode.NotFound, adminPatientDetail.StatusCode);
    }

    [Fact]
    public async Task WebAdminCookieSession_RealHttp_EnforcesCsrfAndKeepsMobileBearerSeparate()
    {
        var admin = await fixture.Main.CreateIdentityAsync("Admin");
        var cookies = new CookieContainer();
        using var handler = new HttpClientHandler
        {
            CookieContainer = cookies,
            UseCookies = true,
            AllowAutoRedirect = false,
        };
        using var browser = new HttpClient(handler)
        {
            BaseAddress = new Uri(fixture.Main.BaseUrl),
            Timeout = TimeSpan.FromSeconds(30),
        };

        string initialCsrf;
        using (var csrfResponse = await browser.GetAsync("/api/v1/auth/web/csrf"))
        {
            Assert.Equal(HttpStatusCode.OK, csrfResponse.StatusCode);
            using var json = JsonDocument.Parse(await csrfResponse.Content.ReadAsStringAsync());
            initialCsrf = json.RootElement.GetProperty("data").GetProperty("csrfToken").GetString()!;
            Assert.False(string.IsNullOrWhiteSpace(initialCsrf));
        }

        using (var loginRequest = new HttpRequestMessage(HttpMethod.Post, "/api/v1/auth/web/login")
        {
            Content = JsonContent.Create(new LoginDto
            {
                Email = admin.Email,
                Password = admin.Password,
            }),
        })
        {
            loginRequest.Headers.TryAddWithoutValidation(WebAuthCsrfHeaderName, initialCsrf);
            using var login = await browser.SendAsync(loginRequest);
            var raw = await login.Content.ReadAsStringAsync();
            Assert.Equal(HttpStatusCode.OK, login.StatusCode);
            using var json = JsonDocument.Parse(raw);
            var root = json.RootElement;
            Assert.True(root.GetProperty("success").GetBoolean());
            Assert.Equal("", root.GetProperty("data").GetProperty("accessToken").GetString());
            Assert.Equal("", root.GetProperty("data").GetProperty("refreshToken").GetString());
            Assert.DoesNotContain("eyJ", raw, StringComparison.Ordinal);
            Assert.True(login.Headers.TryGetValues("Set-Cookie", out var setCookies));
            var cookieText = string.Join("\n", setCookies);
            Assert.Contains(WebAuthCookies.DefaultAccessCookieName, cookieText);
            Assert.Contains(WebAuthCookies.DefaultRefreshCookieName, cookieText);
            Assert.Contains("httponly", cookieText, StringComparison.OrdinalIgnoreCase);
        }

        using (var stats = await browser.GetAsync("/api/v1/admin/stats"))
        {
            Assert.Equal(HttpStatusCode.OK, stats.StatusCode);
            using var json = JsonDocument.Parse(await stats.Content.ReadAsStringAsync());
            Assert.True(json.RootElement.GetProperty("success").GetBoolean());
        }

        string csrfToken;
        using (var csrf = await browser.GetAsync("/api/v1/auth/web/csrf"))
        {
            Assert.Equal(HttpStatusCode.OK, csrf.StatusCode);
            using var json = JsonDocument.Parse(await csrf.Content.ReadAsStringAsync());
            csrfToken = json.RootElement.GetProperty("data").GetProperty("csrfToken").GetString()!;
            Assert.False(string.IsNullOrWhiteSpace(csrfToken));
        }

        using (var noCsrf = new HttpRequestMessage(HttpMethod.Post, "/api/v1/auth/web/logout"))
        using (var rejected = await browser.SendAsync(noCsrf))
        {
            var body = await rejected.Content.ReadAsStringAsync();
            Assert.Equal(HttpStatusCode.Forbidden, rejected.StatusCode);
            Assert.Contains("CSRF", body, StringComparison.OrdinalIgnoreCase);
        }

        using (var logout = new HttpRequestMessage(HttpMethod.Post, "/api/v1/auth/web/logout"))
        {
            logout.Headers.TryAddWithoutValidation(WebAuthCookies.CsrfHeaderName, csrfToken);
            using var response = await browser.SendAsync(logout);
            var logoutBody = await response.Content.ReadAsStringAsync();
            Assert.True(response.StatusCode == HttpStatusCode.OK,
                $"Logout returned {(int)response.StatusCode}: {logoutBody}; cookies={cookies.GetCookieHeader(new Uri(fixture.Main.BaseUrl))}");
            using var json = JsonDocument.Parse(logoutBody);
            Assert.True(json.RootElement.GetProperty("success").GetBoolean());
        }

        using (var afterLogout = await browser.GetAsync("/api/v1/admin/stats"))
            Assert.Equal(HttpStatusCode.Unauthorized, afterLogout.StatusCode);
    }

    private static async Task<HttpResponseMessage> SendRequestAsync<T>(
        HttpClient client, HttpMethod method, string path, string? token, T body)
    {
        using var request = new HttpRequestMessage(method, path)
        {
            Content = JsonContent.Create(body),
        };
        if (!string.IsNullOrEmpty(token))
            request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", token);
        return await client.SendAsync(request);
    }

    [Fact]
    public async Task ValidationFailures_RealHttp_RejectUnsupportedModuleMediaTypeAndOversizedInput()
    {
        var identity = await fixture.CreateLoggedInIdentityAsync(fixture.Main, "User");
        using var client = fixture.Main.CreateClient(TimeSpan.FromSeconds(70));

        using (var badMime = await SubmitScanAsync(
                   client, identity.AccessToken, "SkinDisease", SyntheticPng, "photo.gif", "image/gif"))
        {
            var (status, body) = await ReadBodyAsync(badMime);
            Assert.Equal(400, status);
            Assert.Equal("Only JPEG, PNG, and WebP images are allowed.", ApiErrorMessage(body));
            AssertNoSecrets(body, fixture.Main.JwtSecret, fixture.AiApiKey, identity.AccessToken);
        }

        using (var unsupportedModule = await SubmitScanAsync(
                   client, identity.AccessToken, "NotAModule", SyntheticPng, "photo.png", "image/png"))
        {
            var (status, body) = await ReadBodyAsync(unsupportedModule);
            Assert.Equal(400, status);
            Assert.False(string.IsNullOrWhiteSpace(ApiErrorMessage(body)));
            AssertNoSecrets(body, fixture.Main.JwtSecret, fixture.AiApiKey, identity.AccessToken);
        }

        using (var undefinedNumeric = await SubmitScanAsync(
                   client, identity.AccessToken, "999", SyntheticPng, "photo.png", "image/png"))
        {
            var (status, body) = await ReadBodyAsync(undefinedNumeric);
            Assert.Equal(400, status);
            AssertNoSecrets(body, fixture.Main.JwtSecret, fixture.AiApiKey, identity.AccessToken);
        }

        using (var missingImage = await SubmitScanWithoutImageAsync(client, identity.AccessToken, "SkinDisease"))
        {
            var (status, body) = await ReadBodyAsync(missingImage);
            Assert.Equal(400, status);
            Assert.Equal("A valid scan type and image are required.", ApiErrorMessage(body));
        }

        var marker = "app7-oversized-private-marker";
        var oversized = new byte[(10 * 1024 * 1024) + 1];
        Encoding.UTF8.GetBytes(marker).CopyTo(oversized, 0);
        oversized[^1] = 137;
        using (var tooLarge = await SubmitScanAsync(
                   client, identity.AccessToken, "SkinDisease", oversized, "oversized.png", "image/png",
                   expectContinue: true))
        {
            var (status, body) = await ReadBodyAsync(tooLarge);
            Assert.Equal(400, status);
            Assert.Contains("Request body too large", body, StringComparison.OrdinalIgnoreCase);
            Assert.DoesNotContain("exception", body, StringComparison.OrdinalIgnoreCase);
            Assert.DoesNotContain("stackTrace", body, StringComparison.OrdinalIgnoreCase);
            AssertNoSecrets(body, marker, fixture.Main.JwtSecret, fixture.AiApiKey, identity.AccessToken);
        }

        await using var db = fixture.Main.OpenDb();
        Assert.False(await db.ScanRecords.AnyAsync(s => s.UserId == identity.Id));
        Assert.False(await db.StoredMedia.AnyAsync(m => m.UserId == identity.Id));
        var userStorage = Path.Combine(fixture.Main.StorageRoot, "scans", identity.Id);
        Assert.False(Directory.Exists(userStorage) && Directory.EnumerateFiles(userStorage).Any());
    }

    [Fact]
    public async Task CorruptAndDisguisedImages_RealHttp_FailClosedWithControlled400AndNoRawStorage()
    {
        var identity = await fixture.CreateLoggedInIdentityAsync(fixture.Main, "User");
        using var client = fixture.Main.CreateClient();
        const string marker = "app7-private-raw-marker-not-an-image";

        foreach (var (bytes, fileName, expectedLabel) in new[]
                 {
                     (Encoding.UTF8.GetBytes(marker), "corrupt.png", "corrupt"),
                     (SyntheticGif, "disguised.png", "gif"),
                 })
        {
            using var response = await SubmitScanAsync(
                client, identity.AccessToken, "SkinDisease", bytes, fileName, "image/png");
            var (status, body) = await ReadBodyAsync(response);
            Assert.Equal(400, status);
            Assert.Equal(CorruptImageMessage, ApiErrorMessage(body));
            AssertNoSecrets(body, marker, "GIF89a", fixture.Main.JwtSecret, fixture.AiApiKey, identity.AccessToken);
            Assert.DoesNotContain(expectedLabel, body, StringComparison.OrdinalIgnoreCase);
        }

        await using (var db = fixture.Main.OpenDb())
        {
            var scans = await db.ScanRecords.AsNoTracking().Where(s => s.UserId == identity.Id).ToListAsync();
            Assert.Equal(2, scans.Count);
            Assert.All(scans, scan =>
            {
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
            });
            Assert.False(await db.StoredMedia.AnyAsync(m => m.UserId == identity.Id));
            var audits = await db.AuditLogs.AsNoTracking()
                .Where(a => a.UserId == identity.Id && a.Action == "Scan.Create")
                .ToListAsync();
            Assert.Equal(2, audits.Count);
            Assert.All(audits, audit =>
            {
                Assert.False(audit.Success);
                Assert.Equal("scan_processing_failed", audit.ErrorMessage);
                AssertNoSecrets(audit.ErrorMessage ?? "", marker, fixture.Main.JwtSecret, fixture.Main.AiApiKey, identity.AccessToken);
            });
        }

        var userStorage = Path.Combine(fixture.Main.StorageRoot, "scans", identity.Id);
        Assert.False(Directory.Exists(userStorage) && Directory.EnumerateFiles(userStorage).Any());

        using var historyResponse = await SendAsync(
            client, HttpMethod.Get, "/api/v1/Scan/history?page=1&pageSize=10", identity.AccessToken);
        var historyBody = await historyResponse.Content.ReadAsStringAsync();
        Assert.Equal(HttpStatusCode.OK, historyResponse.StatusCode);
        Assert.DoesNotContain(marker, historyBody, StringComparison.Ordinal);
        var history = JsonSerializer.Deserialize<ApiResponse<ScanHistoryDto>>(historyBody, JsonOptions)!;
        Assert.True(history.Success);
        Assert.Equal(2, history.Data!.Scans.Count);
        Assert.All(history.Data.Scans, dto =>
        {
            AssertPolicySafeFailed(dto);
            Assert.NotNull(dto.DetectionDetails);
            Assert.DoesNotContain(marker, dto.DetectionDetails!, StringComparison.Ordinal);
        });
    }

    [Fact]
    public async Task AiPreviewAuthFailure_RealHttp_ReturnsControlled503AndFailedScanWithoutSecretDisclosure()
    {
        Assert.Equal(FaultMode.Normal, fixture.Proxy.Mode);
        var identity = await fixture.CreateLoggedInIdentityAsync(fixture.Fault, "User");
        using var client = fixture.Fault.CreateClient();
        fixture.Proxy.Mode = FaultMode.DetectAuthFailure;
        try
        {
            using var response = await SubmitScanAsync(
                client, identity.AccessToken, "Wound", SyntheticPng, "wound.png", "image/png");
            var (status, body) = await ReadBodyAsync(response);
            Assert.Equal(503, status);
            Assert.Equal(ServiceUnavailableMessage, ApiErrorMessage(body));
            AssertNoSecrets(body, fixture.AiApiKey, fixture.Fault.JwtSecret, identity.AccessToken, "invalid");

            await using var db = fixture.Fault.OpenDb();
            var scan = await db.ScanRecords.AsNoTracking().SingleAsync(s => s.UserId == identity.Id);
            Assert.Equal(ScanStatus.Failed, scan.Status);
            Assert.NotNull(scan.ImageBlobName);
            await AssertFailedRecordClearedAsync(fixture.Fault, identity.Id, scan.Id, expectStoredMedia: true);
            Assert.Equal("scan_processing_failed", (await db.AuditLogs.AsNoTracking()
                .SingleAsync(a => a.Action == "Scan.Create" && a.EntityId == scan.Id.ToString())).ErrorMessage);

            using var detailResponse = await SendAsync(
                client, HttpMethod.Get, $"/api/v1/Scan/{scan.Id}", identity.AccessToken);
            var detail = await ReadOkAsync<ScanResultDto>(detailResponse);
            AssertPolicySafeFailed(detail);
        }
        finally
        {
            fixture.Proxy.Mode = FaultMode.Normal;
        }
    }

    [Fact]
    public async Task AiPreviewUnavailableAndMalformed_RealHttp_ReturnControlled503AndFailedScans()
    {
        Assert.Equal(FaultMode.Normal, fixture.Proxy.Mode);
        var identity = await fixture.CreateLoggedInIdentityAsync(fixture.Fault, "User");
        using var client = fixture.Fault.CreateClient();

        foreach (var (mode, scanType, fileName) in new[]
                 {
                     (FaultMode.DetectUnavailable, "Anemia", "anemia.png"),
                     (FaultMode.DetectMalformed, "Wound", "wound.png"),
                 })
        {
            fixture.Proxy.Mode = mode;
            try
            {
                using var response = await SubmitScanAsync(
                    client, identity.AccessToken, scanType, SyntheticPng, fileName, "image/png");
                var (status, body) = await ReadBodyAsync(response);
                Assert.Equal(503, status);
                Assert.Equal(ServiceUnavailableMessage, ApiErrorMessage(body));
                AssertNoSecrets(body, fixture.AiApiKey, fixture.Fault.JwtSecret, identity.AccessToken,
                    "private-app7-upstream-marker");
            }
            finally
            {
                fixture.Proxy.Mode = FaultMode.Normal;
            }
        }

        await using var db = fixture.Fault.OpenDb();
        var scans = await db.ScanRecords.AsNoTracking().Where(s => s.UserId == identity.Id).ToListAsync();
        Assert.Equal(2, scans.Count);
        Assert.All(scans, scan => Assert.Equal(ScanStatus.Failed, scan.Status));
        foreach (var scan in scans)
        {
            await AssertFailedRecordClearedAsync(fixture.Fault, identity.Id, scan.Id, expectStoredMedia: true);
            var audit = await db.AuditLogs.AsNoTracking()
                .SingleAsync(a => a.Action == "Scan.Create" && a.EntityId == scan.Id.ToString());
            Assert.Equal("scan_processing_failed", audit.ErrorMessage);
        }
    }

    [Fact]
    public async Task AiNormalizeUnavailable_RealHttp_FailsClosedWithoutRawStorage()
    {
        Assert.Equal(FaultMode.Normal, fixture.Proxy.Mode);
        var identity = await fixture.CreateLoggedInIdentityAsync(fixture.Fault, "User");
        using var client = fixture.Fault.CreateClient();
        fixture.Proxy.Mode = FaultMode.NormalizeUnavailable;
        try
        {
            using var response = await SubmitScanAsync(
                client, identity.AccessToken, "SkinDisease", SyntheticPng, "skin.png", "image/png");
            var (status, body) = await ReadBodyAsync(response);
            Assert.Equal(503, status);
            Assert.Equal(ServiceUnavailableMessage, ApiErrorMessage(body));
            AssertNoSecrets(body, fixture.AiApiKey, fixture.Fault.JwtSecret, identity.AccessToken);
        }
        finally
        {
            fixture.Proxy.Mode = FaultMode.Normal;
        }

        await using var db = fixture.Fault.OpenDb();
        var scan = await db.ScanRecords.AsNoTracking().SingleAsync(s => s.UserId == identity.Id);
        Assert.Equal(ScanStatus.Failed, scan.Status);
        Assert.Null(scan.ImageUrl);
        Assert.Null(scan.ImageBlobName);
        await AssertFailedRecordClearedAsync(fixture.Fault, identity.Id, scan.Id, expectStoredMedia: false);
        var audit = await db.AuditLogs.AsNoTracking()
            .SingleAsync(a => a.Action == "Scan.Create" && a.EntityId == scan.Id.ToString());
        Assert.Equal("scan_processing_failed", audit.ErrorMessage);
        var userStorage = Path.Combine(fixture.Fault.StorageRoot, "scans", identity.Id);
        Assert.False(Directory.Exists(userStorage) && Directory.EnumerateFiles(userStorage).Any());
    }

    [Fact]
    public async Task AiPreviewTimeout_RealHttp_ReturnsControlled503WithTimeoutAudit()
    {
        Assert.Equal(FaultMode.Normal, fixture.Proxy.Mode);
        var identity = await fixture.CreateLoggedInIdentityAsync(fixture.Fault, "User");
        using var client = fixture.Fault.CreateClient(TimeSpan.FromSeconds(75));
        fixture.Proxy.Mode = FaultMode.DetectTimeout;
        try
        {
            var started = Stopwatch.StartNew();
            using var response = await SubmitScanAsync(
                client, identity.AccessToken, "SkinDisease", SyntheticPng, "timeout.png", "image/png");
            started.Stop();
            var (status, body) = await ReadBodyAsync(response);
            Assert.Equal(503, status);
            Assert.Equal(TimeoutMessage, ApiErrorMessage(body));
            Assert.True(started.Elapsed >= TimeSpan.FromSeconds(40), "Timeout path should use the real preview deadline.");
            AssertNoSecrets(body, fixture.AiApiKey, fixture.Fault.JwtSecret, identity.AccessToken);
        }
        finally
        {
            fixture.Proxy.Mode = FaultMode.Normal;
        }

        await using var db = fixture.Fault.OpenDb();
        var scan = await db.ScanRecords.AsNoTracking().SingleAsync(s => s.UserId == identity.Id);
        Assert.Equal(ScanStatus.Failed, scan.Status);
        await AssertFailedRecordClearedAsync(fixture.Fault, identity.Id, scan.Id, expectStoredMedia: true);
        var audit = await db.AuditLogs.AsNoTracking()
            .SingleAsync(a => a.Action == "Scan.Create" && a.EntityId == scan.Id.ToString());
        Assert.Equal("processing_timeout", audit.ErrorMessage);
        AssertNoSecrets(audit.ErrorMessage ?? "", fixture.AiApiKey, fixture.Fault.JwtSecret, identity.AccessToken);

        using var detailResponse = await SendAsync(
            client, HttpMethod.Get, $"/api/v1/Scan/{scan.Id}", identity.AccessToken);
        var detail = await ReadOkAsync<ScanResultDto>(detailResponse);
        AssertPolicySafeFailed(detail);
    }

    [Fact]
    public async Task PersistenceFailureOnCompletion_RealHttp_ReturnsControlled500AndFailedScan()
    {
        var identity = await fixture.CreateLoggedInIdentityAsync(fixture.Persistence, "User");
        using var client = fixture.Persistence.CreateClient();
        const string marker = "app7-private-persistence-marker";

        await using (var connection = fixture.Persistence.OpenRawConnection())
        {
            await connection.OpenAsync();
            await using var command = connection.CreateCommand();
            command.CommandText = """
                DROP TRIGGER IF EXISTS app7_fail_scan_completion;
                CREATE TRIGGER app7_fail_scan_completion
                BEFORE UPDATE OF "Status" ON "ScanRecords"
                WHEN NEW."Status" = 'Completed'
                BEGIN
                    SELECT RAISE(ABORT, 'app7-private-persistence-marker');
                END;
                """;
            await command.ExecuteNonQueryAsync();
        }

        try
        {
            using var response = await SubmitScanAsync(
                client, identity.AccessToken, "Wound", SyntheticPng, "persist.png", "image/png");
            var (status, body) = await ReadBodyAsync(response);
            Assert.Equal(500, status);
            Assert.Equal(GenericErrorMessage, ApiErrorMessage(body));
            AssertNoSecrets(body, marker, fixture.AiApiKey, fixture.Persistence.JwtSecret, identity.AccessToken);
        }
        finally
        {
            await using var connection = fixture.Persistence.OpenRawConnection();
            await connection.OpenAsync();
            await using var command = connection.CreateCommand();
            command.CommandText = "DROP TRIGGER IF EXISTS app7_fail_scan_completion;";
            await command.ExecuteNonQueryAsync();
        }

        await using var db = fixture.Persistence.OpenDb();
        var scan = await db.ScanRecords.AsNoTracking().SingleAsync(s => s.UserId == identity.Id);
        Assert.Equal(ScanStatus.Failed, scan.Status);
        Assert.NotNull(scan.ImageUrl);
        Assert.NotNull(scan.ImageBlobName);
        Assert.False(await db.ScanRecords.AsNoTracking().AnyAsync(s => s.UserId == identity.Id && s.Status == ScanStatus.Completed));
        await AssertFailedRecordClearedAsync(fixture.Persistence, identity.Id, scan.Id, expectStoredMedia: true);
        var audit = await db.AuditLogs.AsNoTracking()
            .SingleAsync(a => a.Action == "Scan.Create" && a.EntityId == scan.Id.ToString());
        Assert.Equal("scan_processing_failed", audit.ErrorMessage);
        AssertNoSecrets(audit.ErrorMessage ?? "", marker, fixture.AiApiKey, fixture.Persistence.JwtSecret);

        using var detailResponse = await SendAsync(
            client, HttpMethod.Get, $"/api/v1/Scan/{scan.Id}", identity.AccessToken);
        var detail = await ReadOkAsync<ScanResultDto>(detailResponse);
        AssertPolicySafeFailed(detail);
        Assert.NotNull(detail.DetectionDetails);
        Assert.DoesNotContain(marker, detail.DetectionDetails!, StringComparison.Ordinal);
    }
}
