using MediScan.Core.DTOs.Common;
using MediScan.Core.Interfaces;
using System.Net;
using System.Text.Json;

namespace MediScan.API.Middleware;

public class ExceptionMiddleware
{
    private readonly RequestDelegate _next;
    private readonly ILogger<ExceptionMiddleware> _logger;

    public ExceptionMiddleware(RequestDelegate next, ILogger<ExceptionMiddleware> logger)
    {
        _next = next;
        _logger = logger;
    }

    public async Task InvokeAsync(HttpContext context)
    {
        try
        {
            await _next(context);
        }
        catch (KeyNotFoundException ex)
        {
            await WriteError(context, HttpStatusCode.NotFound, ex.Message);
        }
        catch (UnauthorizedAccessException ex)
        {
            await WriteError(context, HttpStatusCode.Unauthorized, ex.Message);
        }
        catch (ArgumentException ex)
        {
            await WriteError(context, HttpStatusCode.BadRequest, ex.Message);
        }
        catch (MediScan.API.Services.AuthConfigurationException ex)
        {
            await WriteError(context, HttpStatusCode.ServiceUnavailable, ex.Message);
        }
        catch (PhotoUploadUnavailableException ex)
        {
            var dependency = ex.Stage == PhotoUploadStage.Normalization ? "photo normalization service" : "configured photo storage";
            _logger.LogWarning("Photo upload dependency {Dependency} failed; trace {TraceId}", dependency, context.TraceIdentifier);
            var message = ex.Stage == PhotoUploadStage.Normalization
                ? $"Photo processing is temporarily unavailable, so your photo was not saved. Please retry later. Reference: {context.TraceIdentifier}"
                : $"Private photo storage is temporarily unavailable, so your photo was not saved. Please retry later. Reference: {context.TraceIdentifier}";
            await WriteError(context, HttpStatusCode.ServiceUnavailable, message);
        }
        catch (HttpRequestException ex)
        {
            if (context.Request.Path.StartsWithSegments("/api/v1/scan"))
            {
                _logger.LogWarning("Scan photo storage failed ({FailureType}); trace {TraceId}",
                    ex.GetType().Name, context.TraceIdentifier);
                await WriteError(context, HttpStatusCode.ServiceUnavailable,
                    $"Photo could not be saved because private photo storage is temporarily unavailable. Your photo was not added to history. Please retry later. Reference: {context.TraceIdentifier}");
                return;
            }
            await WriteError(context, HttpStatusCode.ServiceUnavailable,
                "A connected service is temporarily unavailable. Please try again later.");
        }
        catch (OperationCanceledException) when (!context.RequestAborted.IsCancellationRequested)
        {
            await WriteError(context, HttpStatusCode.ServiceUnavailable,
                "Processing timed out. Please try again later.");
        }
        catch (OperationCanceledException) when (context.RequestAborted.IsCancellationRequested)
        {
            // Client disconnected; do not journal request/provider contents or write another response.
        }
        catch (Microsoft.IdentityModel.Tokens.SecurityTokenException)
        {
            await WriteError(context, HttpStatusCode.Unauthorized, "Google identity could not be verified. Please sign in again.");
        }
        catch (Exception ex)
        {
            _logger.LogError("Unhandled {ExceptionType}; trace {TraceId}", ex.GetType().Name, context.TraceIdentifier);
            await WriteError(context, HttpStatusCode.InternalServerError,
                "An unexpected error occurred. Please try again.");
        }
    }

    private static async Task WriteError(HttpContext context, HttpStatusCode code, string message)
    {
        if (context.Response.HasStarted) { context.Abort(); return; }
        context.Response.StatusCode = (int)code;
        context.Response.ContentType = "application/json";

        var response = ApiResponse<object>.Fail(message);
        var json = JsonSerializer.Serialize(response, new JsonSerializerOptions
        {
            PropertyNamingPolicy = JsonNamingPolicy.CamelCase
        });

        await context.Response.WriteAsync(json);
    }
}
