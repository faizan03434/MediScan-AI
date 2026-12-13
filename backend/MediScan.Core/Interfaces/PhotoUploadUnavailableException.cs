namespace MediScan.Core.Interfaces;

public enum PhotoUploadStage { Normalization, Storage }

public sealed class PhotoUploadUnavailableException(PhotoUploadStage stage, Exception inner)
    : Exception("Photo upload dependency is unavailable.", inner)
{
    public PhotoUploadStage Stage { get; } = stage;
}
