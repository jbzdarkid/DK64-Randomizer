/* DK64R Headless Video: a Project64 3.0 video plugin (spec 1.4) that renders nothing and creates no
   window or GL/D3D context. It reproduces only the register and interrupt side effects of
   Project64-video (Source/Project64-video, F3DEX2 dispatch table), so emulated timing matches a
   real HLE video plugin:
     ProcessDList    walks the task's display list; every G_RDPFULLSYNC raises MI_INTR_DP and calls
                     CheckInterrupts (rdp_fullsync), and an undefined opcode does the same and ends
                     the list (undef).
     ProcessRDPList  clears DPC_STATUS bit 1, runs the raw RDP commands in DPC_CURRENT..DPC_END the same
                     way (Sync_Full / undefined commands raise MI_INTR_DP) and sets DPC_START and
                     DPC_CURRENT to DPC_END.
   It never writes RDRAM, DMEM or IMEM. Every other export is a no-op.

   Environment: PJ64_VIDEO_LOG  optional append-mode log with per-second display list statistics. */
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <stdarg.h>
#include <stdio.h>
#include <string.h>
#include "pj64_gfx.h"

#define PLUGIN_NAME "DK64R Headless Video"
#define PATH_CHARS 1024
/* GFX_INFO carries no RDRAM size; DK64 always runs with the 8 MiB expansion pak. */
#define RDRAM_SIZE 0x800000u
#define BMASK (RDRAM_SIZE - 1) /* Project64-video: BMASK = RdramSize - 1 */
#define DL_STACK_SIZE 10       /* rdp.pc[]: G_DL calls are ignored once pc_i >= 9 */
#define MAX_DL_COMMANDS 2000000
#define RDP_MAXCMD 0x100000u /* rdp.h MAXCMD: ring buffer for raw RDP commands */
#define RDP_CMD_MASK (RDP_MAXCMD - 1)

/* Byte length of each raw RDP command (rdp.cpp rdp_command_length). */
static const uint8_t RDP_COMMAND_LENGTH[64] = {
    8, 8, 8, 8, 8, 8, 8, 8, 32, 48, 96, 112, 96, 112, 160, 176,
    8, 8, 8, 8, 8, 8, 8, 8, 8, 8, 8, 8, 8, 8, 8, 8,
    8, 8, 8, 8, 16, 16, 8, 8, 8, 8, 8, 8, 8, 8, 8, 8,
    8, 8, 8, 8, 8, 8, 8, 8, 8, 8, 8, 8, 8, 8, 8, 8,
};

typedef struct
{
    uint32_t pc[DL_STACK_SIZE];
    int pc_i;
    int dl_count; /* Commands left in a uc2_dlist_cnt call, -1 if none */
    uint32_t steps;
} DisplayList;

static CRITICAL_SECTION g_lock;
static GFX_INFO g_gfx;
static uint32_t g_segment[16];
static uint32_t g_rdp_data[RDP_MAXCMD];
static uint32_t g_rdp_ptr, g_rdp_cur;

static HANDLE g_log = INVALID_HANDLE_VALUE;
static unsigned long long g_stats_start;
static struct
{
    uint32_t dlists, fullsyncs, undefs, aborted, rdplists;
} g_stats;

static void log_line(const char * format, ...)
{
    char line[512];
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
    WriteFile(g_log, line, (DWORD)length, &written, NULL);
}

static void flush_stats(unsigned long long now)
{
    log_line("stats t=%llu ms=%llu dlists=%u fullsyncs=%u undefs=%u aborted=%u rdplists=%u", now, now - g_stats_start,
             g_stats.dlists, g_stats.fullsyncs, g_stats.undefs, g_stats.aborted, g_stats.rdplists);
    memset(&g_stats, 0, sizeof(g_stats));
    g_stats_start = now;
}

static void update_stats(void)
{
    unsigned long long now = GetTickCount64();
    if (g_log != INVALID_HANDLE_VALUE && now - g_stats_start >= 1000)
    {
        flush_stats(now);
    }
}

static void close_log(void)
{
    if (g_log != INVALID_HANDLE_VALUE)
    {
        CloseHandle(g_log);
        g_log = INVALID_HANDLE_VALUE;
    }
}

static void raise_dp_interrupt(void)
{
    *g_gfx.MI_INTR_REG |= MI_INTR_DP;
    g_gfx.CheckInterrupts();
}

