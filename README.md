# Media Team YT Downloader for macOS

Download individual YouTube videos and playlists from a Mac. This edition starts from commit `176e9180` of the Windows project and uses Apple VideoToolbox for hardware H.264 encoding.

## Open on a Mac

1. Unzip **Media-Team-YT-Downloader-macOS.zip**, move **Media Team YT Downloader.app** to Applications, and double-click it.
2. On first launch, Terminal shows setup progress and any Homebrew or Apple Command Line Tools prompts. Keep it open until the app starts. First setup requires internet and may need a Mac administrator password.
3. On subsequent launches the app opens directly from Finder. If setup was interrupted, open the app again.

The bundle uses the native Homebrew installation for your architecture (Apple silicon or Intel). Use a macOS version supported by Homebrew and the required formulas. Python 3.13 with Tk, yt-dlp, Deno, and FFmpeg/FFprobe are made available to the app. Setup installs Homebrew's **ffmpeg-full** if the available build lacks the required codecs, including AMR-NB for keypad phones. Python libraries live in an architecture-specific environment under `~/Library/Application Support/Media Team YT Downloader/`.

This is a personal, unsigned build. If macOS asks you to approve it, use the app-specific **Open Anyway** option in **System Settings → Privacy & Security** after the first open attempt. If your Mac restricts unsigned apps, run the source launcher below.

## Download and export

- **Single Video** — Fetch the link, choose quality and output, then click **Download**. The link and preview clear, and your destination and export settings stay selected. Downloads go into the selected base folder's `videos/` subfolder. **Open folder** opens the job's output in Finder.
- **Playlist** — Fetch a playlist, select videos individually, by range or by search, then choose the quality ceiling and number of parallel downloads. Failed items can be retried.
- **Output** — Choose the original, Premiere-ready H.264 MP4, MP3, 3GP, 3G2, or all four exports from one download. Selecting MP3 in Format or Quality updates the other control. MP3-only exports use 192 kbps.
- **Queue** — A compatible H.264 MP4 completes after download. Jobs that need conversion use Apple VideoToolbox for H.264 when available, with a libx264 CPU fallback. A CPU mobile export can run beside a hardware MP4 conversion while the next download proceeds. **Cancel active** stops one active job, preferring conversion.
- **Updates and cookies** — The sidebar updates Homebrew's yt-dlp. Both tabs support a Netscape-format cookies file for videos that require your signed-in session.

## Run from source

Double-click `Start.command` in the project folder. Alternatively, open Terminal in that folder and run `bash Start.command`. Both the source launcher and the Finder app use the same setup and settings.

## Build and test

Run `python3 macos/build.py` to produce the app ZIP in `dist/`. The bundle contains the application source and a Finder launcher. Native tools are installed on the target Mac during first setup.

With the project requirements installed, run `python3 -m unittest discover -s tests -v`. Runtime logs are saved in `~/.media_team_yt_downloader/logs/app.log`.
