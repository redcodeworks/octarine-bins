#!/usr/bin/env bash
# Build Sunshine from the checked-out tag (lib/fetch-source.sh) with its pinned submodules (fetch-submodules.sh) and the prebuilt FFmpeg (fetch-prebuilt.sh),
# and stage the image content:
#
#   build.sh <upstream.env> <deps.json> <source dir> <prebuilt dir> <out dir>
#
# One CMake build with `--prefix /usr` (installed with DESTDIR, stripped) into root/usr/...: the binary, the web UI (an `npm ci` from the committed
# package-lock.json, whose integrity hashes npm verifies), the assets and shaders, the systemd USER unit, the udev rules, the modules-load file, the
# desktop files, the icon and the metainfo. Staged: root/usr/... (copied to /usr by octarine-os's install-binaries.sh), FILES (every path under root/, one
# per line), LICENSES/, SOURCE (stage.sh, plus every submodule and the prebuilt archive), BUILDINFO (stage.sh, plus the CMake options). The binary is
# smoke-run with --help (no display, no GPU needed) and ELF-checked (warnings only). What the options leave out, on purpose: CUDA (the GPU is AMD; the NVENC code inside
# the prebuilt FFmpeg loads NVIDIA libraries only at run time, nothing links them), the tray icon (it needs Qt 6 at run time), documentation and tests.
# Boost is built from source by Sunshine's own CMake (Fedora's version is not the exact one it asks for; it downloads the release archive and verifies
# its sha256) and linked statically, so Boost is no run-time dependency either.
set -euo pipefail
# a check that breaks nothing for the consumer: an annotation on the run, the build goes on
warn() { echo "::warning::$*" >&2; }
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
envfile="${1:?upstream.env}"
deps="${2:?deps.json}"
srcdir="${3:?source dir}"
prebuilt="${4:?prebuilt dir}"
out="${5:?out dir}"
stage="${STAGE_SH:-${here}/../lib/stage.sh}"
# shellcheck source=../lib/upstream-env.sh
source "${here}/../lib/upstream-env.sh"
upstream_env_load "${envfile}"
version=${UPSTREAM_TAG#v}
build="${srcdir}/.build"
dest="${srcdir}/.dest"
rm -rf "${build}" "${dest}"

# the CI build version and commit that Sunshine's CMake takes instead of asking git (the checkout is shallow and detached)
export BRANCH=master BUILD_VERSION="${UPSTREAM_TAG}" COMMIT="${UPSTREAM_COMMIT}"
cmake_options=(
	-DCMAKE_BUILD_TYPE=Release
	-DCMAKE_INSTALL_PREFIX=/usr
	-DSUNSHINE_ASSETS_DIR=/usr/share/sunshine
	-DSUNSHINE_EXECUTABLE_PATH=/usr/bin/sunshine
	-DBUILD_DOCS=OFF
	-DBUILD_TESTS=OFF
	-DSUNSHINE_ENABLE_TRAY=OFF
	-DSUNSHINE_ENABLE_CUDA=OFF
	-DSUNSHINE_ENABLE_DRM=ON
	-DSUNSHINE_ENABLE_VAAPI=ON
	-DSUNSHINE_ENABLE_VULKAN=ON
	-DSUNSHINE_ENABLE_WAYLAND=ON
	-DSUNSHINE_ENABLE_X11=ON
	-DSUNSHINE_ENABLE_KWIN=ON
	-DSUNSHINE_ENABLE_PORTAL=ON
	-DGLAD_SKIP_PIP_INSTALL=ON
	-DPython_EXECUTABLE=/usr/bin/python3
	"-DFFMPEG_PREPARED_BINARIES=${prebuilt}/ffmpeg"
	-DSUNSHINE_PUBLISHER_NAME=redcodeworks
	-DSUNSHINE_PUBLISHER_WEBSITE=https://github.com/redcodeworks/octarine-bins
	-DSUNSHINE_PUBLISHER_ISSUE_URL=https://github.com/redcodeworks/octarine-bins/issues
)
(cd "${srcdir}" && cmake -S . -B "${build}" -G Ninja "${cmake_options[@]}")
cmake --build "${build}"
DESTDIR="${dest}" cmake --install "${build}" --strip

# license texts that live outside the source tree: Boost (downloaded and hash-checked by CMake), nlohmann_json (Fedora's package), nv-codec-headers, and the production
# dependencies of the web UI (one file: name, version, SPDX license from package.json, then the license files the package ships)
licdir="${srcdir}/.licenses"
mkdir -p "${licdir}"
cp "${build}/_deps/boost-src/LICENSE_1_0.txt" "${licdir}/boost-LICENSE_1_0.txt"
cp /usr/share/licenses/json-devel/LICENSE.MIT "${licdir}/nlohmann-json-LICENSE.MIT"
# the NVENC loader code inside the prebuilt FFmpeg comes from nv-codec-headers (MIT): its header carries the notice, which the archive's copy supplies
sed -n '1,/\*\//p' "${prebuilt}/ffmpeg/include/ffnvcodec/dynlink_loader.h" >"${licdir}/nv-codec-headers-NOTICE"
grep -q 'Permission is hereby granted' "${licdir}/nv-codec-headers-NOTICE" || {
	echo "build.sh: no license notice at the top of the ffnvcodec header" >&2
	exit 1
}
npm_licenses="${licdir}/npm-web-ui-production-dependencies.txt"
: >"${npm_licenses}"
while IFS= read -r pkg; do
	spdx=$(jq -r '.license // empty | if type == "object" then .type else . end' "${pkg}/package.json")
	[[ -n "${spdx}" ]] || {
		echo "build.sh: ${pkg} declares no license in its package.json" >&2
		exit 1
	}
	echo "=== $(jq -r '"\(.name) \(.version)"' "${pkg}/package.json"), license ${spdx}" >>"${npm_licenses}"
	for f in "${pkg}"/LICEN[CS]E* "${pkg}"/COPYING*; do
		if [[ -f "${f}" ]]; then cat "${f}" >>"${npm_licenses}"; fi
	done
	echo >>"${npm_licenses}"
done < <(cd "${srcdir}" && npm ls --omit=dev --all --parseable | grep '/node_modules/' | sort -u)
[[ -s "${npm_licenses}" ]] || {
	echo "build.sh: no web UI dependency was listed" >&2
	exit 1
}
# the binary reports the pinned tag (a build that fell back to a git version would fail here)
# (grep -c reads everything: with pipefail, grep -q would end the pipe early and fail the pipeline)
[[ "$(strings -a "${dest}/usr/bin/sunshine" | grep -cF "${version}")" -gt 0 ]] || warn "build.sh: the binary does not carry the version ${version} (cosmetic: it may report a git version; the pinned tag and commit were checked by fetch-source.sh)"

# one --license pair per license file of deps.json (its submodules and the sources of the prebuilt archive), Sunshine's own and the four above
license_args=(--license LICENSE:sunshine-LICENSE --license NOTICE:sunshine-NOTICE)
for f in boost-LICENSE_1_0.txt nlohmann-json-LICENSE.MIT nv-codec-headers-NOTICE npm-web-ui-production-dependencies.txt; do license_args+=(--license ".licenses/${f}:${f}"); done
while IFS= read -r pair; do license_args+=(--license "${pair}"); done < <(
	jq -r '.submodules[] | .path as $p | .licenses[] | . as $f | "\($p)/\($f):\($p | split("/") | last)-\($f | gsub("/"; "-"))"' "${deps}"
)
boost_version=$(sed -n 's/^set(BOOST_VERSION "\(.*\)")$/\1/p' "${srcdir}/cmake/dependencies/Boost_Sunshine.cmake")

"${stage}" --out "${out}" --env "${envfile}" --src "${srcdir}" \
	--bin .dest/usr/bin/sunshine:root/usr/bin/sunshine \
	"${license_args[@]}" \
	--smoke root/usr/bin/sunshine:--help \
	--elf-x86-64 root/usr/bin/sunshine \
	--info "sunshine: ${version}, cmake ${cmake_options[*]}" \
	--info "cmake: $(cmake --version | head -n1), ninja: $(ninja --version), node: $(node --version), npm: $(npm --version), boost: ${boost_version} (static, built from the release archive)" \
	--info "ffmpeg: prebuilt archive of $(jq -r '.prebuilt.repo + " " + .prebuilt.tag + " sha256 " + .prebuilt.sha256' "${deps}"), linked statically, $(grep -o 'define FFMPEG_VERSION "[^"]*"' "${prebuilt}/ffmpeg/include/libavutil/ffversion.h")"
# the rest of the installed tree (the binary is already there with its mode)
cp -a "${dest}/usr/." "${out}/root/usr/"
(cd "${out}/root" && find . \( -type f -o -type l \) | sed 's#^\./##' | LC_ALL=C sort) >"${out}/FILES"
for want in usr/bin/sunshine usr/lib/systemd/user/app-dev.lizardbyte.app.Sunshine.service usr/lib/udev/rules.d/60-sunshine.rules \
	usr/lib/modules-load.d/60-sunshine.conf usr/share/applications/dev.lizardbyte.app.Sunshine.desktop \
	usr/share/icons/hicolor/scalable/apps/dev.lizardbyte.app.Sunshine.svg usr/share/sunshine/apps.json usr/share/sunshine/web/index.html; do
	grep -qx "${want}" "${out}/FILES" || warn "build.sh: FILES lacks ${want}"
done

# SOURCE: every submodule the build compiled in or the prebuilt archive was built from, and the archive itself
{
	jq -r '.submodules[] | "submodule=\(.path) \(.commit) \(.url)" + (if .build then "" else " (source of the prebuilt FFmpeg archive, license files only)" end)' "${deps}"
	jq -r '.prebuilt | "prebuilt=\(.url) sha256 \(.sha256) (\(.repo) tag \(.tag), commit \(.commit))"' "${deps}"
} >>"${out}/SOURCE"
echo "staged $(wc -l <"${out}/FILES") files"
