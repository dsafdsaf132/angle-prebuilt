#!/usr/bin/env python3
#
# Copyright 2026 The ANGLE Project Authors.
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

import argparse
import ast
import datetime
import json
import os
import platform
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path


HEADER_DIRS = ("EGL", "GLES", "GLES2", "GLES3", "KHR")
RELEASE_DIR = Path("angle") / "out" / "Release"
EXPECTED_RELEASE_ARCHIVES = {
    "linux-x64.tar.gz": ("linux", "x64"),
    "linux-arm64.tar.gz": ("linux", "arm64"),
    "darwin-x64.tar.gz": ("darwin", "x64"),
    "darwin-arm64.tar.gz": ("darwin", "arm64"),
    "darwin-universal.tar.gz": ("darwin", "universal"),
    "win32-x64.zip": ("win32", "x64"),
    "win32-arm64.zip": ("win32", "arm64"),
}
DEFAULT_LINUX_ARM64_LLVM_VERSION = "23"
WINDOWS_DEBUGGER_PATCH_MARKER = "ANGLE CI: debugger tools are optional"
WINDOWS_SDK_DOWNLOADS_URL = (
    "https://learn.microsoft.com/en-us/windows/apps/windows-sdk/downloads?accept=text/markdown"
)
WINDOWS_SDK_LINK_HOST = "go.microsoft.com"
WINDOWS_SDK_DOWNLOAD_HOSTS = {
    "download.microsoft.com",
    "download.visualstudio.microsoft.com",
}

COMMON_GN_ARGS = {
    "is_debug": False,
    "is_component_build": False,
    "angle_use_static_angle": False,
    "angle_build_all": False,
    "angle_build_tests": False,
    "build_angle_deqp_tests": False,
    "build_angle_end2end_tests_library": False,
    "angle_enable_cl": False,
    "angle_enable_null": False,
    "angle_enable_renderdoc": False,
    "angle_enable_swiftshader": True,
    # Anonymous JIT pages avoid executable-memfd restrictions in Termux/proot.
    "swiftshader_use_named_mmap": False,
    "angle_enable_trace": False,
    "angle_enable_vulkan": True,
    # Linux/macOS can link the Vulkan loader into ANGLE.
    "angle_shared_libvulkan": False,
    "angle_enable_vulkan_api_dump_layer": False,
    "angle_enable_vulkan_validation_layers": False,
    "angle_enable_wgpu": False,
    "angle_with_capture_by_default": False,
    "clang_use_chrome_plugins": False,
    "symbol_level": 0,
    "treat_warnings_as_errors": False,
}

PLATFORM_GN_ARGS = {
    "linux": {
        "target_os": "linux",
        "angle_enable_d3d9": False,
        "angle_enable_d3d11": False,
        "angle_enable_gl": True,
        "angle_enable_gl_desktop_backend": True,
        "angle_enable_glsl": True,
        "angle_enable_essl": True,
        "angle_enable_hlsl": False,
        "angle_enable_metal": False,
        "angle_enable_msl": False,
        "angle_use_vulkan_display": False,
        "angle_use_wayland": False,
        "angle_use_x11": True,
        "ozone_platform_drm": False,
        "ozone_platform_headless": False,
        "ozone_platform_wayland": False,
        "ozone_platform_x11": False,
        "use_ozone": False,
    },
    "darwin": {
        "target_os": "mac",
        "angle_enable_cgl": False,
        "angle_enable_d3d9": False,
        "angle_enable_d3d11": False,
        "angle_enable_essl": False,
        "angle_enable_gl": False,
        "angle_enable_glsl": False,
        "angle_enable_hlsl": False,
        "angle_enable_metal": True,
        "angle_enable_msl": True,
    },
    "win32": {
        "target_os": "win",
        # The Windows loader defines DllMain, which conflicts with libGLESv2.
        "angle_shared_libvulkan": True,
        "angle_enable_d3d9": False,
        "angle_enable_d3d11": True,
        "angle_enable_d3d11_compositor_native_window": False,
        "angle_enable_essl": False,
        "angle_enable_gl": False,
        "angle_enable_glsl": False,
        "angle_enable_hlsl": True,
        "angle_enable_metal": False,
        "angle_enable_msl": False,
    },
}


SMOKE_SOURCE = r"""
#define EGL_EGLEXT_PROTOTYPES 1
#include <EGL/egl.h>
#include <EGL/eglext.h>
#include <EGL/eglext_angle.h>
#include <GLES3/gl3.h>
#include <cstdio>
#include <cstdlib>
#include <cstring>

static void fail(const char *message)
{
    std::fprintf(stderr, "%s (EGL error 0x%04x)\n", message, eglGetError());
    std::exit(1);
}

static GLuint compileSmokeShader(GLenum type, const char *source)
{
    GLuint shader = glCreateShader(type);
    glShaderSource(shader, 1, &source, nullptr);
    glCompileShader(shader);
    GLint compiled = GL_FALSE;
    glGetShaderiv(shader, GL_COMPILE_STATUS, &compiled);
    if (compiled != GL_TRUE)
    {
        char log[1024] = {};
        glGetShaderInfoLog(shader, sizeof(log), nullptr, log);
        std::fprintf(stderr, "%s\n", log);
        fail("Smoke shader compilation failed");
    }
    return shader;
}

static void checkShaderRendering()
{
    const char *vertexSource =
        "#version 300 es\n"
        "const vec2 p[3] = vec2[3](vec2(-1,-1), vec2(3,-1), vec2(-1,3));\n"
        "void main() { gl_Position = vec4(p[gl_VertexID], 0, 1); }\n";
    const char *fragmentSource =
        "#version 300 es\n"
        "precision mediump float;\n"
        "out vec4 color;\n"
        "void main() { color = vec4(0, 1, 0, 1); }\n";
    GLuint vertex = compileSmokeShader(GL_VERTEX_SHADER, vertexSource);
    GLuint fragment = compileSmokeShader(GL_FRAGMENT_SHADER, fragmentSource);
    GLuint program = glCreateProgram();
    glAttachShader(program, vertex);
    glAttachShader(program, fragment);
    glLinkProgram(program);
    GLint linked = GL_FALSE;
    glGetProgramiv(program, GL_LINK_STATUS, &linked);
    if (linked != GL_TRUE)
    {
        char log[1024] = {};
        glGetProgramInfoLog(program, sizeof(log), nullptr, log);
        std::fprintf(stderr, "%s\n", log);
        fail("Smoke shader link failed");
    }
    glUseProgram(program);
    glDrawArrays(GL_TRIANGLES, 0, 3);
    unsigned char pixel[4] = {};
    glReadPixels(8, 8, 1, 1, GL_RGBA, GL_UNSIGNED_BYTE, pixel);
    if (glGetError() != GL_NO_ERROR || pixel[0] != 0 || pixel[1] != 255 ||
        pixel[2] != 0 || pixel[3] != 255)
    {
        fail("Shader draw/readback pixel mismatch");
    }
    glUseProgram(0);
    glDeleteProgram(program);
    glDeleteShader(vertex);
    glDeleteShader(fragment);
    std::printf("Shader draw/readback passed\n");
}

static EGLDisplay getSwiftShaderDisplay()
{
    const EGLint attribs[] = {
        EGL_PLATFORM_ANGLE_TYPE_ANGLE, EGL_PLATFORM_ANGLE_TYPE_VULKAN_ANGLE,
        EGL_PLATFORM_ANGLE_DEVICE_TYPE_ANGLE, EGL_PLATFORM_ANGLE_DEVICE_TYPE_SWIFTSHADER_ANGLE,
#if defined(__linux__)
        EGL_PLATFORM_ANGLE_NATIVE_PLATFORM_TYPE_ANGLE, EGL_PLATFORM_SURFACELESS_MESA,
#endif
        EGL_NONE,
    };
    return eglGetPlatformDisplayEXT(EGL_PLATFORM_ANGLE_ANGLE,
                                    reinterpret_cast<void *>(EGL_DEFAULT_DISPLAY), attribs);
}

static EGLDisplay getAnglePlatformDisplay()
{
#if defined(_WIN32)
    const EGLint displayAttribs[] = {
        EGL_PLATFORM_ANGLE_TYPE_ANGLE, EGL_PLATFORM_ANGLE_TYPE_D3D11_ANGLE,
        EGL_PLATFORM_ANGLE_DEVICE_TYPE_ANGLE, EGL_PLATFORM_ANGLE_DEVICE_TYPE_D3D_WARP_ANGLE,
        EGL_NONE,
    };
#elif defined(__APPLE__)
    const EGLint displayAttribs[] = {
        EGL_PLATFORM_ANGLE_TYPE_ANGLE, EGL_PLATFORM_ANGLE_TYPE_METAL_ANGLE,
        EGL_NONE,
    };
#elif defined(__linux__)
    const EGLint displayAttribs[] = {
        EGL_PLATFORM_ANGLE_TYPE_ANGLE, EGL_PLATFORM_ANGLE_TYPE_OPENGL_ANGLE,
        EGL_NONE,
    };
#else
    const EGLint displayAttribs[] = {EGL_NONE};
#endif

    return eglGetPlatformDisplayEXT(EGL_PLATFORM_ANGLE_ANGLE,
                                    reinterpret_cast<void *>(EGL_DEFAULT_DISPLAY),
                                    displayAttribs);
}

int main()
{
    const bool software = std::getenv("ANGLE_SMOKE_SWIFTSHADER") != nullptr;
    EGLDisplay display = software ? getSwiftShaderDisplay() : eglGetDisplay(EGL_DEFAULT_DISPLAY);

    EGLint major = 0;
    EGLint minor = 0;
    if (display == EGL_NO_DISPLAY || !eglInitialize(display, &major, &minor))
    {
        if (software)
        {
            fail("SwiftShader eglInitialize failed");
        }
        display = getAnglePlatformDisplay();
        if (display == EGL_NO_DISPLAY)
        {
            if (std::getenv("ANGLE_SMOKE_ALLOW_NO_DISPLAY") != nullptr)
            {
                std::fprintf(stderr, "Skipping runtime smoke: no EGL display is available\n");
                return 0;
            }
            fail("eglGetDisplay/eglGetPlatformDisplayEXT failed");
        }
        if (!eglInitialize(display, &major, &minor))
        {
            fail("eglInitialize failed");
        }
    }

    EGLint configAttribs[] = {
        EGL_SURFACE_TYPE, EGL_PBUFFER_BIT,
        EGL_RENDERABLE_TYPE, EGL_OPENGL_ES3_BIT,
        EGL_RED_SIZE, 8,
        EGL_GREEN_SIZE, 8,
        EGL_BLUE_SIZE, 8,
        EGL_ALPHA_SIZE, 8,
        EGL_NONE,
    };

    EGLConfig config = nullptr;
    EGLint configCount = 0;
    if (!eglChooseConfig(display, configAttribs, &config, 1, &configCount) || configCount < 1)
    {
        fail("eglChooseConfig failed");
    }

    EGLint surfaceAttribs[] = {
        EGL_WIDTH, 16,
        EGL_HEIGHT, 16,
        EGL_NONE,
    };
    EGLSurface surface = eglCreatePbufferSurface(display, config, surfaceAttribs);
    if (surface == EGL_NO_SURFACE)
    {
        fail("eglCreatePbufferSurface failed");
    }

    EGLint contextAttribs[] = {
        EGL_CONTEXT_CLIENT_VERSION, 3,
        EGL_NONE,
    };
    EGLContext context = eglCreateContext(display, config, EGL_NO_CONTEXT, contextAttribs);
    if (context == EGL_NO_CONTEXT)
    {
        fail("eglCreateContext failed");
    }

    if (!eglMakeCurrent(display, surface, surface, context))
    {
        fail("eglMakeCurrent failed");
    }

    const GLubyte *version = glGetString(GL_VERSION);
    if (version == nullptr)
    {
        fail("glGetString(GL_VERSION) failed");
    }
    std::printf("GL_VERSION=%s\n", reinterpret_cast<const char *>(version));
    const char *renderer = reinterpret_cast<const char *>(glGetString(GL_RENDERER));
    std::printf("GL_RENDERER=%s\n", renderer ? renderer : "unknown");
    if (software && (!renderer || !std::strstr(renderer, "SwiftShader")))
    {
        fail("Software smoke did not select SwiftShader");
    }

    glViewport(0, 0, 16, 16);
    glClearColor(0.0f, 0.25f, 0.5f, 1.0f);
    glClear(GL_COLOR_BUFFER_BIT);
    if (glGetError() != GL_NO_ERROR)
    {
        fail("glClear failed");
    }

    unsigned char pixel[4] = {};
    glReadPixels(0, 0, 1, 1, GL_RGBA, GL_UNSIGNED_BYTE, pixel);
    if (glGetError() != GL_NO_ERROR || pixel[0] != 0 ||
        pixel[1] < 63 || pixel[1] > 65 || pixel[2] < 127 || pixel[2] > 129 || pixel[3] != 255)
    {
        fail("Clear/readback pixel mismatch");
    }

    if (software)
    {
        checkShaderRendering();
    }

    eglMakeCurrent(display, EGL_NO_SURFACE, EGL_NO_SURFACE, EGL_NO_CONTEXT);
    eglDestroySurface(display, surface);
    eglDestroyContext(display, context);
    eglTerminate(display);
    return 0;
}
"""


