using MediScan.Core.DTOs.Scan;
using MediScan.Core.Entities;
using MediScan.Core.Interfaces;
using Microsoft.EntityFrameworkCore;

namespace MediScan.Core.Services;

// Note: IAppDbContext would be better for testability, using generic approach here
// Infra layer will register AppDbContext which implements this via DI
public interface IAppDbContext
{
    DbSet<ScanRecord> ScanRecords { get; }
    DbSet<MedicationRecord> MedicationRecords { get; }
    DbSet<PrescriptionRecord> PrescriptionRecords { get; }
    DbSet<DrugCache> DrugCaches { get; }
    DbSet<AuditLog> AuditLogs { get; }
    DbSet<PatientConsent> PatientConsents { get; }
    Task<int> SaveChangesAsync(CancellationToken cancellationToken = default);
}

public class ScanService : IScanService
{
    private readonly IAppDbContext _db;
    private readonly IStorageService _storage;
    private readonly IAiInferenceService _aiService;
    private readonly IAuditService _audit;

    public ScanService(
        IAppDbContext db,
        IStorageService storage,
        IAiInferenceService aiService,
        IAuditService audit)
    {
        _db = db;
        _storage = storage;
        _aiService = aiService;
        _audit = audit;
    }

    public async Task<ScanResultDto> CreateScanAsync(
        string userId, CreateScanDto dto, Stream? imageStream, string? contentType)
    {
        if (imageStream == null || string.IsNullOrWhiteSpace(contentType) || !Enum.IsDefined(dto.ScanType))
            throw new ArgumentException("A valid scan type and image are required.");
        var scan = new ScanRecord
        {
            UserId = userId,
            ScanType = dto.ScanType,
            Status = ScanStatus.Processing
        };

        _db.ScanRecords.Add(scan);
        await _db.SaveChangesAsync();

        try
        {
            // Upload image if provided
            if (imageStream != null && !string.IsNullOrEmpty(contentType))
            {
                var (url, blobName) = await _storage.UploadAsync(
                    imageStream,
                    $"{dto.ScanType}_{scan.Id}.jpg",
                    contentType,
                    $"scans/{userId}");

                scan.ImageUrl = url;
                scan.ImageBlobName = blobName;

                // Reset stream for AI inference
                imageStream.Position = 0;

                // Run AI inference
                var aiResult = await _aiService.RunInferenceAsync(dto.ScanType, imageStream, contentType);
                // Apply the release policy gate exactly once to the upstream result.
                var policyResult = ClinicalScanPolicy.Resolve(aiResult, dto.ScanType);

                scan.DetectionResult = policyResult.DetectionResult;
                scan.ConfidenceScore = null;
                scan.DetectionDetails = policyResult.DetectionDetails;
                scan.AiRecommendation = policyResult.Recommendation;

            }

            scan.Status = ScanStatus.Completed;
            scan.CompletedAt = DateTime.UtcNow;
            await _db.SaveChangesAsync();

        }
        catch (Exception ex)
        {
            scan.Status = ScanStatus.Failed;
            // A failed completion write must not leave completion metadata or
            // unvalidated result fields attached to the failed record.
            scan.CompletedAt = null;
            scan.DetectionResult = null;
            scan.ConfidenceScore = null;
            scan.DetectionDetails = null;
            scan.AiRecommendation = null;
            scan.NextScanRecommendation = null;
            scan.NextScanDate = null;
            try
            {
                await _db.SaveChangesAsync();
                await _audit.LogAsync("Scan.Create", "ScanRecord", scan.Id.ToString(),
                    userId, success: false, errorMessage: ex is OperationCanceledException ? "processing_timeout" : "scan_processing_failed");
            }
            catch { /* Preserve the processing exception if the failure journal is also unavailable. */ }
            throw;
        }

        // An audit failure after persistence must not relabel a completed upload as failed.
        await _audit.LogAsync("Scan.Create", "ScanRecord", scan.Id.ToString(), userId);

        return MapToDto(scan);
    }

    public async Task<ScanResultDto?> GetScanByIdAsync(Guid scanId, string userId)
    {
        var scan = await _db.ScanRecords
            .FirstOrDefaultAsync(s => s.Id == scanId && s.UserId == userId);

        await _audit.LogAsync("Scan.Read", "ScanRecord", scan?.Id.ToString(), userId, success: scan != null);
        return scan == null ? null : MapToDto(scan);
    }

