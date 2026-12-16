#!/usr/bin/env bash
# Run this on the in-house server BEFORE installing the Azure Pipelines agent.
# It only reads and tests; it changes nothing.
#
#   bash preflight.sh [cache-dir]        (default cache dir: /var/lib/prr-cache)
#
# Run it as the user the agent will run as, because Docker permission is per user.
CACHE_DIR="${1:-/var/lib/prr-cache}"
fail=0

ok()   { printf '  PASS  %s\n' "$1"; }
bad()  { printf '  FAIL  %s\n        -> %s\n' "$1" "$2"; fail=$((fail + 1)); }
warn() { printf '  WARN  %s\n        -> %s\n' "$1" "$2"; }

echo "PR Reviewer pre-flight check (user: $(id -un))"
echo

# 1. Operating system
if [ "$(uname -s)" = "Linux" ]; then ok "Linux ($(uname -sr))"; else bad "Not Linux ($(uname -s))" "the runbook assumes a Linux server"; fi

# 2. git
if command -v git >/dev/null 2>&1; then ok "git $(git --version | awk '{print $3}')"; else bad "git is not installed" "install git"; fi

# 3. Docker installed, running, and usable by this user
if ! command -v docker >/dev/null 2>&1; then
  bad "Docker is not installed" "install Docker Engine"
elif ! docker info >/dev/null 2>&1; then
  bad "Docker is installed but this user cannot use it" "start the Docker service, and add this user to the docker group: sudo usermod -aG docker $(id -un) (then log in again)"
else
  ok "Docker $(docker version --format '{{.Server.Version}}' 2>/dev/null) usable by $(id -un)"
fi

# 4. Memory and CPU (an Angular-sized repo plus the graph wants a few GB)
if [ -r /proc/meminfo ]; then
  mem_mb=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
  if [ "$mem_mb" -ge 4000 ]; then ok "Memory ${mem_mb} MB"; else warn "Memory ${mem_mb} MB" "4 GB or more is recommended"; fi
fi
cores=$(nproc 2>/dev/null || echo "?"); ok "CPU cores: ${cores}"

# 5. Cache folder: exists, writable, enough disk
parent="$CACHE_DIR"; [ -d "$parent" ] || parent="$(dirname "$CACHE_DIR")"
if [ -d "$CACHE_DIR" ] && [ -w "$CACHE_DIR" ]; then ok "Cache folder $CACHE_DIR is writable"
elif [ -d "$CACHE_DIR" ]; then bad "Cache folder $CACHE_DIR is not writable by $(id -un)" "sudo chown $(id -un) $CACHE_DIR"
else warn "Cache folder $CACHE_DIR does not exist yet" "sudo mkdir -p $CACHE_DIR && sudo chown $(id -un) $CACHE_DIR"; fi
free_gb=$(df -Pk "$parent" 2>/dev/null | awk 'NR==2 {print int($4/1024/1024)}')
if [ -n "$free_gb" ]; then
  if [ "$free_gb" -ge 5 ]; then ok "Free disk near the cache: ${free_gb} GB"; else warn "Free disk near the cache: ${free_gb} GB" "plan for at least 5 GB: image about 0.5 GB, about 110 MB per target branch graph, plus the repo clones"; fi
fi

# 6. Network: outward HTTPS only (no inbound port is needed)
check_url() {
  code=$(curl -sS -o /dev/null -m 15 -w '%{http_code}' "$1" 2>/dev/null || echo "000")
  case "$code" in
    000) bad "Cannot reach $2" "check the firewall or proxy for outbound HTTPS to $2" ;;
    *)   ok "Can reach $2 (HTTP $code)" ;;
  esac
}
if command -v curl >/dev/null 2>&1; then
  check_url "https://dev.azure.com" "dev.azure.com (Azure DevOps)"
  check_url "https://api.openai.com/v1/models" "api.openai.com (AI review)"
else
  bad "curl is not installed" "install curl to test the network"
fi

echo
if [ "$fail" -eq 0 ]; then echo "All required checks passed. Continue with docs/hosting-on-prem.md."; else echo "$fail required check(s) failed. Fix them first."; fi
exit "$([ "$fail" -eq 0 ] && echo 0 || echo 1)"
