# macOS (Apple Silicon) commands

Each recipe: **Task → Command → Example → Notes**. This machine is a MacBook Air M2 (arm64), zsh, Homebrew.

## Show macOS version and build
Command: `sw_vers`
Example: `sw_vers`
Notes: prints ProductName, ProductVersion, BuildVersion. `uname -a` shows the Darwin kernel; `uname -m` = `arm64`.

## Hardware / chip / RAM / cores
Command: `sysctl -n machdep.cpu.brand_string hw.ncpu hw.memsize`
Example: `sysctl -n hw.memsize` (bytes of RAM)
Notes: `system_profiler SPHardwareDataType` gives a full human-readable hardware report (slower).

## Battery status and health
Command: `pmset -g batt`
Example: `pmset -g batt`
Notes: shows charge %, charging/discharging, time remaining. Battery health/condition: `system_profiler SPPowerDataType`.

## Prevent the Mac from sleeping during a long task
Command: `caffeinate -i <cmd>` or just `caffeinate` in another shell
Example: `caffeinate -i make build`
Notes: `-i` prevents idle sleep, `-d` keeps display awake. It does NOT reduce power; it only blocks sleep.

## Homebrew: search / install / info / list
Command: `brew search <x>` · `brew install <pkg>` (mutating) · `brew info <pkg>` · `brew list`
Example: `brew info ffmpeg`
Notes: `brew outdated` shows upgradable; `brew upgrade` updates all (mutating). On Apple Silicon brew lives in `/opt/homebrew`.

## See what is using / listening on a port (read-only)
Command: `lsof -i :<port>`
Example: `lsof -i :11434`
Notes: this only SHOWS the process — it does not stop anything. `lsof -nP -iTCP:<port> -sTCP:LISTEN` shows just the listener. This is the right command for "what's using port X".

## Free / kill whatever is on a port (mutating — asks first)
Command: `kill <pid>` (get the pid from `lsof -i :<port>` first) or `dev kill_port <port>`
Example: `dev kill_port 3000`
Notes: only after you've identified the process with `lsof`. `kill -9 <pid>` only if it won't stop. `dev kill_port` is the user's shortcut.

## Disks and volumes
Command: `diskutil list` (read) · `df -h` (free space)
Example: `df -h`
Notes: `diskutil info <disk>` for details. Never run `diskutil erase*`/`reformat` unless explicitly intended — destructive.

## Spotlight file search (fast, indexed)
Command: `mdfind '<query>'` · scoped: `mdfind -onlyin <dir> '<query>'`
Example: `mdfind -onlyin ~/projects "package.json"`
Notes: uses the Spotlight index; much faster than `find` over large trees.

## Manage background services / launch agents
Command: `launchctl list | grep <name>`
Example: `launchctl list | grep ollama`
Notes: user agents live in `~/Library/LaunchAgents`. The user prefers NO auto-start services — do not add launch agents without asking.

## Network info
Command: `ipconfig getifaddr en0` (local IP) · `networksetup -listallhardwareports`
Example: `ipconfig getifaddr en0`
Notes: public IP: `curl -s ifconfig.me` (network call — confirm first). `networksetup` can change settings (mutating).

## Clipboard
Command: `pbcopy` (copy stdin) · `pbpaste` (print clipboard)
Example: `pbpaste | wc -l`
Notes: `echo hi | pbcopy` puts "hi" on the clipboard.

## Open a file/app/URL in the GUI
Command: `open <path|url>` · `open -a "<App>" <file>`
Example: `open ~/projects/my-app`
Notes: `open .` opens the current folder in Finder.
