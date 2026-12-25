using System.Reflection;
using System.Security.Claims;
using System.Text.Json;
using MediScan.API.Controllers;
using MediScan.Core.DTOs.Common;
using MediScan.Core.Entities;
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

public class AdminAuditPaginationTests
{
    private sealed class Fixture : IAsyncDisposable
    {
        private readonly SqliteConnection connection = new("Data Source=:memory:");
        private ServiceProvider provider = null!;

        public AppDbContext Db => provider.GetRequiredService<AppDbContext>();
        public UserManager<ApplicationUser> Users => provider.GetRequiredService<UserManager<ApplicationUser>>();

        public async Task Initialize()
        {
            await connection.OpenAsync();
            var services = new ServiceCollection();
            services.AddLogging();
            services.AddDbContext<AppDbContext>(o => o.UseSqlite(connection));
            services.AddIdentityCore<ApplicationUser>().AddEntityFrameworkStores<AppDbContext>();
            provider = services.BuildServiceProvider();
            await Db.Database.EnsureCreatedAsync();
        }

        public AdminController Controller() => new(Db, Users, new AuditService(Db))
        {
            ControllerContext = new ControllerContext
            {
                HttpContext = new DefaultHttpContext
                {
                    User = new ClaimsPrincipal(new ClaimsIdentity(
                    [
                        new Claim(ClaimTypes.NameIdentifier, "admin"),
                        new Claim(ClaimTypes.Role, "Admin"),
                    ], "test")),
                },
            },
        };

        public async ValueTask DisposeAsync()
        {
            await provider.DisposeAsync();
            await connection.DisposeAsync();
        }
    }

    private static JsonElement ReadData(IActionResult action)
    {
        var ok = Assert.IsType<OkObjectResult>(action);
        var response = Assert.IsType<ApiResponse<object>>(ok.Value);
        Assert.True(response.Success);
        var json = JsonSerializer.Serialize(response, new JsonSerializerOptions(JsonSerializerDefaults.Web));
        using var document = JsonDocument.Parse(json);
        return document.RootElement.GetProperty("data").Clone();
    }

    private static Guid[] Ids(JsonElement data) => data.GetProperty("items")
        .EnumerateArray()
        .Select(item => item.GetProperty("id").GetGuid())
        .ToArray();

    private static void AssertPage(JsonElement data, int totalCount, int totalPages,
        int page, int pageSize)
    {
        Assert.Equal(totalCount, data.GetProperty("totalCount").GetInt32());
        Assert.Equal(totalPages, data.GetProperty("totalPages").GetInt32());
        Assert.Equal(page, data.GetProperty("page").GetInt32());
        Assert.Equal(pageSize, data.GetProperty("pageSize").GetInt32());
    }

