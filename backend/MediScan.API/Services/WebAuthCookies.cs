using System.Net.Http.Headers;
using Microsoft.AspNetCore.Antiforgery;
using Microsoft.AspNetCore.Http;
using Microsoft.Extensions.Configuration;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Hosting;

namespace MediScan.API.Services;

// Handles the HttpOnly authentication cookies used by the web-admin frontend.
// Mobile keeps its existing Bearer-token contract and is unaffected: the cookie
// is only promoted to a Bearer token when no Authorization header is present.
public static class WebAuthCookies
{
    public const string DefaultAccessCookieName = "MediScanWeb.AccessToken";
    public const string DefaultRefreshCookieName = "MediScanWeb.RefreshToken";
    public const string DefaultAccessCookiePath = "/";
    public const string DefaultRefreshCookiePath = "/api/v1/auth/web";
    public const string CsrfCookieName = "MediScanWeb.Csrf";
    public const string CsrfHeaderName = "X-CSRF-TOKEN";
    public const string PromotedFromCookieItemKey = "MediScanWeb.AuthFromCookie";

    public static string AccessCookieName(HttpContext context)
        => context.RequestServices.GetService<IConfiguration>()?.GetValue<string?>("WebAuth:AccessCookieName") ?? DefaultAccessCookieName;

    public static string RefreshCookieName(HttpContext context)
        => context.RequestServices.GetService<IConfiguration>()?.GetValue<string?>("WebAuth:RefreshCookieName") ?? DefaultRefreshCookieName;

    public static string AccessCookiePath(HttpContext context)
        => context.RequestServices.GetService<IConfiguration>()?.GetValue<string?>("WebAuth:AccessCookiePath") ?? DefaultAccessCookiePath;

    public static string RefreshCookiePath(HttpContext context)
        => context.RequestServices.GetService<IConfiguration>()?.GetValue<string?>("WebAuth:RefreshCookiePath") ?? DefaultRefreshCookiePath;

    public static bool ShouldSetSecure(HttpContext context)
    {
        // Production (anything outside Development) is always Secure: never let
        // a configuration or proxy mistake silently emit non-Secure cookies.
        var environment = context.RequestServices.GetService<IHostEnvironment>();
        if (!string.Equals(environment?.EnvironmentName, "Development", StringComparison.OrdinalIgnoreCase))
            return true;
        var config = context.RequestServices.GetService<IConfiguration>();
        return config?.GetValue<bool?>("WebAuth:CookieSecure") ?? false;
    }

    public static SameSiteMode ResolveSameSite(IConfiguration? config)
    {
        var value = config?.GetValue<string?>("WebAuth:CookieSameSite");
        if (string.Equals(value, "Strict", StringComparison.OrdinalIgnoreCase)) return SameSiteMode.Strict;
        if (string.Equals(value, "None", StringComparison.OrdinalIgnoreCase)) return SameSiteMode.None;
        return SameSiteMode.Lax;
    }

    public static SameSiteMode SameSite(HttpContext context)
        => ResolveSameSite(context.RequestServices.GetService<IConfiguration>());

    public static int AccessTokenMaxAgeMinutes(HttpContext context)
    {
        var minutes = context.RequestServices.GetService<IConfiguration>()?.GetValue<int?>("Jwt:ExpiryMinutes") ?? 60;
        return minutes > 0 ? minutes : 60;
    }

    public static int RefreshTokenMaxAgeDays(HttpContext context)
    {
        var days = context.RequestServices.GetService<IConfiguration>()?.GetValue<int?>("Jwt:RefreshTokenExpiryDays") ?? 7;
        return days > 0 ? days : 7;
    }

    public static void ConfigureAntiforgery(AntiforgeryOptions options, IConfiguration? config, bool isDevelopment)
    {
        var sameSite = ResolveSameSite(config);
        options.HeaderName = CsrfHeaderName;
        options.Cookie.Name = CsrfCookieName;
        options.Cookie.HttpOnly = true;
        options.Cookie.SameSite = sameSite;
        // Never issue a non-Secure antiforgery cookie outside Development,
        // even if TLS is terminated upstream and this process sees HTTP.
        options.Cookie.SecurePolicy = !isDevelopment || sameSite == SameSiteMode.None
            ? CookieSecurePolicy.Always
            : CookieSecurePolicy.SameAsRequest;
        options.Cookie.Path = "/";
    }

    public static void Apply(HttpContext context, string accessToken, string refreshToken)
    {
        Append(context, AccessCookieName(context), accessToken, AccessCookiePath(context), TimeSpan.FromMinutes(AccessTokenMaxAgeMinutes(context)));
        Append(context, RefreshCookieName(context), refreshToken, RefreshCookiePath(context), TimeSpan.FromDays(RefreshTokenMaxAgeDays(context)));
    }

    public static void Clear(HttpContext context)
    {
        Expire(context, AccessCookieName(context), AccessCookiePath(context));
        Expire(context, RefreshCookieName(context), RefreshCookiePath(context));
        // Also expire legacy/default paths to avoid stale cookies after config changes.
        if (AccessCookiePath(context) != DefaultAccessCookiePath)
            Expire(context, AccessCookieName(context), DefaultAccessCookiePath);
        if (RefreshCookiePath(context) != DefaultRefreshCookiePath)
            Expire(context, RefreshCookieName(context), DefaultRefreshCookiePath);
    }

    private static void Append(HttpContext context, string name, string value, string path, TimeSpan maxAge)
    {
        var sameSite = SameSite(context);
        context.Response.Cookies.Append(name, value, new CookieOptions
        {
            HttpOnly = true,
            Secure = ShouldSetSecure(context) || sameSite == SameSiteMode.None,
            SameSite = sameSite,
            Path = path,
            MaxAge = maxAge,
            IsEssential = true,
        });
    }

    private static void Expire(HttpContext context, string name, string path)
    {
        var sameSite = SameSite(context);
        context.Response.Cookies.Append(name, string.Empty, new CookieOptions
        {
            HttpOnly = true,
            Secure = ShouldSetSecure(context) || sameSite == SameSiteMode.None,
            SameSite = sameSite,
            Path = path,
            Expires = DateTimeOffset.UnixEpoch,
            MaxAge = TimeSpan.Zero,
            IsEssential = true,
        });
    }

    public static string? ReadAccessToken(HttpContext context)
        => context.Request.Cookies[AccessCookieName(context)];

    public static string? ReadRefreshToken(HttpContext context)
        => context.Request.Cookies[RefreshCookieName(context)];

    // Promotes the access cookie to a Bearer token only when no Authorization
    // header is present, so existing mobile Bearer clients are unaffected.
    public static void EnsureAuthorizationFromCookie(HttpContext context)
    {
        if (context.Request.Headers.ContainsKey("Authorization")) return;
        var token = ReadAccessToken(context);
        if (!string.IsNullOrEmpty(token))
        {
            context.Request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", token).ToString();
            context.Items[PromotedFromCookieItemKey] = true;
        }
    }

    // True when this request is using cookie-based web auth. Checks the
    // promotion marker too, because the JWT handler adds an Authorization
    // header when it promotes the access cookie.
    public static bool IsCookieAuthenticatedRequest(HttpContext context)
        => context.Items[PromotedFromCookieItemKey] is true
           || (!context.Request.Headers.ContainsKey("Authorization")
               && !string.IsNullOrEmpty(ReadAccessToken(context)));
}
