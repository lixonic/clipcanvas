#define UNICODE
#define _UNICODE
#define WIN32_LEAN_AND_MEAN

#include <windows.h>
#include <shellapi.h>
#include <wchar.h>
#include <stdlib.h>

static void show_error(const wchar_t *message) {
    MessageBoxW(NULL, message, L"ClipCanvas", MB_OK | MB_ICONERROR);
}

static wchar_t *alloc_cat3(const wchar_t *a, const wchar_t *b, const wchar_t *c) {
    size_t la = a ? wcslen(a) : 0;
    size_t lb = b ? wcslen(b) : 0;
    size_t lc = c ? wcslen(c) : 0;
    wchar_t *out = (wchar_t *)calloc(la + lb + lc + 1, sizeof(wchar_t));
    if (!out) return NULL;
    if (a) wcscat(out, a);
    if (b) wcscat(out, b);
    if (c) wcscat(out, c);
    return out;
}

static void prepend_env_path(const wchar_t *name, const wchar_t *prefix) {
    DWORD needed = GetEnvironmentVariableW(name, NULL, 0);
    if (needed == 0) {
        SetEnvironmentVariableW(name, prefix);
        return;
    }
    wchar_t *existing = (wchar_t *)calloc(needed + 1, sizeof(wchar_t));
    if (!existing) return;
    if (GetEnvironmentVariableW(name, existing, needed) > 0) {
        wchar_t *combined = alloc_cat3(prefix, L";", existing);
        if (combined) {
            SetEnvironmentVariableW(name, combined);
            free(combined);
        }
    }
    free(existing);
}

static void set_env_subpath(const wchar_t *name, const wchar_t *root, const wchar_t *sub) {
    wchar_t *value = alloc_cat3(root, L"\\", sub);
    if (value) {
        SetEnvironmentVariableW(name, value);
        free(value);
    }
}

static int file_exists(const wchar_t *path) {
    DWORD attrs = GetFileAttributesW(path);
    return attrs != INVALID_FILE_ATTRIBUTES && !(attrs & FILE_ATTRIBUTE_DIRECTORY);
}

static void append_quoted_arg(wchar_t **buf, size_t *len, size_t *cap, const wchar_t *arg) {
    size_t alen = wcslen(arg);
    int need_quotes = (alen == 0);
    for (size_t i = 0; i < alen; i++) {
        if (arg[i] == L' ' || arg[i] == L'\t' || arg[i] == L'"') {
            need_quotes = 1;
            break;
        }
    }
    size_t worst = alen * 2 + 4;
    if (*len + worst + 2 >= *cap) {
        size_t new_cap = (*cap + worst + 256) * 2;
        wchar_t *next = (wchar_t *)realloc(*buf, new_cap * sizeof(wchar_t));
        if (!next) return;
        *buf = next;
        *cap = new_cap;
    }
    if (*len > 0) {
        (*buf)[(*len)++] = L' ';
    }
    if (!need_quotes) {
        wmemcpy(*buf + *len, arg, alen);
        *len += alen;
        (*buf)[*len] = L'\0';
        return;
    }
    (*buf)[(*len)++] = L'"';
    size_t backslashes = 0;
    for (size_t i = 0; i < alen; i++) {
        wchar_t ch = arg[i];
        if (ch == L'\\') {
            backslashes++;
        } else if (ch == L'"') {
            for (size_t k = 0; k < backslashes * 2 + 1; k++) {
                (*buf)[(*len)++] = L'\\';
            }
            (*buf)[(*len)++] = L'"';
            backslashes = 0;
        } else {
            for (size_t k = 0; k < backslashes; k++) {
                (*buf)[(*len)++] = L'\\';
            }
            (*buf)[(*len)++] = ch;
            backslashes = 0;
        }
    }
    for (size_t k = 0; k < backslashes * 2; k++) {
        (*buf)[(*len)++] = L'\\';
    }
    (*buf)[(*len)++] = L'"';
    (*buf)[*len] = L'\0';
}

