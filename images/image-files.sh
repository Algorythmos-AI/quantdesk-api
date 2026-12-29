#!/usr/bin/env bash
# image-files.sh <api|execution|research> <image@sha256:...> <main commit> [<core commit>]
# Does this image hold exactly the source of that commit (and of that core)? Every .py file of the package is hashed in the
# image and in git. Starts no service: no network, no secret, no volume.
set -euo pipefail
app=$1 image=$2 commit=$3 core=${4:-}; org=https://github.com/Algorythmos-AI; W=$(cd "$(dirname "$0")" && pwd)/../kit-work; mkdir -p "$W"
t=$(mktemp -d); trap 'rm -rf "$t"' EXIT
one() {  # <repository> <package> <commit>
  [[ -d $W/$1 ]] || git clone -q "$org/quantdesk-$1.git" "$W/$1"; git -C "$W/$1" fetch -q origin
  mkdir -p "$t/$1"; git -C "$W/$1" archive "$3" "src/$2" | tar -x -C "$t/$1"
  (cd "$t/$1/src/$2" && find . -name '*.py' -type f | LC_ALL=C sort | while read -r f; do echo "$(shasum -a 256 < "$f" | cut -d' ' -f1) $f"; done) > "$t/$1.git"
  docker run --rm --network none --read-only --entrypoint python "$image" -c "
import hashlib, importlib.util, pathlib
d = pathlib.Path(importlib.util.find_spec('$2').origin).parent
for f in sorted(('./' + str(p.relative_to(d)) for p in d.rglob('*.py')), key=lambda s: s.encode()):
    print(hashlib.sha256((d / f).read_bytes()).hexdigest(), f)" > "$t/$1.image"
  [[ -s $t/$1.git ]] && diff "$t/$1.git" "$t/$1.image" && echo "same: $2 in the image is quantdesk-$1 $3 ($(wc -l < "$t/$1.git" | tr -d ' ') files)" || { echo "DIFFERENT: $2"; return 1; }
}
one "$app" "quantdesk_$app" "$commit"
[[ -z "$core" ]] || one core quantdesk_core "$core"