def run(cmd, cwd=None, env=None, check=True):
    printable = " ".join(str(part) for part in cmd)
    print(f"+ {printable}", flush=True)
    return subprocess.run(cmd, cwd=cwd, env=env, text=True, check=check)


def run_output(cmd, cwd=None, env=None, check=True):
    printable = " ".join(str(part) for part in cmd)
    print(f"+ {printable}", flush=True)
    result = subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=check,
    )
    print(result.stdout, end="")
    return result.stdout


def format_gn_value(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value)
    raise TypeError(f"Unsupported GN value: {value!r}")


SWIFTSHADER_REACTOR_CONFIG = '''config("swiftshader_reactor_base_private_config") {
  defines = [ "REACTOR_ANONYMOUS_MMAP_NAME=swiftshader_jit" ]
}'''

SWIFTSHADER_REACTOR_CONFIG_PATTERN = re.compile(
    r'config\(\s*"swiftshader_reactor_base_private_config"\s*\)\s*\{\s*'
    r'defines\s*=\s*\[\s*"REACTOR_ANONYMOUS_MMAP_NAME=swiftshader_jit"\s*,?\s*\]\s*\}'
)

SWIFTSHADER_REACTOR_CONFIG_PATCHED = '''declare_args() {
  # Named mappings aid profiling, but executable memfd pages may be forbidden
  # by the host (for example Android with Termux/proot).
  swiftshader_use_named_mmap = true
}

config("swiftshader_reactor_base_private_config") {
  defines = []
  if (swiftshader_use_named_mmap) {
    defines += [ "REACTOR_ANONYMOUS_MMAP_NAME=swiftshader_jit" ]
  }
}'''

SWIFTSHADER_MEMORY_REPLACEMENTS = {
    "#elif defined(__Fuchsia__)\n\tzx_handle_t vmo;":
    "#elif defined(__linux__)\n"
    "\t// Without named mappings, use private anonymous pages for JIT code.\n"
    "\tmapping = mmap(nullptr, length, permissionsToMmapProt(permissions),\n"
    "\t               MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);\n"
    "\tif(mapping == MAP_FAILED)\n"
    "\t{\n"
    "\t\tmapping = nullptr;\n"
    "\t}\n"
    "#elif defined(__Fuchsia__)\n\tzx_handle_t vmo;",
    "#elif defined(__APPLE__) || (defined(__linux__) && defined(REACTOR_ANONYMOUS_MMAP_NAME))":
    "#elif defined(__APPLE__) || defined(__linux__)",
}


def replace_swiftshader_source(text, original, patched, path):
    if text.count(patched) == 1:
        if text.count(original) != patched.count(original):
            raise RuntimeError(f"Mixed SwiftShader source versions in {path}")
        return text
    if text.count(original) != 1:
        raise RuntimeError(f"Unexpected SwiftShader source in {path}")
    return text.replace(original, patched)


def patch_swiftshader_reactor_config(text, path):
    # Accept formatting differences, but only the known single-definition config.
    declarations = re.findall(r'config\(\s*"swiftshader_reactor_base_private_config"\s*\)', text)
    if len(declarations) != 1:
        raise RuntimeError(f"Unexpected SwiftShader Reactor configuration in {path}")
    if text.count(SWIFTSHADER_REACTOR_CONFIG_PATCHED) == 1:
        return text
    if "swiftshader_use_named_mmap" in text:
        raise RuntimeError(f"Conflicting SwiftShader named-mmap option in {path}")
    matches = list(SWIFTSHADER_REACTOR_CONFIG_PATTERN.finditer(text))
    if len(matches) != 1:
        raise RuntimeError(f"Unexpected SwiftShader Reactor configuration in {path}")
    match = matches[0]
    return text[:match.start()] + SWIFTSHADER_REACTOR_CONFIG_PATCHED + text[match.end():]


def prepare_swiftshader(args):
    root = Path(args.source_root) / "third_party/SwiftShader/src/Reactor"
    config_path = root / "BUILD.gn"
    memory_path = root / "ExecutableMemory.cpp"
    config = config_path.read_text(encoding="utf-8")
    memory = memory_path.read_text(encoding="utf-8")
    config = patch_swiftshader_reactor_config(config, config_path)
    for original, patched in SWIFTSHADER_MEMORY_REPLACEMENTS.items():
        memory = replace_swiftshader_source(memory, original, patched, memory_path)
    # Validate both files before modifying either; upstream drift must fail closed.
    config_path.write_text(config, encoding="utf-8")
    memory_path.write_text(memory, encoding="utf-8")
    print("Prepared SwiftShader named-mmap option and anonymous JIT allocation")


