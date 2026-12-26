using MediScan.Tests;

namespace MediScan.Tests;

public sealed class AiServerFixturePythonResolutionTests
{
    [Fact]
    public void ResolvePythonExecutable_UsesExplicitOverride_WhenFileExists()
    {
        var temp = Path.Combine(Path.GetTempPath(), "mediscan-python-override-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(temp);
        try
        {
            var fakePython = Path.Combine(temp, OperatingSystem.IsWindows() ? "python.exe" : "python");
            File.WriteAllText(fakePython, string.Empty);

            var resolved = FastAiServerFixture.ResolvePythonExecutable(temp, overridePath: fakePython, isWindows: OperatingSystem.IsWindows());

            Assert.Equal(fakePython, resolved);
        }
        finally
        {
            Directory.Delete(temp, recursive: true);
        }
    }

    [Fact]
    public void ResolvePythonExecutable_ExplicitOverrideMissing_ThrowsInformativeError()
    {
        var missing = Path.Combine(Path.GetTempPath(), "mediscan-missing-python-" + Guid.NewGuid().ToString("N"), "python");

        var ex = Assert.Throws<FileNotFoundException>(() =>
            FastAiServerFixture.ResolvePythonExecutable(Path.GetTempPath(), overridePath: missing, isWindows: true));

        Assert.Contains("MEDISCAN_AI_PYTHON", ex.Message);
        Assert.Contains(missing, ex.Message);
    }

    [Fact]
    public void ResolvePythonExecutable_WindowsVenv_UsesScriptsPythonExe()
    {
        var root = Path.Combine(Path.GetTempPath(), "mediscan-ai-fixture-" + Guid.NewGuid().ToString("N"));
        var scripts = Path.Combine(root, ".venv", "Scripts");
        Directory.CreateDirectory(scripts);
        try
        {
            var expected = Path.Combine(scripts, "python.exe");
            File.WriteAllText(expected, string.Empty);

            var resolved = FastAiServerFixture.ResolvePythonExecutable(root, overridePath: null, isWindows: true, readEnvironment: false);

            Assert.Equal(expected, resolved);
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    [Fact]
    public void ResolvePythonExecutable_UnixVenv_UsesBinPython()
    {
        var root = Path.Combine(Path.GetTempPath(), "mediscan-ai-fixture-" + Guid.NewGuid().ToString("N"));
        var bin = Path.Combine(root, ".venv", "bin");
        Directory.CreateDirectory(bin);
        try
        {
            var expected = Path.Combine(bin, "python");
            File.WriteAllText(expected, string.Empty);

            var resolved = FastAiServerFixture.ResolvePythonExecutable(root, overridePath: null, isWindows: false, readEnvironment: false);

            Assert.Equal(expected, resolved);
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    [Fact]
    public void ResolvePythonExecutable_UnixVenv_FallsBackToPython3()
    {
        var root = Path.Combine(Path.GetTempPath(), "mediscan-ai-fixture-" + Guid.NewGuid().ToString("N"));
        var bin = Path.Combine(root, ".venv", "bin");
        Directory.CreateDirectory(bin);
        try
        {
            var expected = Path.Combine(bin, "python3");
            File.WriteAllText(expected, string.Empty);

            var resolved = FastAiServerFixture.ResolvePythonExecutable(root, overridePath: null, isWindows: false, readEnvironment: false);

            Assert.Equal(expected, resolved);
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    [Fact]
    public void ResolvePythonExecutable_MissingPython_ReportsCheckedPaths()
    {
        var root = Path.Combine(Path.GetTempPath(), "mediscan-ai-fixture-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(root);
        try
        {
            var ex = Assert.Throws<FileNotFoundException>(() =>
                FastAiServerFixture.ResolvePythonExecutable(root, overridePath: null, isWindows: false, readEnvironment: false));

            Assert.Contains("MEDISCAN_AI_PYTHON", ex.Message);
            Assert.Contains(Path.Combine(root, ".venv", "bin", "python"), ex.Message);
            Assert.Contains(Path.Combine(root, ".venv", "bin", "python3"), ex.Message);
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }
}
