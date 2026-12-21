# Deletes the saved "Claude" tab groups that Claude in Chrome leaves on the main Chrome's bookmarks bar.
# Chrome offers no API for saved groups (extensions cannot remove them), so this right-clicks each chip and
# picks "Delete group" from Chrome's own menu. It moves the mouse, so it refuses to run while another app
# (a game) holds the cursor, and it puts the cursor back afterwards.
#   powershell -ExecutionPolicy Bypass -File delete_claude_tab_groups.ps1 [-IncludeOpen] [-DryRun]
param([switch]$IncludeOpen, [switch]$DryRun, [int]$Max = 200)

Add-Type @'
using System; using System.Runtime.InteropServices;
public class W {
  [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
  [DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
  [DllImport("user32.dll")] public static extern bool GetCursorPos(out P p);
  [DllImport("user32.dll")] public static extern void mouse_event(uint f, uint x, uint y, uint d, UIntPtr e);
  [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
  [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
  [DllImport("user32.dll")] public static extern bool GetClipCursor(out R r);
  [DllImport("user32.dll")] public static extern int GetSystemMetrics(int i);
  [StructLayout(LayoutKind.Sequential)] public struct P { public int X; public int Y; }
  [StructLayout(LayoutKind.Sequential)] public struct R { public int L, T, Rr, B; }
}
'@
[W]::SetProcessDPIAware() | Out-Null
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$AE = [System.Windows.Automation.AutomationElement]; $TS = [System.Windows.Automation.TreeScope]
$CT = [System.Windows.Automation.ControlType]
function Cond($prop, $val) { New-Object System.Windows.Automation.PropertyCondition($prop, $val) }

function Test-CursorFree {
  $r = New-Object W+R; [W]::GetClipCursor([ref]$r) | Out-Null
  $vw = [W]::GetSystemMetrics(78); $vh = [W]::GetSystemMetrics(79)   # virtual screen size
  return (($r.Rr - $r.L) -ge ($vw - 2)) -and (($r.B - $r.T) -ge ($vh - 2))
}

function Get-MainBar {
  # The bookmarks-bar "Saved Tab Groups" strip of the main Chrome (not the SmartApply or test profiles).
  foreach ($w in $AE::RootElement.FindAll($TS::Children, (Cond $AE::ClassNameProperty 'Chrome_WidgetWin_1'))) {
    $p = Get-CimInstance Win32_Process -Filter "ProcessId=$($w.Current.ProcessId)"
    if ($p.CommandLine -match 'SmartApply|pytest|--user-data-dir') { continue }
    $bar = $w.FindFirst($TS::Descendants, (Cond $AE::ClassNameProperty 'SavedTabGroupBar'))
    if ($bar) { return @($w, $bar) }
  }
  return $null
}

function Get-ClaudeChips($bar) {
  $all = $bar.FindAll($TS::Children, (Cond $AE::ClassNameProperty 'SavedTabGroupButton'))
  $all | Where-Object { $_.Current.Name -match 'Claude group' -and ($IncludeOpen -or $_.Current.Name -match 'Closed') }
}

if (-not (Test-CursorFree)) { Write-Output "REFUSED: another app (a game?) is holding the mouse. Nothing done."; exit 2 }
$found = Get-MainBar
if (-not $found) { Write-Output "No saved tab groups bar found in the main Chrome."; exit 1 }
$win, $bar = $found
$chips = @(Get-ClaudeChips $bar)
Write-Output "Claude group chips on the bar now: $($chips.Count)"
if ($DryRun) { $chips | ForEach-Object { "  " + $_.Current.Name }; exit 0 }

$orig = New-Object W+P; [W]::GetCursorPos([ref]$orig) | Out-Null
$deleted = 0
try {
  for ($i = 0; $i -lt $Max; $i++) {
    if (-not (Test-CursorFree)) { Write-Output "STOPPED: the mouse got captured by another app."; break }
    $found = Get-MainBar; if (-not $found) { break }
    $win, $bar = $found
    $chip = @(Get-ClaudeChips $bar) | Select-Object -First 1
    if (-not $chip) { break }
    [W]::SetForegroundWindow([IntPtr]$win.Current.NativeWindowHandle) | Out-Null
    Start-Sleep -Milliseconds 300
    $r = $chip.Current.BoundingRectangle
    [W]::SetCursorPos([int]($r.X + $r.Width / 2), [int]($r.Y + $r.Height / 2)) | Out-Null
    [W]::mouse_event(0x0008, 0, 0, 0, [UIntPtr]::Zero); [W]::mouse_event(0x0010, 0, 0, 0, [UIntPtr]::Zero)
    $item = $null
    for ($t = 0; $t -lt 15 -and -not $item; $t++) {
      Start-Sleep -Milliseconds 200
      $item = $AE::RootElement.FindFirst($TS::Descendants, (New-Object System.Windows.Automation.AndCondition(
        (Cond $AE::ControlTypeProperty $CT::MenuItem), (Cond $AE::NameProperty 'Delete group'))))
    }
    if (-not $item) { Write-Output "STOPPED: no 'Delete group' item in the menu (Chrome changed?)."; [W]::mouse_event(0x0002,0,0,0,[UIntPtr]::Zero); break }
    $item.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke()
    Start-Sleep -Milliseconds 500
    # Chrome may confirm ("Delete group?"): press its Delete button.
    $btn = $AE::RootElement.FindFirst($TS::Descendants, (New-Object System.Windows.Automation.AndCondition(
      (Cond $AE::ControlTypeProperty $CT::Button), (Cond $AE::NameProperty 'Delete'))))
    if ($btn) { $btn.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke(); Start-Sleep -Milliseconds 400 }
    $deleted++
  }
} finally { [W]::SetCursorPos($orig.X, $orig.Y) | Out-Null }
$left = @(Get-ClaudeChips ((Get-MainBar)[1])).Count
Write-Output "Deleted $deleted Claude group(s); Claude chips left on the bar: $left"
