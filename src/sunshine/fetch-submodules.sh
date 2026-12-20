#!/usr/bin/env bash
# Check out the pinned git submodules of Sunshine and FAIL unless every one is exactly the commit that deps.json pins.
#
#   fetch-submodules.sh <deps.json> <source dir>     the source dir is the checkout of fetch-source.sh (the pinned tag)
#
# For each entry of .submodules (parents before children, sorted by path): the commit the parent repository records for the path (its gitlink) must
# equal the pinned commit, so a moved tag or a hand edit of deps.json fails the build; the pinned commit is fetched (depth 1) and must resolve to
# itself. A submodule with "build": true is checked out completely (the compile needs it); any other entry is a source that only the prebuilt FFmpeg
# archive was built from: only its license files are checked out (a blobless fetch), for the LICENSES/ of the image and for SOURCE.
# UPSTREAM_BASE_URL (default https://github.com) replaces the host of every URL; it exists for the tests, which use local repositories.
set -euo pipefail
deps="${1:?deps.json}"
src="${2:?source dir}"
base="${UPSTREAM_BASE_URL:-https://github.com}"
jq -e '(.submodules | length) > 0' "${deps}" >/dev/null || {
	echo "fetch-submodules.sh: ${deps} lists no submodule" >&2
	exit 1
}

fetched=()
n=0
while IFS= read -r entry; do
	path=$(jq -r .path <<<"${entry}")
	url=$(jq -r .url <<<"${entry}")
	commit=$(jq -r .commit <<<"${entry}")
	build=$(jq -r .build <<<"${entry}")

	# the repository that records this path: the nearest fetched parent, else the source checkout itself
	parent="" rel="${path}"
	for p in "${fetched[@]}"; do
		if [[ "${path}" == "${p}"/* ]]; then
			parent="${p}"
			rel="${path#"${p}"/}"
		fi
	done
	recorded=$(git -C "${src}/${parent}" ls-tree HEAD -- "${rel}" | awk '$2 == "commit" {print $3}')
	[[ "${recorded}" == "${commit}" ]] || {
		echo "::error::${path}: the pinned source records '${recorded}', deps.json pins ${commit} (a moved tag? run the weekly bump, do not edit deps.json by hand)" >&2
		exit 1
	}

	dest="${src}/${path}"
	mkdir -p "${dest}"
	git init -q "${dest}"
	git -C "${dest}" remote add origin "${base}${url#https://github.com}"
	if [[ "${build}" == true ]]; then
		git -C "${dest}" fetch -q --depth 1 origin "${commit}"
	else
		git -C "${dest}" fetch -q --depth 1 --filter=blob:none origin "${commit}"
	fi
	got=$(git -C "${dest}" rev-parse "FETCH_HEAD^{commit}")
	[[ "${got}" == "${commit}" ]] || {
		echo "::error::${path}: ${url} gave ${got}, deps.json pins ${commit}" >&2
		exit 1
	}
	if [[ "${build}" == true ]]; then
		git -C "${dest}" checkout -q --detach "${commit}"
	else
		mapfile -t files < <(jq -r '.licenses[]' <<<"${entry}")
		git -C "${dest}" checkout -q FETCH_HEAD -- "${files[@]}"
		# HEAD stays unborn: nothing below a license-only source is ever a parent
	fi
	while IFS= read -r f; do
		[[ -s "${dest}/${f}" ]] || {
			echo "::error::${path}: license file ${f} is missing or empty at ${commit}" >&2
			exit 1
		}
	done < <(jq -r '.licenses[]' <<<"${entry}")
	fetched+=("${path}")
	n=$((n + 1))
done < <(jq -c '.submodules | sort_by(.path)[]' "${deps}")
echo "submodules: ${n} checked out at their pinned commits"
