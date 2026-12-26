using System.Text.Json;
using MediScan.Core.Entities;
using MediScan.Core.Interfaces;

namespace MediScan.Core.Services;

// No task in this release has independent clinical acceptance. An upstream score,
// flag or recommendation cannot authorize diagnosis, prescriptions or follow-up.
public static class ClinicalScanPolicy
{
    public static string Module(ScanType type) => type switch {
        ScanType.Anemia => "anemia", ScanType.SkinDisease => "skin", ScanType.Posture => "posture",
        ScanType.EyeDisease => "eye", ScanType.Wound => "wound", ScanType.TongueDiagnosis => "tongue",
        ScanType.Retina => "retina", _ => throw new ArgumentException("Unknown scan type.") };

    public static AiInferenceResult ForCurrentRelease(ScanType type) => new() {
        DetectionResult = "Inconclusive — clinical model not validated",
        ConfidenceScore = 0,
        DetectionDetails = JsonSerializer.Serialize(new {
            module = Module(type), status = "not_clinically_validated", clinical_inference = false,
            research_preview = true, comparison_supported = false, prescription_supported = false,
            expected_image_modality = type == ScanType.Retina ? "fundus" : "external_photo" }),
        Recommendation = "Photo saved for review. This scan cannot confirm or rule out a medical condition. Ask a clinician about symptoms and follow-up.",
        NextScanDays = null
    };

    // The release policy is the only result this release may surface. An upstream
    // result is preserved only when it is policy-compatible: it must already be
    // the release policy result (same detection text, zero confidence, no
    // next-scan guidance) and its details must not claim clinical approval.
    // Anything else fails closed to the release policy.
    public static bool IsPolicyCompatible(AiInferenceResult? result)
    {
        if (result is null) return false;
        var policy = ForCurrentRelease(ScanType.Anemia);
        if (!string.Equals(result.DetectionResult, policy.DetectionResult, StringComparison.Ordinal))
            return false;
        if (result.ConfidenceScore != policy.ConfidenceScore)
            return false;
        if (result.NextScanDays.HasValue)
            return false;
        if (result.DetectionDetails != null && ClaimsClinicalApproval(result.DetectionDetails))
            return false;
        return true;
    }

    // Resolve applies the release policy exactly once: the supplied result is
    // kept only if it is policy-compatible; otherwise the fail-closed policy
    // result is returned.
    public static AiInferenceResult Resolve(AiInferenceResult? candidate, ScanType type)
    {
        if (IsPolicyCompatible(candidate))
            return candidate!;
        return ForCurrentRelease(type);
    }

    private static bool ClaimsClinicalApproval(string? detailsJson)
    {
        if (string.IsNullOrWhiteSpace(detailsJson)) return false;
        try
        {
            using var doc = JsonDocument.Parse(detailsJson);
            if (doc.RootElement.ValueKind != JsonValueKind.Object) return false;
            foreach (var prop in doc.RootElement.EnumerateObject())
            {
                if ((prop.Name == "clinical_inference" || prop.Name == "clinical_approved") && prop.Value.ValueKind == JsonValueKind.True)
                    return true;
            }
            return false;
        }
        catch (JsonException)
        {
            // Unparseable details cannot be verified, so fail closed.
            return true;
        }
    }
}
