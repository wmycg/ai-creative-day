import { readdir, readFile, writeFile } from "node:fs/promises";
import { basename, join, relative } from "node:path";
import { GodotBuildError } from "./types.js";

export interface GodotProjectInspection {
  projectRoot: string;
  name: string;
  versionFeature: string;
}

function readIniValue(contents: string, section: string, key: string): string | undefined {
  let currentSection = "";
  for (const rawLine of contents.split(/\r?\n/)) {
    const line = rawLine.trim();
    const sectionMatch = /^\[([^\]]+)]$/.exec(line);
    if (sectionMatch) {
      currentSection = sectionMatch[1];
      continue;
    }
    if (currentSection !== section || !line || line.startsWith(";")) continue;
    const separator = line.indexOf("=");
    if (separator === -1 || line.slice(0, separator).trim() !== key) continue;
    return line.slice(separator + 1).trim();
  }
  return undefined;
}

function parseQuotedValue(value: string | undefined): string | undefined {
  if (!value) return undefined;
  if (!value.startsWith('"')) return value;
  try {
    return JSON.parse(value) as string;
  } catch {
    return undefined;
  }
}

function parseFeatures(value: string | undefined): string[] {
  if (!value) return [];
  const features: string[] = [];
  for (const match of value.matchAll(/("(?:\\.|[^"\\])*")/g)) {
    try {
      features.push(JSON.parse(match[1]) as string);
    } catch {
      // Godot will report malformed feature syntax during export.
    }
  }
  return features;
}

async function walkProject(root: string): Promise<string[]> {
  const files: string[] = [];
  const pending = [root];
  while (pending.length > 0) {
    const directory = pending.pop()!;
    const entries = await readdir(directory, { withFileTypes: true });
    for (const entry of entries) {
      const absolute = join(directory, entry.name);
      if (entry.isDirectory()) pending.push(absolute);
      else if (entry.isFile()) files.push(relative(root, absolute).replaceAll("\\", "/"));
    }
  }
  return files;
}

export async function inspectGodotProject(extractedRoot: string): Promise<GodotProjectInspection> {
  const files = await walkProject(extractedRoot);
  const manifests = files.filter((file) => file === "project.godot" || file.endsWith("/project.godot"));
  if (manifests.length !== 1) {
    throw new GodotBuildError(
      manifests.length === 0 ? "PROJECT_NOT_FOUND" : "MULTIPLE_PROJECTS",
      manifests.length === 0
        ? "归档中没有找到唯一的 project.godot"
        : "归档中包含多个 Godot 工程，无法确定工程根目录",
      "validation",
    );
  }

  const manifest = manifests[0];
  const projectRoot = join(extractedRoot, ...manifest.split("/").slice(0, -1));
  const projectFiles = files
    .filter((file) => file.startsWith(manifest.slice(0, -"project.godot".length)))
    .map((file) => file.slice(manifest.length - "project.godot".length));
  const relativeFiles = new Set(projectFiles.map((file) => file.toLowerCase()));

  if (
    [...relativeFiles].some(
      (file) => file.endsWith(".cs") || file.endsWith(".csproj") || file.endsWith(".sln"),
    )
  ) {
    throw new GodotBuildError(
      "UNSUPPORTED_CSHARP",
      "首版 Godot Web 构建仅支持 GDScript，不支持 C# 工程",
      "validation",
    );
  }
  if ([...relativeFiles].some((file) => file.endsWith(".gdextension"))) {
    throw new GodotBuildError(
      "UNSUPPORTED_GDEXTENSION",
      "首版 Godot Web 构建不支持原生 GDExtension 插件",
      "validation",
    );
  }

  const contents = await readFile(join(projectRoot, "project.godot"), "utf8");
  const features = parseFeatures(readIniValue(contents, "application", "config/features"));
  const versionFeature = features.find((feature) => /^4(?:\.\d+){1,2}$/.test(feature));
  if (!versionFeature) {
    throw new GodotBuildError(
      "ENGINE_VERSION_UNKNOWN",
      "project.godot 未声明可识别的 Godot 4 版本",
      "validation",
    );
  }
  if (versionFeature !== "4.7" && versionFeature !== "4.7.2") {
    throw new GodotBuildError(
      "ENGINE_VERSION_MISMATCH",
      `工程声明为 Godot ${versionFeature}，服务器基线为 Godot 4.7.2`,
      "validation",
    );
  }

  const renderingMethod = parseQuotedValue(
    readIniValue(contents, "rendering", "renderer/rendering_method"),
  );
  if (renderingMethod !== "gl_compatibility" || features.includes("C#")) {
    throw new GodotBuildError(
      features.includes("C#") ? "UNSUPPORTED_CSHARP" : "UNSUPPORTED_RENDERER",
      features.includes("C#")
        ? "首版 Godot Web 构建仅支持 GDScript，不支持 C# 工程"
        : "工程必须使用 Compatibility 渲染器（gl_compatibility）",
      "validation",
    );
  }

  const configuredName = parseQuotedValue(readIniValue(contents, "application", "config/name"));
  return {
    projectRoot,
    name: configuredName?.trim() || basename(projectRoot),
    versionFeature,
  };
}

const WEB_EXPORT_PRESET = `[preset.0]

name="Web"
platform="Web"
runnable=true
dedicated_server=false
custom_features=""
export_filter="all_resources"
include_filter=""
exclude_filter=""
export_path="build/web/index.html"
patches=PackedStringArray()
encryption_include_filters=""
encryption_exclude_filters=""
encrypt_pck=false
encrypt_directory=false
script_export_mode=2

[preset.0.options]

custom_template/debug=""
custom_template/release=""
variant/extensions_support=false
variant/thread_support=false
vram_texture_compression/for_desktop=true
vram_texture_compression/for_mobile=false
html/export_icon=true
html/custom_html_shell=""
html/head_include=""
html/canvas_resize_policy=2
html/focus_canvas_on_start=true
html/experimental_virtual_keyboard=false
progressive_web_app/enabled=false
`;

export async function configureSingleThreadWebExport(projectRoot: string): Promise<void> {
  await writeFile(join(projectRoot, "export_presets.cfg"), WEB_EXPORT_PRESET, "utf8");
}
