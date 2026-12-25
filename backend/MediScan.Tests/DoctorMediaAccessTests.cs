using System.Security.Claims;
using MediScan.API.Controllers;
using MediScan.Core.Entities;
using MediScan.Core.Interfaces;
using MediScan.Infra.Data;
using MediScan.Infra.Repositories;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Mvc;
using Microsoft.Data.Sqlite;
using Microsoft.EntityFrameworkCore;

namespace MediScan.Tests;

// APP-3A media boundary regression: doctor consent grants metadata access only.
// /api/v1/media remains owner-only and owner reads remain audited.
public class DoctorMediaAccessTests
{
    private static readonly byte[] PngSignature =
        [137, 80, 78, 71, 13, 10, 26, 10, 0, 0, 0, 0, 0, 0];

    private sealed class Storage : IStorageService
    {
        public int Downloads { get; private set; }

        public Task<(string Url, string BlobName)> UploadAsync(
            Stream stream, string fileName, string contentType, string folder = "scans")
            => throw new NotSupportedException();

        public Task DeleteAsync(string blobName) => throw new NotSupportedException();

        public Task<Stream> DownloadAsync(string blobName)
        {
            Downloads++;
            return Task.FromResult<Stream>(new MemoryStream(PngSignature));
        }
    }

    private static MediaController Controller(
        AppDbContext db, IStorageService storage, string userId, string role)
    {
        return new MediaController(db, storage, new AuditService(db))
        {
            ControllerContext = new ControllerContext
            {
                HttpContext = new DefaultHttpContext
                {
                    User = new ClaimsPrincipal(new ClaimsIdentity(
                    [
                        new Claim(ClaimTypes.NameIdentifier, userId),
                        new Claim(ClaimTypes.Role, role),
                    ], "test")),
                },
            },
        };
    }

    [Fact]
    public async Task DoctorWithActiveConsentCannotReadPatientMediaWhileOwnerReadIsAudited()
    {
        await using var connection = new SqliteConnection("Data Source=:memory:");
        await connection.OpenAsync();
        await using var db = new AppDbContext(
            new DbContextOptionsBuilder<AppDbContext>().UseSqlite(connection).Options);
        await db.Database.EnsureCreatedAsync();

        db.Users.AddRange(
            new ApplicationUser { Id = "patient", FullName = "Patient" },
            new ApplicationUser { Id = "doctor", FullName = "Doctor", Role = "Doctor" });
        const string blobName = "scans/patient/photo.png";
        db.ScanRecords.Add(new ScanRecord
        {
            UserId = "patient",
            ScanType = ScanType.SkinDisease,
            Status = ScanStatus.Completed,
            ImageUrl = $"/api/v1/media/{blobName}",
            ImageBlobName = blobName,
        });
        db.PatientConsents.Add(new PatientConsent
        {
            PatientUserId = "patient",
            DoctorUserId = "doctor",
            Status = ConsentStatus.Granted,
            RespondedAt = DateTime.UtcNow,
        });
        await db.SaveChangesAsync();

        var storage = new Storage();
        var doctor = Controller(db, storage, "doctor", "Doctor");
        var denied = await doctor.Get(blobName);

        Assert.IsType<NotFoundResult>(denied);
        Assert.Equal(0, storage.Downloads);
        Assert.Empty(await db.AuditLogs.ToListAsync());

        var owner = Controller(db, storage, "patient", "User");
        var allowed = await owner.Get(blobName);

        var file = Assert.IsType<FileStreamResult>(allowed);
        Assert.Equal("image/png", file.ContentType);
        Assert.Equal("no-store", owner.Response.Headers["Cache-Control"].ToString());
        Assert.Equal(1, storage.Downloads);
        var audit = Assert.Single(await db.AuditLogs.ToListAsync());
        Assert.Equal("Media.Read", audit.Action);
        Assert.Equal("Media", audit.EntityType);
        Assert.Equal(blobName, audit.EntityId);
        Assert.Equal("patient", audit.UserId);
        Assert.True(audit.Success);

        // Active consent still does not grant image access after an owner read.
        var doctorRetry = await Controller(db, storage, "doctor", "Doctor").Get(blobName);
        Assert.IsType<NotFoundResult>(doctorRetry);
        Assert.Equal(1, storage.Downloads);
        Assert.Single(await db.AuditLogs.ToListAsync());
    }
}
