/* Test host for headless_video.dll. Loads the plugin the way Project64 3.0 does, passes it a fake
   GFX_INFO with an 8 MiB RDRAM buffer and DMEM in Project64's layout (32-bit words in host byte
   order), then runs commands from stdin:
     rdram <addr> <word>...   store guest (big-endian) words at a word-aligned RDRAM address
     dmem <offset> <word>...  same for DMEM
     reg <name> <value>       set a register, e.g. MI_INTR, DPC_CURRENT, DPC_END, DPC_STATUS
     call <export>            call an export (void(void), or MoveScreen/CaptureScreen with dummy args)
     state                    print "state checks=<n> mi_at_check=<hex> <reg>=<hex>..."
   All numbers are hex. Prints "info ..." at startup. Exits non-zero if an export is missing, the
   plugin info is wrong, a command is invalid, or the plugin wrote to RDRAM/DMEM/IMEM/HEADER. */
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "pj64_gfx.h"

#define RDRAM_SIZE 0x800000u
#define DMEM_SIZE 0x1000u

typedef void(CALL * GetDllInfoFn)(PLUGIN_INFO *);
typedef int32_t(CALL * InitiateGFXFn)(GFX_INFO);
typedef void(CALL * VoidFn)(void);
typedef void(CALL * MoveScreenFn)(int32_t, int32_t);
typedef void(CALL * CaptureScreenFn)(const char *);

/* Everything Project64 3.0 resolves from a spec 1.4 video plugin (PluginBase.cpp, GFXPlugin.cpp),
   except the optional settings/debugger/ROM browser hooks, plus DllTest from the spec. */
static const char * const REQUIRED_EXPORTS[] = {
    "GetDllInfo", "CloseDLL", "RomOpen", "RomClosed", "PluginLoaded", "DllConfig", "DllAbout", "DllTest",
    "InitiateGFX", "ChangeWindow", "DrawScreen", "MoveScreen", "ProcessDList", "UpdateScreen",
    "ViStatusChanged", "ViWidthChanged", "SoftReset", "ProcessRDPList", "CaptureScreen", "ShowCFB",
};

static const char * const REG_NAMES[] = {
    "MI_INTR", "DPC_START", "DPC_END", "DPC_CURRENT", "DPC_STATUS", "DPC_CLOCK", "DPC_BUFBUSY", "DPC_PIPEBUSY",
    "DPC_TMEM", "VI_STATUS", "VI_ORIGIN", "VI_WIDTH", "VI_INTR", "VI_V_CURRENT_LINE", "VI_TIMING", "VI_V_SYNC",
    "VI_H_SYNC", "VI_LEAP", "VI_H_START", "VI_V_START", "VI_V_BURST", "VI_X_SCALE", "VI_Y_SCALE",
};
#define REG_COUNT (sizeof(REG_NAMES) / sizeof(REG_NAMES[0]))

static uint32_t g_regs[REG_COUNT];
static uint32_t g_checks, g_mi_at_check;
static int g_failed;

static void CALL CheckInterrupts(void)
{
    g_checks++;
    g_mi_at_check = g_regs[0];
}

typedef struct
{
    const char * name;
    uint8_t * memory;
    uint8_t * shadow;
    size_t size;
} Memory;

static int store_words(const Memory * memory, char ** tokens, int count)
{
    unsigned long address;
    int i;

    if (count < 1)
    {
        return 0;
    }
    address = strtoul(tokens[0], NULL, 16);
    if (address % 4 != 0 || address + 4 * (unsigned long)(count - 1) > memory->size)
    {
        return 0;
    }
    for (i = 1; i < count; i++, address += 4)
    {
        uint32_t word = (uint32_t)strtoul(tokens[i], NULL, 16);
        memcpy(memory->memory + address, &word, 4);
        memcpy(memory->shadow + address, &word, 4);
    }
    return 1;
}