def write_gn_args(args):
    gn_args = dict(COMMON_GN_ARGS)
    gn_args.update(PLATFORM_GN_ARGS[args.platform])
    cc_wrapper = getattr(args, "cc_wrapper", "")
    if cc_wrapper:
        if '"' in cc_wrapper or "\n" in cc_wrapper or "\r" in cc_wrapper:
            raise ValueError("Invalid compiler wrapper path")
        gn_args["cc_wrapper"] = f'"{cc_wrapper}"'
        # External compiler wrappers run through Ninja on every cached target.
        gn_args["use_siso"] = False
    clang_version = getattr(args, "clang_version", "")
    if args.platform == "linux" and args.arch == "arm64" and clang_version:
        if not re.fullmatch(r"[0-9]+", clang_version):
            raise ValueError(f"Invalid clang version: {clang_version}")
        gn_args["clang_base_path"] = f"/usr/lib/llvm-{clang_version}"
        gn_args["clang_version"] = clang_version
        gn_args["is_clang"] = True
        gn_args["target_cpu"] = args.arch
        gn_args["use_sysroot"] = False
    else:
        gn_args["target_cpu"] = args.arch

    if args.platform == "win32" and args.arch == "x64":
        # The Siso version pinned in DEPS cannot handle SDK dependencies on C:
        # when the GitHub Actions workspace is on D:. Upstream fixed this in
        # build.git 37d5865019489e6419134801baa234732fb7fec0.
        gn_args["use_siso"] = False

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"{key} = {format_gn_value(gn_args[key])}" for key in sorted(gn_args)]
    output.write_text("\n".join(lines) + "\n", encoding="utf-8")

    if args.json_output:
        json_output = Path(args.json_output)
        json_output.parent.mkdir(parents=True, exist_ok=True)
        json_output.write_text(json.dumps(gn_args, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    print(output.read_text(encoding="utf-8"))


def parse_numeric_version(value):
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+){3}", value):
        raise ValueError(f"Invalid four-part version: {value}")
    return tuple(int(part) for part in value.split("."))


def read_chromium_sdk_version(path):
    text = Path(path).read_text(encoding="utf-8")
    matches = re.findall(r"^SDK_VERSION\s*=\s*['\"]([^'\"]+)['\"]\s*$", text, re.MULTILINE)
    if len(matches) != 1:
        raise RuntimeError(f"Expected exactly one SDK_VERSION in {path}, found {len(matches)}")
    parse_numeric_version(matches[0])
    return matches[0]


def windows_sdk_root(sdk_root=None):
    if sdk_root:
        return Path(sdk_root)
    if os.environ.get("WINDOWSSDKDIR"):
        return Path(os.environ["WINDOWSSDKDIR"])
    program_files_x86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    return Path(program_files_x86) / "Windows Kits" / "10"


def required_windows_sdk_files(sdk_root, sdk_version, arch):
    if arch not in ("x64", "arm64"):
        raise ValueError(f"Unsupported Windows SDK architecture: {arch}")
    sdk_root = Path(sdk_root)
    return (
        sdk_root / "Include" / sdk_version / "shared" / "sdkddkver.h",
        sdk_root / "Include" / sdk_version / "ucrt" / "stdio.h",
        sdk_root / "Include" / sdk_version / "um" / "Windows.h",
        sdk_root / "Lib" / sdk_version / "ucrt" / arch / "ucrt.lib",
        sdk_root / "Lib" / sdk_version / "um" / arch / "kernel32.lib",
        sdk_root / "Bin" / sdk_version / "x64" / "midl.exe",
        sdk_root / "Bin" / sdk_version / "x64" / "rc.exe",
    )


def missing_windows_sdk_files(sdk_root, sdk_version, arch):
    return [path for path in required_windows_sdk_files(sdk_root, sdk_version, arch) if not path.is_file()]


def installed_windows_sdks(sdk_root, arch=None):
    sdk_root = Path(sdk_root)
    include_root = sdk_root / "Include"
    if not include_root.is_dir():
        raise FileNotFoundError(f"Windows SDK include directory not found: {include_root}")

    required = (
        ("Include", "shared"),
        ("Include", "ucrt"),
        ("Include", "um"),
        ("Lib", "ucrt"),
        ("Lib", "um"),
    )
    versions = []
    for path in include_root.iterdir():
        if not path.is_dir():
            continue
        try:
            parsed = parse_numeric_version(path.name)
        except ValueError:
            continue
        if all((sdk_root / category / path.name / component).is_dir() for category, component in required):
            if arch and missing_windows_sdk_files(sdk_root, path.name, arch):
                continue
            versions.append((parsed, path.name))
    return [name for _, name in sorted(versions)]


def download_file(url, destination, attempts=3):
    destination = Path(destination)
    partial = destination.with_suffix(destination.suffix + ".part")
    request = urllib.request.Request(url, headers={"User-Agent": "ANGLE-CI/1.0"})
    for attempt in range(1, attempts + 1):
        try:
            partial.unlink(missing_ok=True)
            with urllib.request.urlopen(request, timeout=60) as response, partial.open("wb") as output:
                shutil.copyfileobj(response, output, length=1024 * 1024)
                final_url = response.geturl()
            partial.replace(destination)
            return final_url
        except Exception:
            partial.unlink(missing_ok=True)
            if attempt == attempts:
                raise
            print(f"Windows SDK download attempt {attempt} failed; retrying")
            time.sleep(attempt * 10)


def download_text(url, attempts=3):
    request = urllib.request.Request(
        url,
        headers={"Accept": "text/markdown", "User-Agent": "ANGLE-CI/1.0"},
    )
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return response.read().decode("utf-8")
        except Exception:
            if attempt == attempts:
                raise
            print(f"Windows SDK release list attempt {attempt} failed; retrying")
            time.sleep(attempt * 10)


def require_https_host(url, allowed_hosts):
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname not in allowed_hosts:
        allowed = ", ".join(sorted(allowed_hosts))
        raise RuntimeError(f"Untrusted Windows SDK URL {url!r}; expected HTTPS host: {allowed}")


def resolve_windows_sdk_installer(requested_version, downloads_text):
    requested = parse_numeric_version(requested_version)
    candidates = []
    pattern = re.compile(
        r"Windows SDK for Windows[^\n]*\((10\.0\.\d+\.\d+)\)[^\n]*"
        r"\[Installer\]\((?P<url>(?:https:)?//go\.microsoft\.com/[^)]+)\)",
        re.IGNORECASE,
    )
    for match in pattern.finditer(downloads_text):
        release_version = match.group(1)
        parsed_version = parse_numeric_version(release_version)
        if parsed_version[:3] != requested[:3]:
            continue
        url = match.group("url")
        if url.startswith("//"):
            url = "https:" + url
        require_https_host(url, {WINDOWS_SDK_LINK_HOST})
        candidates.append((parsed_version, release_version, url))

    if not candidates:
        raise RuntimeError(
            f"Microsoft does not list an installer for upstream Windows SDK {requested_version}"
        )
    _, release_version, url = max(candidates)
    return release_version, url


def verify_microsoft_authenticode(path):
    if os.name != "nt":
        raise RuntimeError("Authenticode verification is only supported on Windows")
    powershell = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
    if not powershell:
        raise RuntimeError("PowerShell is required to verify the Windows SDK installer")
    script = (
        "$ErrorActionPreference = 'Stop'; "
        "$signature = Get-AuthenticodeSignature "
        "-LiteralPath $env:ANGLE_CI_WINDOWS_SDK_INSTALLER; "
        "if ($signature.Status -ne 'Valid') { "
        "throw ('Invalid Authenticode status: ' + $signature.Status) }; "
        "$subject = $signature.SignerCertificate.Subject; "
        "if ($subject -notmatch '(^|,\\s*)O=Microsoft Corporation(,|$)' -and "
        "$subject -notmatch '^CN=Microsoft Corporation(,|$)') { "
        "throw ('Unexpected Authenticode signer: ' + $subject) }; "
        "Write-Output $subject"
    )
    env = os.environ.copy()
    env["ANGLE_CI_WINDOWS_SDK_INSTALLER"] = str(Path(path).resolve())
    result = subprocess.run(
        [powershell, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
        check=False,
        capture_output=True,
        env=env,
        text=True,
    )
    if result.returncode != 0:
        details = (result.stderr or result.stdout).strip()
        raise RuntimeError(f"Windows SDK installer signature verification failed: {details}")
    print(f"Verified Windows SDK installer signer: {result.stdout.strip()}")


def chromium_windows_sdk_version(source_root):
    source_root = Path(source_root)
    setup_version = read_chromium_sdk_version(
        source_root / "build" / "toolchain" / "win" / "setup_toolchain.py"
    )
    vs_version = read_chromium_sdk_version(source_root / "build" / "vs_toolchain.py")
    if setup_version != vs_version:
        raise RuntimeError(
            f"Chromium Windows SDK versions disagree: setup={setup_version}, vs={vs_version}"
        )
    return setup_version


def install_windows_sdk(args):
    sdk_root = windows_sdk_root(args.sdk_root)
    requested_version = chromium_windows_sdk_version(args.source_root)
    missing = missing_windows_sdk_files(sdk_root, requested_version, args.arch)
    if not missing:
        print(f"Upstream Windows SDK {requested_version} is already complete for {args.arch}")
        return

    if os.name != "nt":
        raise RuntimeError("Windows SDK installation is only supported on Windows")
    downloads_text = download_text(WINDOWS_SDK_DOWNLOADS_URL)
    release_version, installer_url = resolve_windows_sdk_installer(
        requested_version, downloads_text
    )
    print(
        f"Upstream requests Windows SDK {requested_version}; "
        f"Microsoft installer release is {release_version}"
    )

    download_dir = Path(args.download_dir)
    download_dir.mkdir(parents=True, exist_ok=True)
    installer = download_dir / f"winsdksetup-{release_version}.exe"
    log_path = download_dir / f"winsdksetup-{release_version}.log"
    final_url = download_file(installer_url, installer)
    require_https_host(final_url, WINDOWS_SDK_DOWNLOAD_HOSTS)
    verify_microsoft_authenticode(installer)

    features = ["OptionId.DesktopCPPx64", "OptionId.WindowsDesktopDebuggers"]
    if args.arch == "arm64":
        features.append("OptionId.DesktopCPPARM64")
    command = [
        str(installer),
        "/features",
        *features,
        "/quiet",
        "/norestart",
        "/ceip",
        "off",
        "/log",
        str(log_path),
    ]
    print(f"Installing upstream Windows SDK {requested_version} for {args.arch}")
    try:
        result = subprocess.run(command, check=False)
        if result.returncode not in (0, 3010):
            raise RuntimeError(f"Windows SDK installer exited with {result.returncode}")
    except Exception:
        if log_path.is_file():
            log_lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            print("Windows SDK installer log tail:")
            print("\n".join(log_lines[-80:]))
        raise

    missing = missing_windows_sdk_files(sdk_root, requested_version, args.arch)
    if missing:
        formatted = "\n".join(f"  - {path}" for path in missing)
        raise RuntimeError(
            f"Upstream Windows SDK {requested_version} installation is incomplete:\n{formatted}"
        )
    print(f"Installed upstream Windows SDK {requested_version} for {args.arch}")


def installed_ntddi_macros(sdk_root, sdk_version):
    header = Path(sdk_root) / "Include" / sdk_version / "shared" / "sdkddkver.h"
    text = header.read_text(encoding="utf-8", errors="replace")
    macros = []
    for name, value in re.findall(
        r"^\s*#\s*define\s+(NTDDI_[A-Z0-9_]+)\s+(0x[0-9A-Fa-f]+)\b",
        text,
        re.MULTILINE,
    ):
        macros.append((int(value, 16), name))
    if not macros:
        raise RuntimeError(f"No Windows 11 NTDDI release macros found in {header}")
    return {name for _, name in macros}


def select_installed_windows_sdk(source_root, sdk_root, arch):
    source_root = Path(source_root)
    win_config = source_root / "build" / "config" / "win" / "BUILD.gn"

    requested_version = chromium_windows_sdk_version(source_root)
    installed = installed_windows_sdks(sdk_root, arch=arch)
    print(f"Chromium requested Windows SDK: {requested_version}")
    print(f"Installed Windows SDKs: {', '.join(installed)}")
    if requested_version not in installed:
        raise RuntimeError(
            f"Upstream Windows SDK {requested_version} is not completely installed for {arch}"
        )

    config_text = win_config.read_text(encoding="utf-8")
    current_macros = re.findall(r'"NTDDI_VERSION=(NTDDI_[A-Z0-9_]+)"', config_text)
    if len(current_macros) > 1:
        raise RuntimeError(f"Expected at most one NTDDI_VERSION in {win_config}")
    if current_macros:
        available_macros = installed_ntddi_macros(sdk_root, requested_version)
        current_macro = current_macros[0]
        if current_macro not in available_macros:
            raise RuntimeError(
                f"Upstream NTDDI macro {current_macro} is unavailable in Windows SDK "
                f"{requested_version}"
            )
    print(f"Using exact upstream Windows SDK {requested_version}")
    return requested_version


def make_windows_debugger_tools_optional(source_root):
    path = Path(source_root) / "build" / "vs_toolchain.py"
    text = path.read_text(encoding="utf-8")
    if WINDOWS_DEBUGGER_PATCH_MARKER in text:
        return True

    try:
        tree = ast.parse(text, filename=str(path))
    except SyntaxError as error:
        print(f"::warning::Cannot parse Chromium vs_toolchain.py: {error}")
        return False

    functions = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "_CopyDebugger"
    ]
    if not functions:
        if "dbghelp.dll" not in text:
            print("Chromium no longer copies Windows debugger tools; no compatibility patch needed")
            return True
        print("::warning::Chromium debugger copying changed; refusing an unsafe source patch")
        return False
    if len(functions) != 1:
        print("::warning::Found multiple Chromium _CopyDebugger functions")
        return False

    function = functions[0]
    named_args = [*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs]
    if not any(argument.arg == "target_cpu" for argument in named_args):
        print("::warning::Chromium _CopyDebugger no longer accepts target_cpu")
        return False
    gets_sdk_dir = any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "SetEnvironmentAndGetSDKDir"
        for node in ast.walk(function)
    )
    if not gets_sdk_dir:
        print("::warning::Chromium _CopyDebugger no longer uses the expected SDK lookup")
        return False
    if not function.body:
        print("::warning::Chromium _CopyDebugger has no body")
        return False

    first_statement = function.body[0]
    has_docstring = (
        isinstance(first_statement, ast.Expr)
        and isinstance(first_statement.value, ast.Constant)
        and isinstance(first_statement.value.value, str)
    )
    if has_docstring:
        insertion_line = first_statement.end_lineno
        indent_node = function.body[1] if len(function.body) > 1 else first_statement
    else:
        insertion_line = first_statement.lineno - 1
        indent_node = first_statement

    lines = text.splitlines(keepends=True)
    indent_line = lines[indent_node.lineno - 1]
    body_indent = indent_line[: len(indent_line) - len(indent_line.lstrip(" \t"))]
    if "\t" in body_indent:
        print("::warning::Chromium _CopyDebugger uses unsupported tab indentation")
        return False
    nested_indent = body_indent + "    "
    patch = (
        f"{body_indent}# {WINDOWS_DEBUGGER_PATCH_MARKER} for prebuilt release builds.\n"
        f"{body_indent}import os as _angle_ci_os\n"
        f"{body_indent}_angle_ci_sdk_dir = SetEnvironmentAndGetSDKDir()\n"
        f"{body_indent}if _angle_ci_sdk_dir:\n"
        f"{nested_indent}_angle_ci_debugger_dir = _angle_ci_os.path.join(\n"
        f"{nested_indent}    _angle_ci_sdk_dir, 'Debuggers', target_cpu)\n"
        f"{nested_indent}if not _angle_ci_os.path.isfile(\n"
        f"{nested_indent}        _angle_ci_os.path.join(_angle_ci_debugger_dir, 'dbghelp.dll')):\n"
        f"{nested_indent}    print('Skipping missing debugger tools: %s' % _angle_ci_debugger_dir)\n"
        f"{nested_indent}    return\n"
    )
    lines.insert(insertion_line, patch)
    patched_text = "".join(lines)
    try:
        ast.parse(patched_text, filename=str(path))
    except SyntaxError as error:
        print(f"::warning::Generated Chromium debugger patch is invalid: {error}")
        return False

    path.write_text(patched_text, encoding="utf-8")
    print("Made optional Windows debugger tools non-fatal")
    return True


