using System.Security.Claims;
using Microsoft.AspNetCore.Mvc.Filters;
using MediScan.Core.DTOs.Common;
using MediScan.Core.Interfaces;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.RateLimiting;

namespace MediScan.API.Controllers;

[ApiController, Authorize(Policy = "FiveClassDemo"), TypeFilter(typeof(SyntheticSkinAuditFilter)), Route("api/v1/research/skin")]
public sealed class FiveClassSkinController(IFiveClassSkinResearchService service) : ControllerBase
{
    private const long MaxImageBytes = 10 * 1024 * 1024;
    private const string InvalidImageMessage =
        "The image could not be processed. Use a clear JPEG, PNG or WebP image under 10 MB.";
    private const string UnavailableMessage =
        "Five-class skin research is temporarily unavailable. Please try again later.";
    private static readonly HashSet<string> AllowedContentTypes = new(StringComparer.OrdinalIgnoreCase)
    {
        "image/jpeg",
        "image/png",
        "image/webp"
    };

    [HttpPost("five-class"), RequestSizeLimit(11 * 1024 * 1024), EnableRateLimiting("auth")]
    public async Task<IActionResult> Predict(IFormFile image, CancellationToken cancellationToken)
    {
        if (image is null || image.Length == 0 || image.Length > MaxImageBytes)
            return BadRequest(ApiResponse<object>.Fail("Choose an image under 10 MB."));
        var contentType = (image.ContentType ?? string.Empty).Split(';')[0].Trim().ToLowerInvariant();
        if (!AllowedContentTypes.Contains(contentType))
            return BadRequest(ApiResponse<object>.Fail("Only JPEG, PNG and WebP images are supported."));

        Response.Headers.CacheControl = "no-store";
        try
        {
            await using var stream = image.OpenReadStream();
            var result = await service.PredictAsync(stream, contentType, cancellationToken);
            return Ok(ApiResponse<FiveClassSkinResult>.Ok(result));
        }
        catch (ArgumentException)
        {
            return BadRequest(ApiResponse<object>.Fail(InvalidImageMessage));
        }
        catch (OperationCanceledException) when (!cancellationToken.IsCancellationRequested)
        {
            return StatusCode(503, ApiResponse<object>.Fail(UnavailableMessage));
        }
        catch (HttpRequestException)
        {
            return StatusCode(503, ApiResponse<object>.Fail(UnavailableMessage));
        }
        catch (IOException)
        {
            return StatusCode(503, ApiResponse<object>.Fail(UnavailableMessage));
        }
    }
}

/// Records the operator's declaration before forwarding. This is not patient consent.
public sealed class SyntheticSkinAuditFilter(IAuditService audit) : IAsyncActionFilter
{
    public async Task OnActionExecutionAsync(ActionExecutingContext context, ActionExecutionDelegate next)
    {
        var http = context.HttpContext;
        var id = http.User.FindFirstValue(ClaimTypes.NameIdentifier);
        if (string.IsNullOrEmpty(id) || http.Request.Headers["X-Research-Input"].ToString() != "synthetic")
        {
            context.Result = new BadRequestObjectResult(ApiResponse<object>.Fail("Synthetic demo input required."));
            return;
        }
        var ipAddress = http.Connection.RemoteIpAddress?.ToString();
        var userAgent = http.Request.Headers["User-Agent"].ToString();
        await audit.LogAsync("SyntheticSkinDemoRequested", "Research", userId: id,
            ipAddress: ipAddress, userAgent: userAgent);
        await next();
    }
}
