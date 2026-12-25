using System.Net;
using MediScan.Core.Entities;
using MediScan.Core.Interfaces;
using MediScan.Infra.External;
using Microsoft.Extensions.Configuration;
using Microsoft.Extensions.Logging.Abstractions;

namespace MediScan.Tests;

// Regression tests for the APP-1 containment of the GPT-4o RecommendationService:
// the feature is disabled by default, fails closed, and must never initiate
// an external provider request while disabled.
public class RecommendationServiceContainmentTests
{
    private sealed class RecordingHandler : HttpMessageHandler
    {
        public int CallCount;

        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
        {
            CallCount++;
            throw new InvalidOperationException("The external GPT provider must not be called while the feature is disabled.");
        }
    }

    private static RecommendationService NewService(out RecordingHandler handler)
    {
        handler = new RecordingHandler();
        var config = new ConfigurationBuilder().Build();
        var service = new RecommendationService(new HttpClient(handler), config, NullLogger<RecommendationService>.Instance);
        return service;
    }

    [Fact]
    public async Task GetScanAdviceIsDisabledByDefaultAndNeverCallsTheProvider()
    {
        var service = NewService(out var handler);
        var result = await service.GetScanAdviceAsync(
            ScanType.SkinDisease,
            "Inconclusive — clinical model not validated",
            0f,
            new User { AgeYears = 30, Gender = "female", MedicalHistory = "diabetes" });

        Assert.Equal(0, handler.CallCount);
        Assert.Contains(result.KeyPoints, kp => kp.Contains("not a medical diagnosis"));
        Assert.DoesNotContain("diabetes", result.LifestyleAdvice + result.DietAdvice + result.WhenToSeeDoctor + result.NextScanReason);
    }

    [Fact]
    public async Task AnalyzePrescriptionSafetyIsDisabledByDefaultAndNeverCallsTheProvider()
    {
        var service = NewService(out var handler);
        var result = await service.AnalyzePrescriptionSafetyAsync(new List<string> { "metformin" }, "30", "diabetes");

        Assert.Equal(0, handler.CallCount);
        Assert.Equal("Unable to analyze prescription at this time. Please consult your pharmacist.", result.Summary);
        Assert.Equal(new List<string> { "Always consult a licensed pharmacist before starting any medication." }, result.Recommendations);
    }

    [Fact]
    public async Task EnrichDrugInfoIsDisabledByDefaultAndNeverCallsTheProvider()
    {
        var service = NewService(out var handler);
        var result = await service.EnrichDrugInfoAsync("aspirin", "raw information");

        Assert.Equal(0, handler.CallCount);
        Assert.StartsWith("aspirin: Please consult your pharmacist or doctor for complete information.", result);
    }

    [Fact]
    public async Task EnabledWithoutAzureConfigurationStillSkipsProvider()
    {
        var handler = new RecordingHandler();
        var config = new ConfigurationBuilder()
            .AddInMemoryCollection(new Dictionary<string, string?> { ["Recommendation:Enabled"] = "true" })
            .Build();
        var service = new RecommendationService(new HttpClient(handler), config, NullLogger<RecommendationService>.Instance);

        var result = await service.GetScanAdviceAsync(ScanType.SkinDisease, "Inconclusive — clinical model not validated", 0f);

        Assert.Equal(0, handler.CallCount);
        Assert.Contains(result.KeyPoints, kp => kp.Contains("not a medical diagnosis"));
    }

    [Fact]
    public void RecommendationServiceSourceContainsNoHipaaClaims()
    {
        string? path = null;
        var current = new DirectoryInfo(AppContext.BaseDirectory);
        while (current != null && path == null)
        {
            try
            {
                var match = Directory.EnumerateFiles(current.FullName, "RecommendationService.cs", SearchOption.AllDirectories).FirstOrDefault();
                if (match != null) { path = match; break; }
            }
            catch (Exception) { /* keep walking */ }
            current = current.Parent;
        }

        Assert.NotNull(path);
        var text = File.ReadAllText(path!);
        Assert.DoesNotContain("HIPAA", text, StringComparison.OrdinalIgnoreCase);
    }
}
