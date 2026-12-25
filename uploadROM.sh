#!/bin/bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT_DIR="$SCRIPT_DIR/out"
STATE_FILE="/tmp/.uploadrom_rclone_state.json"

# Tìm đường dẫn rclone.conf thống nhất (hỗ trợ cả chạy thường lẫn sudo -E)
PRIMARY_CONF="${HOME}/.config/rclone/rclone.conf"
ROOT_CONF="/root/.config/rclone/rclone.conf"

ensure_rclone_installed() {
    if ! command -v rclone >/dev/null 2>&1; then
        echo "-> Chưa thấy rclone, tiến hành cài đặt..."
        local SUDO_CMD=""
        [ "$(id -u)" -ne 0 ] && command -v sudo >/dev/null 2>&1 && SUDO_CMD="sudo"
        if command -v apt-get >/dev/null 2>&1; then
            $SUDO_CMD apt-get update -qq && $SUDO_CMD apt-get install -y -qq rclone
        else
            curl -fsSL https://rclone.org/install.sh | $SUDO_CMD bash
        fi
    fi
}

install_conf_file() {
    local SRC="$1"
    mkdir -p "$(dirname "$PRIMARY_CONF")"
    cp -f "$SRC" "$PRIMARY_CONF"
    chmod 600 "$PRIMARY_CONF"
    if [ "$(id -u)" -eq 0 ] && [ "$PRIMARY_CONF" != "$ROOT_CONF" ]; then
        if [ -n "${SUDO_UID:-}" ] && [ -n "${SUDO_GID:-}" ]; then
            chown "$SUDO_UID:$SUDO_GID" "$(dirname "$PRIMARY_CONF")" "$PRIMARY_CONF" 2>/dev/null || true
        fi
        mkdir -p "$(dirname "$ROOT_CONF")"
        cp -f "$SRC" "$ROOT_CONF"
        chmod 600 "$ROOT_CONF"
    fi
}

find_active_conf() {
    if [ -s "$PRIMARY_CONF" ]; then
        echo "$PRIMARY_CONF"
    elif [ -s "$ROOT_CONF" ]; then
        echo "$ROOT_CONF"
    else
        echo ""
    fi
}

