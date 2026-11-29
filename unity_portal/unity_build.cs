using System;
using System.IO;
using System.Linq;
using UnityEditor;
using UnityEditor.Build.Reporting;
using UnityEngine;

namespace UnityPortalGuest.C5D0BD0A
{
    public static class Build
    {
        public static void Run()
        {
            string stageFile = Argument("-unityPortalStage");
            string stage = "worker";
            try
            {
                Mark(stageFile, stage);
                if (!BuildPipeline.IsBuildTargetSupported(BuildTargetGroup.WebGL, BuildTarget.WebGL))
                    throw new InvalidOperationException("Unity Web Build Support module is not installed or usable.");

                stage = "import";
                Mark(stageFile, stage);
                if (EditorUtility.scriptCompilationFailed)
                    throw new InvalidOperationException("Project script compilation failed; see editor.log.");
                if (AssetDatabase.LoadAssetAtPath<UnityEngine.Object>("Assets/WebGLTemplates/UnityPortal/index.html") == null &&
                    !File.Exists(Path.Combine(Application.dataPath, "WebGLTemplates/UnityPortal/index.html")))
                    throw new InvalidOperationException("UnityPortal Web template is missing.");

                stage = "scenes";
                Mark(stageFile, stage);
                string[] scenes = EditorBuildSettings.scenes.Where(scene => scene.enabled)
                    .Select(scene => scene.path).ToArray();
                if (scenes.Length == 0)
                    throw new InvalidOperationException("No enabled scenes in EditorBuildSettings.");
                foreach (string path in scenes)
                {
                    if (string.IsNullOrEmpty(path) || AssetDatabase.LoadAssetAtPath<SceneAsset>(path) == null)
                        throw new InvalidOperationException("Enabled scene is missing or failed to import: " + path);
                }

                stage = "build";
                Mark(stageFile, stage);
                PlayerSettings.WebGL.template = "PROJECT:UnityPortal";
                PlayerSettings.WebGL.compressionFormat = WebGLCompressionFormat.Gzip;
                PlayerSettings.WebGL.decompressionFallback = false;
                BuildReport report = BuildPipeline.BuildPlayer(new BuildPlayerOptions
                {
                    scenes = scenes,
                    locationPathName = Argument("-unityPortalOutput"),
                    target = BuildTarget.WebGL,
                    options = BuildOptions.StrictMode
                });
                BuildSummary summary = report.summary;
                Debug.Log($"UNITY_PORTAL_BUILD_RESULT result={summary.result} errors={summary.totalErrors} " +
                          $"warnings={summary.totalWarnings} size={summary.totalSize} duration={summary.totalTime}");
                if (summary.result != BuildResult.Succeeded)
                    throw new InvalidOperationException($"Unity Web build {summary.result} ({summary.totalErrors} errors). See editor.log.");
                Mark(stageFile, "complete");
            }
            catch (Exception exception)
            {
                Mark(stageFile, stage, exception.Message);
                Debug.LogException(exception);
                throw;
            }
        }

        private static string Argument(string name)
        {
            string[] args = Environment.GetCommandLineArgs();
            for (int i = 0; i + 1 < args.Length; i++)
                if (args[i] == name)
                    return args[i + 1];
            throw new ArgumentException("Missing command argument: " + name);
        }

        private static void Mark(string path, string phase, string error = "")
        {
            File.WriteAllText(path, phase + "\n" + error);
            Debug.Log("UNITY_PORTAL_STAGE " + phase);
        }
    }
}
