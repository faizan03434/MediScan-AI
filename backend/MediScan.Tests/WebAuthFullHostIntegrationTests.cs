using System.Diagnostics;
using System.Globalization;
using System.IdentityModel.Tokens.Jwt;
using System.Net;
using System.Net.Http.Headers;
using System.Net.Http.Json;
using System.Net.Security;
using System.Net.Sockets;
using System.Security.Claims;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;
using System.Text;
using System.Text.Json;
using MediScan.API.Services;
using MediScan.Core.Entities;
using MediScan.Infra.Data;
using Microsoft.AspNetCore.Identity;
using Microsoft.EntityFrameworkCore;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.IdentityModel.Tokens;

namespace MediScan.Tests;

// APP-8: real Kestrel full-host verification of the web-admin cookie session,
// CSRF lifecycle, role boundaries, CORS provisioning, and mobile Bearer
// compatibility. Every test starts its own disposable API process on a dynamic
// loopback port with temporary SQLite, temporary Data Protection keys, a
// runtime-generated JWT secret/issuer/audience, and runtime-random test users.
// No repository data, demo credentials, external services, or production
// configuration are used.
[Trait("Category", "FullHostIntegration")]
public sealed class WebAuthFullHostIntegrationTests
{
    private const string CsrfPath = "/api/v1/auth/web/csrf";
    private const string LoginPath = "/api/v1/auth/web/login";
    private const string RefreshPath = "/api/v1/auth/web/refresh";
    private const string LogoutPath = "/api/v1/auth/web/logout";
    private const string MePath = "/api/v1/auth/web/me";
    private const string MobileLoginPath = "/api/v1/auth/login";
    private const string MobileRefreshPath = "/api/v1/auth/refresh";
    private const string MobileRevokePath = "/api/v1/auth/revoke";
    private const string MobileProfilePath = "/api/v1/auth/profile";
    private const string AdminStatsPath = "/api/v1/admin/stats";
    private const string CsrfHeader = "X-CSRF-TOKEN";

    // ── Full-host fixture ──────────────────────────────────────────────────

    public sealed record WebAuthHostOptions(
        string Label,
        bool Production = false,
        bool Https = false,
        int JwtExpiryMinutes = 5,
        int RefreshTokenExpiryDays = 1,
        string CookieSameSite = "Lax",
        bool? CookieSecure = null,
        string? AccessCookieName = null,
        string? RefreshCookieName = null,
        string? AccessCookiePath = null,
        string? RefreshCookiePath = null,
        string[]? AllowedOrigins = null)
    {
        public bool EffectiveHttps => Production || Https;
        public string EffectiveAccessCookieName => AccessCookieName ?? WebAuthCookies.DefaultAccessCookieName;
        public string EffectiveRefreshCookieName => RefreshCookieName ?? WebAuthCookies.DefaultRefreshCookieName;
        public string EffectiveAccessCookiePath => AccessCookiePath ?? WebAuthCookies.DefaultAccessCookiePath;
        public string EffectiveRefreshCookiePath => RefreshCookiePath ?? WebAuthCookies.DefaultRefreshCookiePath;
    }

    public sealed record WebAuthIdentity(
        string Id,
        string Email,
        string Password,
        string FullName,
        string Role,
        string SecurityStamp);

    private sealed class WebAuthTestHost : IAsyncDisposable
    {
        private readonly WebAuthHostOptions _options;
        private readonly Dictionary<string, string?> _environment = new(StringComparer.Ordinal);
        private readonly StringBuilder _output = new();
        private readonly object _outputLock = new();
        private readonly List<string> _sensitive = [];
        private readonly object _sensitiveLock = new();
        private Process? _process;
        private const int OutputCap = 200_000;

        public string JwtSecret { get; } = Convert.ToHexString(RandomNumberGenerator.GetBytes(32));
        public string JwtIssuer { get; } = $"app8-issuer-{Guid.NewGuid():N}";
        public string JwtAudience { get; } = $"app8-audience-{Guid.NewGuid():N}";
        public string AiApiKey { get; } = Convert.ToHexString(RandomNumberGenerator.GetBytes(24));
        public string CertPassword { get; } = Convert.ToHexString(RandomNumberGenerator.GetBytes(16));
        public string? CertThumbprint { get; private set; }
        public string TempRoot { get; }
        public string DbPath { get; }
        public string BaseUrl { get; private set; } = "";
        public bool IsHttps => _options.EffectiveHttps;
        public bool IsProduction => _options.Production;
        public int JwtExpiryMinutes => _options.JwtExpiryMinutes;
        public int RefreshTokenExpiryDays => _options.RefreshTokenExpiryDays;
        public string AccessCookieName => _options.EffectiveAccessCookieName;
        public string RefreshCookieName => _options.EffectiveRefreshCookieName;
        public string AccessCookiePath => _options.EffectiveAccessCookiePath;
        public string RefreshCookiePath => _options.EffectiveRefreshCookiePath;
        public string CookieSameSite => _options.CookieSameSite;

        public WebAuthTestHost(WebAuthHostOptions options)
        {
            _options = options;
            TempRoot = Path.Combine(Path.GetTempPath(), $"mediscan-app8-{options.Label}-{Guid.NewGuid():N}");
            DbPath = Path.Combine(TempRoot, "mediscan.db");
            TrackSensitive(JwtSecret);
            TrackSensitive(AiApiKey);
            TrackSensitive(CertPassword);
        }

        public static async Task<WebAuthTestHost> StartAsync(WebAuthHostOptions options)
        {
            var host = new WebAuthTestHost(options);
            try
            {
                await host.StartCoreAsync();
                return host;
            }
            catch
            {
                await host.DisposeAsync();
                throw;
            }
        }

        public WebAuthBrowser CreateBrowser() => new(this);

        public async Task<WebAuthIdentity> ProvisionAsync(string role, string? fullName = null)
        {
            var id = Guid.NewGuid().ToString("N");
            var email = $"app8-{role.ToLowerInvariant()}-{id[..12]}@test.local";
            // Runtime-random, satisfies Identity policy (upper/lower/digit), never printed.
            var password = "Aa9!" + Convert.ToHexString(RandomNumberGenerator.GetBytes(16));
            TrackSensitive(password);
            var full = fullName ?? $"APP-8 Synthetic {role}";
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

            var services = new ServiceCollection();
            services.AddLogging();
            services.AddDbContext<AppDbContext>(o => o.UseSqlite($"Data Source={DbPath};Default Timeout=30;Pooling=False"));
            services.AddIdentityCore<ApplicationUser>(o =>
                {
                    o.User.RequireUniqueEmail = true;
                    o.Password.RequiredLength = 8;
                    o.Password.RequireUppercase = true;
                    o.Password.RequireDigit = true;
                    o.Password.RequireNonAlphanumeric = false;
                })
                .AddRoles<IdentityRole>()
                .AddEntityFrameworkStores<AppDbContext>();
            await using var provider = services.BuildServiceProvider();
            using var scope = provider.CreateScope();
            var roles = scope.ServiceProvider.GetRequiredService<RoleManager<IdentityRole>>();
            if (!await roles.RoleExistsAsync(role))
            {
                var roleResult = await roles.CreateAsync(new IdentityRole(role));
                if (!roleResult.Succeeded)
                    throw new InvalidOperationException("Test role provisioning failed.");
            }
            var users = scope.ServiceProvider.GetRequiredService<UserManager<ApplicationUser>>();
            var created = await users.CreateAsync(user, password);
            if (!created.Succeeded)
                throw new InvalidOperationException($"Test Identity provisioning failed for {role}.");
            var added = await users.AddToRoleAsync(user, role);
            if (!added.Succeeded)
                throw new InvalidOperationException($"Test Identity role assignment failed for {role}.");
            return new WebAuthIdentity(user.Id, email, password, full, role, user.SecurityStamp ?? stamp);
        }

        public AppDbContext OpenDb()
        {
            var options = new DbContextOptionsBuilder<AppDbContext>()
                .UseSqlite($"Data Source={DbPath};Default Timeout=30;Pooling=False")
                .Options;
            return new AppDbContext(options);
        }

        public void TrackSensitive(string? value)
        {
            if (string.IsNullOrEmpty(value) || value.Length < 4) return;
            lock (_sensitiveLock)
                if (!_sensitive.Contains(value, StringComparer.Ordinal)) _sensitive.Add(value);
        }

        public void AssertLogsDoNotContainSecrets()
        {
            string raw;
            string[] secrets;
            lock (_outputLock) raw = _output.ToString();
            lock (_sensitiveLock) secrets = _sensitive.ToArray();
            foreach (var secret in secrets)
                Assert.False(raw.Contains(secret, StringComparison.Ordinal),
                    "A sensitive test value was written to the API host log.");
            Assert.False(raw.Contains("eyJ", StringComparison.Ordinal),
                "A JWT-looking value was written to the API host log.");
            Assert.False(raw.Contains("Data Source=", StringComparison.OrdinalIgnoreCase),
                "A database connection string was written to the API host log.");
        }

        private string SafeOutput()
        {
            string raw;
            string[] secrets;
            lock (_outputLock) raw = _output.ToString();
            lock (_sensitiveLock) secrets = _sensitive.ToArray();
            foreach (var secret in secrets)
                raw = raw.Replace(secret, "[redacted]", StringComparison.Ordinal);
            return raw.Length <= 2000 ? raw : raw[^2000..];
        }

        private async Task StartCoreAsync()
        {
            Directory.CreateDirectory(TempRoot);
            var port = GetFreePort();
            BaseUrl = $"{(IsHttps ? "https" : "http")}://127.0.0.1:{port}";

            _environment["ASPNETCORE_ENVIRONMENT"] = _options.Production ? "Production" : "Development";
            _environment["DOTNET_ENVIRONMENT"] = _options.Production ? "Production" : "Development";
            _environment["ConnectionStrings__DefaultConnection"] = $"Data Source={DbPath};Default Timeout=30;Pooling=False";
            _environment["Database__Provider"] = "sqlite";
            _environment["Jwt__Secret"] = JwtSecret;
            _environment["Jwt__Issuer"] = JwtIssuer;
            _environment["Jwt__Audience"] = JwtAudience;
            _environment["Jwt__ExpiryMinutes"] = _options.JwtExpiryMinutes.ToString(CultureInfo.InvariantCulture);
            _environment["Jwt__RefreshTokenExpiryDays"] = _options.RefreshTokenExpiryDays.ToString(CultureInfo.InvariantCulture);
            _environment["WebAuth__CookieSameSite"] = _options.CookieSameSite;
            if (_options.CookieSecure.HasValue)
                _environment["WebAuth__CookieSecure"] = _options.CookieSecure.Value ? "true" : "false";
            if (_options.AccessCookieName != null) _environment["WebAuth__AccessCookieName"] = _options.AccessCookieName;
            if (_options.RefreshCookieName != null) _environment["WebAuth__RefreshCookieName"] = _options.RefreshCookieName;
            if (_options.AccessCookiePath != null) _environment["WebAuth__AccessCookiePath"] = _options.AccessCookiePath;
            if (_options.RefreshCookiePath != null) _environment["WebAuth__RefreshCookiePath"] = _options.RefreshCookiePath;
            var origins = _options.AllowedOrigins ?? ["https://admin.example.test", "https://second.example.test"];
            for (var i = 0; i < origins.Length; i++)
                _environment[$"AllowedOrigins__{i}"] = origins[i];
            _environment["AllowedHosts"] = "127.0.0.1";
            _environment["Authentication__DataProtection__KeyDirectory"] = Path.Combine(TempRoot, "auth", "keys");
            _environment["Authentication__Otp__DatabasePath"] = Path.Combine(TempRoot, "auth", "verification.db");
            _environment["Privacy__DeletionLedgerPath"] = Path.Combine(TempRoot, "auth", "deletions.db");
            _environment["Storage__LocalFallback__BasePath"] = Path.Combine(TempRoot, "storage");
            _environment["Azure__StorageConnectionString"] = "";
            _environment["Azure__OpenAI__Endpoint"] = "";
            _environment["Azure__OpenAI__ApiKey"] = "";
            _environment["OpenFDA__ApiKey"] = "";
            _environment["Recommendation__Enabled"] = "false";
            _environment["Email__Smtp__Username"] = "";
            _environment["Email__Smtp__Password"] = "";
            _environment["Authentication__Google__ClientIds__0"] = "";
            _environment["AiServer__Url"] = "http://127.0.0.1:1";
            _environment["AiServer__ApiKey"] = AiApiKey;
            _environment["Logging__LogLevel__Default"] = "Warning";
            _environment["Logging__LogLevel__Microsoft"] = "Warning";
            _environment["Serilog__MinimumLevel__Default"] = "Information";
            _environment["Serilog__MinimumLevel__Override__Microsoft"] = "Warning";

            if (IsHttps || _options.Production)
            {
                using var certificate = CreateLoopbackCertificate();
                CertThumbprint = certificate.Thumbprint;
                var certPath = Path.Combine(TempRoot, "host.pfx");
                File.WriteAllBytes(certPath, certificate.Export(X509ContentType.Pfx, CertPassword));
                if (IsHttps)
                {
                    _environment["Kestrel__Certificates__Default__Path"] = certPath;
                    _environment["Kestrel__Certificates__Default__Password"] = CertPassword;
                }
                if (_options.Production)
                {
                    _environment["Authentication__DataProtection__CertificatePath"] = certPath;
                    _environment["Authentication__DataProtection__CertificatePassword"] = CertPassword;
                }
            }

            // Production startup intentionally does not run the Development
            // seeder. Use the API's own maintenance step to migrate and create
            // roles in the disposable SQLite database before launching Kestrel.
            if (_options.Production)
                RunMaintenance("--initialize-database");

            var apiDll = FindApiDll();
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
            ApplyEnvironment(psi);

            var process = new Process { StartInfo = psi, EnableRaisingEvents = true };
            process.OutputDataReceived += (_, e) => AppendOutput(e.Data);
            process.ErrorDataReceived += (_, e) => AppendOutput(e.Data);
            try
            {
                if (!process.Start()) throw new InvalidOperationException("Failed to start API host process.");
                _process = process;
                process.BeginOutputReadLine();
                process.BeginErrorReadLine();
                await WaitForReadyAsync(process, TimeSpan.FromSeconds(60));
            }
            catch
            {
                if (_process != null) await StopProcessAsync();
                else process.Dispose();
                throw;
            }
        }