    [Fact]
    public async Task PagedResultsReportFullTotalAndDistinctOrderedRecords()
    {
        await using var f = new Fixture();
        await f.Initialize();
        var start = new DateTime(2026, 1, 1, 12, 0, 0, DateTimeKind.Utc);
        var logs = Enumerable.Range(0, 7).Select(i => new AuditLog
        {
            UserId = i < 5 ? "patient-a" : "patient-b",
            Action = i < 5 ? "Scan.Create" : "Auth.Login",
            EntityType = "Scan",
            CreatedAt = start.AddMinutes(i),
        }).ToList();
        f.Db.AuditLogs.AddRange(logs);
        await f.Db.SaveChangesAsync();

        var controller = f.Controller();
        var expectedOrder = logs.OrderByDescending(log => log.CreatedAt).Select(log => log.Id).ToArray();

        var firstPage = ReadData(await controller.GetAuditLogs(
            null, null, null, null, page: 1, pageSize: 3));
        AssertPage(firstPage, totalCount: 7, totalPages: 3, page: 1, pageSize: 3);
        Assert.Equal(
            new[] { "items", "page", "pageSize", "totalCount", "totalPages" },
            firstPage.EnumerateObject().Select(property => property.Name)
                .OrderBy(name => name, StringComparer.Ordinal).ToArray());
        Assert.Equal(expectedOrder.Take(3).ToArray(), Ids(firstPage));

        var secondPage = ReadData(await controller.GetAuditLogs(
            null, null, null, null, page: 2, pageSize: 3));
        AssertPage(secondPage, totalCount: 7, totalPages: 3, page: 2, pageSize: 3);
        var secondIds = Ids(secondPage);
        Assert.Equal(expectedOrder.Skip(3).Take(3).ToArray(), secondIds);
        Assert.Empty(Ids(firstPage).Intersect(secondIds));

        var thirdPage = ReadData(await controller.GetAuditLogs(
            null, null, null, null, page: 3, pageSize: 3));
        AssertPage(thirdPage, totalCount: 7, totalPages: 3, page: 3, pageSize: 3);
        Assert.Equal(expectedOrder.Skip(6).ToArray(), Ids(thirdPage));

        var beyondFinalPage = ReadData(await controller.GetAuditLogs(
            null, null, null, null, page: 4, pageSize: 3));
        AssertPage(beyondFinalPage, totalCount: 7, totalPages: 3, page: 4, pageSize: 3);
        Assert.Empty(Ids(beyondFinalPage));
    }

    [Fact]
    public async Task FiltersReduceTotalCountBeforePagination()
    {
        await using var f = new Fixture();
        await f.Initialize();
        var start = new DateTime(2026, 1, 1, 10, 0, 0, DateTimeKind.Utc);
        var logs = new[]
        {
            new AuditLog { UserId = "u1", Action = "Scan.Create", EntityType = "Scan", CreatedAt = start },
            new AuditLog { UserId = "u1", Action = "Scan.Delete", EntityType = "Scan", CreatedAt = start.AddHours(1) },
            new AuditLog { UserId = "u1", Action = "Auth.Login", EntityType = "User", CreatedAt = start.AddDays(1) },
            new AuditLog { UserId = "u2", Action = "Scan.Create", EntityType = "Scan", CreatedAt = start.AddDays(1).AddHours(1) },
            new AuditLog { UserId = "u2", Action = "Scan.Create", EntityType = "Scan", CreatedAt = start.AddDays(2) },
            new AuditLog { UserId = "u2", Action = "Other.Action", EntityType = "User", CreatedAt = start.AddDays(3) },
        };
        f.Db.AuditLogs.AddRange(logs);
        await f.Db.SaveChangesAsync();
        var controller = f.Controller();

        var byUser = ReadData(await controller.GetAuditLogs(
            userId: "u1", action: null, from: null, to: null, page: 1, pageSize: 2));
        AssertPage(byUser, totalCount: 3, totalPages: 2, page: 1, pageSize: 2);
        Assert.Equal(
            new[] { logs[2].Id, logs[1].Id },
            Ids(byUser));

        var byAction = ReadData(await controller.GetAuditLogs(
            userId: null, action: "Scan", from: null, to: null, page: 2, pageSize: 2));
        AssertPage(byAction, totalCount: 4, totalPages: 2, page: 2, pageSize: 2);
        Assert.Equal(new[] { logs[1].Id, logs[0].Id }, Ids(byAction));

        var byDateRange = ReadData(await controller.GetAuditLogs(
            userId: null, action: null,
            from: start.AddHours(1), to: start.AddDays(1).AddHours(1),
            page: 1, pageSize: 2));
        AssertPage(byDateRange, totalCount: 3, totalPages: 2, page: 1, pageSize: 2);
        Assert.Equal(new[] { logs[3].Id, logs[2].Id }, Ids(byDateRange));

        var combined = ReadData(await controller.GetAuditLogs(
            userId: "u2", action: "Scan", from: start.AddDays(1), to: start.AddDays(2),
            page: 1, pageSize: 2));
        AssertPage(combined, totalCount: 2, totalPages: 1, page: 1, pageSize: 2);
        Assert.Equal(new[] { logs[4].Id, logs[3].Id }, Ids(combined));
    }

