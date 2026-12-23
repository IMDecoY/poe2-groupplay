-- minimal ASCII-ish shim of luautf8 for headless PoB
local M = {}
M.find = string.find; M.gsub = string.gsub; M.match = string.match
M.reverse = string.reverse; M.sub = string.sub; M.len = string.len
function M.next(s, i) i = (i or 0) + 1; if i > #s then return nil end; return i, s:byte(i) end
return M
