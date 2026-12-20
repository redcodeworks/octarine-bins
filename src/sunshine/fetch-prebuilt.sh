#!/usr/bin/env bash
# Download the prebuilt FFmpeg archive of LizardByte/build-deps that Sunshine links statically, verify it, and unpack it.
#
#   fetch-prebuilt.sh <deps.json> <dest dir>      <dest>/ffmpeg/{include,lib} is what -DFFMPEG_PREPARED_BINARIES takes
#
# Why prebuilt: Sunshine links libavcodec, libcbs and the encoders statically from a patched FFmpeg (it needs the internal libcbs, which no distribution
# packages), and the archive is what upstream builds and tests against (CLAUDE.md, "Sunshine"). The checks, each of which fails the build: the release tag
# of the archive still points at the pinned build-deps commit (the same commit the Sunshine tag records as its submodule), the sha256 of the file equals
# the pin, the archive holds the static libraries Sunshine links, and its FFmpeg configuration has the VAAPI H.264/HEVC/AV1 encoders.
# UPSTREAM_BASE_URL (default https://github.com) replaces the host of every URL, for the tests.
set -euo pipefail
deps="${1:?deps.json}"
dest="${2:?destination directory}"
base="${UPSTREAM_BASE_URL:-https://github.com}"
tag=$(jq -er .prebuilt.tag "${deps}")
commit=$(jq -er .prebuilt.commit "${deps}")
url=$(jq -er .prebuilt.url "${deps}")
sha=$(jq -er .prebuilt.sha256 "${deps}")
repo=$(jq -er .prebuilt.repo "${deps}")

# the submodule pin and the archive's pin name the same build-deps commit
[[ "$(jq -r --arg c "${commit}" '[.submodules[] | select(.path == "third-party/build-deps" and .commit == $c)] | length' "${deps}")" == 1 ]] || {
	echo "::error::the prebuilt archive pin ${commit} is not the build-deps submodule commit of deps.json" >&2
	exit 1
}
# the tag still resolves to that commit (a peeled line of an annotated tag wins over the tag object)
resolved=$(git ls-remote "${base}/${repo}.git" "refs/tags/${tag}" "refs/tags/${tag}^{}" | awk 'END {print $1}')
[[ "${resolved}" == "${commit}" ]] || {
	echo "::error::${repo} tag ${tag} is '${resolved}', deps.json pins ${commit} (a moved tag? check before changing the pin)" >&2
	exit 1
}

mkdir -p "${dest}"
archive="${dest}/ffmpeg.tar.gz"
curl --fail --silent --show-error --location --retry 3 --retry-delay 5 --proto '=https,file' --output "${archive}" "${base}${url#https://github.com}"
got=$(sha256sum "${archive}" | awk '{print $1}')
[[ "${got}" == "${sha}" ]] || {
	echo "::error::${url} has sha256 ${got}, deps.json pins ${sha}" >&2
	exit 1
}
tar -xzf "${archive}" -C "${dest}"
rm -f "${archive}"
for f in lib/libavcodec.a lib/libavutil.a lib/libswscale.a lib/libcbs.a lib/libx264.a lib/libx265.a lib/libSvtAv1Enc.a include/config.h; do
	[[ -s "${dest}/ffmpeg/${f}" ]] || {
		echo "::error::the prebuilt archive lacks ffmpeg/${f}" >&2
		exit 1
	}
done
# the configuration the archive was built with (a string inside config.h): VAAPI encoders for AMD and Intel GPUs, no non-free code
for want in "--enable-vaapi" "h264_vaapi" "hevc_vaapi" "av1_vaapi" "--enable-gpl"; do
	grep -q -- "${want}" "${dest}/ffmpeg/include/config.h" || {
		echo "::error::the prebuilt FFmpeg configuration lacks ${want}" >&2
		exit 1
	}
done
! grep -q -- '--enable-nonfree' "${dest}/ffmpeg/include/config.h" || {
	echo "::error::the prebuilt FFmpeg is configured non-free" >&2
	exit 1
}
echo "prebuilt: ${tag} ${sha}"