    public async Task<ScanHistoryDto> GetScanHistoryAsync(
        string userId, ScanType? type, int page, int pageSize)
    {
        var query = _db.ScanRecords
            .Where(s => s.UserId == userId)
            .AsQueryable();

        if (type.HasValue)
            query = query.Where(s => s.ScanType == type.Value);

        var total = await query.CountAsync();
        var scans = await query
            .OrderByDescending(s => s.CreatedAt)
            .Skip((page - 1) * pageSize)
            .Take(pageSize)
            .ToListAsync();

        await _audit.LogAsync("Scan.HistoryRead", "ScanRecord", userId: userId);
        return new ScanHistoryDto
        {
            Scans = scans.Select(MapToDto).ToList(),
            TotalCount = total,
            Page = page,
            PageSize = pageSize
        };
    }

    public async Task<List<ScanResultDto>> GetRecentScansAsync(string userId, int count = 5)
    {
        var scans = await _db.ScanRecords
            .Where(s => s.UserId == userId)
            .OrderByDescending(s => s.CreatedAt)
            .Take(count)
            .ToListAsync();

        await _audit.LogAsync("Scan.RecentRead", "ScanRecord", userId: userId);
        return scans.Select(MapToDto).ToList();
    }

    public async Task<ScanResultDto> CompareScanAsync(Guid scanId1, Guid scanId2, string userId)
    {
        // Returns the newer scan with comparison data in DetectionDetails
        var scan1 = await _db.ScanRecords.FirstOrDefaultAsync(s => s.Id == scanId1 && s.UserId == userId);
        var scan2 = await _db.ScanRecords.FirstOrDefaultAsync(s => s.Id == scanId2 && s.UserId == userId);

        if (scan1 == null || scan2 == null)
            throw new KeyNotFoundException("One or both scans not found.");
        if (scan1.Id == scan2.Id || scan1.ScanType != scan2.ScanType)
            throw new ArgumentException("Choose two different scans of the same type.");

        var newer = scan1.CreatedAt > scan2.CreatedAt ? scan1 : scan2;
        var older = scan1.CreatedAt > scan2.CreatedAt ? scan2 : scan1;

        // Attach comparison note
        var dto = MapToDto(newer);
        var previous = MapToDto(older);
        dto.DetectionDetails = System.Text.Json.JsonSerializer.Serialize(new
        {
            CurrentScan = dto.DetectionResult,
            CurrentConfidence = dto.ConfidenceScore,
            PreviousScan = previous.DetectionResult,
            PreviousConfidence = previous.ConfidenceScore,
            ClinicalComparisonAvailable = false,
            ClinicalInference = false,
            DaysDifference = (newer.CreatedAt - older.CreatedAt).Days
        });

        await _audit.LogAsync("Scan.CompareRead", "ScanRecord", userId: userId);
        return dto;
    }

    public async Task DeleteScanAsync(Guid scanId, string userId)
    {
        var scan = await _db.ScanRecords
            .FirstOrDefaultAsync(s => s.Id == scanId && s.UserId == userId);

        if (scan == null)
            throw new KeyNotFoundException("Scan not found.");

        scan.IsDeleted = true;
        await _db.SaveChangesAsync();
        await _audit.LogAsync("Scan.Delete", "ScanRecord", scanId.ToString(), userId);
    }

    private static ScanResultDto MapToDto(ScanRecord scan)
    {
        AiInferenceResult? candidate = null;
        if (scan.Status == ScanStatus.Completed)
        {
            candidate = new AiInferenceResult
            {
                DetectionResult = scan.DetectionResult ?? string.Empty,
                ConfidenceScore = scan.ConfidenceScore ?? 0f,
                DetectionDetails = scan.DetectionDetails,
                Recommendation = scan.AiRecommendation,
                NextScanDays = null
            };
        }
        // The release policy gate is applied exactly once when mapping: stored
        // values are surfaced only if they are policy-compatible.
        var result = ClinicalScanPolicy.Resolve(candidate, scan.ScanType);
        return new() {
        Id = scan.Id,
        ScanType = scan.ScanType,
        Status = scan.Status,
        ImageUrl = scan.ImageUrl,
        DetectionResult = scan.Status == ScanStatus.Completed ? result.DetectionResult : scan.Status == ScanStatus.Failed ? "Photo processing failed" : "Processing photo",
        ConfidenceScore = null,
        DetectionDetails = result.DetectionDetails,
        AiRecommendation = result.Recommendation,
        NextScanRecommendation = null,
        NextScanDate = null,
        CreatedAt = scan.CreatedAt,
        CompletedAt = scan.CompletedAt
        };
    }
}
