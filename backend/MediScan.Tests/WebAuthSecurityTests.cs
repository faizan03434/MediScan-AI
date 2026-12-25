using System.Reflection;
using System.Security.Claims;
using System.Security.Cryptography;
using System.Text;
using MediScan.API.Controllers;
using MediScan.API.Services;
using MediScan.Core.DTOs.Auth;
using MediScan.Core.DTOs.Common;
using MediScan.Core.Entities;
using MediScan.Core.Interfaces;
using MediScan.Infra.Data;
using MediScan.Infra.Repositories;
using Microsoft.AspNetCore.Antiforgery;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Identity;
using Microsoft.AspNetCore.Mvc;
using Microsoft.Data.Sqlite;
using Microsoft.EntityFrameworkCore;
using Microsoft.Extensions.Configuration;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Hosting;

namespace MediScan.Tests;

public class WebAuthSecurityTests
{
    private sealed class Fixture : IAsyncDisposable
    {
        private readonly SqliteConnection connection = new("Data Source=:memory:");
        private ServiceProvider provider = null!;
        public AuthService Auth => provider.GetRequiredService<AuthService>();
        public UserManager<ApplicationUser> Users => provider.GetRequiredService<UserManager<ApplicationUser>>();
        public AppDbContext Db => provider.GetRequiredService<AppDbContext>();
        public IConfiguration Config => provider.GetRequiredService<IConfiguration>();
        public IServiceProvider Services => provider;

        public async Task Initialize(Dictionary<string, string?>? extra = null)
        {
            await connection.OpenAsync();
            var settings = new Dictionary<string, string?> {
                ["Jwt:Secret"] = "test-only-256-bit-secret-not-for-production-123456789",
                ["Jwt:Issuer"] = "tests",
                ["Jwt:Audience"] = "tests",
                ["Jwt:ExpiryMinutes"] = "60",
                ["Jwt:RefreshTokenExpiryDays"] = "7",
            };
            if (extra != null) foreach (var kv in extra) settings[kv.Key] = kv.Value;
            var services = new ServiceCollection();
            services.AddLogging();
            services.AddDataProtection();
            services.AddSingleton<IConfiguration>(new ConfigurationBuilder().AddInMemoryCollection(settings).Build());
            services.AddSingleton<IHostEnvironment>(new TestHostEnvironment { EnvironmentName = "Development" });
            services.AddDbContext<AppDbContext>(o => o.UseSqlite(connection));
            services.AddIdentityCore<ApplicationUser>(o => { o.User.RequireUniqueEmail = true; o.Password.RequiredLength = 8; o.Password.RequireNonAlphanumeric = false; })
                .AddRoles<IdentityRole>()
                .AddEntityFrameworkStores<AppDbContext>()
                .AddDefaultTokenProviders();
            services.AddScoped<IAuthService, AuthService>();
            services.AddScoped<AuthService>();
            provider = services.BuildServiceProvider();
            await Db.Database.EnsureCreatedAsync();
            var roles = provider.GetRequiredService<RoleManager<IdentityRole>>();
            await roles.CreateAsync(new IdentityRole("User"));
            await roles.CreateAsync(new IdentityRole("Admin"));
        }

        public async Task<ApplicationUser> CreateUser(string email, string role = "User")
        {
            var user = new ApplicationUser
            {
                FullName = "Test Member",
                Email = email,
                UserName = email,
                Role = role,
                IsActive = true,
                CreatedAt = DateTime.UtcNow,
            };
            var created = await Users.CreateAsync(user, "Password123");
            Assert.True(created.Succeeded, string.Join("; ", created.Errors.Select(e => e.Description)));
            return user;
        }

        public Task PromoteToAdmin(string userId)
            => Db.Users.Where(u => u.Id == userId).ExecuteUpdateAsync(u => u.SetProperty(x => x.Role, "Admin"));

        public async ValueTask DisposeAsync() { await provider.DisposeAsync(); await connection.DisposeAsync(); }
    }

    private sealed class TestHostEnvironment : IHostEnvironment
    {
        public string EnvironmentName { get; set; } = "Development";
        public string ApplicationName { get; set; } = "Tests";
        public string ContentRootPath { get; set; } = ".";
        public Microsoft.Extensions.FileProviders.IFileProvider ContentRootFileProvider { get; set; } = null!;
    }

    private static RegisterDto Registration(string email = "member@example.com") => new()
    {
        Email = email, FullName = "Test Member", Password = "Password123", ConfirmPassword = "Password123"
    };

    private static IConfiguration Config(Dictionary<string, string?>? extra = null)
    {
        var settings = new Dictionary<string, string?> {
            ["Jwt:Secret"] = "test-only-256-bit-secret-not-for-production-123456789",
            ["Jwt:Issuer"] = "tests",
            ["Jwt:Audience"] = "tests",
            ["Jwt:ExpiryMinutes"] = "60",
            ["Jwt:RefreshTokenExpiryDays"] = "7",
        };
        if (extra != null) foreach (var kv in extra) settings[kv.Key] = kv.Value;
        return new ConfigurationBuilder().AddInMemoryCollection(settings).Build();
    }

    private static DefaultHttpContext HttpContextWithServices(IConfiguration config, bool isDevelopment = true)
    {
        var services = new ServiceCollection();
        services.AddSingleton(config);
        services.AddSingleton<IHostEnvironment>(new TestHostEnvironment { EnvironmentName = isDevelopment ? "Development" : "Production" });
        var sp = services.BuildServiceProvider();
        return new DefaultHttpContext { RequestServices = sp };
    }

    private static DefaultHttpContext ControllerContextFor(Fixture f)
    {
        var ctx = new DefaultHttpContext { RequestServices = f.Services };
        ctx.Response.Body = new MemoryStream();
        return ctx;
    }

    private static AuthController Controller(Fixture f, HttpContext http)
        => new(f.Auth, new AuditService(f.Db), null!)
        {
            ControllerContext = new ControllerContext { HttpContext = http },
        };

    private static string[] SetCookies(HttpContext http)
        => http.Response.Headers.SetCookie.Where(h => !string.IsNullOrEmpty(h)).Select(h => h!).ToArray();

    private static string FirstSetCookie(HttpContext http, string name)
    {
        var header = SetCookies(http).Single(h => h.StartsWith(name + "=", StringComparison.Ordinal));
        return header.Split(';', 2)[0];
    }

    private static string CookieValue(string setCookieHeader)
        => setCookieHeader.Split(';', 2)[0].Split('=', 2)[1];