cmd_setup() {
    local GH_TOKEN="${1:-${GH_TOKEN:-}}"
    local GH_REPO="${2:-${GH_REPO:-}}"
    local RCLONE_TOKEN_PATH="${3:-${RCLONE_TOKEN_PATH:-}}"

    ensure_rclone_installed

    if [ -z "$RCLONE_TOKEN_PATH" ] && [ -z "$GH_REPO" ]; then
        echo "LỖI: Thiếu thông tin cấu hình Rclone (GH_TOKEN / GH_REPO / RCLONE_TOKEN_PATH)!"
        exit 1
    fi

    local TMP_CONF
    TMP_CONF="$(mktemp /tmp/rclone_conf.XXXXXX)"

    echo "=== Setup Rclone ==="
    if ! python3 - "$GH_TOKEN" "$GH_REPO" "$RCLONE_TOKEN_PATH" "$TMP_CONF" "$STATE_FILE" <<'PYEOF'
import base64
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

gh_token, gh_repo, token_path, out_conf, state_file = sys.argv[1:6]
gh_token = gh_token.strip()
gh_repo = gh_repo.strip()
token_path = token_path.strip()

# Chuẩn hóa GH_REPO về dạng owner/repo
repo_clean = re.sub(r"^https?://github\.com/", "", gh_repo).strip("/")
repo_clean = re.sub(r"\.git$", "", repo_clean)
path_clean = token_path.lstrip("/")

def maybe_decode_conf(raw: bytes) -> bytes:
    text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n").strip()
    if re.search(r"^\[[^\]]+\]", text, re.MULTILINE):
        return (text + "\n").encode("utf-8")
    # Hỗ trợ trường hợp file trên repo lưu dạng base64 của rclone.conf
    try:
        decoded = (
            base64.b64decode(text, validate=True)
            .decode("utf-8", errors="strict")
            .replace("\r\n", "\n")
            .replace("\r", "\n")
            .strip()
        )
        if re.search(r"^\[[^\]]+\]", decoded, re.MULTILINE):
            return (decoded + "\n").encode("utf-8")
    except Exception:
        pass
    return raw

raw_bytes = None
source_mode = "unknown"
github_branch = ""

# 1. Nếu token_path là nội dung rclone.conf trực tiếp (hoặc base64)
if re.search(r"^\[[^\]]+\]", token_path, re.MULTILINE):
    raw_bytes = maybe_decode_conf(token_path.encode("utf-8"))
    source_mode = "inline"
# 2. Nếu token_path là file cục bộ có sẵn
elif token_path and os.path.isfile(token_path):
    raw_bytes = maybe_decode_conf(open(token_path, "rb").read())
    source_mode = "local"
# 3. Nếu token_path là URL trực tiếp
elif token_path.startswith("http://") or token_path.startswith("https://"):
    headers = {"User-Agent": "HyperOS-Port-Builder"}
    if gh_token and "github" in token_path:
        headers["Authorization"] = f"Bearer {gh_token}"
    req = urllib.request.Request(token_path, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw_bytes = maybe_decode_conf(resp.read())
    source_mode = "url"
# 4. Chuẩn GitHub Repo: tải từ GH_REPO / RCLONE_TOKEN_PATH bằng GH_TOKEN
elif repo_clean and path_clean:
    encoded_path = urllib.parse.quote(path_clean, safe="/")
    api_url = f"https://api.github.com/repos/{repo_clean}/contents/{encoded_path}"
    headers = {
        "User-Agent": "HyperOS-Port-Builder",
        "Accept": "application/vnd.github+json",
    }
    if gh_token:
        headers["Authorization"] = f"Bearer {gh_token}"

    try:
        req = urllib.request.Request(api_url, headers=headers)
        with urllib.request.urlopen(req, timeout=30) as resp:
            meta = json.loads(resp.read().decode("utf-8"))
        if isinstance(meta, dict) and meta.get("content"):
            raw_bytes = maybe_decode_conf(base64.b64decode(meta["content"]))
            source_mode = "github_api"
        elif isinstance(meta, dict) and meta.get("download_url"):
            req2 = urllib.request.Request(meta["download_url"], headers={"User-Agent": "HyperOS-Port-Builder", **({"Authorization": f"Bearer {gh_token}"} if gh_token else {})})
            with urllib.request.urlopen(req2, timeout=30) as r2:
                raw_bytes = maybe_decode_conf(r2.read())
            source_mode = "github_api"
    except urllib.error.HTTPError as e:
        sys.stderr.write(f"GitHub API lỗi HTTP {e.code} khi tải {repo_clean}/{path_clean}, thử raw fallback...\n")
        for br in ("main", "master"):
            raw_url = f"https://raw.githubusercontent.com/{repo_clean}/{br}/{encoded_path}"
            try:
                rheaders = {"User-Agent": "HyperOS-Port-Builder"}
                if gh_token:
                    rheaders["Authorization"] = f"Bearer {gh_token}"
                req_raw = urllib.request.Request(raw_url, headers=rheaders)
                with urllib.request.urlopen(req_raw, timeout=30) as resp:
                    raw_bytes = maybe_decode_conf(resp.read())
                source_mode = "github_raw"
                github_branch = br
                break
            except Exception:
                continue

# 5. Fallback: nếu token_path là chuỗi base64 của rclone.conf truyền trực tiếp (không có GH_REPO)
elif token_path:
    decoded_try = maybe_decode_conf(token_path.encode("utf-8"))
    if re.search(rb"^\[[^\]]+\]", decoded_try, re.MULTILINE):
        raw_bytes = decoded_try
        source_mode = "inline_base64"

if not raw_bytes or not raw_bytes.strip():
    sys.stderr.write(
        f"LỖI: Không thể tải rclone.conf (repo='{repo_clean}', path='{path_clean}')! "
        "Kiểm tra lại secrets GH_TOKEN, GH_REPO, RCLONE_TOKEN_PATH.\n"
    )
    sys.exit(1)

with open(out_conf, "wb") as f:
    f.write(raw_bytes)

# Lưu metadata để đồng bộ ngược lại rclone.conf nếu OAuth token tự làm mới sau khi upload
state = {
    "source_mode": source_mode,
    "gh_token": gh_token,
    "gh_repo": repo_clean,
    "token_path": path_clean,
    "branch": github_branch,
    "initial_sha256": hashlib.sha256(raw_bytes).hexdigest(),
}
with open(state_file, "w", encoding="utf-8") as sf:
    json.dump(state, sf)
os.chmod(state_file, 0o600)
print(f"-> Đã tải rclone.conf thành công (nguồn: {source_mode}).")
PYEOF
    then
        rm -f "$TMP_CONF"
        exit 1
    fi

    install_conf_file "$TMP_CONF"
    rm -f "$TMP_CONF"

    local REMOTES
    REMOTES=$(rclone --config "$PRIMARY_CONF" listremotes || true)
    if [ -z "$REMOTES" ]; then
        echo "LỖI: rclone.conf không chứa remote nào hợp lệ!"
        exit 1
    fi
    echo "-> Các remote Rclone khả dụng:"
    echo "$REMOTES" | sed 's/^/   - /'
    echo "=== Setup Rclone hoàn tất! ==="
}

sync_refreshed_token_if_changed() {
    local ACTIVE_CONF="$1"
    if [ ! -f "$STATE_FILE" ] || [ ! -s "$ACTIVE_CONF" ]; then
        return 0
    fi

    python3 - "$ACTIVE_CONF" "$STATE_FILE" <<'PYEOF'
import base64
import hashlib
import json
import sys
import urllib.parse
import urllib.request

conf_path, state_file = sys.argv[1:3]
state = json.load(open(state_file, encoding="utf-8"))
if state.get("source_mode") not in ("github_api", "github_raw"):
    sys.exit(0)
if not state.get("gh_token") or not state.get("gh_repo") or not state.get("token_path"):
    sys.exit(0)

new_bytes = open(conf_path, "rb").read()
new_sha256 = hashlib.sha256(new_bytes).hexdigest()
if new_sha256 == state.get("initial_sha256"):
    sys.exit(0)

repo = state["gh_repo"]
path = urllib.parse.quote(state["token_path"], safe="/")
token = state["gh_token"]
api_url = f"https://api.github.com/repos/{repo}/contents/{path}"
headers = {
    "User-Agent": "HyperOS-Port-Builder",
    "Accept": "application/vnd.github+json",
    "Authorization": f"Bearer {token}",
}

try:
    req_get = urllib.request.Request(api_url, headers=headers)
    with urllib.request.urlopen(req_get, timeout=30) as resp:
        meta = json.loads(resp.read().decode("utf-8"))
    file_sha = meta.get("sha")
    if not file_sha:
        sys.exit(0)

    payload = {
        "message": "chore: update refreshed rclone token",
        "content": base64.b64encode(new_bytes).decode("ascii"),
        "sha": file_sha,
    }
    if state.get("branch"):
        payload["branch"] = state["branch"]

    req_put = urllib.request.Request(
        api_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={**headers, "Content-Type": "application/json"},
        method="PUT",
    )
    with urllib.request.urlopen(req_put, timeout=30) as resp:
        if 200 <= resp.status < 300:
            print("-> Đã tự động đồng bộ lại rclone.conf mới (OAuth token refreshed) lên GitHub.")
except Exception as e:
    print(f"CẢNH BÁO: Không thể đồng bộ lại rclone.conf lên GitHub (bỏ qua, upload ROM vẫn thành công): {e}")
PYEOF
}

cmd_upload() {
    ensure_rclone_installed

    local ACTIVE_CONF
    ACTIVE_CONF="$(find_active_conf)"
    if [ -z "$ACTIVE_CONF" ]; then
        echo "LỖI: Không tìm thấy rclone.conf! Hãy chạy 'sudo -E bash uploadROM.sh setup ...' trước."
        exit 1
    fi

    shopt -s nullglob
    local ZIP_FILES=("$OUT_DIR"/*.zip)
    shopt -u nullglob

    if [ ${#ZIP_FILES[@]} -eq 0 ]; then
        echo "LỖI: Không tìm thấy file .zip thành phẩm nào trong $OUT_DIR để upload!"
        exit 1
    fi

    # Tự động xác định remote & thư mục đích (mặc định: Lucky08 trên remote đầu tiên)
    local REQUESTED_DEST="${1:-${RCLONE_DEST:-Lucky08}}"
    local REMOTES
    REMOTES=$(rclone --config "$ACTIVE_CONF" listremotes)
    local FIRST_REMOTE
    FIRST_REMOTE=$(printf '%s\n' "$REMOTES" | awk 'NR==1{print}')

    if [ -z "$FIRST_REMOTE" ]; then
        echo "LỖI: Không tìm thấy remote nào trong $ACTIVE_CONF!"
        exit 1
    fi

    local FINAL_DEST=""
    if [[ "$REQUESTED_DEST" == *:* ]]; then
        local REQ_REMOTE="${REQUESTED_DEST%%:*}:"
        local REQ_PATH="${REQUESTED_DEST#*:}"
        if printf '%s\n' "$REMOTES" | grep -xF "$REQ_REMOTE" >/dev/null; then
            FINAL_DEST="${REQ_REMOTE}${REQ_PATH}"
        else
            echo "-> Remote '${REQ_REMOTE}' không có trong rclone.conf, tự động chuyển sang '${FIRST_REMOTE}'."
            FINAL_DEST="${FIRST_REMOTE}${REQ_PATH}"
        fi
    else
        FINAL_DEST="${FIRST_REMOTE}${REQUESTED_DEST}"
    fi

    echo "=== Đảm bảo thư mục đích tồn tại trên Cloud: $FINAL_DEST ==="
    rclone --config "$ACTIVE_CONF" mkdir "$FINAL_DEST"

    echo "=== Đang upload ROM lên $FINAL_DEST ==="
    ls -lh "${ZIP_FILES[@]}"

    for zfile in "${ZIP_FILES[@]}"; do
        local BASENAME
        BASENAME="$(basename "$zfile")"
        echo "-> Upload: $BASENAME"
        rclone --config "$ACTIVE_CONF" copy "$zfile" "$FINAL_DEST" \
            --stats=10s \
            --stats-one-line \
            --transfers=4 \
            --retries=5 \
            --low-level-retries=10 \
            --drive-chunk-size=64M

        local LINK
        LINK=$(rclone --config "$ACTIVE_CONF" link "${FINAL_DEST%/}/${BASENAME}" 2>/dev/null || true)
        if [ -n "$LINK" ]; then
            echo "-> Link tải: $LINK"
        fi
    done

    sync_refreshed_token_if_changed "$ACTIVE_CONF"
    rm -f "$STATE_FILE"
    echo "=== Upload ROM thành công! ==="
}

case "${1:-upload}" in
    setup)
        shift
        cmd_setup "$@"
        ;;
    upload)
        shift || true
        cmd_upload "$@"
        ;;
    *)
        # Cho phép truyền trực tiếp thư mục đích: bash uploadROM.sh gdrive:ROM/Lucky08
        cmd_upload "$@"
        ;;
esac
