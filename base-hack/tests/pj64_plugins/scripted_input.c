/* DK64R Scripted Input: a Project64 3.0 controller plugin (spec 1.2) that plays back
   scripted controller input and issues main-menu commands (save/load state, ...) at exact
   controller-poll counts. It only uses the plugin API and WM_COMMAND messages.

   Environment:
     PJ64_SCRIPT      input script, (re)parsed at RomOpen
     PJ64_SCRIPT_LOG  append-mode log (default: <PJ64_SCRIPT>.log)

   Script lines: <poll> <command> [args]   (# comments, case-insensitive keywords)
     buttons none|A+B+Z+START+L+R+DU+DD+DL+DR+CU+CD+CL+CR [x=<int>] [y=<int>]
     slot <0-10> | savestate | loadstate | screenshot | exit | mark <text>
   Every loadstate ends an epoch; the next poll is poll 0 of the next epoch. */
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "pj64_controller.h"

#define PLUGIN_NAME "DK64R Scripted Input"
#define PATH_CHARS 1024
#define MAX_ENTRIES 100000
#define MAX_SCRIPT_BYTES (16u << 20)
#define SEND_TIMEOUT_MS 10000

/* Main menu command IDs from Project64's Source/Project64/UserInterface/MainMenu.h. */
enum
{
    ID_FILE_EXIT = 4007,
    ID_SYSTEM_BITMAP = 4154,
    ID_SYSTEM_RESTORE = 4157,
    ID_SYSTEM_SAVE = 4159,
    ID_CURRENT_SAVE_1 = 4164, /* ... ID_CURRENT_SAVE_10 = 4173 */
    ID_CURRENT_SAVE_DEFAULT = 4174
};

typedef enum { CMD_BUTTONS, CMD_SLOT, CMD_SAVESTATE, CMD_LOADSTATE, CMD_SCREENSHOT, CMD_EXIT, CMD_MARK, CMD_COUNT } CmdType;
static const char * const CMD_NAMES[CMD_COUNT] = { "buttons", "slot", "savestate", "loadstate", "screenshot", "exit", "mark" };

static const struct
{
    const char * name;
    uint32_t mask;
} BUTTON_NAMES[] = {
    { "A", BTN_A }, { "B", BTN_B }, { "Z", BTN_Z }, { "START", BTN_START }, { "L", BTN_L_TRIG }, { "R", BTN_R_TRIG },
    { "DU", BTN_U_DPAD }, { "DD", BTN_D_DPAD }, { "DL", BTN_L_DPAD }, { "DR", BTN_R_DPAD },
    { "CU", BTN_U_CBUTTON }, { "CD", BTN_D_CBUTTON }, { "CL", BTN_L_CBUTTON }, { "CR", BTN_R_CBUTTON },
};

typedef struct
{
    uint32_t epoch;
    uint32_t poll;
    CmdType type;
    uint32_t value;    /* BUTTONS.Value for buttons, slot number for slot */
    const char * args; /* Argument text, points into g_script_text */
} Entry;

typedef struct
{
    uint32_t line;
    const char * text;
} ParseError;

static CRITICAL_SECTION g_lock;
static HWND g_main_window;
static HANDLE g_log = INVALID_HANDLE_VALUE;
static char * g_script_text;
static Entry * g_entries;
static uint32_t g_entry_count, g_next_entry;
static uint32_t g_epoch, g_poll, g_held;
/* Project64's LoadState() runs Reset(), which calls RomClosed() then RomOpen() on every plugin.
   Those two calls must not restart the script, or every loadstate would replay epoch 0 forever. */
static int g_load_pending;

static unsigned long long now_ms(void)
{
    return GetTickCount64();
}

static void log_line(const char * format, ...)
{
    char line[4096];
    va_list args;
    int length;
    DWORD written;

    if (g_log == INVALID_HANDLE_VALUE)
    {
        return;
    }
    va_start(args, format);
    length = vsnprintf(line, sizeof(line) - 1, format, args);
    va_end(args);
    if (length < 0)
    {
        return;
    }
    if (length > (int)sizeof(line) - 2)
    {
        length = (int)sizeof(line) - 2;
    }
    line[length++] = '\n';
    /* Unbuffered WriteFile, so every line reaches the file immediately. */
    WriteFile(g_log, line, (DWORD)length, &written, NULL);
}

