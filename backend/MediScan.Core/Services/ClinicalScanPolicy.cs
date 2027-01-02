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

    // Accept only known preview text and flat, typed metadata from screening_preview.
    // Apply the same rules to fresh responses and previously stored records.
    public static bool IsPolicyCompatible(AiInferenceResult? result, ScanType? type = null)
    {
        var policy = ForCurrentRelease(type ?? ScanType.Anemia);
        if (result is null || result.DetectionResult != policy.DetectionResult
            || result.ConfidenceScore != 0 || result.NextScanDays.HasValue)
            return false;
        if (result.Recommendation != policy.Recommendation && result.Recommendation is not (
            "Photo saved for your history." or
            "Photo saved for your history. This preview cannot determine disease." or
            "Photo saved for your history. This preview cannot determine disease, severity, healing or which medicine is suitable. Review symptoms and any prescription with a licensed clinician. Do not delay care while waiting for a rescan."))
            return false;

        if (result.DetectionDetails is not { Length: > 0 and <= 2048 } details) return false;
        try
        {
            using var doc = JsonDocument.Parse(details);
            var root = doc.RootElement;
            if (root.ValueKind != JsonValueKind.Object || !root.TryGetProperty("module", out var module)
                || module.ValueKind != JsonValueKind.String
                || !Enum.GetValues<ScanType>().Any(t => (!type.HasValue || t == type) && Module(t) == module.GetString()))
                return false;
            var modality = module.GetString() == "retina" ? "fundus" : "external_photo";
            var seen = new HashSet<string>();
            foreach (var field in root.EnumerateObject())
            {
                var value = field.Value;
                if (!seen.Add(field.Name)) return false;
                var valid = field.Name switch
                {
                    "module" => true,
                    "mode" => value.ValueEquals("research_preview"),
                    "status" => value.ValueEquals("not_clinically_validated"),
                    "expected_image_modality" => value.ValueEquals(modality),
                    "width" or "height" => value.ValueKind == JsonValueKind.Number
                        && value.TryGetInt32(out var size) && size is > 0 and <= 65535,
                    "research_preview" => value.ValueKind == JsonValueKind.True,
                    "clinical_inference" or "clinical_approved" or "comparison_eligible" or
                    "comparison_supported" or "prescription_supported" or "image_modality_verified"
                        => value.ValueKind == JsonValueKind.False,
                    _ => false
                };
                if (!valid) return false;
            }
            return seen.Contains("clinical_inference");
        }
        catch (Exception ex) when (ex is JsonException or InvalidOperationException)
        {
            return false;
        }
    }

    public static AiInferenceResult Resolve(AiInferenceResult? candidate, ScanType type) =>
        IsPolicyCompatible(candidate, type) ? candidate! : ForCurrentRelease(type);
}