    private static string Hash(string token)
        => Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(token)));

    // ── Cookie construction / promotion ────────────────────────────────────

    [Fact]
    public void WebAuthCookies_Apply_InProductionDefaults_AreHttpOnlySecureLaxHostOnly()
    {
        var ctx = HttpContextWithServices(Config(), isDevelopment: false);
        ctx.Request.Scheme = "http";

        WebAuthCookies.Apply(ctx, "access.jwt.value", "refresh.raw.value");

        var headers = SetCookies(ctx);
        Assert.Equal(2, headers.Length);
        var access = headers.Single(h => h.StartsWith("MediScanWeb.AccessToken=access.jwt.value", StringComparison.Ordinal));
        var refresh = headers.Single(h => h.StartsWith("MediScanWeb.RefreshToken=refresh.raw.value", StringComparison.Ordinal));
        foreach (var header in headers)
        {
            Assert.Contains("httponly", header, StringComparison.OrdinalIgnoreCase);
            Assert.Contains("secure", header, StringComparison.OrdinalIgnoreCase);
            Assert.Contains("samesite=lax", header, StringComparison.OrdinalIgnoreCase);
            Assert.DoesNotContain("domain=", header, StringComparison.OrdinalIgnoreCase);
        }
        Assert.Contains("path=/", access, StringComparison.OrdinalIgnoreCase);
        Assert.Contains("path=/api/v1/auth/web", refresh, StringComparison.OrdinalIgnoreCase);
        Assert.Contains("max-age=3600", access, StringComparison.OrdinalIgnoreCase);
        Assert.Contains("max-age=604800", refresh, StringComparison.OrdinalIgnoreCase);
    }

    [Fact]
    public void WebAuthCookies_Apply_InDevelopmentHttp_OmitsSecureUnlessSameSiteNone()
    {
        var dev = HttpContextWithServices(Config(), isDevelopment: true);
        WebAuthCookies.Apply(dev, "a", "r");
        Assert.All(SetCookies(dev), h => Assert.DoesNotContain("secure", h, StringComparison.OrdinalIgnoreCase));

        var none = HttpContextWithServices(Config(new() {
            ["WebAuth:CookieSameSite"] = "None",
            ["WebAuth:CookieSecure"] = "false",
        }), isDevelopment: true);
        WebAuthCookies.Apply(none, "a", "r");
        Assert.All(SetCookies(none), h =>
        {
            Assert.Contains("samesite=none", h, StringComparison.OrdinalIgnoreCase);
            Assert.Contains("secure", h, StringComparison.OrdinalIgnoreCase);
        });
    }

    [Fact]
    public void WebAuthCookies_Apply_HonorsCustomNamesPathsSameSiteAndLifetimes()
    {
        var ctx = HttpContextWithServices(Config(new() {
            ["Jwt:ExpiryMinutes"] = "15",
            ["Jwt:RefreshTokenExpiryDays"] = "3",
            ["WebAuth:CookieSameSite"] = "Strict",
            ["WebAuth:CookieSecure"] = "true",
            ["WebAuth:AccessCookieName"] = "Custom.Access",
            ["WebAuth:RefreshCookieName"] = "Custom.Refresh",
            ["WebAuth:AccessCookiePath"] = "/api",
            ["WebAuth:RefreshCookiePath"] = "/api/v1/auth/web",
        }), isDevelopment: true);

        WebAuthCookies.Apply(ctx, "access.jwt.value", "refresh.raw.value");

        var headers = SetCookies(ctx);
        Assert.Equal(2, headers.Length);
        Assert.Contains(headers, h => h.StartsWith("Custom.Access=access.jwt.value", StringComparison.Ordinal)
            && h.Contains("path=/api", StringComparison.OrdinalIgnoreCase)
            && h.Contains("max-age=900", StringComparison.OrdinalIgnoreCase)
            && h.Contains("samesite=strict", StringComparison.OrdinalIgnoreCase)
            && h.Contains("httponly", StringComparison.OrdinalIgnoreCase)
            && h.Contains("secure", StringComparison.OrdinalIgnoreCase));
        Assert.Contains(headers, h => h.StartsWith("Custom.Refresh=refresh.raw.value", StringComparison.Ordinal)
            && h.Contains("path=/api/v1/auth/web", StringComparison.OrdinalIgnoreCase)
            && h.Contains("max-age=259200", StringComparison.OrdinalIgnoreCase)
            && h.Contains("httponly", StringComparison.OrdinalIgnoreCase)
            && h.Contains("secure", StringComparison.OrdinalIgnoreCase));
    }

    [Fact]
    public void WebAuthCookies_Apply_InProduction_IgnoresInsecureOverrideAttempt()
    {
        var ctx = HttpContextWithServices(Config(new() {
            ["WebAuth:CookieSecure"] = "false",
            ["WebAuth:CookieSameSite"] = "Lax",
        }), isDevelopment: false);

        WebAuthCookies.Apply(ctx, "a", "r");

        Assert.All(SetCookies(ctx), h => Assert.Contains("secure", h, StringComparison.OrdinalIgnoreCase));
    }

    [Fact]
    public void WebAuthCookies_Clear_ExpiresActiveAndDefaultPaths()
    {
        var config = new ConfigurationBuilder().AddInMemoryCollection(new Dictionary<string, string?>()).Build();
        var ctx = HttpContextWithServices(config, isDevelopment: true);

        WebAuthCookies.Clear(ctx);

        var headers = SetCookies(ctx);
        Assert.Equal(2, headers.Length);
        Assert.All(headers, h =>
        {
            Assert.Contains("expires=", h, StringComparison.OrdinalIgnoreCase);
            Assert.Contains("max-age=0", h, StringComparison.OrdinalIgnoreCase);
            Assert.Contains("httponly", h, StringComparison.OrdinalIgnoreCase);
        });
        Assert.Contains(headers, h => h.StartsWith("MediScanWeb.AccessToken=", StringComparison.Ordinal) && h.Contains("path=/", StringComparison.OrdinalIgnoreCase));
        Assert.Contains(headers, h => h.StartsWith("MediScanWeb.RefreshToken=", StringComparison.Ordinal) && h.Contains("path=/api/v1/auth/web", StringComparison.OrdinalIgnoreCase));
    }

    [Fact]
    public void EnsureAuthorizationFromCookie_PromotesOnlyWhenNoAuthorizationHeader()
    {
        var ctx = HttpContextWithServices(Config());
        ctx.Request.Headers.Cookie = "MediScanWeb.AccessToken=cookie-token";
        WebAuthCookies.EnsureAuthorizationFromCookie(ctx);
        Assert.Equal("Bearer cookie-token", ctx.Request.Headers.Authorization.ToString());
        // After promotion the request must still count as cookie-authenticated
        // for CSRF enforcement.
        Assert.True(WebAuthCookies.IsCookieAuthenticatedRequest(ctx));

        var bearer = HttpContextWithServices(Config());
        bearer.Request.Headers.Cookie = "MediScanWeb.AccessToken=cookie-token";
        bearer.Request.Headers.Authorization = "Bearer mobile-token";
        WebAuthCookies.EnsureAuthorizationFromCookie(bearer);
        Assert.Equal("Bearer mobile-token", bearer.Request.Headers.Authorization.ToString());
        Assert.False(WebAuthCookies.IsCookieAuthenticatedRequest(bearer));

        var none = HttpContextWithServices(Config());
        WebAuthCookies.EnsureAuthorizationFromCookie(none);
        Assert.False(none.Request.Headers.ContainsKey("Authorization"));
    }

    [Fact]
    public void IsCookieAuthenticatedRequest_RequiresAccessCookieAndNoAuthorizationHeader()
    {
        var cookieOnly = HttpContextWithServices(Config());
        cookieOnly.Request.Headers.Cookie = "MediScanWeb.AccessToken=cookie-token";
        Assert.True(WebAuthCookies.IsCookieAuthenticatedRequest(cookieOnly));

        var withHeader = HttpContextWithServices(Config());
        withHeader.Request.Headers.Cookie = "MediScanWeb.AccessToken=cookie-token";
        withHeader.Request.Headers.Authorization = "Bearer mobile-token";
        Assert.False(WebAuthCookies.IsCookieAuthenticatedRequest(withHeader));

        var noCookie = HttpContextWithServices(Config());
        Assert.False(WebAuthCookies.IsCookieAuthenticatedRequest(noCookie));
    }

    // ── Antiforgery / CSRF policy ──────────────────────────────────────────

    private static ServiceProvider CsrfServices(bool isDevelopment, Dictionary<string, string?>? extra = null)
    {
        var config = Config(extra);
        var services = new ServiceCollection();
        services.AddLogging();
        services.AddDataProtection();
        services.AddSingleton<IHostEnvironment>(new TestHostEnvironment { EnvironmentName = isDevelopment ? "Development" : "Production" });
        services.AddSingleton(config);
        services.AddAntiforgery(o => WebAuthCookies.ConfigureAntiforgery(o, config, isDevelopment));
        return services.BuildServiceProvider();
    }

    private static (string CookiePair, string RequestToken, string SetCookieHeader) IssueCsrf(ServiceProvider sp, string scheme = "http")
    {
        var ctx = new DefaultHttpContext { RequestServices = sp };
        ctx.Request.Scheme = scheme;
        var antiforgery = sp.GetRequiredService<IAntiforgery>();
        var tokens = antiforgery.GetAndStoreTokens(ctx);
        Assert.False(string.IsNullOrEmpty(tokens.RequestToken));
        var setCookie = SetCookies(ctx).Single();
        return (setCookie.Split(';', 2)[0], tokens.RequestToken!, setCookie);
    }

    private static async Task<(bool Valid, DefaultHttpContext Context)> ValidateCsrf(
        ServiceProvider sp, string method, string path, string? cookieHeader = null,
        string? headerToken = null, string? authorization = null)
    {
        var ctx = new DefaultHttpContext { RequestServices = sp };
        ctx.Request.Method = method;
        ctx.Request.Path = path;
        ctx.Request.Scheme = "http";
        ctx.Response.Body = new MemoryStream();
        if (!string.IsNullOrEmpty(cookieHeader)) ctx.Request.Headers.Cookie = cookieHeader;
        if (!string.IsNullOrEmpty(headerToken)) ctx.Request.Headers[WebAuthCookies.CsrfHeaderName] = headerToken;
        if (!string.IsNullOrEmpty(authorization)) ctx.Request.Headers.Authorization = authorization;
        return (await WebAuthCsrf.ValidateAsync(ctx), ctx);
    }

    [Fact]
    public void AntiforgeryCookie_IsHttpOnlyLaxHostOnly_SecureInProduction_AndFailsClosedOverPlainHttp()
    {
        using var prod = CsrfServices(isDevelopment: false);
        // Behind TLS termination the app must see HTTPS (forwarded headers configured).
        var issuedProd = IssueCsrf(prod, scheme: "https");
        Assert.Contains("MediScanWeb.Csrf=", issuedProd.SetCookieHeader, StringComparison.Ordinal);
        Assert.Contains("httponly", issuedProd.SetCookieHeader, StringComparison.OrdinalIgnoreCase);
        Assert.Contains("secure", issuedProd.SetCookieHeader, StringComparison.OrdinalIgnoreCase);
        Assert.Contains("samesite=lax", issuedProd.SetCookieHeader, StringComparison.OrdinalIgnoreCase);
        Assert.Contains("path=/", issuedProd.SetCookieHeader, StringComparison.OrdinalIgnoreCase);
        Assert.DoesNotContain("domain=", issuedProd.SetCookieHeader, StringComparison.OrdinalIgnoreCase);

        using var prodPlainHttp = CsrfServices(isDevelopment: false);
        var httpError = Assert.Throws<InvalidOperationException>(() => IssueCsrf(prodPlainHttp, scheme: "http"));
        Assert.Contains("SSL", httpError.Message, StringComparison.OrdinalIgnoreCase);

        using var dev = CsrfServices(isDevelopment: true);
        var issuedDev = IssueCsrf(dev);
        Assert.DoesNotContain("secure", issuedDev.SetCookieHeader, StringComparison.OrdinalIgnoreCase);

        using var devNone = CsrfServices(isDevelopment: true, new() {
            ["WebAuth:CookieSameSite"] = "None",
        });
        var issuedDevNone = IssueCsrf(devNone, scheme: "https");
        Assert.Contains("samesite=none", issuedDevNone.SetCookieHeader, StringComparison.OrdinalIgnoreCase);
        Assert.Contains("secure", issuedDevNone.SetCookieHeader, StringComparison.OrdinalIgnoreCase);
    }

    [Fact]
    public void CsrfPolicy_SafeMethodsAndNonBrowserRequestsAreExempt()
    {
        static DefaultHttpContext Bare() => HttpContextWithServices(Config());

        var get = Bare();
        get.Request.Method = "GET";
        get.Request.Path = "/api/v1/auth/web/csrf";
        Assert.False(WebAuthCsrf.RequiresValidation(get));

        foreach (var method in new[] { "HEAD", "OPTIONS", "TRACE" })
        {
            var safe = Bare();
            safe.Request.Method = method;
            safe.Request.Path = "/api/v1/auth/web/login";
            Assert.False(WebAuthCsrf.RequiresValidation(safe));
        }

        var mobileLogin = Bare();
        mobileLogin.Request.Method = "POST";
        mobileLogin.Request.Path = "/api/v1/auth/login";
        Assert.False(WebAuthCsrf.RequiresValidation(mobileLogin));

        var bearerProfile = Bare();
        bearerProfile.Request.Method = "PUT";
        bearerProfile.Request.Path = "/api/v1/auth/profile";
        bearerProfile.Request.Headers.Authorization = "Bearer mobile";
        bearerProfile.Request.Headers.Cookie = "MediScanWeb.AccessToken=cookie";
        Assert.False(WebAuthCsrf.RequiresValidation(bearerProfile));

        var cookieProfile = Bare();
        cookieProfile.Request.Method = "PUT";
        cookieProfile.Request.Path = "/api/v1/auth/profile";
        cookieProfile.Request.Headers.Cookie = "MediScanWeb.AccessToken=cookie";
        Assert.True(WebAuthCsrf.RequiresValidation(cookieProfile));

        var webWithBearer = Bare();
        webWithBearer.Request.Method = "POST";
        webWithBearer.Request.Path = "/api/v1/auth/web/login";
        webWithBearer.Request.Headers.Authorization = "Bearer mobile";
        Assert.True(WebAuthCsrf.RequiresValidation(webWithBearer));
    }

    [Theory]
    [InlineData("/api/v1/auth/web/login")]
    [InlineData("/api/v1/auth/web/refresh")]
    [InlineData("/api/v1/auth/web/logout")]
    public async Task Csrf_WebAuthUnsafeEndpoints_RejectMissingInvalidAndCookieOnlyTokens_AndAcceptValidPair(string path)
    {
        using var sp = CsrfServices(isDevelopment: true);
        var issued = IssueCsrf(sp);

        var missing = await ValidateCsrf(sp, "POST", path);
        Assert.False(missing.Valid);
        Assert.Equal(StatusCodes.Status403Forbidden, missing.Context.Response.StatusCode);
        missing.Context.Response.Body.Position = 0;
        var body = await new StreamReader(missing.Context.Response.Body).ReadToEndAsync();
        Assert.Contains("Invalid or missing CSRF token.", body, StringComparison.Ordinal);

        var headerOnly = await ValidateCsrf(sp, "POST", path, headerToken: issued.RequestToken);
        Assert.False(headerOnly.Valid);
        Assert.Equal(StatusCodes.Status403Forbidden, headerOnly.Context.Response.StatusCode);

        var cookieOnly = await ValidateCsrf(sp, "POST", path, cookieHeader: issued.CookiePair);
        Assert.False(cookieOnly.Valid);
        Assert.Equal(StatusCodes.Status403Forbidden, cookieOnly.Context.Response.StatusCode);

        var invalid = await ValidateCsrf(sp, "POST", path,
            cookieHeader: issued.CookiePair, headerToken: issued.RequestToken + "tampered");
        Assert.False(invalid.Valid);
        Assert.Equal(StatusCodes.Status403Forbidden, invalid.Context.Response.StatusCode);

        var emptyHeaderWithAuth = await ValidateCsrf(sp, "POST", path,
            cookieHeader: issued.CookiePair, authorization: "Bearer mobile");
        Assert.False(emptyHeaderWithAuth.Valid);
        Assert.Equal(StatusCodes.Status403Forbidden, emptyHeaderWithAuth.Context.Response.StatusCode);

        var valid = await ValidateCsrf(sp, "POST", path,
            cookieHeader: issued.CookiePair, headerToken: issued.RequestToken);
        Assert.True(valid.Valid);
        Assert.NotEqual(StatusCodes.Status403Forbidden, valid.Context.Response.StatusCode);

        var validWithAuth = await ValidateCsrf(sp, "POST", path,
            cookieHeader: issued.CookiePair, headerToken: issued.RequestToken, authorization: "Bearer mobile");
        Assert.True(validWithAuth.Valid);
    }

    [Fact]
    public async Task Csrf_CookieAuthenticatedWritesRequireValidToken_WhileBearerWritesStayExempt()
    {
        using var sp = CsrfServices(isDevelopment: true);
        var issued = IssueCsrf(sp);
        const string accessCookie = "MediScanWeb.AccessToken=cookie-token";
        var cookieWithCsrf = issued.CookiePair + "; " + accessCookie;

        var noCsrf = await ValidateCsrf(sp, "PUT", "/api/v1/auth/profile", cookieHeader: accessCookie);
        Assert.False(noCsrf.Valid);
        Assert.Equal(StatusCodes.Status403Forbidden, noCsrf.Context.Response.StatusCode);

        var invalidCsrf = await ValidateCsrf(sp, "PATCH", "/api/v1/admin/users/someone/role",
            cookieHeader: cookieWithCsrf, headerToken: "invalid");
        Assert.False(invalidCsrf.Valid);
        Assert.Equal(StatusCodes.Status403Forbidden, invalidCsrf.Context.Response.StatusCode);

        var validCookieWrite = await ValidateCsrf(sp, "PUT", "/api/v1/auth/profile",
            cookieHeader: cookieWithCsrf, headerToken: issued.RequestToken);
        Assert.True(validCookieWrite.Valid);

        var cookieRead = await ValidateCsrf(sp, "GET", "/api/v1/auth/web/me", cookieHeader: accessCookie);
        Assert.True(cookieRead.Valid);

        var bearerWrite = await ValidateCsrf(sp, "PUT", "/api/v1/auth/profile",
            authorization: "Bearer mobile-token");
        Assert.True(bearerWrite.Valid);

        var spoofedBearerWithCookie = await ValidateCsrf(sp, "PUT", "/api/v1/auth/profile",
            cookieHeader: accessCookie, authorization: "Bearer garbage");
        Assert.True(spoofedBearerWithCookie.Valid);
        // Cookie promotion is skipped by the JWT handler when Authorization is present,
        // so this request cannot act as the cookie-authenticated user.
        WebAuthCookies.EnsureAuthorizationFromCookie(spoofedBearerWithCookie.Context);
        Assert.Equal("Bearer garbage", spoofedBearerWithCookie.Context.Request.Headers.Authorization.ToString());
    }

    // ── Controller-level cookie session tests ──────────────────────────────

    [Fact]
    public async Task WebLogin_Admin_SetsCookies_AndDoesNotExposeTokensInBody()
    {
        await using var f = new Fixture();
        await f.Initialize();
        var admin = await f.CreateUser("admin@example.com", "Admin");

        var http = ControllerContextFor(f);
        var result = await Controller(f, http).WebLogin(new LoginDto { Email = admin.Email!, Password = "Password123" });
        var ok = Assert.IsType<OkObjectResult>(result);
        var response = Assert.IsType<ApiResponse<AuthResponseDto>>(ok.Value);
        Assert.True(response.Success);
        Assert.Equal(string.Empty, response.Data!.AccessToken);
        Assert.Equal(string.Empty, response.Data.RefreshToken);
        Assert.Equal(admin.Id, response.Data.User.Id);

        var cookies = SetCookies(http);
        var access = FirstSetCookie(http, "MediScanWeb.AccessToken");
        var refresh = FirstSetCookie(http, "MediScanWeb.RefreshToken");
        Assert.NotEmpty(CookieValue(access));
        Assert.NotEmpty(CookieValue(refresh));
        Assert.DoesNotContain("%", CookieValue(refresh), StringComparison.Ordinal);
        Assert.DoesNotContain("+", CookieValue(refresh), StringComparison.Ordinal);
        Assert.DoesNotContain("/", CookieValue(refresh), StringComparison.Ordinal);
        Assert.DoesNotContain("=", CookieValue(refresh), StringComparison.Ordinal);
        Assert.All(cookies, h =>
        {
            Assert.Contains("httponly", h, StringComparison.OrdinalIgnoreCase);
            Assert.Contains("samesite=lax", h, StringComparison.OrdinalIgnoreCase);
            Assert.DoesNotContain("domain=", h, StringComparison.OrdinalIgnoreCase);
        });
        Assert.Contains(cookies, h => h.StartsWith("MediScanWeb.AccessToken=", StringComparison.Ordinal)
            && h.Contains("path=/", StringComparison.OrdinalIgnoreCase));
        Assert.Contains(cookies, h => h.StartsWith("MediScanWeb.RefreshToken=", StringComparison.Ordinal)
            && h.Contains("path=/api/v1/auth/web", StringComparison.OrdinalIgnoreCase));

        var stored = await f.Db.RefreshTokens.AsNoTracking().SingleAsync(t => t.UserId == admin.Id);
        Assert.Equal(Hash(CookieValue(refresh)), stored.Token);
        Assert.NotEqual(CookieValue(refresh), stored.Token);
    }

    [Fact]
    public async Task WebLogin_NonAdmin_Returns403_NoCookies_AndRevokesIssuedRefreshToken()
    {
        await using var f = new Fixture();
        await f.Initialize();
        var member = await f.CreateUser("member@example.com", "User");

        var http = ControllerContextFor(f);
        var result = await Controller(f, http).WebLogin(new LoginDto { Email = member.Email!, Password = "Password123" });
        var status = Assert.IsType<ObjectResult>(result);
        Assert.Equal(StatusCodes.Status403Forbidden, status.StatusCode);
        Assert.Empty(SetCookies(http));

        var tokens = await f.Db.RefreshTokens.AsNoTracking().Where(t => t.UserId == member.Id).ToListAsync();
        Assert.Single(tokens);
        Assert.NotNull(tokens[0].RevokedAt);
    }

    [Fact]
    public async Task WebLogin_InvalidCredentials_Returns401_NoCookies()
    {
        await using var f = new Fixture();
        await f.Initialize();
        var admin = await f.CreateUser("admin@example.com", "Admin");

        var http = ControllerContextFor(f);
        var result = await Controller(f, http).WebLogin(new LoginDto { Email = admin.Email!, Password = "WrongPassword1" });
        Assert.IsType<UnauthorizedObjectResult>(result);
        Assert.Empty(SetCookies(http));
    }

    [Fact]
    public async Task WebRefresh_RotatesCookie_RejectsMissingInvalidExpiredAndReusedTokens()
    {
        await using var f = new Fixture();
        await f.Initialize();
        var admin = await f.CreateUser("admin@example.com", "Admin");

        var loginHttp = ControllerContextFor(f);
        Assert.IsType<OkObjectResult>(await Controller(f, loginHttp).WebLogin(new LoginDto { Email = admin.Email!, Password = "Password123" }));
        var refreshPair = FirstSetCookie(loginHttp, "MediScanWeb.RefreshToken");
        var originalRefresh = CookieValue(refreshPair);

        var missing = await Controller(f, ControllerContextFor(f)).WebRefresh();
        Assert.IsType<UnauthorizedObjectResult>(missing);

        var invalidHttp = ControllerContextFor(f);
        invalidHttp.Request.Headers.Cookie = "MediScanWeb.RefreshToken=not-a-real-token";
        var invalid = await Controller(f, invalidHttp).WebRefresh();
        Assert.IsType<UnauthorizedObjectResult>(invalid);
        Assert.Contains(SetCookies(invalidHttp), h => h.StartsWith("MediScanWeb.AccessToken=", StringComparison.Ordinal) && h.Contains("expires=", StringComparison.OrdinalIgnoreCase));

        var refreshHttp = ControllerContextFor(f);
        refreshHttp.Request.Headers.Cookie = refreshPair;
        var rotatedResult = await Controller(f, refreshHttp).WebRefresh();
        var ok = Assert.IsType<OkObjectResult>(rotatedResult);
        var response = Assert.IsType<ApiResponse<AuthResponseDto>>(ok.Value);
        Assert.Equal(string.Empty, response.Data!.AccessToken);
        var newPair = FirstSetCookie(refreshHttp, "MediScanWeb.RefreshToken");
        var newRefresh = CookieValue(newPair);
        Assert.NotEqual(originalRefresh, newRefresh);

        var oldRow = await f.Db.RefreshTokens.AsNoTracking().SingleAsync(t => t.Token == Hash(originalRefresh));
        Assert.NotNull(oldRow.RevokedAt);
        Assert.Equal(Hash(newRefresh), oldRow.ReplacedByToken);
        var newRow = await f.Db.RefreshTokens.AsNoTracking().SingleAsync(t => t.Token == Hash(newRefresh));
        Assert.Null(newRow.RevokedAt);

        var reuseHttp = ControllerContextFor(f);
        reuseHttp.Request.Headers.Cookie = refreshPair;
        var reuse = await Controller(f, reuseHttp).WebRefresh();
        Assert.IsType<UnauthorizedObjectResult>(reuse);
        Assert.Contains(SetCookies(reuseHttp), h => h.StartsWith("MediScanWeb.RefreshToken=", StringComparison.Ordinal) && h.Contains("expires=", StringComparison.OrdinalIgnoreCase));

        // Reuse detection revokes every active refresh token for the user.
        Assert.False(await f.Db.RefreshTokens.AsNoTracking().AnyAsync(t => t.UserId == admin.Id && t.RevokedAt == null));

        var expiredUser = await f.CreateUser("expired@example.com", "Admin");
        var expiredLoginHttp = ControllerContextFor(f);
        Assert.IsType<OkObjectResult>(await Controller(f, expiredLoginHttp).WebLogin(new LoginDto { Email = expiredUser.Email!, Password = "Password123" }));
        var expiredPair = FirstSetCookie(expiredLoginHttp, "MediScanWeb.RefreshToken");
        await f.Db.RefreshTokens.Where(t => t.UserId == expiredUser.Id)
            .ExecuteUpdateAsync(t => t.SetProperty(x => x.ExpiresAt, DateTime.UtcNow.AddMinutes(-1)));
        var expiredHttp = ControllerContextFor(f);
        expiredHttp.Request.Headers.Cookie = expiredPair;
        var expired = await Controller(f, expiredHttp).WebRefresh();
        Assert.IsType<UnauthorizedObjectResult>(expired);
    }

    [Fact]
    public async Task WebRefresh_MissingRefreshCookie_ClearsBothAuthCookies()
    {
        await using var f = new Fixture();
        await f.Initialize();

        var http = ControllerContextFor(f);
        var result = await Controller(f, http).WebRefresh();

        Assert.IsType<UnauthorizedObjectResult>(result);
        var cleared = SetCookies(http);
        Assert.Contains(cleared, h => h.StartsWith("MediScanWeb.AccessToken=", StringComparison.Ordinal)
            && h.Contains("expires=", StringComparison.OrdinalIgnoreCase)
            && h.Contains("max-age=0", StringComparison.OrdinalIgnoreCase));
        Assert.Contains(cleared, h => h.StartsWith("MediScanWeb.RefreshToken=", StringComparison.Ordinal)
            && h.Contains("expires=", StringComparison.OrdinalIgnoreCase)
            && h.Contains("max-age=0", StringComparison.OrdinalIgnoreCase));
    }

    [Fact]
    public async Task WebLogout_RevokesRefreshToken_AndClearsCookies()
    {
        await using var f = new Fixture();
        await f.Initialize();
        var admin = await f.CreateUser("admin@example.com", "Admin");

        var loginHttp = ControllerContextFor(f);
        Assert.IsType<OkObjectResult>(await Controller(f, loginHttp).WebLogin(new LoginDto { Email = admin.Email!, Password = "Password123" }));
        var refreshPair = FirstSetCookie(loginHttp, "MediScanWeb.RefreshToken");
        var accessPair = FirstSetCookie(loginHttp, "MediScanWeb.AccessToken");

        var logoutHttp = ControllerContextFor(f);
        logoutHttp.Request.Headers.Cookie = accessPair + "; " + refreshPair;
        logoutHttp.User = new ClaimsPrincipal(new ClaimsIdentity([new Claim(ClaimTypes.NameIdentifier, admin.Id)], "test"));
        var logout = await Controller(f, logoutHttp).WebLogout();
        Assert.IsType<OkObjectResult>(logout);

        var cleared = SetCookies(logoutHttp);
        Assert.Contains(cleared, h => h.StartsWith("MediScanWeb.AccessToken=", StringComparison.Ordinal) && h.Contains("expires=", StringComparison.OrdinalIgnoreCase));
        Assert.Contains(cleared, h => h.StartsWith("MediScanWeb.RefreshToken=", StringComparison.Ordinal) && h.Contains("expires=", StringComparison.OrdinalIgnoreCase));

        var stored = await f.Db.RefreshTokens.AsNoTracking().SingleAsync(t => t.UserId == admin.Id);
        Assert.NotNull(stored.RevokedAt);
        await Assert.ThrowsAsync<UnauthorizedAccessException>(() => f.Auth.RefreshTokenAsync(CookieValue(refreshPair)));
    }

    [Fact]
    public async Task WebLogout_WithExpiredAccessToken_RevokesRefreshCookieAndClearsCookies()
    {
        await using var f = new Fixture();
        await f.Initialize();
        var admin = await f.CreateUser("admin@example.com", "Admin");

        var loginHttp = ControllerContextFor(f);
        Assert.IsType<OkObjectResult>(await Controller(f, loginHttp).WebLogin(new LoginDto { Email = admin.Email!, Password = "Password123" }));
        var refreshPair = FirstSetCookie(loginHttp, "MediScanWeb.RefreshToken");

        // An expired/invalid access token leaves the request anonymous.
        var logoutHttp = ControllerContextFor(f);
        logoutHttp.Request.Headers.Cookie = refreshPair;
        Assert.Null(logoutHttp.User.FindFirstValue(ClaimTypes.NameIdentifier));

        var logout = await Controller(f, logoutHttp).WebLogout();

        Assert.IsType<OkObjectResult>(logout);
        var cleared = SetCookies(logoutHttp);
        Assert.Contains(cleared, h => h.StartsWith("MediScanWeb.AccessToken=", StringComparison.Ordinal)
            && h.Contains("expires=", StringComparison.OrdinalIgnoreCase));
        Assert.Contains(cleared, h => h.StartsWith("MediScanWeb.RefreshToken=", StringComparison.Ordinal)
            && h.Contains("expires=", StringComparison.OrdinalIgnoreCase));

        var stored = await f.Db.RefreshTokens.AsNoTracking().SingleAsync(t => t.UserId == admin.Id);
        Assert.NotNull(stored.RevokedAt);
        await Assert.ThrowsAsync<UnauthorizedAccessException>(() => f.Auth.RefreshTokenAsync(CookieValue(refreshPair)));
    }

    [Fact]
    public async Task WebLogout_WithoutRefreshCookie_ClearsCookiesAndReturnsControlledResponse()
    {
        await using var f = new Fixture();
        await f.Initialize();
        var admin = await f.CreateUser("admin@example.com", "Admin");

        // Simulate a valid access-token session whose refresh cookie is already gone.
        var http = ControllerContextFor(f);
        http.User = new ClaimsPrincipal(new ClaimsIdentity([new Claim(ClaimTypes.NameIdentifier, admin.Id)], "test"));
        var result = await Controller(f, http).WebLogout();

        var ok = Assert.IsType<OkObjectResult>(result);
        var response = Assert.IsType<ApiResponse<object>>(ok.Value);
        Assert.True(response.Success);
        var cleared = SetCookies(http);
        Assert.Contains(cleared, h => h.StartsWith("MediScanWeb.AccessToken=", StringComparison.Ordinal)
            && h.Contains("expires=", StringComparison.OrdinalIgnoreCase));
        Assert.Contains(cleared, h => h.StartsWith("MediScanWeb.RefreshToken=", StringComparison.Ordinal)
            && h.Contains("expires=", StringComparison.OrdinalIgnoreCase));
    }

    [Fact]
    public async Task WebLogout_MalformedRefreshCookie_ClearsCookiesAndReturnsControlledResponse()
    {
        await using var f = new Fixture();
        await f.Initialize();

        var http = ControllerContextFor(f);
        http.Request.Headers.Cookie = "MediScanWeb.RefreshToken=" + new string('x', 300);
        var result = await Controller(f, http).WebLogout();

        Assert.IsType<OkObjectResult>(result);
        var cleared = SetCookies(http);
        Assert.Contains(cleared, h => h.StartsWith("MediScanWeb.AccessToken=", StringComparison.Ordinal)
            && h.Contains("expires=", StringComparison.OrdinalIgnoreCase));
        Assert.Contains(cleared, h => h.StartsWith("MediScanWeb.RefreshToken=", StringComparison.Ordinal)
            && h.Contains("expires=", StringComparison.OrdinalIgnoreCase));
    }

    [Fact]
    public async Task WebLogout_Repeated_IsIdempotentAndStillClearsCookies()
    {
        await using var f = new Fixture();
        await f.Initialize();
        var admin = await f.CreateUser("admin@example.com", "Admin");

        var loginHttp = ControllerContextFor(f);
        Assert.IsType<OkObjectResult>(await Controller(f, loginHttp).WebLogin(new LoginDto { Email = admin.Email!, Password = "Password123" }));
        var accessPair = FirstSetCookie(loginHttp, "MediScanWeb.AccessToken");
        var refreshPair = FirstSetCookie(loginHttp, "MediScanWeb.RefreshToken");

        var firstHttp = ControllerContextFor(f);
        firstHttp.Request.Headers.Cookie = accessPair + "; " + refreshPair;
        firstHttp.User = new ClaimsPrincipal(new ClaimsIdentity([new Claim(ClaimTypes.NameIdentifier, admin.Id)], "test"));
        Assert.IsType<OkObjectResult>(await Controller(f, firstHttp).WebLogout());

        var secondHttp = ControllerContextFor(f);
        secondHttp.Request.Headers.Cookie = refreshPair;
        Assert.IsType<OkObjectResult>(await Controller(f, secondHttp).WebLogout());
        var cleared = SetCookies(secondHttp);
        Assert.Contains(cleared, h => h.StartsWith("MediScanWeb.AccessToken=", StringComparison.Ordinal)
            && h.Contains("expires=", StringComparison.OrdinalIgnoreCase));
        Assert.Contains(cleared, h => h.StartsWith("MediScanWeb.RefreshToken=", StringComparison.Ordinal)
            && h.Contains("expires=", StringComparison.OrdinalIgnoreCase));

        var stored = await f.Db.RefreshTokens.AsNoTracking().SingleAsync(t => t.UserId == admin.Id);
        Assert.NotNull(stored.RevokedAt);
    }

    [Fact]
    public void WebLogout_IsNotAuthorizeGated_WhileWebMeAndMobileRevokeRemainAuthorizeGated()
    {
        var logout = typeof(AuthController).GetMethod(nameof(AuthController.WebLogout));
        Assert.NotNull(logout);
        Assert.Null(logout!.GetCustomAttribute<AuthorizeAttribute>());

        var me = typeof(AuthController).GetMethod(nameof(AuthController.WebMe));
        Assert.NotNull(me);
        Assert.NotNull(me!.GetCustomAttribute<AuthorizeAttribute>());

        // Mobile logout keeps its existing Bearer-authenticated contract.
        var mobileRevoke = typeof(AuthController).GetMethod(nameof(AuthController.Revoke));
        Assert.NotNull(mobileRevoke);
        Assert.NotNull(mobileRevoke!.GetCustomAttribute<AuthorizeAttribute>());
    }

    [Fact]
    public async Task WebLogout_InvalidCsrfToken_IsRejectedWith403()
    {
        using var sp = CsrfServices(isDevelopment: true);
        var issued = IssueCsrf(sp);

        var missing = await ValidateCsrf(sp, "POST", "/api/v1/auth/web/logout");
        Assert.False(missing.Valid);
        Assert.Equal(StatusCodes.Status403Forbidden, missing.Context.Response.StatusCode);

        var invalid = await ValidateCsrf(sp, "POST", "/api/v1/auth/web/logout",
            cookieHeader: issued.CookiePair, headerToken: issued.RequestToken + "tampered");
        Assert.False(invalid.Valid);
        Assert.Equal(StatusCodes.Status403Forbidden, invalid.Context.Response.StatusCode);

        var valid = await ValidateCsrf(sp, "POST", "/api/v1/auth/web/logout",
            cookieHeader: issued.CookiePair, headerToken: issued.RequestToken);
        Assert.True(valid.Valid);
        Assert.NotEqual(StatusCodes.Status403Forbidden, valid.Context.Response.StatusCode);
    }

    [Fact]
    public async Task WebMe_ReturnsAuthenticatedProfile()
    {
        await using var f = new Fixture();
        await f.Initialize();
        var admin = await f.CreateUser("admin@example.com", "Admin");

        var http = ControllerContextFor(f);
        http.User = new ClaimsPrincipal(new ClaimsIdentity([new Claim(ClaimTypes.NameIdentifier, admin.Id)], "test"));
        var result = await Controller(f, http).WebMe();
        var ok = Assert.IsType<OkObjectResult>(result);
        var response = Assert.IsType<ApiResponse<UserProfileDto>>(ok.Value);
        Assert.Equal(admin.Id, response.Data!.Id);
        Assert.Equal("Admin", response.Data.Role);
    }

    // ── Refresh-token storage / revocation / reuse policy ──────────────────

    [Fact]
    public async Task RefreshTokens_AreHashedAtRest_AndRawValueIsNotStored()
    {
        await using var f = new Fixture();
        await f.Initialize();
        var before = DateTime.UtcNow;
        var response = await f.Auth.RegisterAsync(Registration());
        var stored = await f.Db.RefreshTokens.AsNoTracking().SingleAsync();
        Assert.NotEqual(response.RefreshToken, stored.Token);
        Assert.Equal(Hash(response.RefreshToken), stored.Token);
        Assert.Equal(response.User.Id, stored.UserId);
        Assert.False(string.IsNullOrEmpty(stored.SecurityStamp));
        Assert.InRange(stored.ExpiresAt, before.AddDays(7).AddMinutes(-1), DateTime.UtcNow.AddDays(7).AddMinutes(1));
    }

    [Fact]
    public async Task RefreshToken_LifetimeFollowsConfiguredDays_ForStorageAndCookie()
    {
        await using var f = new Fixture();
        await f.Initialize(new() { ["Jwt:RefreshTokenExpiryDays"] = "3" });
        var before = DateTime.UtcNow;
        var response = await f.Auth.RegisterAsync(Registration());
        var stored = await f.Db.RefreshTokens.AsNoTracking().SingleAsync();
        Assert.InRange(stored.ExpiresAt, before.AddDays(3).AddMinutes(-1), DateTime.UtcNow.AddDays(3).AddMinutes(1));

        var admin = await f.CreateUser("admin3@example.com", "Admin");
        var http = ControllerContextFor(f);
        Assert.IsType<OkObjectResult>(await Controller(f, http).WebLogin(new LoginDto { Email = admin.Email!, Password = "Password123" }));
        var refreshHeader = SetCookies(http).Single(h => h.StartsWith("MediScanWeb.RefreshToken=", StringComparison.Ordinal));
        Assert.Contains("max-age=259200", refreshHeader, StringComparison.OrdinalIgnoreCase);
    }

    [Fact]
    public async Task RefreshReuse_RevokesRotatedTokenAndOtherActiveSessionsForSameUser()
    {
        await using var f = new Fixture();
        await f.Initialize();
        var first = await f.Auth.RegisterAsync(Registration());
        var second = await f.Auth.LoginAsync(new LoginDto { Email = first.User.Email, Password = "Password123" });

        var rotated = await f.Auth.RefreshTokenAsync(first.RefreshToken);
        Assert.NotEqual(first.RefreshToken, rotated.RefreshToken);

        var reuse = await Assert.ThrowsAsync<UnauthorizedAccessException>(() => f.Auth.RefreshTokenAsync(first.RefreshToken));
        Assert.Contains("reuse", reuse.Message, StringComparison.OrdinalIgnoreCase);

        // Conservative policy: revoke all active refresh tokens for the affected user.
        Assert.False(await f.Db.RefreshTokens.AsNoTracking().AnyAsync(t => t.UserId == first.User.Id && t.RevokedAt == null));
        await Assert.ThrowsAsync<UnauthorizedAccessException>(() => f.Auth.RefreshTokenAsync(second.RefreshToken));
        await Assert.ThrowsAsync<UnauthorizedAccessException>(() => f.Auth.RefreshTokenAsync(rotated.RefreshToken));
    }

    [Fact]
    public async Task RefreshToken_ExpiredDisabledOrRevokedAccount_IsRejected()
    {
        await using var f = new Fixture();
        await f.Initialize();
        var response = await f.Auth.RegisterAsync(Registration());

        await f.Db.RefreshTokens.Where(t => t.Token == Hash(response.RefreshToken))
            .ExecuteUpdateAsync(t => t.SetProperty(x => x.ExpiresAt, DateTime.UtcNow.AddMinutes(-1)));
        var expired = await Assert.ThrowsAsync<UnauthorizedAccessException>(() => f.Auth.RefreshTokenAsync(response.RefreshToken));
        Assert.Contains("expired", expired.Message, StringComparison.OrdinalIgnoreCase);

        var fresh = await f.Auth.LoginAsync(new LoginDto { Email = response.User.Email, Password = "Password123" });
        await f.Db.Users.Where(u => u.Id == response.User.Id).ExecuteUpdateAsync(u => u.SetProperty(x => x.IsActive, false));
        var disabled = await Assert.ThrowsAsync<UnauthorizedAccessException>(() => f.Auth.RefreshTokenAsync(fresh.RefreshToken));
        Assert.Contains("invalidated", disabled.Message, StringComparison.OrdinalIgnoreCase);

        await f.Db.Users.Where(u => u.Id == response.User.Id).ExecuteUpdateAsync(u => u.SetProperty(x => x.IsActive, true));
        var active = await f.Auth.LoginAsync(new LoginDto { Email = response.User.Email, Password = "Password123" });
        await f.Auth.RevokeTokenAsync(active.RefreshToken, "different-user-id");
        var stillValid = await f.Auth.RefreshTokenAsync(active.RefreshToken);
        Assert.False(string.IsNullOrEmpty(stillValid.RefreshToken));

        await f.Auth.RevokeTokenAsync(active.RefreshToken, response.User.Id);
        var freshAfterRevoke = await f.Auth.LoginAsync(new LoginDto { Email = response.User.Email, Password = "Password123" });
        await f.Auth.RevokeTokenAsync(freshAfterRevoke.RefreshToken, response.User.Id);
        var revoked = await Assert.ThrowsAsync<UnauthorizedAccessException>(() => f.Auth.RefreshTokenAsync(freshAfterRevoke.RefreshToken));
        Assert.Contains("expired or revoked", revoked.Message, StringComparison.OrdinalIgnoreCase);
    }

    [Fact]
    public async Task RefreshToken_AfterSecurityStampChange_IsRejected()
    {
        await using var f = new Fixture();
        await f.Initialize();
        var response = await f.Auth.RegisterAsync(Registration());
        await f.Db.Users.Where(u => u.Id == response.User.Id)
            .ExecuteUpdateAsync(u => u.SetProperty(x => x.SecurityStamp, "rotated-stamp"));
        var error = await Assert.ThrowsAsync<UnauthorizedAccessException>(() => f.Auth.RefreshTokenAsync(response.RefreshToken));
        Assert.Contains("invalidated", error.Message, StringComparison.OrdinalIgnoreCase);
    }
}
