#!/usr/bin/env bash
set -euo pipefail

# Create a script release: bump SCRIPT_VERSION, run the release checks, sign
# vibe-sandbox with the release key, and verify the signature.
#
# The private key is fetched from the pass store (default entry
# vibe-sandbox/release-key). The entry must contain the PEM private key
# ("-----BEGIN PRIVATE KEY-----" ... "-----END PRIVATE KEY-----"); other
# lines around it (a password line, comments) are ignored. Use --key FILE to
# sign with a local PEM file instead.
#
# Nothing is committed or pushed by default; the release files are staged
# and the suggested git commands are printed at the end. --commit commits
# exactly vibe-sandbox and vibe-sandbox.sig and tags the release commit with
# the version. --push implies --commit and pushes branch main to origin, the
# branch the raw URL serves (the tag stays local until pushed by hand).
#
# Re-running with the same version skips the bump and re-signs, which is the
# correct repair after editing vibe-sandbox post-signature: the signature
# covers the exact bytes.

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

PASS_ENTRY="vibe-sandbox/release-key"
KEY_FILE=""
DO_COMMIT=false
DO_PUSH=false
VERSION=""

die() {
    echo "release: error: $*" >&2
    exit 1
}

usage() {
    cat <<'EOF'
usage: ./release.sh VERSION [options]

  VERSION            new SCRIPT_VERSION as MAJOR.MINOR.PATCH, must be newer

options:
  --key FILE         sign with a local PEM private key instead of pass
  --pass-entry NAME  pass entry holding the PEM key
                     (default: vibe-sandbox/release-key)
  --commit           commit vibe-sandbox and vibe-sandbox.sig, and tag the
                     release commit with VERSION
  --push             imply --commit and push branch main to origin
  -h, --help         show this help
EOF
    exit "${1:-0}"
}

while [ $# -gt 0 ]; do
    case "$1" in
        -h|--help) usage 0 ;;
        --key)
            [ $# -ge 2 ] || die "--key requires a file argument"
            KEY_FILE="$2"; shift 2 ;;
        --pass-entry)
            [ $# -ge 2 ] || die "--pass-entry requires a name argument"
            PASS_ENTRY="$2"; shift 2 ;;
        --commit) DO_COMMIT=true; shift ;;
        --push) DO_PUSH=true; DO_COMMIT=true; shift ;;
        --*) die "unknown option: $1" ;;
        *)
            [ -z "$VERSION" ] || die "more than one version given ($VERSION, $1)"
            VERSION="$1"; shift ;;
    esac
done

[ -n "$VERSION" ] || { usage 1 >&2; }
[[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || \
    die "invalid version '$VERSION': expected MAJOR.MINOR.PATCH"

cd "$REPO_DIR"
[ -f vibe-sandbox ] || die "vibe-sandbox not found in $REPO_DIR"
command -v openssl >/dev/null || die "openssl not found in PATH"
command -v python3 >/dev/null || die "python3 not found in PATH"

# --- fetch the signing key before touching anything -----------------------

key_file="$(mktemp "${TMPDIR:-/tmp}/vibe-release-key.XXXXXX")"
trap 'rm -f "$key_file"' EXIT

if [ -n "$KEY_FILE" ]; then
    [ -f "$KEY_FILE" ] || die "key file $KEY_FILE does not exist"
    sign_key="$KEY_FILE"
else
    command -v pass >/dev/null || \
        die "pass not found in PATH; sign with --key FILE instead"
    pass show "$PASS_ENTRY" \
        | sed -n '/-----BEGIN[^-]*PRIVATE KEY-----/,/-----END[^-]*PRIVATE KEY-----/p' \
        > "$key_file"
    [ -s "$key_file" ] || \
        die "no PEM private key found in pass entry '$PASS_ENTRY'"
    sign_key="$key_file"
fi
openssl pkey -in "$sign_key" -noout >/dev/null 2>&1 || \
    die "the signing key is not a readable private key"

# --- compare versions ------------------------------------------------------

current="$(sed -n 's/^SCRIPT_VERSION = "\(.*\)"$/\1/p' vibe-sandbox)"
[ -n "$current" ] || die "could not read SCRIPT_VERSION from vibe-sandbox"

relation="$(python3 -c '
import sys
def parts(version):
    return tuple(int(part) for part in version.split("."))
current, given = parts(sys.argv[1]), parts(sys.argv[2])
print((given > current) - (given < current))
' "$current" "$VERSION")"

case "$relation" in
    1)
        echo "release: bumping SCRIPT_VERSION $current -> $VERSION"
        python3 - "$VERSION" vibe-sandbox <<'PY'
import re
import sys

version, path = sys.argv[1], sys.argv[2]
with open(path, encoding="utf-8") as handle:
    source = handle.read()
source, count = re.subn(
    r'(?m)^SCRIPT_VERSION = "[^"]+"$',
    f'SCRIPT_VERSION = "{version}"',
    source,
)
if count != 1:
    sys.exit(f"error: expected one SCRIPT_VERSION line in {path}, found {count}")
with open(path, "w", encoding="utf-8") as handle:
    handle.write(source)
PY
        ;;
    0)
        echo "release: SCRIPT_VERSION is already $VERSION; re-signing"
        ;;
    -1)
        die "refusing to downgrade: SCRIPT_VERSION is $current, given $VERSION"
        ;;