static void close_session(void)
{
    if (g_log != INVALID_HANDLE_VALUE)
    {
        CloseHandle(g_log);
        g_log = INVALID_HANDLE_VALUE;
    }
    free(g_entries);
    free(g_script_text);
    g_entries = NULL;
    g_script_text = NULL;
    g_entry_count = g_next_entry = 0;
    g_epoch = g_poll = g_held = 0;
    g_load_pending = 0;
}

static int is_space(char c)
{
    return c == ' ' || c == '\t';
}

/* Returns the token at s (skipping leading blanks) and the text after it, minus leading blanks. */
static const char * next_token(const char * s, const char ** token, size_t * length)
{
    while (is_space(*s))
    {
        s++;
    }
    *token = s;
    while (*s != 0 && !is_space(*s))
    {
        s++;
    }
    *length = (size_t)(s - *token);
    while (is_space(*s))
    {
        s++;
    }
    return s;
}

static int token_is(const char * token, size_t length, const char * word)
{
    return strlen(word) == length && _strnicmp(token, word, length) == 0;
}

static int parse_u32(const char * s, size_t length, uint32_t * out)
{
    uint64_t value = 0;
    size_t i;

    if (length == 0 || length > 10)
    {
        return 0;
    }
    for (i = 0; i < length; i++)
    {
        if (s[i] < '0' || s[i] > '9')
        {
            return 0;
        }
        value = value * 10 + (uint64_t)(s[i] - '0');
    }
    if (value > UINT32_MAX)
    {
        return 0;
    }
    *out = (uint32_t)value;
    return 1;
}

/* Parses a signed decimal stick value, clamped to -128..127. */
static int parse_axis(const char * s, size_t length, int * out)
{
    long value = 0;
    int negative = 0;
    size_t i = 0;

    if (length > 0 && (s[0] == '-' || s[0] == '+'))
    {
        negative = s[0] == '-';
        i++;
    }
    if (i == length)
    {
        return 0;
    }
    for (; i < length; i++)
    {
        if (s[i] < '0' || s[i] > '9')
        {
            return 0;
        }
        if (value < 1000)
        {
            value = value * 10 + (s[i] - '0');
        }
    }
    if (negative)
    {
        value = -value;
    }
    *out = value < -128 ? -128 : value > 127 ? 127 : (int)value;
    return 1;
}

static uint32_t button_mask(const char * name, size_t length)
{
    size_t i;

    for (i = 0; i < sizeof(BUTTON_NAMES) / sizeof(BUTTON_NAMES[0]); i++)
    {
        if (token_is(name, length, BUTTON_NAMES[i].name))
        {
            return BUTTON_NAMES[i].mask;
        }
    }
    return 0;
}

static int parse_buttons(const char * args, uint32_t * out)
{
    const char * token;
    size_t length;
    uint32_t mask = 0;
    int x = 0, y = 0;

    args = next_token(args, &token, &length);
    if (length == 0)
    {
        return 0;
    }
    if (!token_is(token, length, "none"))
    {
        const char * part = token;
        const char * end = token + length;
        for (;;)
        {
            const char * stop = part;
            uint32_t bit;
            while (stop < end && *stop != '+')
            {
                stop++;
            }
            bit = button_mask(part, (size_t)(stop - part));
            if (bit == 0)
            {
                return 0;
            }
            mask |= bit;
            if (stop == end)
            {
                break;
            }
            part = stop + 1;
        }
    }
    while (*args != 0)
    {
        int * axis;
        args = next_token(args, &token, &length);
        if (length > 2 && token[1] == '=' && (token[0] == 'x' || token[0] == 'X'))
        {
            axis = &x;
        }
        else if (length > 2 && token[1] == '=' && (token[0] == 'y' || token[0] == 'Y'))
        {
            axis = &y;
        }
        else
        {
            return 0;
        }
        if (!parse_axis(token + 2, length - 2, axis))
        {
            return 0;
        }
    }
    *out = mask | (uint32_t)(uint8_t)x << BTN_X_AXIS_SHIFT | (uint32_t)(uint8_t)y << BTN_Y_AXIS_SHIFT;
    return 1;
}

