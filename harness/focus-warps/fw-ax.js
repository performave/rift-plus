// fw-ax.js -- the readings and the input that need the Accessibility grant.
//
//   /usr/bin/osascript -l JavaScript fw-ax.js <command> [args...]
//
// The guest grants Accessibility per binary path (docs/vm-harness.md, step 6),
// and a helper compiled for this harness has no grant of its own: the AX API
// refuses it and CGEventPost drops its events without a word. osascript has
// one, and JavaScript for Automation reaches the accessibility and
// CoreGraphics C APIs through its Objective-C bridge without sending a single
// Apple Event -- the thing that hangs inside a LaunchAgent. So the AX readings
// and every key or click this harness posts go through here, and `fw-probe`
// keeps the fast readings that need no grant (the pointer, the frontmost app).
//
// Commands (each prints one JSON value):
//   focus                     frontmost app, its focused and main window, the
//                             window holding the focused element, its windows
//   dock                      the Dock's tiles with their frames
//   key <code> [mods]         one key; mods is any of cmd,shift,alt,ctrl joined
//                             with +, each pressed and released as a hand does
//   cmdtab [n]                hold Command, Tab n times, release Command
//   click <x> <y>             left click
//   rclick <x> <y>            right click (opens a context menu)
//   clickkey <x> <y> <code> <mods> <gap_ms>   a click, then a key gap_ms later
//   clickcmdtab <x> <y> <gap_ms>              a click, then cmd-tab gap_ms later
//   glide <x0> <y0> <x1> <y1> [steps]         pointer travel with no button
ObjC.import("AppKit");
ObjC.import("CoreGraphics");
ObjC.bindFunction("AXUIElementCreateApplication", ["id", ["int"]]);
ObjC.bindFunction("AXUIElementCopyAttributeValue", ["int", ["id", "id", "id *"]]);
ObjC.bindFunction("AXUIElementSetMessagingTimeout", ["int", ["id", "float"]]);
ObjC.bindFunction("AXIsProcessTrusted", ["bool", []]);
ObjC.bindFunction("CFCopyDescription", ["id", ["id"]]);

function attr(el, name) {
  if (!el) return null;
  var r = Ref();
  return $.AXUIElementCopyAttributeValue(el, $(name), r) === 0 ? r[0] : null;
}
function str(el, name) {
  var v = attr(el, name);
  if (v === null || v === undefined) return "";
  var s = ObjC.unwrap(v);
  return typeof s === "string" ? s : "";
}
// An AXValue holding a point or a size only describes itself; reading the
// struct out would need a buffer the bridge cannot hand over.
function desc(v) { return v ? String(ObjC.unwrap($.CFCopyDescription(v))) : ""; }
function frame(el) {
  var p = desc(attr(el, "AXPosition")).match(/x:([-\d.]+) y:([-\d.]+)/);
  var s = desc(attr(el, "AXSize")).match(/w:([-\d.]+) h:([-\d.]+)/);
  if (!p || !s) return null;
  return [Math.round(+p[1]), Math.round(+p[2]), Math.round(+s[1]), Math.round(+s[2])];
}
function children(el) {
  var kids = attr(el, "AXChildren");
  var out = [];
  if (!kids) return out;
  for (var i = 0; i < kids.count; i++) out.push(kids.objectAtIndex(i));
  return out;
}
function describe(w) {
  if (!w) return null;
  var sheet = false;
  children(w).forEach(function (k) { if (str(k, "AXRole") === "AXSheet") sheet = true; });
  return {title: str(w, "AXTitle"), role: str(w, "AXRole"), subrole: str(w, "AXSubrole"),
          frame: frame(w), has_sheet: sheet};
}

function cmdFocus() {
  var out = {trusted: $.AXIsProcessTrusted()};
  var front = $.NSWorkspace.sharedWorkspace.frontmostApplication;
  if (!front || !front.processIdentifier) return out;
  var pid = front.processIdentifier;
  out.front = {pid: pid, name: ObjC.unwrap(front.localizedName) || "",
               bundle: ObjC.unwrap(front.bundleIdentifier) || ""};
  var app = $.AXUIElementCreateApplication(pid);
  $.AXUIElementSetMessagingTimeout(app, 0.5);
  out.focused = describe(attr(app, "AXFocusedWindow"));
  out.main = describe(attr(app, "AXMainWindow"));
  // The window that holds the focused element: inside a sheet this is the
  // sheet, inside a panel the panel -- where the keyboard actually goes.
  var el = attr(app, "AXFocusedUIElement");
  out.element_window = describe(el ? attr(el, "AXWindow") : null);
  out.element_role = el ? str(el, "AXRole") : "";
  var wins = attr(app, "AXWindows");
  out.windows = [];
  if (wins) for (var i = 0; i < wins.count; i++) out.windows.push(describe(wins.objectAtIndex(i)));
  return out;
}

function cmdDock() {
  var docks = $.NSRunningApplication.runningApplicationsWithBundleIdentifier("com.apple.dock");
  if (!docks || docks.count === 0) return [];
  var dock = $.AXUIElementCreateApplication(docks.objectAtIndex(0).processIdentifier);
  $.AXUIElementSetMessagingTimeout(dock, 1.0);
  var tiles = [];
  children(dock).forEach(function (list) {
    if (str(list, "AXRole") !== "AXList") return;
    children(list).forEach(function (t) {
      tiles.push({title: str(t, "AXTitle"), subrole: str(t, "AXSubrole"), frame: frame(t)});
    });
  });
  return tiles;
}