        private void ApplyEnvironment(ProcessStartInfo psi)
        {
            foreach (var pair in _environment)
                psi.Environment[pair.Key] = pair.Value;
        }

        private void RunMaintenance(string argument)
        {
            var psi = new ProcessStartInfo
            {
                FileName = "dotnet",
                WorkingDirectory = TempRoot,
                UseShellExecute = false,
                RedirectStandardOutput = true,
                RedirectStandardError = true,
                CreateNoWindow = true,
            };
            var apiDll = FindApiDll();
            psi.ArgumentList.Add(apiDll);
            psi.ArgumentList.Add(argument);
            ApplyEnvironment(psi);
            using var process = new Process { StartInfo = psi };
            if (!process.Start()) throw new InvalidOperationException("Failed to start API maintenance step.");
            var stdoutTask = process.StandardOutput.ReadToEndAsync();
            var stderrTask = process.StandardError.ReadToEndAsync();
            if (!process.WaitForExit(60_000))
            {
                try { process.Kill(entireProcessTree: true); } catch { }
                throw new InvalidOperationException($"API maintenance step {argument} timed out. exe='dotnet' args='{Redact(apiDll)} {Redact(argument)}' cwd='{Redact(TempRoot)}'");
            }

            var stdout = stdoutTask.GetAwaiter().GetResult();
            var stderr = stderrTask.GetAwaiter().GetResult();
            if (process.ExitCode != 0)
            {
                throw new InvalidOperationException(
                    $"API maintenance step {argument} exited with code {process.ExitCode}. " +
                    $"exe='dotnet' args='{Redact(apiDll)} {Redact(argument)}' cwd='{Redact(TempRoot)}' " +
                    $"stdout='{RedactForDiagnostic(stdout)}' stderr='{RedactForDiagnostic(stderr)}'");
            }
        }

        private string Redact(string? value)
        {
            if (string.IsNullOrEmpty(value)) return string.Empty;
            string redacted = value;
            string[] secrets;
            lock (_sensitiveLock) secrets = _sensitive.ToArray();
            foreach (var secret in secrets)
                redacted = redacted.Replace(secret, "[redacted]", StringComparison.Ordinal);
            redacted = System.Text.RegularExpressions.Regex.Replace(redacted, @"(?i)(Data Source\s*=\s*)([^;""'\r\n]+)", "$1[redacted]");
            redacted = System.Text.RegularExpressions.Regex.Replace(redacted, @"(?i)(Password\s*=\s*)([^;""'\r\n]+)", "$1[redacted]");
            return redacted;
        }

        private string RedactForDiagnostic(string? value)
        {
            var redacted = Redact(value);
            if (redacted.Length <= 4000) return redacted;
            return redacted[^4000..];
        }

        private async Task WaitForReadyAsync(Process process, TimeSpan timeout)
        {
            using var handler = new HttpClientHandler
            {
                UseCookies = false,
                AllowAutoRedirect = false,
            };
            if (IsHttps)
                handler.ServerCertificateCustomValidationCallback = ValidateLoopbackCertificate;
            using var client = new HttpClient(handler) { Timeout = TimeSpan.FromSeconds(2) };
            var deadline = DateTime.UtcNow + timeout;
            while (DateTime.UtcNow < deadline)
            {
                if (process.HasExited)
                    throw new InvalidOperationException("API host exited before becoming ready.");
                try
                {
                    using var response = await client.GetAsync(BaseUrl + "/api/v1/health");
                    if (response.StatusCode == HttpStatusCode.OK) return;
                }
                catch (HttpRequestException) { }
                catch (TaskCanceledException) { }
                await Task.Delay(150);
            }
            throw new InvalidOperationException("API host did not become ready in time. Output: " + SafeOutput());
        }

        private bool ValidateLoopbackCertificate(HttpRequestMessage request, X509Certificate2? certificate,
            X509Chain? chain, SslPolicyErrors errors)
            => certificate != null
               && request.RequestUri?.IsLoopback == true
               && string.Equals(certificate.Thumbprint, CertThumbprint, StringComparison.OrdinalIgnoreCase);

        private void AppendOutput(string? data)
        {
            if (string.IsNullOrWhiteSpace(data)) return;
            lock (_outputLock)
            {
                if (_output.Length < OutputCap)
                    _output.AppendLine(data);
            }
        }

        private static X509Certificate2 CreateLoopbackCertificate()
        {
            using var rsa = RSA.Create(2048);
            var request = new CertificateRequest("CN=localhost", rsa, HashAlgorithmName.SHA256, RSASignaturePadding.Pkcs1);
            var san = new SubjectAlternativeNameBuilder();
            san.AddDnsName("localhost");
            san.AddIpAddress(IPAddress.Loopback);
            request.CertificateExtensions.Add(san.Build());
            request.CertificateExtensions.Add(new X509BasicConstraintsExtension(false, false, 0, false));
            request.CertificateExtensions.Add(new X509KeyUsageExtension(
                X509KeyUsageFlags.DigitalSignature | X509KeyUsageFlags.KeyEncipherment, false));
            request.CertificateExtensions.Add(new X509EnhancedKeyUsageExtension(
                new OidCollection { new("1.3.6.1.5.5.7.3.1") }, false));
            return request.CreateSelfSigned(DateTimeOffset.UtcNow.AddMinutes(-10), DateTimeOffset.UtcNow.AddHours(2));
        }

        private static int GetFreePort()
        {
            using var listener = new TcpListener(IPAddress.Loopback, 0);
            listener.Start();
            return ((IPEndPoint)listener.LocalEndpoint).Port;
        }

        private static string FindApiDll()
        {
            var dir = new DirectoryInfo(AppContext.BaseDirectory.TrimEnd(Path.DirectorySeparatorChar));
            var testTfm = dir.Name;
            var configuration = dir.Parent?.Name ?? "Release";
            var repo = dir;
            while (repo != null && !File.Exists(Path.Combine(repo.FullName, "backend", "MediScan.API", "MediScan.API.csproj")))
                repo = repo.Parent;
            if (repo == null) throw new DirectoryNotFoundException("Repository root was not located.");
            var dll = Path.Combine(repo.FullName, "backend", "MediScan.API", "bin", configuration, testTfm, "MediScan.API.dll");
            if (!File.Exists(dll))
                dll = Path.Combine(repo.FullName, "backend", "MediScan.API", "bin", "Release", testTfm, "MediScan.API.dll");
            if (!File.Exists(dll))
                throw new FileNotFoundException("Built MediScan.API.dll was not found.");
            return dll;
        }

        private async Task StopProcessAsync()
        {
            var process = _process;
            _process = null;
            if (process == null) return;
            try
            {
                if (!process.HasExited)
                {
                    process.Kill(entireProcessTree: true);
                    using var cts = new CancellationTokenSource(TimeSpan.FromSeconds(5));
                    try { await process.WaitForExitAsync(cts.Token); } catch (OperationCanceledException) { }
                }
            }
            catch { }
            finally { process.Dispose(); }
        }

        public async ValueTask DisposeAsync()
        {
            await StopProcessAsync();
            for (var attempt = 0; attempt < 5; attempt++)
            {
                try
                {
                    if (Directory.Exists(TempRoot)) Directory.Delete(TempRoot, recursive: true);
                    break;
                }
                catch (IOException) { await Task.Delay(100); }
                catch (UnauthorizedAccessException) { await Task.Delay(100); }
            }
        }
    }

    // ── Cookie jar / HTTP browser ──────────────────────────────────────────

    private sealed record SetCookieInfo(
        string Name,
        string Value,
        string Path,
        bool HttpOnly,
        bool Secure,
        string? SameSite,
        long? MaxAgeSeconds,
        DateTimeOffset? Expires,
        string? Domain)
    {
        public bool IsExpiring => MaxAgeSeconds == 0 || (Expires is { } expires && expires <= DateTimeOffset.UtcNow.AddSeconds(1));
    }

    private sealed class TestCookieJar
    {
        private readonly List<SetCookieInfo> _cookies = [];

        public IReadOnlyList<SetCookieInfo> Cookies => _cookies;

        public void Apply(IEnumerable<SetCookieInfo> setCookies)
        {
            foreach (var cookie in setCookies)
            {
                _cookies.RemoveAll(existing => existing.Name == cookie.Name && existing.Path == cookie.Path
                    && string.Equals(existing.Domain, cookie.Domain, StringComparison.OrdinalIgnoreCase));
                if (!cookie.IsExpiring && !string.IsNullOrEmpty(cookie.Value))
                    _cookies.Add(cookie);
            }
        }

        public string CookieHeaderFor(string path, bool isHttps)
        {
            var matching = _cookies
                .Where(c => !c.Secure || isHttps)
                .Where(c => PathMatches(c.Path, path))
                .OrderByDescending(c => c.Path.Length)
                .Select(c => $"{c.Name}={c.Value}");
            return string.Join("; ", matching);
        }

        public SetCookieInfo? Find(string name) => _cookies.LastOrDefault(c => c.Name == name);
        public bool Contains(string name) => _cookies.Any(c => c.Name == name);
        public void Remove(string name) => _cookies.RemoveAll(c => c.Name == name);
        public TestCookieJar Clone()
        {
            var clone = new TestCookieJar();
            clone._cookies.AddRange(_cookies);
            return clone;
        }

        private static bool PathMatches(string cookiePath, string requestPath)
        {
            if (string.IsNullOrEmpty(cookiePath) || cookiePath == "/") return true;
            if (requestPath == cookiePath) return true;
            var prefix = cookiePath.EndsWith('/') ? cookiePath : cookiePath + "/";
            return requestPath.StartsWith(prefix, StringComparison.Ordinal);
        }
    }

    private sealed record WebAuthResponse(
        HttpStatusCode StatusCode,
        string Body,
        IReadOnlyDictionary<string, string> Headers,
        IReadOnlyList<SetCookieInfo> SetCookies)
    {
        public string? Header(string name)
            => Headers.TryGetValue(name, out var value) ? value : null;
    }

    private sealed class WebAuthBrowser : IDisposable
    {
        private readonly HttpClient _client;
        public WebAuthTestHost Host { get; }
        public TestCookieJar Jar { get; } = new();

        public WebAuthBrowser(WebAuthTestHost host)
        {
            Host = host;
            var handler = new HttpClientHandler
            {
                UseCookies = false,
                AllowAutoRedirect = false,
            };
            if (host.IsHttps)
                handler.ServerCertificateCustomValidationCallback = (request, cert, _, _) =>
                    cert != null && request.RequestUri?.IsLoopback == true
                    && string.Equals(cert.Thumbprint, host.CertThumbprint, StringComparison.OrdinalIgnoreCase);
            _client = new HttpClient(handler)
            {
                BaseAddress = new Uri(host.BaseUrl),
                Timeout = TimeSpan.FromSeconds(30),
            };
        }

        public async Task<WebAuthResponse> SendAsync(
            HttpMethod method,
            string path,
            object? json = null,
            string? csrf = null,
            string? bearer = null,
            string? cookieOverride = null,
            string? origin = null,
            string? referer = null,
            bool applyCookies = true,
            bool useJar = true,
            IReadOnlyDictionary<string, string>? extraHeaders = null)
        {
            using var request = new HttpRequestMessage(method, path);
            if (json != null) request.Content = JsonContent.Create(json);
            if (!string.IsNullOrEmpty(csrf)) request.Headers.TryAddWithoutValidation(CsrfHeader, csrf);
            if (!string.IsNullOrEmpty(bearer)) request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", bearer);
            if (origin != null) request.Headers.TryAddWithoutValidation("Origin", origin);
            if (referer != null) request.Headers.TryAddWithoutValidation("Referer", referer);
            if (extraHeaders != null)
                foreach (var pair in extraHeaders)
                    request.Headers.TryAddWithoutValidation(pair.Key, pair.Value);

            var cookieHeader = cookieOverride ?? (useJar ? Jar.CookieHeaderFor(path, Host.IsHttps) : null);
            if (!string.IsNullOrEmpty(cookieHeader))
                request.Headers.TryAddWithoutValidation("Cookie", cookieHeader);

            using var response = await _client.SendAsync(request, HttpCompletionOption.ResponseContentRead);
            var body = await response.Content.ReadAsStringAsync();
            var setCookies = ParseSetCookies(response);
            var headers = CollectHeaders(response);
            foreach (var cookie in setCookies)
            {
                Host.TrackSensitive(cookie.Value);
                Host.TrackSensitive(cookie.Name.Contains("Csrf", StringComparison.Ordinal) ? cookie.Value : null);
            }
            if (applyCookies) Jar.Apply(setCookies);
            return new WebAuthResponse(response.StatusCode, body, headers, setCookies);
        }

        public async Task<string> BootstrapCsrfAsync()
        {
            var response = await SendAsync(HttpMethod.Get, CsrfPath);
            Assert.Equal(HttpStatusCode.OK, response.StatusCode);
            AssertNoStore(response);
            using var doc = JsonDocument.Parse(response.Body);
            var token = doc.RootElement.GetProperty("data").GetProperty("csrfToken").GetString();
            Assert.False(string.IsNullOrWhiteSpace(token));
            Host.TrackSensitive(token);
            return token!;
        }

