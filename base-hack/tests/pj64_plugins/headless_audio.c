/* Headless Project64 3.0 audio plugin: accepts every audio DMA and plays nothing.

   Project64-Audio blocks the emulator's CPU thread in AiLenChanged until its sound buffer
   drains (Driver/SoundBase.cpp). On a machine without an audio device, e.g. a VM whose remote
   desktop session is disconnected, nothing drains it and emulation hangs.

   Dropping the samples does not change emulation: with "Fixed Audio" (Project64's default) the
   core times AI DMA, AI_LEN/AI_STATUS reads and AI interrupts itself (N64System/Mips/Audio.cpp),
   CheckInterrupts() masks out the plugin's MI_INTR bits, and the CheckInterrupts pointer handed
   to audio plugins is a dummy. Project64-Audio's own ProcessAList is a no-op as well. */
#include <windows.h>
#include <string.h>

#include "pj64_plugin.h"

typedef struct
{
    void * hwnd;
    void * hinst;
    int32_t MemoryBswaped;
    uint8_t * HEADER;
    uint8_t * RDRAM;
    uint8_t * DMEM;
    uint8_t * IMEM;
    uint32_t * MI_INTR_REG;
    uint32_t * AI_DRAM_ADDR_REG;
    uint32_t * AI_LEN_REG;
    uint32_t * AI_CONTROL_REG;
    uint32_t * AI_STATUS_REG;
    uint32_t * AI_DACRATE_REG;
    uint32_t * AI_BITRATE_REG;
    void(CALL * CheckInterrupts)(void);
} AUDIO_INFO;

void CALL GetDllInfo(PLUGIN_INFO * PluginInfo)
{
    memset(PluginInfo, 0, sizeof(*PluginInfo));
    PluginInfo->Version = 0x0101; /* Same as Project64-Audio; needs no PluginLoaded export. */
    PluginInfo->Type = PLUGIN_TYPE_AUDIO;
    strcpy_s(PluginInfo->Name, sizeof(PluginInfo->Name), "DK64R Headless Audio");
    PluginInfo->NormalMemory = FALSE;
    PluginInfo->MemoryBswaped = TRUE;
}

int32_t CALL InitiateAudio(AUDIO_INFO Audio_Info)
{
    (void)Audio_Info;
    return TRUE;
}

void CALL AiDacrateChanged(int32_t SystemType)
{
    (void)SystemType;
}

void CALL AiLenChanged(void)
{
}

uint32_t CALL AiReadLength(void)
{
    return 0;
}

void CALL ProcessAList(void)
{
}

void CALL RomOpen(void)
{
}

void CALL RomClosed(void)
{
}

void CALL CloseDLL(void)
{
}

void CALL DllAbout(void * hParent)
{
    MessageBoxA((HWND)hParent, "Plays no sound; Project64's Fixed Audio timing drives the game.", "DK64R Headless Audio", MB_OK);
}

void CALL DllConfig(void * hParent)
{
    DllAbout(hParent);
}

void CALL DllTest(void * hParent)
{
    (void)hParent;
}
