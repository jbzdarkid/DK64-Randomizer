/* Definitions shared by all Project64 plugin types (Project64-core/Plugins/PluginBase.h). */
#pragma once
#include <stdint.h>

#define CALL __cdecl

enum { PLUGIN_TYPE_GFX = 2, PLUGIN_TYPE_AUDIO = 3, PLUGIN_TYPE_CONTROLLER = 4 };

typedef struct
{
    uint16_t Version;
    uint16_t Type;
    char Name[100];
    int32_t NormalMemory;
    int32_t MemoryBswaped;
} PLUGIN_INFO;
