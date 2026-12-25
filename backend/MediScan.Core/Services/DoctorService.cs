using System.Text.Json;
using MediScan.Core.DTOs.Doctor;
using MediScan.Core.Entities;
using MediScan.Core.Interfaces;
using Microsoft.AspNetCore.Identity;
using Microsoft.EntityFrameworkCore;

namespace MediScan.Core.Services;

public class DoctorService : IDoctorService
{
    private readonly IAppDbContext _db;
    private readonly UserManager<ApplicationUser> _userManager;
    private readonly IAuditService _audit;

    public DoctorService(
        IAppDbContext db,
        UserManager<ApplicationUser> userManager,
        IAuditService audit)
    {
        _db = db;
        _userManager = userManager;
        _audit = audit;
    }

    // ── Request consent ───────────────────────────────────────
    public async Task<ConsentSummaryDto> RequestConsentAsync(string doctorUserId, RequestConsentDto dto)
    {
        var doctor = await _userManager.FindByIdAsync(doctorUserId)
            ?? throw new KeyNotFoundException("Doctor not found.");

        if (doctor.Role != "Doctor")
            throw new UnauthorizedAccessException("Only users with Doctor role can request patient access.");

        var patient = await _userManager.FindByEmailAsync(dto.PatientEmail)
            ?? throw new KeyNotFoundException($"No patient found with email: {dto.PatientEmail}");

        if (patient.Id == doctorUserId)
            throw new ArgumentException("A doctor cannot request consent from themselves.");

        // Check for existing active/pending consent
        var existing = await _db.PatientConsents
            .FirstOrDefaultAsync(c =>
                c.DoctorUserId == doctorUserId &&
                c.PatientUserId == patient.Id &&
                (c.Status == ConsentStatus.Pending || c.Status == ConsentStatus.Granted));

        if (existing != null)
            throw new InvalidOperationException(
                existing.Status == ConsentStatus.Pending
                    ? "A consent request is already pending for this patient."
                    : "You already have active consent from this patient.");

        var allowedScanTypes = ParseRequestedScanTypes(dto.ScanTypes);

        var consent = new PatientConsent
        {
            DoctorUserId    = doctorUserId,
            PatientUserId   = patient.Id,
            Status          = ConsentStatus.Pending,
            ConsentMessage  = dto.Message,
            AllowedScanTypesJson = allowedScanTypes == null
                ? null
                : JsonSerializer.Serialize(allowedScanTypes.Select(t => t.ToString()).ToList()),
            ExpiresAt       = dto.ExpiryDays.HasValue
                ? DateTime.UtcNow.AddDays(dto.ExpiryDays.Value) : null,
            RequestedAt     = DateTime.UtcNow,
        };

        _db.PatientConsents.Add(consent);
        await _db.SaveChangesAsync();

        await _audit.LogAsync("Doctor.RequestConsent", "PatientConsent",
            consent.Id.ToString(), doctorUserId,
            newValues: $"patientId={patient.Id}");

        return MapToDto(consent, patient, doctor);
    }

    // ── Respond to consent ────────────────────────────────────
    public async Task<ConsentSummaryDto> RespondToConsentAsync(
        string patientUserId, Guid consentId, RespondConsentDto dto)
    {
        var consent = await _db.PatientConsents
            .FirstOrDefaultAsync(c => c.Id == consentId && c.PatientUserId == patientUserId)
            ?? throw new KeyNotFoundException("Consent request not found.");

        if (consent.Status != ConsentStatus.Pending)
            throw new InvalidOperationException("This consent request has already been responded to.");

        consent.Status      = dto.Grant ? ConsentStatus.Granted : ConsentStatus.Revoked;
        consent.PatientNote = dto.Note;
        consent.RespondedAt = DateTime.UtcNow;

        if (!dto.Grant)
            consent.RevokedAt = DateTime.UtcNow;

        await _db.SaveChangesAsync();

        var patient = await _userManager.FindByIdAsync(patientUserId)!;
        var doctor  = await _userManager.FindByIdAsync(consent.DoctorUserId)!;

        await _audit.LogAsync(
            dto.Grant ? "Patient.GrantConsent" : "Patient.DenyConsent",
            "PatientConsent", consentId.ToString(), patientUserId);

        return MapToDto(consent, patient!, doctor!);
    }

    // ── Revoke consent ────────────────────────────────────────
    public async Task RevokeConsentAsync(string patientUserId, Guid consentId)
    {
        var consent = await _db.PatientConsents
            .FirstOrDefaultAsync(c => c.Id == consentId && c.PatientUserId == patientUserId)
            ?? throw new KeyNotFoundException("Consent not found.");

        if (consent.Status != ConsentStatus.Granted)
            throw new InvalidOperationException("Only active consents can be revoked.");

        consent.Status    = ConsentStatus.Revoked;
        consent.RevokedAt = DateTime.UtcNow;
        await _db.SaveChangesAsync();

        await _audit.LogAsync("Patient.RevokeConsent", "PatientConsent",
            consentId.ToString(), patientUserId);
    }

