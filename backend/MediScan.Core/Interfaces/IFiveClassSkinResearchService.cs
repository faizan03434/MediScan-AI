using System.Text.Json.Serialization;

namespace MediScan.Core.Interfaces;

public sealed class FiveClassSkinResult
{
    [JsonPropertyName("predicted_class")] public string PredictedClass { get; set; } = string.Empty;
    [JsonPropertyName("top_class")] public string TopClass { get; set; } = string.Empty;
    [JsonPropertyName("probabilities")] public Dictionary<string, double> Probabilities { get; set; } = new();
    [JsonPropertyName("class_order")] public List<string> ClassOrder { get; set; } = new();
    [JsonPropertyName("top_probability")] public double TopProbability { get; set; }
    [JsonPropertyName("research_only")] public bool ResearchOnly { get; set; }
    [JsonPropertyName("clinical_approved")] public bool ClinicalApproved { get; set; }
    [JsonPropertyName("status")] public string Status { get; set; } = string.Empty;
    [JsonPropertyName("disclaimer")] public string Disclaimer { get; set; } = string.Empty;
    [JsonPropertyName("label_status")] public string LabelStatus { get; set; } = string.Empty;
}

public interface IFiveClassSkinResearchService
{
    Task<FiveClassSkinResult> PredictAsync(Stream image, string contentType, CancellationToken cancellationToken, string declaration = "synthetic");
}