static int parse_entry(const char * line, uint32_t epoch, uint32_t min_poll, Entry * entry)
{
    const char * token;
    const char * args;
    const char * rest;
    size_t length;
    int type;

    args = next_token(line, &token, &length);
    if (!parse_u32(token, length, &entry->poll) || entry->poll < min_poll)
    {
        return 0;
    }
    args = next_token(args, &token, &length);
    for (type = 0; type < CMD_COUNT && !token_is(token, length, CMD_NAMES[type]); type++)
    {
    }
    entry->epoch = epoch;
    entry->type = (CmdType)type;
    entry->value = 0;
    entry->args = args;
    switch (type)
    {
    case CMD_BUTTONS:
        return parse_buttons(args, &entry->value);
    case CMD_SLOT:
        rest = next_token(args, &token, &length);
        return parse_u32(token, length, &entry->value) && entry->value <= 10 && *rest == 0;
    case CMD_MARK:
        return 1;
    case CMD_COUNT:
        return 0;
    default:
        return *args == 0;
    }
}

/* Parses g_script_text in place into g_entries. Returns the number of epochs. */
static uint32_t parse_script(ParseError ** errors, uint32_t * error_count)
{
    uint32_t lines = 1, line_number = 0, epoch = 0, min_poll = 0, error_capacity = 0;
    char * text = g_script_text;
    char * line;
    char * next;

    for (line = text; *line != 0; line++)
    {
        lines += *line == '\n';
    }
    g_entries = malloc(sizeof(Entry) * (lines < MAX_ENTRIES ? lines : MAX_ENTRIES));
    if (g_entries == NULL)
    {
        return 0;
    }
    if (strncmp(text, "\xEF\xBB\xBF", 3) == 0)
    {
        text += 3;
    }
    for (line = text; line != NULL; line = next)
    {
        char * end;

        line_number++;
        next = strchr(line, '\n');
        if (next != NULL)
        {
            *next++ = 0;
        }
        end = strchr(line, '#');
        if (end == NULL)
        {
            end = line + strlen(line);
        }
        while (end > line && (is_space(end[-1]) || end[-1] == '\r'))
        {
            end--;
        }
        *end = 0;
        while (is_space(*line))
        {
            line++;
        }
        if (*line == 0)
        {
            continue;
        }
        if (g_entry_count < MAX_ENTRIES && parse_entry(line, epoch, min_poll, &g_entries[g_entry_count]))
        {
            const Entry * entry = &g_entries[g_entry_count++];
            min_poll = entry->poll;
            if (entry->type == CMD_LOADSTATE)
            {
                epoch++;
                min_poll = 0;
            }
            continue;
        }
        if (*error_count == error_capacity)
        {
            uint32_t capacity = error_capacity != 0 ? error_capacity * 2 : 16;
            ParseError * grown = realloc(*errors, sizeof(ParseError) * capacity);
            if (grown == NULL)
            {
                continue;
            }
            *errors = grown;
            error_capacity = capacity;
        }
        (*errors)[*error_count].line = line_number;
        (*errors)[(*error_count)++].text = line;
    }
    return epoch + 1;
}

