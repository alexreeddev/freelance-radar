' Freelance Radar: запуск монитор-команд скрыто (без окна консоли)
CreateObject("Wscript.Shell").Run """" & _
    CreateObject("Scripting.FileSystemObject").GetParentFolderName( _
        WScript.ScriptFullName) & "\start-monitor.bat" & """", 0, False
