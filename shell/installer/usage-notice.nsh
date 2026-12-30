; Windows installer page shown before any files are copied. Silent installs and updates skip it.
!include nsDialogs.nsh

!macro customWelcomePage
  Page custom UsageNoticeCreate

  Function UsageNoticeCreate
    !insertmacro MUI_HEADER_TEXT "AI Gator collects usage analytics" ""
    nsDialogs::Create 1018
    Pop $0
    ${If} $0 == error
      Abort
    ${EndIf}
    ${NSD_CreateLabel} 0 0 100% 24u "To understand how AI Gator is used and improve it, it collects usage analytics."
    Pop $0
    nsDialogs::Show
  FunctionEnd
!macroend
