using Microsoft.AspNetCore.Antiforgery;
using Microsoft.AspNetCore.Http;
using Microsoft.Extensions.DependencyInjection;

namespace MediScan.API.Services;

// CSRF validation policy for browser cookie sessions.
// Mobile/native clients authenticate with Authorization: Bearer and do not use
// cookies, so they remain exempt from browser CSRF tokens.
public static class WebAuthCsrf
{
    public static bool RequiresValidation(HttpContext context)
    {
        var method = context.Request.Method;
        var isUnsafe = !HttpMethods.IsGet(method) && !HttpMethods.IsHead(method)
            && !HttpMethods.IsOptions(method) && !HttpMethods.IsTrace(method);
        if (!isUnsafe) return false;

        return context.Request.Path.StartsWithSegments("/api/v1/auth/web")
            || WebAuthCookies.IsCookieAuthenticatedRequest(context);
    }

    public static async Task<bool> ValidateAsync(HttpContext context)
    {
        if (!RequiresValidation(context)) return true;

        var antiforgery = context.RequestServices.GetRequiredService<IAntiforgery>();
        try
        {
            await antiforgery.ValidateRequestAsync(context);
            return true;
        }
        catch (AntiforgeryValidationException)
        {
            context.Response.StatusCode = StatusCodes.Status403Forbidden;
            await context.Response.WriteAsJsonAsync(new { success = false, message = "Invalid or missing CSRF token." });
            return false;
        }
    }
}