def prepare_windows_toolchain(args):
    sdk_root = windows_sdk_root(args.sdk_root)
    selected = select_installed_windows_sdk(args.source_root, sdk_root, args.arch)
    if args.arch == "arm64" and not make_windows_debugger_tools_optional(args.source_root):
        raise RuntimeError("Chromium Windows debugger copying could not be safely adapted")
    print(f"windows-sdk={selected}")


def parse_angle_version(source_root, angle_ref):
    normalized_ref = (angle_ref or "").removeprefix("refs/heads/")
    try:
        position = subprocess.check_output(
            [
                "git",
                "log",
                "-1",
                "--format=%(trailers:key=Upstream-ANGLE-Commit-Position,valueonly)",
                "--grep=^Upstream-ANGLE-Commit-Position:",
                "HEAD",
            ],
            cwd=source_root,
            text=True,
        ).strip()
        if position:
            if normalized_ref == "main":
                return f"main-{position}"
            return position
    except subprocess.SubprocessError:
        pass

    try:
        message = subprocess.check_output(
            ["git", "log", "-1", "--format=%B", "HEAD"], cwd=source_root, text=True
        )
        footer = re.search(r"^Upstream-ANGLE-Commit-Position:\s*(\d+)\s*$", message, re.MULTILINE)
        if footer:
            version = footer.group(1)
            if normalized_ref == "main":
                return f"main-{version}"
            return version
    except subprocess.SubprocessError:
        pass

    try:
        sync_commit = subprocess.check_output(
            [
                "git",
                "log",
                "-1",
                "--format=%H",
                "--grep=^chore(sync): merge upstream ANGLE",
                "HEAD",
            ],
            cwd=source_root,
            text=True,
        ).strip()
        if sync_commit:
            upstream_parent = subprocess.check_output(
                ["git", "rev-parse", f"{sync_commit}^2"], cwd=source_root, text=True
            ).strip()
            version = subprocess.check_output(
                ["git", "rev-list", upstream_parent, "--count"], cwd=source_root, text=True
            ).strip()
            if version and version != "0":
                if normalized_ref == "main":
                    return f"main-{version}"
                return version
    except subprocess.SubprocessError:
        pass

    commit_id = Path(source_root) / "src" / "commit_id.py"
    if commit_id.exists():
        try:
            version = subprocess.check_output(
                [sys.executable, str(commit_id), "position"], cwd=source_root, text=True
            ).strip()
            if version and version != "0":
                if normalized_ref == "main":
                    return f"main-{version}"
                return version
        except subprocess.SubprocessError:
            pass

    match = re.search(r"(?:^|/)(\d{4,})(?:$|[-_/])", angle_ref or "")
    if match:
        return match.group(1)

    try:
        short_commit = subprocess.check_output(
            ["git", "rev-parse", "--short=12", "HEAD"], cwd=source_root, text=True
        ).strip()
        if normalized_ref == "main":
            return f"main-{short_commit}"
        return short_commit
    except subprocess.SubprocessError:
        return "unknown"


def copy_header_dirs(source_root, package_root):
    include_src = Path(source_root) / "include"
    include_dst = package_root / "angle" / "include"
    include_dst.mkdir(parents=True, exist_ok=True)
    for header_dir in HEADER_DIRS:
        src = include_src / header_dir
        if not src.is_dir():
            raise FileNotFoundError(f"Missing include directory: {src}")
        shutil.copytree(src, include_dst / header_dir, dirs_exist_ok=True)