    [Fact]
    public async Task EmptyFilteredResultReturnsZeroCountAndZeroPages()
    {
        await using var f = new Fixture();
        await f.Initialize();
        f.Db.AuditLogs.Add(new AuditLog
        {
            UserId = "existing",
            Action = "Scan.Create",
            EntityType = "Scan",
            CreatedAt = new DateTime(2026, 1, 1, 12, 0, 0, DateTimeKind.Utc),
        });
        await f.Db.SaveChangesAsync();

        var data = ReadData(await f.Controller().GetAuditLogs(
            userId: "missing", action: null, from: null, to: null, page: 1, pageSize: 50));

        Assert.Empty(Ids(data));
        AssertPage(data, totalCount: 0, totalPages: 0, page: 1, pageSize: 50);
    }

    [Fact]
    public async Task InvalidPaginationInputRetainsExistingSafeDefaults()
    {
        await using var f = new Fixture();
        await f.Initialize();
        var start = new DateTime(2026, 1, 1, 12, 0, 0, DateTimeKind.Utc);
        f.Db.AuditLogs.AddRange(
            new AuditLog { UserId = "u1", Action = "Scan.Create", EntityType = "Scan", CreatedAt = start },
            new AuditLog { UserId = "u1", Action = "Scan.Delete", EntityType = "Scan", CreatedAt = start.AddMinutes(1) });
        await f.Db.SaveChangesAsync();

        var nonPositive = ReadData(await f.Controller().GetAuditLogs(
            null, null, null, null, page: 0, pageSize: 0));
        AssertPage(nonPositive, totalCount: 2, totalPages: 1, page: 1, pageSize: 50);
        Assert.Equal(2, Ids(nonPositive).Length);

        var oversized = ReadData(await f.Controller().GetAuditLogs(
            null, null, null, null, page: -5, pageSize: 500));
        AssertPage(oversized, totalCount: 2, totalPages: 1, page: 1, pageSize: 50);
    }

    [Fact]
    public async Task AdminOnlyAuthorizationRemainsInPlace()
    {
        var authorize = Assert.Single(
            typeof(AdminController).GetCustomAttributes<AuthorizeAttribute>(inherit: true));
        Assert.Equal("Admin", authorize.Roles);
        var method = typeof(AdminController).GetMethod(nameof(AdminController.GetAuditLogs));
        Assert.NotNull(method);
        Assert.Null(method!.GetCustomAttribute<AllowAnonymousAttribute>());

        var services = new ServiceCollection();
        services.AddLogging();
        services.AddAuthorization();
        using var provider = services.BuildServiceProvider();
        var authorization = provider.GetRequiredService<IAuthorizationService>();
        var policy = new AuthorizationPolicyBuilder()
            .RequireAuthenticatedUser()
            .RequireRole("Admin")
            .Build();

        var admin = new ClaimsPrincipal(new ClaimsIdentity(
            [new Claim(ClaimTypes.Role, "Admin")], "test"));
        var doctor = new ClaimsPrincipal(new ClaimsIdentity(
            [new Claim(ClaimTypes.Role, "Doctor")], "test"));
        var user = new ClaimsPrincipal(new ClaimsIdentity(
            [new Claim(ClaimTypes.Role, "User")], "test"));
        var anonymous = new ClaimsPrincipal(new ClaimsIdentity());

        Assert.True((await authorization.AuthorizeAsync(admin, null, policy)).Succeeded);
        Assert.False((await authorization.AuthorizeAsync(doctor, null, policy)).Succeeded);
        Assert.False((await authorization.AuthorizeAsync(user, null, policy)).Succeeded);
        Assert.False((await authorization.AuthorizeAsync(anonymous, null, policy)).Succeeded);
    }
}
