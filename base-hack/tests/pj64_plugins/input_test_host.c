/* Test host for scripted_input.dll. Loads the plugin the way Project64 3.0 does, gives it a hidden
   window as the "main window", and polls all 4 controllers from a separate "CPU" thread while the
   main thread pumps messages, like Project64's UI thread.

   Usage: input_test_host <scripted_input.dll> <polls>
   Output: "bit <field> <hex>" (BUTTONS bitfield layout), "info ...", "control ...",
           "poll <epoch> <poll> <hex>" per controller-0 poll, and
           "cmd <id> poll=<n> sent=<0|1> in_getkeys=<0|1>" per received WM_COMMAND.
           Exit code is non-zero if a structural check failed. */
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <stdio.h>
#include <stdlib.h>
#include "pj64_controller.h"

#define MAX_COMMANDS 256
#define ID_SYSTEM_RESTORE 4157

typedef void(CALL * GetDllInfoFn)(PLUGIN_INFO *);
typedef void(CALL * VoidFn)(void);
typedef void(CALL * InitiateControllersFn)(CONTROL_INFO *);
typedef void(CALL * GetKeysFn)(int32_t, BUTTONS *);

/* Everything Project64 3.0 resolves from a controller plugin (PluginBase.cpp, ControllerPlugin.cpp),
   except the optional Set*Setting* hooks, plus DllTest from the spec. */
static const char * const REQUIRED_EXPORTS[] = {
    "GetDllInfo", "CloseDLL", "RomOpen", "RomClosed", "PluginLoaded", "DllConfig", "DllAbout", "DllTest",
    "InitiateControllers", "ControllerCommand", "GetKeys", "ReadController", "WM_KeyDown", "WM_KeyUp", "RumbleCommand",
};

static struct
{
    UINT id;
    LONG poll;
    LONG sent;
    LONG in_getkeys;
} g_commands[MAX_COMMANDS];
static volatile LONG g_command_count;
static volatile LONG g_current_poll = -1;
static volatile LONG g_in_getkeys;
static HWND g_window;
static HANDLE g_drained;
static GetKeysFn g_get_keys;
static void(CALL * g_rom_open)(void);
static void(CALL * g_rom_closed)(void);
static int g_polls;
static int g_failed;

static LRESULT CALLBACK WndProc(HWND hwnd, UINT msg, WPARAM wParam, LPARAM lParam)
{
    if (msg == WM_COMMAND)
    {
        if (g_command_count < MAX_COMMANDS)
        {
            g_commands[g_command_count].id = LOWORD(wParam);
            g_commands[g_command_count].poll = g_current_poll;
            g_commands[g_command_count].sent = InSendMessage(); /* Sent from the CPU thread, not posted */
            g_commands[g_command_count].in_getkeys = g_in_getkeys;
            InterlockedIncrement(&g_command_count);
        }
        return 0;
    }
    if (msg == WM_APP)
    {
        SetEvent(g_drained);
        return 0;
    }
    return DefWindowProcW(hwnd, msg, wParam, lParam);
}

static DWORD WINAPI CpuThread(LPVOID unused)
{
    unsigned epoch = 0, poll = 0;
    LONG i, c, seen = 0;

    (void)unused;
    for (i = 0; i < g_polls; i++)
    {
        BUTTONS keys, other;
        int control, loaded = 0;

        InterlockedExchange(&g_current_poll, i);
        InterlockedExchange(&g_in_getkeys, 1);
        keys.Value = 0xFFFFFFFF;
        g_get_keys(0, &keys);
        InterlockedExchange(&g_in_getkeys, 0);
        for (control = 1; control < 4; control++)
        {
            other.Value = 0xFFFFFFFF;
            g_get_keys(control, &other);
            if (other.Value != 0)
            {
                printf("error control %d returned %08X\n", control, other.Value);
                g_failed = 1;
            }
        }
        /* The posted queue is FIFO, so once WM_APP is handled every command posted during this poll was seen. */
        PostMessageW(g_window, WM_APP, 0, 0);
        WaitForSingleObject(g_drained, INFINITE);

        printf("poll %u %u %08X\n", epoch, poll, keys.Value);
        for (c = seen; c < g_command_count; c++)
        {
            loaded |= g_commands[c].id == ID_SYSTEM_RESTORE;
        }
        seen = g_command_count;
        if (loaded)
        {
            /* Like Project64's LoadState(): Reset() calls RomClosed() then RomOpen() on every plugin. */
            g_rom_closed();
            g_rom_open();
            epoch++;
            poll = 0;
        }
        else
        {
            poll++;
        }
    }
    return 0;
}

