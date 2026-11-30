# Windows accessibility controls used only on the operator's "Help me group" action.
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
$job = [Console]::In.ReadToEnd() | ConvertFrom-Json
$newLabel = $job.label
$alreadyGrouped = $false
Add-Type -AssemblyName UIAutomationTypes,UIAutomationClient
$ui = [System.Windows.Automation.AutomationElement]
$scope = [System.Windows.Automation.TreeScope]
$type = [System.Windows.Automation.ControlType]
$all = [System.Windows.Automation.Condition]::TrueCondition
function Named($root, $name, $kind) {
    $condition = [System.Windows.Automation.PropertyCondition]::new($ui::NameProperty, $name)
    $root.FindAll($scope::Descendants, $condition) | Where-Object { $_.Current.ControlType -eq $kind }
}
function One($items) {
    $items = @($items | Where-Object { $null -ne $_ })
    if ($items.Count -eq 1) { return $items[0] }
}
function WaitFor([scriptblock]$read) {
    for ($attempt = 0; $attempt -lt 16; $attempt++) {
        $result = & $read
        if ($result) { return $result }
        Start-Sleep -Milliseconds 180
    }
}
function Press($node) {
    if (!$node -or !$node.Current.IsEnabled) { throw 'control' }
    $action = $null
    if ($node.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$action)) {
        $action.Invoke()
    } else {
        $expand = $node.GetCurrentPattern([System.Windows.Automation.ExpandCollapsePattern]::Pattern)
        if ($expand.Current.ExpandCollapseState -ne 'Expanded') { $expand.Expand() }
    }
}
function SetValue($node, $value) {
    $node.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern).SetValue($value)
}
function OfType($root, $kind) {
    $root.FindAll($scope::Descendants, [System.Windows.Automation.PropertyCondition]::new($ui::ControlTypeProperty, $kind))
}
function SameFolder($a, $b) {
    if (!$a -or !$b -or ![IO.Path]::IsPathRooted($a)) { return $false }
    try { return [IO.Path]::GetFullPath($a).TrimEnd('\') -eq [IO.Path]::GetFullPath($b).TrimEnd('\') }
    catch { return $false }
}
function InProject($win, $label, $title) {
    $row = One (ProjectRows $win $label)
    return ($row -and @(Named $row $title $type::ListItem).Count -eq 1)
}
function Button($root, $cn, $en) {
    if ($cn -eq $en) { return One (Named $root $cn $type::Button) }
    One (@(Named $root $cn $type::Button) + @(Named $root $en $type::Button))
}
function MenuItem($root, $cn, $en) {
    One (@(Named $root $cn $type::MenuItem) + @(Named $root $en $type::MenuItem))
}
function ResolveTrust($win) {
    $dialog = One (@(Named $win '信任此文件夹吗？' $type::Window) + @(Named $win 'Trust this folder?' $type::Window))
    if (!$dialog) { return }
    $paths = @(OfType $dialog $type::ListItem)
    if (!$job.trust -or $paths.Count -ne 1 -or !(SameFolder $paths[0].Current.Name $job.path)) { throw 'trust' }
    Press (Button $dialog '信任文件夹' 'Trust folder')
    Start-Sleep -Milliseconds 300
}
function ProjectRows($win, $label) {
    $walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
    foreach ($header in Named $win $label $type::Button) {
        $row = $walker.GetParent($header)
        while ($row -and $row.Current.ControlType -notin @($type::ListItem, $type::Document)) {
            $row = $walker.GetParent($row)
        }
        if ($row -and $row.Current.ControlType -eq $type::ListItem) {
            $row
        }
    }
}
function ProjectActions($win, $label) {
    foreach ($row in ProjectRows $win $label) {
        OfType $row $type::Button | Where-Object { $_.Current.Name -match ' 的项目操作$|^Project actions for ' }
    }
}
function FindProject($win) {
    # The project menu has a native "Open in File Explorer" action even when two
    # different folders share a basename. Read Explorer's folder, then use the name.
    $shell = New-Object -ComObject Shell.Application
    $leaf = [IO.Path]::GetFileName($job.path)
    $qualified = $job.label + ' · ' + $job.path
    $preferred = @($qualified, $job.label, $leaf)
    $others = foreach ($btn in OfType $win $type::Button) {
        if ($btn.Current.Name -match '^(.+) 的项目操作$' -or $btn.Current.Name -match '^Project actions for (.+)$') { $Matches[1] }
    }
    foreach ($label in @($preferred + @($others)) | Select-Object -Unique) {
        $buttons = @(ProjectActions $win $label)
        $existingRow = $null
        if ($buttons.Count -gt 1) {
            $existingRow = One @(ProjectRows $win $label | Where-Object {
                @(Named $_ $job.title $type::ListItem).Count -eq 1
            })
            if (!$existingRow) { throw 'ambiguous' }
            $buttons = @(OfType $existingRow $type::Button | Where-Object { $_.Current.Name -match ' 的项目操作$|^Project actions for ' })
            if ($buttons.Count -ne 1) { throw 'ambiguous' }
        }
        if (!$buttons.Count) { continue }
        Press $buttons[0]
        if ($preferred -notcontains $label) {
            # Renamed projects show their source folders in the native editor.
            $edit = WaitFor { One (@(Named $win '编辑' $type::MenuItem) + @(Named $win 'Edit' $type::MenuItem) |
                Where-Object { $_.Current.AutomationId -notlike 'application-menu-*' }) }
            Press $edit
            $dialog = WaitFor { One (@(Named $win '编辑项目' $type::Window) + @(Named $win 'Edit project' $type::Window)) }
            if (!$dialog) { throw 'folder-unverified' }
            $matchingLeaf = @(Named $dialog $leaf $type::Text).Count
            Press (Button $dialog '取消' 'Cancel')
            if (!(WaitFor { Button $win '添加新项目' 'Add new project' })) { throw 'folder-unverified' }
            if (!$matchingLeaf) { continue }
            Press (One (ProjectActions $win $label))
        }
        $open = WaitFor { MenuItem $win '在资源管理器中打开' 'Open in File Explorer' }
        if (!$open) { throw 'folder-unverified' }
        $before = @($shell.Windows() | ForEach-Object { $_.HWND })
        if (-not ('ProjectWindow' -as [type])) {
            Add-Type 'using System; using System.Runtime.InteropServices; public static class ProjectWindow { [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow(); }'
        }
        $previousFocus = [ProjectWindow]::GetForegroundWindow().ToInt64()
        Press $open
        $found = WaitFor {
            foreach ($window in $shell.Windows()) {
                if (($before -notcontains $window.HWND -or ($window.HWND -ne $previousFocus -and
                    $window.HWND -eq [ProjectWindow]::GetForegroundWindow().ToInt64())) -and
                    $window.Document.Folder.Self.Path) { return $window }
            }
        }
        if (!$found) { throw 'folder-unverified' }
        $matchesPath = SameFolder $found.Document.Folder.Self.Path $job.path
        if ($before -notcontains $found.HWND) { $found.Quit() }
        if ($matchesPath) {
            if ($existingRow) { $script:alreadyGrouped = $true }
            return $label
        }
        if ($label -eq $qualified) { throw 'ambiguous' }
        if ($label -eq $job.label) { $script:newLabel = $qualified }
    }
}
function AddProject($win) {
    Press (WaitFor { Button $win '添加新项目' 'Add new project' })
    $dialog = WaitFor { One (@(Named $win '创建项目' $type::Window) + @(Named $win 'Create project' $type::Window)) }
    if (!$dialog) { throw 'folder-missing' }
    $name = One (@(Named $dialog '项目名称' $type::Edit) + @(Named $dialog 'Project name' $type::Edit))
    SetValue $name $newLabel
    Press (Button $dialog '添加' 'Add')
    $picker = WaitFor { One (Named $win 'Select Project Root' $type::Window) }
    if (!$picker -or $picker.Current.ClassName -ne '#32770') { throw 'folder-picker' }
    function PickerControl($id, $class) {
        $condition = [System.Windows.Automation.PropertyCondition]::new($ui::AutomationIdProperty, $id)
        One @($picker.FindAll($scope::Descendants, $condition) | Where-Object {$_.Current.ClassName -eq $class})
    }
    $edit = PickerControl '1152' 'Edit'
    $ok = PickerControl '1' 'Button'
    if (!$edit -or !$ok) { throw 'folder-picker' }
    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class FolderPicker {
    [DllImport("user32.dll", CharSet=CharSet.Unicode)]
    public static extern IntPtr SendMessage(IntPtr hwnd, uint msg, IntPtr wp, string text);
    [DllImport("user32.dll")]
    public static extern bool PostMessage(IntPtr hwnd, uint msg, IntPtr wp, IntPtr lp);
}
'@
    if ([FolderPicker]::SendMessage([IntPtr]$edit.Current.NativeWindowHandle, 0x000C, [IntPtr]::Zero, $job.path) -eq 0) { throw 'folder-picker' }
    [void][FolderPicker]::PostMessage([IntPtr]$ok.Current.NativeWindowHandle, 0x00F5, [IntPtr]::Zero, [IntPtr]::Zero)
    $leaf = [IO.Path]::GetFileName($job.path)
    $chosen = WaitFor { One (Named $dialog $leaf $type::Text) }
    if (!$chosen) { throw 'folder-picker' }
    Press (Button $dialog '创建项目' 'Create project')
    $ready = WaitFor {
        ResolveTrust $win
        One (ProjectActions $win $newLabel)
    }
    if (!$ready) { throw 'folder-missing' }
    return $newLabel
}
try {
    $windows = foreach ($win in $ui::RootElement.FindAll($scope::Children, $all)) {
        if ((Get-Process -Id $win.Current.ProcessId -ErrorAction SilentlyContinue).ProcessName -in @('ChatGPT','Codex') -and
            ((Button $win '添加新项目' 'Add new project') -or (Button $win '信任文件夹' 'Trust folder'))) { $win }
    }
    $win = One $windows
    if (!$win) { throw 'no-window' }
    if (Button $win '信任文件夹' 'Trust folder') {
        ResolveTrust $win
        if (!(WaitFor { Button $win '添加新项目' 'Add new project' })) { throw 'unconfirmed' }
    }
    $label = FindProject $win
    if (!$label) { $label = AddProject $win }
    if ($alreadyGrouped -or (InProject $win $label $job.title)) { Write-Output 'grouped'; exit }
    if (!(One (Named $win $job.title $type::Document))) {
        Press (Button $win '搜索' 'Search')
        $search = WaitFor { One (@(Named $win '命令菜单' $type::ComboBox) + @(Named $win 'Command menu' $type::ComboBox)) }
        if (!$search) { throw 'no-chat' }
        SetValue $search $job.title
        $entry = WaitFor { One @(OfType $win $type::ListItem | Where-Object {
            $_.Current.Name.StartsWith($job.title + ' ') -and $_.Current.Name -match '(Alt|Option)\+\d+$'
        }) }
        if (!$entry) { throw 'no-chat' }
        Press $entry
        if (!(WaitFor { One (Named $win $job.title $type::Document) })) { throw 'no-chat' }
    }
    Press (Button $win '聊天操作' 'Chat actions')
    $move = WaitFor { MenuItem $win '移至项目' 'Move to project' }
    if (!$move) { throw 'no-menu' }
    Press $move
    $target = WaitFor { One (Named $win $label $type::MenuItem) }
    if (!$target) { throw 'ambiguous' }
    Press $target
    if (!(WaitFor { InProject $win $label $job.title })) {
        $section = Button $win $label $label
        if ($section) {
            $expand = $section.GetCurrentPattern([System.Windows.Automation.ExpandCollapsePattern]::Pattern)
            if ($expand.Current.ExpandCollapseState -eq 'Collapsed') { $expand.Expand() }
        }
        if (!(WaitFor { InProject $win $label $job.title })) { throw 'unconfirmed' }
    }
    Write-Output 'grouped'
} catch {
    $code = $_.Exception.Message
    if ($code -notin @('control','ambiguous','folder-unverified','folder-missing','folder-picker','no-window','no-chat','no-menu','unconfirmed','trust')) { $code = 'control' }
    Write-Output $code
}