static uint32_t segoffset(uint32_t address)
{
    return (g_segment[(address >> 24) & 0x0F] + (address & BMASK)) & BMASK;
}

/* Opcodes that Project64-video's F3DEX2 table (ucode.cpp "uCode 2") maps to undef(). */
static int f3dex2_undefined(uint32_t op)
{
    return (op >= 0x0C && op <= 0x0F) || (op >= 0x20 && op <= 0xBF) || (op >= 0xC1 && op <= 0xC7) || (op >= 0xD0 && op <= 0xD2);
}

/* Raw RDP commands that rdp.cpp's rdp_command_table maps to undef(). */
static int rdp_undefined(uint32_t cmd)
{
    return (cmd >= 0x01 && cmd <= 0x07) || (cmd >= 0x10 && cmd <= 0x23) || cmd == 0x31;
}

/* Byte of RDRAM as Project64 stores it (32-bit words in host order), as rdp_texrect reads it. */
static uint8_t rdram_byte(uint32_t address)
{
    return address < RDRAM_SIZE ? g_gfx.RDRAM[address] : 0;
}

/* Loads the next command like rdp.cpp's ProcessDList loop. Returns 0 if a guard ends the walk. */
static int fetch_command(DisplayList * dl, uint32_t * w0, uint32_t * w1)
{
    const uint32_t * rdram = (const uint32_t *)g_gfx.RDRAM;
    uint32_t address, index;

    if (dl->pc_i < 0 || ++dl->steps > MAX_DL_COMMANDS)
    {
        return 0;
    }
    address = dl->pc[dl->pc_i] & BMASK;
    index = address >> 2;
    if (index + 1 >= RDRAM_SIZE / 4)
    {
        return 0;
    }
    *w0 = rdram[index];
    *w1 = rdram[index + 1];
    dl->pc[dl->pc_i] = (address + 8) & BMASK;
    return 1;
}

static void count_down(DisplayList * dl)
{
    if (dl->dl_count != -1 && --dl->dl_count == 0)
    {
        dl->dl_count = -1;
        dl->pc_i--;
    }
}

/* Follows Project64-video's control flow for F3DEX2. Vertex-dependent commands (uc2_culldl,
   uc1_branch_z) are treated as not culled / not taken. Returns 0 if a guard ended the walk. */
static int walk_display_list(uint32_t start)
{
    DisplayList dl;
    uint32_t w0, w1;
    int halt = 0;

    dl.pc[0] = start;
    dl.pc_i = 0;
    dl.dl_count = -1;
    dl.steps = 0;
    while (!halt)
    {
        uint32_t op;

        if (!fetch_command(&dl, &w0, &w1))
        {
            return 0;
        }
        op = w0 >> 24;
        switch (op)
        {
        case 0xD5: /* uc2_dlist_cnt */
        {
            uint32_t address = segoffset(w1) & BMASK;
            if (address != 0 && dl.pc_i < DL_STACK_SIZE - 1)
            {
                dl.pc[++dl.pc_i] = address;
                dl.dl_count = (int)(w0 & 0xFF) + 1;
            }
            break;
        }
        case 0xDB: /* uc2_moveword: only G_MW_SEGMENT affects the walk */
            if (((w0 >> 16) & 0xFF) == 0x06 && (w1 & BMASK) < BMASK)
            {
                g_segment[((w0 & 0xFFFF) >> 2) & 0x0F] = w1;
            }
            break;
        case 0xDE: /* uc0_displaylist */
        {
            uint32_t address = segoffset(w1) & 0x00FFFFFF;
            uint32_t mode = (w0 >> 16) & 0xFF;
            if (address == dl.pc[dl.pc_i] - 8)
            {
                break; /* A G_DL that targets itself is not executed */
            }
            if (mode == 0 && dl.pc_i < DL_STACK_SIZE - 1)
            {
                dl.pc[++dl.pc_i] = address;
            }
            else if (mode == 1)
            {
                dl.pc[dl.pc_i] = address;
            }
            break;
        }
        case 0xDF: /* uc0_enddl */
            if (dl.pc_i == 0)
            {
                halt = 1;
            }
            dl.pc_i--;
            break;
        case 0xE1: /* uc1_rdphalf_1 -> rdphalf_1 gathers an embedded triangle up to an 0xB3 command */
            if ((w1 >> 24) >= 0xC8 && (w1 >> 24) <= 0xCF)
            {
                /* It shares the raw RDP ring buffer with ProcessRDPList and leaves the words in it. */
                g_rdp_ptr = g_rdp_cur = 0;
                do
                {
                    g_rdp_data[g_rdp_ptr] = w1;
                    g_rdp_ptr = (g_rdp_ptr + 1) & RDP_CMD_MASK;
                    count_down(&dl);
                    if (!fetch_command(&dl, &w0, &w1))
                    {
                        return 0;
                    }
                } while ((w0 >> 24) != 0xB3);
                g_rdp_data[g_rdp_ptr] = w1;
                g_rdp_ptr = (g_rdp_ptr + 1) & RDP_CMD_MASK;
            }
            break;
        case 0xE4: /* rdp_texrect: skips the RDPHALF commands that carry its texture coordinates */
        case 0xE5:
        {
            uint32_t next = dl.pc[dl.pc_i];
            uint8_t half1 = rdram_byte(next + 3), half2 = rdram_byte(next + 11);
            if ((half1 == 0xE1 && half2 == 0xF1) || (half1 == 0xB4 && half2 == 0xB3) || (half1 == 0xB3 && half2 == 0xB2))
            {
                dl.pc[dl.pc_i] += 16;
            }
            else
            {
                dl.pc[dl.pc_i] += 8;
            }
            break;
        }
        case 0xE9: /* rdp_fullsync */
            raise_dp_interrupt();
            g_stats.fullsyncs++;
            break;
        default:
            if (f3dex2_undefined(op))
            {
                raise_dp_interrupt();
                g_stats.undefs++;
                halt = 1;
            }
            break;
        }
        count_down(&dl);
    }
    return 1;
}