// ---------------------------------------------------------------- input
//
// Every modifier is pressed and released with a FlagsChanged event of its
// own. A key posted with flags but no FlagsChanged latches the synthetic
// modifier state (docs/tracing.md), and the app switcher commits only when it
// sees Command come up.
var MODS = [["cmd", $.kCGEventFlagMaskCommand, 55], ["shift", $.kCGEventFlagMaskShift, 56],
            ["alt", $.kCGEventFlagMaskAlternate, 58], ["ctrl", $.kCGEventFlagMaskControl, 59]];

function post(e) { $.CGEventPost($.kCGHIDEventTap, e); }
function flags(code, mask) {
  var e = $.CGEventCreateKeyboardEvent($(), code, true);
  $.CGEventSetType(e, $.kCGEventFlagsChanged);
  $.CGEventSetFlags(e, mask);
  post(e);
}
function keyEvent(code, down, mask) {
  var e = $.CGEventCreateKeyboardEvent($(), code, down);
  $.CGEventSetFlags(e, mask);
  post(e);
}
function key(code, mods) {
  var mask = 0, held = [];
  MODS.forEach(function (m) {
    if (mods && mods.split("+").indexOf(m[0]) >= 0) {
      mask = mask | m[1];
      flags(m[2], mask);
      held.push(m);
      delay(0.015);
    }
  });
  var keyMask = mask;
  // A real arrow key also carries the keypad and fn flags, and the
  // space-switch shortcut does not fire without them (dtool.m).
  if (code >= 123 && code <= 126) keyMask = keyMask | $.kCGEventFlagMaskNumericPad | $.kCGEventFlagMaskSecondaryFn;
  keyEvent(code, true, keyMask);
  delay(0.03);
  keyEvent(code, false, keyMask);
  delay(0.015);
  held.reverse().forEach(function (m) {
    mask = mask & ~m[1];
    flags(m[2], mask);
    delay(0.015);
  });
}
function cmdtab(n, fast) {
  var cmd = $.kCGEventFlagMaskCommand;
  flags(55, cmd);
  if (!fast) delay(0.02);
  for (var i = 0; i < n; i++) {
    keyEvent(48, true, cmd);
    if (!fast) delay(0.03);
    keyEvent(48, false, cmd);
    if (!fast) delay(0.12);
  }
  // Held a beat, as a hand does; the switch commits on the release. Fast,
  // the release follows at once: the switch then lands well inside the
  // half second after a click that the click-then-key case is about, which
  // with the guest's stretched delays it otherwise missed by 40 ms.
  if (!fast) delay(0.15);
  flags(55, 0);
}
function mouse(type, x, y, button) {
  var e = $.CGEventCreateMouseEvent($(), type, $.CGPointMake(x, y), button);
  post(e);
}
// delay() under osascript in the guest sleeps three to four times what it is
// asked (a 16 ms step measured 50-70 ms), so the gaps here are asked small and
// the harness measures the real ones from the trace instead of trusting them.
function click(x, y, right) {
  mouse($.kCGEventMouseMoved, x, y, 0);
  delay(0.02);
  mouse(right ? $.kCGEventRightMouseDown : $.kCGEventLeftMouseDown, x, y, right ? 1 : 0);
  delay(0.03);
  mouse(right ? $.kCGEventRightMouseUp : $.kCGEventLeftMouseUp, x, y, right ? 1 : 0);
}
function glide(x0, y0, x1, y1, steps) {
  for (var i = 0; i <= steps; i++) {
    var t = i / steps;
    mouse($.kCGEventMouseMoved, x0 + (x1 - x0) * t, y0 + (y1 - y0) * t, 0);
    delay(0.016);
  }
}

function run(argv) {
  var cmd = argv[0] || "";
  var n = function (i) { return parseFloat(argv[i]); };
  if (cmd === "focus") return JSON.stringify(cmdFocus());
  if (cmd === "dock") return JSON.stringify(cmdDock());
  if (cmd === "key") { key(parseInt(argv[1]), argv[2] || ""); return JSON.stringify({posted: "key"}); }
  if (cmd === "cmdtab") { cmdtab(argv[1] ? parseInt(argv[1]) : 1); return JSON.stringify({posted: "cmdtab"}); }
  if (cmd === "click") { click(n(1), n(2), false); return JSON.stringify({posted: "click"}); }
  if (cmd === "rclick") { click(n(1), n(2), true); return JSON.stringify({posted: "rclick"}); }
  if (cmd === "clickkey") {
    click(n(1), n(2), false);
    delay(n(5) / 1000);
    key(parseInt(argv[3]), argv[4] || "");
    return JSON.stringify({posted: "clickkey"});
  }
  if (cmd === "clickcmdtab") {
    click(n(1), n(2), false);
    if (n(3) > 0) delay(n(3) / 1000);
    cmdtab(1, true);
    return JSON.stringify({posted: "clickcmdtab"});
  }
  if (cmd === "glide") {
    glide(n(1), n(2), n(3), n(4), argv[5] ? parseInt(argv[5]) : 20);
    return JSON.stringify({posted: "glide"});
  }
  return JSON.stringify({error: "unknown command " + cmd});
}
