#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Blender Authors
#
# SPDX-License-Identifier: GPL-2.0-or-later
#
# GitHub Actions driver script for building Blender 5.3.0 Android (Turnip + MCP).
# Keeping build logic in-repo lets CI steps evolve via normal commits without
# modifying .github/workflows/.

set -euo pipefail

CMD="${1:-}"
ANDROID_NDK_VERSION="${ANDROID_NDK_VERSION:-30.0.16248370}"
ANDROID_API="${ANDROID_API:-29}"
ANDROID_ABI="${ANDROID_ABI:-arm64-v8a}"
MESA_TAG="${MESA_TAG:-mesa-26.2.8}"
ADRENOTOOLS_REV="${ADRENOTOOLS_REV:-8fae8ce254dfc1344527e05301e43f37dea2df80}"
OIDN_VERSION="${OIDN_VERSION:-2.5.0}"
RUNNER_TEMP="${RUNNER_TEMP:-/tmp/blender_android_ci}"
mkdir -p "$RUNNER_TEMP"

case "$CMD" in
  cleanup)
    df -h
    sudo rm -rf \
      /usr/share/dotnet \
      /opt/ghc \
      /usr/local/lib/android \
      /usr/local/.ghcup \
      /opt/hostedtoolcache/CodeQL \
      /usr/share/swift \
      /usr/local/share/boost \
      /usr/local/share/chromium \
      /usr/local/share/powershell \
      /usr/local/aws-cli \
      /usr/local/aws-sam-cli \
      /usr/local/julia* || true
    sudo docker system prune -af || true
    sudo apt-get clean || true
    df -h
    ;;

  deps)
    sudo apt-get update
    sudo apt-get install -y --no-install-recommends \
      build-essential gcc-14 g++-14 cmake ninja-build ccache \
      patchelf bison flex git-lfs zip unzip curl python3 python3-pip \
      libx11-dev libxkbcommon-dev libxi-dev libxrandr-dev \
      libxcursor-dev libxinerama-dev libxxf86vm-dev libgl-dev libegl-dev \
      libvulkan-dev pkg-config
    ;;

  sdk)
    ANDROID_HOME="$HOME/android-sdk"
    mkdir -p "$ANDROID_HOME/cmdline-tools"
    curl -fsSL -o /tmp/cmdline-tools.zip \
      "https://dl.google.com/android/repository/commandlinetools-linux-11076708_latest.zip"
    unzip -q /tmp/cmdline-tools.zip -d "$ANDROID_HOME/cmdline-tools"
    mv "$ANDROID_HOME/cmdline-tools/cmdline-tools" "$ANDROID_HOME/cmdline-tools/latest"
    rm -f /tmp/cmdline-tools.zip
    yes | "$ANDROID_HOME/cmdline-tools/latest/bin/sdkmanager" --sdk_root="$ANDROID_HOME" --licenses >/dev/null || true
    "$ANDROID_HOME/cmdline-tools/latest/bin/sdkmanager" --sdk_root="$ANDROID_HOME" \
      "platform-tools" \
      "platforms;android-36" \
      "build-tools;36.0.0" \
      "ndk;${ANDROID_NDK_VERSION}"
    {
      echo "ANDROID_HOME=$ANDROID_HOME"
      echo "ANDROID_NDK_ROOT=$ANDROID_HOME/ndk/${ANDROID_NDK_VERSION}"
      echo "ANDROID_NDK_HOME=$ANDROID_HOME/ndk/${ANDROID_NDK_VERSION}"
    } >> "$GITHUB_ENV"
    ;;

  libs)
    git lfs install --skip-repo

    # actions/checkout@v4 writes a GitHub Authorization extraheader into .git/config.
    # git-lfs forwards that header to projects.blender.org, which rejects it with 401.
    git config --local --unset-all http.https://github.com/.extraheader 2>/dev/null || true
    git config --local --unset-all http.extraheader 2>/dev/null || true

    echo "=== Fetching Blender source LFS objects from projects.blender.org ==="
    git config --local lfs.url "https://projects.blender.org/blender/blender.git/info/lfs"
    GIT_TERMINAL_PROMPT=0 git -c credential.helper= lfs pull
    rm -rf .git/lfs/objects

    echo "=== Cloning lib/android_arm64 ==="
    rm -rf lib/android_arm64
    GIT_TERMINAL_PROMPT=0 git -c credential.helper= clone --depth 1 --branch main \
      https://projects.blender.org/blender/lib-android_arm64.git lib/android_arm64
    rm -rf lib/android_arm64/.git

    echo "=== Cloning lib/linux_x64 (excluding unused desktop GPU SDKs) ==="
    rm -rf lib/linux_x64
    GIT_TERMINAL_PROMPT=0 GIT_LFS_SKIP_SMUDGE=1 git -c credential.helper= clone --depth 1 --branch blender-v5.3-release \
      https://projects.blender.org/blender/lib-linux_x64.git lib/linux_x64
    GIT_TERMINAL_PROMPT=0 git -C lib/linux_x64 -c credential.helper= lfs pull \
      --exclude="dpcpp/*,hiprt/*,level-zero/*"
    rm -rf lib/linux_x64/.git
    df -h
    ;;

  turnip)
    OUT="${RUNNER_TEMP}/turnip-out"
    if [ ! -f "$OUT/libvulkan_freedreno.so" ] || [ ! -f "$OUT/adrenotools/build/libadrenotools.a" ]; then
      export BLENDER_ANDROID_MESA_TAG="${MESA_TAG}"
      export BLENDER_ANDROID_ADRENOTOOLS_REV="${ADRENOTOOLS_REV}"
      export BLENDER_ANDROID_TURNIP_DEPS="${RUNNER_TEMP}/turnip-work"
      export ANDROID_HOST_CC=gcc-14
      export ANDROID_HOST_CXX=g++-14
      export PIP_BREAK_SYSTEM_PACKAGES=1

      TURNIP_ENV="$(bash build_files/android/build_turnip.sh)"
      eval "$TURNIP_ENV"

      mkdir -p "$OUT/adrenotools/include" "$OUT/adrenotools/build/lib/linkernsbypass" "$OUT/adrenotools/build/src/hook"
      cp -r "$BLENDER_ANDROID_ADRENOTOOLS/include/." "$OUT/adrenotools/include/"
      cp "$BLENDER_ANDROID_ADRENOTOOLS/build/libadrenotools.a" "$OUT/adrenotools/build/"
      cp "$BLENDER_ANDROID_ADRENOTOOLS/build/lib/linkernsbypass/liblinkernsbypass.a" "$OUT/adrenotools/build/lib/linkernsbypass/"
      cp "$BLENDER_ANDROID_ADRENOTOOLS/build/src/hook/"*.so "$OUT/adrenotools/build/src/hook/"
      cp "$BLENDER_ANDROID_TURNIP_DRIVER" "$OUT/libvulkan_freedreno.so"
      rm -rf "${RUNNER_TEMP}/turnip-work"
    fi
    ls -la "$OUT" "$OUT/adrenotools/build/src/hook"
    {
      echo "ADRENOTOOLS_ROOT=$OUT/adrenotools"
      echo "TURNIP_DRIVER=$OUT/libvulkan_freedreno.so"
    } >> "$GITHUB_ENV"
    df -h
    ;;

  oidn)
    OUT="${RUNNER_TEMP}/oidn-install"
    if [ ! -f "$OUT/lib/libOpenImageDenoise_core.a" ]; then
      export BLENDER_ANDROID_OIDN_DEPS="${RUNNER_TEMP}/oidn-work"
      export LIBDIR="$PWD/lib/android_arm64"
      OIDN_ENV="$(bash build_files/android/build_oidn.sh)"
      eval "$OIDN_ENV"
      mkdir -p "$OUT"
      cp -a "$BLENDER_ANDROID_OIDN_ROOT/." "$OUT/"
      rm -rf "${RUNNER_TEMP}/oidn-work"
    fi
    echo "ANDROID_OIDN_ROOT=$OUT" >> "$GITHUB_ENV"
    df -h
    ;;

  build)
    BUILD_DIR="${RUNNER_TEMP}/build_android_arm64_turnip"
    mkdir -p "$BUILD_DIR"

    OIDN_ARG=()
    if [ -n "${ANDROID_OIDN_ROOT:-}" ] && [ -f "${ANDROID_OIDN_ROOT}/lib/libOpenImageDenoise_core.a" ]; then
      OIDN_ARG+=("-DANDROID_OIDN_ROOT=${ANDROID_OIDN_ROOT}")
    fi

    export BLENDER_TARGET_ANDROID=ON
    cmake -S . -B "$BUILD_DIR" -G Ninja \
      -DCMAKE_TOOLCHAIN_FILE="$PWD/build_files/cmake/platform/platform_android_toolchain.cmake" \
      -DANDROID_ABI="${ANDROID_ABI}" \
      -DANDROID_NDK_ROOT="${ANDROID_NDK_ROOT}" \
      -DCMAKE_BUILD_TYPE=Release \
      -DADRENOTOOLS_ROOT="${ADRENOTOOLS_ROOT}" \
      -DTURNIP_DRIVER="${TURNIP_DRIVER}" \
      -DHOST_C_COMPILER=gcc-14 \
      -DHOST_CXX_COMPILER=g++-14 \
      -DWITH_DOC_MANPAGE=OFF \
      "${OIDN_ARG[@]}"

    ninja -C "$BUILD_DIR" -j"$(nproc)" gradle_assemble

    APK="$BUILD_DIR/gradle/app/build/outputs/apk/release/app-release.apk"
    if [ ! -f "$APK" ]; then
      echo "ERROR: Expected APK not found at $APK"
      find "$BUILD_DIR/gradle/app/build/outputs" -maxdepth 4 || true
      exit 1
    fi
    mkdir -p "${RUNNER_TEMP}/artifacts"
    OUT_APK="${RUNNER_TEMP}/artifacts/blender-5.3.0-android-turnip-mcp.apk"
    cp "$APK" "$OUT_APK"
    ls -lh "$OUT_APK"
    echo "OUT_APK=$OUT_APK" >> "$GITHUB_ENV"
    ;;

  verify)
    echo "=== Checking native Turnip libs and MCP server inside APK ==="
    unzip -l "$OUT_APK" | grep -E "libvulkan_turnip\.so|libturnip_cutils\.so|libturnip_hardware\.so|libhook_impl\.so|libmain_hook\.so|bl_android_mcp\.py"

    for required in \
      "lib/arm64-v8a/libvulkan_turnip.so" \
      "lib/arm64-v8a/libturnip_cutils.so" \
      "lib/arm64-v8a/libturnip_hardware.so" \
      "lib/arm64-v8a/libhook_impl.so" \
      "lib/arm64-v8a/libmain_hook.so" \
      "assets/extract/5.3/scripts/startup/bl_android_mcp.py"
    do
      if ! unzip -l "$OUT_APK" | grep -q "$required"; then
        echo "ERROR: Missing required file in APK: $required"
        exit 1
      fi
    done

    for forbidden in \
      "lib/arm64-v8a/libcutils.so" \
      "lib/arm64-v8a/libhardware.so"
    do
      if unzip -l "$OUT_APK" | grep -q "$forbidden"; then
        echo "ERROR: Forbidden shadowing shim found in APK: $forbidden"
        exit 1
      fi
    done

    TMPV=$(mktemp -d)
    unzip -q -j "$OUT_APK" "lib/arm64-v8a/libvulkan_turnip.so" -d "$TMPV"
    readelf -d "$TMPV/libvulkan_turnip.so" | grep -E "NEEDED|SONAME"
    rm -rf "$TMPV"
    sha256sum "$OUT_APK" > "${OUT_APK}.sha256"
    cat "${OUT_APK}.sha256"
    ;;

  release)
    TAG="turnip-mcp-$(date -u +%Y%m%d-%H%M%S)"
    NOTES=$(cat <<EOF
## Blender 5.3.0 for Android — Turnip (${MESA_TAG}) + Full-Access MCP

Built via GitHub Actions for **arm64-v8a** (tuned for POCO X6 5G / Adreno 710 / Android 16).

### Fixes & Optimizations
- **Fixed Android 16 Turnip loader crash:** Renamed Turnip shims to \`libturnip_cutils.so\` and \`libturnip_hardware.so\` via \`patchelf --replace-needed\` so \`/system/lib64/libvulkan.so\` is never shadowed by stub shims (\`property_get_bool\` / \`hw_get_module\`).
- **Fixed SDL + \`libadrenotools\` Vulkan loader mismatch:** Creates \`VkSurfaceKHR\` directly through \`volk::vkCreateAndroidSurfaceKHR\` using SDL3's \`ANativeWindow*\`.
- **Mesa Turnip \`${MESA_TAG}\`** (Vulkan 1.4, dynamic rendering, dynamic rendering local read, dynamic vertex input, optimized SPIR-V 1.4, Adreno 710/720 GMEM autotuner, plus automatic vendor Vulkan fallback).
- **Fixed stock Adreno Hall-of-Mirrors viewport bug:** Rewrote \`overlay_background_frag.glsl\` 4x4 Bayer dither algebraically + fixed Vulkan 1.1 feature queries and depth+stencil clears in \`VKRenderPassFallback\`.
- **Embedded Full-Access Blender MCP Server** (\`http://127.0.0.1:8765/mcp\`, 32 tools + 3 resources + N-Panel \`AI MCP\`).

### SHA-256
\`\`\`
$(cat "${OUT_APK}.sha256")
\`\`\`
EOF
)
    gh release create "$TAG" \
      "$OUT_APK" \
      "${OUT_APK}.sha256" \
      --title "Blender 5.3.0 Android — Turnip (${MESA_TAG}) + MCP ($TAG)" \
      --notes "$NOTES"
    ;;

  *)
    echo "Usage: $0 {cleanup|deps|sdk|libs|turnip|oidn|build|verify|release}" >&2
    exit 2
    ;;
esac