/* rdp.cpp READ_RDP_DATA: DMEM when DPC_STATUS.XBUS_DMEM_DMA is set, otherwise RDRAM. */
static uint32_t read_rdp_word(uint32_t address)
{
    if (*g_gfx.DPC_STATUS_REG & 0x1)
    {
        return ((const uint32_t *)g_gfx.DMEM)[(address & 0xFFF) >> 2];
    }
    return (address >> 2) < RDRAM_SIZE / 4 ? ((const uint32_t *)g_gfx.RDRAM)[address >> 2] : 0;
}

void CALL ProcessDList(void)
{
    uint32_t start;

    EnterCriticalSection(&g_lock);
    if (g_gfx.RDRAM != NULL && g_gfx.DMEM != NULL && g_gfx.MI_INTR_REG != NULL && g_gfx.CheckInterrupts != NULL)
    {
        /* OSTask.data_ptr. The RSP plugin only calls this for graphics tasks, so the task type is not checked. */
        start = *(const uint32_t *)(g_gfx.DMEM + 0xFF0);
        if (start != 0)
        {
            g_stats.dlists++;
            if (!walk_display_list(start))
            {
                g_stats.aborted++;
            }
            update_stats();
        }
    }
    LeaveCriticalSection(&g_lock);
}

void CALL ProcessRDPList(void)
{
    uint32_t length, i;
    int complete = 1;

    EnterCriticalSection(&g_lock);
    if (g_gfx.RDRAM == NULL || g_gfx.DMEM == NULL || g_gfx.MI_INTR_REG == NULL || g_gfx.CheckInterrupts == NULL ||
        g_gfx.DPC_START_REG == NULL || g_gfx.DPC_END_REG == NULL || g_gfx.DPC_CURRENT_REG == NULL || g_gfx.DPC_STATUS_REG == NULL)
    {
        LeaveCriticalSection(&g_lock);
        return;
    }
    length = *g_gfx.DPC_END_REG - *g_gfx.DPC_CURRENT_REG;
    *g_gfx.DPC_STATUS_REG &= ~0x0002u;
    if (*g_gfx.DPC_END_REG <= *g_gfx.DPC_CURRENT_REG)
    {
        LeaveCriticalSection(&g_lock);
        return;
    }
    g_stats.rdplists++;
    if (length > RDP_MAXCMD * 4)
    {
        length = RDP_MAXCMD * 4;
        g_stats.aborted++;
    }
    for (i = 0; i < length; i += 4)
    {
        g_rdp_data[g_rdp_ptr] = read_rdp_word(*g_gfx.DPC_CURRENT_REG + i);
        g_rdp_ptr = (g_rdp_ptr + 1) & RDP_CMD_MASK;
    }
    while (g_rdp_cur != g_rdp_ptr)
    {
        uint32_t cmd = (g_rdp_data[g_rdp_cur] >> 24) & 0x3F;
        /* An incomplete command stays in the ring until the next call. */
        if (((g_rdp_ptr - g_rdp_cur) & RDP_CMD_MASK) * 4 < RDP_COMMAND_LENGTH[cmd])
        {
            complete = 0;
            break;
        }
        if (cmd == 0x29)
        {
            raise_dp_interrupt();
            g_stats.fullsyncs++;
        }
        else if (rdp_undefined(cmd))
        {
            raise_dp_interrupt();
            g_stats.undefs++;
        }
        g_rdp_cur = (g_rdp_cur + RDP_COMMAND_LENGTH[cmd] / 4) & RDP_CMD_MASK;
    }
    if (complete)
    {
        g_rdp_ptr = g_rdp_cur = 0;
    }
    *g_gfx.DPC_START_REG = *g_gfx.DPC_CURRENT_REG = *g_gfx.DPC_END_REG;
    update_stats();
    LeaveCriticalSection(&g_lock);
}