static void print_bit_layout(void)
{
    BUTTONS b;
#define SHOW(field, value) \
    b.Value = 0;           \
    b.field = value;       \
    printf("bit %s %08X\n", #field, b.Value)
    SHOW(R_DPAD, 1);
    SHOW(L_DPAD, 1);
    SHOW(D_DPAD, 1);
    SHOW(U_DPAD, 1);
    SHOW(START_BUTTON, 1);
    SHOW(Z_TRIG, 1);
    SHOW(B_BUTTON, 1);
    SHOW(A_BUTTON, 1);
    SHOW(R_CBUTTON, 1);
    SHOW(L_CBUTTON, 1);
    SHOW(D_CBUTTON, 1);
    SHOW(U_CBUTTON, 1);
    SHOW(R_TRIG, 1);
    SHOW(L_TRIG, 1);
    SHOW(X_AXIS, -1);
    SHOW(Y_AXIS, -1);
#undef SHOW
}

int main(int argc, char ** argv)
{
    HMODULE dll;
    PLUGIN_INFO info;
    CONTROL controls[4];
    CONTROL_INFO control_info;
    uint8_t header[0x40] = { 0 };
    WNDCLASSW window_class = { 0 };
    HANDLE thread;
    MSG msg;
    size_t i;
    LONG c;

    if (argc != 3)
    {
        fprintf(stderr, "usage: input_test_host <scripted_input.dll> <polls>\n");
        return 2;
    }
    g_polls = atoi(argv[2]);
    print_bit_layout();

    dll = LoadLibraryA(argv[1]);
    if (dll == NULL)
    {
        printf("error LoadLibrary failed err=%lu\n", GetLastError());
        return 1;
    }
    for (i = 0; i < sizeof(REQUIRED_EXPORTS) / sizeof(REQUIRED_EXPORTS[0]); i++)
    {
        if (GetProcAddress(dll, REQUIRED_EXPORTS[i]) == NULL)
        {
            printf("error missing export %s\n", REQUIRED_EXPORTS[i]);
            g_failed = 1;
        }
    }
    if (g_failed)
    {
        return 1;
    }
    g_get_keys = (GetKeysFn)GetProcAddress(dll, "GetKeys");

    memset(&info, 0, sizeof(info));
    ((GetDllInfoFn)GetProcAddress(dll, "GetDllInfo"))(&info);
    printf("info version=%04X type=%u name=%s\n", info.Version, info.Type, info.Name);
    if (info.Type != PLUGIN_TYPE_CONTROLLER || info.Version != CONTROLLER_SPECS_VERSION)
    {
        printf("error unexpected plugin info\n");
        return 1;
    }
    ((VoidFn)GetProcAddress(dll, "PluginLoaded"))();

    window_class.lpfnWndProc = WndProc;
    window_class.hInstance = GetModuleHandleW(NULL);
    window_class.lpszClassName = L"ScriptedInputTestHost";
    RegisterClassW(&window_class);
    g_window = CreateWindowExW(0, window_class.lpszClassName, L"", 0, 0, 0, 0, 0, HWND_MESSAGE, NULL, window_class.hInstance, NULL);
    g_drained = CreateEventW(NULL, FALSE, FALSE, NULL);
    if (g_window == NULL || g_drained == NULL)
    {
        printf("error window setup failed err=%lu\n", GetLastError());
        return 1;
    }

    memset(controls, 0xFF, sizeof(controls));
    control_info.hMainWindow = g_window;
    control_info.hinst = window_class.hInstance;
    control_info.MemoryBswaped = TRUE;
    control_info.HEADER = header;
    control_info.Controls = controls;
    ((InitiateControllersFn)GetProcAddress(dll, "InitiateControllers"))(&control_info);
    for (i = 0; i < 4; i++)
    {
        int expected_present = i == 0, expected_plugin = i == 0 ? PLUGIN_MEMPAK : PLUGIN_NONE;
        printf("control %u present=%d raw=%d plugin=%d\n", (unsigned)i, controls[i].Present, controls[i].RawData, controls[i].Plugin);
        if (controls[i].Present != expected_present || controls[i].RawData != 0 || controls[i].Plugin != expected_plugin)
        {
            printf("error unexpected control %u\n", (unsigned)i);
            g_failed = 1;
        }
    }

    g_rom_open = (VoidFn)GetProcAddress(dll, "RomOpen");
    g_rom_closed = (VoidFn)GetProcAddress(dll, "RomClosed");
    g_rom_open();
    thread = CreateThread(NULL, 0, CpuThread, NULL, 0, NULL);
    if (thread == NULL)
    {
        printf("error CreateThread failed err=%lu\n", GetLastError());
        return 1;
    }
    for (;;)
    {
        DWORD wait = MsgWaitForMultipleObjects(1, &thread, FALSE, INFINITE, QS_ALLINPUT);
        while (PeekMessageW(&msg, NULL, 0, 0, PM_REMOVE))
        {
            DispatchMessageW(&msg);
        }
        if (wait != WAIT_OBJECT_0 + 1)
        {
            break;
        }
    }
    CloseHandle(thread);
    ((VoidFn)GetProcAddress(dll, "RomClosed"))();
    ((VoidFn)GetProcAddress(dll, "CloseDLL"))();

    for (c = 0; c < g_command_count; c++)
    {
        printf("cmd %u poll=%ld sent=%ld in_getkeys=%ld\n", g_commands[c].id, g_commands[c].poll, g_commands[c].sent, g_commands[c].in_getkeys);
    }
    DestroyWindow(g_window);
    FreeLibrary(dll);
    return g_failed;
}