    // ── Get doctor's consents ─────────────────────────────────
    public async Task<List<ConsentSummaryDto>> GetDoctorConsentsAsync(string doctorUserId)
    {
        var consents = await _db.PatientConsents
            .Include(c => c.Patient)
            .Include(c => c.Doctor)
            .Where(c => c.DoctorUserId == doctorUserId)
            .OrderByDescending(c => c.RequestedAt)
            .ToListAsync();

        return consents.Select(c => MapToDto(c, c.Patient!, c.Doctor!)).ToList();
    }

    // ── Get patient's consents ────────────────────────────────
    public async Task<List<ConsentSummaryDto>> GetPatientConsentsAsync(string patientUserId)
    {
        var consents = await _db.PatientConsents
            .Include(c => c.Patient)
            .Include(c => c.Doctor)
            .Where(c => c.PatientUserId == patientUserId)
            .OrderByDescending(c => c.RequestedAt)
            .ToListAsync();

        return consents.Select(c => MapToDto(c, c.Patient!, c.Doctor!)).ToList();
    }

    // ── My patients ───────────────────────────────────────────
    public async Task<List<PatientSummaryDto>> GetMyPatientsAsync(string doctorUserId)
    {
        var activeConsents = await _db.PatientConsents
            .Include(c => c.Patient)
            .Where(c =>
                c.DoctorUserId == doctorUserId &&
                c.Status == ConsentStatus.Granted &&
                c.RevokedAt == null &&
                (c.ExpiresAt == null || c.ExpiresAt > DateTime.UtcNow))
            .ToListAsync();

        var result = new List<PatientSummaryDto>();
        foreach (var consent in activeConsents)
        {
            var patient = consent.Patient!;
            var allowedScanTypes = ParseAllowedScanTypes(consent.AllowedScanTypesJson);
            var scans = _db.ScanRecords.Where(s => s.UserId == patient.Id);
            if (allowedScanTypes is not null)
                scans = scans.Where(s => allowedScanTypes.Contains(s.ScanType));

            var lastScan = await scans
                .OrderByDescending(s => s.CreatedAt)
                .FirstOrDefaultAsync();

            var totalScans = await scans.CountAsync();

            var age = patient.DateOfBirth.HasValue
                ? (int)((DateTime.UtcNow - patient.DateOfBirth.Value).TotalDays / 365.25)
                : (int?)null;

            var effectiveAllowedTypes = allowedScanTypes is null
                ? Enum.GetValues<ScanType>().Select(t => t.ToString()).ToList()
                : allowedScanTypes.Select(t => t.ToString()).ToList();

            result.Add(new PatientSummaryDto
            {
                UserId          = patient.Id,
                FullName        = patient.FullName,
                Email           = patient.Email!,
                Gender          = patient.Gender,
                AgeYears        = age,
                BloodGroup      = patient.BloodGroup,
                TotalScans      = totalScans,
                LastScanResult  = lastScan == null
                    ? null
                    : SafeResultText(lastScan, ResolveStoredResult(lastScan)),
                LastScanDate    = lastScan?.CreatedAt,
                AllowedScanTypes = effectiveAllowedTypes,
                ConsentGrantedAt = consent.RespondedAt ?? consent.RequestedAt,
                ConsentExpiresAt = consent.ExpiresAt,
            });
        }

        return result;
    }

    // ── Get patient scans (doctor view) ───────────────────────
    public async Task<DoctorScanHistoryDto> GetPatientScansAsync(
        string doctorUserId, string patientUserId, int page = 1, int pageSize = 10)
    {
        var consent = await RequireActiveConsentAsync(doctorUserId, patientUserId);
        var allowedScanTypes = ParseAllowedScanTypes(consent.AllowedScanTypesJson);

        var query = _db.ScanRecords.Where(s => s.UserId == patientUserId);
        if (allowedScanTypes is not null)
            query = query.Where(s => allowedScanTypes.Contains(s.ScanType));
        var total = await query.CountAsync();
        var scans = await query
            .OrderByDescending(s => s.CreatedAt)
            .Skip((page - 1) * pageSize)
            .Take(pageSize)
            .ToListAsync();

        return new DoctorScanHistoryDto
        {
            Scans      = scans.Select(MapScanToDto).ToList(),
            TotalCount = total,
            Page       = page,
            PageSize   = pageSize,
        };
    }

    // ── Get single patient scan ───────────────────────────────
    public async Task<DoctorScanResultDto?> GetPatientScanAsync(
        string doctorUserId, string patientUserId, Guid scanId)
    {
        var consent = await RequireActiveConsentAsync(doctorUserId, patientUserId);
        var allowedScanTypes = ParseAllowedScanTypes(consent.AllowedScanTypesJson);
        var query = _db.ScanRecords.Where(s => s.Id == scanId && s.UserId == patientUserId);
        if (allowedScanTypes is not null)
            query = query.Where(s => allowedScanTypes.Contains(s.ScanType));
        var scan = await query.FirstOrDefaultAsync();
        return scan == null ? null : MapScanToDto(scan);
    }