def copy_one(src, dst):
    if not src.exists():
        raise FileNotFoundError(f"Missing build output: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)


def maybe_copy(src, dst):
    if src.exists():
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        return True
    return False


def swiftshader_library(target_platform):
    return {
        "linux": "libvk_swiftshader.so",
        "darwin": "libvk_swiftshader.dylib",
        "win32": "vk_swiftshader.dll",
    }[target_platform]


def has_swiftshader(metadata):
    gn_args = metadata["gnArgs"]
    if metadata.get("arch") == "universal":
        return all(gn_args.get(arch, {}).get("angle_enable_swiftshader", False)
                   for arch in ("x64", "arm64"))
    return gn_args.get("angle_enable_swiftshader", False)


def copy_build_outputs(source_root, build_dir, package_root, target_platform):
    out_dst = package_root / RELEASE_DIR
    out_dst.mkdir(parents=True, exist_ok=True)
    build_dir = Path(build_dir)

    if target_platform == "linux":
        for name in ("libEGL.so", "libGLESv2.so"):
            copy_one(build_dir / name, out_dst / name)
        for pattern in ("libEGL.so.*", "libGLESv2.so.*"):
            for src in sorted(build_dir.glob(pattern)):
                if not src.name.endswith(".TOC"):
                    maybe_copy(src, out_dst / src.name)
    elif target_platform == "darwin":
        for name in ("libEGL.dylib", "libGLESv2.dylib"):
            copy_one(build_dir / name, out_dst / name)
    elif target_platform == "win32":
        for name in ("libEGL.dll", "libGLESv2.dll"):
            copy_one(build_dir / name, out_dst / name)

        for base in ("libEGL", "libGLESv2"):
            import_lib = build_dir / f"{base}.lib"
            dll_import_lib = build_dir / f"{base}.dll.lib"
            if import_lib.exists():
                copy_one(import_lib, out_dst / f"{base}.lib")
                maybe_copy(dll_import_lib, out_dst / f"{base}.dll.lib")
            elif dll_import_lib.exists():
                copy_one(dll_import_lib, out_dst / f"{base}.dll.lib")
                copy_one(dll_import_lib, out_dst / f"{base}.lib")
            else:
                raise FileNotFoundError(f"Missing import library for {base}")

            maybe_copy(build_dir / f"{base}.pdb", out_dst / f"{base}.pdb")

        compiler = find_d3dcompiler(build_dir)
        if compiler:
            shutil.copy2(compiler, out_dst / "d3dcompiler_47.dll")
            print(f"Included {compiler}")
        else:
            print("d3dcompiler_47.dll was not found; continuing without it")
    else:
        raise ValueError(f"Unsupported platform: {target_platform}")

    if target_platform == "win32":
        copy_one(build_dir / "vulkan-1.dll", out_dst / "vulkan-1.dll")

    # SwiftShader is loaded at runtime and must accompany the EGL/GLES libraries.
    name = swiftshader_library(target_platform)
    copy_one(build_dir / name, out_dst / name)
    copy_one(build_dir / "vk_swiftshader_icd.json", out_dst / "vk_swiftshader_icd.json")
    if target_platform == "darwin":
        fix_macos_install_names(out_dst)


def find_d3dcompiler(build_dir):
    names = ("d3dcompiler_47.dll", "D3DCompiler_47.dll")
    for name in names:
        candidate = build_dir / name
        if candidate.exists():
            return candidate
    return None


def fix_macos_install_names(out_dir):
    if sys.platform != "darwin":
        return

    for name in ("libEGL.dylib", "libGLESv2.dylib", "libvk_swiftshader.dylib"):
        lib = out_dir / name
        if not lib.exists():
            continue
        run(["install_name_tool", "-id", f"@rpath/{name}", str(lib)])

    egl = out_dir / "libEGL.dylib"
    deps = run_output(["otool", "-L", str(egl)])
    for line in deps.splitlines()[1:]:
        dep = line.strip().split(" ", 1)[0]
        if dep.endswith("/libGLESv2.dylib") or dep == "libGLESv2.dylib":
            run(["install_name_tool", "-change", dep, "@rpath/libGLESv2.dylib", str(egl)])


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_build_json(package_root, args, gn_args):
    metadata = {
        "angleRef": args.angle_ref,
        "angleCommit": args.angle_commit,
        "platform": args.platform,
        "arch": args.arch,
        "buildType": "Release",
        "shared": True,
        "generatedAt": datetime.datetime.now(datetime.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z"),
        "gnArgs": gn_args,
    }
    if args.release_manifest:
        manifest = load_json(args.release_manifest)
        metadata.update(
            {
                "channel": manifest["channel"],
                "upstreamCommit": manifest["upstreamCommit"],
                "workflowCommit": manifest["workflowCommit"],
                "releaseTag": manifest["releaseTag"],
                "releaseTitle": manifest["releaseTitle"],
                "releaseDate": manifest["releaseDate"],
                "sourceUrl": manifest["sourceUrl"],
                "chromeVersion": manifest["chromeVersion"],
                "chromiumCommit": manifest["chromiumCommit"],
                "tagCommit": manifest["tagCommit"],
            }
        )
    (package_root / "angle" / "angle-build.json").write_text(
        json.dumps(metadata, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def archive_name(version, target_platform, arch):
    if version.startswith(("angle-stable-", "angle-dev-")):
        extension = "zip" if target_platform == "win32" else "tar.gz"
        return f"{version}-{target_platform}-{arch}.{extension}"
    if target_platform == "win32":
        return f"angle-{version}-{target_platform}-{arch}.zip"
    return f"angle-{version}-{target_platform}-{arch}.tar.gz"


def create_tar_gz(source_dir, archive_path):
    with tarfile.open(archive_path, "w:gz") as archive:
        for path in sorted(source_dir.rglob("*")):
            arcname = path.relative_to(source_dir)
            info = archive.gettarinfo(path, arcname)
            info.mtime = 0
            if path.is_file():
                with path.open("rb") as handle:
                    archive.addfile(info, handle)
            else:
                archive.addfile(info)


def create_zip(source_dir, archive_path):
    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(source_dir.rglob("*")):
            if path.is_dir():
                continue
            archive.write(path, path.relative_to(source_dir))


def create_package(args):
    source_root = Path(args.source_root).resolve()
    build_dir = Path(args.build_dir).resolve()
    artifact_dir = Path(args.artifact_dir).resolve()
    artifact_dir.mkdir(parents=True, exist_ok=True)
    gn_args = load_json(args.gn_args_json)
    version = (
        load_json(args.release_manifest)["upstreamCommit"][:7]
        if args.release_manifest
        else parse_angle_version(source_root, args.angle_ref)
    )

    with tempfile.TemporaryDirectory() as temp:
        package_root = Path(temp) / "package"
        copy_header_dirs(source_root, package_root)
        copy_build_outputs(source_root, build_dir, package_root, args.platform)
        copy_one(source_root / "LICENSE", package_root / "angle" / "LICENSE")
        copy_one(source_root / "third_party" / "SwiftShader" / "LICENSE.txt",
                 package_root / "angle" / "SWIFTSHADER_LICENSE.txt")
        if args.platform == "win32":
            copy_one(source_root / "third_party" / "vulkan-loader" / "src" / "LICENSE.txt",
                     package_root / "angle" / "VULKAN_LOADER_LICENSE.txt")
        write_build_json(package_root, args, gn_args)

        name = archive_name(version, args.platform, args.arch)
        archive_path = artifact_dir / name
        if args.platform == "win32":
            create_zip(package_root, archive_path)
        else:
            create_tar_gz(package_root, archive_path)

    print(f"archive={archive_path}")
    print(f"version={version}")


def extract_archive(archive_path, destination):
    archive_path = Path(archive_path)
    if archive_path.suffix == ".zip":
        with zipfile.ZipFile(archive_path) as archive:
            archive.extractall(destination)
    else:
        with tarfile.open(archive_path) as archive:
            try:
                archive.extractall(destination, filter="data")
            except TypeError:
                archive.extractall(destination)


def required_libraries(target_platform):
    if target_platform == "linux":
        return ("libEGL.so", "libGLESv2.so")
    if target_platform == "darwin":
        return ("libEGL.dylib", "libGLESv2.dylib")
    if target_platform == "win32":
        return ("libEGL.dll", "libGLESv2.dll", "libEGL.lib", "libGLESv2.lib")
    raise ValueError(f"Unsupported platform: {target_platform}")


def validate_layout(extract_root, target_platform):
    angle_root = Path(extract_root) / "angle"
    if not angle_root.is_dir():
        raise FileNotFoundError("Archive does not contain angle/")

    for header_dir in HEADER_DIRS:
        path = angle_root / "include" / header_dir
        if not path.is_dir():
            raise FileNotFoundError(f"Missing header directory: {path}")

    for name in required_libraries(target_platform):
        path = angle_root / "out" / "Release" / name
        if not path.is_file():
            raise FileNotFoundError(f"Missing library: {path}")

    for name in ("LICENSE", "angle-build.json"):
        path = angle_root / name
        if not path.is_file():
            raise FileNotFoundError(f"Missing metadata file: {path}")

    metadata = load_json(angle_root / "angle-build.json")
    for key in (
        "angleRef",
        "angleCommit",
        "platform",
        "arch",
        "buildType",
        "shared",
        "generatedAt",
        "gnArgs",
    ):
        if key not in metadata:
            raise KeyError(f"angle-build.json is missing {key}")

    if has_swiftshader(metadata):
        for relative_path in (
            RELEASE_DIR.relative_to("angle") / swiftshader_library(target_platform),
            RELEASE_DIR.relative_to("angle") / "vk_swiftshader_icd.json",
            Path("SWIFTSHADER_LICENSE.txt"),
        ):
            if not (angle_root / relative_path).is_file():
                raise FileNotFoundError(f"Missing SwiftShader runtime file: {relative_path}")

    if target_platform == "win32" and metadata["gnArgs"].get("angle_shared_libvulkan", False):
        for path in (angle_root / "out" / "Release" / "vulkan-1.dll",
                     angle_root / "VULKAN_LOADER_LICENSE.txt"):
            if not path.is_file():
                raise FileNotFoundError(f"Missing Vulkan loader file: {path}")


def check_dependencies(extract_root, target_platform, source_root=None, arch=None):
    out_dir = Path(extract_root) / RELEASE_DIR
    metadata = load_json(Path(extract_root) / "angle" / "angle-build.json")
    software = has_swiftshader(metadata)
    libraries = [name for name in required_libraries(target_platform) if not name.endswith(".lib")]
    if software:
        libraries.append(swiftshader_library(target_platform))
    if target_platform == "win32" and metadata["gnArgs"].get("angle_shared_libvulkan", False):
        libraries.append("vulkan-1.dll")
    if target_platform == "linux":
        host_machine = platform.machine().lower()
        normalized_host = (
            "arm64" if host_machine in ("arm64", "aarch64")
            else "x64" if host_machine in ("x86_64", "amd64")
            else host_machine
        )
        is_cross = arch is not None and arch != normalized_host
        for name in libraries:
            lib = out_dir / name
            if not is_cross and shutil.which("ldd"):
                output = run_output(["ldd", str(lib)])
            else:
                output = run_output(["readelf", "-d", str(lib)])
            if "not found" in output:
                raise RuntimeError(f"Missing dynamic dependency for {lib}")
    elif target_platform == "darwin":
        for name in libraries:
            run(["otool", "-L", str(out_dir / name)])
    elif target_platform == "win32":
        for name in libraries:
            lib = out_dir / name
            imports = read_pe_imports(lib)
            print(f"{name} imports:")
            for imported in imports:
                print(f"  {imported}")
            if not imports:
                raise RuntimeError(f"Could not read dynamic imports from {lib}")


def read_pe_imports(path):
    data = Path(path).read_bytes()
    if len(data) < 0x40 or data[:2] != b"MZ":
        raise RuntimeError(f"Not a PE executable: {path}")

    pe_offset = struct.unpack_from("<I", data, 0x3C)[0]
    if pe_offset + 24 > len(data) or data[pe_offset : pe_offset + 4] != b"PE\0\0":
        raise RuntimeError(f"Missing PE signature: {path}")

    coff_offset = pe_offset + 4
    section_count = struct.unpack_from("<H", data, coff_offset + 2)[0]
    optional_header_size = struct.unpack_from("<H", data, coff_offset + 16)[0]
    optional_offset = coff_offset + 20
    sections_offset = optional_offset + optional_header_size
    if sections_offset + (section_count * 40) > len(data):
        raise RuntimeError(f"Truncated PE section table: {path}")

    magic = struct.unpack_from("<H", data, optional_offset)[0]
    if magic == 0x10B:
        data_directory_offset = optional_offset + 96
    elif magic == 0x20B:
        data_directory_offset = optional_offset + 112
    else:
        raise RuntimeError(f"Unsupported PE optional header magic 0x{magic:04x}: {path}")

    import_directory_entry = data_directory_offset + 8
    if import_directory_entry + 8 > len(data):
        raise RuntimeError(f"Missing PE import directory: {path}")
    import_rva, import_size = struct.unpack_from("<II", data, import_directory_entry)
    if import_rva == 0 or import_size == 0:
        return []

    sections = []
    for index in range(section_count):
        offset = sections_offset + (index * 40)
        virtual_size, virtual_address, raw_size, raw_pointer = struct.unpack_from(
            "<IIII", data, offset + 8
        )
        sections.append((virtual_address, max(virtual_size, raw_size), raw_pointer, raw_size))

    def rva_to_offset(rva):
        for virtual_address, virtual_size, raw_pointer, raw_size in sections:
            if virtual_address <= rva < virtual_address + virtual_size:
                file_offset = raw_pointer + (rva - virtual_address)
                if file_offset >= raw_pointer + raw_size or file_offset >= len(data):
                    raise RuntimeError(f"PE RVA 0x{rva:x} points outside raw data: {path}")
                return file_offset
        raise RuntimeError(f"Could not map PE RVA 0x{rva:x}: {path}")

    def read_c_string(offset):
        end = data.find(b"\0", offset)
        if end == -1:
            raise RuntimeError(f"Unterminated PE string at 0x{offset:x}: {path}")
        return data[offset:end].decode("ascii", errors="replace")

    imports = []
    descriptor_offset = rva_to_offset(import_rva)
    while True:
        if descriptor_offset + 20 > len(data):
            raise RuntimeError(f"Truncated PE import descriptor: {path}")
        descriptor = struct.unpack_from("<IIIII", data, descriptor_offset)
        if descriptor == (0, 0, 0, 0, 0):
            break
        name_rva = descriptor[3]
        imports.append(read_c_string(rva_to_offset(name_rva)))
        descriptor_offset += 20

    return sorted(set(imports), key=str.lower)


def compile_and_run_smoke(extract_root, target_platform, arch):
    extract_root = Path(extract_root).resolve()
    smoke_cpp = extract_root / "smoke.cpp"
    smoke_cpp.write_text(SMOKE_SOURCE, encoding="utf-8")

    include_dir = extract_root / "angle" / "include"
    lib_dir = extract_root / RELEASE_DIR

    if target_platform == "win32":
        run_windows_smoke(smoke_cpp, include_dir, lib_dir, arch)
        return

    exe = extract_root / "angle-smoke"
    cxx = os.environ.get("CXX", "c++")
    cmd = [
        cxx,
        "-std=c++17",
        "-I",
        str(include_dir),
        str(smoke_cpp),
        "-L",
        str(lib_dir),
        "-lEGL",
        "-lGLESv2",
        "-o",
        str(exe),
    ]
    if target_platform == "linux":
        cmd.insert(-2, "-Wl,-rpath,$ORIGIN/angle/out/Release")
    elif target_platform == "darwin":
        cmd.insert(-2, f"-Wl,-rpath,{lib_dir}")

    run(cmd)

    env = os.environ.copy()
    if target_platform == "linux":
        env["LD_LIBRARY_PATH"] = prepend_env_path(env.get("LD_LIBRARY_PATH"), str(lib_dir))
        if shutil.which("xvfb-run"):
            run(["xvfb-run", "-a", str(exe)], env=env)
        else:
            run([str(exe)], env=env)
    else:
        env["DYLD_LIBRARY_PATH"] = prepend_env_path(env.get("DYLD_LIBRARY_PATH"), str(lib_dir))
        if target_platform == "darwin" and arch in ("x64", "universal"):
            env["ANGLE_SMOKE_ALLOW_NO_DISPLAY"] = "1"
        run([str(exe)], env=env)

    metadata = load_json(extract_root / "angle" / "angle-build.json")
    if has_swiftshader(metadata):
        env["ANGLE_SMOKE_SWIFTSHADER"] = "1"
        env.pop("ANGLE_SMOKE_ALLOW_NO_DISPLAY", None)
        env.pop("DISPLAY", None)
        env.pop("WAYLAND_DISPLAY", None)
        run([str(exe)], env=env)


def prepend_env_path(current, value):
    if not current:
        return value
    return value + os.pathsep + current


def run_windows_smoke(smoke_cpp, include_dir, lib_dir, arch):
    vcvars = find_vcvarsall()
    normalized_host_arch = windows_host_arch()
    if normalized_host_arch != arch:
        raise RuntimeError(
            f"Windows smoke requires a native {arch} runner, got {normalized_host_arch}"
        )
    vc_arch = arch
    exe = smoke_cpp.parent / "angle-smoke.exe"

    batch = smoke_cpp.parent / "angle-smoke.bat"
    batch_lines = [
        "@echo on",
        f'call "{vcvars}" {vc_arch}',
        "if errorlevel 1 exit /b %errorlevel%",
        (
            f'cl /nologo /EHsc /I "{include_dir}" "{smoke_cpp}" '
            f'/link /LIBPATH:"{lib_dir}" libEGL.lib libGLESv2.lib /OUT:"{exe}"'
        ),
        "if errorlevel 1 exit /b %errorlevel%",
    ]

    batch_lines.extend([
        f'set "PATH={lib_dir};%PATH%"',
        f'"{exe}"',
        "if errorlevel 1 exit /b %errorlevel%",
    ])
    if has_swiftshader(load_json(lib_dir.parent.parent / "angle-build.json")):
        batch_lines.extend([
            'set "ANGLE_SMOKE_SWIFTSHADER=1"',
            f'"{exe}"',
            "if errorlevel 1 exit /b %errorlevel%",
        ])
    batch.write_text("\r\n".join(batch_lines) + "\r\n", encoding="utf-8")
    run(["cmd", "/d", "/c", str(batch)])


def windows_host_arch():
    for name in ("RUNNER_ARCH", "PROCESSOR_ARCHITEW6432", "PROCESSOR_ARCHITECTURE"):
        value = os.environ.get(name, "").upper()
        if value in ("ARM64", "AARCH64"):
            return "arm64"
        if value in ("X64", "AMD64", "X86_64"):
            return "x64"
    return "unknown"


def find_vcvarsall():
    program_files_x86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    vswhere = Path(program_files_x86) / "Microsoft Visual Studio" / "Installer" / "vswhere.exe"
    if not vswhere.exists():
        raise FileNotFoundError(f"vswhere.exe not found: {vswhere}")
    output = subprocess.check_output(
        [
            str(vswhere),
            "-latest",
            "-products",
            "*",
            "-property",
            "installationPath",
        ],
        text=True,
    ).strip()
    if not output:
        raise FileNotFoundError("Visual Studio with C++ tools was not found")
    vcvars = Path(output) / "VC" / "Auxiliary" / "Build" / "vcvarsall.bat"
    if not vcvars.exists():
        raise FileNotFoundError(f"vcvarsall.bat not found: {vcvars}")
    return vcvars


def verify_archive(args):
    with tempfile.TemporaryDirectory() as temp:
        extract_archive(args.archive, temp)
        validate_layout(temp, args.platform)
        check_dependencies(temp, args.platform, args.source_root, args.arch)
        if not args.skip_smoke:
            compile_and_run_smoke(temp, args.platform, args.arch)


def smoke_archive(args):
    with tempfile.TemporaryDirectory() as temp:
        extract_archive(args.archive, temp)
        compile_and_run_smoke(temp, args.platform, args.arch)


def list_outputs(args):
    build_dir = Path(args.build_dir)
    for path in sorted(build_dir.iterdir()):
        if path.is_file() and is_interesting_output(path.name):
            size = path.stat().st_size
            print(f"{size:12d} {path.name}")


def is_interesting_output(name):
    suffixes = (
        ".dll",
        ".dylib",
        ".lib",
        ".pdb",
        ".so",
        ".a",
        ".json",
        ".TOC",
    )
    return name.startswith(("libEGL", "libGLESv2", "d3dcompiler")) or name.endswith(suffixes)


def create_universal(args):
    artifact_dir = Path(args.artifact_dir).resolve()
    artifact_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as temp:
        temp = Path(temp)
        x64_root = temp / "x64"
        arm64_root = temp / "arm64"
        stage_root = temp / "stage"
        extract_archive(args.x64_archive, x64_root)
        extract_archive(args.arm64_archive, arm64_root)
        shutil.copytree(x64_root / "angle", stage_root / "angle")

        out_dir = stage_root / RELEASE_DIR
        x64_meta = load_json(x64_root / "angle" / "angle-build.json")
        arm64_meta = load_json(arm64_root / "angle" / "angle-build.json")
        if has_swiftshader(x64_meta) != has_swiftshader(arm64_meta):
            raise RuntimeError("macOS slices disagree on SwiftShader support")
        libraries = list(required_libraries("darwin"))
        if has_swiftshader(x64_meta):
            libraries.append(swiftshader_library("darwin"))
        for name in libraries:
            run(
                [
                    "lipo",
                    "-create",
                    str(x64_root / RELEASE_DIR / name),
                    str(arm64_root / RELEASE_DIR / name),
                    "-output",
                    str(out_dir / name),
                ]
            )
            run(["lipo", "-info", str(out_dir / name)])

        fix_macos_install_names(out_dir)
        metadata = {
            "angleRef": x64_meta.get("angleRef", arm64_meta.get("angleRef")),
            "angleCommit": x64_meta.get("angleCommit", arm64_meta.get("angleCommit")),
            "platform": "darwin",
            "arch": "universal",
            "buildType": "Release",
            "shared": True,
            "generatedAt": datetime.datetime.now(datetime.timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z"),
            "gnArgs": {
                "x64": x64_meta.get("gnArgs", {}),
                "arm64": arm64_meta.get("gnArgs", {}),
            },
            "slices": {
                "x64": x64_meta,
                "arm64": arm64_meta,
            },
        }
        for key in (
            "channel", "upstreamCommit", "workflowCommit", "releaseTag",
            "releaseTitle", "releaseDate", "sourceUrl", "chromeVersion",
            "chromiumCommit", "tagCommit",
        ):
            if key in x64_meta:
                if x64_meta.get(key) != arm64_meta.get(key):
                    raise RuntimeError(f"macOS slices disagree on {key}")
                metadata[key] = x64_meta[key]
        (stage_root / "angle" / "angle-build.json").write_text(
            json.dumps(metadata, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )

        version = (
            metadata["upstreamCommit"][:7]
            if metadata.get("upstreamCommit")
            else archive_version_from_name(args.x64_archive)
        )
        archive_path = artifact_dir / archive_name(version, "darwin", "universal")
        create_tar_gz(stage_root, archive_path)

    print(f"archive={archive_path}")


def archive_version_from_name(path):
    match = re.search(r"angle-(.+?)-darwin-x64\.tar\.gz$", str(path))
    if match:
        return match.group(1)
    return "unknown"


def release_notes(args):
    artifact_root = Path(args.artifact_root)
    archives = sorted(
        path.name
        for path in artifact_root.rglob("*")
        if path.suffix == ".zip" or path.name.endswith(".tar.gz")
    )
    lines = [
        "ANGLE prebuilt shared-library archives.",
        "",
        "Assets:",
    ]
    lines.extend(f"- {name}" for name in archives)
    lines.extend(
        [
            "",
            "Each archive contains angle/include, angle/out/Release, LICENSE, and angle-build.json.",
        ]
    )
    Path(args.output).write_text("\n".join(lines) + "\n", encoding="utf-8")


def validate_release_assets(args):
    artifact_root = Path(args.artifact_root)
    release_manifest_path = getattr(args, "release_manifest", None)
    archives = sorted(
        path
        for path in artifact_root.rglob("*")
        if path.is_file() and (path.suffix == ".zip" or path.name.endswith(".tar.gz"))
    )
    if len(archives) != len(EXPECTED_RELEASE_ARCHIVES):
        raise RuntimeError(
            f"Expected {len(EXPECTED_RELEASE_ARCHIVES)} release archives, found {len(archives)}"
        )

    seen = {}
    versions = set()
    commits = set()
    manifests = []
    for archive in archives:
        version, suffix = parse_release_asset_name(archive.name)
        if suffix in seen:
            raise RuntimeError(f"Duplicate release archive target {suffix}: {seen[suffix]} and {archive}")
        seen[suffix] = archive
        versions.add(version)

        platform, arch = EXPECTED_RELEASE_ARCHIVES[suffix]
        with tempfile.TemporaryDirectory() as temp:
            extract_archive(archive, temp)
            validate_layout(temp, platform)
            metadata = load_json(Path(temp) / "angle" / "angle-build.json")
            if metadata.get("platform") != platform:
                raise RuntimeError(f"{archive.name} metadata platform is {metadata.get('platform')}")
            if metadata.get("arch") != arch:
                raise RuntimeError(f"{archive.name} metadata arch is {metadata.get('arch')}")
            commit = metadata.get("angleCommit")
            if not commit:
                raise RuntimeError(f"{archive.name} metadata is missing angleCommit")
            commits.add(commit)
            if release_manifest_path:
                expected = load_json(release_manifest_path)
                manifests.append(metadata)
                for key in (
                    "channel", "upstreamCommit", "workflowCommit", "releaseTag",
                    "releaseTitle", "releaseDate", "chromeVersion", "chromiumCommit",
                    "sourceUrl", "tagCommit",
                ):
                    if metadata.get(key) != expected.get(key):
                        raise RuntimeError(
                            f"{archive.name} metadata {key} differs from release manifest"
                        )

    missing = sorted(set(EXPECTED_RELEASE_ARCHIVES) - set(seen))
    extra = sorted(set(seen) - set(EXPECTED_RELEASE_ARCHIVES))
    if missing or extra:
        raise RuntimeError(f"Release archive set mismatch; missing={missing}, extra={extra}")
    if len(versions) != 1:
        raise RuntimeError(f"Release archives contain multiple versions: {sorted(versions)}")
    if release_manifest_path:
        release_manifest = load_json(release_manifest_path)
        expected_archive_version = release_manifest.get("upstreamCommit", "")[:7]
        if versions != {expected_archive_version}:
            raise RuntimeError(
                f"Release archive names do not match upstream SHA {expected_archive_version}"
            )
    if len(commits) != 1:
        raise RuntimeError(f"Release archives contain multiple ANGLE commits: {sorted(commits)}")
    commit = next(iter(commits))
    if args.expected_commit and commit != args.expected_commit:
        raise RuntimeError(f"Release archives were built from {commit}, expected {args.expected_commit}")
    if args.github_output:
        with Path(args.github_output).open("a", encoding="utf-8") as output:
            output.write(f"angle_commit={commit}\n")
    if release_manifest_path and len(manifests) != len(EXPECTED_RELEASE_ARCHIVES):
        raise RuntimeError("Not all archives contain channel release metadata")

    print(f"release-assets ok: version={next(iter(versions))} commit={commit}")


def parse_release_asset_name(name):
    if not name.startswith("angle-"):
        raise RuntimeError(f"Unexpected release archive name: {name}")
    for suffix in EXPECTED_RELEASE_ARCHIVES:
        full_suffix = f"-{suffix}"
        if name.endswith(full_suffix):
            if name.startswith(("angle-stable-", "angle-dev-")):
                version = name[: -len(full_suffix)]
                return version, suffix
            version = name[len("angle-") : -len(full_suffix)]
            if not version:
                raise RuntimeError(f"Missing version in release archive name: {name}")
            return version, suffix
    raise RuntimeError(f"Unexpected release archive name: {name}")


def prepare_windows_swiftshader(args):
    path = Path(args.source_root) / "src/common/vulkan/BUILD.gn"
    text = path.read_text(encoding="utf-8")
    # Node loads DLLs through extended-length paths (\\\\?\\). These paths do
    # not normalize '.' components, so the ICD basename must stand alone.
    pattern = r'(if \(is_win\) \{\s*\n\s*_sws_icd = ")([^"\n]*)(")'
    matches = list(re.finditer(pattern, text))
    if len(matches) != 1:
        raise RuntimeError("Unexpected Windows SwiftShader ICD definition; refusing unsafe patch")
    match = matches[0]
    basename = "$swiftshader_icd_file_name"
    if match.group(2) == basename:
        print("Windows SwiftShader ICD path is already compatible")
        return
    expected = "." + "\\" * 4 + basename
    if match.group(2) != expected:
        raise RuntimeError("Unexpected Windows SwiftShader ICD path; refusing unsafe patch")
    patched = text[:match.start(2)] + basename + text[match.end(2):]
    path.write_text(patched, encoding="utf-8")
    print("Patched Windows SwiftShader ICD path for extended-length DLL paths")


def test_windows_swiftshader_patch(test_root):
    path = test_root / "src/common/vulkan/BUILD.gn"
    path.parent.mkdir(parents=True)
    basename = "$swiftshader_icd_file_name"
    windows_path = "." + "\\" * 4 + basename
    original = (
        f'  _sws_icd = "./{basename}"\n'
        '  if (is_win) {\n'
        f'    _sws_icd = "{windows_path}"\n'
        '  } else if (is_fuchsia) {\n'
        f'    _sws_icd = "/pkg/{basename}"\n'
        '  }\n'
    )
    args = argparse.Namespace(source_root=str(test_root))
    path.write_text(original, encoding="utf-8")
    prepare_windows_swiftshader(args)
    expected = original.replace(windows_path, basename)
    if path.read_text(encoding="utf-8") != expected:
        raise AssertionError("SwiftShader patch changed non-Windows definitions")
    prepare_windows_swiftshader(args)
    if path.read_text(encoding="utf-8") != expected:
        raise AssertionError("SwiftShader patch is not idempotent")
    for invalid in ("", original * 2, original.replace(windows_path, "unknown.json")):
        path.write_text(invalid, encoding="utf-8")
        try:
            prepare_windows_swiftshader(args)
        except RuntimeError:
            pass
        else:
            raise AssertionError("SwiftShader patch accepted an unexpected source layout")
        if path.read_text(encoding="utf-8") != invalid:
            raise AssertionError("Rejected SwiftShader patch modified the source")


def self_test(args):
    with tempfile.TemporaryDirectory() as temp:
        test_swiftshader_named_mmap(Path(temp) / "swiftshader-named-mmap")
        test_windows_sdk_layout(Path(temp) / "windows-sdk-layout")
        test_windows_sdk_installer_resolution()
        test_exact_windows_toolchain(Path(temp) / "windows-toolchain")
        test_windows_swiftshader_patch(Path(temp) / "windows-swiftshader")
        pe_path = Path(temp) / "minimal-arm64.dll"
        pe_path.write_bytes(create_minimal_pe(import_name="KERNEL32.dll"))
        imports = read_pe_imports(pe_path)
        if imports != ["KERNEL32.dll"]:
            raise AssertionError(f"Unexpected PE imports: {imports!r}")
        test_swiftshader_packaging(Path(temp) / "swiftshader")
        artifact_root = Path(temp) / "release-assets"
        create_minimal_release_archives(artifact_root)
        github_output = Path(temp) / "github-output"
        validate_release_assets(
            argparse.Namespace(
                artifact_root=str(artifact_root),
                expected_commit="0123456789abcdef0123456789abcdef01234567",
                github_output=str(github_output),
            )
        )
        if github_output.read_text(encoding="utf-8") != (
            "angle_commit=0123456789abcdef0123456789abcdef01234567\n"
        ):
            raise AssertionError("Release asset commit output is incorrect")
        print("self-test ok")


def test_swiftshader_named_mmap(test_root):
    path = test_root / "third_party/SwiftShader/src/Reactor/BUILD.gn"
    path.parent.mkdir(parents=True)
    original = "# upstream fixture\n" + SWIFTSHADER_REACTOR_CONFIG + "\n"
    path.write_text(original, encoding="utf-8")
    memory_path = path.with_name("ExecutableMemory.cpp")
    memory = "\n".join(SWIFTSHADER_MEMORY_REPLACEMENTS) + "\n"
    memory_path.write_text(memory, encoding="utf-8")
    args = argparse.Namespace(source_root=str(test_root))
    multiline = '''config("swiftshader_reactor_base_private_config") {
  defines = [
    "REACTOR_ANONYMOUS_MMAP_NAME=swiftshader_jit",
  ]
}'''
    for variant in (SWIFTSHADER_REACTOR_CONFIG, multiline,
                    multiline.replace("  ", "\t").replace("config(", "config( ")):
        source = "# preserve before\n" + variant + "\n# preserve after\n"
        path.write_text(source, encoding="utf-8")
        memory_path.write_text(memory, encoding="utf-8")
        prepare_swiftshader(args)
        expected = source.replace(variant, SWIFTSHADER_REACTOR_CONFIG_PATCHED)
        if path.read_text(encoding="utf-8") != expected:
            raise AssertionError("Reactor formatting patch changed unrelated source")
        prepare_swiftshader(args)
        if path.read_text(encoding="utf-8") != expected:
            raise AssertionError("Formatted Reactor patch is not idempotent")
    path.write_text(original, encoding="utf-8")
    memory_path.write_text(memory, encoding="utf-8")
    prepare_swiftshader(args)
    patched = path.read_text(encoding="utf-8")
    if patched != original.replace(SWIFTSHADER_REACTOR_CONFIG, SWIFTSHADER_REACTOR_CONFIG_PATCHED):
        raise AssertionError("SwiftShader configuration patch changed unrelated source")
    prepare_swiftshader(args)
    if path.read_text(encoding="utf-8") != patched:
        raise AssertionError("SwiftShader patch is not idempotent")
    expected_memory = memory
    for before, after in SWIFTSHADER_MEMORY_REPLACEMENTS.items():
        expected_memory = expected_memory.replace(before, after)
    if memory_path.read_text(encoding="utf-8") != expected_memory:
        raise AssertionError("SwiftShader must allocate and release anonymous mmap pages")
    for unexpected in (original + original, original + multiline,
                       original.replace("defines =", "defines +="),
                       multiline.replace('"REACTOR_ANONYMOUS_MMAP_NAME=swiftshader_jit",',
                                         '"REACTOR_ANONYMOUS_MMAP_NAME=swiftshader_jit", "OTHER",')):
        path.write_text(unexpected, encoding="utf-8")
        try:
            prepare_swiftshader(args)
        except RuntimeError:
            pass
        else:
            raise AssertionError("Unexpected SwiftShader source was accepted")
        if path.read_text(encoding="utf-8") != unexpected:
            raise AssertionError("Failed patch modified SwiftShader source")
    path.write_text(original, encoding="utf-8")
    memory_path.write_text("// upstream allocation changed\n", encoding="utf-8")
    try:
        prepare_swiftshader(args)
    except RuntimeError:
        pass
    else:
        raise AssertionError("Unknown JIT allocator was accepted")
    if path.read_text(encoding="utf-8") != original:
        raise AssertionError("Allocator validation must precede GN modification")
    for platform_name in PLATFORM_GN_ARGS:
        for arch in ("x64", "arm64"):
            output = test_root / f"{platform_name}-{arch}.gn"
            metadata = output.with_suffix(".json")
            write_gn_args(argparse.Namespace(platform=platform_name, arch=arch, output=str(output),
                                           json_output=str(metadata),
                                           clang_version=""))
            if 'swiftshader_use_named_mmap = false' not in output.read_text(encoding="utf-8"):
                raise AssertionError("Prebuilt must disable named JIT mappings")
            loaded = load_json(metadata)
            if loaded["swiftshader_use_named_mmap"] is not False:
                raise AssertionError("JIT mapping policy missing from archive metadata")
            if platform_name == "linux" and arch == "arm64":
                if "clang_base_path" in loaded or "use_sysroot" in loaded:
                    raise AssertionError("linux-arm64 must default to Chromium bundled clang and sysroot")


def test_swiftshader_packaging(test_root):
    for platform in PLATFORM_GN_ARGS:
        build_dir = test_root / platform / "build"
        build_dir.mkdir(parents=True)
        runtime_files = (swiftshader_library(platform), "vk_swiftshader_icd.json")
        if platform == "win32":
            runtime_files += ("vulkan-1.dll",)
        for name in (*required_libraries(platform), *runtime_files):
            (build_dir / name).write_text("test\n", encoding="utf-8")
        package_root = test_root / platform / "package"
        copy_build_outputs(test_root, build_dir, package_root, platform)
        for name in runtime_files:
            if (package_root / RELEASE_DIR / name).read_text() != "test\n":
                raise AssertionError(f"SwiftShader runtime was not packaged: {name}")
        # Missing runtime files must fail packaging instead of producing a broken archive.
        for name in runtime_files:
            (build_dir / name).unlink()
            try:
                copy_build_outputs(test_root, build_dir, package_root, platform)
            except FileNotFoundError:
                pass
            else:
                raise AssertionError(f"Packaging accepted a missing runtime: {name}")
            (build_dir / name).write_text("test\n", encoding="utf-8")

    if has_swiftshader({"arch": "universal", "gnArgs": {}}):
        raise AssertionError("Legacy universal archive falsely requires SwiftShader")


def create_test_windows_sdk(sdk_root, sdk_version, arch):
    for path in required_windows_sdk_files(sdk_root, sdk_version, arch):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"test\n")


def test_windows_sdk_layout(test_root):
    sdk_version = "10.0.28000.0"
    if len(missing_windows_sdk_files(test_root, sdk_version, "x64")) != 7:
        raise AssertionError("Unexpected empty Windows SDK layout result")
    create_test_windows_sdk(test_root, sdk_version, "x64")
    if missing_windows_sdk_files(test_root, sdk_version, "x64"):
        raise AssertionError("Complete Windows x64 SDK layout was rejected")
    if sdk_version not in installed_windows_sdks(test_root, arch="x64"):
        raise AssertionError("Complete Windows x64 SDK was not discovered")
    if sdk_version in installed_windows_sdks(test_root, arch="arm64"):
        raise AssertionError("Incomplete Windows arm64 SDK was accepted")
    create_test_windows_sdk(test_root, sdk_version, "arm64")
    if sdk_version not in installed_windows_sdks(test_root, arch="arm64"):
        raise AssertionError("Complete Windows arm64 SDK was not discovered")


def test_windows_sdk_installer_resolution():
    downloads = """
| **Windows SDK for Windows 11 (10.0.29000.1234)** | [Installer](https://go.microsoft.com/fwlink/?linkid=1234) |
| **Windows SDK for Windows 11 (10.0.29000.2345)** | [Installer](//go.microsoft.com/fwlink/?linkid=2345) |
| **Windows SDK for Windows 11 (10.0.28000.9999)** | [Installer](https://go.microsoft.com/fwlink/?linkid=9999) |
"""
    release, url = resolve_windows_sdk_installer("10.0.29000.0", downloads)
    if release != "10.0.29000.2345":
        raise AssertionError(f"Unexpected Windows SDK servicing release: {release}")
    if url != "https://go.microsoft.com/fwlink/?linkid=2345":
        raise AssertionError(f"Unexpected Windows SDK installer URL: {url}")
    try:
        resolve_windows_sdk_installer("10.0.30000.0", downloads)
    except RuntimeError:
        pass
    else:
        raise AssertionError("Missing Windows SDK family did not fail")


def test_exact_windows_toolchain(test_root):
    source_root = test_root / "source"
    sdk_root = test_root / "sdk"
    setup_toolchain = source_root / "build" / "toolchain" / "win" / "setup_toolchain.py"
    vs_toolchain = source_root / "build" / "vs_toolchain.py"
    win_config = source_root / "build" / "config" / "win" / "BUILD.gn"
    setup_toolchain.parent.mkdir(parents=True)
    win_config.parent.mkdir(parents=True)
    requested_version = "10.0.29000.0"
    setup_toolchain.write_text(
        f"SDK_VERSION = '{requested_version}'\n", encoding="utf-8"
    )
    vs_toolchain.write_text(
        f"SDK_VERSION = '{requested_version}'\n\n"
        "def _CopyDebugger(target_dir, target_cpu):\n"
        "    \"\"\"Copy debugger files when the SDK provides them.\"\"\"\n"
        "    win_sdk_dir = SetEnvironmentAndGetSDKDir()\n"
        "    if not win_sdk_dir:\n"
        "        return\n"
        "    copy_debugger(win_sdk_dir, target_dir, target_cpu)\n",
        encoding="utf-8",
    )
    win_config.write_text(
        'defines = [\n  "NTDDI_VERSION=NTDDI_WIN11_XY",\n]\n', encoding="utf-8"
    )

    old_version = "10.0.28000.0"
    create_test_windows_sdk(sdk_root, old_version, "arm64")
    (sdk_root / "Include" / old_version / "shared" / "sdkddkver.h").write_text(
        "#define NTDDI_WIN11_BR 0x0A000012\n",
        encoding="utf-8",
    )

    args = argparse.Namespace(
        source_root=str(source_root), sdk_root=str(sdk_root), arch="arm64"
    )
    try:
        prepare_windows_toolchain(args)
    except RuntimeError:
        pass
    else:
        raise AssertionError("A different installed Windows SDK was accepted")

    create_test_windows_sdk(sdk_root, requested_version, "arm64")
    (sdk_root / "Include" / requested_version / "shared" / "sdkddkver.h").write_text(
        "#define NTDDI_WIN11_XY 0x0A000014\n",
        encoding="utf-8",
    )
    prepare_windows_toolchain(args)
    if read_chromium_sdk_version(setup_toolchain) != requested_version:
        raise AssertionError("setup_toolchain.py SDK version was modified")
    if read_chromium_sdk_version(vs_toolchain) != requested_version:
        raise AssertionError("vs_toolchain.py SDK version was modified")
    if "NTDDI_VERSION=NTDDI_WIN11_XY" not in win_config.read_text(encoding="utf-8"):
        raise AssertionError("Upstream Windows NTDDI macro was modified")
    if WINDOWS_DEBUGGER_PATCH_MARKER not in vs_toolchain.read_text(encoding="utf-8"):
        raise AssertionError("Windows debugger compatibility patch was not applied")

    debugger_root = test_root / "debuggers"
    (debugger_root / "Debuggers" / "arm64").mkdir(parents=True)
    (debugger_root / "Debuggers" / "arm64" / "dbghelp.dll").write_bytes(b"test\n")
    copied_debuggers = []
    namespace = {
        "SetEnvironmentAndGetSDKDir": lambda: str(debugger_root),
        "copy_debugger": lambda *values: copied_debuggers.append(values),
    }
    exec(vs_toolchain.read_text(encoding="utf-8"), namespace)
    namespace["_CopyDebugger"]("output", "x64")
    if copied_debuggers:
        raise AssertionError("Missing x64 debugger tools were not skipped")
    namespace["_CopyDebugger"]("output", "arm64")
    if len(copied_debuggers) != 1 or copied_debuggers[0][2] != "arm64":
        raise AssertionError("Available arm64 debugger tools were skipped")

    legacy_source_root = test_root / "legacy-debugger-indent"
    legacy_toolchain = legacy_source_root / "build" / "vs_toolchain.py"
    legacy_toolchain.parent.mkdir(parents=True)
    legacy_toolchain.write_text(
        "def _CopyDebugger(target_dir, target_cpu):\n"
        "  win_sdk_dir = SetEnvironmentAndGetSDKDir()\n"
        "  if not win_sdk_dir:\n"
        "    return\n"
        "  copy_debugger(win_sdk_dir, target_dir, target_cpu)\n",
        encoding="utf-8",
    )
    if not make_windows_debugger_tools_optional(legacy_source_root):
        raise AssertionError("Two-space Chromium debugger function was not adapted")
    ast.parse(legacy_toolchain.read_text(encoding="utf-8"))

    first_result = vs_toolchain.read_text(encoding="utf-8")
    prepare_windows_toolchain(args)
    if vs_toolchain.read_text(encoding="utf-8") != first_result:
        raise AssertionError("Windows toolchain preparation is not idempotent")


def create_minimal_release_archives(artifact_root):
    version = "main-1"
    commit = "0123456789abcdef0123456789abcdef01234567"
    artifact_root.mkdir(parents=True, exist_ok=True)
    for suffix, (platform, arch) in EXPECTED_RELEASE_ARCHIVES.items():
        with tempfile.TemporaryDirectory() as temp:
            package_root = Path(temp) / "package"
            angle_root = package_root / "angle"
            for header_dir in HEADER_DIRS:
                header_path = angle_root / "include" / header_dir
                header_path.mkdir(parents=True, exist_ok=True)
                (header_path / "placeholder.h").write_text("/* test */\n", encoding="utf-8")
            out_dir = package_root / RELEASE_DIR
            out_dir.mkdir(parents=True, exist_ok=True)
            for name in required_libraries(platform):
                (out_dir / name).write_text("test\n", encoding="utf-8")
            for name in (swiftshader_library(platform), "vk_swiftshader_icd.json"):
                (out_dir / name).write_text("test\n", encoding="utf-8")
            if platform == "win32":
                (out_dir / "vulkan-1.dll").write_text("test\n", encoding="utf-8")
                (angle_root / "VULKAN_LOADER_LICENSE.txt").write_text("test\n", encoding="utf-8")
            (angle_root / "SWIFTSHADER_LICENSE.txt").write_text("test\n", encoding="utf-8")
            (angle_root / "LICENSE").write_text("test\n", encoding="utf-8")
            (angle_root / "angle-build.json").write_text(
                json.dumps(
                    {
                        "angleRef": "main",
                        "angleCommit": commit,
                        "platform": platform,
                        "arch": arch,
                        "buildType": "Release",
                        "shared": True,
                        "generatedAt": "2026-01-01T00:00:00Z",
                        "gnArgs": (
                            {cpu: {"angle_enable_swiftshader": True} for cpu in ("x64", "arm64")}
                            if arch == "universal" else {
                                "angle_enable_swiftshader": True,
                                "angle_shared_libvulkan": platform == "win32",
                            }
                        ),
                    },
                    indent=2,
                    sort_keys=True,
                )
                + "\n",
                encoding="utf-8",
            )
            archive = artifact_root / f"angle-{version}-{suffix}"
            if archive.suffix == ".zip":
                create_zip(package_root, archive)
            else:
                create_tar_gz(package_root, archive)


def create_minimal_pe(import_name):
    data = bytearray(0x400)
    data[0:2] = b"MZ"
    struct.pack_into("<I", data, 0x3C, 0x80)

    pe_offset = 0x80
    data[pe_offset : pe_offset + 4] = b"PE\0\0"
    coff_offset = pe_offset + 4
    optional_offset = coff_offset + 20
    optional_size = 0xF0
    section_offset = optional_offset + optional_size

    struct.pack_into("<HHIIIHH", data, coff_offset, 0xAA64, 1, 0, 0, 0, optional_size, 0x2022)
    struct.pack_into("<H", data, optional_offset, 0x20B)
    data_directory_offset = optional_offset + 112
    struct.pack_into("<II", data, data_directory_offset + 8, 0x200, 40)

    data[section_offset : section_offset + 8] = b".rdata\0\0"
    struct.pack_into("<IIII", data, section_offset + 8, 0x200, 0x200, 0x200, 0x200)

    struct.pack_into("<IIIII", data, 0x200, 0, 0, 0, 0x250, 0)
    data[0x250 : 0x250 + len(import_name) + 1] = import_name.encode("ascii") + b"\0"
    return bytes(data)


def main():
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)

    gn = subparsers.add_parser("gn-args")
    gn.add_argument("--platform", choices=sorted(PLATFORM_GN_ARGS), required=True)
    gn.add_argument("--arch", choices=("x64", "arm64"), required=True)
    gn.add_argument("--output", required=True)
    gn.add_argument("--json-output")
    gn.add_argument("--clang-version", default="")
    gn.add_argument("--cc-wrapper", default="")
    gn.set_defaults(func=write_gn_args)

    swiftshader = subparsers.add_parser("prepare-swiftshader")
    swiftshader.add_argument("--source-root", required=True)
    swiftshader.set_defaults(func=prepare_swiftshader)

    windows_toolchain = subparsers.add_parser("prepare-windows-toolchain")
    windows_toolchain.add_argument("--source-root", required=True)
    windows_toolchain.add_argument("--sdk-root")
    windows_toolchain.add_argument("--arch", choices=("x64", "arm64"), required=True)
    windows_toolchain.set_defaults(func=prepare_windows_toolchain)

    windows_swiftshader = subparsers.add_parser("prepare-windows-swiftshader")
    windows_swiftshader.add_argument("--source-root", required=True)
    windows_swiftshader.set_defaults(func=prepare_windows_swiftshader)

    windows_sdk = subparsers.add_parser("install-windows-sdk")
    windows_sdk.add_argument("--source-root", required=True)
    windows_sdk.add_argument("--arch", choices=("x64", "arm64"), required=True)
    windows_sdk.add_argument("--sdk-root")
    windows_sdk.add_argument("--download-dir", required=True)
    windows_sdk.set_defaults(func=install_windows_sdk)

    package = subparsers.add_parser("package")
    package.add_argument("--source-root", required=True)
    package.add_argument("--build-dir", required=True)
    package.add_argument("--artifact-dir", required=True)
    package.add_argument("--platform", choices=sorted(PLATFORM_GN_ARGS), required=True)
    package.add_argument("--arch", choices=("x64", "arm64"), required=True)
    package.add_argument("--angle-ref", required=True)
    package.add_argument("--angle-commit", required=True)
    package.add_argument("--gn-args-json", required=True)
    package.add_argument("--release-manifest")
    package.set_defaults(func=create_package)

    verify = subparsers.add_parser("verify")
    verify.add_argument("--archive", required=True)
    verify.add_argument("--platform", choices=sorted(PLATFORM_GN_ARGS), required=True)
    verify.add_argument("--arch", choices=("x64", "arm64", "universal"), required=True)
    verify.add_argument("--source-root")
    verify.add_argument("--skip-smoke", action="store_true")
    verify.set_defaults(func=verify_archive)

    smoke = subparsers.add_parser("smoke")
    smoke.add_argument("--archive", required=True)
    smoke.add_argument("--platform", choices=sorted(PLATFORM_GN_ARGS), required=True)
    smoke.add_argument("--arch", choices=("x64", "arm64", "universal"), required=True)
    smoke.set_defaults(func=smoke_archive)

    outputs = subparsers.add_parser("list-outputs")
    outputs.add_argument("--build-dir", required=True)
    outputs.set_defaults(func=list_outputs)

    universal = subparsers.add_parser("universal")
    universal.add_argument("--x64-archive", required=True)
    universal.add_argument("--arm64-archive", required=True)
    universal.add_argument("--artifact-dir", required=True)
    universal.set_defaults(func=create_universal)

    notes = subparsers.add_parser("release-notes")
    notes.add_argument("--artifact-root", required=True)
    notes.add_argument("--output", required=True)
    notes.set_defaults(func=release_notes)

    release_assets = subparsers.add_parser("validate-release-assets")
    release_assets.add_argument("--artifact-root", required=True)
    release_assets.add_argument("--expected-commit")
    release_assets.add_argument("--release-manifest")
    release_assets.add_argument("--github-output")
    release_assets.set_defaults(func=validate_release_assets)

    tests = subparsers.add_parser("self-test")
    tests.set_defaults(func=self_test)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