int main(int argc, char ** argv)
{
    static uint8_t dmem[DMEM_SIZE], dmem_shadow[DMEM_SIZE], imem[DMEM_SIZE], imem_shadow[DMEM_SIZE];
    static uint8_t header[0x40], header_shadow[0x40];
    Memory memories[4];
    HMODULE dll;
    PLUGIN_INFO info;
    GFX_INFO gfx;
    uint32_t * regs[REG_COUNT];
    char line[65536];
    size_t i;

    if (argc != 2)
    {
        fprintf(stderr, "usage: video_test_host <headless_video.dll>\n");
        return 2;
    }
    memories[0].name = "RDRAM";
    memories[0].memory = calloc(RDRAM_SIZE, 1);
    memories[0].shadow = calloc(RDRAM_SIZE, 1);
    memories[0].size = RDRAM_SIZE;
    memories[1].name = "DMEM";
    memories[1].memory = dmem;
    memories[1].shadow = dmem_shadow;
    memories[1].size = DMEM_SIZE;
    memories[2].name = "IMEM";
    memories[2].memory = imem;
    memories[2].shadow = imem_shadow;
    memories[2].size = DMEM_SIZE;
    memories[3].name = "HEADER";
    memories[3].memory = header;
    memories[3].shadow = header_shadow;
    memories[3].size = sizeof(header);
    if (memories[0].memory == NULL || memories[0].shadow == NULL)
    {
        printf("error out of memory\n");
        return 1;
    }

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

    memset(&info, 0, sizeof(info));
    ((GetDllInfoFn)GetProcAddress(dll, "GetDllInfo"))(&info);
    printf("info version=%04X type=%u bswap=%d name=%s\n", info.Version, info.Type, info.MemoryBswaped, info.Name);
    /* PluginBase.cpp ValidPluginVersion: video plugins need MemoryBswaped and version 0x0102-0x0104. */
    if (info.Type != PLUGIN_TYPE_GFX || info.Version != GFX_SPECS_VERSION || !info.MemoryBswaped)
    {
        printf("error unexpected plugin info\n");
        return 1;
    }
    ((VoidFn)GetProcAddress(dll, "PluginLoaded"))();

    for (i = 0; i < REG_COUNT; i++)
    {
        regs[i] = &g_regs[i];
    }
    memset(&gfx, 0, sizeof(gfx));
    gfx.MemoryBswaped = TRUE;
    gfx.HEADER = header;
    gfx.RDRAM = memories[0].memory;
    gfx.DMEM = dmem;
    gfx.IMEM = imem;
    /* The register pointers in GFX_INFO are contiguous and in REG_NAMES order. */
    C_ASSERT(offsetof(GFX_INFO, CheckInterrupts) - offsetof(GFX_INFO, MI_INTR_REG) == sizeof(regs));
    memcpy(&gfx.MI_INTR_REG, regs, sizeof(regs));
    gfx.CheckInterrupts = CheckInterrupts;
    printf("initiate=%d\n", ((InitiateGFXFn)GetProcAddress(dll, "InitiateGFX"))(gfx));

    while (fgets(line, sizeof(line), stdin) != NULL)
    {
        static char * tokens[8192];
        char * context = NULL;
        char * token = strtok_s(line, " \t\r\n", &context);
        int count = 0, ok = 1;

        while (token != NULL && count < (int)(sizeof(tokens) / sizeof(tokens[0])))
        {
            tokens[count++] = token;
            token = strtok_s(NULL, " \t\r\n", &context);
        }
        if (count == 0)
        {
            continue;
        }
        if (strcmp(tokens[0], "rdram") == 0 || strcmp(tokens[0], "dmem") == 0)
        {
            ok = store_words(&memories[tokens[0][0] == 'r' ? 0 : 1], tokens + 1, count - 1);
        }
        else if (strcmp(tokens[0], "reg") == 0)
        {
            ok = 0;
            for (i = 0; count == 3 && i < REG_COUNT; i++)
            {
                if (strcmp(tokens[1], REG_NAMES[i]) == 0)
                {
                    g_regs[i] = (uint32_t)strtoul(tokens[2], NULL, 16);
                    ok = 1;
                }
            }
        }
        else if (strcmp(tokens[0], "call") == 0)
        {
            FARPROC function = count == 2 ? GetProcAddress(dll, tokens[1]) : NULL;
            ok = function != NULL;
            if (ok && strcmp(tokens[1], "MoveScreen") == 0)
            {
                ((MoveScreenFn)function)(10, 20);
            }
            else if (ok && strcmp(tokens[1], "CaptureScreen") == 0)
            {
                ((CaptureScreenFn)function)("C:\\");
            }
            else if (ok)
            {
                ((VoidFn)function)();
            }
            for (i = 0; ok && i < sizeof(memories) / sizeof(memories[0]); i++)
            {
                if (memcmp(memories[i].memory, memories[i].shadow, memories[i].size) != 0)
                {
                    printf("error %s wrote %s\n", tokens[1], memories[i].name);
                    g_failed = 1;
                    memcpy(memories[i].shadow, memories[i].memory, memories[i].size);
                }
            }
        }
        else if (strcmp(tokens[0], "state") == 0)
        {
            printf("state checks=%u mi_at_check=%08X", g_checks, g_mi_at_check);
            for (i = 0; i < REG_COUNT; i++)
            {
                printf(" %s=%08X", REG_NAMES[i], g_regs[i]);
            }
            printf("\n");
        }
        else
        {
            ok = 0;
        }
        if (!ok)
        {
            printf("error bad command %s\n", tokens[0]);
            g_failed = 1;
        }
    }
    FreeLibrary(dll);
    return g_failed;
}
