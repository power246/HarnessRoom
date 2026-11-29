# Windows UI Automation exposes Chromium document and hyperlink URLs through ValuePattern.
param([Parameter(Mandatory)][guid]$Session, [switch]$Inspect)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationTypes,UIAutomationClient
$element = [System.Windows.Automation.AutomationElement]
$scope = [System.Windows.Automation.TreeScope]
$type = [System.Windows.Automation.ControlType]
$walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
function OfType($root, $kind) {
    $condition = [System.Windows.Automation.PropertyCondition]::new($element::ControlTypeProperty, $kind)
    $root.FindAll($scope::Descendants, $condition)
}
function SameChat($node) {
    $value = $node.GetCurrentPropertyValue([System.Windows.Automation.ValuePattern]::ValueProperty)
    return ([string]$value -match ("/c/" + $Session + "/?(?:[?#].*)?$"))
}
function Named($root, $name) {
    $condition = [System.Windows.Automation.PropertyCondition]::new($element::NameProperty, $name)
    $root.FindAll($scope::Descendants, $condition)
}
function InvokeControl($node) {
    $action = $node.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern)
    $action.Invoke()
}
function CancelNotices($doc) {
    return @(Named $doc 'User cancelled agent execution.').Count
}
$windows = $element::RootElement.FindAll($scope::Children, [System.Windows.Automation.Condition]::TrueCondition)
$actions = @()
foreach ($win in $windows) {
    $process = Get-Process -Id $win.Current.ProcessId -ErrorAction SilentlyContinue
    if ($process.ProcessName -ne 'Antigravity') { continue }
    foreach ($doc in (OfType $win $type::Document)) {
        $opened = SameChat $doc
        if ($opened) {
            $buttons = @(OfType $doc $type::Button | Where-Object { $_.Current.Name -match '^Cancel(?: \(Ctrl\+D\))?$' })
            if ($buttons.Count -eq 1) {
                $actions += @{button=$buttons[0]; doc=$doc; opened=$true}
                continue
            }
        }
        foreach ($link in (OfType $doc $type::Hyperlink)) {
            if (!(SameChat $link)) { continue }
            $row = $walker.GetParent($link)
            while ($null -ne $row -and $row.Current.ControlType -ne $type::Document) {
                if (@(OfType $row $type::Hyperlink).Count -ne 1) { break }
                $buttons = @(Named $row 'Stop execution' | Where-Object { $_.Current.ControlType -eq $type::Button })
                if ($buttons.Count -eq 1) {
                    $actions += @{button=$buttons[0]; doc=$doc; link=$link; opened=$opened}
                    break
                }
                $row = $walker.GetParent($row)
            }
        }
    }
}
if ($Inspect) { Write-Output $actions.Count; exit }
if ($actions.Count -ne 1) { Write-Output 'manual'; exit }
$target = $actions[0]
$doc = $target.doc
# Capture the previous notice count in the selected chat. On the home screen,
# open only the identified link so a previous turn's notice cannot confirm this one.
if (!$target.opened) {
    InvokeControl $target.link
    for ($i=0; $i -lt 20; $i++) {
        Start-Sleep -Milliseconds 100
        if (SameChat $doc) { break }
    }
    if (!(SameChat $doc)) { Write-Output 'manual'; exit }
    $buttons = @(OfType $doc $type::Button | Where-Object { $_.Current.Name -match '^Cancel(?: \(Ctrl\+D\))?$' })
    if ($buttons.Count -ne 1) { Write-Output 'unknown'; exit }
    $target.button = $buttons[0]
}
$before = CancelNotices $doc
if (!(SameChat $doc) -or $target.button.Current.Name -notmatch '^(Cancel(?: \(Ctrl\+D\))?|Stop execution)$') {
    Write-Output 'unknown'; exit
}
InvokeControl $target.button
for ($i=0; $i -lt 50; $i++) {
    Start-Sleep -Milliseconds 150
    if (!(SameChat $doc)) { break }
    if ((CancelNotices $doc) -gt $before) { Write-Output 'stopped'; exit }
}
Write-Output 'unknown'
