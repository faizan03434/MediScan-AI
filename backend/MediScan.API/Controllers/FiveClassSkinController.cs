using MediScan.Core.DTOs.Common;
using MediScan.Core.Interfaces;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.RateLimiting;

namespace MediScan.API.Controllers;

[ApiController, Authorize(Policy = "FiveClassDemo"), TypeFilter(typeof(ResearchUploadFilter)), Route("api/v1/research/skin")]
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
            var result = await service.PredictAsync(stream, contentType, cancellationToken,
                Request.Headers[ResearchUploadFilter.Header].ToString());
            return Ok(ApiResponse<FiveClassSkinResult>.Ok(result));
        }
        catch (ArgumentException)
        {
            return BadRequest(ApiResponse<object>.Fail(InvalidImageMessage));
        }
        catch (Exception ex) when (ex is HttpRequestException or IOException
            || (ex is OperationCanceledException && !cancellationToken.IsCancellationRequested))
        {
            return ResearchUploadFilter.Unavailable(ex, UnavailableMessage);
        }
    }
}