esac

# --- release checks (RELEASE.md step 3) -----------------------------------

echo "release: running release checks"
python3 -m py_compile vibe-sandbox
python3 -c "import ast; ast.parse(open('vibe-sandbox').read(), feature_version=(3, 10))"
if [ -f tests/test_vibe_sandbox.py ]; then
    python3 tests/test_vibe_sandbox.py
else
    echo "release: tests/test_vibe_sandbox.py not found; skipping tests"
fi
[ "$(./vibe-sandbox --version)" = "vibe-sandbox $VERSION" ] || \
    die "./vibe-sandbox --version does not report $VERSION"

# --- sign (RELEASE.md step 4) ---------------------------------------------

echo "release: signing vibe-sandbox $VERSION"
signature="$(openssl pkeyutl -sign -inkey "$sign_key" -rawin -in vibe-sandbox \
    | openssl base64 -A)"
[ "${#signature}" -eq 88 ] || \
    die "signature has unexpected length ${#signature} (expected 88)"
{
    echo "# vibe-sandbox ${VERSION}"
    echo "$signature"
} > vibe-sandbox.sig

# --- verify locally (RELEASE.md step 5) ------------------------------------

./vibe-sandbox verify

# --- publish (RELEASE.md step 6), only when asked --------------------------

if [ "$DO_PUSH" = true ]; then
    branch="$(git rev-parse --abbrev-ref HEAD)"
    [ "$branch" = "main" ] || \
        die "publishing expects branch main (you are on '$branch')"
fi
if [ "$DO_COMMIT" = true ]; then
    # A previous default run already staged the release files; unstage them
    # so only foreign staged changes fail the check below.
    git reset -q -- vibe-sandbox vibe-sandbox.sig >/dev/null 2>&1 || true
    git diff --cached --quiet || \
        die "the git index is not empty; commit or unstage first"
    git add vibe-sandbox vibe-sandbox.sig
    git commit -m "release: vibe-sandbox ${VERSION}"
    if git rev-parse -q --verify "refs/tags/${VERSION}" >/dev/null; then
        die "tag ${VERSION} already exists (the release commit was created); move it with 'git tag -f ${VERSION}' if this release supersedes it"
    fi
    git tag "${VERSION}"
fi
if [ "$DO_PUSH" = true ]; then
    git push origin main
fi

# --- stage the release files so only the commit and the tag remain ---------

if [ "$DO_COMMIT" != true ]; then
    if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
        git add vibe-sandbox vibe-sandbox.sig
    else
        echo "release: not a git repository; skipping git add"
    fi
fi

echo
echo "release: $VERSION is signed and verified."
if [ "$DO_COMMIT" != true ]; then
    echo "next steps:"
    echo "  git commit -m \"release: vibe-sandbox ${VERSION}\"   # files are staged"
    echo "  git tag ${VERSION}"
fi
if [ "$DO_PUSH" != true ]; then
    echo "  git push origin main ${VERSION}   # main serves the raw URL; ${VERSION} is the tag"
    echo "  # then check the served bytes (RELEASE.md step 7) and the rollout (step 8)"
fi
