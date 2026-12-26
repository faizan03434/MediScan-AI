using System.Reflection;
using System.Security.Claims;
using MediScan.API.Controllers;
using MediScan.Core.DTOs.Common;
using MediScan.Core.DTOs.Doctor;
using MediScan.Core.DTOs.Scan;
using MediScan.Core.Entities;
using MediScan.Core.Interfaces;
using MediScan.Core.Services;
using MediScan.Infra.Data;
using MediScan.Infra.Repositories;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Identity;
using Microsoft.AspNetCore.Mvc;
using Microsoft.Data.Sqlite;
using Microsoft.EntityFrameworkCore;
using Microsoft.Extensions.DependencyInjection;

namespace MediScan.Tests;

// Regression tests for APP-3 consent scope enforcement: AllowedScanTypesJson
// restricts doctor-facing summaries, history, and scan detail; omitted scope
// remains unrestricted, while malformed/empty stored scopes fail closed.
public class DoctorConsentScopeTests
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

        public async Task<ConsentSummaryDto> GrantAsync(
            ApplicationUser doctor, ApplicationUser patient, List<string>? scanTypes)
        {
            var request = await Doctors.RequestConsentAsync(doctor.Id, new RequestConsentDto
            {
                PatientEmail = patient.Email!,
                ScanTypes = scanTypes,
            });
            return await Doctors.RespondToConsentAsync(patient.Id, request.Id, new RespondConsentDto { Grant = true });
        }

        public async ValueTask DisposeAsync()
        {
            await provider.DisposeAsync();
            await connection.DisposeAsync();
        }
    }

    [Fact]
    public async Task ConsentRequestRejectsEmptyUnknownOrNonCanonicalScanTypes()
    {
        await using var f = new Fixture();
        await f.Initialize();
        var doctor = await f.CreateUser("doctor@example.com", "Doctor");
        var patient = await f.CreateUser("patient@example.com", "User");

        var invalidScopes = new[]
        {
            new List<string>(),
            new() { "NotAScan" },
            new() { "anemia" },
            new() { "1" },
            new() { "Anemia", "NotAScan" },
        };

        foreach (var scope in invalidScopes)
        {
            await Assert.ThrowsAsync<ArgumentException>(() =>
                f.Doctors.RequestConsentAsync(doctor.Id, new RequestConsentDto
                {
                    PatientEmail = patient.Email!,
                    ScanTypes = scope,
                }));
        }

        Assert.Empty(await f.Db.PatientConsents.ToListAsync());
    }

    [Fact]
    public async Task RestrictedConsentFiltersSummaryHistoryAndScanDetail()
    {
        await using var f = new Fixture();
        await f.Initialize();
        var doctor = await f.CreateUser("doctor@example.com", "Doctor");
        var patient = await f.CreateUser("patient@example.com", "User");
        var consent = await f.GrantAsync(doctor, patient, new() { "Anemia" });
        Assert.Equal("[\"Anemia\"]", consent.AllowedScanTypes);

        var now = DateTime.UtcNow;
        var expected = ClinicalScanPolicy.ForCurrentRelease(ScanType.Anemia);
        var anemiaOlder = new ScanRecord
        {
            UserId = patient.Id, ScanType = ScanType.Anemia, Status = ScanStatus.Completed,
            DetectionResult = "anemia older", ConfidenceScore = 0.8f,
            CreatedAt = now.AddHours(-2),
        };
        var skinNewer = new ScanRecord
        {
            UserId = patient.Id, ScanType = ScanType.SkinDisease, Status = ScanStatus.Completed,
            DetectionResult = "skin newer", ConfidenceScore = 0.9f,
            CreatedAt = now.AddHours(-1),
        };
        var anemiaNewer = new ScanRecord
        {
            UserId = patient.Id, ScanType = ScanType.Anemia, Status = ScanStatus.Completed,
            DetectionResult = "anemia newer", ConfidenceScore = 0.95f,
            CreatedAt = now,
        };
        f.Db.ScanRecords.AddRange(anemiaOlder, skinNewer, anemiaNewer);
        await f.Db.SaveChangesAsync();

        var summary = Assert.Single(await f.Doctors.GetMyPatientsAsync(doctor.Id));
        Assert.Equal(2, summary.TotalScans);
        Assert.Equal(expected.DetectionResult, summary.LastScanResult);
        Assert.Equal(new[] { "Anemia" }, summary.AllowedScanTypes);

        var history = await f.Doctors.GetPatientScansAsync(doctor.Id, patient.Id);
        Assert.Equal(2, history.TotalCount);
        Assert.All(history.Scans, scan => Assert.Equal(ScanType.Anemia, scan.ScanType));
        Assert.All(history.Scans, scan => Assert.Equal(expected.DetectionResult, scan.DetectionResult));
        Assert.Equal(new[] { anemiaNewer.Id, anemiaOlder.Id }, history.Scans.Select(s => s.Id).ToArray());

        var detail = await f.Doctors.GetPatientScanAsync(doctor.Id, patient.Id, anemiaNewer.Id);
        Assert.NotNull(detail);
        Assert.Equal(expected.DetectionResult, detail!.DetectionResult);
        Assert.Null(await f.Doctors.GetPatientScanAsync(doctor.Id, patient.Id, skinNewer.Id));

        var controller = new DoctorController(f.Doctors)
        {
            ControllerContext = new ControllerContext
            {
                HttpContext = new DefaultHttpContext
                {
                    User = new ClaimsPrincipal(new ClaimsIdentity(
                        [new Claim(ClaimTypes.NameIdentifier, doctor.Id)], "test")),
                },
            },
        };
        var allowedResult = Assert.IsType<OkObjectResult>(
            await controller.GetPatientScan(patient.Id, anemiaNewer.Id));
        Assert.True(Assert.IsType<ApiResponse<DoctorScanResultDto>>(allowedResult.Value).Success);
        Assert.IsType<NotFoundObjectResult>(
            await controller.GetPatientScan(patient.Id, skinNewer.Id));
    }

    [Fact]
    public async Task OmittedConsentScopeRemainsUnrestricted()
    {
        await using var f = new Fixture();
        await f.Initialize();
        var doctor = await f.CreateUser("doctor@example.com", "Doctor");
        var patient = await f.CreateUser("patient@example.com", "User");
        var consent = await f.GrantAsync(doctor, patient, null);
        Assert.Null(consent.AllowedScanTypes);

        var skin = new ScanRecord
        {
            UserId = patient.Id, ScanType = ScanType.SkinDisease, Status = ScanStatus.Completed,
            DetectionResult = "skin", ConfidenceScore = 0.9f,
            CreatedAt = DateTime.UtcNow.AddMinutes(-1),
        };
        var anemia = new ScanRecord
        {
            UserId = patient.Id, ScanType = ScanType.Anemia, Status = ScanStatus.Completed,
            DetectionResult = "anemia", ConfidenceScore = 0.8f,
            CreatedAt = DateTime.UtcNow,
        };
        f.Db.ScanRecords.AddRange(skin, anemia);
        await f.Db.SaveChangesAsync();

        var summary = Assert.Single(await f.Doctors.GetMyPatientsAsync(doctor.Id));
        Assert.Equal(2, summary.TotalScans);
        Assert.Equal(
            ClinicalScanPolicy.ForCurrentRelease(ScanType.Anemia).DetectionResult,
            summary.LastScanResult);
        Assert.Equal(
            Enum.GetNames<ScanType>().OrderBy(n => n),
            summary.AllowedScanTypes.OrderBy(n => n));

        var history = await f.Doctors.GetPatientScansAsync(doctor.Id, patient.Id);
        Assert.Equal(2, history.TotalCount);
        Assert.NotNull(await f.Doctors.GetPatientScanAsync(doctor.Id, patient.Id, skin.Id));
        Assert.NotNull(await f.Doctors.GetPatientScanAsync(doctor.Id, patient.Id, anemia.Id));
    }

    [Theory]
    [InlineData("[]")]
    [InlineData("null")]
    [InlineData("{}")]
    [InlineData("not-json")]
    [InlineData("[\"Unknown\"]")]
    [InlineData("[\"1\"]")]
    public async Task EmptyOrMalformedStoredScopeFailsClosed(string storedScope)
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
            AllowedScanTypesJson = storedScope,
        });
        var scan = new ScanRecord
        {
            UserId = patient.Id, ScanType = ScanType.Anemia, DetectionResult = "hidden",
            CreatedAt = DateTime.UtcNow,
        };
        f.Db.ScanRecords.Add(scan);
        await f.Db.SaveChangesAsync();

        var summary = Assert.Single(await f.Doctors.GetMyPatientsAsync(doctor.Id));
        Assert.Equal(0, summary.TotalScans);
        Assert.Null(summary.LastScanResult);
        Assert.Empty(summary.AllowedScanTypes);

        var history = await f.Doctors.GetPatientScansAsync(doctor.Id, patient.Id);
        Assert.Equal(0, history.TotalCount);
        Assert.Empty(history.Scans);
        Assert.Null(await f.Doctors.GetPatientScanAsync(doctor.Id, patient.Id, scan.Id));
    }

    [Fact]
    public async Task RevokedConsentStillDeniesAccess()
    {
        await using var f = new Fixture();
        await f.Initialize();
        var doctor = await f.CreateUser("doctor@example.com", "Doctor");
        var patient = await f.CreateUser("patient@example.com", "User");
        var consent = await f.GrantAsync(doctor, patient, new() { "Anemia" });
        await f.Doctors.RevokeConsentAsync(patient.Id, consent.Id);

        await Assert.ThrowsAsync<UnauthorizedAccessException>(() =>
            f.Doctors.GetPatientScansAsync(doctor.Id, patient.Id));
        await Assert.ThrowsAsync<UnauthorizedAccessException>(() =>
            f.Doctors.GetPatientScanAsync(doctor.Id, patient.Id, Guid.NewGuid()));
    }

    [Fact]
    public async Task ExpiredConsentDeniesSummaryHistoryAndDetail()
    {
        await using var f = new Fixture();
        await f.Initialize();
        var doctor = await f.CreateUser("doctor@example.com", "Doctor");
        var patient = await f.CreateUser("patient@example.com", "User");
        var scan = new ScanRecord
        {
            UserId = patient.Id, ScanType = ScanType.Anemia, Status = ScanStatus.Completed,
            DetectionResult = "expired legacy", CreatedAt = DateTime.UtcNow,
        };
        f.Db.PatientConsents.Add(new PatientConsent
        {
            DoctorUserId = doctor.Id,
            PatientUserId = patient.Id,
            Status = ConsentStatus.Granted,
            RequestedAt = DateTime.UtcNow.AddDays(-10),
            RespondedAt = DateTime.UtcNow.AddDays(-10),
            ExpiresAt = DateTime.UtcNow.AddMinutes(-1),
        });
        f.Db.ScanRecords.Add(scan);
        await f.Db.SaveChangesAsync();

        Assert.Empty(await f.Doctors.GetMyPatientsAsync(doctor.Id));
        await Assert.ThrowsAsync<UnauthorizedAccessException>(() =>
            f.Doctors.GetPatientScansAsync(doctor.Id, patient.Id));
        await Assert.ThrowsAsync<UnauthorizedAccessException>(() =>
            f.Doctors.GetPatientScanAsync(doctor.Id, patient.Id, scan.Id));
    }

    // APP-5: doctor/patient workflow endpoints are Doctor-only. Admin role
    // alone must not grant access (no admin-to-doctor bypass); consent and
    // scan-scope checks still apply after role authorization.
    [Fact]
    public async Task DoctorRoutesRequireDoctorRoleAndServiceRejectsAdmin()
    {
        var doctorOnly = new[]
        {
            nameof(DoctorController.RequestConsent),
            nameof(DoctorController.GetSentConsents),
            nameof(DoctorController.GetMyPatients),
            nameof(DoctorController.GetPatientScans),
            nameof(DoctorController.GetPatientScan),
        };
        foreach (var methodName in doctorOnly)
        {
            var method = typeof(DoctorController).GetMethod(methodName);
            Assert.NotNull(method);
            var authorize = Assert.Single(
                method!.GetCustomAttributes<AuthorizeAttribute>(inherit: false));
            Assert.Equal("Doctor", authorize.Roles);
        }

        // Patient-side consent endpoints remain authenticated-user actions (not Doctor-only).
        foreach (var methodName in new[]
                 {
                     nameof(DoctorController.GetReceivedConsents),
                     nameof(DoctorController.RespondToConsent),
                     nameof(DoctorController.RevokeConsent),
                 })
        {
            var method = typeof(DoctorController).GetMethod(methodName);
            Assert.NotNull(method);
            Assert.Empty(method!.GetCustomAttributes<AuthorizeAttribute>(inherit: false));
        }

        var classAuthorize = Assert.Single(typeof(DoctorController).GetCustomAttributes<AuthorizeAttribute>(inherit: true));
        Assert.Null(classAuthorize.Roles); // authenticated; endpoint policies tighten further

        await using var f = new Fixture();
        await f.Initialize();
        var admin = await f.CreateUser("admin@example.com", "Admin");
        var patient = await f.CreateUser("patient@example.com", "User");

        await Assert.ThrowsAsync<UnauthorizedAccessException>(() =>
            f.Doctors.RequestConsentAsync(admin.Id, new RequestConsentDto
            {
                PatientEmail = patient.Email!,
            }));
        Assert.Empty(await f.Db.PatientConsents.ToListAsync());
    }

    [Fact]
    public async Task DoctorRolePolicyAllowsDoctorAndRejectsAdminUserAndAnonymous()
    {
        var services = new ServiceCollection();
        services.AddLogging();
        services.AddAuthorization();
        using var provider = services.BuildServiceProvider();
        var authorization = provider.GetRequiredService<IAuthorizationService>();
        var policy = new AuthorizationPolicyBuilder()
            .RequireAuthenticatedUser()
            .RequireRole("Doctor")
            .Build();

        var doctor = new ClaimsPrincipal(new ClaimsIdentity(
            [new Claim(ClaimTypes.Role, "Doctor")], "test"));
        var admin = new ClaimsPrincipal(new ClaimsIdentity(
            [new Claim(ClaimTypes.Role, "Admin")], "test"));
        var user = new ClaimsPrincipal(new ClaimsIdentity(
            [new Claim(ClaimTypes.Role, "User")], "test"));
        var anonymous = new ClaimsPrincipal(new ClaimsIdentity());

        Assert.True((await authorization.AuthorizeAsync(doctor, null, policy)).Succeeded);
        Assert.False((await authorization.AuthorizeAsync(admin, null, policy)).Succeeded);
        Assert.False((await authorization.AuthorizeAsync(user, null, policy)).Succeeded);
        Assert.False((await authorization.AuthorizeAsync(anonymous, null, policy)).Succeeded);
    }

    [Fact]
    public async Task DoctorWithoutConsentCannotRetrievePatientData()
    {
        await using var f = new Fixture();
        await f.Initialize();
        var doctor = await f.CreateUser("doctor@example.com", "Doctor");
        var patient = await f.CreateUser("patient@example.com", "User");
        f.Db.ScanRecords.Add(new ScanRecord
        {
            UserId = patient.Id,
            ScanType = ScanType.SkinDisease,
            Status = ScanStatus.Completed,
            DetectionResult = "hidden",
            CreatedAt = DateTime.UtcNow,
        });
        await f.Db.SaveChangesAsync();

        Assert.Empty(await f.Doctors.GetMyPatientsAsync(doctor.Id));
        await Assert.ThrowsAsync<UnauthorizedAccessException>(() =>
            f.Doctors.GetPatientScansAsync(doctor.Id, patient.Id));
        await Assert.ThrowsAsync<UnauthorizedAccessException>(() =>
            f.Doctors.GetPatientScanAsync(doctor.Id, patient.Id, Guid.NewGuid()));
    }
}
