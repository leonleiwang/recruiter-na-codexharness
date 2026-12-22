#!/usr/bin/env bash
set -euo pipefail

if [[ "$EUID" -ne 0 ]]; then
  echo "Run as root: sudo bash deploy/install-codex-apparmor-profile.sh" >&2
  exit 2
fi
if ! command -v apparmor_parser >/dev/null 2>&1; then
  echo "apparmor_parser is not installed; install apparmor-utils/apparmor first." >&2
  exit 3
fi

CODEX_CMD="${CODEX_BIN:-codex}"
WRAPPER="$(command -v "$CODEX_CMD" 2>/dev/null || true)"
if [[ -z "$WRAPPER" ]]; then
  echo "Codex CLI not found on PATH." >&2
  exit 4
fi

find_native_codex() {
  local resolved scope candidate
  local -a candidates=()
  resolved="$(realpath "$1")"
  if file "$resolved" 2>/dev/null | grep -q 'ELF '; then
    printf '%s\n' "$resolved"
    return
  fi
  # Follow the supplied npm wrapper into its own package tree. The global
  # npm directory may contain a different Codex used by another service.
  case "$resolved" in
    */node_modules/@openai/codex/bin/codex.js)
      scope="${resolved%/codex/bin/codex.js}"
      while IFS= read -r -d '' candidate; do
        candidates+=("$candidate")
      done < <(find "$scope" -type f -name codex -path '*/vendor/*' -perm -111 -print0)
      if [[ "${#candidates[@]}" -eq 1 ]]; then
        printf '%s\n' "${candidates[0]}"
        return
      fi
      ;;
  esac
  return 1
}

NATIVE="$(find_native_codex "$WRAPPER" || true)"
if [[ -z "$NATIVE" || ! -x "$NATIVE" || ! "$NATIVE" =~ ^/[a-zA-Z0-9/_.@-]+$ ]]; then
  echo "Could not locate the native Codex Linux executable behind: $WRAPPER" >&2
  echo "Set CODEX_BIN to the exact native Linux executable if the wrapper is ambiguous or unsupported." >&2
  exit 5
fi

echo "Codex wrapper: $WRAPPER"
echo "Native Codex:  $NATIVE"
file -L "$NATIVE"

PROFILE_NAME="${CODEX_APPARMOR_PROFILE:-codex-native}"
if [[ ! "$PROFILE_NAME" =~ ^[a-zA-Z0-9][a-zA-Z0-9._-]*$ ]]; then
  echo "Invalid AppArmor profile name" >&2
  exit 5
fi
PROFILE="/etc/apparmor.d/$PROFILE_NAME"
STAMP="$(date +%Y%m%d-%H%M%S)"
if [[ -f "$PROFILE" ]]; then
  cp -a "$PROFILE" "${PROFILE}.backup-${STAMP}"
fi

cat > "$PROFILE" <<EOF
abi <abi/4.0>,
include <tunables/global>

@{codex_bin} = ${NATIVE}

# Targeted exception for Codex's own Bubblewrap/user-namespace sandbox.
# Global Ubuntu/AppArmor restrictions remain enabled.
profile ${PROFILE_NAME} @{codex_bin} flags=(unconfined) {
  userns,
  @{codex_bin} mr,
  include if exists <local/${PROFILE_NAME}>
}
EOF

apparmor_parser -r "$PROFILE"

echo
echo "=== Global restrictions after profile install ==="
for key in kernel.apparmor_restrict_unprivileged_userns kernel.apparmor_restrict_unprivileged_unconfined; do
  printf '%s = ' "$key"
  sysctl -n "$key" 2>/dev/null || echo "n/a"
done

echo
echo "=== Re-test as recruiter-na when available ==="
if id recruiter-na >/dev/null 2>&1; then
  if sudo -u recruiter-na -H env CODEX_HOME=/opt/recruiter-na/codex-home "$WRAPPER" sandbox /bin/true; then
    echo "SANDBOX_PROBE=PASS"
  else
    echo "SANDBOX_PROBE=FAIL -- inspect scripts/diagnose-codex-sandbox.sh output before changing any global security control." >&2
    exit 6
  fi
else
  "$WRAPPER" sandbox /bin/true
fi