void CALL GetDllInfo(PLUGIN_INFO * PluginInfo)
{
    memset(PluginInfo, 0, sizeof(*PluginInfo));
    PluginInfo->Version = GFX_SPECS_VERSION;
    PluginInfo->Type = PLUGIN_TYPE_GFX;
    strcpy_s(PluginInfo->Name, sizeof(PluginInfo->Name), PLUGIN_NAME);
    PluginInfo->NormalMemory = FALSE;
    PluginInfo->MemoryBswaped = TRUE;
}

int32_t CALL InitiateGFX(GFX_INFO Gfx_Info)
{
    EnterCriticalSection(&g_lock);
    g_gfx = Gfx_Info;
    LeaveCriticalSection(&g_lock);
    return TRUE;
}

void CALL RomOpen(void)
{
    wchar_t path[PATH_CHARS];
    DWORD length = GetEnvironmentVariableW(L"PJ64_VIDEO_LOG", path, PATH_CHARS);

    EnterCriticalSection(&g_lock);
    close_log();
    memset(&g_stats, 0, sizeof(g_stats));
    g_stats_start = GetTickCount64();
    if (length > 0 && length < PATH_CHARS)
    {
        g_log = CreateFileW(path, FILE_APPEND_DATA, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, NULL, OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL, NULL);
    }
    log_line("open t=%llu", g_stats_start);
    LeaveCriticalSection(&g_lock);
}

void CALL RomClosed(void)
{
    unsigned long long now = GetTickCount64();

    EnterCriticalSection(&g_lock);
    if (g_stats.dlists != 0 || g_stats.rdplists != 0)
    {
        flush_stats(now);
    }
    log_line("close t=%llu", now);
    close_log();
    LeaveCriticalSection(&g_lock);
}

void CALL CloseDLL(void)
{
    EnterCriticalSection(&g_lock);
    close_log();
    LeaveCriticalSection(&g_lock);
}

void CALL PluginLoaded(void)
{
}

static void show_about(void * hParent)
{
    MessageBoxA((HWND)hParent,
                PLUGIN_NAME "\n\n"
                "Renders nothing. Only raises the DP interrupt where Project64-video would "
                "(G_RDPFULLSYNC and undefined display list commands) and updates the DPC registers for raw RDP lists.\n\n"
                "PJ64_VIDEO_LOG = optional log file for per-second display list statistics",
                PLUGIN_NAME, MB_OK | MB_ICONINFORMATION);
}

void CALL DllAbout(void * hParent)
{
    show_about(hParent);
}

void CALL DllConfig(void * hParent)
{
    show_about(hParent);
}

void CALL DllTest(void * hParent)
{
    (void)hParent;
}

void CALL CaptureScreen(const char * Directory)
{
    (void)Directory;
}

void CALL ChangeWindow(void)
{
}

void CALL DrawScreen(void)
{
}

void CALL MoveScreen(int32_t xpos, int32_t ypos)
{
    (void)xpos;
    (void)ypos;
}

void CALL ShowCFB(void)
{
}

void CALL SoftReset(void)
{
}

void CALL UpdateScreen(void)
{
}

void CALL ViStatusChanged(void)
{
}

void CALL ViWidthChanged(void)
{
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
        close_log();
        DeleteCriticalSection(&g_lock);
    }
    return TRUE;
}
