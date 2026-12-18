-- dev-hud: glass-style HUD overlay for the `dev` CLI.
--
-- Toggle hotkey:   Cmd+Ctrl+J  (change M.hotkey below)
-- While visible:   ⌘Esc / hotkey -> hide
--                  ⌘R            -> force refresh
--                  ⌘1..⌘9        -> toggle the Nth service
--                  click row     -> toggle that service / copy PID
--
-- Data source: `dev context` (single JSON blob with services, ports,
-- dirty_repos, system). The HUD never blocks: every CLI call goes through
-- hs.task asynchronously.

local M = {}

M.hotkey      = { mods = {"cmd", "ctrl"}, key = "j" }
-- Prefer the dev.sh this file ships next to (tools/dev/dev.sh) so the HUD drives
-- the matching CLI; fall back to the installed link if this file was copied out.
local here    = (debug.getinfo(1, "S").source or ""):match("^@(.*)/[^/]*$")
M.devBin      = (here and hs.fs.pathToAbsolute(here .. "/../dev.sh"))
                or (os.getenv("HOME") .. "/.local/bin/dev")
M.refreshSecs = 5
M.width       = 640
M.height      = 460

local canvas, hotkey, modalKeys, refreshTimer
local state = { services = {}, serviceOrder = {}, ports = {}, dirty = {}, system = {}, error = nil }
local visible = false
local inFlight = false   -- a `dev context` task is currently running
local refreshGen = 0     -- bumped on every refresh; stale callbacks are discarded

-- ---------- helpers ---------------------------------------------------------

local function runDev(args, onDone)
  local task = hs.task.new(M.devBin, function(exitCode, stdOut, stdErr)
    if onDone then onDone(exitCode, stdOut or "", stdErr or "") end
  end, args)
  if not task then
    state.error = "dev CLI not found at " .. M.devBin
    if canvas and visible then draw() end
    return false
  end
  -- hs.task inherits the sparse GUI launchd PATH, so `dev` (and the docker/brew
  -- calls it shells out to) can't be found. Construct an explicit environment.
  local home = os.getenv("HOME")
  local path = home .. "/.local/bin:/opt/homebrew/bin:/usr/local/bin:" ..
    (os.getenv("PATH") or "/usr/bin:/bin:/usr/sbin:/sbin")
  task:setEnvironment({ PATH = path, HOME = home })
  if not task:start() then
    state.error = "dev CLI not found at " .. M.devBin
    if canvas and visible then draw() end
    return false
  end
  return true
end

local function refresh()
  if inFlight then return end   -- don't pile up overlapping `dev context` runs
  refreshGen = refreshGen + 1
  local myGen = refreshGen
  inFlight = true
  local started = runDev({ "context" }, function(code, out, err)
    inFlight = false
    if myGen ~= refreshGen then return end  -- a newer refresh already superseded us
    if code ~= 0 or out == "" then
      state.error = "couldn't read dev state"
      if canvas and visible then draw() end
      return
    end
    local ok, parsed = pcall(hs.json.decode, out)
    if not ok or type(parsed) ~= "table" then
      state.error = "couldn't parse dev context"
      if canvas and visible then draw() end
      return
    end
    state.error = nil
    state.services = parsed.services or {}
    state.serviceOrder = {}
    for name, _ in pairs(state.services) do
      table.insert(state.serviceOrder, name)
    end
    table.sort(state.serviceOrder)
    state.ports = parsed.ports or {}
    state.dirty = parsed.dirty_repos or {}
    state.system = parsed.system or {}
    if canvas and visible then draw() end
  end)
  if not started then inFlight = false end  -- task never started; callback won't fire
end

local function toggleService(name)
  if not name or not state.services[name] then return end
  local verb = (state.services[name] == "on") and "stop" or "start"
  -- optimistic flip so the UI feels immediate; real state lands on next refresh
  state.services[name] = (verb == "start") and "on" or "off"
  if canvas and visible then draw() end
  runDev({ verb, name }, function() refresh() end)
end

local function copyToClipboard(text)
  hs.pasteboard.setContents(tostring(text))
  hs.alert.show("copied: " .. tostring(text), 0.6)
end

-- ---------- drawing ---------------------------------------------------------

local COLOR_BG     = { red = 0.07, green = 0.07, blue = 0.09, alpha = 0.86 }
local COLOR_BORDER = { white = 1, alpha = 0.08 }
local COLOR_CARD   = { white = 1, alpha = 0.04 }
local COLOR_TEXT   = { white = 0.92, alpha = 1 }
local COLOR_MUTED  = { white = 0.55, alpha = 1 }
local COLOR_ON     = { red = 0.38, green = 0.85, blue = 0.45, alpha = 1 }
local COLOR_OFF    = { red = 0.92, green = 0.36, blue = 0.36, alpha = 1 }
local COLOR_ACCENT = { red = 0.55, green = 0.78, blue = 1.0, alpha = 1 }

