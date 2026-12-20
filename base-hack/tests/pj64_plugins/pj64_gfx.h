/* Project64 video plugin API (spec 1.4). GFX_INFO is laid out as Project64-core/Plugins/GFXPlugin.cpp
   passes it on Windows (same as Project64-video/Gfx_1.3.h). */
#pragma once
#include "pj64_plugin.h"

#define GFX_SPECS_VERSION 0x0104
#define MI_INTR_DP 0x20u

typedef struct
{
    void * hWnd;
    void * hStatusBar;
    int32_t MemoryBswaped; /* RDRAM/DMEM/IMEM hold 32-bit words in host byte order */
    uint8_t * HEADER;
    uint8_t * RDRAM;
    uint8_t * DMEM;
    uint8_t * IMEM;

    uint32_t * MI_INTR_REG;

    uint32_t * DPC_START_REG;
    uint32_t * DPC_END_REG;
    uint32_t * DPC_CURRENT_REG;
    uint32_t * DPC_STATUS_REG;
    uint32_t * DPC_CLOCK_REG;
    uint32_t * DPC_BUFBUSY_REG;
    uint32_t * DPC_PIPEBUSY_REG;
    uint32_t * DPC_TMEM_REG;

    uint32_t * VI_STATUS_REG;
    uint32_t * VI_ORIGIN_REG;
    uint32_t * VI_WIDTH_REG;
    uint32_t * VI_INTR_REG;
    uint32_t * VI_V_CURRENT_LINE_REG;
    uint32_t * VI_TIMING_REG;
    uint32_t * VI_V_SYNC_REG;
    uint32_t * VI_H_SYNC_REG;
    uint32_t * VI_LEAP_REG;
    uint32_t * VI_H_START_REG;
    uint32_t * VI_V_START_REG;
    uint32_t * VI_V_BURST_REG;
    uint32_t * VI_X_SCALE_REG;
    uint32_t * VI_Y_SCALE_REG;

    void(CALL * CheckInterrupts)(void);
} GFX_INFO;
