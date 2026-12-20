-- Example wiring for ~/.hammerspoon/init.lua.
-- No symlink needed: the line below points package.path straight at the repo
-- (orchard/tools/dev/hammerspoon). If your clone isn't at ~/orchard, edit the
-- path below: Hammerspoon is a GUI app and doesn't see variables exported in your
-- shell rc, so ORCHARD_HOME only takes effect if set with `launchctl setenv`.
-- Append these lines to your real init.lua and pick "Reload Config" in the
-- Hammerspoon menu.

local orchard = os.getenv("ORCHARD_HOME") or (os.getenv("HOME") .. "/orchard")
package.path = package.path .. ";" .. orchard .. "/tools/dev/hammerspoon/?.lua"
require("dev-hud")

-- Optional: override defaults before calling start.
--
--   local hud = require("dev-hud")
--   hud.hotkey      = { mods = {"cmd", "alt"}, key = "space" }
--   hud.refreshSecs = 3
--   hud.devBin      = "/opt/homebrew/bin/dev"
--   hud.start()