    // ── Helpers ───────────────────────────────────────────────
    private static List<ScanType>? ParseRequestedScanTypes(List<string>? requested)
    {
        if (requested == null) return null;
        if (requested.Count == 0)
            throw new ArgumentException("Select at least one scan type or omit scanTypes to request all scan types.");

        var allowed = new List<ScanType>();
        foreach (var value in requested)
        {
            if (!TryParseScanTypeName(value, out var scanType))
                throw new ArgumentException($"Unknown scan type: {value}");
            if (!allowed.Contains(scanType))
                allowed.Add(scanType);
        }
        return allowed;
    }

    // Null means unrestricted consent. Any malformed or empty explicit scope
    // fails closed to no scan types rather than granting all types.
    private static List<ScanType>? ParseAllowedScanTypes(string? json)
    {
        if (json is null) return null;
        var allowed = new List<ScanType>();
        try
        {
            var values = JsonSerializer.Deserialize<List<string?>>(json);
            if (values == null) return allowed;
            foreach (var value in values)
                if (TryParseScanTypeName(value, out var scanType) && !allowed.Contains(scanType))
                    allowed.Add(scanType);
        }
        catch (JsonException)
        {
            // Malformed stored scope must not broaden access.
        }
        return allowed;
    }

    private static bool TryParseScanTypeName(string? value, out ScanType scanType)
    {
        scanType = default;
        if (string.IsNullOrWhiteSpace(value)) return false;
        return Enum.TryParse(value, ignoreCase: false, out scanType) &&
            Enum.IsDefined(scanType) &&
            string.Equals(scanType.ToString(), value, StringComparison.Ordinal);
    }

    private async Task<PatientConsent> RequireActiveConsentAsync(string doctorUserId, string patientUserId)
    {
        var consent = await _db.PatientConsents
            .FirstOrDefaultAsync(c =>
                c.DoctorUserId  == doctorUserId &&
                c.PatientUserId == patientUserId &&
                c.Status == ConsentStatus.Granted &&
                c.RevokedAt == null &&
                (c.ExpiresAt == null || c.ExpiresAt > DateTime.UtcNow));

        if (consent == null)
            throw new UnauthorizedAccessException(
                "No active patient consent found. The patient must grant access first.");

        await _audit.LogAsync("Doctor.ViewPatientData", "PatientConsent",
            consent.Id.ToString(), doctorUserId,
            newValues: $"patientId={patientUserId}");

        return consent;
    }

    private static ConsentSummaryDto MapToDto(
        PatientConsent c, ApplicationUser patient, ApplicationUser doctor) => new()
    {
        Id             = c.Id,
        PatientUserId  = c.PatientUserId,
        PatientName    = patient.FullName,
        PatientEmail   = patient.Email ?? "",
        DoctorUserId   = c.DoctorUserId,
        DoctorName     = doctor.FullName,
        DoctorEmail    = doctor.Email ?? "",
        Status         = c.Status.ToString(),
        IsActive       = c.IsActive,
        AllowedScanTypes = c.AllowedScanTypesJson,
        ConsentMessage = c.ConsentMessage,
        RequestedAt    = c.RequestedAt,
        RespondedAt    = c.RespondedAt,
        ExpiresAt      = c.ExpiresAt,
    };

    // Doctor-facing results pass through the same single release-policy gate as
    // owner views. Stored legacy values are only surfaced when policy-compatible;
    // otherwise they fail closed to the release abstention result.
    private static AiInferenceResult ResolveStoredResult(ScanRecord scan)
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
                NextScanDays = null,
            };
        }
        return ClinicalScanPolicy.Resolve(candidate, scan.ScanType);
    }

    private static string SafeResultText(ScanRecord scan, AiInferenceResult result) => scan.Status switch
    {
        ScanStatus.Completed => result.DetectionResult,
        ScanStatus.Failed => "Photo processing failed",
        _ => "Processing photo",
    };

    private static DoctorScanResultDto MapScanToDto(ScanRecord s)
    {
        var result = ResolveStoredResult(s);
        return new()
        {
            Id                     = s.Id,
            ScanType               = s.ScanType,
            Status                 = s.Status,
            DetectionResult        = SafeResultText(s, result),
            ConfidenceScore        = result.ConfidenceScore,
            DetectionDetails       = result.DetectionDetails,
            AiRecommendation       = result.Recommendation,
            NextScanRecommendation = null,
            NextScanDate           = null,
            CreatedAt              = s.CreatedAt,
            CompletedAt            = s.CompletedAt,
        };
    }
}
