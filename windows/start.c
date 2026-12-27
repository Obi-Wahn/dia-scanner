/* Dia-Scanner.exe: startet dia-gui.py mit dem mitgelieferten Python, ohne Konsolenfenster.
 * Fehlermeldungen von Python landen in %LOCALAPPDATA%\Dia-Scanner\meldungen.txt. */
#include <windows.h>
#include <wchar.h>

#define LAENGE 4096

static int meldung(const wchar_t *text) {
    MessageBoxW(NULL, text, L"Dia-Scanner", MB_OK | MB_ICONERROR);
    return 1;
}

int WINAPI wWinMain(HINSTANCE h, HINSTANCE v, PWSTR argumente, int zeigen) {
    static wchar_t hier[LAENGE], suche[3 * LAENGE], alt[LAENGE], befehl[2 * LAENGE], datei[LAENGE], text[LAENGE];
    (void)h; (void)v; (void)argumente; (void)zeigen;
    CreateMutexW(NULL, FALSE, L"Dia-Scanner-laeuft");
    if (GetLastError() == ERROR_ALREADY_EXISTS) {
        HWND fenster = FindWindowW(NULL, L"Dia-Scanner");
        if (fenster) {
            ShowWindow(fenster, SW_RESTORE);
            SetForegroundWindow(fenster);
        }
        return 0;
    }
    DWORD n = GetModuleFileNameW(NULL, hier, LAENGE);
    if (!n || n >= LAENGE) return meldung(L"Der Programmordner ist nicht lesbar.");
    *wcsrchr(hier, L'\\') = 0;
    swprintf(datei, LAENGE, L"%ls\\python\\python.exe", hier);
    if (GetFileAttributesW(datei) == INVALID_FILE_ATTRIBUTES)
        return meldung(L"Bitte zuerst die ZIP-Datei vollständig entpacken (Rechtsklick, „Alle extrahieren“) "
                       L"und Dia-Scanner.exe dann im entpackten Ordner starten.");

    if (GetEnvironmentVariableW(L"PATH", alt, LAENGE) >= LAENGE) alt[0] = 0;
    swprintf(suche, 3 * LAENGE, L"%ls\\python;%ls\\python\\Library\\bin;%ls", hier, hier, alt);
    SetEnvironmentVariableW(L"PATH", suche);
    swprintf(text, LAENGE, L"%ls\\python\\Library\\lib\\girepository-1.0", hier);
    SetEnvironmentVariableW(L"GI_TYPELIB_PATH", text);
    swprintf(text, LAENGE, L"%ls\\python\\Library\\share", hier);
    SetEnvironmentVariableW(L"XDG_DATA_DIRS", text);
    SetEnvironmentVariableW(L"DBUS_SESSION_BUS_ADDRESS", L"disabled:");     /* sonst startet GTK einen Hilfsdienst */
    SetEnvironmentVariableW(L"PANGOCAIRO_BACKEND", L"fontconfig");
    SetEnvironmentVariableW(L"PYTHONHOME", NULL);
    SetEnvironmentVariableW(L"PYTHONPATH", NULL);
    SetEnvironmentVariableW(L"PYTHONUTF8", L"1");

    if (!GetEnvironmentVariableW(L"LOCALAPPDATA", text, LAENGE)) GetTempPathW(LAENGE, text);
    swprintf(datei, LAENGE, L"%ls\\Dia-Scanner", text);
    CreateDirectoryW(datei, NULL);
    wcscat(datei, L"\\meldungen.txt");
    SECURITY_ATTRIBUTES erben = {sizeof erben, NULL, TRUE};
    HANDLE aus = CreateFileW(datei, GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE, &erben, CREATE_ALWAYS, 0, NULL);
    HANDLE ein = CreateFileW(L"NUL", GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE, &erben, OPEN_EXISTING, 0, NULL);

    STARTUPINFOW s = {.cb = sizeof s, .dwFlags = STARTF_USESTDHANDLES, .hStdInput = ein, .hStdOutput = aus, .hStdError = aus};
    PROCESS_INFORMATION p;
    swprintf(befehl, 2 * LAENGE, L"\"%ls\\python\\python.exe\" -s \"%ls\\programm\\dia-gui.py\"", hier, hier);
    if (!CreateProcessW(NULL, befehl, NULL, NULL, TRUE, CREATE_NO_WINDOW, NULL, hier, &s, &p))
        return meldung(L"Python lässt sich nicht starten. Blockiert ein Virenschutz das Programm?");
    WaitForSingleObject(p.hProcess, INFINITE);
    DWORD ergebnis = 0;
    GetExitCodeProcess(p.hProcess, &ergebnis);
    if (ergebnis) {
        swprintf(text, LAENGE, L"Das Programm wurde unerwartet beendet. Was passiert ist, steht in\n\n%ls", datei);
        return meldung(text);
    }
    return 0;
}