int WINAPI wWinMain(HINSTANCE hInstance, HINSTANCE hPrevInstance, PWSTR pCmdLine, int nCmdShow) {
    (void)hInstance;
    (void)hPrevInstance;
    (void)pCmdLine;
    (void)nCmdShow;

    wchar_t exe_path[MAX_PATH * 4];
    DWORD n = GetModuleFileNameW(NULL, exe_path, (DWORD)(sizeof(exe_path) / sizeof(exe_path[0])));
    if (n == 0 || n >= sizeof(exe_path) / sizeof(exe_path[0])) {
        show_error(L"Could not locate the ClipCanvas installation folder.");
        return 1;
    }
    wchar_t *sep = wcsrchr(exe_path, L'\\');
    if (!sep) {
        show_error(L"Invalid ClipCanvas executable path.");
        return 1;
    }
    *sep = L'\0';
    const wchar_t *root = exe_path;

    wchar_t *bin_dir = alloc_cat3(root, L"\\bin", L"");
    if (!bin_dir) return 1;
    prepend_env_path(L"PATH", bin_dir);
    SetEnvironmentVariableW(L"CLIPCANVAS_ROOT", root);
    SetEnvironmentVariableW(L"CLIPCANVAS_BIN_DIR", bin_dir);
    prepend_env_path(L"PYTHONPATH", root);
    SetEnvironmentVariableW(L"PYTHONHOME", root);
    SetEnvironmentVariableW(L"PYTHONUTF8", L"1");

    set_env_subpath(L"GI_TYPELIB_PATH", root, L"lib\\girepository-1.0");
    set_env_subpath(L"GSETTINGS_SCHEMA_DIR", root, L"share\\glib-2.0\\schemas");
    SetEnvironmentVariableW(L"GTK_DATA_PREFIX", root);
    SetEnvironmentVariableW(L"GTK_EXE_PREFIX", root);
    set_env_subpath(L"GDK_PIXBUF_MODULE_FILE", root, L"lib\\gdk-pixbuf-2.0\\2.10.0\\loaders.cache");
    set_env_subpath(L"GST_PLUGIN_PATH", root, L"lib\\gstreamer-1.0");
    set_env_subpath(L"GST_PLUGIN_SYSTEM_PATH", root, L"lib\\gstreamer-1.0");
    set_env_subpath(L"FONTCONFIG_PATH", root, L"etc\\fonts");
    set_env_subpath(L"XDG_DATA_DIRS", root, L"share");

    wchar_t *scanner = alloc_cat3(root, L"\\libexec\\gstreamer-1.0\\gst-plugin-scanner.exe", L"");
    if (scanner) {
        if (file_exists(scanner)) {
            SetEnvironmentVariableW(L"GST_PLUGIN_SCANNER", scanner);
        }
        free(scanner);
    }

    wchar_t *python_exe = alloc_cat3(bin_dir, L"\\pythonw.exe", L"");
    if (!python_exe || !file_exists(python_exe)) {
        free(python_exe);
        python_exe = alloc_cat3(bin_dir, L"\\python.exe", L"");
    }
    if (!python_exe || !file_exists(python_exe)) {
        free(python_exe);
        free(bin_dir);
        show_error(L"ClipCanvas runtime files are missing (bin\\pythonw.exe). Please reinstall ClipCanvas.");
        return 1;
    }

    size_t cmd_cap = 1024;
    size_t cmd_len = 0;
    wchar_t *cmdline = (wchar_t *)calloc(cmd_cap, sizeof(wchar_t));
    if (!cmdline) {
        free(python_exe);
        free(bin_dir);
        return 1;
    }
    append_quoted_arg(&cmdline, &cmd_len, &cmd_cap, python_exe);
    append_quoted_arg(&cmdline, &cmd_len, &cmd_cap, L"-m");
    append_quoted_arg(&cmdline, &cmd_len, &cmd_cap, L"clipcanvas");

    int argc = 0;
    LPWSTR *argv = CommandLineToArgvW(GetCommandLineW(), &argc);
    if (argv) {
        for (int i = 1; i < argc; i++) {
            append_quoted_arg(&cmdline, &cmd_len, &cmd_cap, argv[i]);
        }
        LocalFree(argv);
    }

    STARTUPINFOW si;
    PROCESS_INFORMATION pi;
    ZeroMemory(&si, sizeof(si));
    ZeroMemory(&pi, sizeof(pi));
    si.cb = sizeof(si);

    BOOL ok = CreateProcessW(
        python_exe,
        cmdline,
        NULL,
        NULL,
        FALSE,
        CREATE_NO_WINDOW,
        NULL,
        NULL,
        &si,
        &pi
    );

    free(cmdline);
    free(python_exe);
    free(bin_dir);

    if (!ok) {
        show_error(L"Could not start ClipCanvas. Please reinstall the application.");
        return 1;
    }

    CloseHandle(pi.hThread);
    CloseHandle(pi.hProcess);
    return 0;
}
