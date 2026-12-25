using System.Text.Json;
using MediScan.Core.DTOs.Doctor;
using MediScan.Core.Entities;
using MediScan.Core.Interfaces;
using MediScan.Core.Services;
using MediScan.Infra.Data;
using MediScan.Infra.Repositories;
using Microsoft.AspNetCore.Identity;
using Microsoft.Data.Sqlite;
using Microsoft.EntityFrameworkCore;
using Microsoft.Extensions.DependencyInjection;

namespace MediScan.Tests;

// Regression tests for APP-3A doctor-facing projections: policy-compatible
// records surface the release policy result, legacy stored claims/details/
// recommendations fail closed, and doctor DTOs never expose image URLs.
public class DoctorScanPolicyTests
{
    private sealed class Fixture : IAsyncDisposable
    {
        private readonly SqliteConnection connection = new("Data Source=:memory:");
        private ServiceProvider provider = null!;

        public AppDbContext Db => provider.GetRequiredService<AppDbContext>();
        public UserManager<ApplicationUser> Users => provider.GetRequiredService<UserManager<ApplicationUser>>();
        public DoctorService Doctors => provider.GetRequiredService<DoctorService>();

        public async Task Initialize()
        {
            await connection.OpenAsync();
            var services = new ServiceCollection();
            services.AddLogging();
            services.AddDbContext<AppDbContext>(o => o.UseSqlite(connection));
            services.AddIdentityCore<ApplicationUser>(o =>
                {
                    o.User.RequireUniqueEmail = true;
                    o.Password.RequiredLength = 8;
                    o.Password.RequireNonAlphanumeric = false;
                })
                .AddEntityFrameworkStores<AppDbContext>();
            services.AddScoped<IAuditService, AuditService>();
            services.AddScoped<IAppDbContext>(sp =>
                (IAppDbContext)sp.GetRequiredService<AppDbContext>());
            services.AddScoped<DoctorService>();
            provider = services.BuildServiceProvider();
            await Db.Database.EnsureCreatedAsync();
        }

