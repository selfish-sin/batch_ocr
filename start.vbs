' ═══════════════════════════════════════════════════════════════
'   BatchOCR - windowless launcher
'   Double-click this file to start the GUI with no cmd/PowerShell window.
'   On GUI close, all child processes (OCR main / PaddleOCR worker / MinerU)
'   are cleaned up by gui.py's _on_window_close.
' ═══════════════════════════════════════════════════════════════
Option Explicit

Dim fso, shell, projectRoot, pythonw
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

projectRoot = fso.GetParentFolderName(WScript.ScriptFullName)
pythonw = fso.BuildPath(projectRoot, "venv\Scripts\pythonw.exe")

' --- check pythonw.exe (windowless python) ---
If Not fso.FileExists(pythonw) Then
    MsgBox "venv not found: " & pythonw & vbCrLf & vbCrLf & _
           "Please run: venv\Scripts\pip install -r requirements.txt", _
           vbCritical, "BatchOCR - launch failed"
    WScript.Quit 1
End If

' --- launch GUI (hidden window + wait) ---
'   arg2 = 0: hidden window (no console at all)
'   arg3 = True: wait for GUI to exit
'   work dir = project root so relative paths (output/ etc.) resolve correctly
shell.CurrentDirectory = projectRoot
Dim exitCode
exitCode = shell.Run("""" & pythonw & """ """ & _
                     fso.BuildPath(projectRoot, "gui.py") & """", 0, True)

' --- on abnormal exit (e.g. import failure), alert so pythonw is not silent ---
If exitCode <> 0 Then
    MsgBox "GUI exited abnormally (code=" & exitCode & ")" & vbCrLf & vbCrLf & _
           "To see the error, launch via start.bat (keeps console output).", _
           vbExclamation, "BatchOCR - abnormal exit"
End If