        public Task<WebAuthResponse> LoginWebAsync(WebAuthIdentity identity, string csrf)
            => SendAsync(HttpMethod.Post, LoginPath, new { email = identity.Email, password = identity.Password }, csrf: csrf);

        public async Task<string> LoginWebSessionAsync(WebAuthIdentity identity)
        {
            var csrf = await BootstrapCsrfAsync();
            var login = await LoginWebAsync(identity, csrf);
            Assert.Equal(HttpStatusCode.OK, login.StatusCode);
            AssertNoStore(login);
            // The backend binds CSRF tokens to the identity; model the repaired
            // frontend by discarding the pre-login token after login.
            return await BootstrapCsrfAsync();
        }

        public void Dispose() => _client.Dispose();

        private static IReadOnlyDictionary<string, string> CollectHeaders(HttpResponseMessage response)
        {
            var headers = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
            foreach (var header in response.Headers)
            {
                if (header.Key.Equals("Set-Cookie", StringComparison.OrdinalIgnoreCase)) continue;
                headers[header.Key] = string.Join(", ", header.Value);
            }
            foreach (var header in response.Content.Headers)
            {
                if (header.Key.Equals("Set-Cookie", StringComparison.OrdinalIgnoreCase)) continue;
                headers[header.Key] = string.Join(", ", header.Value);
            }
            return headers;
        }

        private static IReadOnlyList<SetCookieInfo> ParseSetCookies(HttpResponseMessage response)
        {
            if (!response.Headers.TryGetValues("Set-Cookie", out var rawCookies)) return [];
            var parsed = new List<SetCookieInfo>();
            foreach (var raw in rawCookies)
            {
                var parts = raw.Split(';', StringSplitOptions.TrimEntries | StringSplitOptions.RemoveEmptyEntries);
                if (parts.Length == 0) continue;
                var first = parts[0];
                var separator = first.IndexOf('=');
                if (separator <= 0) continue;
                var name = first[..separator].Trim();
                var value = first[(separator + 1)..].Trim();
                var path = "/";
                var httpOnly = false;
                var secure = false;
                string? sameSite = null;
                long? maxAge = null;
                DateTimeOffset? expires = null;
                string? domain = null;
                foreach (var attribute in parts.Skip(1))
                {
                    var eq = attribute.IndexOf('=');
                    var key = (eq < 0 ? attribute : attribute[..eq]).Trim().ToLowerInvariant();
                    var attrValue = eq < 0 ? "" : attribute[(eq + 1)..].Trim();
                    switch (key)
                    {
                        case "path": path = string.IsNullOrEmpty(attrValue) ? "/" : attrValue; break;
                        case "httponly": httpOnly = true; break;
                        case "secure": secure = true; break;
                        case "samesite": sameSite = attrValue; break;
                        case "max-age": if (long.TryParse(attrValue, NumberStyles.Integer, CultureInfo.InvariantCulture, out var seconds)) maxAge = seconds; break;
                        case "expires": if (DateTimeOffset.TryParse(attrValue, CultureInfo.InvariantCulture, DateTimeStyles.AssumeUniversal | DateTimeStyles.AdjustToUniversal, out var parsedExpires)) expires = parsedExpires; break;
                        case "domain": domain = attrValue; break;
                    }
                }
                parsed.Add(new SetCookieInfo(name, value, path, httpOnly, secure, sameSite, maxAge, expires, domain));
            }
            return parsed;
        }
    }

    // ── Shared assertion helpers ───────────────────────────────────────────

    private static void AssertNoStore(WebAuthResponse response)
        => Assert.True(
            response.Header("Cache-Control")?.Contains("no-store", StringComparison.OrdinalIgnoreCase) == true,
            "Expected Cache-Control to contain no-store.");

    private static void AssertNoSensitiveResponseContent(WebAuthResponse response, params string?[] secrets)
    {
        Assert.DoesNotContain("Exception", response.Body, StringComparison.Ordinal);
        Assert.DoesNotContain("StackTrace", response.Body, StringComparison.Ordinal);
        Assert.DoesNotContain("SQLite", response.Body, StringComparison.OrdinalIgnoreCase);
        Assert.DoesNotContain("Sqlite", response.Body, StringComparison.Ordinal);
        Assert.DoesNotContain("at MediScan", response.Body, StringComparison.Ordinal);
        Assert.DoesNotContain("InnerException", response.Body, StringComparison.Ordinal);
        Assert.DoesNotContain("Data Source=", response.Body, StringComparison.OrdinalIgnoreCase);
        foreach (var secret in secrets)
        {
            if (string.IsNullOrEmpty(secret)) continue;
            Assert.False(response.Body.Contains(secret, StringComparison.Ordinal),
                "A sensitive value appeared in the response body.");
            foreach (var header in response.Headers)
            {
                if (header.Key.Equals("Set-Cookie", StringComparison.OrdinalIgnoreCase)) continue;
                Assert.False(header.Value.Contains(secret, StringComparison.Ordinal),
                    "A sensitive value appeared in a response header.");
            }
        }
        foreach (var header in response.Headers)
        {
            Assert.DoesNotContain("Exception", header.Value, StringComparison.Ordinal);
            Assert.DoesNotContain("SQLite", header.Value, StringComparison.OrdinalIgnoreCase);
            Assert.DoesNotContain("Data Source=", header.Value, StringComparison.OrdinalIgnoreCase);
        }
    }

    private static void AssertNoJwtInBody(WebAuthResponse response)
        => Assert.DoesNotContain("eyJ", response.Body, StringComparison.Ordinal);

    private static SetCookieInfo Cookie(WebAuthResponse response, string name)
    {
        var matches = response.SetCookies.Where(c => c.Name == name).ToList();
        Assert.Single(matches);
        return matches[0];
    }

    private static SetCookieInfo? FindCookie(WebAuthResponse response, string name)
        => response.SetCookies.LastOrDefault(c => c.Name == name);

    private static void AssertCookieAttributes(SetCookieInfo cookie, string path, string sameSite, bool secure, long maxAgeSeconds)
    {
        Assert.True(cookie.HttpOnly, "Expected HttpOnly cookie.");
        Assert.Equal(path, cookie.Path);
        Assert.Equal(sameSite, cookie.SameSite, ignoreCase: true);
        Assert.Equal(secure, cookie.Secure);
        Assert.Null(cookie.Domain);
        Assert.Equal(maxAgeSeconds, cookie.MaxAgeSeconds);
        Assert.False(cookie.IsExpiring);
        Assert.False(string.IsNullOrWhiteSpace(cookie.Value));
    }

    private static void AssertClearedAuthCookies(WebAuthResponse response, WebAuthTestHost host)
    {
        var access = Cookie(response, host.AccessCookieName);
        var refresh = Cookie(response, host.RefreshCookieName);
        Assert.True(access.IsExpiring && access.MaxAgeSeconds == 0, "Expected access cookie to be cleared.");
        Assert.True(refresh.IsExpiring && refresh.MaxAgeSeconds == 0, "Expected refresh cookie to be cleared.");
        Assert.Equal(host.AccessCookiePath, access.Path);
        Assert.Equal(host.RefreshCookiePath, refresh.Path);
        Assert.True(access.HttpOnly);
        Assert.True(refresh.HttpOnly);
        Assert.Equal(host.CookieSameSite, access.SameSite, ignoreCase: true);
        Assert.Equal(host.CookieSameSite, refresh.SameSite, ignoreCase: true);
    }

    private static async Task<List<RefreshToken>> RefreshRowsAsync(WebAuthTestHost host, string userId)
    {
        await using var db = host.OpenDb();
        return await db.RefreshTokens.AsNoTracking().Where(t => t.UserId == userId)
            .OrderBy(t => t.CreatedAt).ToListAsync();
    }

