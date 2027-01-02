using MediScan.Core.DTOs.Common;
using MediScan.Infra.External;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.RateLimiting;

namespace MediScan.API.Controllers;

[ApiController, Authorize(Policy = "ConjunctivaDemo"), TypeFilter(typeof(ResearchUploadFilter)), Route("api/v1/research/anemia")]
public sealed class ConjunctivaResearchController(ConjunctivaResearchService service) : ControllerBase
{
    [HttpPost("conjunctiva-roi"), RequestSizeLimit(11 * 1024 * 1024), EnableRateLimiting("auth")]
    public async Task<IActionResult> Segment(IFormFile image, CancellationToken ct)
    {
        var media = image?.ContentType?.Split(';')[0].Trim().ToLowerInvariant();
        if (image == null
            || image.Length is <= 0 or > 10485760
            || media is not ("image/png" or "image/jpeg" or "image/webp"))
            return BadRequest(ApiResponse<object>.Fail("Invalid demo image."));
        try
        {
            await using var stream = image.OpenReadStream();
            var result = await service.SegmentAsync(stream, media, ct,
                Request.Headers[ResearchUploadFilter.Header].ToString());
            return Ok(ApiResponse<ConjunctivaResearchResult>.Ok(result));
        }
        catch (ArgumentException)
        {
            return BadRequest(ApiResponse<object>.Fail("Invalid demo image."));
        }
        catch (Exception ex) when (ex is HttpRequestException or IOException
            || (ex is OperationCanceledException && !ct.IsCancellationRequested))
        {
            return ResearchUploadFilter.Unavailable(ex, "Conjunctiva research is temporarily unavailable.");
        }
    }
}
