/* Project64 controller plugin API, mirrored from Project64's
   Source/Project64-input/ControllerSpec1.1.h (and Project64-core's ControllerPlugin.h)
   so that it can be used from plain C. */
#pragma once
#include "pj64_plugin.h"

#define CONTROLLER_SPECS_VERSION 0x0102

enum { PLUGIN_NONE = 1, PLUGIN_MEMPAK = 2, PLUGIN_RUMBLE_PAK = 3, PLUGIN_TRANSFER_PAK = 4, PLUGIN_RAW = 5 };

typedef struct
{
    int32_t Present;
    int32_t RawData;
    int32_t Plugin;
} CONTROL;

typedef struct
{
    void * hMainWindow;
    void * hinst;
    int32_t MemoryBswaped;
    uint8_t * HEADER;
    CONTROL * Controls; /* Array of 4 controllers */
} CONTROL_INFO;

#pragma warning(push)
#pragma warning(disable : 4201) /* nameless struct/union */
typedef union
{
    uint32_t Value;
    struct
    {
        unsigned R_DPAD : 1;
        unsigned L_DPAD : 1;
        unsigned D_DPAD : 1;
        unsigned U_DPAD : 1;
        unsigned START_BUTTON : 1;
        unsigned Z_TRIG : 1;
        unsigned B_BUTTON : 1;
        unsigned A_BUTTON : 1;

        unsigned R_CBUTTON : 1;
        unsigned L_CBUTTON : 1;
        unsigned D_CBUTTON : 1;
        unsigned U_CBUTTON : 1;
        unsigned R_TRIG : 1;
        unsigned L_TRIG : 1;
        unsigned Reserved1 : 1;
        unsigned Reserved2 : 1;

        signed X_AXIS : 8;

        signed Y_AXIS : 8;
    };
} BUTTONS;
#pragma warning(pop)

/* BUTTONS.Value bits; MSVC allocates the bitfields above starting from bit 0. */
#define BTN_R_DPAD 0x00000001u
#define BTN_L_DPAD 0x00000002u
#define BTN_D_DPAD 0x00000004u
#define BTN_U_DPAD 0x00000008u
#define BTN_START 0x00000010u
#define BTN_Z 0x00000020u
#define BTN_B 0x00000040u
#define BTN_A 0x00000080u
#define BTN_R_CBUTTON 0x00000100u
#define BTN_L_CBUTTON 0x00000200u
#define BTN_D_CBUTTON 0x00000400u
#define BTN_U_CBUTTON 0x00000800u
#define BTN_R_TRIG 0x00001000u
#define BTN_L_TRIG 0x00002000u
#define BTN_X_AXIS_SHIFT 16
#define BTN_Y_AXIS_SHIFT 24
