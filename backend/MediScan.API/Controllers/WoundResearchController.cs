using System.Security.Claims;
using MediScan.Core.DTOs.Common;
using MediScan.Core.Interfaces;
using MediScan.Infra.External;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.RateLimiting;

namespace MediScan.API.Controllers;

[ApiController, Authorize(Policy = "WoundDemo"), Route("api/v1/research/wound")]
public sealed class WoundResearchController(WoundResearchService service, IAuditService audit) : ControllerBase
{
    [HttpPost("segment"), RequestSizeLimit(11 * 1024 * 1024), EnableRateLimiting("auth")]
    public async Task<IActionResult> Segment(IFormFile image, CancellationToken ct)
    {
        Response.Headers.CacheControl = "no-store";
        var id = User.FindFirstValue(ClaimTypes.NameIdentifier);
        if (string.IsNullOrWhiteSpace(id) || Request.Headers["X-Research-Input"].ToString() != "synthetic")
            return BadRequest(ApiResponse<object>.Fail("Synthetic demo input required."));
        var media = image?.ContentType?.Split(';')[0].Trim().ToLowerInvariant();
        if (image == null || Request.Form.Files.Count != 1 || Request.Form.Count != 0
            || image.Length is <= 0 or > 10485760
            || media is not ("image/png" or "image/jpeg" or "image/webp"))
            return BadRequest(ApiResponse<object>.Fail("Invalid demo image."));
        await audit.LogAsync("SyntheticWoundDemoRequested", "Research", userId: id,
            ipAddress: HttpContext.Connection.RemoteIpAddress?.ToString(), userAgent: Request.Headers.UserAgent.ToString());
        try
        {
            await using var stream = image.OpenReadStream();
            var result = await service.SegmentAsync(stream, media, ct);
            return Ok(ApiResponse<WoundResearchResult>.Ok(result));
        }
        catch (ArgumentException)
        {
            return BadRequest(ApiResponse<object>.Fail("Invalid demo image."));
        }
        catch (Exception ex) when (ex is HttpRequestException or IOException
            || (ex is OperationCanceledException && !ct.IsCancellationRequested))
        {
            return StatusCode(503, ApiResponse<object>.Fail("Wound research is temporarily unavailable."));
        }
    }
}