        public async Task<ApplicationUser> CreateUser(string email, string role)
        {
            var user = new ApplicationUser
            {
                FullName = $"{role} Member",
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

        public async ValueTask DisposeAsync()
        {
            await provider.DisposeAsync();
            await connection.DisposeAsync();
        }
    }

    [Fact]
    public async Task DoctorProjectionsApplyPolicyWithoutLegacyFieldsOrImageUrls()
    {
        await using var f = new Fixture();
        await f.Initialize();
        var doctor = await f.CreateUser("doctor@example.com", "Doctor");
        var patient = await f.CreateUser("patient@example.com", "User");
        f.Db.PatientConsents.Add(new PatientConsent
        {
            DoctorUserId = doctor.Id,
            PatientUserId = patient.Id,
            Status = ConsentStatus.Granted,
            RespondedAt = DateTime.UtcNow,
            AllowedScanTypesJson = null,
        });

        var now = DateTime.UtcNow;
        var currentPolicy = ClinicalScanPolicy.ForCurrentRelease(ScanType.Anemia);
        var current = new ScanRecord
        {
            UserId = patient.Id,
            ScanType = ScanType.Anemia,
            Status = ScanStatus.Completed,
            DetectionResult = currentPolicy.DetectionResult,
            ConfidenceScore = null,
            DetectionDetails = currentPolicy.DetectionDetails,
            AiRecommendation = currentPolicy.Recommendation,
            ImageUrl = "/api/v1/media/scans/patient/current.png",
            ImageBlobName = "scans/patient/current.png",
            CreatedAt = now.AddHours(-1),
            CompletedAt = now.AddHours(-1).AddMinutes(1),
        };
        var legacy = new ScanRecord
        {
            UserId = patient.Id,
            ScanType = ScanType.SkinDisease,
            Status = ScanStatus.Completed,
            DetectionResult = "Legacy diagnosis: skin cancer",
            ConfidenceScore = 0.97f,
            DetectionDetails = "{\"clinical_approved\":true,\"legacy_detail\":\"secret-detail\"}",
            AiRecommendation = "Take legacy-drug",
            NextScanRecommendation = "Scan in 1 day",
            NextScanDate = now.AddDays(1),
            ImageUrl = "/api/v1/media/scans/patient/legacy.png",
            ImageBlobName = "scans/patient/legacy.png",
            CreatedAt = now,
            CompletedAt = now.AddMinutes(1),
        };
        f.Db.ScanRecords.AddRange(current, legacy);
        await f.Db.SaveChangesAsync();

        var summary = Assert.Single(await f.Doctors.GetMyPatientsAsync(doctor.Id));
        var expectedSummary = ClinicalScanPolicy.ForCurrentRelease(ScanType.SkinDisease);
        Assert.Equal(2, summary.TotalScans);
        Assert.Equal(legacy.CreatedAt, summary.LastScanDate);
        Assert.Equal(expectedSummary.DetectionResult, summary.LastScanResult);
        Assert.DoesNotContain("Legacy diagnosis", summary.LastScanResult);

        var history = await f.Doctors.GetPatientScansAsync(doctor.Id, patient.Id);
        Assert.Equal(2, history.TotalCount);
        var historyLegacy = Assert.Single(history.Scans, s => s.Id == legacy.Id);
        var historyCurrent = Assert.Single(history.Scans, s => s.Id == current.Id);

        AssertSafeProjection(historyLegacy, legacy, expectedSummary);
        AssertSafeProjection(historyCurrent, current, currentPolicy);
        Assert.NotEqual("Legacy diagnosis: skin cancer", historyLegacy.DetectionResult);
        Assert.NotEqual(0.97f, historyLegacy.ConfidenceScore);
        Assert.NotEqual("Take legacy-drug", historyLegacy.AiRecommendation);
        Assert.Null(historyLegacy.NextScanDate);

        var detail = await f.Doctors.GetPatientScanAsync(doctor.Id, patient.Id, legacy.Id);
        Assert.NotNull(detail);
        AssertSafeProjection(detail!, legacy, expectedSummary);

        var detailCurrent = await f.Doctors.GetPatientScanAsync(doctor.Id, patient.Id, current.Id);
        Assert.NotNull(detailCurrent);
        AssertSafeProjection(detailCurrent!, current, currentPolicy);

        foreach (var dto in new[] { historyLegacy, historyCurrent, detail!, detailCurrent! })
        {
            var json = JsonSerializer.Serialize(dto, new JsonSerializerOptions
            {
                PropertyNamingPolicy = JsonNamingPolicy.CamelCase,
            });
            Assert.DoesNotContain("imageUrl", json, StringComparison.OrdinalIgnoreCase);
            Assert.DoesNotContain("imageBlobName", json, StringComparison.OrdinalIgnoreCase);
            Assert.DoesNotContain("Legacy diagnosis", json);
            Assert.DoesNotContain("legacy-drug", json);
            Assert.DoesNotContain("secret-detail", json);
            Assert.DoesNotContain("Scan in 1 day", json);
            Assert.DoesNotContain("/api/v1/media", json);
        }

        Assert.Null(typeof(DoctorScanResultDto).GetProperty("ImageUrl"));
        Assert.Null(typeof(DoctorScanResultDto).GetProperty("ImageBlobName"));
        Assert.Null(typeof(PatientSummaryDto).GetProperty("ImageUrl"));

        var viewAudits = await f.Db.AuditLogs
            .Where(l => l.Action == "Doctor.ViewPatientData")
            .ToListAsync();
        Assert.Equal(3, viewAudits.Count);
        Assert.All(viewAudits, log =>
        {
            Assert.Equal(doctor.Id, log.UserId);
            Assert.Equal($"patientId={patient.Id}", log.NewValues);
        });
    }

    [Fact]
    public async Task NonCompletedLegacyRecordsAlsoUseExactPolicyResult()
    {
        await using var f = new Fixture();
        await f.Initialize();
        var doctor = await f.CreateUser("doctor@example.com", "Doctor");
        var patient = await f.CreateUser("patient@example.com", "User");
        f.Db.PatientConsents.Add(new PatientConsent
        {
            DoctorUserId = doctor.Id,
            PatientUserId = patient.Id,
            Status = ConsentStatus.Granted,
            RespondedAt = DateTime.UtcNow,
        });
        var now = DateTime.UtcNow;
        var failed = new ScanRecord
        {
            UserId = patient.Id,
            ScanType = ScanType.Anemia,
            Status = ScanStatus.Failed,
            DetectionResult = "Failed legacy prediction",
            ConfidenceScore = 0.88f,
            DetectionDetails = "{\"clinical_approved\":true}",
            AiRecommendation = "Failed legacy-drug",
            ImageUrl = "/api/v1/media/scans/patient/failed.png",
            CreatedAt = now.AddHours(-1),
        };
        var pending = new ScanRecord
        {
            UserId = patient.Id,
            ScanType = ScanType.Wound,
            Status = ScanStatus.Pending,
            DetectionResult = "Pending legacy diagnosis",
            ConfidenceScore = 0.91f,
            DetectionDetails = "{\"clinical_inference\":true}",
            AiRecommendation = "Pending legacy-drug",
            NextScanRecommendation = "Scan tomorrow",
            NextScanDate = now.AddDays(1),
            ImageUrl = "/api/v1/media/scans/patient/pending.png",
            CreatedAt = now,
        };
        f.Db.ScanRecords.AddRange(failed, pending);
        await f.Db.SaveChangesAsync();

        var summary = Assert.Single(await f.Doctors.GetMyPatientsAsync(doctor.Id));
        Assert.Equal(
            ClinicalScanPolicy.ForCurrentRelease(ScanType.Wound).DetectionResult,
            summary.LastScanResult);
        Assert.DoesNotContain("Pending legacy", summary.LastScanResult);

        var history = await f.Doctors.GetPatientScansAsync(doctor.Id, patient.Id);
        var historyPending = Assert.Single(history.Scans, s => s.Id == pending.Id);
        var historyFailed = Assert.Single(history.Scans, s => s.Id == failed.Id);
        Assert.Equal(ScanStatus.Pending, historyPending.Status);
        Assert.Equal(ScanStatus.Failed, historyFailed.Status);
        AssertSafeProjection(historyPending, pending,
            ClinicalScanPolicy.ForCurrentRelease(ScanType.Wound));
        AssertSafeProjection(historyFailed, failed,
            ClinicalScanPolicy.ForCurrentRelease(ScanType.Anemia));

        var detail = await f.Doctors.GetPatientScanAsync(doctor.Id, patient.Id, pending.Id);
        Assert.NotNull(detail);
        AssertSafeProjection(detail!, pending,
            ClinicalScanPolicy.ForCurrentRelease(ScanType.Wound));
        Assert.Equal(ScanStatus.Pending, detail!.Status);
    }

    private static void AssertSafeProjection(
        DoctorScanResultDto actual, ScanRecord source, AiInferenceResult expected)
    {
        Assert.Equal(source.Id, actual.Id);
        Assert.Equal(source.ScanType, actual.ScanType);
        Assert.Equal(source.Status, actual.Status);
        Assert.Equal(source.CreatedAt, actual.CreatedAt);
        Assert.Equal(source.CompletedAt, actual.CompletedAt);
        Assert.Equal(expected.DetectionResult, actual.DetectionResult);
        Assert.NotNull(actual.ConfidenceScore);
        Assert.Equal(expected.ConfidenceScore, actual.ConfidenceScore.Value);
        Assert.Equal(expected.DetectionDetails, actual.DetectionDetails);
        Assert.Equal(expected.Recommendation, actual.AiRecommendation);
        Assert.Null(actual.NextScanRecommendation);
        Assert.Null(actual.NextScanDate);
    }
}