local function textElem(text, x, y, w, h, color, size, weight, align)
  return {
    type = "text",
    text = text,
    frame = { x = x, y = y, w = w, h = h },
    textColor = color or COLOR_TEXT,
    textSize = size or 13,
    textFont = ".AppleSystemUIFont",
    textAlignment = align or "left",
  }
end

function draw()
  if not canvas then return end
  canvas:replaceElements()

  -- backdrop
  canvas[1] = {
    type = "rectangle",
    action = "fill",
    fillColor = COLOR_BG,
    roundedRectRadii = { xRadius = 14, yRadius = 14 },
  }
  canvas[2] = {
    type = "rectangle",
    action = "stroke",
    strokeColor = COLOR_BORDER,
    strokeWidth = 1,
    roundedRectRadii = { xRadius = 14, yRadius = 14 },
  }

  -- title
  canvas[#canvas + 1] = textElem("dev", 22, 16, 200, 22, COLOR_TEXT, 18, nil, "left")
  canvas[#canvas + 1] = textElem("Cmd+Ctrl+J to toggle  ·  ⌘Esc to close  ·  ⌘R to refresh  ·  ⌘1-9 toggle service",
    22, 38, M.width - 44, 16, COLOR_MUTED, 11)

  if state.error then
    canvas[#canvas + 1] = textElem(state.error, 22, M.height/2 - 8, M.width - 44, 20, COLOR_OFF, 13, nil, "center")
    return
  end

  local cardW = (M.width - 22 * 3) / 2
  local cardH = (M.height - 70 - 22 * 2) / 2
  local col1, col2 = 22, 22 + cardW + 22
  local row1, row2 = 66, 66 + cardH + 22

  local function card(x, y, w, h, title)
    canvas[#canvas + 1] = {
      type = "rectangle",
      action = "fill",
      fillColor = COLOR_CARD,
      frame = { x = x, y = y, w = w, h = h },
      roundedRectRadii = { xRadius = 10, yRadius = 10 },
    }
    canvas[#canvas + 1] = textElem(title, x + 14, y + 10, w - 28, 16, COLOR_MUTED, 10, nil, "left")
  end

  -- services card
  card(col1, row1, cardW, cardH, "SERVICES")
  local sy = row1 + 32
  for i, name in ipairs(state.serviceOrder) do
    if i > 9 then break end
    local on = state.services[name] == "on"
    canvas[#canvas + 1] = {
      type = "circle",
      action = "fill",
      fillColor = on and COLOR_ON or COLOR_OFF,
      center = { x = col1 + 20, y = sy + 8 },
      radius = 4,
    }
    canvas[#canvas + 1] = textElem(tostring(i), col1 + cardW - 28, sy, 16, 16, COLOR_MUTED, 10, nil, "right")
    -- clickable row
    local rowId = "svc:" .. name
    canvas[#canvas + 1] = {
      id = rowId,
      type = "rectangle",
      action = "fill",
      fillColor = { white = 1, alpha = 0.001 }, -- invisible hit target
      frame = { x = col1 + 8, y = sy - 2, w = cardW - 16, h = 22 },
      trackMouseDown = true,
    }
    canvas[#canvas + 1] = textElem(name, col1 + 32, sy, cardW - 64, 18, COLOR_TEXT, 13)
    sy = sy + 22
  end

  -- ports card
  card(col2, row1, cardW, cardH, "PORTS")
  local py = row1 + 32
  local shown = 0
  for _, p in ipairs(state.ports) do
    if shown >= 8 then break end
    local label = string.format("%s", p.project or "?")
    canvas[#canvas + 1] = textElem(label, col2 + 14, py, cardW - 130, 18, COLOR_TEXT, 13)
    canvas[#canvas + 1] = textElem(tostring(p.port), col2 + cardW - 110, py, 50, 18, COLOR_ACCENT, 13, nil, "right")
    local pidId = "pid:" .. tostring(p.pid)
    canvas[#canvas + 1] = {
      id = pidId,
      type = "rectangle",
      action = "fill",
      fillColor = { white = 1, alpha = 0.001 },
      frame = { x = col2 + cardW - 56, y = py - 2, w = 46, h = 22 },
      trackMouseDown = true,
    }
    canvas[#canvas + 1] = textElem(tostring(p.pid), col2 + cardW - 56, py, 46, 18, COLOR_MUTED, 12, nil, "right")
    py = py + 22
    shown = shown + 1
  end
  if shown == 0 then
    canvas[#canvas + 1] = textElem("no active ports", col2 + 14, py, cardW - 28, 18, COLOR_MUTED, 12)
  end

  -- dirty repos card
  card(col1, row2, cardW, cardH, "DIRTY REPOS")
  local dy = row2 + 32
  if #state.dirty == 0 then
    canvas[#canvas + 1] = textElem("all clean", col1 + 14, dy, cardW - 28, 18, COLOR_MUTED, 12)
  else
    for i, repo in ipairs(state.dirty) do
      if i > 7 then break end
      canvas[#canvas + 1] = {
        type = "circle",
        action = "fill",
        fillColor = COLOR_OFF,
        center = { x = col1 + 20, y = dy + 8 },
        radius = 3,
      }
      canvas[#canvas + 1] = textElem(repo, col1 + 32, dy, cardW - 48, 18, COLOR_TEXT, 13)
      dy = dy + 22
    end
  end

  -- system card
  card(col2, row2, cardW, cardH, "SYSTEM")
  local yy = row2 + 32
  local rows = {
    { "cpu",  state.system.cpu  or "-" },
    { "mem",  state.system.mem  or "-" },
    { "disk", state.system.disk or "-" },
  }
  for _, r in ipairs(rows) do
    canvas[#canvas + 1] = textElem(r[1], col2 + 14, yy, 40, 18, COLOR_MUTED, 11)
    canvas[#canvas + 1] = textElem(r[2], col2 + 56, yy, cardW - 70, 18, COLOR_TEXT, 11)
    yy = yy + 22
  end
end

-- ---------- show/hide -------------------------------------------------------

local function startTimer()
  if refreshTimer then refreshTimer:stop() end
  refreshTimer = hs.timer.doEvery(M.refreshSecs, refresh)
end

local function stopTimer()
  if refreshTimer then refreshTimer:stop(); refreshTimer = nil end
end

local function ensureCanvas()
  if canvas then return end
  local screen = hs.screen.mainScreen():frame()
  local x = screen.x + (screen.w - M.width) / 2
  local y = screen.y + (screen.h - M.height) / 2
  canvas = hs.canvas.new({ x = x, y = y, w = M.width, h = M.height })
  canvas:level("floating")
  canvas:behavior({ "canJoinAllSpaces", "stationary" })
  canvas:mouseCallback(function(_, event, id)
    if event ~= "mouseDown" then return end
    if type(id) == "string" then
      if id:sub(1, 4) == "svc:" then
        toggleService(id:sub(5))
      elseif id:sub(1, 4) == "pid:" then
        copyToClipboard(id:sub(5))
      end
    end
  end)
end

local function bindModal()
  modalKeys = hs.hotkey.modal.new()
  -- The modal is entered whenever the HUD is visible (M.show → modalKeys:enter)
  -- and the canvas never takes keyboard focus, so every bound key is captured
  -- GLOBALLY while the HUD is up. Gate ALL of them behind cmd so plain typing in
  -- the focused app isn't swallowed — a bare "r" would eat every 'r' you type,
  -- and a bare Esc would eat every Escape (vim, dialogs). (Trade-off: cmd+r and
  -- cmd+<digit> are shadowed while the HUD is visible, same as the toggles below.)
  modalKeys:bind({"cmd"}, "escape", function() M.hide() end)
  modalKeys:bind({"cmd"}, "r", function() refresh() end)
  for i = 1, 9 do
    modalKeys:bind({"cmd"}, tostring(i), function()
      local name = state.serviceOrder[i]
      if name then toggleService(name) end
    end)
  end
end

function M.show()
  ensureCanvas()
  if not modalKeys then bindModal() end
  visible = true
  -- recompute centering every show so a display/resolution change doesn't
  -- leave the HUD stranded off-screen (ensureCanvas only runs once).
  local screen = hs.screen.mainScreen():frame()
  canvas:frame({
    x = screen.x + (screen.w - M.width) / 2,
    y = screen.y + (screen.h - M.height) / 2,
    w = M.width,
    h = M.height,
  })
  canvas:show()
  modalKeys:enter()
  refresh()
  startTimer()
end

function M.hide()
  visible = false
  stopTimer()
  if canvas then canvas:hide() end
  if modalKeys then modalKeys:exit() end
end

function M.toggle()
  if visible then M.hide() else M.show() end
end

-- ---------- init ------------------------------------------------------------

function M.start()
  if hotkey then hotkey:delete() end
  hotkey = hs.hotkey.bind(M.hotkey.mods, M.hotkey.key, M.toggle)
end

M.start()

return M
