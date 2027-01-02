using System.Security.Claims;
using MediScan.Core.DTOs.Common;
using MediScan.Core.Interfaces;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.Mvc.Filters;

namespace MediScan.API.Controllers;

// Runs after Admin + Development + module authorization and before any AI call.
// An operator declaration records permission to use a fixture, never patient consent.
public sealed class ResearchUploadFilter(IAuditService audit, IConfiguration config) : IAsyncActionFilter
{
    public const string Header = "X-Research-Input";

    public async Task OnActionExecutionAsync(ActionExecutingContext context, ActionExecutionDelegate next)
    {
        var http = context.HttpContext;
        http.Response.Headers.CacheControl = "no-store";
        var id = http.User.FindFirstValue(ClaimTypes.NameIdentifier);
        var declaration = http.Request.Headers[Header].ToString();
        var local = http.Connection.RemoteIpAddress is { } address && System.Net.IPAddress.IsLoopback(address);
        if (declaration == "authorized-research"
            && (!config.GetValue<bool>("Research:AllowAuthorizedImages") || !(http.Request.IsHttps || local)))
        {
            context.Result = new ForbidResult();
            return;
        }
        if (string.IsNullOrWhiteSpace(id) || declaration is not ("synthetic" or "authorized-research")
            || !http.Request.HasFormContentType || http.Request.Form.Files.Count != 1 || http.Request.Form.Count != 0)
        {
            context.Result = new BadRequestObjectResult(ApiResponse<object>.Fail("Declare the input and send one image."));
            return;
        }
        var module = context.Controller switch
        {
            FiveClassSkinController => "Skin",
            WoundResearchController => "Wound",
            ConjunctivaResearchController => "Conjunctiva",
            _ => throw new InvalidOperationException("Unknown research module")
        };
        var action = declaration == "synthetic" ? $"Synthetic{module}DemoRequested" : $"Authorized{module}ResearchRequested";
        await audit.LogAsync(action, "Research", userId: id, ipAddress: http.Connection.RemoteIpAddress?.ToString());
        await next();
    }

    internal static ObjectResult Unavailable(Exception error, string message)
    {
        var reason = error switch
        {
            OperationCanceledException => "timeout",
            HttpRequestException { StatusCode: System.Net.HttpStatusCode.FailedDependency } => "model-unavailable",
            HttpRequestException { StatusCode: System.Net.HttpStatusCode.BadGateway } => "invalid-response",
            HttpRequestException { StatusCode: System.Net.HttpStatusCode.Forbidden } => "input-disabled",
            _ => "service-unavailable"
        };
        return new ObjectResult(ApiResponse<object>.Fail(message, [reason])) { StatusCode = 503 };
    }
}
