-- Example wiring for ~/.hammerspoon/init.lua.
-- No symlink needed: the line below points package.path straight at the repo
-- (orchard/tools/dev/hammerspoon; set ORCHARD_HOME if it isn't ~/orchard). Append these two lines to your real init.lua and
-- pick "Reload Config" in the Hammerspoon menu.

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