    private static string HashToken(string token)
        => Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(token)));

    private static string CreateJwt(WebAuthTestHost host, WebAuthIdentity identity, DateTime expiresUtc)
    {
        var key = new SymmetricSecurityKey(Encoding.UTF8.GetBytes(host.JwtSecret));
        var credentials = new SigningCredentials(key, SecurityAlgorithms.HmacSha256);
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
        var token = new JwtSecurityToken(host.JwtIssuer, host.JwtAudience, claims,
            notBefore: DateTime.UtcNow.AddMinutes(-15), expires: expiresUtc, signingCredentials: credentials);
        var raw = new JwtSecurityTokenHandler().WriteToken(token);
        host.TrackSensitive(raw);
        return raw;
    }

    // ── Tests ──────────────────────────────────────────────────────────────

    [Fact]
    public async Task CsrfBootstrap_RealHttp_IsRepeatableIssuesHttpOnlyCookieAndRejectsUnpairedTokens()
    {
        await using var host = await WebAuthTestHost.StartAsync(new("csrf-dev"));
        var admin = await host.ProvisionAsync("Admin");
        using var browser = host.CreateBrowser();

        var first = await browser.SendAsync(HttpMethod.Get, CsrfPath);
        Assert.Equal(HttpStatusCode.OK, first.StatusCode);
        AssertNoStore(first);
        AssertNoSensitiveResponseContent(first, host.JwtSecret, host.AiApiKey);
        AssertNoJwtInBody(first);
        using (var doc = JsonDocument.Parse(first.Body))
        {
            Assert.True(doc.RootElement.GetProperty("success").GetBoolean());
            Assert.False(string.IsNullOrWhiteSpace(doc.RootElement.GetProperty("data").GetProperty("csrfToken").GetString()));
        }
        var csrfCookie = Cookie(first, "MediScanWeb.Csrf");
        Assert.True(csrfCookie.HttpOnly);
        Assert.Equal("/", csrfCookie.Path);
        Assert.Equal("lax", csrfCookie.SameSite, ignoreCase: true);
        Assert.False(csrfCookie.Secure);
        Assert.Null(csrfCookie.Domain);
        Assert.True(csrfCookie.MaxAgeSeconds is null);
        Assert.False(string.IsNullOrWhiteSpace(csrfCookie.Value));

        // Repeat bootstrap with existing cookie: still 200 and usable. Antiforgery
        // may reuse the existing valid cookie without emitting a new Set-Cookie.
        var second = await browser.SendAsync(HttpMethod.Get, CsrfPath);
        Assert.Equal(HttpStatusCode.OK, second.StatusCode);
        AssertNoStore(second);
        var csrfCookie2 = FindCookie(second, "MediScanWeb.Csrf");
        if (csrfCookie2 != null)
        {
            Assert.True(csrfCookie2.HttpOnly);
            Assert.False(csrfCookie2.Secure);
        }
        var activeCsrfCookie = browser.Jar.Find("MediScanWeb.Csrf");
        Assert.NotNull(activeCsrfCookie);
        Assert.True(activeCsrfCookie!.HttpOnly);
        Assert.False(activeCsrfCookie.Secure);
        var tokenA = JsonDocument.Parse(second.Body).RootElement.GetProperty("data").GetProperty("csrfToken").GetString()!;
        host.TrackSensitive(tokenA);

        // Separate session's token cannot be paired with this session's cookie.
        using var other = host.CreateBrowser();
        var otherToken = await other.BootstrapCsrfAsync();

        using (var noCookie = host.CreateBrowser())
        {
            var missingCookie = await noCookie.SendAsync(HttpMethod.Post, LoginPath,
                new { email = admin.Email, password = admin.Password }, csrf: tokenA, useJar: false);
            Assert.Equal(HttpStatusCode.Forbidden, missingCookie.StatusCode);
            AssertNoStore(missingCookie);
            AssertNoSensitiveResponseContent(missingCookie, admin.Password, tokenA);
            Assert.Contains("Invalid or missing CSRF token.", missingCookie.Body, StringComparison.Ordinal);
            Assert.Empty(missingCookie.SetCookies);
        }

        var cookieOnly = await browser.SendAsync(HttpMethod.Post, LoginPath,
            new { email = admin.Email, password = admin.Password });
        Assert.Equal(HttpStatusCode.Forbidden, cookieOnly.StatusCode);
        AssertNoStore(cookieOnly);

        var headerOnly = await browser.SendAsync(HttpMethod.Post, LoginPath,
            new { email = admin.Email, password = admin.Password }, csrf: tokenA, useJar: false);
        Assert.Equal(HttpStatusCode.Forbidden, headerOnly.StatusCode);

        var tampered = await browser.SendAsync(HttpMethod.Post, LoginPath,
            new { email = admin.Email, password = admin.Password }, csrf: tokenA + "tampered");
        Assert.Equal(HttpStatusCode.Forbidden, tampered.StatusCode);
        Assert.DoesNotContain(admin.Email, tampered.Body, StringComparison.Ordinal);

        var crossSession = await browser.SendAsync(HttpMethod.Post, LoginPath,
            new { email = admin.Email, password = admin.Password }, csrf: otherToken);
        Assert.Equal(HttpStatusCode.Forbidden, crossSession.StatusCode);
        Assert.Equal(HttpStatusCode.Unauthorized, (await browser.SendAsync(HttpMethod.Get, MePath)).StatusCode);

        // Unknown anonymous token rejected on web unsafe endpoint.
        var unknown = await browser.SendAsync(HttpMethod.Post, LogoutPath, csrf: "not-a-real-csrf-token");
        Assert.Equal(HttpStatusCode.Forbidden, unknown.StatusCode);
        AssertNoSensitiveResponseContent(unknown);

        // Safe GET /me is not CSRF-blocked; it returns 401.
        using var anonymous = host.CreateBrowser();
        var anonymousMe = await anonymous.SendAsync(HttpMethod.Get, MePath);
        Assert.Equal(HttpStatusCode.Unauthorized, anonymousMe.StatusCode);
        AssertNoStore(anonymousMe);
        AssertNoSensitiveResponseContent(anonymousMe, host.JwtSecret);

        // Valid pair from the bootstrap is accepted for an unauthenticated web POST.
        var validLogout = await browser.SendAsync(HttpMethod.Post, LogoutPath, csrf: tokenA);
        Assert.Equal(HttpStatusCode.OK, validLogout.StatusCode);
        AssertNoStore(validLogout);
        Assert.Contains("Signed out.", validLogout.Body, StringComparison.Ordinal);

        host.AssertLogsDoNotContainSecrets();
    }

    [Fact]
    public async Task WebLogin_RealHttp_AdminGetsHttpOnlyCookiesAndRestoresSessionWithoutTokenLeakage()
    {
        await using var host = await WebAuthTestHost.StartAsync(new("login-dev", JwtExpiryMinutes: 7, RefreshTokenExpiryDays: 2));
        var admin = await host.ProvisionAsync("Admin");
        using var browser = host.CreateBrowser();
        var preLoginCsrf = await browser.BootstrapCsrfAsync();

        var login = await browser.LoginWebAsync(admin, preLoginCsrf);
        Assert.Equal(HttpStatusCode.OK, login.StatusCode);
        AssertNoStore(login);
        AssertNoJwtInBody(login);
        using (var doc = JsonDocument.Parse(login.Body))
        {
            var root = doc.RootElement;
            Assert.True(root.GetProperty("success").GetBoolean());
            Assert.Equal("Login successful.", root.GetProperty("message").GetString());
            var data = root.GetProperty("data");
            Assert.Equal("", data.GetProperty("accessToken").GetString());
            Assert.Equal("", data.GetProperty("refreshToken").GetString());
            Assert.Equal(admin.Id, data.GetProperty("user").GetProperty("id").GetString());
            Assert.Equal("Admin", data.GetProperty("user").GetProperty("role").GetString());
            Assert.Equal(admin.Email, data.GetProperty("user").GetProperty("email").GetString());
            Assert.True(data.TryGetProperty("expiresAt", out _));
        }

        var access = Cookie(login, "MediScanWeb.AccessToken");
        var refresh = Cookie(login, "MediScanWeb.RefreshToken");
        AssertCookieAttributes(access, "/", "lax", secure: false, maxAgeSeconds: 7 * 60);
        AssertCookieAttributes(refresh, "/api/v1/auth/web", "lax", secure: false, maxAgeSeconds: 2 * 24 * 60 * 60);
        // HttpOnly cookies are not readable from JS, and tokens are absent from JSON.
        AssertNoSensitiveResponseContent(login, admin.Password, access.Value, refresh.Value, preLoginCsrf, host.JwtSecret, host.AiApiKey);

        // Refresh token is stored only as a SHA-256 hash.
        var rows = await RefreshRowsAsync(host, admin.Id);
        var row = Assert.Single(rows);
        Assert.Equal(HashToken(refresh.Value), row.Token);
        Assert.NotEqual(refresh.Value, row.Token);
        Assert.Null(row.RevokedAt);
        Assert.False(string.IsNullOrEmpty(row.SecurityStamp));

        // /me restores the session from the HttpOnly cookie.
        var me = await browser.SendAsync(HttpMethod.Get, MePath);
        Assert.Equal(HttpStatusCode.OK, me.StatusCode);
        AssertNoStore(me);
        AssertNoJwtInBody(me);
        Assert.Empty(me.SetCookies);
        using (var doc = JsonDocument.Parse(me.Body))
        {
            var data = doc.RootElement.GetProperty("data");
            Assert.Equal(admin.Id, data.GetProperty("id").GetString());
            Assert.Equal(admin.Email, data.GetProperty("email").GetString());
            Assert.Equal("Admin", data.GetProperty("role").GetString());
        }
        AssertNoSensitiveResponseContent(me, admin.Password, access.Value, refresh.Value, host.JwtSecret);

        // Session works for an actual admin route.
        var stats = await browser.SendAsync(HttpMethod.Get, AdminStatsPath);
        Assert.Equal(HttpStatusCode.OK, stats.StatusCode);
        using (var doc = JsonDocument.Parse(stats.Body))
            Assert.True(doc.RootElement.GetProperty("success").GetBoolean());

        // After login, the pre-login CSRF token no longer validates because the
        // identity changed. This is the server contract the frontend must honor.
        var staleLogout = await browser.SendAsync(HttpMethod.Post, LogoutPath, csrf: preLoginCsrf);
        Assert.Equal(HttpStatusCode.Forbidden, staleLogout.StatusCode);
        Assert.Contains("Invalid or missing CSRF token.", staleLogout.Body, StringComparison.Ordinal);
        var stillMe = await browser.SendAsync(HttpMethod.Get, MePath);
        Assert.Equal(HttpStatusCode.OK, stillMe.StatusCode);

        host.AssertLogsDoNotContainSecrets();
    }

    [Fact]
    public async Task WebLogin_RealHttp_RejectsNonAdminAndInvalidCredentialsWithoutUsableSession()
    {
        await using var host = await WebAuthTestHost.StartAsync(new("login-deny"));
        var admin = await host.ProvisionAsync("Admin");
        var doctor = await host.ProvisionAsync("Doctor");
        var user = await host.ProvisionAsync("User");

        foreach (var denied in new[] { user, doctor })
        {
            using var browser = host.CreateBrowser();
            var csrf = await browser.BootstrapCsrfAsync();
            var login = await browser.LoginWebAsync(denied, csrf);
            Assert.Equal(HttpStatusCode.Forbidden, login.StatusCode);
            AssertNoStore(login);
            AssertNoJwtInBody(login);
            Assert.Contains("Admin access required.", login.Body, StringComparison.Ordinal);
            AssertNoSensitiveResponseContent(login, denied.Password, csrf, host.JwtSecret);
            Assert.Null(FindCookie(login, "MediScanWeb.AccessToken"));
            Assert.Null(FindCookie(login, "MediScanWeb.RefreshToken"));
            Assert.False(browser.Jar.Contains("MediScanWeb.AccessToken"));
            Assert.False(browser.Jar.Contains("MediScanWeb.RefreshToken"));

            var me = await browser.SendAsync(HttpMethod.Get, MePath);
            Assert.Equal(HttpStatusCode.Unauthorized, me.StatusCode);

            // The freshly issued refresh token is revoked before returning 403.
            var rows = await RefreshRowsAsync(host, denied.Id);
            var row = Assert.Single(rows);
            Assert.NotNull(row.RevokedAt);
            Assert.True(row.Token.Length == 64);
            Assert.NotEqual(denied.Password, row.Token);
        }

        // Invalid password and unknown email produce the same controlled body.
        using (var browser = host.CreateBrowser())
        {
            var csrf = await browser.BootstrapCsrfAsync();
            var badPassword = await browser.SendAsync(HttpMethod.Post, LoginPath,
                new { email = admin.Email, password = "Wrong-" + Guid.NewGuid().ToString("N") }, csrf: csrf);
            Assert.Equal(HttpStatusCode.Unauthorized, badPassword.StatusCode);
            AssertNoStore(badPassword);
            Assert.Contains("Invalid email or password.", badPassword.Body, StringComparison.Ordinal);
            AssertNoSensitiveResponseContent(badPassword, admin.Password, csrf, host.JwtSecret);
            AssertNoAuthCookies(badPassword, browser);

            var unknown = await browser.SendAsync(HttpMethod.Post, LoginPath,
                new { email = $"missing-{Guid.NewGuid():N}@test.local", password = admin.Password }, csrf: csrf);
            Assert.Equal(HttpStatusCode.Unauthorized, unknown.StatusCode);
            Assert.Equal(badPassword.Body, unknown.Body);
            AssertNoSensitiveResponseContent(unknown, admin.Password, csrf, host.JwtSecret);
            AssertNoAuthCookies(unknown, browser);
            var me = await browser.SendAsync(HttpMethod.Get, MePath);
            Assert.Equal(HttpStatusCode.Unauthorized, me.StatusCode);
        }
        Assert.Empty(await RefreshRowsAsync(host, admin.Id));
        Assert.NotNull(Assert.Single(await RefreshRowsAsync(host, user.Id)).RevokedAt);
        Assert.NotNull(Assert.Single(await RefreshRowsAsync(host, doctor.Id)).RevokedAt);

        host.AssertLogsDoNotContainSecrets();

        static void AssertNoAuthCookies(WebAuthResponse response, WebAuthBrowser browser)
        {
            Assert.Null(FindCookie(response, "MediScanWeb.AccessToken"));
            Assert.Null(FindCookie(response, "MediScanWeb.RefreshToken"));
            Assert.False(browser.Jar.Contains("MediScanWeb.AccessToken"));
            Assert.False(browser.Jar.Contains("MediScanWeb.RefreshToken"));
        }
    }

    [Fact]
    public async Task WebMe_RealHttp_RejectsMissingInvalidExpiredAndStampInvalidatedAccessCookies()
    {
        await using var host = await WebAuthTestHost.StartAsync(new("me-validation"));
        var admin = await host.ProvisionAsync("Admin");
        using var browser = host.CreateBrowser();
        _ = await browser.LoginWebSessionAsync(admin);
        Assert.Equal(HttpStatusCode.OK, (await browser.SendAsync(HttpMethod.Get, MePath)).StatusCode);

        using (var anonymous = host.CreateBrowser())
        {
            var anon = await anonymous.SendAsync(HttpMethod.Get, MePath);
            Assert.Equal(HttpStatusCode.Unauthorized, anon.StatusCode);
            AssertNoStore(anon);
            Assert.Empty(anon.SetCookies);
            AssertNoSensitiveResponseContent(anon, host.JwtSecret);
        }

        // Malformed cookie value.
        var invalid = await browser.SendAsync(HttpMethod.Get, MePath,
            cookieOverride: $"MediScanWeb.AccessToken=not.a.jwt", applyCookies: false);
        Assert.Equal(HttpStatusCode.Unauthorized, invalid.StatusCode);
        AssertNoStore(invalid);
        AssertNoSensitiveResponseContent(invalid, host.JwtSecret);

        // Expired JWT signed by this host's key is rejected.
        var expiredJwt = CreateJwt(host, admin, DateTime.UtcNow.AddMinutes(-2));
        var expired = await browser.SendAsync(HttpMethod.Get, MePath,
            cookieOverride: $"MediScanWeb.AccessToken={expiredJwt}", applyCookies: false);
        Assert.Equal(HttpStatusCode.Unauthorized, expired.StatusCode);
        AssertNoStore(expired);
        AssertNoSensitiveResponseContent(expired, expiredJwt, host.JwtSecret);
        var expiredBearer = await browser.SendAsync(HttpMethod.Get, MePath,
            bearer: expiredJwt, useJar: false, applyCookies: false);
        Assert.Equal(HttpStatusCode.Unauthorized, expiredBearer.StatusCode);
        AssertNoStore(expiredBearer);

        // A token signed with a different runtime key is rejected.
        var wrongKeyHost = new WebAuthTestHost(new("me-wrongkey"));
        try
        {
            var wrongKeyJwt = CreateJwt(wrongKeyHost, admin, DateTime.UtcNow.AddMinutes(5));
            var wrong = await browser.SendAsync(HttpMethod.Get, MePath,
                cookieOverride: $"MediScanWeb.AccessToken={wrongKeyJwt}", applyCookies: false);
            Assert.Equal(HttpStatusCode.Unauthorized, wrong.StatusCode);
            AssertNoSensitiveResponseContent(wrong, wrongKeyJwt, host.JwtSecret, wrongKeyHost.JwtSecret);
        }
        finally
        {
            await wrongKeyHost.DisposeAsync();
        }

        // Rotating the user's security stamp invalidates the existing access cookie.
        var rotatedStamp = Guid.NewGuid().ToString("N");
        await using (var db = host.OpenDb())
        {
            await db.Users.Where(u => u.Id == admin.Id).ExecuteUpdateAsync(u =>
                u.SetProperty(x => x.SecurityStamp, rotatedStamp));
        }
        var stale = await browser.SendAsync(HttpMethod.Get, MePath);
        Assert.Equal(HttpStatusCode.Unauthorized, stale.StatusCode);
        AssertNoStore(stale);

        // The old refresh token is also rejected after the stamp change and its
        // cookie is cleared with a controlled response.
        var freshAnonymousCsrf = await browser.BootstrapCsrfAsync();
        var refresh = await browser.SendAsync(HttpMethod.Post, RefreshPath, csrf: freshAnonymousCsrf);
        Assert.Equal(HttpStatusCode.Unauthorized, refresh.StatusCode);
        AssertNoStore(refresh);
        Assert.Contains("Session invalidated. Sign in again.", refresh.Body, StringComparison.Ordinal);
        AssertNoSensitiveResponseContent(refresh, admin.Password, freshAnonymousCsrf, host.JwtSecret);
        AssertClearedAuthCookies(refresh, host);
        Assert.Equal(HttpStatusCode.Unauthorized, (await browser.SendAsync(HttpMethod.Get, MePath)).StatusCode);

        host.AssertLogsDoNotContainSecrets();
    }

    [Fact]
    public async Task WebCookieConfig_RealHttps_AppliesCustomNamesPathsSameSiteStrictSecureAndLifetimes()
    {
        await using var host = await WebAuthTestHost.StartAsync(new(
            "cookie-config",
            Https: true,
            JwtExpiryMinutes: 11,
            RefreshTokenExpiryDays: 3,
            CookieSameSite: "Strict",
            CookieSecure: true,
            AccessCookieName: "App8.Access",
            RefreshCookieName: "App8.Refresh",
            AccessCookiePath: "/api/v1",
            RefreshCookiePath: "/api/v1/auth/web"));
        var admin = await host.ProvisionAsync("Admin");
        using var browser = host.CreateBrowser();

        var csrfResponse = await browser.SendAsync(HttpMethod.Get, CsrfPath);
        Assert.Equal(HttpStatusCode.OK, csrfResponse.StatusCode);
        AssertNoStore(csrfResponse);
        var csrfCookie = Cookie(csrfResponse, "MediScanWeb.Csrf");
        Assert.True(csrfCookie.HttpOnly);
        Assert.True(csrfCookie.Secure);
        Assert.Equal("Strict", csrfCookie.SameSite, ignoreCase: true);
        Assert.Equal("/", csrfCookie.Path);
        var csrf = JsonDocument.Parse(csrfResponse.Body).RootElement
            .GetProperty("data").GetProperty("csrfToken").GetString()!;
        host.TrackSensitive(csrf);

        var login = await browser.LoginWebAsync(admin, csrf);
        Assert.Equal(HttpStatusCode.OK, login.StatusCode);
        var access = Cookie(login, "App8.Access");
        var refresh = Cookie(login, "App8.Refresh");
        AssertCookieAttributes(access, "/api/v1", "Strict", secure: true, maxAgeSeconds: 11 * 60);
        AssertCookieAttributes(refresh, "/api/v1/auth/web", "Strict", secure: true, maxAgeSeconds: 3 * 24 * 60 * 60);
        AssertNoSensitiveResponseContent(login, admin.Password, access.Value, refresh.Value, csrf, host.JwtSecret);

        // Custom access cookie path covers /api/v1/auth/web/me and admin routes.
        var me = await browser.SendAsync(HttpMethod.Get, MePath);
        Assert.Equal(HttpStatusCode.OK, me.StatusCode);
        AssertNoStore(me);
        Assert.Equal(HttpStatusCode.OK, (await browser.SendAsync(HttpMethod.Get, AdminStatsPath)).StatusCode);

        // Clearing expires both configured custom paths and legacy default paths.
        var authenticatedCsrf = await browser.BootstrapCsrfAsync();
        var logout = await browser.SendAsync(HttpMethod.Post, LogoutPath, csrf: authenticatedCsrf);
        Assert.Equal(HttpStatusCode.OK, logout.StatusCode);
        Assert.Equal(HttpStatusCode.Unauthorized, (await browser.SendAsync(HttpMethod.Get, MePath)).StatusCode);
        var cleared = logout.SetCookies.Where(c => c.Name is "App8.Access" or "App8.Refresh").ToList();
        Assert.Contains(cleared, c => c.Name == "App8.Access" && c.Path == "/api/v1" && c.IsExpiring && c.Secure && c.HttpOnly && string.Equals(c.SameSite, "Strict", StringComparison.OrdinalIgnoreCase));
        Assert.Contains(cleared, c => c.Name == "App8.Refresh" && c.Path == "/api/v1/auth/web" && c.IsExpiring && c.Secure && c.HttpOnly && string.Equals(c.SameSite, "Strict", StringComparison.OrdinalIgnoreCase));
        Assert.Contains(cleared, c => c.Name == "App8.Access" && c.Path == "/" && c.IsExpiring);
        Assert.Contains(cleared, c => c.Name == "App8.Refresh" && c.Path == "/api/v1/auth/web" && c.IsExpiring);

        host.AssertLogsDoNotContainSecrets();
    }

    [Fact]
    public async Task ProductionHost_RealHttps_IssuesSecureCookiesEnforcesCsrfAndCorsExplicitOrigins()
    {
        await using var host = await WebAuthTestHost.StartAsync(new(
            "prod-https",
            Production: true,
            JwtExpiryMinutes: 15,
            RefreshTokenExpiryDays: 2,
            CookieSameSite: "Lax",
            AllowedOrigins: ["https://admin.example.test", "https://second.example.test"]));
        var admin = await host.ProvisionAsync("Admin");
        using var browser = host.CreateBrowser();
        var allowedOrigin = "https://admin.example.test";
        var untrustedOrigin = "https://evil.example.test";

        // Credentialed CORS for explicit configured origin.
        var csrfResponse = await browser.SendAsync(HttpMethod.Get, CsrfPath, origin: allowedOrigin);
        Assert.Equal(HttpStatusCode.OK, csrfResponse.StatusCode);
        AssertNoStore(csrfResponse);
        Assert.Equal(allowedOrigin, csrfResponse.Header("Access-Control-Allow-Origin"));
        Assert.Equal("true", csrfResponse.Header("Access-Control-Allow-Credentials"));
        var csrfCookie = Cookie(csrfResponse, "MediScanWeb.Csrf");
        Assert.True(csrfCookie.HttpOnly);
        Assert.True(csrfCookie.Secure);
        Assert.Equal("lax", csrfCookie.SameSite, ignoreCase: true);
        Assert.Equal("/", csrfCookie.Path);

        // Untrusted origin receives no credentialed CORS headers.
        using (var untrusted = host.CreateBrowser())
        {
            var rejectedOrigin = await untrusted.SendAsync(HttpMethod.Get, CsrfPath, origin: untrustedOrigin);
            Assert.Equal(HttpStatusCode.OK, rejectedOrigin.StatusCode);
            Assert.Null(rejectedOrigin.Header("Access-Control-Allow-Origin"));
            Assert.Null(rejectedOrigin.Header("Access-Control-Allow-Credentials"));

            var preflight = await untrusted.SendAsync(HttpMethod.Options, LoginPath, origin: untrustedOrigin,
                extraHeaders: new Dictionary<string, string>
                {
                    ["Access-Control-Request-Method"] = "POST",
                    ["Access-Control-Request-Headers"] = "content-type,x-csrf-token",
                });
            Assert.Null(preflight.Header("Access-Control-Allow-Origin"));
            Assert.Null(preflight.Header("Access-Control-Allow-Credentials"));
        }

        using (var preflightBrowser = host.CreateBrowser())
        {
            var preflight = await preflightBrowser.SendAsync(HttpMethod.Options, LoginPath, origin: allowedOrigin,
                extraHeaders: new Dictionary<string, string>
                {
                    ["Access-Control-Request-Method"] = "POST",
                    ["Access-Control-Request-Headers"] = "content-type,x-csrf-token",
                });
            Assert.True(preflight.StatusCode is HttpStatusCode.NoContent or HttpStatusCode.OK);
            Assert.Equal(allowedOrigin, preflight.Header("Access-Control-Allow-Origin"));
            Assert.Equal("true", preflight.Header("Access-Control-Allow-Credentials"));
            Assert.Contains("POST", preflight.Header("Access-Control-Allow-Methods") ?? "", StringComparison.OrdinalIgnoreCase);
            var allowHeaders = preflight.Header("Access-Control-Allow-Headers") ?? "";
            Assert.Contains("x-csrf-token", allowHeaders, StringComparison.OrdinalIgnoreCase);
            Assert.DoesNotContain("*", preflight.Header("Access-Control-Allow-Origin") ?? "", StringComparison.Ordinal);
        }

        // Missing Origin/Referer does not bypass CSRF; valid token still works.
        var token = await browser.BootstrapCsrfAsync();
        var noOriginLogin = await browser.LoginWebAsync(admin, token);
        Assert.Equal(HttpStatusCode.OK, noOriginLogin.StatusCode);
        AssertNoStore(noOriginLogin);
        AssertNoJwtInBody(noOriginLogin);
        var access = Cookie(noOriginLogin, "MediScanWeb.AccessToken");
        var refresh = Cookie(noOriginLogin, "MediScanWeb.RefreshToken");
        AssertCookieAttributes(access, "/", "lax", secure: true, maxAgeSeconds: 15 * 60);
        AssertCookieAttributes(refresh, "/api/v1/auth/web", "lax", secure: true, maxAgeSeconds: 2 * 24 * 60 * 60);
        AssertNoSensitiveResponseContent(noOriginLogin, admin.Password, access.Value, refresh.Value, token, host.JwtSecret, host.AiApiKey);

        var adminToken = await browser.BootstrapCsrfAsync();
        var target = await host.ProvisionAsync("User");

        // Cookie-authenticated unsafe write requires CSRF regardless of Origin/Referer.
        var noCsrf = await browser.SendAsync(HttpMethod.Patch, $"/api/v1/admin/users/{target.Id}",
            new { isActive = false }, origin: allowedOrigin, referer: allowedOrigin + "/users");
        Assert.Equal(HttpStatusCode.Forbidden, noCsrf.StatusCode);
        Assert.Equal(allowedOrigin, noCsrf.Header("Access-Control-Allow-Origin"));
        Assert.Equal("true", noCsrf.Header("Access-Control-Allow-Credentials"));
        Assert.Contains("CSRF", noCsrf.Body, StringComparison.OrdinalIgnoreCase);
        Assert.True(await UserIsActiveAsync(host, target.Id));

        // Missing Origin/Referer does not exempt a cookie-authenticated write
        // from CSRF validation.
        var noCsrfNoOrigin = await browser.SendAsync(HttpMethod.Patch, $"/api/v1/admin/users/{target.Id}",
            new { isActive = false });
        Assert.Equal(HttpStatusCode.Forbidden, noCsrfNoOrigin.StatusCode);
        Assert.Contains("CSRF", noCsrfNoOrigin.Body, StringComparison.OrdinalIgnoreCase);
        Assert.True(await UserIsActiveAsync(host, target.Id));

        // Untrusted Origin with valid CSRF is still not granted CORS read access;
        // CSRF validation itself is token-based, not Origin-based.
        var untrustedWithToken = await browser.SendAsync(HttpMethod.Patch, $"/api/v1/admin/users/{target.Id}",
            new { isActive = true }, csrf: adminToken, origin: untrustedOrigin);
        Assert.Equal(HttpStatusCode.OK, untrustedWithToken.StatusCode);
        Assert.Null(untrustedWithToken.Header("Access-Control-Allow-Origin"));

        var valid = await browser.SendAsync(HttpMethod.Patch, $"/api/v1/admin/users/{target.Id}",
            new { isActive = true }, csrf: adminToken, origin: allowedOrigin, referer: allowedOrigin + "/users");
        Assert.Equal(HttpStatusCode.OK, valid.StatusCode);
        Assert.Equal(allowedOrigin, valid.Header("Access-Control-Allow-Origin"));
        Assert.Equal("true", valid.Header("Access-Control-Allow-Credentials"));
        AssertNoSensitiveResponseContent(valid, admin.Password, adminToken, target.Password, host.JwtSecret);

        var me = await browser.SendAsync(HttpMethod.Get, MePath, origin: allowedOrigin);
        Assert.Equal(HttpStatusCode.OK, me.StatusCode);
        AssertNoStore(me);
        Assert.Equal(allowedOrigin, me.Header("Access-Control-Allow-Origin"));

        host.AssertLogsDoNotContainSecrets();
    }

    [Fact]
    public async Task WebCsrf_AfterAuthentication_RequiresValidTokenForMutationsAndNeverBypassesRefreshOrLogout()
    {
        await using var host = await WebAuthTestHost.StartAsync(new("csrf-authenticated"));
        var admin = await host.ProvisionAsync("Admin");
        var otherAdmin = await host.ProvisionAsync("Admin");
        var target = await host.ProvisionAsync("User");
        using var browser = host.CreateBrowser();
        var preLoginCsrf = await browser.BootstrapCsrfAsync();
        var login = await browser.LoginWebAsync(admin, preLoginCsrf);
        Assert.Equal(HttpStatusCode.OK, login.StatusCode);
        var adminCsrf = await browser.BootstrapCsrfAsync();
        var authCsrfCookie = browser.Jar.Find("MediScanWeb.Csrf");
        Assert.NotNull(authCsrfCookie);

        // Stale pre-login token rejected after login.
        var stale = await browser.SendAsync(HttpMethod.Patch, $"/api/v1/admin/users/{target.Id}",
            new { isActive = false }, csrf: preLoginCsrf);
        Assert.Equal(HttpStatusCode.Forbidden, stale.StatusCode);
        Assert.Contains("Invalid or missing CSRF token.", stale.Body, StringComparison.Ordinal);
        Assert.True(await UserIsActiveAsync(host, target.Id));

        // Missing / invalid tokens rejected; no state changes.
        var missing = await browser.SendAsync(HttpMethod.Patch, $"/api/v1/admin/users/{target.Id}",
            new { isActive = false });
        Assert.Equal(HttpStatusCode.Forbidden, missing.StatusCode);
        var invalid = await browser.SendAsync(HttpMethod.Patch, $"/api/v1/admin/users/{target.Id}",
            new { isActive = false }, csrf: adminCsrf + "x");
        Assert.Equal(HttpStatusCode.Forbidden, invalid.StatusCode);
        Assert.True(await UserIsActiveAsync(host, target.Id));

        // Token from a different admin session/cookie jar is rejected.
        using var otherBrowser = host.CreateBrowser();
        var otherCsrf = await otherBrowser.LoginWebSessionAsync(otherAdmin);
        var crossUser = await browser.SendAsync(HttpMethod.Patch, $"/api/v1/admin/users/{target.Id}",
            new { isActive = false }, csrf: otherCsrf);
        Assert.Equal(HttpStatusCode.Forbidden, crossUser.StatusCode);
        Assert.True(await UserIsActiveAsync(host, target.Id));

        // A token/cookie pair from another jar without that jar's auth cookie mismatches.
        var mismatchedCookieOverride = browser.Jar.CookieHeaderFor($"/api/v1/admin/users/{target.Id}", host.IsHttps)
            .Replace($"MediScanWeb.Csrf={authCsrfCookie!.Value}", $"MediScanWeb.Csrf={otherBrowser.Jar.Find("MediScanWeb.Csrf")!.Value}", StringComparison.Ordinal);
        var mismatched = await browser.SendAsync(HttpMethod.Patch, $"/api/v1/admin/users/{target.Id}",
            new { isActive = false }, csrf: otherCsrf, cookieOverride: mismatchedCookieOverride, applyCookies: false);
        Assert.Equal(HttpStatusCode.Forbidden, mismatched.StatusCode);
        Assert.True(await UserIsActiveAsync(host, target.Id));

        // Valid token+cookie pair performs the admin mutation.
        var valid = await browser.SendAsync(HttpMethod.Patch, $"/api/v1/admin/users/{target.Id}",
            new { isActive = false }, csrf: adminCsrf);
        Assert.Equal(HttpStatusCode.OK, valid.StatusCode);
        AssertNoSensitiveResponseContent(valid, admin.Password, adminCsrf, target.Password, host.JwtSecret);
        Assert.False(await UserIsActiveAsync(host, target.Id));

        // Invalid CSRF on refresh/logout cannot rotate or revoke tokens.
        var before = await RefreshRowsAsync(host, admin.Id);
        var beforeSnapshot = before.Select(t => (t.Token, t.RevokedAt, t.ReplacedByToken)).ToList();
        var badRefresh = await browser.SendAsync(HttpMethod.Post, RefreshPath, csrf: "bad-csrf");
        Assert.Equal(HttpStatusCode.Forbidden, badRefresh.StatusCode);
        Assert.Empty(badRefresh.SetCookies);
        var badLogout = await browser.SendAsync(HttpMethod.Post, LogoutPath, csrf: adminCsrf + "bad");
        Assert.Equal(HttpStatusCode.Forbidden, badLogout.StatusCode);
        Assert.Empty(badLogout.SetCookies);
        var after = await RefreshRowsAsync(host, admin.Id);
        Assert.Equal(beforeSnapshot, after.Select(t => (t.Token, t.RevokedAt, t.ReplacedByToken)).ToList());
        Assert.Equal(HttpStatusCode.OK, (await browser.SendAsync(HttpMethod.Get, MePath)).StatusCode);

        // Invalid CSRF for refresh while authenticated also leaves session intact.
        var badRefreshNoCsrf = await browser.SendAsync(HttpMethod.Post, RefreshPath);
        Assert.Equal(HttpStatusCode.Forbidden, badRefreshNoCsrf.StatusCode);
        Assert.Empty(badRefreshNoCsrf.SetCookies);
        Assert.Equal(HttpStatusCode.OK, (await browser.SendAsync(HttpMethod.Get, MePath)).StatusCode);
        Assert.Equal(beforeSnapshot, (await RefreshRowsAsync(host, admin.Id)).Select(t => (t.Token, t.RevokedAt, t.ReplacedByToken)).ToList());

        // Bootstrap stays available and authenticated.
        var bootstrap = await browser.SendAsync(HttpMethod.Get, CsrfPath);
        Assert.Equal(HttpStatusCode.OK, bootstrap.StatusCode);
        AssertNoStore(bootstrap);

        host.AssertLogsDoNotContainSecrets();
    }

    private static async Task<bool> UserIsActiveAsync(WebAuthTestHost host, string userId)
    {
        await using var db = host.OpenDb();
        return await db.Users.AsNoTracking().Where(u => u.Id == userId).Select(u => u.IsActive).SingleAsync();
    }

    [Fact]
    public async Task WebCsrf_ExplicitBearerRetainsPrecedenceAndInvalidBearerIsNotReplacedByCookie()
    {
        await using var host = await WebAuthTestHost.StartAsync(new("bearer-precedence"));
        var admin = await host.ProvisionAsync("Admin");
        var otherAdmin = await host.ProvisionAsync("Admin");
        var target = await host.ProvisionAsync("User");
        var writeTarget = await host.ProvisionAsync("User");
        using var browser = host.CreateBrowser();
        _ = await browser.LoginWebSessionAsync(admin);
        var adminCsrf = await browser.BootstrapCsrfAsync();

        // Invalid explicit Authorization fails authentication; cookie is not promoted.
        var invalidBearer = await browser.SendAsync(HttpMethod.Get, MePath, bearer: "invalid-bearer-token");
        Assert.Equal(HttpStatusCode.Unauthorized, invalidBearer.StatusCode);
        AssertNoStore(invalidBearer);
        AssertNoSensitiveResponseContent(invalidBearer, host.JwtSecret);
        Assert.Equal(HttpStatusCode.Unauthorized,
            (await browser.SendAsync(HttpMethod.Patch, $"/api/v1/admin/users/{writeTarget.Id}",
                new { isActive = false }, csrf: adminCsrf, bearer: "invalid-bearer-token")).StatusCode);
        Assert.True(await UserIsActiveAsync(host, writeTarget.Id));

        // Valid Bearer for another admin takes precedence over this admin's cookie.
        using var mobile = host.CreateBrowser();
        var mobileLogin = await mobile.SendAsync(HttpMethod.Post, MobileLoginPath,
            new { email = otherAdmin.Email, password = otherAdmin.Password });
        Assert.Equal(HttpStatusCode.OK, mobileLogin.StatusCode);
        Assert.Empty(mobileLogin.SetCookies);
        using var mobileDoc = JsonDocument.Parse(mobileLogin.Body);
        var otherAccess = mobileDoc.RootElement.GetProperty("data").GetProperty("accessToken").GetString()!;
        Assert.False(string.IsNullOrWhiteSpace(otherAccess));
        host.TrackSensitive(otherAccess);

        // The other admin's Bearer token authorizes the write without CSRF.
        var bearerWrite = await browser.SendAsync(HttpMethod.Patch, $"/api/v1/admin/users/{writeTarget.Id}",
            new { isActive = false }, bearer: otherAccess);
        Assert.Equal(HttpStatusCode.OK, bearerWrite.StatusCode);
        Assert.False(await UserIsActiveAsync(host, writeTarget.Id));
        await using (var db = host.OpenDb())
        {
            var audit = await db.AuditLogs.AsNoTracking()
                .Where(a => a.Action == "Admin.UpdateUserStatus" && a.EntityId == writeTarget.Id)
                .OrderByDescending(a => a.CreatedAt).FirstOrDefaultAsync();
            Assert.NotNull(audit);
            Assert.Equal(otherAdmin.Id, audit!.UserId);
        }

        // Valid User Bearer on /web/me returns the Bearer user's profile, not the cookie admin.
        using var userBrowser = host.CreateBrowser();
        var userLogin = await userBrowser.SendAsync(HttpMethod.Post, MobileLoginPath,
            new { email = target.Email, password = target.Password });
        Assert.Equal(HttpStatusCode.OK, userLogin.StatusCode);
        using var userDoc = JsonDocument.Parse(userLogin.Body);
        var userAccess = userDoc.RootElement.GetProperty("data").GetProperty("accessToken").GetString()!;
        host.TrackSensitive(userAccess);
        var precedenceMe = await browser.SendAsync(HttpMethod.Get, MePath, bearer: userAccess);
        Assert.Equal(HttpStatusCode.OK, precedenceMe.StatusCode);
        using var precedenceDoc = JsonDocument.Parse(precedenceMe.Body);
        Assert.Equal(target.Id, precedenceDoc.RootElement.GetProperty("data").GetProperty("id").GetString());
        Assert.Equal("User", precedenceDoc.RootElement.GetProperty("data").GetProperty("role").GetString());

        // User Bearer cannot use cookie Admin role for an admin write.
        var forbidden = await browser.SendAsync(HttpMethod.Patch, $"/api/v1/admin/users/{writeTarget.Id}",
            new { isActive = true }, bearer: userAccess);
        Assert.Equal(HttpStatusCode.Forbidden, forbidden.StatusCode);
        Assert.False(await UserIsActiveAsync(host, writeTarget.Id));

        host.AssertLogsDoNotContainSecrets();
    }

    [Fact]
    public async Task WebRefresh_RealHttp_RotatesCookiesRejectsReuseAndClearsOnMissingOrInvalidRefresh()
    {
        await using var host = await WebAuthTestHost.StartAsync(new("refresh-lifecycle"));
        var admin = await host.ProvisionAsync("Admin");
        using var sessionA = host.CreateBrowser();
        var csrfA = await sessionA.LoginWebSessionAsync(admin);
        var originalAccess = sessionA.Jar.Find("MediScanWeb.AccessToken")!.Value;
        var originalRefresh = sessionA.Jar.Find("MediScanWeb.RefreshToken")!.Value;

        using var sessionB = host.CreateBrowser();
        _ = await sessionB.LoginWebSessionAsync(admin);
        var sessionBRefresh = sessionB.Jar.Find("MediScanWeb.RefreshToken")!.Value;

        var rotated = await sessionA.SendAsync(HttpMethod.Post, RefreshPath, csrf: csrfA);
        Assert.Equal(HttpStatusCode.OK, rotated.StatusCode);
        AssertNoStore(rotated);
        AssertNoJwtInBody(rotated);
        using (var doc = JsonDocument.Parse(rotated.Body))
        {
            Assert.Equal("", doc.RootElement.GetProperty("data").GetProperty("accessToken").GetString());
            Assert.Equal("", doc.RootElement.GetProperty("data").GetProperty("refreshToken").GetString());
            Assert.Equal(admin.Id, doc.RootElement.GetProperty("data").GetProperty("user").GetProperty("id").GetString());
        }
        var rotatedAccess = Cookie(rotated, "MediScanWeb.AccessToken");
        var rotatedRefresh = Cookie(rotated, "MediScanWeb.RefreshToken");
        Assert.NotEqual(originalAccess, rotatedAccess.Value);
        Assert.NotEqual(originalRefresh, rotatedRefresh.Value);
        AssertCookieAttributes(rotatedAccess, "/", "lax", secure: false, maxAgeSeconds: 5 * 60);
        AssertCookieAttributes(rotatedRefresh, "/api/v1/auth/web", "lax", secure: false, maxAgeSeconds: 24 * 60 * 60);
        AssertNoSensitiveResponseContent(rotated, admin.Password, originalRefresh, rotatedAccess.Value, rotatedRefresh.Value, csrfA, host.JwtSecret);

        // Updated cookie jar restores /me; old access cookie is stateless until expiry.
        var meAfter = await sessionA.SendAsync(HttpMethod.Get, MePath);
        Assert.Equal(HttpStatusCode.OK, meAfter.StatusCode);
        AssertNoStore(meAfter);
        var rows = await RefreshRowsAsync(host, admin.Id);
        var oldRow = rows.Single(t => t.Token == HashToken(originalRefresh));
        Assert.NotNull(oldRow.RevokedAt);
        Assert.Equal(HashToken(rotatedRefresh.Value), oldRow.ReplacedByToken);
        var newRow = rows.Single(t => t.Token == HashToken(rotatedRefresh.Value));
        Assert.Null(newRow.RevokedAt);
        Assert.NotEqual(rotatedRefresh.Value, newRow.Token);

        // Replaying the rotated-out refresh token triggers reuse detection and
        // revokes every active refresh token for this user.
        var replayCsrf = await sessionA.BootstrapCsrfAsync();
        var replayCookie = $"MediScanWeb.AccessToken={rotatedAccess.Value}; " +
                           $"MediScanWeb.Csrf={sessionA.Jar.Find("MediScanWeb.Csrf")!.Value}; " +
                           $"MediScanWeb.RefreshToken={originalRefresh}";
        var replay = await sessionA.SendAsync(HttpMethod.Post, RefreshPath, csrf: replayCsrf, cookieOverride: replayCookie, applyCookies: false);
        Assert.Equal(HttpStatusCode.Unauthorized, replay.StatusCode);
        AssertNoStore(replay);
        Assert.Contains("reuse", replay.Body, StringComparison.OrdinalIgnoreCase);
        Assert.Contains("Sign in again.", replay.Body, StringComparison.Ordinal);
        AssertNoSensitiveResponseContent(replay, admin.Password, originalRefresh, rotatedRefresh.Value, replayCsrf, host.JwtSecret);
        AssertClearedAuthCookies(replay, host);
        Assert.False(await ActiveRefreshTokensExistAsync(host, admin.Id));

        // Session B's still-cookie-valid refresh token is revoked by reuse detection.
        var csrfB = await sessionB.BootstrapCsrfAsync();
        var sessionBRefreshResult = await sessionB.SendAsync(HttpMethod.Post, RefreshPath, csrf: csrfB);
        Assert.Equal(HttpStatusCode.Unauthorized, sessionBRefreshResult.StatusCode);
        AssertNoStore(sessionBRefreshResult);
        Assert.Contains("expired or revoked", sessionBRefreshResult.Body, StringComparison.OrdinalIgnoreCase);
        AssertNoSensitiveResponseContent(sessionBRefreshResult, admin.Password, sessionBRefresh, csrfB, host.JwtSecret);
        AssertClearedAuthCookies(sessionBRefreshResult, host);

        // Missing refresh cookie: controlled 401 and clears both auth cookies.
        using (var missing = host.CreateBrowser())
        {
            var missingCsrf = await missing.BootstrapCsrfAsync();
            var missingRefresh = await missing.SendAsync(HttpMethod.Post, RefreshPath, csrf: missingCsrf);
            Assert.Equal(HttpStatusCode.Unauthorized, missingRefresh.StatusCode);
            AssertNoStore(missingRefresh);
            Assert.Contains("Missing refresh token.", missingRefresh.Body, StringComparison.Ordinal);
            AssertNoSensitiveResponseContent(missingRefresh, missingCsrf, host.JwtSecret);
            AssertClearedAuthCookies(missingRefresh, host);
        }

        // Invalid refresh cookie: controlled 401 and clears both auth cookies.
        using (var invalid = host.CreateBrowser())
        {
            var invalidCsrf = await invalid.BootstrapCsrfAsync();
            var invalidCookie = invalid.Jar.CookieHeaderFor(RefreshPath, host.IsHttps) +
                                "; MediScanWeb.RefreshToken=not-a-valid-refresh-token";
            var invalidRefresh = await invalid.SendAsync(HttpMethod.Post, RefreshPath, csrf: invalidCsrf,
                cookieOverride: invalidCookie, applyCookies: false);
            Assert.Equal(HttpStatusCode.Unauthorized, invalidRefresh.StatusCode);
            AssertNoStore(invalidRefresh);
            Assert.Contains("Invalid refresh token.", invalidRefresh.Body, StringComparison.Ordinal);
            AssertNoSensitiveResponseContent(invalidRefresh, invalidCsrf, host.JwtSecret);
            AssertClearedAuthCookies(invalidRefresh, host);

            var oversizedCookie = invalid.Jar.CookieHeaderFor(RefreshPath, host.IsHttps) +
                                  "; MediScanWeb.RefreshToken=" + new string('x', 300);
            var oversized = await invalid.SendAsync(HttpMethod.Post, RefreshPath, csrf: invalidCsrf,
                cookieOverride: oversizedCookie, applyCookies: false);
            Assert.Equal(HttpStatusCode.Unauthorized, oversized.StatusCode);
            AssertNoStore(oversized);
            Assert.Contains("Invalid refresh token.", oversized.Body, StringComparison.Ordinal);
            AssertNoSensitiveResponseContent(oversized, invalidCsrf, host.JwtSecret);
        }

        // Expired access cookie: the old authenticated CSRF token is rejected,
        // while a fresh anonymous CSRF pair refreshes successfully; the rotated
        // session must then fetch a new authenticated token for unsafe writes.
        var expiryAdmin = await host.ProvisionAsync("Admin");
        using var expiryBrowser = host.CreateBrowser();
        var authCsrfBeforeExpiry = await expiryBrowser.LoginWebSessionAsync(expiryAdmin);
        var preExpiryRow = Assert.Single(await RefreshRowsAsync(host, expiryAdmin.Id));
        expiryBrowser.Jar.Remove("MediScanWeb.AccessToken");
        var staleCsrfRefresh = await expiryBrowser.SendAsync(HttpMethod.Post, RefreshPath, csrf: authCsrfBeforeExpiry);
        Assert.Equal(HttpStatusCode.Forbidden, staleCsrfRefresh.StatusCode);
        AssertNoStore(staleCsrfRefresh);
        Assert.Contains("Invalid or missing CSRF token.", staleCsrfRefresh.Body, StringComparison.Ordinal);
        Assert.Empty(staleCsrfRefresh.SetCookies);
        Assert.Equal(preExpiryRow.RevokedAt, Assert.Single(await RefreshRowsAsync(host, expiryAdmin.Id)).RevokedAt);

        var anonymousCsrf = await expiryBrowser.BootstrapCsrfAsync();
        var refreshedAfterExpiry = await expiryBrowser.SendAsync(HttpMethod.Post, RefreshPath, csrf: anonymousCsrf);
        Assert.Equal(HttpStatusCode.OK, refreshedAfterExpiry.StatusCode);
        AssertNoStore(refreshedAfterExpiry);
        AssertNoJwtInBody(refreshedAfterExpiry);
        var expiryAccess = Cookie(refreshedAfterExpiry, "MediScanWeb.AccessToken");
        var expiryRefresh = Cookie(refreshedAfterExpiry, "MediScanWeb.RefreshToken");
        Assert.NotEqual(preExpiryRow.Token, HashToken(expiryRefresh.Value));
        AssertCookieAttributes(expiryAccess, "/", "lax", secure: false, maxAgeSeconds: 5 * 60);
        Assert.Equal(HttpStatusCode.OK, (await expiryBrowser.SendAsync(HttpMethod.Get, MePath)).StatusCode);

        // The anonymous token was bound to the pre-refresh identity and must be
        // rejected once the session is authenticated again.
        var staleAfterRefresh = await expiryBrowser.SendAsync(HttpMethod.Post, LogoutPath, csrf: anonymousCsrf);
        Assert.Equal(HttpStatusCode.Forbidden, staleAfterRefresh.StatusCode);
        Assert.Null(Assert.Single(await RefreshRowsAsync(host, expiryAdmin.Id),
            t => t.Token == HashToken(expiryRefresh.Value)).RevokedAt);
        Assert.Equal(HttpStatusCode.OK, (await expiryBrowser.SendAsync(HttpMethod.Get, MePath)).StatusCode);

        var freshAuthedCsrf = await expiryBrowser.BootstrapCsrfAsync();
        var logoutAfterRefresh = await expiryBrowser.SendAsync(HttpMethod.Post, LogoutPath, csrf: freshAuthedCsrf);
        Assert.Equal(HttpStatusCode.OK, logoutAfterRefresh.StatusCode);
        AssertNoStore(logoutAfterRefresh);
        AssertClearedAuthCookies(logoutAfterRefresh, host);
        Assert.Equal(HttpStatusCode.Unauthorized, (await expiryBrowser.SendAsync(HttpMethod.Get, MePath)).StatusCode);

        // Expired refresh token: controlled 401, cookie clearing, no rotation.
        var expiredAdmin = await host.ProvisionAsync("Admin");
        using var expiredBrowser = host.CreateBrowser();
        var expiredCsrf = await expiredBrowser.LoginWebSessionAsync(expiredAdmin);
        await using (var db = host.OpenDb())
        {
            await db.RefreshTokens.Where(t => t.UserId == expiredAdmin.Id)
                .ExecuteUpdateAsync(t => t.SetProperty(x => x.ExpiresAt, DateTime.UtcNow.AddMinutes(-1)));
        }
        var expiredRefresh = await expiredBrowser.SendAsync(HttpMethod.Post, RefreshPath, csrf: expiredCsrf);
        Assert.Equal(HttpStatusCode.Unauthorized, expiredRefresh.StatusCode);
        AssertNoStore(expiredRefresh);
        Assert.Contains("expired or revoked", expiredRefresh.Body, StringComparison.OrdinalIgnoreCase);
        AssertNoSensitiveResponseContent(expiredRefresh, expiredAdmin.Password, expiredCsrf, host.JwtSecret);
        AssertClearedAuthCookies(expiredRefresh, host);
        Assert.Null(Assert.Single(await RefreshRowsAsync(host, expiredAdmin.Id)).RevokedAt);

        host.AssertLogsDoNotContainSecrets();
    }

    private static async Task<bool> ActiveRefreshTokensExistAsync(WebAuthTestHost host, string userId)
    {
        await using var db = host.OpenDb();
        return await db.RefreshTokens.AsNoTracking().AnyAsync(t => t.UserId == userId && t.RevokedAt == null);
    }

    [Fact]
    public async Task WebLogout_RealHttp_RevokesRefreshClearsCookiesHandlesExpiredAccessAndDocumentsStatelessAccess()
    {
        await using var host = await WebAuthTestHost.StartAsync(new("logout-lifecycle"));
        var admin = await host.ProvisionAsync("Admin");
        using var browser = host.CreateBrowser();
        var csrf = await browser.LoginWebSessionAsync(admin);
        var savedAccess = browser.Jar.Find("MediScanWeb.AccessToken")!.Value;
        var savedRefresh = browser.Jar.Find("MediScanWeb.RefreshToken")!.Value;

        var logout = await browser.SendAsync(HttpMethod.Post, LogoutPath, csrf: csrf);
        Assert.Equal(HttpStatusCode.OK, logout.StatusCode);
        AssertNoStore(logout);
        Assert.Contains("Signed out.", logout.Body, StringComparison.Ordinal);
        AssertNoSensitiveResponseContent(logout, admin.Password, savedRefresh, csrf, host.JwtSecret);
        AssertClearedAuthCookies(logout, host);
        Assert.False(browser.Jar.Contains("MediScanWeb.AccessToken"));
        Assert.False(browser.Jar.Contains("MediScanWeb.RefreshToken"));
        var rows = await RefreshRowsAsync(host, admin.Id);
        Assert.NotNull(Assert.Single(rows).RevokedAt);

        // Post-logout API/refresh rejection using the cleared browser state.
        Assert.Equal(HttpStatusCode.Unauthorized, (await browser.SendAsync(HttpMethod.Get, MePath)).StatusCode);
        Assert.Equal(HttpStatusCode.Unauthorized, (await browser.SendAsync(HttpMethod.Get, AdminStatsPath)).StatusCode);
        var anonymousCsrf = await browser.BootstrapCsrfAsync();
        var missingAfterLogout = await browser.SendAsync(HttpMethod.Post, RefreshPath, csrf: anonymousCsrf);
        Assert.Equal(HttpStatusCode.Unauthorized, missingAfterLogout.StatusCode);
        Assert.Contains("Missing refresh token.", missingAfterLogout.Body, StringComparison.Ordinal);

        // Replaying the revoked refresh cookie is rejected; replaying the saved
        // access JWT succeeds until expiry because access JWTs are stateless.
        var replayedRefresh = await browser.SendAsync(HttpMethod.Post, RefreshPath, csrf: anonymousCsrf,
            cookieOverride: $"MediScanWeb.Csrf={browser.Jar.Find("MediScanWeb.Csrf")!.Value}; MediScanWeb.RefreshToken={savedRefresh}",
            applyCookies: false);
        Assert.Equal(HttpStatusCode.Unauthorized, replayedRefresh.StatusCode);
        Assert.Contains("expired or revoked", replayedRefresh.Body, StringComparison.OrdinalIgnoreCase);
        AssertNoSensitiveResponseContent(replayedRefresh, savedRefresh, anonymousCsrf, host.JwtSecret);

        var statelessAccess = await browser.SendAsync(HttpMethod.Get, MePath,
            cookieOverride: $"MediScanWeb.AccessToken={savedAccess}", applyCookies: false);
        Assert.Equal(HttpStatusCode.OK, statelessAccess.StatusCode);
        AssertNoJwtInBody(statelessAccess);

        // Expired-access logout simulation: dropping the access cookie makes the
        // request anonymous; the old authenticated CSRF token is rejected, then a
        // fresh anonymous CSRF pair allows logout to revoke the refresh cookie.
        var admin2 = await host.ProvisionAsync("Admin");
        using var expiredAccessBrowser = host.CreateBrowser();
        var authCsrf = await expiredAccessBrowser.LoginWebSessionAsync(admin2);
        var refresh2 = expiredAccessBrowser.Jar.Find("MediScanWeb.RefreshToken")!.Value;
        expiredAccessBrowser.Jar.Remove("MediScanWeb.AccessToken");
        var staleLogout = await expiredAccessBrowser.SendAsync(HttpMethod.Post, LogoutPath, csrf: authCsrf);
        Assert.Equal(HttpStatusCode.Forbidden, staleLogout.StatusCode);
        Assert.Contains("Invalid or missing CSRF token.", staleLogout.Body, StringComparison.Ordinal);
        var row2Before = Assert.Single(await RefreshRowsAsync(host, admin2.Id));
        Assert.Null(row2Before.RevokedAt);

        var anonymousCsrf2 = await expiredAccessBrowser.BootstrapCsrfAsync();
        var expiredAccessLogout = await expiredAccessBrowser.SendAsync(HttpMethod.Post, LogoutPath, csrf: anonymousCsrf2);
        Assert.Equal(HttpStatusCode.OK, expiredAccessLogout.StatusCode);
        AssertNoStore(expiredAccessLogout);
        Assert.Contains("Signed out.", expiredAccessLogout.Body, StringComparison.Ordinal);
        AssertClearedAuthCookies(expiredAccessLogout, host);
        var row2After = Assert.Single(await RefreshRowsAsync(host, admin2.Id));
        Assert.NotNull(row2After.RevokedAt);
        Assert.Equal(HashToken(refresh2), row2After.Token);

        // Missing refresh cookie still logs out and clears both auth cookies.
        var admin3 = await host.ProvisionAsync("Admin");
        using var missingRefreshBrowser = host.CreateBrowser();
        var csrf3 = await missingRefreshBrowser.LoginWebSessionAsync(admin3);
        missingRefreshBrowser.Jar.Remove("MediScanWeb.RefreshToken");
        var noRefreshLogout = await missingRefreshBrowser.SendAsync(HttpMethod.Post, LogoutPath, csrf: csrf3);
        Assert.Equal(HttpStatusCode.OK, noRefreshLogout.StatusCode);
        Assert.Contains("Signed out.", noRefreshLogout.Body, StringComparison.Ordinal);
        AssertClearedAuthCookies(noRefreshLogout, host);
        Assert.Equal(HttpStatusCode.Unauthorized, (await missingRefreshBrowser.SendAsync(HttpMethod.Get, MePath)).StatusCode);

        // Repeated logout is idempotent.
        var repeatedCsrf = await missingRefreshBrowser.BootstrapCsrfAsync();
        var repeated = await missingRefreshBrowser.SendAsync(HttpMethod.Post, LogoutPath, csrf: repeatedCsrf);
        Assert.Equal(HttpStatusCode.OK, repeated.StatusCode);
        Assert.Contains("Signed out.", repeated.Body, StringComparison.Ordinal);
        AssertClearedAuthCookies(repeated, host);
        AssertNoSensitiveResponseContent(repeated, admin3.Password, repeatedCsrf, host.JwtSecret);

        host.AssertLogsDoNotContainSecrets();
    }

    [Fact]
    public async Task MobileBearer_RealHttp_RemainsUnaffectedByWebCookiesAndCsrf()
    {
        await using var host = await WebAuthTestHost.StartAsync(new("mobile-bearer"));
        var admin = await host.ProvisionAsync("Admin");
        var user = await host.ProvisionAsync("User");
        using var mobile = host.CreateBrowser();

        // Existing mobile login contract: tokens in body, no cookies.
        var login = await mobile.SendAsync(HttpMethod.Post, MobileLoginPath,
            new { email = user.Email, password = user.Password });
        Assert.Equal(HttpStatusCode.OK, login.StatusCode);
        Assert.Empty(login.SetCookies);
        Assert.False(login.Body.Contains(user.Password, StringComparison.Ordinal));
        using var loginDoc = JsonDocument.Parse(login.Body);
        var access = loginDoc.RootElement.GetProperty("data").GetProperty("accessToken").GetString()!;
        var refresh = loginDoc.RootElement.GetProperty("data").GetProperty("refreshToken").GetString()!;
        Assert.False(string.IsNullOrWhiteSpace(access));
        Assert.False(string.IsNullOrWhiteSpace(refresh));
        host.TrackSensitive(access);
        host.TrackSensitive(refresh);

        // Mobile Bearer profile and unsafe write succeed without CSRF/cookies.
        var profile = await mobile.SendAsync(HttpMethod.Get, MobileProfilePath, bearer: access);
        Assert.Equal(HttpStatusCode.OK, profile.StatusCode);
        using (var doc = JsonDocument.Parse(profile.Body))
            Assert.Equal(user.Id, doc.RootElement.GetProperty("data").GetProperty("id").GetString());
        var updatedName = "APP-8 Mobile Updated " + Guid.NewGuid().ToString("N")[..8];
        var update = await mobile.SendAsync(HttpMethod.Put, MobileProfilePath,
            new { fullName = updatedName }, bearer: access);
        Assert.Equal(HttpStatusCode.OK, update.StatusCode);
        await using (var db = host.OpenDb())
            Assert.Equal(updatedName, await db.Users.AsNoTracking().Where(u => u.Id == user.Id).Select(u => u.FullName).SingleAsync());

        // Role boundary remains enforced for mobile User Bearer.
        var denied = await mobile.SendAsync(HttpMethod.Get, AdminStatsPath, bearer: access);
        Assert.Equal(HttpStatusCode.Forbidden, denied.StatusCode);
        var adminLogin = await mobile.SendAsync(HttpMethod.Post, MobileLoginPath,
            new { email = admin.Email, password = admin.Password });
        Assert.Equal(HttpStatusCode.OK, adminLogin.StatusCode);
        using var adminDoc = JsonDocument.Parse(adminLogin.Body);
        var adminAccess = adminDoc.RootElement.GetProperty("data").GetProperty("accessToken").GetString()!;
        host.TrackSensitive(adminAccess);
        Assert.Equal(HttpStatusCode.OK, (await mobile.SendAsync(HttpMethod.Get, AdminStatsPath, bearer: adminAccess)).StatusCode);

        // Mobile refresh rotates without CSRF/cookies; reuse rejected.
        var refreshed = await mobile.SendAsync(HttpMethod.Post, MobileRefreshPath, new { refreshToken = refresh });
        Assert.Equal(HttpStatusCode.OK, refreshed.StatusCode);
        Assert.Empty(refreshed.SetCookies);
        using var refreshedDoc = JsonDocument.Parse(refreshed.Body);
        var newAccess = refreshedDoc.RootElement.GetProperty("data").GetProperty("accessToken").GetString()!;
        var newRefresh = refreshedDoc.RootElement.GetProperty("data").GetProperty("refreshToken").GetString()!;
        Assert.NotEqual(access, newAccess);
        Assert.NotEqual(refresh, newRefresh);
        host.TrackSensitive(newAccess);
        host.TrackSensitive(newRefresh);
        var reuse = await mobile.SendAsync(HttpMethod.Post, MobileRefreshPath, new { refreshToken = refresh });
        Assert.Equal(HttpStatusCode.Unauthorized, reuse.StatusCode);
        AssertNoSensitiveResponseContent(reuse, refresh, newRefresh, host.JwtSecret);

        // Mobile revoke keeps its Bearer-authenticated contract.
        var revoke = await mobile.SendAsync(HttpMethod.Post, MobileRevokePath,
            new { refreshToken = newRefresh }, bearer: newAccess);
        Assert.Equal(HttpStatusCode.OK, revoke.StatusCode);
        AssertEmptySetCookies(revoke);
        var afterRevoke = await mobile.SendAsync(HttpMethod.Post, MobileRefreshPath, new { refreshToken = newRefresh });
        Assert.Equal(HttpStatusCode.Unauthorized, afterRevoke.StatusCode);
        AssertNoSensitiveResponseContent(afterRevoke, newRefresh, host.JwtSecret);

        // Web cookie alone does not satisfy mobile refresh (and unsafe cookie
        // requests are CSRF-protected). Cookie promotion applies only when no
        // Authorization header is present, and unsafe mobile routes still
        // require a valid CSRF token.
        using var web = host.CreateBrowser();
        var webCsrf = await web.LoginWebSessionAsync(admin);
        var cookieProfile = await web.SendAsync(HttpMethod.Get, MobileProfilePath);
        Assert.Equal(HttpStatusCode.OK, cookieProfile.StatusCode);
        using (var doc = JsonDocument.Parse(cookieProfile.Body))
            Assert.Equal(admin.Id, doc.RootElement.GetProperty("data").GetProperty("id").GetString());

        var cookieUpdatedName = "APP-8 Cookie Updated " + Guid.NewGuid().ToString("N")[..8];
        var cookieWriteNoCsrf = await web.SendAsync(HttpMethod.Put, MobileProfilePath,
            new { fullName = cookieUpdatedName });
        Assert.Equal(HttpStatusCode.Forbidden, cookieWriteNoCsrf.StatusCode);
        await using (var db = host.OpenDb())
            Assert.Equal(admin.FullName, await db.Users.AsNoTracking()
                .Where(u => u.Id == admin.Id).Select(u => u.FullName).SingleAsync());
        var cookieWrite = await web.SendAsync(HttpMethod.Put, MobileProfilePath,
            new { fullName = cookieUpdatedName }, csrf: webCsrf);
        Assert.Equal(HttpStatusCode.OK, cookieWrite.StatusCode);
        await using (var db = host.OpenDb())
            Assert.Equal(cookieUpdatedName, await db.Users.AsNoTracking()
                .Where(u => u.Id == admin.Id).Select(u => u.FullName).SingleAsync());

        var cookieOnlyMobileRefresh = await web.SendAsync(HttpMethod.Post, MobileRefreshPath,
            new { refreshToken = "" });
        Assert.Equal(HttpStatusCode.Forbidden, cookieOnlyMobileRefresh.StatusCode);
        Assert.Contains("CSRF", cookieOnlyMobileRefresh.Body, StringComparison.OrdinalIgnoreCase);

        // With a valid CSRF token the mobile refresh body still requires its own token.
        var cookieWithCsrfMobileRefresh = await web.SendAsync(HttpMethod.Post, MobileRefreshPath,
            new { refreshToken = "" }, csrf: webCsrf);
        Assert.Equal(HttpStatusCode.Unauthorized, cookieWithCsrfMobileRefresh.StatusCode);
        AssertNoSensitiveResponseContent(cookieWithCsrfMobileRefresh, webCsrf, host.JwtSecret);

        // Invalid explicit Bearer is not replaced by a valid web cookie.
        var invalidBearer = await web.SendAsync(HttpMethod.Get, MePath, bearer: "invalid-bearer");
        Assert.Equal(HttpStatusCode.Unauthorized, invalidBearer.StatusCode);

        host.AssertLogsDoNotContainSecrets();

        static void AssertEmptySetCookies(WebAuthResponse response) => Assert.Empty(response.SetCookies);
    }

    [Fact]
    public async Task AuthRateLimit_RealHttp_StillRejectsExcessCsrfBootstrapRequests()
    {
        await using var host = await WebAuthTestHost.StartAsync(new("rate-limit"));
        using var browser = host.CreateBrowser();
        var lastAllowed = await browser.SendAsync(HttpMethod.Get, CsrfPath);
        Assert.Equal(HttpStatusCode.OK, lastAllowed.StatusCode);
        for (var i = 2; i <= 30; i++)
        {
            var response = await browser.SendAsync(HttpMethod.Get, CsrfPath);
            Assert.Equal(HttpStatusCode.OK, response.StatusCode);
        }
        var throttled = await browser.SendAsync(HttpMethod.Get, CsrfPath);
        Assert.Equal(HttpStatusCode.TooManyRequests, throttled.StatusCode);
        AssertNoStore(throttled);
        AssertNoSensitiveResponseContent(throttled, host.JwtSecret, host.AiApiKey);
        host.AssertLogsDoNotContainSecrets();
    }

    [Fact]
    public void WebAdminFrontend_Contract_UsesCookieSessionAndClearsCsrfAroundIdentityChanges()
    {
        var srcRoot = Path.Combine(FindRepoRoot(), "apps", "web-admin", "src");
        var apiSource = File.ReadAllText(Path.Combine(srcRoot, "services", "api.ts"));
        var adminServiceSource = File.ReadAllText(Path.Combine(srcRoot, "services", "adminService.ts"));
        var authStoreSource = File.ReadAllText(Path.Combine(srcRoot, "store", "authStore.ts"));
        var appSource = File.ReadAllText(Path.Combine(srcRoot, "App.tsx"));

        // Cookie transport and CSRF header contract.
        Assert.Contains("withCredentials: true", apiSource, StringComparison.Ordinal);
        Assert.Contains("/auth/web/csrf", apiSource, StringComparison.Ordinal);
        Assert.Contains("'X-CSRF-TOKEN'", apiSource, StringComparison.Ordinal);
        Assert.Contains("/auth/web/login", adminServiceSource, StringComparison.Ordinal);
        Assert.Contains("/auth/web/me", adminServiceSource, StringComparison.Ordinal);
        Assert.Contains("/auth/web/logout", adminServiceSource, StringComparison.Ordinal);
        Assert.Contains("adminService.me()", authStoreSource, StringComparison.Ordinal);
        Assert.Contains("checkAuth", appSource, StringComparison.Ordinal);
        Assert.Contains("useEffect", appSource, StringComparison.Ordinal);

        // Refresh retry must drop the pre-refresh token, fetch a token for the
        // current (possibly anonymous) identity, refresh, then drop the token
        // bound to the old identity again.
        var refreshStart = apiSource.IndexOf("refreshPromise = (async () =>", StringComparison.Ordinal);
        Assert.True(refreshStart >= 0);
        var refreshEnd = apiSource.IndexOf("})().finally", refreshStart, StringComparison.Ordinal);
        Assert.True(refreshEnd > refreshStart);
        var refreshBlock = apiSource[refreshStart..refreshEnd];
        var firstClear = refreshBlock.IndexOf("clearCsrfToken();", StringComparison.Ordinal);
        var fetchCsrf = refreshBlock.IndexOf("await getCsrfToken();", StringComparison.Ordinal);
        var refreshPost = refreshBlock.IndexOf("await api.post('/auth/web/refresh');", StringComparison.Ordinal);
        var lastClear = refreshBlock.LastIndexOf("clearCsrfToken();", StringComparison.Ordinal);
        Assert.True(firstClear >= 0 && firstClear < fetchCsrf && fetchCsrf < refreshPost && refreshPost < lastClear,
            "Refresh retry must clear CSRF before fetching the request token and after rotating cookies.");

        // Login must clear the pre-login token after the identity changes.
        var loginStart = authStoreSource.IndexOf("login: async", StringComparison.Ordinal);
        var logoutStart = authStoreSource.IndexOf("logout: async", StringComparison.Ordinal);
        Assert.True(loginStart >= 0 && logoutStart > loginStart);
        var loginBlock = authStoreSource[loginStart..logoutStart];
        var loginCall = loginBlock.IndexOf("adminService.login", StringComparison.Ordinal);
        var loginClear = loginBlock.IndexOf("clearCsrfToken();", StringComparison.Ordinal);
        Assert.True(loginCall >= 0 && loginClear > loginCall,
            "Login must clear the pre-login CSRF token after successful authentication.");

        // Logout must drop any cached token before calling the endpoint so an
        // expired access cookie gets a fresh anonymous CSRF pair.
        var checkAuthStart = authStoreSource.IndexOf("checkAuth: async", StringComparison.Ordinal);
        Assert.True(checkAuthStart > logoutStart);
        var logoutBlock = authStoreSource[logoutStart..checkAuthStart];
        var logoutClear = logoutBlock.IndexOf("clearCsrfToken();", StringComparison.Ordinal);
        var logoutCall = logoutBlock.IndexOf("adminService.logout();", StringComparison.Ordinal);
        Assert.True(logoutClear >= 0 && logoutCall > logoutClear,
            "Logout must clear any cached CSRF token before calling the logout endpoint.");

        // No browser script storage of session tokens anywhere in the admin app;
        // the only legacy-token reference is the one-time cleanup removal.
        var sourceFiles = Directory.GetFiles(srcRoot, "*.*", SearchOption.AllDirectories)
            .Where(path => path.EndsWith(".ts", StringComparison.OrdinalIgnoreCase)
                || path.EndsWith(".tsx", StringComparison.OrdinalIgnoreCase));
        var allSource = string.Join("\n", sourceFiles.OrderBy(path => path, StringComparer.Ordinal)
            .Select(File.ReadAllText));
        Assert.DoesNotContain("localStorage.setItem", allSource, StringComparison.OrdinalIgnoreCase);
        Assert.DoesNotContain("sessionStorage", allSource, StringComparison.OrdinalIgnoreCase);
        Assert.DoesNotContain("document.cookie", allSource, StringComparison.OrdinalIgnoreCase);
        Assert.DoesNotContain("Authorization", allSource, StringComparison.OrdinalIgnoreCase);
        Assert.DoesNotContain("Bearer", allSource, StringComparison.OrdinalIgnoreCase);
        Assert.Contains("localStorage.removeItem(LEGACY_TOKEN_KEY)", apiSource, StringComparison.Ordinal);
        Assert.DoesNotContain("accessToken", adminServiceSource, StringComparison.Ordinal);
        Assert.DoesNotContain("refreshToken", adminServiceSource, StringComparison.Ordinal);
    }

    private static string FindRepoRoot()
    {
        var dir = new DirectoryInfo(AppContext.BaseDirectory.TrimEnd(Path.DirectorySeparatorChar));
        while (dir != null && !File.Exists(Path.Combine(dir.FullName, "backend", "MediScan.API", "MediScan.API.csproj")))
            dir = dir.Parent;
        return dir?.FullName ?? throw new DirectoryNotFoundException("Repository root was not located.");
    }
}
