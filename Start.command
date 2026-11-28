#!/bin/bash
# Finder supplies a minimal PATH. Select the Homebrew prefix for this Mac.
set -eo pipefail
cd "$(dirname "$0")"
if [[ "$(uname -s)" != Darwin ]]; then
    echo "Open this application on a Mac." >&2
    exit 1
fi
case "$(uname -m)" in
    arm64) prefix=/opt/homebrew ;;
    x86_64) prefix=/usr/local ;;
    *) echo "Unsupported Mac architecture." >&2; exit 1 ;;
esac
export PATH="$prefix/opt/ffmpeg-full/bin:$prefix/opt/yt-dlp/bin:$prefix/bin:$prefix/sbin:/usr/bin:/bin:/usr/sbin:/sbin"
brew="$prefix/bin/brew"
python="$prefix/bin/python3.13"
support="$HOME/Library/Application Support/Media Team YT Downloader"
runtime="$support/runtime-$(uname -m)"
stamp="$runtime/requirements.installed"

tools_ready() {
    command -v ffprobe >/dev/null && command -v deno >/dev/null || return 1
    local codecs
    codecs="$(ffmpeg -hide_banner -encoders 2>/dev/null)" || return 1
    [[ "$codecs" == *libopencore_amrnb* && "$codecs" == *libx264* && "$codecs" == *libmp3lame* ]]
}

runtime_ready() {
    [[ -x "$python" && -x "$runtime/bin/python" && -x "$prefix/opt/yt-dlp/bin/yt-dlp" ]] &&
        tools_ready && cmp -s requirements.txt "$stamp" &&
        "$runtime/bin/python" -c 'import tkinter, customtkinter, PIL, yt_dlp' >/dev/null 2>&1
}

if ! runtime_ready; then
    if [[ "${1:-}" == "--finder" ]]; then
        # Homebrew can request a password or the Command Line Tools on first use.
        exec /usr/bin/open -a Terminal "$PWD/Start.command"
    fi
    echo "Setting up Media Team YT Downloader for this Mac..."
    if [[ ! -x "$brew" ]]; then
        installer="$(mktemp -t media-team-homebrew)"
        trap 'rm -f "$installer"' EXIT
        curl --fail --show-error --silent --location https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh -o "$installer"
        /bin/bash "$installer"
        rm -f "$installer"
        trap - EXIT
    fi
    formulas=()
    [[ -x "$python" ]] || formulas+=(python@3.13)
    if [[ ! -x "$python" ]] || ! "$python" -c 'import tkinter' >/dev/null 2>&1; then
        formulas+=(python-tk@3.13)
    fi
    [[ -x "$prefix/opt/yt-dlp/bin/yt-dlp" ]] || formulas+=(yt-dlp)
    command -v deno >/dev/null || formulas+=(deno)
    codecs="$(ffmpeg -hide_banner -encoders 2>/dev/null || true)"
    if ! command -v ffprobe >/dev/null || [[ "$codecs" != *libopencore_amrnb* ||
        "$codecs" != *libx264* || "$codecs" != *libmp3lame* ]]; then
        formulas+=(ffmpeg-full)
    fi
    if (( ${#formulas[@]} )); then
        "$brew" install "${formulas[@]}"
    fi
    hash -r
    ffprobe -version >/dev/null
    codecs="$(ffmpeg -hide_banner -encoders)"
    for encoder in libopencore_amrnb libx264 libmp3lame; do
        if [[ "$codecs" != *"$encoder"* ]]; then
            echo "FFmpeg is missing $encoder. Check your Homebrew ffmpeg-full installation." >&2
            exit 1
        fi
    done
    mkdir -p "$support"
    "$python" -m venv "$runtime"
    "$runtime/bin/python" -m pip install --disable-pip-version-check -r requirements.txt
    "$runtime/bin/python" -c 'import tkinter, customtkinter, PIL, yt_dlp'
    cp requirements.txt "$stamp"
fi
exec "$runtime/bin/python" "$PWD/main.py"