static char * read_file(const wchar_t * path, DWORD * error)
{
    HANDLE file = CreateFileW(path, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, NULL, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    LARGE_INTEGER size;
    DWORD read = 0;
    char * text = NULL;

    if (file == INVALID_HANDLE_VALUE)
    {
        *error = GetLastError();
        return NULL;
    }
    if (!GetFileSizeEx(file, &size))
    {
        *error = GetLastError();
    }
    else if (size.QuadPart > MAX_SCRIPT_BYTES)
    {
        *error = ERROR_FILE_TOO_LARGE;
    }
    else if ((text = malloc((size_t)size.QuadPart + 1)) == NULL)
    {
        *error = ERROR_NOT_ENOUGH_MEMORY;
    }
    else if (!ReadFile(file, text, (DWORD)size.QuadPart, &read, NULL) || read != (DWORD)size.QuadPart)
    {
        *error = GetLastError();
        free(text);
        text = NULL;
    }
    else
    {
        text[read] = 0;
    }
    CloseHandle(file);
    return text;
}

static int get_env(const wchar_t * name, wchar_t * value)
{
    DWORD length = GetEnvironmentVariableW(name, value, PATH_CHARS);
    return length > 0 && length < PATH_CHARS;
}

static BOOL send_command(UINT id, BOOL synchronous, DWORD * error)
{
    BOOL ok;

    if (g_main_window == NULL)
    {
        *error = ERROR_INVALID_WINDOW_HANDLE;
        return FALSE;
    }
    if (synchronous)
    {
        /* Synchronous on purpose: Project64's handler only queues a system event (or switches the save
           slot), and doing that while the CPU thread is still inside GetKeys makes the emulator act on
           it at a deterministic emulated time. */
        DWORD_PTR result;
        ok = SendMessageTimeoutW(g_main_window, WM_COMMAND, MAKEWPARAM(id, 0), 0, SMTO_NORMAL, SEND_TIMEOUT_MS, &result) != 0;
    }
    else
    {
        /* Posted, because these handlers may wait for the CPU thread, which is blocked in GetKeys. */
        ok = PostMessageW(g_main_window, WM_COMMAND, MAKEWPARAM(id, 0), 0);
    }
    *error = ok ? 0 : GetLastError();
    return ok;
}

static void run_entry(const Entry * entry)
{
    BOOL ok = TRUE;
    DWORD error = 0;

    switch (entry->type)
    {
    case CMD_MARK:
        log_line("mark e=%u p=%u %s", g_epoch, g_poll, entry->args);
        return;
    case CMD_BUTTONS:
        g_held = entry->value;
        break;
    case CMD_SLOT:
        ok = send_command(entry->value == 0 ? ID_CURRENT_SAVE_DEFAULT : ID_CURRENT_SAVE_1 + entry->value - 1, TRUE, &error);
        break;
    case CMD_SAVESTATE:
        ok = send_command(ID_SYSTEM_SAVE, TRUE, &error);
        break;
    case CMD_LOADSTATE:
        ok = send_command(ID_SYSTEM_RESTORE, TRUE, &error);
        break;
    case CMD_SCREENSHOT:
        ok = send_command(ID_SYSTEM_BITMAP, FALSE, &error);
        break;
    case CMD_EXIT:
        ok = send_command(ID_FILE_EXIT, FALSE, &error);
        break;
    default:
        return;
    }
    log_line("cmd e=%u p=%u %s%s%s ok=%d err=%lu t=%llu", g_epoch, g_poll, CMD_NAMES[entry->type],
             *entry->args != 0 ? " " : "", entry->args, ok ? 1 : 0, error, now_ms());
}

void CALL GetDllInfo(PLUGIN_INFO * PluginInfo)
{
    memset(PluginInfo, 0, sizeof(*PluginInfo));
    PluginInfo->Version = CONTROLLER_SPECS_VERSION;
    PluginInfo->Type = PLUGIN_TYPE_CONTROLLER;
    strcpy_s(PluginInfo->Name, sizeof(PluginInfo->Name), PLUGIN_NAME);
    PluginInfo->NormalMemory = FALSE;
    PluginInfo->MemoryBswaped = TRUE;
}

void CALL PluginLoaded(void)
{
}

void CALL InitiateControllers(CONTROL_INFO * ControlInfo)
{
    int i;

    if (ControlInfo == NULL)
    {
        return;
    }
    EnterCriticalSection(&g_lock);
    g_main_window = (HWND)ControlInfo->hMainWindow;
    LeaveCriticalSection(&g_lock);
    if (ControlInfo->Controls == NULL)
    {
        return;
    }
    for (i = 0; i < 4; i++)
    {
        ControlInfo->Controls[i].Present = i == 0;
        ControlInfo->Controls[i].RawData = FALSE;
        ControlInfo->Controls[i].Plugin = i == 0 ? PLUGIN_MEMPAK : PLUGIN_NONE;
    }
}

void CALL RomOpen(void)
{
    wchar_t script[PATH_CHARS], log[PATH_CHARS];
    char script_utf8[PATH_CHARS * 3];
    ParseError * errors = NULL;
    uint32_t error_count = 0, epochs = 0, i;
    DWORD error = 0;
    int have_script = get_env(L"PJ64_SCRIPT", script);
    int have_log = get_env(L"PJ64_SCRIPT_LOG", log);

    if (!have_log && have_script)
    {
        have_log = _snwprintf_s(log, PATH_CHARS, _TRUNCATE, L"%ls.log", script) > 0;
    }
    if (!WideCharToMultiByte(CP_UTF8, 0, have_script ? script : L"(none)", -1, script_utf8, sizeof(script_utf8), NULL, NULL))
    {
        script_utf8[0] = 0;
    }

    EnterCriticalSection(&g_lock);
    if (g_load_pending)
    {
        g_load_pending = 0;
        log_line("reopen t=%llu (state load)", now_ms());
        LeaveCriticalSection(&g_lock);
        return;
    }
    close_session();
    if (have_log)
    {
        g_log = CreateFileW(log, FILE_APPEND_DATA, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, NULL, OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL, NULL);
    }
    if (have_script)
    {
        g_script_text = read_file(script, &error);
        if (g_script_text != NULL)
        {
            epochs = parse_script(&errors, &error_count);
        }
    }
    log_line("open t=%llu script=%s entries=%u epochs=%u", now_ms(), script_utf8, g_entry_count, epochs);
    if (have_script && g_script_text == NULL)
    {
        log_line("script_error err=%lu", error);
    }
    for (i = 0; i < error_count; i++)
    {
        log_line("parse_error line=%u text=%s", errors[i].line, errors[i].text);
    }
    LeaveCriticalSection(&g_lock);
    free(errors);
}

void CALL RomClosed(void)
{
    EnterCriticalSection(&g_lock);
    if (g_load_pending)
    {
        log_line("close t=%llu (state load)", now_ms());
        LeaveCriticalSection(&g_lock);
        return;
    }
    log_line("close t=%llu", now_ms());
    close_session();
    LeaveCriticalSection(&g_lock);
}

void CALL CloseDLL(void)
{
    EnterCriticalSection(&g_lock);
    close_session();
    LeaveCriticalSection(&g_lock);
}

void CALL GetKeys(int32_t Control, BUTTONS * Keys)
{
    int loaded_state = 0;

    if (Keys == NULL)
    {
        return;
    }
    if (Control != 0)
    {
        Keys->Value = 0;
        return;
    }
    EnterCriticalSection(&g_lock);
    while (g_next_entry < g_entry_count && g_entries[g_next_entry].epoch == g_epoch && g_entries[g_next_entry].poll == g_poll)
    {
        const Entry * entry = &g_entries[g_next_entry++];
        run_entry(entry);
        loaded_state |= entry->type == CMD_LOADSTATE;
    }
    Keys->Value = g_held;
    log_line("poll e=%u p=%u b=%08X t=%llu", g_epoch, g_poll, g_held, now_ms());
    if (loaded_state)
    {
        g_epoch++;
        g_poll = 0;
        g_load_pending = 1;
    }
    else
    {
        g_poll++;
    }
    LeaveCriticalSection(&g_lock);
}

static void show_help(void * hParent)
{
    MessageBoxA((HWND)hParent,
                PLUGIN_NAME "\n\n"
                "Plays back N64 controller 1 input from a script and issues Project64 menu commands at exact poll counts.\n\n"
                "PJ64_SCRIPT = path of the input script (no input if unset or missing)\n"
                "PJ64_SCRIPT_LOG = log file (default: <PJ64_SCRIPT>.log)\n\n"
                "Script lines: <poll> <command> [args]\n"
                "Commands: buttons, slot, savestate, loadstate, screenshot, exit, mark",
                PLUGIN_NAME, MB_OK | MB_ICONINFORMATION);
}

void CALL DllAbout(void * hParent)
{
    show_help(hParent);
}

void CALL DllConfig(void * hParent)
{
    show_help(hParent);
}

void CALL DllTest(void * hParent)
{
    (void)hParent;
}

void CALL ControllerCommand(int32_t Control, uint8_t * Command)
{
    (void)Control;
    (void)Command;
}

void CALL ReadController(int Control, uint8_t * Command)
{
    (void)Control;
    (void)Command;
}

void CALL RumbleCommand(int32_t Control, int32_t bRumble)
{
    (void)Control;
    (void)bRumble;
}

void CALL WM_KeyDown(uint32_t wParam, uint32_t lParam)
{
    (void)wParam;
    (void)lParam;
}

void CALL WM_KeyUp(uint32_t wParam, uint32_t lParam)
{
    (void)wParam;
    (void)lParam;
}

BOOL WINAPI DllMain(HINSTANCE hinst, DWORD reason, LPVOID reserved)
{
    (void)hinst;
    if (reason == DLL_PROCESS_ATTACH)
    {
        InitializeCriticalSection(&g_lock);
    }
    else if (reason == DLL_PROCESS_DETACH && reserved == NULL)
    {
        close_session();
        DeleteCriticalSection(&g_lock);
    }
    return TRUE;
}
