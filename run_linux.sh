#!/usr/bin/env bash
# ECU-ALM Linux 원샷 실행기
# 터미널에서:  bash run_linux.sh
# 또는:        chmod +x run_linux.sh && ./run_linux.sh

set -e
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

echo ""
echo "╔══════════════════════════════════════════╗"
echo "║   ECU-ALM  v0.3  ASPICE PAM 4.0         ║"
echo "║   요구사항 관리 도구 — 시작 중...        ║"
echo "╚══════════════════════════════════════════╝"
echo ""

# ── Python 확인 ──────────────────────────────────────
# 순서: ECUALM_PYTHON 환경변수 → PATH 의 python3.x / python3 / python → 흔한 설치 위치
ok() { "$1" -c "import sys; sys.exit(0 if sys.version_info >= (3,9) else 3)" >/dev/null 2>&1; }
PYTHON=""
OLDVER=""
for candidate in ${ECUALM_PYTHON:+"$ECUALM_PYTHON"} python3.14 python3.13 python3.12 python3.11 python3.10 python3.9 python3 python "$HOME/.pyenv/shims/python3" /usr/local/bin/python3* /usr/bin/python3*; do
    [ -n "$candidate" ] || continue
    command -v "$candidate" >/dev/null 2>&1 || [ -x "$candidate" ] || continue
    if ok "$candidate"; then
        PYTHON="$candidate"
        break
    elif [ -z "$OLDVER" ]; then
        OLDVER="$("$candidate" -c "import sys; print(sys.version.split()[0])" 2>/dev/null || true)"
    fi
done

if [ -z "$PYTHON" ]; then
    if [ -n "$OLDVER" ]; then
        echo "❌  Python $OLDVER 이 있지만 ECU-ALM 은 Python 3.9 이상이 필요합니다."
    else
        echo "❌  Python 3.9 이상을 찾지 못했습니다."
    fi
    echo ""
    echo "   설치 방법:"
    echo "   Ubuntu/Debian:  sudo apt install python3 python3-venv"
    echo "   Fedora:         sudo dnf install python3"
    echo "   다른 위치에 설치돼 있으면:  export ECUALM_PYTHON=/경로/python3  후 다시 실행"
    echo ""
    exit 1
fi

echo "✅  $($PYTHON --version) 확인됨"

# ── venv 생성 / 재사용 ───────────────────────────────
VENV="$DIR/.venv"
if [ -d "$VENV" ] && ! "$VENV/bin/python" -c "import sys" >/dev/null 2>&1; then
    echo "   .venv 가 더 이상 동작하지 않아 다시 만듭니다 (Python 이 옮겨졌거나 업데이트됨)"
    rm -rf "$VENV"
fi
if [ ! -f "$VENV/bin/activate" ]; then
    echo "   가상환경 생성 중..."
    "$PYTHON" -m venv "$VENV"
fi

VPY="$VENV/bin/python"

# ── 패키지 설치 ──────────────────────────────────────
# 프로그램은 이 폴더에서 바로 실행하고 라이브러리만 설치합니다 (구버전 pip 도 동작).
if ! "$VPY" -c "import docx, pdfplumber, pymupdf, openpyxl, PIL" &>/dev/null || ! cmp -s "$DIR/requirements.txt" "$VENV/requirements.installed"; then
    echo "   라이브러리 설치 중 (최초 1회 또는 업데이트 후)..."
    "$VPY" -m pip install --disable-pip-version-check -q --retries 0 --timeout 10 --upgrade pip >/dev/null 2>&1 || true
    if ! "$VPY" -m pip install --disable-pip-version-check -q --retries 2 --timeout 30 -r "$DIR/requirements.txt" >"$VENV/pip-install.log" 2>&1; then
        echo "❌  라이브러리 설치 실패. pip 마지막 출력:"
        tail -n 15 "$VENV/pip-install.log"
        if grep -qiE "CERTIFICATE_VERIFY_FAILED|SSLError" "$VENV/pip-install.log"; then
            echo "   회사망이 인증서를 바꾸고 있습니다:  $VPY -m pip config set global.trusted-host \"pypi.org files.pythonhosted.org\""
        elif grep -qiE "ProxyError|Max retries|Could not fetch|ConnectTimeout|NewConnectionError|Temporary failure|No matching distribution" "$VENV/pip-install.log"; then
            echo "   pypi.org 에 연결하지 못했습니다. 프록시가 필요하면:  export HTTPS_PROXY=http://프록시:포트"
        fi
        exit 1
    fi
    cp "$DIR/requirements.txt" "$VENV/requirements.installed"
    echo "✅  설치 완료"
else
    echo "✅  라이브러리 이미 설치됨"
fi

# ── 브라우저 자동 열기 ───────────────────────────────
(sleep 2 && {
    if command -v xdg-open &>/dev/null; then
        xdg-open "http://localhost:8765"
    elif command -v gnome-open &>/dev/null; then
        gnome-open "http://localhost:8765"
    fi
}) &

echo ""
echo "🚀  서버 시작: http://localhost:8765"
echo "   종료하려면 Ctrl+C 를 누르세요."
echo ""

"$VPY" -m ecualm serve --host 127.0.0.1 --port 8765
